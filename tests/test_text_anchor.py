"""Tests for EN/RU text anchoring in full documents."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from report.text_anchor import anchor_side
from collections import defaultdict


def test_ellipsis_slice_finds_intervening_text():
    full = "we prepared and, through operational channels, twice republished and distributed the book"
    row = {"entry_eng": "we prepared [...] twice republished and distributed"}
    next_occ: dict = defaultdict(int)
    side = anchor_side(full, row, "entry_eng", next_occ)
    assert side["found"]
    assert "prepared" in full[side["start"] : side["end"]]
    assert "distributed" in full[side["start"] : side["end"]]