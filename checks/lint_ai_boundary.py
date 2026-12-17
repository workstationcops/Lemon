"""AST sensor enforcing AI provider isolation and zero AI-to-engine coupling."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLIENT_MODULES = {
    "openai",
    "anthropic",
    "cohere",
    "google.genai",
    "google.generativeai",
    "httpx",
    "requests",
    "imaplib",
}


def _extract_imports(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            prefix = "." * node.level
            if node.level:
                if module:
                    found.append((f"{prefix}{module}", node.lineno))
                else:
                    for alias in node.names:
                        found.append((f"{prefix}{alias.name}", node.lineno))
            elif module in {"src", "google"}:
                for alias in node.names:
                    found.append((f"{module}.{alias.name}", node.lineno))
            elif module:
                found.append((module, node.lineno))
    return found


def _is_ai_import(name: str) -> bool:
    if name in {"ai", "src.ai"} or name.startswith(("ai.", "src.ai.")):
        return True
    if name.startswith("."):
        stripped = name.lstrip(".")
        return stripped == "ai" or stripped.startswith("ai.")
    return False


def _is_engine_import(name: str) -> bool:
    if name in {"engine", "src.engine"} or name.startswith(("engine.", "src.engine.")):
        return True
    if name.startswith("."):
        stripped = name.lstrip(".")
        return stripped == "engine" or stripped.startswith("engine.")
    return False


def find_ai_boundary_violations(src_root: Path) -> list[str]:
    """Return a list of boundary violation messages under src_root."""
    violations: list[str] = []
    ai_dir = src_root / "ai"
    engine_dir = src_root / "engine"
    export_dir = src_root / "export"
    db_dir = src_root / "db"
    schemas_dir = src_root / "schemas"
    schema_file = src_root / "schema.py"

    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        in_ai = ai_dir in path.parents or path.parent == ai_dir
        in_engine = engine_dir in path.parents or path.parent == engine_dir
        in_export = export_dir in path.parents or path.parent == export_dir
        in_db = db_dir in path.parents or path.parent == db_dir
        in_schemas = (
            schemas_dir in path.parents
            or path.parent == schemas_dir
            or path == schema_file
        )

        for name, lineno in _extract_imports(path):
            top = name.split(".", 1)[0]
            if not in_ai and (name in CLIENT_MODULES or top in CLIENT_MODULES):
                violations.append(
                    f"{rel}:{lineno}: HTTP/LLM client import '{name}' is only allowed in src/ai/"
                )
            if (in_engine or in_export or in_db or in_schemas) and _is_ai_import(name):
                violations.append(
                    f"{rel}:{lineno}: AI import '{name}' is forbidden in engine/export/db/schemas"
                )
            if in_ai and _is_engine_import(name):
                violations.append(
                    f"{rel}:{lineno}: Engine import '{name}' is forbidden in src/ai/"
                )

    return violations


def main() -> int:
    src_root = ROOT / "src"
    violations = find_ai_boundary_violations(src_root)
    if violations:
        print("AI boundary sensor FAILED:")
        for v in violations:
            print(f"  - {v}")
        return 1
    print("AI boundary sensor PASSED (0 violations).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
