#!/usr/bin/env python3
"""Create a clean source ZIP for a GitHub release."""
from __future__ import annotations

import argparse
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXCLUDED_DIRS = {".git", ".venv", "venv", "__pycache__", "build", "dist", "out", "target",
                 ".pytest_cache", ".mypy_cache", ".ruff_cache", ".vscode", ".idea"}


def project_version() -> str:
    text = (ROOT / "VERSION.txt").read_text(encoding="utf-8")
    match = re.search(r"^Version:\s*(\S+)\s*$", text, flags=re.MULTILINE)
    if not match:
        raise ValueError("VERSION.txt must contain a line like: Version: 1.2.3")
    return match.group(1)


def build_archive(output: Path) -> int:
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(ROOT.rglob("*")):
            relative = path.relative_to(ROOT)
            if path.resolve() == output or not path.is_file() or any(part in EXCLUDED_DIRS for part in relative.parts):
                continue
            if (path.suffix in {".pyc", ".pyo", ".tmp", ".log", ".bak"}
                    or path.name in {".DS_Store", "Thumbs.db", "desktop.ini"}
                    or (len(relative.parts) == 1 and path.match("gerber-film-layout-*.zip"))):
                continue
            archive.write(path, Path("gerber-film-layout") / relative)
            count += 1
    with zipfile.ZipFile(output) as archive:
        bad_member = archive.testzip()
        if bad_member:
            output.unlink(missing_ok=True)
            raise zipfile.BadZipFile(f"Corrupt member in archive: {bad_member}")
    return count


def main() -> int:
    version = project_version()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", nargs="?",
        help="Output ZIP path (default: dist/gerber-film-layout-vVERSION.zip)",
    )
    args = parser.parse_args()
    output = Path(args.output) if args.output else ROOT / "dist" / f"gerber-film-layout-v{version}.zip"
    count = build_archive(output)
    print(f"Release archive ready: {output.resolve()} ({count} files, {output.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
