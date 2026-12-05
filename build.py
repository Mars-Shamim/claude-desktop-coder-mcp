#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build standalone CodebaseMCP desktop app + CLI bundle (and Inno Setup installer if available)."""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def run(cmd: list[str], **kw):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(ROOT), check=True, **kw)


def main():
    ap = argparse.ArgumentParser(description="Build CodebaseMCP Desktop App bundle.")
    ap.add_argument("--skip-tests", action="store_true", help="Skip running selftest.py before building")
    ap.add_argument("--zip", action="store_true", help="Create portable zip archive in dist/")
    args = ap.parse_args()

    if not args.skip_tests:
        run([sys.executable, str(ROOT / "selftest.py")])

    icon = ROOT / "assets" / "icon.ico"
    if not icon.is_file():
        run([sys.executable, str(ROOT / "assets" / "make_icon.py")])

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        sys.exit("PyInstaller is not installed. Run: python -m pip install pyinstaller")

    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", str(ROOT / "codebase_mcp.spec")])

    dist_dir = ROOT / "dist" / "CodebaseMCP"
    cli_name = "codebase-mcp.exe" if os.name == "nt" else "codebase-mcp"
    cli = dist_dir / cli_name
    if not cli.is_file():
        sys.exit(f"Expected binary not found: {cli}")

    run([str(cli), "--help"])

    if args.zip:
        arch_base = ROOT / "dist" / f"CodebaseMCP-{sys.platform}"
        zip_path = shutil.make_archive(str(arch_base), "zip", str(ROOT / "dist"), "CodebaseMCP")
        print("Created archive:", zip_path)

    iscc = shutil.which("iscc") or (
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
        if os.name == "nt" and Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe").is_file()
        else None
    )
    if os.name == "nt" and iscc and (ROOT / "setup.iss").is_file():
        run([iscc, str(ROOT / "setup.iss")])

    print("\nBuild complete:", dist_dir)


if __name__ == "__main__":
    main()
