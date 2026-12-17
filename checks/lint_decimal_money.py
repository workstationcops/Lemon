"""AST sensor forbidding float() calls and float literals in money/tax modules."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _money_paths(root: Path) -> list[Path]:
    files: list[Path] = []
    for folder in (
        root / "src" / "engine",
        root / "src" / "export",
        root / "src" / "db",
        root / "src" / "schemas",
        root / "src" / "ingest",
        root / "src" / "api",
    ):
        if folder.exists():
            files.extend(sorted(folder.rglob("*.py")))
    schema_file = root / "src" / "schema.py"
    if schema_file.exists():
        files.append(schema_file)
    return files


def find_decimal_money_violations(root: Path) -> list[str]:
    """Inspect money/tax paths and report any float() calls or float literals."""
    violations: list[str] = []
    for path in _money_paths(root):
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "float"
            ):
                violations.append(f"{rel}:{node.lineno}: forbidden float() call")
            elif isinstance(node, ast.Constant) and isinstance(node.value, float):
                violations.append(
                    f"{rel}:{node.lineno}: forbidden float literal {node.value!r}"
                )
    return violations


def main() -> int:
    violations = find_decimal_money_violations(ROOT)
    if violations:
        print("Decimal money sensor FAILED:")
        for v in violations:
            print(f"  - {v}")
        return 1
    print("Decimal money sensor PASSED (0 float usages in money paths).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
