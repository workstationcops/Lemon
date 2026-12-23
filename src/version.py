"""Lemon's version number. This is the only place it is written.

pyproject.toml reads it (hatch), the API reports it, and packaging/build_windows.ps1
passes it to the installer. Change it here and nowhere else.
"""

__version__ = "0.14.0"
