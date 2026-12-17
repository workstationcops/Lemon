"""Secret hygiene scanner preventing accidental commit of live API keys."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IGNORED_DIRS = {
    ".venv",
    "__pycache__",
    ".git",
    "reports",
    ".pytest_cache",
    "node_modules",
    ".lemon_loop",
    "build",
    "dist",
}
IGNORED_FILES = {".env", ".env.example"}

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Google/Gemini API key", re.compile("AIza" + r"[0-9A-Za-z_-]{20,}")),
    ("Google AI Studio/AQ key", re.compile("AQ\\." + r"[0-9A-Za-z_-]{20,}")),
    ("OpenAI/Stripe-style secret key", re.compile("sk-" + r"[A-Za-z0-9]{20,}")),
    ("Razorpay live key", re.compile("rzp_live_" + r"[A-Za-z0-9]{10,}")),
    ("Cohere API key", re.compile("cohere_" + r"[0-9A-Za-z_-]{20,}")),
    ("LlamaCloud API key", re.compile("llx-" + r"[0-9A-Za-z_-]{20,}")),
    ("Composio API key", re.compile("ak_" + r"[0-9A-Za-z_-]{18,}")),
)


def find_secret_violations(root: Path) -> list[str]:
    violations: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = set(path.relative_to(root).parts)
        if rel_parts & IGNORED_DIRS or path.name in IGNORED_FILES:
            continue
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".pdf", ".xlsx", ".pyc"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = path.relative_to(root).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    violations.append(f"{rel}:{lineno}: potential {label} detected")
    return violations


def main() -> int:
    violations = find_secret_violations(ROOT)
    if violations:
        print("Secret hygiene sensor FAILED:")
        for v in violations:
            print(f"  - {v}")
        return 1
    print("Secret hygiene sensor PASSED (0 secrets found).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
