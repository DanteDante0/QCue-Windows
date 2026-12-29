"""Thread-safe OSC (UDP) and MIDI / MSC listener & dispatcher for ShowCue."""

from __future__ import annotations

import queue
import threading
from typing import Any, Callable

try:
    from pythonosc.dispatcher import Dispatcher  # type: ignore
    from pythonosc.osc_server import ThreadingOSCUDPServer  # type: ignore
    from pythonosc.udp_client import SimpleUDPClient  # type: ignore

    OSC_AVAILABLE = True
except ImportError:
    Dispatcher = None  # type: ignore
    ThreadingOSCUDPServer = None  # type: ignore
    SimpleUDPClient = None  # type: ignore
    OSC_AVAILABLE = False

try:
    import mido  # type: ignore

    MIDI_AVAILABLE = True
except ImportError:
    mido = None  # type: ignore
    MIDI_AVAILABLE = False


class OscMidiBridge:
    """Queues incoming OSC and MIDI/MSC triggers for safe execution on the main loop."""

    MAX_QUEUE_SIZE = 1024
    MAX_DRAIN_PER_TICK = 128

    def __init__(self, osc_port: int = 53000) -> None:
        self._osc_port = int(osc_port)
        self._events: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=self.MAX_QUEUE_SIZE)
        self._osc_server: Any = None
        self._osc_thread: threading.Thread | None = None
        self._midi_in: Any = None
        self._running = False
        self._last_error: str | None = None

    @property
    def osc_available(self) -> bool:
        return OSC_AVAILABLE

    @property
    def midi_available(self) -> bool:
        return MIDI_AVAILABLE

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def start(self, host: str = "0.0.0.0", midi_port_name: str | None = None) -> None:
        if self._running:
            return
        started_any = False

        if OSC_AVAILABLE:
            try:
                disp = Dispatcher()
                disp.set_default_handler(self._on_osc_packet)
                self._osc_server = ThreadingOSCUDPServer((host, self._osc_port), disp)
                self._osc_thread = threading.Thread(
                    target=self._osc_server.serve_forever,
                    name="ShowCue-OSCServer",
                    daemon=True,
                )
                self._osc_thread.start()
                started_any = True
            except OSError as exc:
                self._last_error = f"OSC bind failed: {exc}"
                self._osc_server = None

        if MIDI_AVAILABLE:
            try:
                ports = mido.get_input_names()
                if midi_port_name:
                    chosen = midi_port_name if midi_port_name in ports else None
                    if chosen is None:
                        self._last_error = f"Requested MIDI port not found: {midi_port_name}"
                else:
                    chosen = ports[0] if ports else None
                if chosen:
                    self._midi_in = mido.open_input(chosen, callback=self._on_midi_message)
                    started_any = True
            except Exception as exc:
                self._last_error = f"MIDI init failed: {exc}"
                self._midi_in = None

        self._running = started_any

    def stop(self) -> None:
        self._running = False
        if self._osc_server is not None:
            try:
                self._osc_server.shutdown()
                self._osc_server.server_close()
            except Exception:
                pass
            self._osc_server = None
        if self._osc_thread is not None and self._osc_thread.is_alive():
            self._osc_thread.join(timeout=1.0)
        self._osc_thread = None
        if self._midi_in is not None:
            try:
                self._midi_in.close()
            except Exception:
                pass
            self._midi_in = None
        while True:
            try:
                self._events.get_nowait()
            except queue.Empty:
                break

    def _enqueue(self, kind: str, payload: Any) -> None:
        try:
            self._events.put_nowait((kind, payload))
        except queue.Full:
            try:
                self._events.get_nowait()
            except queue.Empty:
                pass
            try:
                self._events.put_nowait((kind, payload))
            except queue.Full:
                pass

    def _on_osc_packet(self, address: str, *args: Any) -> None:
        self._enqueue("osc", (address, list(args)))

    def _on_midi_message(self, msg: Any) -> None:
        self._enqueue("midi", msg)

    def inject_osc(self, address: str, *args: Any) -> None:
        """Directly enqueue an OSC message (useful for automated tests)."""
        self._enqueue("osc", (address, list(args)))

    def inject_midi(self, msg_dict: dict[str, Any]) -> None:
        """Directly enqueue a MIDI dict payload (useful for automated tests)."""
        self._enqueue("midi", msg_dict)

    def drain_into_engine(self, engine: Any) -> int:
        """Process queued OSC/MIDI events on the engine thread (bounded per tick)."""
        processed = 0
        while processed < self.MAX_DRAIN_PER_TICK:
            try:
                kind, payload = self._events.get_nowait()
            except queue.Empty:
                break
            processed += 1
            if kind == "osc":
                addr, _args = payload
                self._dispatch_osc(engine, addr)
            elif kind == "midi":
                self._dispatch_midi(engine, payload)
        return processed

    def _dispatch_osc(self, engine: Any, address: str) -> None:
        addr = address.strip()
        if addr == "/go":
            engine.go()
            return
        if addr == "/panic":
            engine.panic()
            return

        # Standard /cue/<number>/<action>
        parts = [p for p in addr.split("/") if p]
        if len(parts) == 3 and parts[0] == "cue":
            cue_num, action = parts[1], parts[2]
            cue = next((c for c in engine.show.cues if c.number == cue_num), None)
            if cue is not None:
                if action == "start":
                    engine.trigger_out_of_band(cue.id, source="osc")
                elif action == "stop":
                    engine.stop_cue(cue.id)
                elif action == "pause":
                    engine.pause_resume_cue(cue.id)
                elif action == "preview":
                    engine.preview_cue(cue.id)
                elif action == "load":
                    engine.load_cue(cue.id)
            return

        # Special LX triggers: /special/<name_or_index>[/toggle|on|off|start|stop]
        if len(parts) in (2, 3) and parts[0].lower() == "special":
            target = parts[1].strip()
            action = parts[2].strip().lower() if len(parts) == 3 else "toggle"
            specials = list(getattr(engine.show, "special_lx_cues", []) or [])
            sp = None
            if target.isdigit():
                idx = int(target) - 1
                if 0 <= idx < len(specials):
                    sp = specials[idx]
            if sp is None:
                t_low = target.lower()
                sp = next(
                    (s for s in specials if s.id == target or s.name.strip().lower() == t_low),
                    None,
                )
            if sp is not None:
                if action in ("on", "start"):
                    engine.activate_special_lx(sp.id, source="osc")
                elif action in ("off", "stop"):
                    engine.deactivate_special_lx(sp.id, source="osc")
                else:
                    engine.toggle_special_lx(sp.id, source="osc")
            return

        # Custom cue.osc_trigger matching
        for cue in engine.show.cues:
            if cue.osc_trigger and cue.osc_trigger.strip() == addr:
                engine.trigger_out_of_band(cue.id, source="osc")
        for sp in getattr(engine.show, "special_lx_cues", []) or []:
            if sp.osc_trigger and sp.osc_trigger.strip() == addr:
                engine.toggle_special_lx(sp.id, source="osc")

    def _dispatch_midi(self, engine: Any, msg: Any) -> None:
        if isinstance(msg, dict):
            mtype = msg.get("type")
            ch = msg.get("channel")
            note = msg.get("note")
            cc = msg.get("control")
            vel = msg.get("velocity", 127)
            msc_cmd = msg.get("msc_command")
        else:
            mtype = getattr(msg, "type", None)
            ch = getattr(msg, "channel", None)
            note = getattr(msg, "note", None)
            cc = getattr(msg, "control", None)
            vel = getattr(msg, "velocity", 127)
            msc_cmd = None
            if mtype == "sysex":
                data = getattr(msg, "data", ())
                # MIDI Show Control: 7F <dev> 02 <fmt> <cmd>
                if len(data) >= 5 and data[0] == 0x7F and data[2] == 0x02:
                    msc_cmd = data[4]

        if msc_cmd == 0x01:  # MSC GO
            engine.go()
            return
        if msc_cmd == 0x02:  # MSC STOP
            engine.panic()
            return

        for cue in engine.show.cues:
            trig = cue.midi_trigger
            if not trig:
                continue
            if trig.get("channel") is not None and trig.get("channel") != ch:
                continue
            if mtype == "note_on" and vel > 0 and trig.get("note") == note:
                engine.trigger_out_of_band(cue.id, source="midi")
            elif mtype == "control_change" and trig.get("control") == cc:
                engine.trigger_out_of_band(cue.id, source="midi")

        for sp in getattr(engine.show, "special_lx_cues", []) or []:
            trig = sp.midi_trigger
            if not trig:
                continue
            if trig.get("channel") is not None and trig.get("channel") != ch:
                continue
            if mtype == "note_on" and vel > 0 and trig.get("note") == note:
                engine.toggle_special_lx(sp.id, source="midi")
            elif mtype == "control_change" and trig.get("control") == cc:
                engine.toggle_special_lx(sp.id, source="midi")


def send_osc_message(host: str, port: int, address: str, *args: Any) -> bool:
    """Send an outgoing OSC UDP message to an external lighting or audio console."""
    if not OSC_AVAILABLE or SimpleUDPClient is None:
        return False
    client = SimpleUDPClient(host, int(port))
    client.send_message(address, list(args))
    return True


def send_osc_udp(host: str, port: int, address: str, args_str: str = "") -> bool:
    """Send a minimal OSC 1.0 UDP packet (supports int, float, and string args)."""
    import socket
    import struct

    def _pad(b: bytes) -> bytes:
        rem = len(b) % 4
        return b + (b"\x00" * (4 - rem if rem else 4))

    addr = address.strip() or "/"
    if not addr.startswith("/"):
        addr = "/" + addr
    tags = [","]
    payload = bytearray()
    for raw in [a.strip() for a in args_str.split(",") if a.strip()]:
        if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
            tags.append("s")
            payload.extend(_pad(raw[1:-1].encode("utf-8")))
        else:
            try:
                iv = int(raw)
                tags.append("i")
                payload.extend(struct.pack(">i", iv))
            except ValueError:
                try:
                    fv = float(raw)
                    tags.append("f")
                    payload.extend(struct.pack(">f", fv))
                except ValueError:
                    tags.append("s")
                    payload.extend(_pad(raw.encode("utf-8")))
    pkt = _pad(addr.encode("utf-8")) + _pad("".join(tags).encode("utf-8")) + bytes(payload)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(pkt, (host.strip() or "127.0.0.1", int(port)))
        return True
    except OSError:
        return False
