"""Frontend TypeScript + Vite build gate and static asset integrity check."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET_REF_RE = re.compile(r'''(?:src|href)=["']([^"']*?/assets/[^"']+)["']''')
SCRIPT_TAG_RE = re.compile(r"<script\b[^>]*>", re.IGNORECASE)
SCRIPT_SRC_RE = re.compile(r'''src=["']([^"']+)["']''')
SCRIPT_TYPE_RE = re.compile(r'''type=["']([^"']+)["']''')

MAX_INITIAL_JS_BYTES = 400 * 1024
MIN_LAZY_JS_CHUNKS = 4


def _resolve_asset_path(static_dir: Path, ref: str) -> Path:
    cleaned = ref.split("?", 1)[0].split("#", 1)[0]
    if cleaned.startswith("/static/"):
        cleaned = cleaned[len("/static/") :]
    elif cleaned.startswith("/"):
        cleaned = cleaned[1:]
    return static_dir / cleaned


def validate_built_static_assets(
    static_dir: Path,
    *,
    max_initial_js_bytes: int = MAX_INITIAL_JS_BYTES,
    min_lazy_js_chunks: int = MIN_LAZY_JS_CHUNKS,
) -> tuple[bool, list[str], dict[str, int]]:
    """Validate entry JS budget (< 400 KB) and lazy-split chunk count."""
    errors: list[str] = []
    metrics: dict[str, int] = {
        "entry_js_bytes": 0,
        "max_initial_js_bytes": max_initial_js_bytes,
        "total_js_chunks": 0,
        "lazy_js_chunks": 0,
    }
    index_html = static_dir / "index.html"
    if not index_html.exists():
        errors.append(f"Missing built index.html at {index_html}")
        return False, errors, metrics

    html_text = index_html.read_text(encoding="utf-8")
    entry_refs: list[str] = []
    for tag in SCRIPT_TAG_RE.findall(html_text):
        type_match = SCRIPT_TYPE_RE.search(tag)
        if not type_match or type_match.group(1).strip().lower() != "module":
            continue
        src_match = SCRIPT_SRC_RE.search(tag)
        if src_match:
            entry_refs.append(src_match.group(1))
    if not entry_refs:
        errors.append(
            "No entry <script type=\"module\" src=...> bundle found in built index.html."
        )

    entry_js_bytes = 0
    for ref in entry_refs:
        asset_path = _resolve_asset_path(static_dir, ref)
        if not asset_path.exists():
            errors.append(f"Missing entry JS chunk: {ref} (expected {asset_path})")
            continue
        size = asset_path.stat().st_size
        entry_js_bytes = max(entry_js_bytes, size)
        if size > max_initial_js_bytes:
            size_kb = (size + 1023) // 1024
            limit_kb = (max_initial_js_bytes + 1023) // 1024
            errors.append(
                f"Entry JS chunk {asset_path.name} is {size_kb} KB ({size} bytes), "
                f"exceeding the {limit_kb} KB ({max_initial_js_bytes} bytes) size limit."
            )
    metrics["entry_js_bytes"] = entry_js_bytes

    assets_dir = static_dir / "assets"
    js_chunks = sorted(assets_dir.glob("*.js")) if assets_dir.exists() else []
    total_chunks = len(js_chunks)
    lazy_chunks = max(total_chunks - len(entry_refs), 0)
    metrics["total_js_chunks"] = total_chunks
    metrics["lazy_js_chunks"] = lazy_chunks
    required_total = min_lazy_js_chunks + max(len(entry_refs), 1)
    if total_chunks < required_total:
        errors.append(
            f"Expected at least {required_total} emitted JS chunks "
            f"({min_lazy_js_chunks} lazy + 1 entry), found {total_chunks}."
        )
    map_files = sorted(assets_dir.glob("*.map")) if assets_dir.exists() else []
    if map_files:
        errors.append(
            "Unexpected sourcemap file(s) in built assets: "
            + ", ".join(path.name for path in map_files)
        )

    return len(errors) == 0, errors, metrics


_ESM_SMOKE_SCRIPT_TEMPLATE = r"""
import {pathToFileURL} from 'node:url';
import {basename} from 'node:path';

const define = (name, value) => {
  try {
    Object.defineProperty(globalThis, name, {
      value,
      configurable: true,
      writable: true,
    });
  } catch {
    try {
      globalThis[name] = value;
    } catch {
      // ignore read-only globals in Node
    }
  }
};
const noop = () => {};
const fakeElement = () => ({
  style: {},
  setAttribute: noop,
  removeAttribute: noop,
  appendChild: noop,
  removeChild: noop,
  insertBefore: noop,
  addEventListener: noop,
  removeEventListener: noop,
  querySelector: () => null,
  querySelectorAll: () => [],
  getBoundingClientRect: () => ({
    top: 0,
    left: 0,
    right: 0,
    bottom: 0,
    width: 0,
    height: 0,
    x: 0,
    y: 0,
  }),
  focus: noop,
  blur: noop,
  click: noop,
});
const fakeDocument = {
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => fakeElement(),
  createElementNS: () => fakeElement(),
  createTextNode: () => fakeElement(),
  addEventListener: noop,
  removeEventListener: noop,
  documentElement: fakeElement(),
  head: fakeElement(),
  body: fakeElement(),
  fonts: {ready: Promise.resolve(), addEventListener: noop},
  visibilityState: 'visible',
};
define('document', fakeDocument);
define('localStorage', {
  getItem: () => null,
  setItem: noop,
  removeItem: noop,
  clear: noop,
});
define('sessionStorage', {
  getItem: () => null,
  setItem: noop,
  removeItem: noop,
  clear: noop,
});
define('navigator', {
  userAgent: 'node-esm-smoke',
  language: 'en-US',
  languages: ['en-US'],
  platform: 'Win32',
  clipboard: {
    writeText: async () => {},
    readText: async () => '',
  },
});
define('location', {
  href: 'http://127.0.0.1:8000/',
  origin: 'http://127.0.0.1:8000',
  pathname: '/',
  search: '',
  hash: '',
  protocol: 'http:',
  host: '127.0.0.1:8000',
  hostname: '127.0.0.1',
  port: '8000',
  assign: noop,
  replace: noop,
  reload: noop,
});
define('matchMedia', () => ({
  matches: false,
  media: '',
  addEventListener: noop,
  removeEventListener: noop,
  addListener: noop,
  removeListener: noop,
  dispatchEvent: () => false,
}));
define('requestAnimationFrame', (cb) => setTimeout(() => cb(Date.now()), 0));
define('cancelAnimationFrame', noop);
define('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});
define('IntersectionObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});
define('MutationObserver', class {
  observe() {}
  disconnect() {}
  takeRecords() {
    return [];
  }
});
define('getComputedStyle', () => ({
  getPropertyValue: () => '',
  transform: '',
  opacity: '',
  transition: '',
  animation: '',
}));
define('scrollTo', noop);
define('addEventListener', noop);
define('removeEventListener', noop);
define('dispatchEvent', () => false);
define('Element', class {});
define('HTMLElement', class {});
define('Node', class {});
define('Event', class {
  constructor(type) {
    this.type = type;
  }
  preventDefault() {}
  stopPropagation() {}
});
define('CustomEvent', class {
  constructor(type, init) {
    this.type = type;
    this.detail = init ? init.detail : undefined;
  }
});
define('requestIdleCallback', (cb) =>
  setTimeout(() => cb({didTimeout: false, timeRemaining: () => 50}), 0),
);
define('cancelIdleCallback', noop);
define('window', globalThis);

const targets = __TARGETS__;
const failures = [];
for (const target of targets) {
  try {
    await import(pathToFileURL(target).href);
  } catch (error) {
    const name = error && error.name ? String(error.name) : '';
    const message = error && error.message ? String(error.message) : String(error);
    const stack = error && error.stack ? String(error.stack) : '';
    if (
      name === 'ReferenceError' ||
      name === 'SyntaxError' ||
      /Cannot access .* before initialization/.test(message + stack)
    ) {
      failures.push(`${basename(target)}: ${name || 'Error'}: ${message}`);
    }
  }
}
process.stdout.write(JSON.stringify(failures) + '\n', () =>
  process.exit(failures.length ? 1 : 0),
);
"""


def _collect_esm_smoke_targets(static_dir: Path) -> list[Path]:
    index_html = static_dir / "index.html"
    targets: list[Path] = []
    if index_html.exists():
        html_text = index_html.read_text(encoding="utf-8")
        for tag in SCRIPT_TAG_RE.findall(html_text):
            type_match = SCRIPT_TYPE_RE.search(tag)
            if not type_match or type_match.group(1).strip().lower() != "module":
                continue
            src_match = SCRIPT_SRC_RE.search(tag)
            if src_match:
                candidate = _resolve_asset_path(static_dir, src_match.group(1))
                if candidate.exists() and candidate not in targets:
                    targets.append(candidate)
    assets_dir = static_dir / "assets"
    if assets_dir.exists():
        for chunk in sorted(assets_dir.glob("*.js")):
            if chunk not in targets:
                targets.append(chunk)
    return targets


def _check_esm_no_tdz(static_dir: Path) -> list[str]:
    """Evaluate built ESM chunks in Node with DOM stubs; fail on TDZ/SyntaxError."""
    node_bin = shutil.which("node") or shutil.which("node.exe")
    if not node_bin:
        return []
    targets = [path.resolve().as_posix() for path in _collect_esm_smoke_targets(static_dir)]
    if not targets:
        return ["Node ESM smoke check found no built JS chunks to import."]
    script = _ESM_SMOKE_SCRIPT_TEMPLATE.replace("__TARGETS__", json.dumps(targets))
    try:
        proc = subprocess.run(  # noqa: S603  # trusted static Node ESM smoke check
            [node_bin, "--input-type=module"],
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return ["Node ESM smoke check timed out while importing built chunks."]
    if proc.returncode != 0:
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        parsed_failures: list[str] = []
        for line in reversed(lines):
            try:
                loaded = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(loaded, list):
                parsed_failures = [str(item) for item in loaded]
                break
        if parsed_failures:
            return [
                f"Node ESM TDZ/SyntaxError in {item}" for item in parsed_failures
            ]
        detail = (proc.stderr or proc.stdout).strip()[-800:]
        return [f"Node ESM smoke check failed (rc={proc.returncode}): {detail}"]
    return []


def check_frontend_build(root: Path = ROOT) -> tuple[bool, list[str]]:
    """Run ``npm run build`` and verify emitted index.html asset references and JS budget."""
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
        encoding="utf-8",
        errors="replace",
    )
    build_output = proc.stdout + "\n" + proc.stderr
    if proc.returncode != 0:
        detail = build_output.strip()
        errors.append(f"npm run build failed (rc={proc.returncode}): {detail[-1500:]}")
        return False, errors
    if "Circular chunk:" in build_output:
        circular_lines = [
            line.strip()
            for line in build_output.splitlines()
            if "Circular chunk:" in line
        ]
        errors.append(
            "Vite build emitted circular chunk warning(s): "
            + " | ".join(circular_lines)
        )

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

    budget_ok, budget_errors, _metrics = validate_built_static_assets(static_dir)
    if not budget_ok:
        errors.extend(budget_errors)
    errors.extend(_check_esm_no_tdz(static_dir))
    return len(errors) == 0, errors


def main() -> int:
    ok, errors = check_frontend_build(ROOT)
    if errors:
        print("Frontend build gate FAILED:")
        for err in errors:
            print(f"  - {err}")
    if ok:
        static_dir = ROOT / "src" / "api" / "static"
        budget_ok, budget_errors, metrics = validate_built_static_assets(static_dir)
        if not budget_ok:
            print("Frontend build gate FAILED:")
            for err in budget_errors:
                print(f"  - {err}")
            return 1
        entry_bytes = metrics.get("entry_js_bytes", 0)
        entry_kb = (entry_bytes + 1023) // 1024
        total_chunks = metrics.get("total_js_chunks", 0)
        lazy_chunks = metrics.get("lazy_js_chunks", 0)
        print(
            "Frontend build gate PASSED (tsc --noEmit && vite build; "
            f"entry JS {entry_kb} KB < 400 KB; {total_chunks} JS chunks "
            f"({lazy_chunks} lazy))."
        )
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
