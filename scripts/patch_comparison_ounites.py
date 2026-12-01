#!/usr/bin/env python3
"""Align entry_eng OUN members → OUNites where entry_rus uses оунов-/оуновск-."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REPLACEMENTS = [
    (re.compile(r"\bthe OUN members\b", re.I), "the OUNites"),
    (re.compile(r"\bforcing the OUN members\b", re.I), "forcing the OUNites"),
    (re.compile(r"\bactive OUN members\b", re.I), "active OUNites"),
    (re.compile(r"\bestablished by OUN members\b", re.I), "established by OUNites"),
    (re.compile(r"\bregarded by OUN members\b", re.I), "regarded by OUNites"),
    (re.compile(r"\bcompromise OUN members\b", re.I), "compromise OUNites"),
    (re.compile(r"\bdiscredit OUN members\b", re.I), "discredit OUNites"),
    (re.compile(r"\bconducted by OUN members\b", re.I), "conducted by OUNites"),
    (re.compile(r"\baimed at discrediting OUN members\b", re.I), "aimed at discrediting OUNites"),
    (
        re.compile(r"\bexposing the cooperation of the OUN members\b", re.I),
        "exposing the cooperation of OUNites",
    ),
    (re.compile(r"\bcooperation of the OUN members\b", re.I), "cooperation of OUNites"),
    (re.compile(r"\bKleiner urged the OUN members\b", re.I), "Kleiner urged the OUNites"),
    (re.compile(r"\bOn June 5, OUN members\b", re.I), "On June 5, OUNites"),
    (re.compile(r"\bAt the same time, the OUN members\b", re.I), "At the same time, the OUNites"),
    (re.compile(r"\bforcing the OUN members\b", re.I), "forcing the OUNites"),
    (re.compile(r"\bthe OUN members\b", re.I), "the OUNites"),
    (re.compile(r"\bOUN members\b", re.I), "OUNites"),
]


def rus_is_ounite_slur(rus: str) -> bool:
    r = (rus or "").lower().replace("ё", "е")
    if "членов оун" in r or "члены оун" in r or "рядовых членов оун" in r:
        return False
    return "оунов" in r or "оуновск" in r


def fix_entry_eng(eng: str, rus: str) -> tuple[str, bool]:
    if not eng or not rus_is_ounite_slur(rus):
        return eng, False
    out = eng
    changed = False
    for pattern, repl in REPLACEMENTS:
        new, n = pattern.subn(repl, out)
        if n:
            out = new
            changed = True
    return out, changed


def patch_comparison_json(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    count = 0
    for doc_rows in (data.get("comparison_by_doc") or {}).values():
        if isinstance(doc_rows, dict):
            rows = doc_rows.get("rows") or doc_rows.get("aligned_rows") or []
        else:
            rows = doc_rows
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            eng = row.get("entry_eng") or ""
            rus = row.get("entry_rus") or ""
            new_eng, changed = fix_entry_eng(eng, rus)
            if changed and new_eng != eng:
                row["entry_eng"] = new_eng
                count += 1
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return count


def refresh_documents_in_json(path: Path) -> None:
    sys.path.insert(0, str(ROOT))
    cfg = json.loads((ROOT / "config" / "pipeline_config.example.json").read_text(encoding="utf-8"))
    from ingest import run as ingest_run

    fresh = {d["document_id"]: d for d in ingest_run(cfg, ROOT)}
    data = json.loads(path.read_text(encoding="utf-8"))
    docs = data.get("documents")
    if not isinstance(docs, list):
        return
    for doc in docs:
        did = doc.get("document_id")
        if did in fresh:
            for key in ("raw_text", "raw_text_en", "display_name", "short_title", "bibliographic_title"):
                if key in fresh[did]:
                    doc[key] = fresh[did][key]
    data["documents"] = docs
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    targets = [
        ROOT / "data" / "output" / "comparison_results.json",
        ROOT / "docs" / "fixtures" / "comparison_results.json",
    ]
    total = 0
    for path in targets:
        if path.is_file():
            refresh_documents_in_json(path)
            n = patch_comparison_json(path)
            print(f"{path.relative_to(ROOT)}: {n} rows updated (+ documents refreshed from ingest)")
            total += n
    log = ROOT / "local" / "translation_transcription_changelog.md"
    if log.parent.exists() or True:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as f:
            f.write(f"\n## comparison JSON OUNites ({total} row patches)\n")
            f.write("- entry_eng: OUN members → OUNites when entry_rus has оунов-/оуновск- (not членов ОУН)\n")
            f.write("- documents[].raw_text_en refreshed from dev translations\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())