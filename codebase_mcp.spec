# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec building CodebaseMCP (Desktop GUI + CLI/stdio MCP server in one bundle)."""

import os
from pathlib import Path

ROOT = Path(SPECPATH)
ICON = str(ROOT / "assets" / "icon.ico") if (ROOT / "assets" / "icon.ico").is_file() else None

DATAS = [
    (str(ROOT / "codebase_ui.html"), "."),
    (str(ROOT / "cbmcp_terminal.py"), "."),
    (str(ROOT / "cbmcp_hardware.py"), "."),
    (str(ROOT / "README.md"), "."),
    (str(ROOT / "README.bn.md"), "."),
]
if (ROOT / "LICENSE").is_file():
    DATAS.append((str(ROOT / "LICENSE"), "."))

HIDDEN = ["cbmcp_terminal", "cbmcp_hardware", "codebase_mcp"]

a_cli = Analysis(
    [str(ROOT / "codebase_mcp.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc"],
    noarchive=False,
)

a_gui = Analysis(
    [str(ROOT / "app_launcher.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=HIDDEN,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc"],
    noarchive=False,
)

MERGE((a_cli, "codebase-mcp", "codebase-mcp"), (a_gui, "CodebaseMCP", "CodebaseMCP"))

pyz_cli = PYZ(a_cli.pure)
exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="codebase-mcp",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=ICON,
)

pyz_gui = PYZ(a_gui.pure)
exe_gui = EXE(
    pyz_gui,
    a_gui.scripts,
    [],
    exclude_binaries=True,
    name="CodebaseMCP",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=ICON,
)

coll = COLLECT(
    exe_cli,
    a_cli.binaries,
    a_cli.datas,
    exe_gui,
    a_gui.binaries,
    a_gui.datas,
    strip=False,
    upx=False,
    name="CodebaseMCP",
)
