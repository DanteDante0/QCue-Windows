#!/usr/bin/env python3
"""QCue application entry point."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import traceback

# Suppress non-fatal GStreamer plugin-scan WARN spam (e.g. vaapiblend global alpha)
os.environ.setdefault("GST_DEBUG", "1")

# When running from a PyInstaller bundle, make bundled tools (ffmpeg/ffprobe) discoverable via PATH.
if getattr(sys, "frozen", False):
    _bundle_dirs = [str(Path(sys.executable).resolve().parent)]
    _meipass = getattr(sys, "_MEIPASS", None)
    if _meipass:
        _bundle_dirs.append(str(Path(_meipass).resolve()))
    os.environ["PATH"] = os.pathsep.join(_bundle_dirs) + os.pathsep + os.environ.get("PATH", "")

from PySide6.QtWidgets import QApplication, QMessageBox


def read_version() -> str:
    """Read semantic version from VERSION file."""
    ver_file = Path(__file__).resolve().parent / "VERSION"
    if ver_file.exists():
        return ver_file.read_text(encoding="utf-8").strip()
    return "0.1.0"


def install_excepthook() -> None:
    """Install crash-safe exception hook so live shows surface errors cleanly."""

    def _hook(exc_type, exc_value, exc_tb) -> None:
        formatted = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        sys.stderr.write(formatted)
        app = QApplication.instance()
        if app is not None:
            QMessageBox.critical(None, "QCue Error", formatted)

    sys.excepthook = _hook


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="QCue Theatrical Show Control System")
    parser.add_argument("--show", type=str, default=None, help="Path to .cueshow project file")
    parser.add_argument("--safe-mode", action="store_true", help="Disable hardware sockets & GPU hooks")
    parser.add_argument("--version", action="store_true", help="Print QCue version and exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.version:
        print(f"QCue {read_version()}")
        return 0

    app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    app.setApplicationName("QCue")
    app.setApplicationVersion(read_version())
    from ui.theme import BOOTH_QSS
    app.setStyleSheet(BOOTH_QSS)
    install_excepthook()

    from ui.main_window import SavedShowsDialog, ShowCueMainWindow

    show_path = args.show
    if show_path is None:
        dlg = SavedShowsDialog()
        if dlg.exec() == SavedShowsDialog.Accepted and dlg.selected_path is not None:
            show_path = str(dlg.selected_path)

    win = ShowCueMainWindow(show_path=show_path, safe_mode=args.safe_mode)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
