#!/usr/bin/env python3
"""
Normalize English corpus and comparison JSON to Canadian spelling (CIUS editorial style).

Applies word-boundary -our/-re forms (e.g. favourable, honour, labour, defence, harbour)
without changing proper names or institutional -ize verbs (organized, recognized).

Usage (repo root):
  python scripts/apply_canadian_english.py
  python scripts/apply_canadian_english.py path/to/file.txt
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Order matters: longer phrases before shorter roots.
SUBSTITUTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bself-defense\b", re.I), "self-defence"),
    (re.compile(r"\bin honor of\b", re.I), "in honour of"),
    (re.compile(r"\bfavorable\b", re.I), "favourable"),
    (re.compile(r"\bfavorably\b", re.I), "favourably"),
    (re.compile(r"\bfavor\b", re.I), "favour"),
    (re.compile(r"\bhonor\b", re.I), "honour"),
    (re.compile(r"\blabor collectives\b", re.I), "labour collectives"),
    (re.compile(r"\blabor colony\b", re.I), "labour colony"),
    (re.compile(r"\bharboring\b", re.I), "harbouring"),
    (re.compile(r"\bharbor\b", re.I), "harbour"),
    (re.compile(r"\bbehavior\b", re.I), "behaviour"),
    (re.compile(r"\bdefense\b", re.I), "defence"),
]

TEXT_GLOB_DIRS = (ROOT / "dev" / "english_translations",)
JSON_PATHS = (
    ROOT / "data" / "output" / "comparison_results.json",
    ROOT / "docs" / "fixtures" / "comparison_results.json",
)


def canadianize(text: str) -> str:
    out = text
    for pattern, repl in SUBSTITUTIONS:
        out = pattern.sub(repl, out)
    return out


def patch_text_file(path: Path) -> bool:
    raw = path.read_text(encoding="utf-8")
    out = canadianize(raw)
    if out == raw:
        return False
    path.write_text(out, encoding="utf-8")
    return True


def patch_json_file(path: Path) -> bool:
    if not path.is_file():
        return False
    raw = path.read_text(encoding="utf-8")
    out = canadianize(raw)
    if out == raw:
        return False
    path.write_text(out, encoding="utf-8")
    return True


def main() -> int:
    paths = [Path(p) for p in sys.argv[1:]] if len(sys.argv) > 1 else None
    n = 0
    if paths:
        for p in paths:
            if p.is_file() and patch_text_file(p):
                print(f"updated {p.relative_to(ROOT)}")
                n += 1
        return 0
    for base in TEXT_GLOB_DIRS:
        if not base.is_dir():
            continue
        for p in sorted(base.glob("*.txt")):
            if patch_text_file(p):
                print(f"updated {p.relative_to(ROOT)}")
                n += 1
    for p in JSON_PATHS:
        if patch_json_file(p):
            print(f"updated {p.relative_to(ROOT)}")
            n += 1
    print(f"Done ({n} files changed).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())