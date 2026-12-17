"""Frontend TypeScript + Vite build gate and static asset integrity check."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET_REF_RE = re.compile(r'''(?:src|href)=["']([^"']*?/assets/[^"']+)["']''')


def _resolve_asset_path(static_dir: Path, ref: str) -> Path:
    cleaned = ref.split("?", 1)[0].split("#", 1)[0]
    if cleaned.startswith("/static/"):
        cleaned = cleaned[len("/static/") :]
    elif cleaned.startswith("/"):
        cleaned = cleaned[1:]
    return static_dir / cleaned


def check_frontend_build(root: Path = ROOT) -> tuple[bool, list[str]]:
    """Run ``npm run build`` and verify emitted index.html asset references."""
    errors: list[str] = []
    frontend_dir = root / "frontend"
    package_json = frontend_dir / "package.json"
    node_modules = frontend_dir / "node_modules"
    if not package_json.exists():
        errors.append(f"Missing frontend/package.json at {package_json}")
    if not node_modules.exists():
        errors.append(f"Missing frontend/node_modules at {node_modules}")
    if errors:
        return False, errors

    npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm_bin:
        return False, ["npm executable not found via shutil.which('npm.cmd') / 'npm'."]

    proc = subprocess.run(  # noqa: S603  # trusted static command list
        [npm_bin, "run", "build"],
        cwd=frontend_dir,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stdout + "\n" + proc.stderr).strip()
        errors.append(f"npm run build failed (rc={proc.returncode}): {detail[-1500:]}")
        return False, errors

    static_dir = root / "src" / "api" / "static"
    index_html = static_dir / "index.html"
    if not index_html.exists():
        errors.append(f"Missing built index.html at {index_html}")
        return False, errors

    html_text = index_html.read_text(encoding="utf-8")
    refs = ASSET_REF_RE.findall(html_text)
    if not refs:
        errors.append("Built index.html does not reference any /assets/ bundles.")
    for ref in refs:
        asset_path = _resolve_asset_path(static_dir, ref)
        if not asset_path.exists():
            errors.append(f"Missing referenced asset: {ref} (expected {asset_path})")
        elif asset_path.stat().st_size <= 0:
            errors.append(f"Referenced asset is empty: {ref}")
    return len(errors) == 0, errors


def main() -> int:
    ok, errors = check_frontend_build(ROOT)
    if errors:
        print("Frontend build gate FAILED:")
        for err in errors:
            print(f"  - {err}")
    if ok:
        print("Frontend build gate PASSED (tsc --noEmit && vite build + assets intact).")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
