# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir spec building dist/Lemon for Windows.

Two programs share one folder: Lemon.exe (no console window, what the founder opens)
and lemon-cli.exe (a console program for secrets and other commands).
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).resolve().parent

# Every router that exists, so a new one cannot be forgotten.
ROUTER_HIDDEN_IMPORTS = [
    f"src.api.routers.{path.stem}"
    for path in sorted((ROOT / "src" / "api" / "routers").glob("*.py"))
    if path.stem != "__init__"
]

HIDDEN_IMPORTS = [
    "src.api.main",
    "src.api.deps",
    "src.api.security",
    "src.paths",
    "src.secrets",
    "src.cli",
    "src.app_log",
    "src.app_control",
    "src.ai.local_client",
    "src.version",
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
    "rapidocr",
    "onnxruntime",
    "zxingcpp",
]

DATAS = [
    (str(ROOT / "src" / "api" / "static"), "src/api/static"),
    (str(ROOT / "datasets"), "datasets"),
    (str(ROOT / "feature_list.json"), "."),
    # The free page reader: its settings and its model files, so it never downloads anything.
    *collect_data_files("rapidocr"),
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

# Python's UTF-8 mode: rupee signs and names must not depend on the Windows code page.
PYTHON_OPTIONS = [("X utf8=1", None, "OPTION")]


def _program(name, console):
    return EXE(
        pyz,
        a.scripts,
        PYTHON_OPTIONS,
        exclude_binaries=True,
        name=name,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=console,
        icon=str(ROOT / "brand" / "logo" / "lemon.ico"),
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )


exe_app = _program("Lemon", console=False)
exe_cli = _program("lemon-cli", console=True)

coll = COLLECT(
    exe_app,
    exe_cli,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Lemon",
)
