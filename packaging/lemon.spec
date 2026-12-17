# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec building dist/Lemon/Lemon.exe for Windows."""

from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent

ROUTER_HIDDEN_IMPORTS = [
    "src.api.routers.workspace",
    "src.api.routers.founder",
    "src.api.routers.sales",
    "src.api.routers.bills",
    "src.api.routers.gstr2b",
    "src.api.routers.filing",
    "src.api.routers.exports",
    "src.api.routers.banking",
    "src.api.routers.tds",
    "src.api.routers.roc",
    "src.api.routers.browser",
]

HIDDEN_IMPORTS = [
    "src.api.main",
    "src.api.deps",
    "src.api.security",
    "src.paths",
    "src.secrets",
    "src.cli",
    *ROUTER_HIDDEN_IMPORTS,
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "anyio._backends._asyncio",
    "multipart",
    "python_multipart",
    "keyring.backends.Windows",
    "win32ctypes",
    "defusedxml",
    "pdfplumber",
]

DATAS = [
    (str(ROOT / "src" / "api" / "static"), "src/api/static"),
    (str(ROOT / "datasets"), "datasets"),
    (str(ROOT / "feature_list.json"), "."),
]

EXCLUDES = [
    "tests",
    "checks",
    "hypothesis",
    "mypy",
    "ruff",
    "pytest",
    "tkinter",
]

a = Analysis(
    [str(ROOT / "packaging" / "lemon_launcher.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Lemon",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Lemon",
)
