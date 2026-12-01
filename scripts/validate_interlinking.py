#!/usr/bin/env python3
"""Report comparison row anchors vs current ingest full text (both languages)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "comparison_json",
        nargs="?",
        default=str(ROOT / "docs" / "fixtures" / "comparison_results.json"),
    )
    parser.add_argument("--fail-threshold", type=int, default=0, help="Exit 1 if more weak pairs.")
    args = parser.parse_args()

    from align.bilingual import build_bilingual_alignments
    from ingest import run as ingest_run

    cfg = json.loads((ROOT / "config" / "pipeline_config.example.json").read_text(encoding="utf-8"))
    comp = json.loads(Path(args.comparison_json).read_text(encoding="utf-8"))
    cbd = comp.get("comparison_by_doc", {})
    docs = ingest_run(cfg, ROOT)
    payload = build_bilingual_alignments(docs, cbd)
    weak = []
    missing_en = []
    missing_ru = []
    for doc_id, doc in (payload.get("by_doc") or {}).items():
        for p in doc.get("passages") or []:
            if p.get("source") != "comparison_row":
                continue
            en = p.get("en") or {}
            ru = p.get("ru") or {}
            if not en.get("found"):
                missing_en.append((doc_id, p.get("row_index"), (p.get("entry_eng") or "")[:72]))
            if not ru.get("found"):
                missing_ru.append((doc_id, p.get("row_index"), (p.get("entry_rus") or "")[:72]))
            if p.get("pair_quality") != "both":
                weak.append(
                    (
                        doc_id,
                        p.get("row_index"),
                        p.get("pair_quality"),
                        (p.get("entry_eng") or "")[:72],
                    )
                )
    print(f"Non-both comparison row anchors: {len(weak)}")
    print(f"Missing EN highlight anchors: {len(missing_en)}")
    print(f"Missing RU highlight anchors: {len(missing_ru)}")
    for w in weak:
        print(" ", w)
    if len(missing_en) > args.fail_threshold:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())