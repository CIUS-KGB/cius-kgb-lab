"""Reading layout for the Document Text Illuminator.

The panels' text content must stay identical to the ingested document text, because
bilingual navigation, places-map links and range highlighting count characters across
the panel's text nodes. These tests pin that invariant and the main layout rules.
"""
import html
import re

from report import _spans_to_html, _tl_layout

SAMPLE = (
    "nv.-2                [Soviet emblem]      46 [39 stricken out]\n          \n\n"
    "Not Secret [manuscript text]. \nSecret [crossed out] \nCopy No. 1\n\n\n\n"
    "On the territory of the Ukrainian SSR, there were 9,901 foreigners from capitalist and developing countries, "
    "most of them in Kyiv.\n"
    "- Diplomats – 3\n All in Kyiv (Secretary-Archivist of the U.S. Embassy).\n\n"
    "Discovery of a Leaflet\nCity of Chernivtsi\n\n"
    " On January 6, 1977, at the regional postal transfer station, during mail sorting, a handwritten leaflet was found.\n"
    "Выполняя решения съезда КПСС и вытекающие из них ус-\nтановки Всесоюзного (май 1986 г.) совещания, требования приказов \n"
    "и указаний КГБ СССР об обеспечении наступательности в борьбе.\n"
)


def _text_of(markup: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def _segment(text: str, phrase: str, row_index: int):
    idx = text.index(phrase)
    row = {
        "llm_category": "Actors",
        "llm_framing": "Ideological Framing (Discrediting)",
        "human_category": "Actors",
        "human_framing": "Ideological Framing (Discrediting)",
        "entry_eng": phrase,
        "entry_rus": "",
    }
    return (idx, len(phrase), phrase, row, row_index)


def test_text_content_is_unchanged():
    accepted = [_segment(SAMPLE, "Ukrainian SSR", 0), _segment(SAMPLE, "Leaflet", 1)]
    markup = _spans_to_html(SAMPLE, accepted, {}, {}, partner_row_indices={0, 1})
    assert _text_of(markup) == SAMPLE


def test_layout_marks():
    layout = _tl_layout(SAMPLE)
    kinds = {kind for (_, _, typ, kind) in layout["marks"] if typ == "br"}
    assert {"hline", "para", "head", "after-head"} <= kinds
    hyphen = [SAMPLE[s:e] for (s, e, typ, _) in layout["marks"] if typ == "hy"]
    assert hyphen == ["-\n"]
    notes = [SAMPLE[s:e] for (s, e, typ, _) in layout["marks"] if typ == "note"]
    assert "[Soviet emblem]" in notes and "[crossed out]" in notes
    headings = [SAMPLE[s:e].strip() for (s, e, _) in layout["headings"]]
    assert headings == ["Discovery of a Leaflet", "City of Chernivtsi"]


def test_soft_wraps_reflow_but_list_lines_stay():
    layout = _tl_layout(SAMPLE)
    breaks = [(s, e) for (s, e, typ, _) in layout["marks"] if typ == "br"]
    wrap_at = SAMPLE.index("приказов \nи указаний") + len("приказов")
    assert not any(s <= wrap_at < e for (s, e) in breaks)  # typed wrap mid-sentence reflows
    list_at = SAMPLE.index("– 3\n") + len("– 3")
    assert any(s <= list_at < e for (s, e) in breaks)  # count line and breakdown stay separate
