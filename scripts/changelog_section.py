"""Print the section of CHANGELOG.md that belongs to one version.

Used by the release workflow for the release notes::

    python scripts/changelog_section.py 0.3.0

Exits with 1 when the changelog has no section for that version, so a release
cannot go out without notes.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def section(changelog: str, version: str) -> str | None:
    """Return the text below ``## <version> ...`` up to the next ``## `` heading."""
    lines = changelog.splitlines()
    heading = re.compile(rf"## \[?{re.escape(version)}\]?(?:\s|$)")
    for index, line in enumerate(lines):
        if heading.match(line):
            end = next((later for later in range(index + 1, len(lines)) if lines[later].startswith("## ")), len(lines))
            return "\n".join(lines[index + 1:end]).strip() or None
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: changelog_section.py VERSION", file=sys.stderr)
        return 2
    path = Path(__file__).resolve().parent.parent / "CHANGELOG.md"
    text = section(path.read_text(encoding="utf-8"), argv[0])
    if text is None:
        print(f"CHANGELOG.md has no section for version {argv[0]}", file=sys.stderr)
        return 1
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
