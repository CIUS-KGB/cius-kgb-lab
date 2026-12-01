#!/usr/bin/env python3
"""Fix expert entry_eng labels that drift from current corpus English (typos, grammar)."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (old, new) — applied when entry_eng equals old (case-sensitive) or whole-word swap
EXACT = {
    "renegates": "renegades",
    "defectors": "renegades",
    "7 executioners were stripped off": "7 executioners were stripped of",
    "the KGB divitions of the republic": "the KGB subdivisions of the republic",
    "the KGB bodies and divitions of the republic": "the KGB bodies and subdivisions of the republic",
    "12 Hitler's collaborators": "12 Nazi accomplices",
    "after bathing": "exiting the bath",
}

SUBS = [
    (re.compile(r"\bdivitions\b"), "subdivisions"),
    (re.compile(r"\bstripped off\b"), "stripped of"),
    (re.compile(r"\bfavorable\b", re.I), "favourable"),
    (re.compile(r"\bfavorably\b", re.I), "favourably"),
]


def patch_row(row: dict) -> bool:
    eng = row.get("entry_eng") or ""
    if not eng:
        return False
    new = EXACT.get(eng)
    if new:
        row["entry_eng"] = new
        return True
    out = eng
    for pattern, repl in SUBS:
        out = pattern.sub(repl, out)
    if out != eng:
        row["entry_eng"] = out
        return True
    return False


def patch_file(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    n = 0
    for block in (data.get("comparison_by_doc") or {}).values():
        rows = block.get("aligned_rows") if isinstance(block, dict) else None
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and patch_row(row):
                n += 1
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return n


def main() -> int:
    targets = [
        ROOT / "data" / "output" / "comparison_results.json",
        ROOT / "docs" / "fixtures" / "comparison_results.json",
    ]
    for path in targets:
        if path.is_file():
            print(f"{path.relative_to(ROOT)}: {patch_file(path)} rows patched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())