"""Build the standalone Windows executable for «Нахуй цензуру Спотик».

Usage:
    python build_windows.py              # installs PyInstaller if missing, builds, self-tests
    python build_windows.py --no-install # do not touch pip
    python build_windows.py --no-selftest

Output: dist/Нахуй цензуру Спотик.exe (single file, no console window).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_NAME = "Нахуй цензуру Спотик"
ENTRY = ROOT / "spotik_local_replacer.py"
ICON = ROOT / "assets" / "app_icon.ico"
ICON_SCRIPT = ROOT / "tools" / "render_icon.py"
DIST_EXE = ROOT / "dist" / f"{APP_NAME}.exe"


def run(cmd: list[str]) -> int:
    print("+", " ".join(cmd), flush=True)
    return subprocess.call(cmd, cwd=str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-install", action="store_true", help="do not pip install dependencies")
    parser.add_argument("--no-selftest", action="store_true", help="skip running the built exe self-test")
    parser.add_argument("--onedir", action="store_true", help="build a folder build instead of one file")
    args = parser.parse_args()

    if not args.no_install:
        if run([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"]) != 0:
            return 1
        if run([sys.executable, "-m", "pip", "install", "pyinstaller"]) != 0:
            return 1

    if not ICON.exists() or not (ROOT / "assets" / "app_icon.png").exists():
        if run([sys.executable, str(ICON_SCRIPT)]) != 0:
            return 1

    command = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onedir" if args.onedir else "--onefile",
        "--windowed",
        "--name", APP_NAME,
        "--icon", str(ICON),
        "--collect-all", "yt_dlp",
        "--hidden-import", "mutagen",
        "--hidden-import", "mutagen.id3",
        "--hidden-import", "mutagen.mp3",
        "--hidden-import", "mutagen.mp4",
        "--hidden-import", "mutagen.flac",
        "--hidden-import", "mutagen.oggvorbis",
        str(ENTRY),
    ]
    if run(command) != 0:
        return 1
    if not DIST_EXE.exists():
        print("error: executable was not created:", DIST_EXE)
        return 1

    print("built:", DIST_EXE, f"({DIST_EXE.stat().st_size / (1024 * 1024):.1f} MB)", flush=True)
    if not args.no_selftest:
        report = Path(tempfile.gettempdir()) / "spotik_selftest.txt"
        if report.exists():
            report.unlink()
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        code = subprocess.call([str(DIST_EXE), "--self-test", str(report)], cwd=str(DIST_EXE.parent))
        text = report.read_text(encoding="utf-8") if report.exists() else "(no report file)"
        print(text, flush=True)
        if code != 0 or "RESULT: OK" not in text:
            print("self-test failed, exit code:", code)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
