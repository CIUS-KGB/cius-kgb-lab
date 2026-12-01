"""
Report module: build HTML from comparison results, document list, taxonomy, i18n.
Output: write report file(s) to output dir.
Glossary definitions are always loaded from Categories Explained.html when available.
"""
import copy
import html as html_module
import json
import re
import shutil
import sys
import unicodedata
from pathlib import Path
from urllib.parse import quote
from collections import defaultdict
from typing import Dict, List, Any, Tuple, Optional, Set

from ingest import _find_original_pdf, _sanitize_pdf_root_rel

from config.taxonomy_categories import (
    GROUND_TRUTH_CONTENT_CATEGORY_REDIRECT,
    canonical_content_category_id,
    display_content_category_for_ui,
    display_framing_for_ui,
    filter_content_categories_for_taxonomy,
    normalize_comparison_by_doc,
    restrict_content_categories_to_allowed_ids,
    restrict_framing_strategies_to_allowed_ids,
    scrub_retired_multiword_category_labels,
)

from .viz_lab_html import per_document_viz_section as _per_document_viz_section
from .viz_lab_html import viz_lab_visualizations_section as _viz_lab_visualizations_section

# Project root (report/__init__.py -> parent's parent)
_REPORT_ROOT = Path(__file__).resolve().parent.parent
_LOGO_DIRS = (
    _REPORT_ROOT / "dev" / "Logos",
    _REPORT_ROOT / "docs" / "fixtures",
)
# Footer order: CIUS → University of Alberta → SBU / SSA archive
_PARTNER_LOGOS: List[Tuple[str, str, str]] = [
    ("CIUS_Logo_RGB_Blue_EngUkr.png", "Canadian Institute of Ukrainian Studies", "cius"),
    ("UA_Logo.png", "University of Alberta", "ualberta"),
    (
        "SSA_Archive_Logo.png",
        "Sectoral State Archive of the Security Service of Ukraine",
        "sbu",
    ),
]
_CUIS_LOGO_REPORT_NAME = "CIUS_Logo_RGB_Blue_EngUkr.png"


def _resolve_partner_logo_src(filename: str) -> Optional[Path]:
    for base in _LOGO_DIRS:
        path = base / filename
        if path.is_file():
            return path
    return None


def _copy_partner_logos_for_report(out_dir: Path) -> List[Tuple[str, str, str]]:
    """Copy partner logos beside generated HTML; return [(filename, alt, slug), ...] that succeeded."""
    copied: List[Tuple[str, str, str]] = []
    for filename, alt, slug in _PARTNER_LOGOS:
        src = _resolve_partner_logo_src(filename)
        if src is None:
            continue
        try:
            shutil.copy2(src, out_dir / filename)
        except OSError:
            continue
        copied.append((filename, alt, slug))
    return copied


def _copy_cuis_logo_for_report(out_dir: Path) -> Optional[str]:
    """Copy CIUS logo beside generated HTML; return filename for use as img src, or None."""
    src = _resolve_partner_logo_src(_CUIS_LOGO_REPORT_NAME)
    if src is None:
        return None
    try:
        shutil.copy2(src, out_dir / _CUIS_LOGO_REPORT_NAME)
    except OSError:
        return None
    return _CUIS_LOGO_REPORT_NAME


def _partner_logos_footer_html(logos: List[Tuple[str, str, str]]) -> str:
    """Bottom page bar: CIUS → University of Alberta → SBU, sized for legibility."""
    if not logos:
        return ""
    imgs = "".join(
        f'<img class="site-partner-footer-logo site-partner-footer-logo--{html_module.escape(slug, quote=True)}" '
        f'src="{html_module.escape(src, quote=True)}" '
        f'alt="{html_module.escape(alt)}" loading="lazy" decoding="async"/>'
        for src, alt, slug in logos
    )
    return (
        '<footer class="site-partner-footer" role="contentinfo">'
        '<div class="site-partner-footer-inner" aria-label="Partner institutions">'
        f"{imgs}"
        "</div>"
        "</footer>"
    )


def _write_html_parts(path: Path, parts: List[str]) -> None:
    """Write large HTML reports without building one giant in-memory string (Windows-safe)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        for i, part in enumerate(parts):
            if i:
                f.write("\n")
            f.write(part)
    try:
        if path.exists():
            path.unlink()
        tmp.replace(path)
    except OSError:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            for i, part in enumerate(parts):
                if i:
                    f.write("\n")
                f.write(part)
        try:
            tmp.unlink(missing_ok=True)
        except TypeError:
            if tmp.exists():
                tmp.unlink()


def _load_allowed_taxonomy_ids_from_json(config: Dict[str, Any]) -> Tuple[frozenset, frozenset]:
    """Strict allowlists from taxonomy.json (project baseline categories / framings only)."""
    tax_cfg = config.get("taxonomy")
    rel = "config/taxonomy.json"
    if isinstance(tax_cfg, dict) and tax_cfg.get("path"):
        rel = tax_cfg["path"]
    path = _REPORT_ROOT / rel
    if not path.exists():
        return frozenset(), frozenset()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return frozenset(), frozenset()
    cats = frozenset(c["id"] for c in data.get("content_categories", []) if c.get("id"))
    frams = frozenset(x["id"] for x in data.get("framing_strategies", []) if x.get("id"))
    return cats, frams


def _report_category_colour(raw: Optional[str], colours: Dict[str, str]) -> str:
    """Colour for LLM/Human category chips and doc-entry spans; deprecated/unknown → muted gray."""
    if not raw or not raw.strip():
        return "#888888"
    folded = display_content_category_for_ui(raw.strip())
    cid = canonical_content_category_id(folded)
    if not cid:
        return "#888888"
    return colours.get(cid, "#888888")


def _normalize_framing_label(t: str) -> str:
    return display_framing_for_ui(t) if t else ""


def _report_framing_colour(fram: Optional[str], colours: Dict[str, str]) -> str:
    """Framing chip colour; normalizes Generic variants to taxonomy id."""
    if not fram or not str(fram).strip():
        return "#333"
    raw = str(fram).strip()
    n = _normalize_framing_label(raw)
    return colours.get(n, colours.get(raw, "#333"))


def _hex_to_rgba_css(hex_col: str, alpha: float = 0.18) -> str:
    """Tint pill backgrounds from a #RRGGBB colour (comparison table chips)."""
    if not hex_col or not isinstance(hex_col, str):
        return f"rgba(136,136,136,{alpha})"
    h = hex_col.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        return f"rgba(136,136,136,{alpha})"
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return f"rgba(136,136,136,{alpha})"
    return f"rgba({r},{g},{b},{alpha})"


def _taxonomy_id_from_axis_raw(raw: str, *, framing: bool) -> str:
    """Resolve stored category/framing label to taxonomy id for definition popovers."""
    if not raw or not str(raw).strip():
        return ""
    if framing:
        return _normalize_framing_label(str(raw).strip())
    folded = display_content_category_for_ui(str(raw).strip())
    return canonical_content_category_id(folded) or folded


def _comparison_taxonomy_trigger_html(
    inner_html: str,
    *,
    raw: str,
    framing: bool,
    title: str = "Click for definition",
) -> str:
    """Wrap comparison-table label markup in a button that opens the taxonomy definition popover."""
    tax_id = _taxonomy_id_from_axis_raw(raw, framing=framing)
    if not tax_id:
        return inner_html
    esc_id = html_module.escape(tax_id, quote=True)
    kind = "framing" if framing else "category"
    esc_title = html_module.escape(title, quote=True)
    return (
        f'<button type="button" class="comparison-taxonomy-trigger" '
        f'data-taxonomy-id="{esc_id}" data-taxonomy-kind="{kind}" '
        f'title="{esc_title}" aria-label="{esc_title}">'
        f"{inner_html}</button>"
    )


def _comparison_taxonomy_pill_html(
    *,
    disp_esc: str,
    raw: str,
    hex_col: str,
    bg_css: str,
    pill_cls: str,
    framing: bool,
) -> str:
    pill = (
        f'<span class="{pill_cls}" style="border-color:{hex_col};color:{hex_col};background:{bg_css}">'
        f"{disp_esc}</span>"
    )
    return _comparison_taxonomy_trigger_html(pill, raw=raw, framing=framing)


def _comparison_axis_cell_html(
    *,
    match: bool,
    llm_disp: str,
    human_disp: str,
    llm_raw: str,
    human_raw: str,
    colour_map: Dict[str, str],
    framing: bool,
    expert_compare: bool = False,
) -> str:
    """Category or framing column.

    When ``expert_compare`` (Experiment A vs expert GT): always show LLM and Expert labels side by side.
    Otherwise (e.g. Experiment B): model as primary pill; expert/annotator human line only on mismatch.
    """
    llm_disp_esc = html_module.escape(llm_disp)
    human_disp_esc = html_module.escape(human_disp) if (human_disp or "").strip() else "\u2014"
    if framing:
        llm_hex = _report_framing_colour(llm_raw, colour_map)
        human_hex = _report_framing_colour(human_raw, colour_map)
        pill_cls = "comparison-pill comparison-pill-fram"
    else:
        llm_hex = _report_category_colour(llm_raw, colour_map)
        human_hex = _report_category_colour(human_raw, colour_map)
        pill_cls = "comparison-pill comparison-pill-cat"
    if expert_compare:
        llm_bg = _hex_to_rgba_css(llm_hex, 0.17)
        hum_bg = _hex_to_rgba_css(human_hex, 0.17)
        llm_pill = _comparison_taxonomy_pill_html(
            disp_esc=llm_disp_esc,
            raw=llm_raw,
            hex_col=llm_hex,
            bg_css=llm_bg,
            pill_cls=pill_cls,
            framing=framing,
        )
        human_pill = _comparison_taxonomy_pill_html(
            disp_esc=human_disp_esc,
            raw=human_raw,
            hex_col=human_hex,
            bg_css=hum_bg,
            pill_cls=pill_cls,
            framing=framing,
        )
        return (
            '<div class="comparison-axis-cell comparison-axis-expert-pair">'
            '<div class="comparison-side-line"><strong><span data-i18n="comparison_model_side_short">AI</span>:</strong> '
            f"{llm_pill}</div>"
            '<div class="comparison-side-line"><strong><span data-i18n="comparison_expert_side_short">Human</span>:</strong> '
            f"{human_pill}</div></div>"
        )
    bg = _hex_to_rgba_css(llm_hex, 0.17)
    pill = _comparison_taxonomy_pill_html(
        disp_esc=llm_disp_esc,
        raw=llm_raw,
        hex_col=llm_hex,
        bg_css=bg,
        pill_cls=pill_cls,
        framing=framing,
    )
    if match:
        return f'<div class="comparison-axis-cell">{pill}</div>'
    human_inner = (
        f'<span class="comparison-human-value" style="color:{human_hex}">{human_disp_esc}</span>'
    )
    human_value = _comparison_taxonomy_trigger_html(
        human_inner, raw=human_raw, framing=framing
    )
    note = (
        f'<div class="comparison-annotator-ref"><span class="comparison-annotator-tag" '
        f'data-i18n="comparison_human_side_short">Human</span>'
        f'<span class="comparison-annotator-sep">·</span>'
        f"{human_value}</div>"
    )
    return f'<div class="comparison-axis-cell">{pill}{note}</div>'


# Fallback palette for categories/framings that have no colour assigned (#333 or missing)
_DEFAULT_PALETTE = [
    "#6366f1", "#ec4899", "#84cc16", "#0ea5e9", "#a855f7", "#22c55e",
    "#eab308", "#64748b", "#06b6d4", "#d946ef", "#78716c", "#fb923c",
    "#2dd4bf", "#c084fc", "#4ade80",
]
_DEFAULT_VIZ_EXPERIMENT_LABELS = ("Human Segmented", "AI Segmented")

_DOCUMENT_TEXT_LEGEND_NOTE_EN = """<div class="legend-narrative-prose"><p><strong>Specific Details</strong> (background wash) and <strong>Ideological Layers</strong> (text colour) use the swatches above; leave both on <strong>None</strong> for neutral body text.</p></div>"""

_DOCUMENT_TEXT_LEGEND_NOTE_UK = """<div class="legend-narrative-prose"><p><strong>Конкретна деталь</strong> (фон) та <strong>ідеологічний шар</strong> (колір тексту) беруть кольори зі смужок вище; для нейтрального тексту лишіть обидва на <strong>«Немає»</strong>.</p></div>"""


def _nav_label(doc: Dict[str, Any]) -> str:
    """Short label for sidebar, tabs, charts, glossary chrome. Document page title uses ``bibliographic_title`` when set."""
    did = str(doc.get("document_id", "") or "")
    return str(doc.get("short_title") or doc.get("display_name") or did)


# UI translations: en (English), uk (Ukrainian)
_UI_TRANSLATIONS = {
    "site_title": {"en": "KGB and the Ukrainian Diaspora", "uk": "KGB and the Ukrainian Diaspora"},
    "declassified": {"en": "Declassified", "uk": "Розсекречено"},
    "home": {"en": "Research Lab", "uk": "Дослідницька лабораторія"},
    "intro_landing_link": {"en": "Introduction", "uk": "Вступ"},
    "intro_capabilities_heading": {"en": "What you can do here", "uk": "Що ви можете зробити"},
    "intro_cap_a": {
        "en": "Compare how human experts and AI classified the same passages in each document's Human vs AI Comparison Table, including agreement and disagreement on specific details and ideological layers.",
        "uk": "Порівнюйте, як експерти та ШІ класифікували ті самі уривки в таблиці «Людина проти ШІ» в кожному документі, зокрема збіги та розходження щодо конкретних деталей і ідеологічних шарів.",
    },
    "intro_cap_b": {
        "en": "Use the Document Text Illuminator to read English and Russian side by side, highlight segments by category or framing, and search within a file.",
        "uk": "Користуйтеся Ілюмінатором тексту: англійська та російська поруч, підсвітка сегментів за категорією чи фреймінгом і пошук у файлі.",
    },
    "intro_cap_c": {
        "en": "On All Documents, explore corpus-wide charts, the places map, shared terms, and the framework that explains how passages are classified.",
        "uk": "На сторінці «Усі документи» переглядайте графіки по корпусу, карту місць, спільні терміни та пояснення, як класифікують уривки.",
    },
    "intro_cap_d": {
        "en": "Open any single document for its own illuminator, comparison table, visualizations, and Independent AI Assessment.",
        "uk": "Відкрийте окремий документ: ілюмінатор, таблиця порівняння, візуалізації та незалежна оцінка ШІ.",
    },
    "intro_cap_e": {
        "en": "View the Independent AI Assessment in a document when you want passages the model coded on its own, without a paired expert row in the comparison table.",
        "uk": "Переглядайте «Незалежну оцінку ШІ» в документі, коли потрібні уривки, які модель розмітила самостійно, без парного рядка експерта в таблиці порівняння.",
    },
    "intro_video_heading": {"en": "How to use this site (video)", "uk": "Як користуватися сайтом (відео)"},
    "intro_video_note": {"en": "A short walkthrough of the site layout and main analytical tools.", "uk": "Короткий огляд структури сайту та основних аналітичних інструментів."},
    "intro_reading_list_heading": {"en": "Selected Reading List", "uk": "Вибраний список літератури"},
    "intro_cap_f": {"en": "Suggest alternative labels from comparison rows via the “+” button (in-page modal); suggestions are saved in the browser and can be exported as JSON.", "uk": "Альтернативні мітки з таблиці порівняння: кнопка «+»: модальне вікно; пропозиції зберігаються в браузері й експортуються як JSON."},
    "intro_vozmezdie_title": {"en": "KGB and the Ukrainian Diaspora: Operation Vozmezdie", "uk": "KGB and the Ukrainian Diaspora: Operation Vozmezdie"},
    "intro_vozmezdie_welcome": {"en": "Welcome to the Vozmezdie Files", "uk": "Welcome to the Vozmezdie Files"},
    "intro_vozmezdie_p1": {"en": "This site presents a small selection of declassified documents from the former KGB archives of the Ukrainian SSR. KGB, or Komitet Gosudarstvennoi Bezopasnosti, translates as the State Security Committee and is commonly referred to in English as the Soviet security services.", "uk": "This site presents a small selection of declassified documents from the former KGB archives of the Ukrainian SSR. KGB, or Komitet Gosudarstvennoi Bezopasnosti, translates as the State Security Committee and is commonly referred to in English as the Soviet security services."},
    "intro_vozmezdie_p2": {"en": "The files gathered here reveal how the Soviet security services monitored, described, and sought to undermine the Ukrainian diaspora in North America.", "uk": "The files gathered here reveal how the Soviet security services monitored, described, and sought to undermine the Ukrainian diaspora in North America."},
    "intro_vozmezdie_p3": {"en": "As part of its broader effort to construct a single Soviet nation from the many peoples brought under Russian imperial and later Soviet rule, the USSR systematically suppressed dissent and resistance to this effort. Formed in North America before the establishment of the Soviet Union in 1922, the Ukrainian diaspora continued to advocate for an independent and sovereign Ukraine throughout the twentieth century. Soviet authorities increasingly viewed pro-independent Ukrainian diaspora activities as a threat to Soviet domestic stability and foreign policy.", "uk": "As part of its broader effort to construct a single Soviet nation from the many peoples brought under Russian imperial and later Soviet rule, the USSR systematically suppressed dissent and resistance to this effort. Formed in North America before the establishment of the Soviet Union in 1922, the Ukrainian diaspora continued to advocate for an independent and sovereign Ukraine throughout the twentieth century. Soviet authorities increasingly viewed pro-independent Ukrainian diaspora activities as a threat to Soviet domestic stability and foreign policy."},
    "intro_vozmezdie_p4": {"en": "Following the Second World War and the displacement of hundreds of thousands of Ukrainians who refused repatriation to the USSR, resistance to Soviet rule in Western Ukraine continued. As a result, Soviet surveillance and operational activities targeting Ukrainians abroad intensified. Some of these operations were conducted under the code name Vozmezdie.", "uk": "Following the Second World War and the displacement of hundreds of thousands of Ukrainians who refused repatriation to the USSR, resistance to Soviet rule in Western Ukraine continued. As a result, Soviet surveillance and operational activities targeting Ukrainians abroad intensified. Some of these operations were conducted under the code name Vozmezdie."},
    "intro_vozmezdie_p5": {"en": "Through this operation, the KGB sought to undermine émigré organizations, discredit institutions of Ukrainian studies abroad, and weaken public commemoration of the Holodomor. The Canadian Institute of Ukrainian Studies at the University of Alberta also appears in these files.", "uk": "Through this operation, the KGB sought to undermine émigré organizations, discredit institutions of Ukrainian studies abroad, and weaken public commemoration of the Holodomor. The Canadian Institute of Ukrainian Studies at the University of Alberta also appears in these files."},
    "intro_vozmezdie_p6": {"en": "The sixteen documents presented on this site date primarily from the early 1980s and originate from a single archival fond held at the HDA SBU archive in Ukraine. Each document appears in the original Russian alongside an English translation, with the two texts aligned for parallel reading. We invite you to explore both the documents themselves and the analytical tools developed as part of this project.", "uk": "The sixteen documents presented on this site date primarily from the early 1980s and originate from a single archival fond held at the HDA SBU archive in Ukraine. Each document appears in the original Russian alongside an English translation, with the two texts aligned for parallel reading. We invite you to explore both the documents themselves and the analytical tools developed as part of this project."},
    "intro_vozmezdie_p7": {"en": "This site represents an opening step in a broader CIUS initiative that critically re-reads the language of the KGB archives and examines how that language continues to shape contemporary understandings of the people, events, and histories it claimed to describe. Rather than treating archival language as neutral evidence, the project approaches it as part of a broader system of Soviet ideological and epistemic production.", "uk": "This site represents an opening step in a broader CIUS initiative that critically re-reads the language of the KGB archives and examines how that language continues to shape contemporary understandings of the people, events, and histories it claimed to describe. Rather than treating archival language as neutral evidence, the project approaches it as part of a broader system of Soviet ideological and epistemic production."},
    "intro_vozmezdie_p8": {"en": "Read on. Explore the files. To learn more about the project and the questions guiding this work, follow the link below to our article and selected reading list.", "uk": "Read on. Explore the files. To learn more about the project and the questions guiding this work, follow the link below to our article and selected reading list."},
    "intro_team_heading": {"en": "Team of the Project", "uk": "Команда проєкту"},
    "intro_team_natalia": {
        "en": "Natalia Khanenko-Friesen, Principal Investigator. Canadian Institute of Ukrainian Studies (CIUS), University of Alberta, Edmonton.",
        "uk": "Natalia Khanenko-Friesen, Principal Investigator. Canadian Institute of Ukrainian Studies (CIUS), University of Alberta, Edmonton.",
    },
    "intro_team_andriy": {
        "en": "Andriy Kohut, Director. Sectoral State Archive of the Security Service of Ukraine (HDA SBU), Kyiv.",
        "uk": "Andriy Kohut, Director. Sectoral State Archive of the Security Service of Ukraine (HDA SBU), Kyiv.",
    },
    "intro_team_larysa": {
        "en": "Larysa Bilous, Research Associate and Project Coordinator. CIUS, University of Alberta, Edmonton.",
        "uk": "Larysa Bilous, Research Associate and Project Coordinator. CIUS, University of Alberta, Edmonton.",
    },
    "intro_team_sean": {
        "en": "Sean Lis, Graduate Research Assistant. CIUS, University of Alberta, Edmonton.",
        "uk": "Sean Lis, Graduate Research Assistant. CIUS, University of Alberta, Edmonton.",
    },
    "intro_cite_heading": {"en": "Citing this project", "uk": "Citing this project"},
    "intro_cite_p1": {
        "en": "This site is a research publication of the Canadian Institute of Ukrainian Studies. If you draw on the documents, the translations, or the analytical categories presented here, please cite the project, and the individual document where you refer to one.",
        "uk": "This site is a research publication of the Canadian Institute of Ukrainian Studies. If you draw on the documents, the translations, or the analytical categories presented here, please cite the project, and the individual document where you refer to one.",
    },
    "intro_cite_project_h": {"en": "The project as a whole", "uk": "The project as a whole"},
    "intro_cite_project_entry": {
        "en": "Khanenko-Friesen, Natalia, Larysa Bilous, Andriy Kohut, and Sean Lis. <em>KGB and the Ukrainian Diaspora: Operation Vozmezdie</em>. Edmonton: Canadian Institute of Ukrainian Studies, University of Alberta, 2026. <a href=\"https://cius-kgb.com\">https://cius-kgb.com</a>.",
        "uk": "Khanenko-Friesen, Natalia, Larysa Bilous, Andriy Kohut, and Sean Lis. <em>KGB and the Ukrainian Diaspora: Operation Vozmezdie</em>. Edmonton: Canadian Institute of Ukrainian Studies, University of Alberta, 2026. <a href=\"https://cius-kgb.com\">https://cius-kgb.com</a>.",
    },
    "intro_cite_doc_h": {"en": "An individual document", "uk": "An individual document"},
    "intro_cite_doc_entry": {
        "en": "\"Memorandum, October 1985: Active Measures against the OUN ('Vozmezdie').\" <em>KGB and the Ukrainian Diaspora: Operation Vozmezdie</em>. Canadian Institute of Ukrainian Studies, University of Alberta, 2026. Accessed 22 September 2026. [document URL].",
        "uk": "\"Memorandum, October 1985: Active Measures against the OUN ('Vozmezdie').\" <em>KGB and the Ukrainian Diaspora: Operation Vozmezdie</em>. Canadian Institute of Ukrainian Studies, University of Alberta, 2026. Accessed 22 September 2026. [document URL].",
    },
    "intro_cite_p2": {
        "en": "The original records are held at the Sectoral State Archive of the Security Service of Ukraine (HDA SBU) in Kyiv. If you quote the Russian original, give the archival reference together with the reference to this site. The English translations, the category tables, and the comparison of human and machine coding were produced by the project team and should be attributed to it.",
        "uk": "The original records are held at the Sectoral State Archive of the Security Service of Ukraine (HDA SBU) in Kyiv. If you quote the Russian original, give the archival reference together with the reference to this site. The English translations, the category tables, and the comparison of human and machine coding were produced by the project team and should be attributed to it.",
    },
    "intro_cite_p3": {
        "en": "Quotation for research and teaching is welcome with attribution. For reuse of larger portions, or to tell us how you have used the material, please write to us through the feedback form.",
        "uk": "Quotation for research and teaching is welcome with attribution. For reuse of larger portions, or to tell us how you have used the material, please write to us through the feedback form.",
    },
    "intro_open_lab_heading": {"en": "Open the Research Lab", "uk": "Відкрити дослідницьку лабораторію"},
    "intro_go_lab_btn": {"en": "Open Research Lab", "uk": "Відкрити дослідницьку лабораторію"},
    "intro_go_docs_btn": {"en": "Individual Documents", "uk": "Окремі документи"},
    "intro_jump_glossary_btn": {"en": "Jump to glossary", "uk": "Перейти до глосарію"},
    "intro_open_lab_note": {"en": "Switch to the Research Lab tab for charts, maps, and the glossary at the bottom of that page.", "uk": "Перейдіть на вкладку лабораторії для діаграм, карти та глосарія внизу сторінки."},
    "intro_tools_heading": {"en": "Ways to interact with the data", "uk": "Як працювати з даними"},
    "intro_tools_lead": {"en": "Each capability lives in this Research Lab unless noted. Combine close reading with corpus-level patterns.", "uk": "Можливості нижче доступні в цій лабораторії. Поєднуйте читання тексту з оглядом корпусу."},
    "intro_tool_doc_tag": {"en": "Document tabs", "uk": "Вкладки документів"},
    "intro_tool_doc_h": {"en": "Document Text Illuminator", "uk": "Ілюмінатор тексту документа"},
    "intro_tool_doc_p": {"en": "The Document Text Illuminator shows aligned English and Russian segments in independently scrollable panels, with search and filters by category and framing. Toggle stacked or side-by-side layout.", "uk": "Ілюмінатор тексту документа показує вирівняні англійські й російські сегменти в окремих панелях з незалежним прокручуванням, пошуком і фільтрами за категорією та фреймінгом."},
    "intro_tool_compare_tag": {"en": "Same tab", "uk": "Та сама вкладка"},
    "intro_tool_compare_h": {"en": "Expert reference vs AI labels", "uk": "Еталон експерта проти міток ШІ"},
    "intro_tool_compare_p": {"en": "Each row pairs expert reference labels with AI labels on the same expert-drawn passage; click a section number to open the Document Text Illuminator there. Export aligned comparison as JSON where enabled.", "uk": "У кожному рядку еталон експерта поруч із мітками ШІ на тому самому експертному уривку; клік по номеру розділу відкриває Ілюмінатор. Експорт JSON за підтримки."},
    "intro_tool_viz_tag": {"en": "Research Lab", "uk": "Лабораторія"},
    "intro_tool_viz_h": {"en": "Corpus visualizations", "uk": "Візуалізації корпусу"},
    "intro_tool_viz_p": {"en": "Word clouds, category and framing distributions, agreement summaries, mismatch views, and charts tied to loaded documents.", "uk": "Хмари слів, розподіли категорій і фреймінгу, узгодженість, невідповідності та діаграми за документами."},
    "intro_tool_map_tag": {"en": "Research Lab", "uk": "Лабораторія"},
    "intro_tool_map_h": {"en": "Places map", "uk": "Карта місць"},
    "intro_tool_map_p": {"en": "Geocoded locations when place data is present; explore mentions from the map.", "uk": "Геокодування за наявності даних; перегляд згадок з карти."},
    "intro_tool_gloss_tag": {"en": "Bottom of Lab", "uk": "Низ лабораторії"},
    "intro_tool_gloss_h": {"en": "Glossary and terms", "uk": "Глосарій і терміни"},
    "intro_tool_gloss_p": {"en": "Taxonomy definitions plus corpus terms, search (including regex), document filter, and links to segment anchors.", "uk": "Визначення таксономії та терміни корпусу, пошук (regex), фільтр документів і посилання на сегменти."},
    "intro_tool_tax_tag": {"en": "Intro & Lab", "uk": "Вступ і лабораторія"},
    "intro_tool_tax_h": {"en": "Taxonomy reference", "uk": "Довідка таксономії"},
    "intro_tool_tax_p": {"en": "Collapsible reference on how categories and framing are qualified, drawn from Categories Explained.", "uk": "Згортний блок про кваліфікацію категорій і фреймінгу на основі Categories Explained."},
    "intro_tool_suggest_tag": {"en": "Comparison rows", "uk": "Рядки порівняння"},
    "intro_tool_suggest_h": {"en": "Label suggestions", "uk": "Пропозиції міток"},
    "intro_tool_suggest_p": {"en": "In-page modal from the “+” control: propose alternate labels; persist in the browser and download JSON.", "uk": "Модальне вікно через «+»: альтернативні мітки; збереження в браузері та завантаження JSON."},
    "intro_tool_ui_tag": {"en": "Throughout", "uk": "Усюди"},
    "intro_tool_ui_h": {"en": "UI language & typing", "uk": "Мова інтерфейсу й введення"},
    "intro_tool_ui_p": {"en": "English / Ukrainian toggle where available. Popup Cyrillic keyboard (Ukrainian layout; Russian letters ё ы э ъ on the bottom row) on search fields without switching OS layouts.", "uk": "Перемикач EN/UK де доступно. Спливаюча кирилична клавіатура (українська розкладка; літери ё ы э ъ на нижньому ряду) у полях пошуку."},
    "intro_framework_heading": {"en": "Analytical framework", "uk": "Аналітична рамка"},
    "intro_framework_visual_title": {"en": "Vozmezdie analytical framework", "uk": "Аналітична рамка Vozmezdie"},
    "intro_fw_specific_label": {"en": "Specific Details", "uk": "Конкретні деталі"},
    "intro_fw_specific_sub": {"en": "Content data · categories", "uk": "Контентні дані · категорії"},
    "intro_fw_ideo_label": {"en": "Ideological Layers", "uk": "Ідеологічні шари"},
    "intro_fw_ideo_sub": {"en": "Language data · framing", "uk": "Мовні дані · фреймінг"},
    "intro_seg_band_label": {"en": "Segmentation in comparisons", "uk": "Сегментація в порівняннях"},
    "intro_seg_human_title": {"en": "Human Segmented", "uk": "Людина-сегментація"},
    "intro_seg_human_desc": {
        "en": "Slices follow the expert reference: each segment lines up with the same paragraph boundaries the human analysts used.",
        "uk": "Зрізи збігаються з експертним еталоном: кожен сегмент має ті самі межі абзаців, що й у людських аналітиків.",
    },
    "intro_seg_ai_title": {"en": "Independent AI Assessment", "uk": "Незалежна оцінка ШІ"},
    "intro_seg_ai_desc": {
        "en": "The model draws its own spans first, then assigns labels. Row counts and alignment therefore need not match the expert-drawn pass.",
        "uk": "Спочатку модель сама будує проміжки, потім ставить мітки. Тож кількість рядків і вирівнювання можуть не збігатися з людинним прогоном.",
    },
    "intro_seg_vs": {"en": "vs", "uk": "проти"},
    "analysis_by_head": {"en": "Analysis by", "uk": "Аналіз за"},
    "comparison_run_head": {"en": "Comparison run", "uk": "Прогін порівняння"},
    "colour_by_select_title": {"en": "Whose labels tint each segment", "uk": "Чиї мітки фарбують кожен сегмент"},
    "analysis_by_ai_run_hint": {
        "en": "This pass uses AI-drawn slices only; switch Comparison run to expert-drawn passages (Human Segmented) to compare AI labels with expert reference labels on the same slices.",
        "uk": "Цей прогін використовує лише зрізи моделі; перемкніть прогін порівняння на експертні межі («Людина-сегментація»), щоб порівняти мітки ШІ з еталоном на тих самих уривках.",
    },
    "viz_standalone_full_report": {"en": "Open full Research Lab", "uk": "Відкрити повну дослідницьку лабораторію"},
    "viz_standalone_subtitle": {"en": "Single-chart view. Language and chart choice sync with the main lab when possible.", "uk": "Окремий перегляд діаграми. Мова та вибір графіка синхронізуються з основною лабораторією за можливості."},
    "navigation": {"en": "Navigation", "uk": "Навігація"},
    "documents": {"en": "Reading Room", "uk": "Читальня"},
    "doc_nav_prev": {"en": "Previous document", "uk": "Попередній документ"},
    "doc_nav_next": {"en": "Next document", "uk": "Наступний документ"},
    "reference": {"en": "Reference", "uk": "Довідка"},
    "glossary": {"en": "Glossary", "uk": "Глосарій"},
    "accuracy_stats": {"en": "Accuracy stats", "uk": "Статистика точності"},
    "category_accuracy": {"en": "Specific-detail accuracy", "uk": "Точність конкретних деталей"},
    "framing_accuracy": {"en": "Ideological-layer accuracy", "uk": "Точність ідеологічних шарів"},
    "both_match": {"en": "Both Match", "uk": "Обидва збіги"},
    "document_text_view": {"en": "Document Text Illuminator", "uk": "Ілюмінатор тексту документа"},
    "doc_quick_nav_label": {"en": "Jump to section:", "uk": "Перейти до розділу:"},
    "doc_jump_pdf": {"en": "PDF scan", "uk": "PDF-скан"},
    "doc_jump_text": {"en": "Text illuminator", "uk": "Ілюмінатор тексту"},
    "doc_jump_compare": {"en": "Expert vs AI comparison", "uk": "Порівняння експерт vs ШІ"},
    "reader_layout_split": {"en": "Side-by-side", "uk": "Поруч"},
    "reader_layout_stacked": {"en": "Stacked", "uk": "Стовпчиком"},
    "viz_open_new_tab": {"en": "Open this chart in new tab", "uk": "Відкрити цю діаграму в новій вкладці"},
    "comparison_table": {
        "en": "Human-led vs AI-led Analysis — Comparison Table",
        "uk": "Аналіз за людиною проти ШІ — таблиця порівняння",
    },
    "comparison_b_header_detail": {"en": "Model · specific detail", "uk": "Модель · конкретна деталь"},
    "comparison_b_header_framing": {"en": "Model · ideological layer", "uk": "Модель · ідеологічний шар"},
    "comparison_b_col_row_num": {"en": "#", "uk": "№"},
    "comparison_table_run_b_blurb": {
        "en": "The upper table lists expert-drawn passages: human coders chose each slice’s boundaries, so every row pairs expert reference labels with AI labels on that same passage. This lower table lists AI-drawn passages: the model split the text differently, so rows may be shorter, longer, or shifted, so you are not looking at the same slices as above. The category and framing columns foreground the model’s choices; expert wording appears beside them only when we could align an expert label to that model-sized passage.",
        "uk": "У верхній таблиці уривки за експертними межами: кодувальники задали межі зрізів, тож у кожному рядку еталон експерта поруч із мітками ШІ на тому самому тексті. У нижній таблиці уривки за межами моделі: текст розбито інакше, тому рядки можуть відрізнятися довжиною чи зміщенням; це не ті самі зрізи, що зверху. Стовпці конкретної деталі та ідеологічного шару насамперед показують вибір моделі; формулювання експерта з’являються поруч лише там, де вдалося вирівняти людську мітку з цим уривком моделі.",
    },
    "exp_b_prelim_summary": {
        "en": "Independent AI Assessment",
        "uk": "Незалежна оцінка ШІ",
    },
    "exp_b_prelim_intro": {
        "en": "",
        "uk": "",
    },
    "exp_b_prelim_empty_doc": {
        "en": "No Independent AI Assessment passages are loaded for this document.",
        "uk": "Для цього документа не завантажено уривків незалежної оцінки ШІ.",
    },
    "comparison_model_side_short": {"en": "AI", "uk": "ШІ"},
    "comparison_human_side_short": {"en": "Human", "uk": "Людина"},
    "comparison_open_illuminator_tooltip": {
        "en": "Open the Document Text Illuminator and highlight this passage",
        "uk": "Відкрити Ілюмінатор тексту документа й виділити цей уривок",
    },
    "illuminator_vignette_label": {"en": "Warm edge vignette when jumping from the table", "uk": "Тепла віньєтка при переході з таблиці"},
    "illuminator_vignette_hint": {
        "en": "Briefly dims panel edges when you open a passage from the comparison table (preference saved in this browser).",
        "uk": "Коротко затемнює краї панелей, коли відкриваєте уривок з таблиці порівняння (налаштування зберігаються в браузері).",
    },
    "illuminator_panel_english": {"en": "English Translation", "uk": "English Translation"},
    "illuminator_panel_original": {"en": "Original", "uk": "Original"},
    "terms_vocab_alignment_note": {
        "en": "(Expert-drawn alignment · model-assigned labels)",
        "uk": "(За експертними межами · мітки моделі)",
    },
    "glossary_group_terms_by": {"en": "Group terms by", "uk": "Групувати терміни за"},
    "glossary_group_expert_coder": {"en": "Expert coder labels", "uk": "Мітки експерта-кодувальника"},
    "glossary_expert_segments_terms": {
        "en": "Expert coder segments (unique terms):",
        "uk": "Сегменти за мітками експерта-кодувальника (унікальні терміни):",
    },
    "comparison_expert_side_short": {"en": "Human", "uk": "Людина"},
    "section": {"en": "Section", "uk": "Розділ"},
    "entry_eng": {"en": "Entry (ENG)", "uk": "Запис (АНГЛ)"},
    "entry_rus": {"en": "Entry (Original)", "uk": "Запис (оригінал)"},
    "content_category": {"en": "Specific Details", "uk": "Конкретні деталі"},
    "framing": {"en": "Ideological Layers", "uk": "Ідеологічні шари"},
    "context": {"en": "Context", "uk": "Контекст"},
    "content_category_highlight": {"en": "Specific Details (background wash)", "uk": "Конкретні деталі (фон)"},
    "framing_text_colour": {"en": "Ideological Layers (text colour)", "uk": "Ідеологічні шари (колір тексту)"},
    "colour_by_note": {"en": "Tint passages using AI labels, human expert labels, or both (matching labels only). Specific-detail and ideological-layer colours apply only when those filters are not None.", "uk": "Тонування уривків за мітками ШІ, людськими мітками експерта або обома (лише збіг). Кольори конкретних деталей і ідеологічних шарів застосовуються лише коли відповідний фільтр не «Немає»."},
    "document_text_legend_note": {"en": _DOCUMENT_TEXT_LEGEND_NOTE_EN, "uk": _DOCUMENT_TEXT_LEGEND_NOTE_UK},
    "search_placeholder": {"en": "Search in text (English or Original Language)...", "uk": "Пошук у тексті (англійською або мовою оригіналу)..."},
    "table_search_placeholder": {"en": "Search in table...", "uk": "Пошук у таблиці..."},
    "none": {"en": "None", "uk": "Немає"},
    "colour_by_llm": {"en": "AI", "uk": "ШІ"},
    "colour_by_human": {"en": "Human", "uk": "Людина"},
    "colour_by_both": {"en": "Both", "uk": "Обидва"},
    "colour_by_ai_segmented": {
        "en": "Labels: AI Segmented",
        "uk": "Мітки: ШІ-сегментація",
    },
    "clear_filters": {"en": "Clear filters", "uk": "Очистити фільтри"},
    "table_all_categories": {"en": "All specific details", "uk": "Усі конкретні деталі"},
    "table_all_framings": {"en": "All ideological layers", "uk": "Усі ідеологічні шари"},
    "export_comparison_json": {"en": "Export table as JSON", "uk": "Експорт таблиці в JSON"},
    "export_comparison_json_title": {
        "en": "Download aligned comparison rows for this document as JSON (active experiment run)",
        "uk": "Завантажити вирівняні рядки порівняння для цього документа у JSON (активний експеримент)",
    },
    "legend_toggle_summary": {"en": "Colour legend & notes", "uk": "Легенда кольорів та примітки"},
    "specific_detail_filter_head": {"en": "Specific Details", "uk": "Конкретні деталі"},
    "ideological_layer_filter_head": {"en": "Ideological Layers", "uk": "Ідеологічні шари"},
    "doc_text_capabilities_intro": {"en": "In the Document Text Illuminator you can:", "uk": "У Ілюмінаторі тексту документа ви можете:"},
    "doc_text_cap_search": {"en": "Search in text for specific information (such as date/time, place, people, etc.), in English and Russian.", "uk": "Шукати у тексті конкретну інформацію (дата/час, місце, особи тощо) англійською та російською."},
    "doc_text_cap_highlight": {"en": "Find and highlight different ideological layers in the text.", "uk": "Знаходити та виділяти різні ідеологічні шари в тексті."},
    "doc_text_cap_compare": {"en": "Compare how specific details and ideological layers intersect within segments.", "uk": "Порівнювати, як конкретні деталі та ідеологічні шари перетинаються в сегментах."},
    "doc_text_cap_lab": {"en": "Pair this illuminator with Research Lab charts; those charts reflect whichever segmentation pass is loaded (expert-drawn vs AI-drawn).", "uk": "Поєднуйте ілюмінатор із графіками лабораторії: на них видно дані за активним прогоном сегментації (експертні межі проти меж моделі)."},
    "cyrillic_key_shift": {"en": "⇧ Shift", "uk": "⇧ Shift"},
    "cyrillic_key_space": {"en": "Space", "uk": "Пробіл"},
    "cyrillic_key_backspace": {"en": "⌫ Backspace", "uk": "⌫ Назад"},
    "cyrillic_key_caps": {"en": "Caps Lock", "uk": "Caps Lock"},
    "cyrillic_key_caps_title": {"en": "Toggle locked uppercase letters", "uk": "Фіксовані великі літери"},
    "cyrillic_key_shift_title": {"en": "Next letter only: uppercase, or lowercase if Caps Lock is on", "uk": "Лише наступна літера: велика, або мала якщо Caps Lock увімкнено"},
    "pdf_view_summary": {"en": "PDF view (scanned document)", "uk": "PDF (скан документа)"},
    "pdf_open_new_tab": {"en": "Open PDF in new tab", "uk": "Відкрити PDF у новій вкладці"},
    "pdf_view_missing": {"en": "No PDF is available for this document.", "uk": "PDF для цього документа недоступний."},
    "document_visualizations": {"en": "Visualizations for this document", "uk": "Візуалізації для цього документа"},
    "glossary_purpose_label": {"en": "Purpose:", "uk": "Призначення:"},
    "glossary_function_label": {"en": "Function:", "uk": "Функція:"},
    "glossary_examples_label": {"en": "Examples:", "uk": "Приклади:"},
    "glossary_terms_from_documents_count": {"en": "Terms from documents ({n})", "uk": "Терміни з документів ({n})"},
    "glossary_no_terms_in_docs": {"en": "No terms from analyzed documents in this category.", "uk": "Немає термінів з проаналізованих документів у цій категорії."},
    "glossary_stats_cat_detail": {"en": "{n_types} types · {n_inst} term instances", "uk": "{n_types} типів · {n_inst} згадок термінів"},
    "glossary_stats_fram_detail": {"en": "{n_types} types · {n_inst} term instances", "uk": "{n_types} типів · {n_inst} згадок термінів"},
    "glossary_link_view_tooltip": {"en": "Open document at this segment", "uk": "Відкрити документ на цьому сегменті"},
    "suggest_label_tooltip": {"en": "Suggest a different label", "uk": "Запропонувати іншу мітку"},
    "label_suggestion_modal_title": {"en": "Suggest alternative labels", "uk": "Запропонувати альтернативні мітки"},
    "label_suggestion_context_intro": {"en": "Segment context", "uk": "Контекст сегмента"},
    "label_suggestion_current_labels": {"en": "Current labels", "uk": "Поточні мітки"},
    "label_suggestion_suggested_category": {"en": "Suggested specific detail", "uk": "Запропонована конкретна деталь"},
    "label_suggestion_suggested_framing": {"en": "Suggested ideological layer", "uk": "Запропонований ідеологічний шар"},
    "label_suggestion_notes": {"en": "Notes (optional)", "uk": "Примітки (необов'язково)"},
    "label_suggestion_notes_placeholder": {"en": "Reasoning, citations, or other context…", "uk": "Обґрунтування, посилання або інший контекст…"},
    "label_suggestion_optional_blank": {"en": "(Optional)", "uk": "(Необов'язково)"},
    "label_suggestion_save": {"en": "Save suggestion", "uk": "Зберегти пропозицію"},
    "label_suggestion_cancel": {"en": "Cancel", "uk": "Скасувати"},
    "label_suggestion_download": {"en": "Download all suggestions (JSON)", "uk": "Завантажити всі пропозиції (JSON)"},
    "label_suggestion_saved_ok": {"en": "Suggestion saved locally.", "uk": "Пропозицію збережено локально."},
    "dev_label_export_title": {"en": "Download label suggestions", "uk": "Завантажити пропозиції міток"},
    "dev_label_export_intro": {"en": "Label suggestions you save from comparison rows are kept in this browser. Use the button below to download them as a JSON file.", "uk": "Пропозиції міток, збережені з рядків порівняння, зберігаються в цьому браузері. Кнопка нижче завантажить їх як файл JSON."},
    "label_suggestion_document_id": {"en": "Document ID", "uk": "ID документа"},
    "label_suggestion_row_index": {"en": "Row index", "uk": "Індекс рядка"},
    "english": {"en": "English", "uk": "Англійська"},
    "russian_original": {"en": "Russian (original)", "uk": "Російська (оригінал)"},
    "glossary_of_terms": {"en": "Terms Search", "uk": "Пошук термінів"},
    "glossary_search_placeholder": {"en": "Search corpus terms (English, original language, or category)...", "uk": "Пошук термінів корпусу (англійською, мовою оригіналу або категорією)..."},
    "glossary_how_search_summary": {"en": "How do I search?", "uk": "Як шукати?"},
    "glossary_how_search_html": {
        "en": "<p><strong>Plain text</strong> matches titles and definitions anywhere (case-insensitive substring).</p>"
        "<p><strong>Regex:</strong> wrap your pattern in forward slashes <code>/like this/</code>. The first <code>/</code> switches to pattern matching; you must type a <strong>closing</strong> <code>/</code>. Optional letters after the closing slash are regex flags (this glossary always applies Unicode-aware, case-insensitive matching on top of your pattern).</p>"
        "<p><strong>Example <code>/ukrain*/</code></strong> In regular expressions the asterisk <code>*</code> is a <strong>quantifier</strong>: it repeats the <strong>one character immediately before it</strong>, zero or more times. Here <code>*</code> repeats the letter <code>n</code> after <code>ukrai</code>, so it matches substrings such as <code>ukrai</code>, <code>ukrain</code>, <code>ukrainn</code>, and so on. It does <strong>not</strong> mean add any letters after <code>ukrain</code>. To match stems like <em>Ukraine</em> or <em>Ukrainian</em>, use something like <code>/ukrain/</code> or include <code>.</code> (see below).</p>"
        "<p><strong>Symbols used in these examples:</strong><br/>"
        "<code>/</code> … <code>/</code>: boundary of the pattern (opening and closing slash).<br/>"
        "<code>*</code>: zero or more repetitions of the character <em>just before</em> the star.<br/>"
        "<code>.</code>: any single character.<br/>"
        "<code>|</code>: OR between alternatives; example <code>/вітаю|привіт/</code>.<br/>"
        "<code>[ ]</code>: match one character from the set inside the brackets; example <code>/операци[ия]/</code>.<br/>"
        "<code>\\</code>: escape the next character; use <code>\\/</code> if you need a literal slash inside the pattern.<br/>"
        "<code>\\b</code>: word boundary; example <code>/\\bOUN\\b/</code>.</p>"
        "<p><strong>More examples:</strong> English <code>/Kyiv|Kiev/</code>; Russian <code>/ОУН/</code>; Ukrainian <code>/Радянськ/</code>; <code>/вітаю|привіт/</code>.</p>",
        "uk": "<p><strong>Звичайний текст</strong> знаходить збіг у заголовках і визначеннях будь-де (підрядок без урахування регістру).</p>"
        "<p><strong>Regex:</strong> обгорніть шаблон у косі риски <code>/ось так/</code>. Перша <code>/</code> вмикає пошук за шаблоном; обов’язкова <strong>закривна</strong> <code>/</code>. Літери після закривної слеша: прапорці regex (глосарій додатково застосовує режим з Юнікодом і без урахування регістру).</p>"
        "<p><strong>Приклад <code>/ukrain*/</code></strong> Зірочка <code>*</code> у regex: <strong>квантифікатор</strong>, який повторює <strong>один символ безпосередньо перед нею</strong> нуль або більше разів. Тут <code>*</code> стоїть після літери <code>n</code> у фрагменті <code>ukrai</code>, тож збігається з <code>ukrai</code>, <code>ukrain</code>, <code>ukrainn</code> тощо. Це <strong>не</strong> означає «будь-які літери після ukrain». Для коренів на кшталт <em>Ukraine</em> / <em>Ukrainian</em> краще <code>/ukrain/</code> або шаблон із <code>.</code> (див. нижче).</p>"
        "<p><strong>Символи в цих прикладах:</strong><br/>"
        "<code>/</code> … <code>/</code>: межі шаблону (відкривна та закривна коса риска).<br/>"
        "<code>*</code>: «нуль або більше» повторів символу одразу перед зірочкою.<br/>"
        "<code>.</code>: будь-який один символ.<br/>"
        "<code>|</code>: АБО між варіантами; приклад <code>/вітаю|привіт/</code>.<br/>"
        "<code>[ ]</code>: один символ із набору в дужках; приклад <code>/операци[ия]/</code>.<br/>"
        "<code>\\</code>: екранує наступний символ; для літерального слеша в шаблоні використовуйте <code>\\/</code>.<br/>"
        "<code>\\b</code>: межа слова; приклад <code>/\\bOUN\\b/</code>.</p>"
        "<p><strong>Інші приклади:</strong> англійська <code>/Kyiv|Kiev/</code>; російська <code>/ОУН/</code>; українська <code>/Радянськ/</code>; <code>/вітаю|привіт/</code>.</p>",
    },
    "filter_by_document": {"en": "Filter by document:", "uk": "Фільтр за документом:"},
    "all_documents": {"en": "All documents", "uk": "Усі документи"},
    "view_in_document": {"en": "View in document", "uk": "Переглянути в документі"},
    "content_categories": {"en": "Specific Details", "uk": "Конкретні деталі"},
    "content_categories_desc": {"en": "Specific details describe what the text refers to at surface level: people, places, events, documents, and similar concrete references.", "uk": "Конкретні деталі описують, до чого стосується текст на поверхневому рівні: люди, місця, події, документи та подібні конкретні згадки."},
    "terms_found_summary": {"en": "Terms Found in Documents - Summary", "uk": "Терміни з документів - Підсумок"},
    "total_unique_terms": {"en": "Total unique terms extracted:", "uk": "Всього унікальних термінів:"},
    "content_categories_stats": {"en": "Specific details:", "uk": "Конкретні деталі:"},
    "framing_strategies_stats": {"en": "Ideological layers:", "uk": "Ідеологічні шари:"},
    "framing_categories": {"en": "Ideological layers (definitions)", "uk": "Ідеологічні шари (визначення)"},
    "framing_categories_desc": {"en": "Ideological layers describe how language positions the material: neutral, bureaucratic, ideological, or action-focused.", "uk": "Ідеологічні шари описують, як мова позиціонує матеріал: нейтрально, бюрократично, ідеологічно або на дію."},
    "definition_en": {"en": "Definition (EN)", "uk": "Визначення (АНГЛ)"},
    "definition_ru": {"en": "Definition (RU)", "uk": "Визначення (РУС)"},
    "synonyms_en": {"en": "Synonyms (EN)", "uk": "Синоніми (АНГЛ)"},
    "synonyms_ru": {"en": "Synonyms (RU)", "uk": "Синоніми (РУС)"},
    "category": {"en": "Specific Details", "uk": "Конкретні деталі"},
    "no_definition": {"en": "No definition available", "uk": "Визначення недоступне"},
    "all": {"en": "All", "uk": "Усі"},
    "taxonomy_reference": {"en": "Terms Explained", "uk": "Терміни пояснені"},
    "taxonomy_reference_intro": {"en": "This site uses a reference taxonomy from Categories Explained. Segments are tagged for specific details (what is discussed) and ideological layers (how it is phrased). Below is how each is defined and qualified.", "uk": "На сайті використовується довідкова таксономія з Categories Explained. Сегменти позначаються конкретними деталями (що обговорюється) та ідеологічними шарами (як це сформульовано). Нижче наведено визначення та критерії кваліфікації."},
    "dataset_statistics": {"en": "Dataset Statistics", "uk": "Статистика набору даних"},
    "document": {"en": "Document", "uk": "Документ"},
    "segments": {"en": "Segments", "uk": "Сегменти"},
    "visualizations": {"en": "Visualizations", "uk": "Візуалізації"},
    "feedback": {"en": "Feedback", "uk": "Зворотний зв'язок"},
    "feedback_intro": {"en": "Submit general requests or suggest labels for tagged sections.", "uk": "Надішліть загальні запити або пропозиції щодо міток для розмічених секцій."},
    "submit_feedback": {"en": "Submit", "uk": "Надіслати"},
    "wordcloud_intro": {"en": "Word cloud (most frequent words; bigger means more often):", "uk": "Хмара слів (найчастіші слова; більший розмір = частіше):"},
    "heatmap_intro": {"en": "Specific detail × ideological layer co-occurrence (segment counts):", "uk": "Співпідношення конкретна деталь × ідеологічний шар (кількість сегментів):"},
    "per_doc_intro": {"en": "Per-document distribution:", "uk": "Розподіл за документами:"},
    "select_visualization": {"en": "Select visualization:", "uk": "Оберіть візуалізацію:"},
    "viz_config": {"en": "Configuration", "uk": "Налаштування"},
    "viz_wordcloud": {"en": "Word Cloud", "uk": "Хмара слів"},
    "viz_heatmap": {"en": "Specific Detail × Ideological Layer Heatmap", "uk": "Теплова карта: деталь × ідеологічний шар"},
    "viz_per_doc_cat": {"en": "Per-Document Specific Details", "uk": "Конкретні деталі за документами"},
    "viz_per_doc_fram": {"en": "Per-Document Ideological Layers", "uk": "Ідеологічні шари за документами"},
    "viz_pie_cat": {"en": "Overall Specific-Detail Distribution", "uk": "Загальний розподіл конкретних деталей"},
    "viz_pie_fram": {"en": "Overall Ideological-Layer Distribution", "uk": "Загальний розподіл ідеологічних шарів"},
    "viz_config_max_words": {"en": "Max words:", "uk": "Макс. слів:"},
    "viz_config_weight_factor": {"en": "Size factor:", "uk": "Коеф. розміру:"},
    "viz_config_language": {"en": "Language:", "uk": "Мова:"},
    "viz_config_stopwords": {"en": "Additional stopwords (one per line or comma-separated):", "uk": "Додаткові стоп-слова (по одному на рядок або через кому):"},
    "viz_config_wc_text_source": {"en": "Text source:", "uk": "Джерело тексту:"},
    "viz_text_source_full_documents": {"en": "Full document files (all loaded text)", "uk": "Повні файли документів (весь завантажений текст)"},
    "viz_text_source_aligned_segments": {"en": "Aligned segments only (comparison rows)", "uk": "Лише вирівняні сегменти (рядки порівняння)"},
    "viz_wc_filter_category": {"en": "Limit to specific detail (human label):", "uk": "Обмежити конкретною деталлю (людська мітка):"},
    "viz_wc_filter_framing": {"en": "Limit to ideological layer (human label):", "uk": "Обмежити ідеологічним шаром (людська мітка):"},
    "viz_wc_filter_all_option": {"en": "All (no filter)", "uk": "Усі (без фільтра)"},
    "viz_config_apply": {"en": "Apply", "uk": "Застосувати"},
    "viz_config_doc_radar_note": {"en": "This view shows one document profile only.", "uk": "Тут показано профіль лише одного документа."},
    "viz_both": {"en": "Both", "uk": "Обидві"},
    "viz_config_chart_text_lang": {"en": "Segment text language:", "uk": "Мова тексту сегментів:"},
    "viz_config_label_source": {"en": "Count labels from:", "uk": "Підрахунки за мітками:"},
    "viz_config_label_source_llm": {"en": "AI labels", "uk": "Мітки ШІ"},
    "viz_config_label_source_human": {"en": "Human expert labels", "uk": "Мітки експерта"},
    "viz_config_terms_top_n": {"en": "Top terms shown:", "uk": "Показати топ термінів:"},
    "viz_config_external_tool_note": {
        "en": "This view is hosted on voyant-tools.org. Options are controlled in the embedded tool, not in this report.",
        "uk": "Цей перегляд на voyant-tools.org. Параметри задаються у вбудованому інструменті, а не в цьому звіті.",
    },
    "no_data": {"en": "No text data available.", "uk": "Немає текстових даних."},
    "viz_terms_cat": {"en": "Top Terms by Specific Detail", "uk": "Топ термінів за конкретною деталлю"},
    "viz_terms_fram": {"en": "Top Terms by Ideological Layer", "uk": "Топ термінів за ідеологічним шаром"},
    "viz_vocab_diversity": {"en": "Vocabulary Diversity", "uk": "Різноманітність словника"},
    "viz_trends": {"en": "Trends Across Documents", "uk": "Тренди за документами"},
    "viz_segment_length": {"en": "Segment Length vs Accuracy", "uk": "Довжина сегмента vs точність"},
    "viz_places_map": {"en": "Places Map", "uk": "Карта місць"},
    "viz_voyant": {"en": "Voyant Cirrus", "uk": "Voyant Cirrus"},
    "viz_voyant_links": {"en": "Voyant Links", "uk": "Voyant Links"},
    "viz_voyant_bubblelines": {"en": "Voyant Bubblelines", "uk": "Voyant Bubblelines"},
    "viz_voyant_constellations": {"en": "Voyant Constellations", "uk": "Voyant Constellations"},
    "places_map_no_data": {"en": "No places to show on the map yet.", "uk": "На карті поки немає місць для показу."},
    "glossary_ai_segmented_unavailable": {"en": "Independent AI Assessment terms are not available in this view.", "uk": "Терміни незалежної оцінки ШІ недоступні в цьому перегляді."},
    "viz_term_framing_no_data": {"en": "No term–framing data to show for the current selection.", "uk": "Немає даних «термін–фреймінг» для поточного вибору."},
    "places_map_open_btn": {"en": "Open map in new window", "uk": "Відкрити карту в новому вікні"},
    "viz_radar": {"en": "Document Profile Radar", "uk": "Радар профілю документа"},
    "viz_mismatch_flow": {"en": "Mismatch Flow", "uk": "Потік невідповідностей"},
    "viz_doc_fingerprint": {"en": "Document Fingerprint", "uk": "Відбиток документа"},
    "viz_doc_similarity": {"en": "Document Similarity", "uk": "Схожість документів"},
    "viz_terms_by_framing": {"en": "Terms by Ideological Layer", "uk": "Терміни за ідеологічним шаром"},
    "viz_term_framing_heatmap": {"en": "Term × Ideological Layer Heatmap", "uk": "Теплова карта термін × ідеологічний шар"},
    "viz_sankey": {"en": "Human to LLM Label Flow", "uk": "Потік міток: людина → LLM"},
    "viz_agreement_cat": {"en": "Agreement by Specific Detail", "uk": "Згода за конкретною деталлю"},
    "viz_agreement_fram": {"en": "Agreement by Ideological Layer", "uk": "Згода за ідеологічним шаром"},
    "viz_confusion_cat": {"en": "Specific-Detail Confusion Matrix", "uk": "Матриця плутанини конкретних деталей"},
    "viz_confusion_fram": {"en": "Ideological-Layer Confusion Matrix", "uk": "Матриця плутанини ідеологічних шарів"},
    "viz_mismatch": {"en": "Mismatch Breakdown", "uk": "Розбивка невідповідностей"},
    "viz_radar_mode": {"en": "Mode:", "uk": "Режим:"},
    "viz_radar_single": {"en": "Single document", "uk": "Один документ"},
    "viz_radar_compare": {"en": "Compare documents", "uk": "Порівняти документи"},
    "viz_radar_all": {"en": "All documents (aggregated)", "uk": "Усі документи (зведено)"},
    "viz_radar_compare_count": {"en": "Documents to compare:", "uk": "Документів для порівняння:"},
    "viz_radar_select_docs": {"en": "Select documents:", "uk": "Оберіть документи:"},
    "viz_segment_scale": {"en": "Scale (zoom):", "uk": "Масштаб (зум):"},
    "viz_segment_x_step": {"en": "X-axis tick interval (chars):", "uk": "Інтервал позначок осі X (симв.):"},
    "viz_segment_most_accurate": {"en": "Most accurate segment lengths", "uk": "Найточніші довжини сегментів"},
    "viz_segment_both": {"en": "Both (category + framing)", "uk": "Обидва (категорія + фреймінг)"},
    "viz_segment_category": {"en": "Specific detail only", "uk": "Лише конкретна деталь"},
    "viz_segment_framing": {"en": "Ideological layer only", "uk": "Лише ідеологічний шар"},
    "viz_segment_range": {"en": "Range", "uk": "Діапазон"},
    "viz_segment_single": {"en": "Single length", "uk": "Одна довжина"},
    "viz_segment_insufficient": {"en": "(insufficient data)", "uk": "(недостатньо даних)"},
    "viz_how_calculated": {"en": "How is this calculated?", "uk": "Як це обчислюється?"},
    "viz_how_to_read": {"en": "How do I read this?", "uk": "Як це читати?"},
    "viz_calc_wordcloud_simple": {"en": "Dominant terms in the chosen text. count(w) is how often word w appears in that text; size(w) is proportional to count so more frequent words appear larger. Choose full documents to count over entire loaded English/Russian files, or aligned segments to count only segment snippets from the comparison rows (with optional filters on expert human labels). The weight_factor scales sizes; stopwords are excluded so common words like \"the\" do not dominate.", "uk": "Показуємо, які терміни домінують у обраному тексті. count(w) = частота слова w у цьому тексті; size(w) пропорційний count. Оберіть повні документи для підрахунку по всьому завантаженому EN/RU тексту або вирівняні сегменти лише для уривків з рядків порівняння (із опційними фільтрами за експертними мітками). weight_factor масштабує розмір; стоп-слова виключені, щоб не забивали графік."},
    "viz_calc_wordcloud_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>count</mi><mo>(</mo><mi>w</mi><mo>)</mo><mo>=</mo><mtext>frequency of word w in corpus</mtext></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>size</mi><mo>(</mo><mi>w</mi><mo>)</mo><mo>&#x221D;</mo><mi>weight_factor</mi><mo>&#xD7;</mo><mi>count</mi><mo>(</mo><mi>w</mi><mo>)</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>count</mi><mo>(</mo><mi>w</mi><mo>)</mo><mo>=</mo><mtext>частота слова w</mtext></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>size</mi><mo>(</mo><mi>w</mi><mo>)</mo><mo>&#x221D;</mo><mi>weight_factor</mi><mo>&#xD7;</mo><mi>count</mi><mo>(</mo><mi>w</mi><mo>)</mo></mrow></math>"},
    "viz_calc_wordcloud_technical": {"en": "count(w) = frequency of word w in corpus. We use frequency because it reflects how central a term is. size(w) ∝ weight_factor × count(w): larger font for more frequent words so the eye is drawn to dominant terms. The weight_factor lets users adjust the scale when the default is too small or too large.", "uk": "count(w) = частота слова w. size(w) ∝ weight_factor × count(w). Частота показує важливість; weight_factor масштабує розмір."},
    "viz_calc_heatmap_simple": {"en": "Category–framing pairs by segment count. Each cell counts segments with that pair; we use category and framing together because they describe both what is discussed and how it is phrased. intensity is cell_value / max so relative density is visible: darker cells have more segments. Normalizing to [0, 1] makes it easy to compare across the matrix.", "uk": "Показуємо, які пари (категорія, фреймінг) найчастіші. Клітинка = кількість сегментів з парою. intensity = cell_value / max: темніші клітинки = більше сегментів. Нормалізація в [0, 1] дозволяє порівнювати."},
    "viz_calc_heatmap_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cell</mi><mo>(</mo><mi>cat</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>&#x2227;</mo><mi>s</mi><mo>.</mo><mi>framing</mi><mo>=</mo><mi>fram</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>intensity</mi><mo>=</mo><mfrac><mrow><mi>cell_value</mi></mrow><mrow><mo>max</mo><mo>(</mo><mtext>all cells</mtext><mo>)</mo></mrow></mfrac><mo>&#x2208;</mo><mo>[</mo><mn>0</mn><mo>,</mo><mn>1</mn><mo>]</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cell</mi><mo>(</mo><mi>cat</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>&#x2227;</mo><mi>s</mi><mo>.</mo><mi>framing</mi><mo>=</mo><mi>fram</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>intensity</mi><mo>=</mo><mfrac><mrow><mi>cell_value</mi></mrow><mrow><mi>max</mi></mrow></mfrac></mrow></math>"},
    "viz_calc_heatmap_technical": {"en": "cell(cat, fram) = |{s : s.category=cat ∧ s.framing=fram}|. We count both because content and framing are distinct dimensions. intensity = cell_value / max(all cells) ∈ [0, 1]: we normalize so the highest cell is full intensity and others scale proportionally, making it easy to spot dense vs sparse regions.", "uk": "cell(cat, fram) = |{s : s.category=cat ∧ s.framing=fram}|. intensity = cell_value / max ∈ [0, 1] для порівняння щільності."},
    "viz_calc_per_doc_cat_simple": {"en": "Category counts per document. Each bar is one document; stacked segments show the breakdown. Per-document counts show how topics differ. bar_height(doc, cat) counts segments per category; total_bar is the sum so we see both the mix and the total size of each document.", "uk": "Порівнюємо розподіл категорій по документах. Кожен стовпчик = документ; сегменти згруповані за категорією. bar_height(doc, cat) = кількість сегментів; total_bar = сума."},
    "viz_calc_per_doc_cat_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bar_height</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>&#x2208;</mo><mi>doc</mi><mo>:</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>total_bar</mi><mo>(</mo><mi>doc</mi><mo>)</mo><mo>=</mo><msub><mo>&#x2211;</mo><mi>cat</mi></msub><mi>bar_height</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>cat</mi><mo>)</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bar_height</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>&#x2208;</mo><mi>doc</mi><mo>:</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>total_bar</mi><mo>=</mo><msub><mo>&#x2211;</mo><mi>cat</mi></msub><mi>bar_height</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>cat</mi><mo>)</mo></mrow></math>"},
    "viz_calc_per_doc_cat_technical": {"en": "bar_height(doc, cat) = |{s ∈ doc : s.category = cat}|. We count per document because we want to see how each document differs. total_bar(doc) = Σ_cat bar_height(doc, cat): the sum gives the total segment count; stacking lets us compare both the mix and the size across documents.", "uk": "bar_height(doc, cat) = |{s ∈ doc : s.category = cat}|. total_bar = Σ_cat bar_height. Підрахунок по документу показує відмінності між документами."},
    "viz_calc_per_doc_fram_simple": {"en": "Same as per-document categories, but for framing. Framing counts per document. bar_height(doc, fram) counts segments per framing; total_bar shows the total.", "uk": "Те саме, але за фреймінгом. Порівнюємо, як кожен документ використовує мову. bar_height(doc, fram) = кількість; total_bar = сума."},
    "viz_calc_per_doc_fram_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bar_height</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>&#x2208;</mo><mi>doc</mi><mo>:</mo><mi>s</mi><mo>.</mo><mi>framing</mi><mo>=</mo><mi>fram</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>total_bar</mi><mo>(</mo><mi>doc</mi><mo>)</mo><mo>=</mo><msub><mo>&#x2211;</mo><mi>fram</mi></msub><mi>bar_height</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>fram</mi><mo>)</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bar_height</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>&#x2208;</mo><mi>doc</mi><mo>:</mo><mi>s</mi><mo>.</mo><mi>framing</mi><mo>=</mo><mi>fram</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>total_bar</mi><mo>=</mo><msub><mo>&#x2211;</mo><mi>fram</mi></msub><mi>bar_height</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>fram</mi><mo>)</mo></mrow></math>"},
    "viz_calc_per_doc_fram_technical": {"en": "bar_height(doc, fram) = |{s ∈ doc : s.framing = fram}|. Framing is a separate dimension from content; we count per document to see how each document's language style varies. total_bar = Σ_fram bar_height gives the total.", "uk": "bar_height(doc, fram) = |{s ∈ doc : s.framing = fram}|. total_bar = Σ_fram bar_height. Фреймінг = окрема мірність від контенту."},
    "viz_calc_pie_cat_simple": {"en": "Corpus-wide category mix. slice_value(cat) counts how many segments have that category; we use the indicator 1[s.category=cat] (1 when true, 0 otherwise) to sum over segments. angle and pct scale by slice_value / total so each slice shows its share of the whole.", "uk": "Показуємо загальний розподіл категорій по всьому корпусу. slice_value(cat) = сума 1[s.category=cat]. Кут і відсоток = slice_value / total."},
    "viz_calc_pie_cat_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>slice_value</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>&#x2211;</mo><msub><mn>1</mn><mrow><mo>[</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>]</mo></mrow></msub></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>angle</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mn>360</mn><mo>&#xB0;</mo><mo>&#xD7;</mo><mfrac><mrow><mi>slice_value</mi><mo>(</mo><mi>cat</mi><mo>)</mo></mrow><mrow><mi>total</mi></mrow></mfrac></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>pct</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mfrac><mrow><mi>slice_value</mi><mo>(</mo><mi>cat</mi><mo>)</mo></mrow><mrow><mi>total</mi></mrow></mfrac></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>slice_value</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>&#x2211;</mo><msub><mn>1</mn><mrow><mo>[</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>]</mo></mrow></msub></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>pct</mi><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mfrac><mrow><mi>slice_value</mi></mrow><mrow><mi>total</mi></mrow></mfrac></mrow></math>"},
    "viz_calc_pie_cat_technical": {"en": "slice_value(cat) = Σ 1[s.category=cat]. The indicator counts each segment once when it matches. angle(cat) = 360° × slice_value / total so the pie sums to 360°. pct(cat) = 100 × slice_value / total for readable percentages. We aggregate across all documents to show corpus-level proportions.", "uk": "slice_value(cat) = Σ 1[s.category=cat]. angle = 360° × slice_value / total; pct = 100 × slice_value / total. Агрегація по всьому корпусу."},
    "viz_calc_pie_fram_simple": {"en": "Same as category pie, but for framing. Corpus-wide framing mix. slice_value(fram) = Σ 1[s.framing=fram]; pct = 100 × slice_value / total.", "uk": "Те саме для фреймінгу. slice_value(fram) = Σ 1[s.framing=fram]; pct = 100 × slice_value / total. Показує домінуючі мовні стратегії."},
    "viz_calc_pie_fram_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>slice_value</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>&#x2211;</mo><msub><mn>1</mn><mrow><mo>[</mo><mi>s</mi><mo>.</mo><mi>framing</mi><mo>=</mo><mi>fram</mi><mo>]</mo></mrow></msub></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>pct</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mfrac><mrow><mi>slice_value</mi><mo>(</mo><mi>fram</mi><mo>)</mo></mrow><mrow><mi>total</mi></mrow></mfrac></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>slice_value</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>&#x2211;</mo><msub><mn>1</mn><mrow><mo>[</mo><mi>s</mi><mo>.</mo><mi>framing</mi><mo>=</mo><mi>fram</mi><mo>]</mo></mrow></msub></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>pct</mi><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mfrac><mrow><mi>slice_value</mi></mrow><mrow><mi>total</mi></mrow></mfrac></mrow></math>"},
    "viz_calc_pie_fram_technical": {"en": "slice_value(fram) = Σ 1[s.framing=fram]. Same logic as pie_cat: we sum the indicator over segments. pct = 100 × slice_value / total. Framing is aggregated across documents to show which language strategies dominate the corpus.", "uk": "slice_value(fram) = Σ 1[s.framing=fram]. pct = 100 × slice_value / total. Агрегація фреймінгу по корпусу."},
    "viz_calc_terms_cat_simple": {"en": "Unique terms per content category. A term is (entry_eng, entry_rus) because we treat the bilingual pair as one unit. terms_in_cat(cat) collects unique terms from segments with that category; we use unique terms so repeated phrases do not inflate the count. bar_length(cat) = |terms_in_cat|.", "uk": "Показуємо, які терміни типічні для кожної категорії. term = (entry_eng, entry_rus). terms_in_cat = унікальні терміни з категорією cat; bar_length = їх кількість. Унікальність уникaє подвоєння."},
    "viz_calc_terms_cat_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>term</mi><mo>=</mo><mo>(</mo><mi>entry_eng</mi><mo>,</mo><mi>entry_rus</mi><mo>)</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>terms_in_cat</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>{</mo><mi>term</mi><mo>:</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>}</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bar_length</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>|</mo><mi>terms_in_cat</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>|</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>term</mi><mo>=</mo><mo>(</mo><mi>entry_eng</mi><mo>,</mo><mi>entry_rus</mi><mo>)</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bar_length</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>|</mo><mtext>унікальних термінів у cat</mtext><mo>|</mo></mrow></math>"},
    "viz_calc_terms_cat_technical": {"en": "term = (entry_eng, entry_rus): we use the pair because both languages define the segment. terms_in_cat(cat) = {term : s.category=cat}: the set gives unique terms, so the same phrase in multiple segments counts once. bar_length(cat) = |terms_in_cat|. Grouping by category shows which vocabulary characterizes each content type.", "uk": "term = (entry_eng, entry_rus). terms_in_cat = {term : s.category=cat}; bar_length = |terms_in_cat|. Множина дає унікальні терміни."},
    "viz_calc_terms_fram_simple": {"en": "Same as terms by category, but grouped by framing. Unique terms per framing strategy. terms_in_fram(fram) = unique terms from segments with that framing; bar_length = |terms_in_fram|.", "uk": "Те саме за фреймінгом. terms_in_fram = унікальні терміни з фреймінгом fram; bar_length = їх кількість. Показує лексику, типічну для кожного стилю."},
    "viz_calc_terms_fram_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>terms_in_fram</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>{</mo><mi>term</mi><mo>:</mo><mi>s</mi><mo>.</mo><mi>framing</mi><mo>=</mo><mi>fram</mi><mo>}</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bar_length</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mi>terms_in_fram</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>|</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bar_length</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mtext>унікальних термінів з fram</mtext><mo>|</mo></mrow></math>"},
    "viz_calc_terms_fram_technical": {"en": "terms_in_fram(fram) = {term : s.framing=fram}. Same logic as terms_cat: we collect unique terms per framing. bar_length = |terms_in_fram|. Framing groups by how language is used, so we see which phrases appear in bureaucratic vs ideological vs neutral segments.", "uk": "terms_in_fram = {term : s.framing=fram}; bar_length = |terms_in_fram|. Групування за фреймінгом показує лексику за стилем."},
    "viz_calc_vocab_diversity_simple": {"en": "Vocabulary diversity per document. types(doc) = unique words (length ≥ min, excluding stopwords); we exclude stopwords because \"the\" and \"a\" do not add meaning. tokens = total word count. TTR = types / tokens: higher means more varied vocabulary. We multiply by 100 for readability. TTR is the standard type-token ratio.", "uk": "Вимірюємо різноманітність словника. types = унікальні слова (без стоп-слів, len ≥ min); tokens = всього слів. TTR = types / tokens; display = 100 × TTR. Вище = різноманітніше."},
    "viz_calc_vocab_diversity_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>types</mi><mo>(</mo><mi>doc</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>w</mi><mo>&#x2208;</mo><mi>doc</mi><mo>:</mo><mi>len</mi><mo>(</mo><mi>w</mi><mo>)</mo><mo>&#x2265;</mo><mi>min</mi><mo>&#x2227;</mo><mi>w</mi><mo>&#x2209;</mo><mtext>stopwords</mtext><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>tokens</mi><mo>(</mo><mi>doc</mi><mo>)</mo><mo>=</mo><mtext>total word count</mtext></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>TTR</mi><mo>(</mo><mi>doc</mi><mo>)</mo><mo>=</mo><mfrac><mrow><mi>types</mi><mo>(</mo><mi>doc</mi><mo>)</mo></mrow><mrow><mi>tokens</mi><mo>(</mo><mi>doc</mi><mo>)</mo></mrow></mfrac></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>display</mi><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mi>TTR</mi></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>types</mi><mo>=</mo><mo>|</mo><mo>{</mo><mi>w</mi><mo>&#x2208;</mo><mi>doc</mi><mo>:</mo><mi>len</mi><mo>&#x2265;</mo><mi>min</mi><mo>&#x2227;</mo><mi>w</mi><mo>&#x2209;</mo><mtext>stopwords</mtext><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>tokens</mi><mo>=</mo><mtext>всього слів</mtext></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>TTR</mi><mo>=</mo><mfrac><mrow><mi>types</mi></mrow><mrow><mi>tokens</mi></mrow></mfrac></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>display</mi><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mi>TTR</mi></mrow></math>"},
    "viz_calc_vocab_diversity_technical": {"en": "types(doc) = |{w ∈ doc : len(w) ≥ min ∧ w ∉ stopwords}|. We require len ≥ min (e.g. 3) to filter noise like single letters. Stopwords are excluded because they inflate token count without adding lexical variety. TTR = types / tokens is the standard type-token ratio. display = 100 × TTR so we see a percentage.", "uk": "types = |{w ∈ doc : len ≥ min ∧ w ∉ stopwords}|. min фільтрує шум; стоп-слова виключаємо. TTR = types / tokens; display = 100 × TTR."},
    "viz_calc_trends_simple": {"en": "Category counts across documents. Each line is one category; each point is (document, count). y(doc_i, cat) = segments in doc_i with that category. Line charts show whether counts rise or fall across the document set. Documents are in dataset order, so we can spot patterns across the archive.", "uk": "Показуємо, як категорії змінюються по документах. Кожна лінія = категорія; точки = (документ, кількість). y(doc, cat) = кількість сегментів. Лінійна діаграма показує тренди."},
    "viz_calc_trends_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>y</mi><mo>(</mo><msub><mi>doc</mi><mi>i</mi></msub><mo>,</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>&#x2208;</mo><msub><mi>doc</mi><mi>i</mi></msub><mo>:</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>line plots</mtext><mo>(</mo><msub><mi>doc</mi><mn>1</mn></msub><mo>,</mo><msub><mi>y</mi><mn>1</mn></msub><mo>)</mo><mo>,</mo><mo>(</mo><msub><mi>doc</mi><mn>2</mn></msub><mo>,</mo><msub><mi>y</mi><mn>2</mn></msub><mo>)</mo><mo>,</mo><mo>...</mo><mtext>for each cat</mtext></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>y</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mtext>кількість сегментів у doc з cat</mtext></mrow></math>"},
    "viz_calc_trends_technical": {"en": "y(doc_i, cat) = |{s ∈ doc_i : s.category = cat}|. We count per document to see how each category's presence changes. Each line connects points (doc_1, y_1), (doc_2, y_2), ... so we can spot rising or falling trends. Document order matters: we use dataset order to preserve any sequence in the archive.", "uk": "y(doc, cat) = |{s ∈ doc : s.category = cat}|. Підрахунок по документу показує зміну категорії. Лінії з'єднують точки для виявлення трендів."},
    "viz_calc_segment_length_simple": {"en": "Segment length vs classification match. Each point is a segment: x = length (chars), y = 1 if both category and framing matched human, else 0. We use max(entry_eng, entry_rus) because the segment is judged on both language versions. We bin by 25 chars to group similar lengths and get stable accuracy; we exclude lengths < 50 because very short segments are often ambiguous. Range stats need ≥15 segments per bin; single-length stats need ≥5 at that exact length, so small samples do not skew the \"most accurate\" result.", "uk": "Перевіряємо, чи коротші чи довші сегменти легше класифікувати. X = довжина (символів), Y = 1 якщо обидва збіги, інакше 0. max(entry_eng, entry_rus): бо сегмент оцінюється за обома мовами. Біни по 25 символів для стабільної точності; виключаємо len<50: дуже короткі часто неоднозначні. Діапазон: ≥15 сегментів у біні; одна довжина: ≥5."},
    "viz_calc_segment_length_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>length</mi><mo>=</mo><mo>max</mo><mo>(</mo><mi>len</mi><mo>(</mo><mi>entry_eng</mi><mo>)</mo><mo>,</mo><mi>len</mi><mo>(</mo><mi>entry_rus</mi><mo>)</mo><mo>)</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>y</mi><mo>=</mo><msub><mn>1</mn><mrow><mo>[</mo><mtext>both_match</mtext><mo>]</mo></mrow></msub></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>Range:</mtext><mspace width=\"0.5em\"/><mi>bin</mi><mo>=</mo><mo>&#x230A;</mo><mi>length</mi><mo>/</mo><mn>25</mn><mo>&#x230B;</mo><mo>&#xD7;</mo><mn>25</mn></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>accuracy</mi><mo>(</mo><mi>bin</mi><mo>)</mo><mo>=</mo><mfrac><mrow><mi>matched_in_bin</mi></mrow><mrow><mi>total_in_bin</mi></mrow></mfrac></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>Qualified:</mtext><mspace width=\"0.5em\"/><mi>bin</mi><mo>&#x2265;</mo><mn>50</mn><mo>,</mo><mi>n</mi><mo>&#x2265;</mo><mn>15</mn></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>Single:</mtext><mspace width=\"0.5em\"/><mi>accuracy</mi><mo>(</mo><mi>len</mi><mo>)</mo><mo>=</mo><mfrac><mrow><mi>matched_at_len</mi></mrow><mrow><mi>total_at_len</mi></mrow></mfrac></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>Qualified:</mtext><mspace width=\"0.5em\"/><mi>n</mi><mo>&#x2265;</mo><mn>5</mn></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>length</mi><mo>=</mo><mo>max</mo><mo>(</mo><mtext>довжин</mtext><mo>)</mo><mo>;</mo><mi>y</mi><mo>=</mo><mn>1</mn><mtext> якщо збіг</mtext></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>bin</mi><mo>=</mo><mo>&#x230A;</mo><mi>length</mi><mo>/</mo><mn>25</mn><mo>&#x230B;</mo><mo>&#xD7;</mo><mn>25</mn><mo>;</mo><mi>accuracy</mi><mo>=</mo><mi>matched</mi><mo>/</mo><mi>total</mi></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>Діапазон:</mtext><mspace width=\"0.5em\"/><mi>n</mi><mo>&#x2265;</mo><mn>15</mn><mo>,</mo><mi>len</mi><mo>&#x2265;</mo><mn>50</mn><mo>;</mo><mtext>одна довжина:</mtext><mspace width=\"0.5em\"/><mi>n</mi><mo>&#x2265;</mo><mn>5</mn></mrow></math>"},
    "viz_calc_segment_length_technical": {"en": "length = max(len(entry_eng), len(entry_rus)): we take the longer of the two because both texts contribute to the classification. y = 1[both_match]: we count a segment as correct only when both category and framing agree. Bins of 25 chars avoid sparse data; excluding len < 50 removes noisy very-short segments. n ≥ 15 per bin (range) and n ≥ 5 (single length) ensure the \"most accurate\" stat is not driven by tiny samples.", "uk": "length = max(довжин): беремо довшу, бо обидва тексти впливають на класифікацію. y = 1[збіг]: правильний лише коли збігаються категорія й фреймінг. Біни 25 символів уникaють розріджених даних; len<50 виключаємо. n≥15 (діапазон) і n≥5 (одна довжина): щоб «найточніше» не базувалося на малих вибірках."},
    "viz_calc_radar_simple": {"en": "axis_value(cat) is the number of segments in the selected documents with category cat. In all mode, selected_docs = all documents.", "uk": "axis_value(cat): кількість сегментів з cat у вибраних doc. У режимі all: усі документи."},
    "viz_calc_places_map_simple": {"en": "Place names are found by scanning full document text (English and Russian) with a geography gazetteer — independent of comparison category labels. Spelling variants are normalized, geocoded, and plotted. Bigger circles mean more text mentions; English and Russian occurrences count separately.", "uk": "Назви місць знаходимо скануванням повного тексту документа (англ. і рос.) за географічним словником — незалежно від міток категорій у таблиці порівняння. Вирівнюємо варіанти, геокодуємо й ставимо точку; більше коло — більше згадок у тексті."},
    "viz_calc_places_map_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>marker_size</mi><mo>(</mo><mi>place</mi><mo>)</mo><mo>&#x221D;</mo><mi>segment_mentions</mi><mo>(</mo><mi>place</mi><mo>)</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>marker_size</mi><mo>(</mo><mi>place</mi><mo>)</mo><mo>&#x221D;</mo><mi>segment_mentions</mi><mo>(</mo><mi>place</mi><mo>)</mo></mrow></math>"},
    "viz_calc_places_map_technical": {"en": "Corpus gazetteer scan over raw_text_en and raw_text per document. mention_count(place) = non-overlapping gazetteer hits after normalization. View links use text offsets in the illuminator (similar to comparison navigation, not row-index-only).", "uk": "Скан словника по raw_text_en і raw_text. mention_count(place) = згадки після нормалізації. View — за зсувами в тексті (подібно до таблиці, але не лише row_index)."},
    "viz_calc_mismatch_flow_simple": {"en": "Table of human vs AI framing label pairs. Each cell counts aligned passages with that AI label (row) and human label (column). Only taxonomy framing labels are included. This compares the two label sets; it is not a single-label distribution.", "uk": "Таблиця пар фреймінгу ШІ та експерта. Кожна клітинка рахує уривки з міткою ШІ (рядок) та експерта (стовпець). Лише мітки фреймінгу з таксономії. Це порівняння двох наборів міток, а не розподіл однієї мітки."},
    "viz_calc_mismatch_flow_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>flow</mi><mo>(</mo><mi>h</mi><mo>,</mo><mi>l</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>human_fram</mi><mo>=</mo><mi>h</mi><mo>&#x2227;</mo><mi>llm_fram</mi><mo>=</mo><mi>l</mi><mo>}</mo><mo>|</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>flow</mi><mo>(</mo><mi>h</mi><mo>,</mo><mi>l</mi><mo>)</mo><mo>=</mo><mtext>кількість сегментів</mtext></mrow></math>"},
    "viz_calc_mismatch_flow_technical": {"en": "flow(h, l) = |{s : human_fram=h ∧ llm_fram=l}| over aligned comparison rows. Same counts as the framing confusion matrix: rows are AI labels, columns are human labels. Pairs outside the active framing taxonomy are omitted.", "uk": "flow(h,l) = |{s : human_fram=h ∧ llm_fram=l}|. Ті самі числа, що в матриці плутанини фреймінгу: рядки = мітки ШІ, стовпці = мітки експерта. Пари поза таксономією пропускаються."},
    "viz_calc_doc_fingerprint_simple": {"en": "Each document is a stacked bar of framing counts: segment share per ideological layer. Bars are normalized to 100% within the document so you can compare shape, not raw length.", "uk": "Кожен документ: стовпчик із частками фреймінгу (ідеологічні шари). Нормалізація до 100% у межах документа для порівняння форми."},
    "viz_calc_doc_fingerprint_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>share</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mfrac><mrow><mi>count</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>fram</mi><mo>)</mo></mrow><mrow><msub><mo>&#x2211;</mo><mi>f</mi></msub><mi>count</mi><mo>(</mo><mi>doc</mi><mo>,</mo><mi>f</mi><mo>)</mo></mrow></mfrac></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>share</mi><mo>=</mo><mi>count</mi><mo>/</mo><mi>total</mi></mrow></math>"},
    "viz_calc_doc_fingerprint_technical": {"en": "count(doc, fram) = segments in doc with that framing label. share(doc, fram) = count / Σ_f count(doc, f). Stacking shows the framing mix; normalization removes document length bias.", "uk": "count(doc, fram) за обраним джерелом міток. share = count / сума по фреймінгах. Нормалізація прибирає вплив довжини документа."},
    "viz_calc_terms_by_framing_simple": {"en": "Most frequent segment phrases per framing strategy, grouped by the selected label source (AI or human expert).", "uk": "Для кожного фреймінгу: найчастіші фрази сегментів, згруповані за обраним джерелом міток (ШІ або експерт)."},
    "viz_calc_terms_by_framing_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>count</mi><mo>(</mo><mi>term</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>phrase</mi><mo>(</mo><mi>s</mi><mo>)</mo><mo>=</mo><mi>term</mi><mo>&#x2227;</mo><mi>framing</mi><mo>(</mo><mi>s</mi><mo>)</mo><mo>=</mo><mi>fram</mi><mo>}</mo><mo>|</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>count</mi><mo>(</mo><mi>term</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mtext>кількість сегментів</mtext></mrow></math>"},
    "viz_calc_terms_by_framing_technical": {"en": "phrase(s) is entry_eng, entry_rus, or both per the segment text language setting. Terms ranked by count(term, fram); top N is configurable.", "uk": "phrase(s): EN, RU або обидва. Ранжування за count(term, fram); топ N налаштовується."},
    "viz_calc_term_framing_heatmap_simple": {"en": "Rows are frequent words tokenized from segment text; columns are framing strategies. Each cell counts how often that word appears in segments with that framing. Darker cells mean more co-occurrences.", "uk": "Рядки: часті слова з тексту сегментів; стовпці: фреймінг. Клітинка = скільки разів слово зустрічається в сегментах з цим фреймінгом."},
    "viz_calc_term_framing_heatmap_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cell</mi><mo>(</mo><mi>word</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>&#x2211;</mo><msub><mn>1</mn><mrow><mo>[</mo><mi>word</mi><mo>&#x2208;</mo><mi>tokens</mi><mo>(</mo><mi>s</mi><mo>)</mo><mo>&#x2227;</mo><mi>framing</mi><mo>(</mo><mi>s</mi><mo>)</mo><mo>=</mo><mi>fram</mi><mo>]</mo></mrow></msub></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cell</mi><mo>(</mo><mi>word</mi><mo>,</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mtext>сума по сегментах</mtext></mrow></math>"},
    "viz_calc_term_framing_heatmap_technical": {"en": "tokens(s) are word tokens from segment text (stopwords removed, min length 3). cell(word, fram) sums over segments where the word appears at least once and framing matches. Rows are the top N words by total count across framings.", "uk": "tokens(s): слова з тексту (без стоп-слів, min 3). cell = сума по сегментах. Рядки: топ N слів."},
    "viz_calc_voyant_simple": {"en": "These panels embed Voyant Tools from voyant-tools.org on a fixed project corpus. Tokenization, stopwords, and chart layouts are handled inside Voyant.", "uk": "Панелі вбудовують Voyant Tools з voyant-tools.org на фіксованому корпусі проєкту. Токенізація, стоп-слова та макети діаграм задаються в Voyant."},
    "viz_calc_voyant_equations": {"en": "<p style=\"margin:0;font-size:0.9rem;color:#4a5568;\">No equations (external tool).</p>", "uk": "<p style=\"margin:0;font-size:0.9rem;color:#4a5568;\">Без формул (зовнішній інструмент).</p>"},
    "viz_calc_voyant_technical": {"en": "The corpus and tool settings are fixed for this project. Voyant runs on its own site; counts and layouts follow the controls inside each embedded view.", "uk": "Корпус і параметри інструментів зафіксовані для цього проєкту. Voyant працює на власному сайті; підрахунки та макети керуються елементами всередині кожного вбудованого перегляду."},
    "viz_calc_radar_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>axis_value</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>&#x2208;</mo><mtext>selected_docs</mtext><mo>:</mo><mi>s</mi><mo>.</mo><mi>category</mi><mo>=</mo><mi>cat</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>all mode:</mtext><mspace width=\"0.5em\"/><mtext>selected_docs = all documents</mtext></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>axis_value</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mtext>кількість сегментів з cat у вибраних doc</mtext></mrow></math>"},
    "viz_calc_radar_technical": {"en": "axis_value(cat) = |{s ∈ selected_docs : s.category = cat}|. Each axis shows one category's count so we can compare the shape of documents. In single mode, selected_docs = one document. In compare mode, multiple documents overlaid. In all mode, selected_docs = all documents so we see the aggregate profile.", "uk": "axis_value(cat) = |{s ∈ selected_docs : s.category = cat}|. Кожна вісь = одна категорія. All mode: selected_docs = усі документи."},
    "viz_calc_agreement_cat_simple": {"en": "Agreement between AI and human expert by category. matched(cat) = segments where both chose cat. total(cat) = segments where the human chose cat (we use human as the denominator because we are measuring LLM accuracy against ground truth). agreement = 100 × matched / total.", "uk": "Вимірюємо згоду LLM з експертом по категоріях. matched = де обидва обрали cat; total = де human обрала cat. agreement = 100 × matched / total. total базується на human як еталоні."},
    "viz_calc_agreement_cat_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>matched</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>human_cat</mi><mo>=</mo><mi>cat</mi><mo>&#x2227;</mo><mi>llm_cat</mi><mo>=</mo><mi>cat</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>total</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>human_cat</mi><mo>=</mo><mi>cat</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>agreement</mi><mo>(</mo><mi>cat</mi><mo>)</mo><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mfrac><mrow><mi>matched</mi><mo>(</mo><mi>cat</mi><mo>)</mo></mrow><mrow><mi>total</mi><mo>(</mo><mi>cat</mi><mo>)</mo></mrow></mfrac></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>matched</mi><mo>=</mo><mtext>сегменти де human=llm=cat</mtext></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>agreement</mi><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mi>matched</mi><mo>/</mo><mi>total</mi></mrow></math>"},
    "viz_calc_agreement_cat_technical": {"en": "matched(cat) = |{s : human_cat=cat ∧ llm_cat=cat}|. total(cat) = |{s : human_cat=cat}|. We use human as the reference: total counts only segments the human labelled with that category, so we measure \"of the segments the human said were cat, what share did the LLM get right?\" agreement = 100 × matched / total.", "uk": "matched = |{s : human_cat=cat ∧ llm_cat=cat}|. total = |{s : human_cat=cat}|. human = еталон; agreement = 100 × matched / total."},
    "viz_calc_agreement_fram_simple": {"en": "Same as agreement by category, but for framing. Agreement between AI and human expert by framing. matched(fram) = segments where both chose that framing. total(fram) = segments where human chose it. agreement = 100 × matched / total. Category and framing are scored separately.", "uk": "Те саме для фреймінгу. matched = де обидва обрали fram; total = де human обрала. agreement = 100 × matched / total. Категорія й фреймінг оцінюються окремо."},
    "viz_calc_agreement_fram_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>matched</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>human_fram</mi><mo>=</mo><mi>fram</mi><mo>&#x2227;</mo><mi>llm_fram</mi><mo>=</mo><mi>fram</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>total</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>human_fram</mi><mo>=</mo><mi>fram</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>agreement</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mfrac><mrow><mi>matched</mi><mo>(</mo><mi>fram</mi><mo>)</mo></mrow><mrow><mi>total</mi><mo>(</mo><mi>fram</mi><mo>)</mo></mrow></mfrac></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>agreement</mi><mo>(</mo><mi>fram</mi><mo>)</mo><mo>=</mo><mn>100</mn><mo>&#xD7;</mo><mi>matched</mi><mo>/</mo><mi>total</mi></mrow></math>"},
    "viz_calc_agreement_fram_technical": {"en": "matched(fram) = |{s : human_fram=fram ∧ llm_fram=fram}|. total(fram) = |{s : human_fram=fram}|. Same logic as agreement_cat: human is the reference. We count framing separately because it is a distinct labelling dimension; the LLM may confuse framings (e.g. bureaucratic vs ideological) even when it gets categories right.", "uk": "matched = |{s : human_fram=fram ∧ llm_fram=fram}|. total = |{s : human_fram=fram}|. human = еталон; фреймінг оцінюється окремо."},
    "viz_calc_confusion_cat_simple": {"en": "Human vs AI category labels. Rows = human label, columns = LLM label. cell(h, l) = segments where human said h and LLM said l. The diagonal cell(c, c) is correct: both agreed. Off-diagonal cells are confusions: e.g. cell(events, actors) means the LLM said \"actors\" when the human said \"events\".", "uk": "Показуємо відповідність між human і LLM. Рядки = human; стовпці = LLM. cell(h, l) = де human=h, llm=l. Діагональ = правильні; поза діагоналлю = плутанина. Матриця показує, які категорії LLM плутає."},
    "viz_calc_confusion_cat_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cell</mi><mo>(</mo><mi>h</mi><mo>,</mo><mi>l</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>human_cat</mi><mo>=</mo><mi>h</mi><mo>&#x2227;</mo><mi>llm_cat</mi><mo>=</mo><mi>l</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>diagonal:</mtext><mspace width=\"0.5em\"/><mi>cell</mi><mo>(</mo><mi>c</mi><mo>,</mo><mi>c</mi><mo>)</mo><mo>=</mo><mtext>correct predictions</mtext></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cell</mi><mo>(</mo><mi>h</mi><mo>,</mo><mi>l</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>human_cat</mi><mo>=</mo><mi>h</mi><mo>&#x2227;</mo><mi>llm_cat</mi><mo>=</mo><mi>l</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>діагональ:</mtext><mspace width=\"0.5em\"/><mi>cell</mi><mo>(</mo><mi>c</mi><mo>,</mo><mi>c</mi><mo>)</mo><mo>=</mo><mtext>правильні</mtext></mrow></math>"},
    "viz_calc_confusion_cat_technical": {"en": "cell(h, l) = |{s : human_cat=h ∧ llm_cat=l}|. Rows index human, columns index LLM, so we see the full mapping. Diagonal cell(c, c) = correct: human and LLM agreed. Off-diagonal = confusions. The matrix format reveals systematic errors: e.g. if cell(events, actors) is large, the LLM often confuses those two.", "uk": "cell(h, l) = |{s : human_cat=h ∧ llm_cat=l}|. Діагональ = правильні; поза діагоналлю = плутанина. Матриця виявляє систематичні помилки."},
    "viz_calc_confusion_fram_simple": {"en": "Same as category confusion, but for framing. Rows = human framing, columns = LLM framing. cell(h, l) = segments where human said h and LLM said l. The matrix shows which framings are mixed up.", "uk": "Те саме для фреймінгу. Рядки = human; стовпці = LLM. cell(h, l) = де human=h, llm=l. Показує, які фреймінги LLM плутає."},
    "viz_calc_confusion_fram_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cell</mi><mo>(</mo><mi>h</mi><mo>,</mo><mi>l</mi><mo>)</mo><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>human_fram</mi><mo>=</mo><mi>h</mi><mo>&#x2227;</mo><mi>llm_fram</mi><mo>=</mo><mi>l</mi><mo>}</mo><mo>|</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cell</mi><mo>(</mo><mi>h</mi><mo>,</mo><mi>l</mi><mo>)</mo><mo>=</mo><mtext>кількість сегментів</mtext></mrow></math>"},
    "viz_calc_confusion_fram_technical": {"en": "cell(h, l) = |{s : human_fram=h ∧ llm_fram=l}|. Same structure as confusion_cat: rows = human, columns = LLM. Framing confusions matter because they reflect how well the LLM captures language style, not just content. Off-diagonal cells show which framings are systematically confused.", "uk": "cell(h, l) = |{s : human_fram=h ∧ llm_fram=l}|. Структура як confusion_cat. Поза діагоналлю = плутанина фреймінгу."},
    "viz_calc_mismatch_simple": {"en": "Error types by category and framing. both_match = segments where human and LLM agree on both category and framing. cat_only = category right, framing wrong (LLM got content but not style). fram_only = framing right, category wrong. both_mismatch = both wrong. The four buckets show whether errors fall on category, framing, or both.", "uk": "Розбиваємо типи помилок. both_match = обидва збіги. cat_only = категорія вірна, фреймінг ні. fram_only = фреймінг вірний, категорія ні. both_mismatch = обидва не збігаються. Чотири групи показують, де LLM помиляється."},
    "viz_calc_mismatch_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>both_match</mi><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>cat_match</mi><mo>&#x2227;</mo><mi>fram_match</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>cat_only</mi><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>cat_match</mi><mo>&#x2227;</mo><mo>&#xAC;</mo><mi>fram_match</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>fram_only</mi><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mi>fram_match</mi><mo>&#x2227;</mo><mo>&#xAC;</mo><mi>cat_match</mi><mo>}</mo><mo>|</mo></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>both_mismatch</mi><mo>=</mo><mo>|</mo><mo>{</mo><mi>s</mi><mo>:</mo><mo>&#xAC;</mo><mi>cat_match</mi><mo>&#x2227;</mo><mo>&#xAC;</mo><mi>fram_match</mi><mo>}</mo><mo>|</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>both_match</mi><mo>=</mo><mi>cat</mi><mo>&#x2227;</mo><mi>fram</mi><mo>;</mo><mi>cat_only</mi><mo>=</mo><mi>cat</mi><mo>&#x2227;</mo><mo>&#xAC;</mo><mi>fram</mi></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mi>fram_only</mi><mo>=</mo><mi>fram</mi><mo>&#x2227;</mo><mo>&#xAC;</mo><mi>cat</mi><mo>;</mo><mi>both_mismatch</mi><mo>=</mo><mo>&#xAC;</mo><mi>cat</mi><mo>&#x2227;</mo><mo>&#xAC;</mo><mi>fram</mi></mrow></math>"},
    "viz_calc_mismatch_technical": {"en": "both_match = |{s : cat_match ∧ fram_match}|. cat_only = |{s : cat_match ∧ ¬fram_match}|: category correct but framing wrong. fram_only = |{s : fram_match ∧ ¬cat_match}|: framing correct but category wrong. both_mismatch = |{s : ¬cat_match ∧ ¬fram_match}|. We split by category and framing because they are independent; a segment can be right on one and wrong on the other. The breakdown shows which error type dominates.", "uk": "both_match = |{s : cat_match ∧ fram_match}|. cat_only = категорія вірна, фреймінг ні. fram_only = фреймінг вірний, категорія ні. both_mismatch = обидва не збігаються. Розбивка показує домінуючий тип помилки."},
    "viz_calc_doc_similarity_simple": {"en": "Each document is represented by its framing profile: the proportion of segments in each framing category. Documents compared with cosine similarity. Values range from 0 to 1. A score of 1 means two documents have identical framing profiles (same mix of Institutional, Ideological, Action-Focused, etc.), even if they are different documents. The diagonal (document vs itself) is shown blank (it would always be 1).", "uk": "Кожен документ представлений профілем фреймінгу: частка сегментів у кожній категорії. Порівняння: косинусна схожість. Значення від 0 до 1. 1 означає ідентичні профілі фреймінгу (той самий розподіл Institutional, Ideological тощо). Діагональ (документ з собою) показана порожньою."},
    "viz_calc_doc_similarity_equations": {"en": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><msub><mi>v</mi><mi>doc</mi></msub><mo>(</mo><mi>f</mi><mo>)</mo><mo>=</mo><mfrac><mrow><mtext>segments in doc with framing </mtext><mi>f</mi></mrow><mrow><mtext>total segments in doc</mtext></mrow></mfrac></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>cos</mtext><mo>(</mo><mi>A</mi><mo>,</mo><mi>B</mi><mo>)</mo><mo>=</mo><mfrac><mrow><mi>A</mi><mo>&#x22C5;</mo><mi>B</mi></mrow><mrow><mo>&#x2016;</mo><mi>A</mi><mo>&#x2016;</mo><mo>&#x00D7;</mo><mo>&#x2016;</mo><mi>B</mi><mo>&#x2016;</mo></mrow></mfrac><mo>&#x2208;</mo><mo>[</mo><mn>0</mn><mo>,</mo><mn>1</mn><mo>]</mo></mrow></math>", "uk": "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><msub><mi>v</mi><mi>doc</mi></msub><mo>(</mo><mi>f</mi><mo>)</mo><mo>=</mo><mfrac><mrow><mtext>сегменти з фреймінгом </mtext><mi>f</mi></mrow><mrow><mtext>всього сегментів</mtext></mrow></mfrac></mrow></math><math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"block\"><mrow><mtext>cos</mtext><mo>(</mo><mi>A</mi><mo>,</mo><mi>B</mi><mo>)</mo><mo>=</mo><mfrac><mrow><mi>A</mi><mo>&#x22C5;</mo><mi>B</mi></mrow><mrow><mo>&#x2016;</mo><mi>A</mi><mo>&#x2016;</mo><mo>&#x00D7;</mo><mo>&#x2016;</mo><mi>B</mi><mo>&#x2016;</mo></mrow></mfrac></mrow></math>"},
    "viz_calc_doc_similarity_technical": {"en": "v_doc(f) = proportion of segments in doc with framing f. Each document is a vector over framing categories, normalized so components sum to 1. Cosine similarity cos(A, B) = (A·B)/(||A|| ||B||) measures the angle between vectors: 1 when identical (or proportional), 0 when orthogonal. Two different documents can have similarity 1 if they share the same framing distribution.", "uk": "v_doc(f) = частка сегментів з фреймінгом f. Документ = вектор по категоріях фреймінгу. cos(A,B) = (A·B)/(||A|| ||B||). 1 = ідентичні профілі; 0 = ортогональні. Різні документи можуть мати 1, якщо мають однаковий розподіл."},
    "viz_read_wordcloud": {"en": "Larger words appear more often in the selected text. Compare the English and Russian clouds side by side when both are shown.", "uk": "Більші слова з’являються частіше у вибраному тексті. Порівнюйте англійську та російську хмари, коли обидві видно."},
    "viz_read_heatmap": {"en": "Each cell counts passages that combine a content topic (rows) with a writing style (columns). Darker teal means more passages. Look for the darkest cells to see common topic and tone pairings.", "uk": "Кожна клітинка рахує уривки з певною темою (рядки) та стилем (стовпці). Темніший бірюзовий колір означає більше уривків. Шукайте найтемніші клітинки для типових поєднань теми й тону."},
    "viz_read_per_doc_cat": {"en": "Each bar is one document. Bar height shows how many passages use a given content topic in that file. Taller bars mean the topic appears more often there. Compare colours across documents to spot differences.", "uk": "Кожен стовпчик — один документ. Висота показує, скільки уривків мають дану тему. Вищі стовпчики означають частішу тему. Порівнюйте кольори між документами."},
    "viz_read_per_doc_fram": {"en": "Each bar is one document. Bar height shows how many passages use a given writing style in that file. Taller bars mean that style is more common there.", "uk": "Кожен стовпчик — один документ. Висота показує, скільки уривків мають даний стиль. Вищі стовпчики означають частіший стиль у цьому файлі."},
    "viz_read_pie_cat": {"en": "Each slice is a share of all passages by content topic. Bigger slices mean that topic takes up more of the selected material. Colours match the glossary legend.", "uk": "Кожен сектор — частка усіх уривків за темою змісту. Більші сектори означають частішу тему. Кольори відповідають легенді глосарію."},
    "viz_read_pie_fram": {"en": "Each slice is a share of all passages by writing style. Bigger slices mean that style is more common overall. Colours match the glossary legend.", "uk": "Кожен сектор — частка уривків за стилем. Більші сектори означають частіший стиль. Кольори відповідають легенді глосарію."},
    "viz_read_terms_cat": {"en": "Each bar is one content topic. Bar length is the count of unique segment phrases labelled with that topic.", "uk": "Кожна смуга — одна тема змісту. Довжина показує кількість унікальних фраз сегментів з цією міткою."},
    "viz_read_terms_fram": {"en": "Each bar is one writing style. Bar length is the count of unique segment phrases labelled with that style.", "uk": "Кожна смуга — один стиль. Довжина показує кількість унікальних фраз сегментів з цією міткою."},
    "viz_read_vocab_diversity": {"en": "Each point is one document. Higher on the chart means the document uses more distinct words relative to its length. Documents far apart differ in how varied their vocabulary is.", "uk": "Кожна точка — один документ. Вище на графіку означає більше різних слів відносно довжини. Віддалені точки мають різну різноманітність словника."},
    "viz_read_trends": {"en": "Lines track how often each label appears from one document to the next in archive order. A rising line means that label becomes more common later in the set.", "uk": "Лінії показують, як часто кожна мітка з’являється від документа до документа в порядку архіву. Зростаюча лінія означає частішу мітку далі в наборі."},
    "viz_read_segment_length": {"en": "The box above the chart highlights which passage length range gets the best agreement between human and AI labels. Each dot is one passage: left to right is length, and position shows whether category and framing both matched.", "uk": "Блок над графіком показує діапазон довжини з найкращою згодою між експертом і ШІ. Кожна крапка — один уривок: вліво-вправо довжина, положення показує збіг категорії та стилю."},
    "viz_read_places_map": {"en": "Pins mark place names found in full document text. Click a pin for mention snippets; View opens the illuminator at that text position. Counts are gazetteer mentions, not comparison-table rows.", "uk": "Мітки — місця з повного тексту документа. Клацніть мітку для уривків; View відкриває підсвітку в тексті. Лічильники — згадки словника, не рядки таблиці."},
    "viz_read_voyant": {"en": "These panels embed Voyant Tools from another site. They show patterns in a fixed project corpus and do not change when you switch documents in this site.", "uk": "Ці панелі вбудовують Voyant Tools з іншого сайту. Вони показують закономірності у фіксованому корпусі проєкту і не змінюються, коли ви перемикаєте документи тут."},
    "viz_read_radar": {"en": "Each axis is one content topic. The shape shows how many passages in the selected document or documents use each topic. A bulge outward means that topic is common. Overlay multiple documents to compare profiles.", "uk": "Кожна вісь — одна тема змісту. Форма показує, скільки уривків мають кожну тему у вибраних документах. Випинання назовні означає частішу тему. Накладіть кілька документів для порівняння."},
    "viz_read_mismatch_flow": {"en": "Rows show what the AI labelled each passage. Columns show what the human expert labelled it. The number in a cell is how many passages had that pair. Diagonal cells (same label on both sides) are agreements. Other filled cells are mismatches. The list above the table calls out the largest mismatch pairs.", "uk": "Рядки показують мітку ШІ для уривка. Стовпці показують мітку експерта. Число в клітинці показує, скільки уривків мали таку пару. Клітинки на діагоналі (однакова мітка) це збіги. Інші заповнені клітинки це розбіжності. Список над таблицею виділяє найбільші пари розбіжностей."},
    "viz_read_doc_fingerprint": {"en": "Each row is a document. Coloured blocks show the mix of content topics or writing styles in order through the file. Similar stripe patterns suggest similar internal structure.", "uk": "Кожен ряд — один документ. Кольорові блоки показують чергування тем або стилів у файлі. Схожі смуги означають схожу внутрішню структуру."},
    "viz_read_doc_similarity": {"en": "Each cell compares two documents. Darker green means their overall writing-style mix is more alike. The diagonal is blank because a document compared to itself would always be a perfect match.", "uk": "Кожна клітинка порівнює два документи. Темніший зелений означає схожіший розподіл стилів. Діагональ порожня, бо документ із собою завжди дав би повний збіг."},
    "viz_read_terms_by_framing": {"en": "Each group lists common words for one writing style. Longer bars mean the word appears more often in passages with that style. Scan groups side by side to see which words belong to which tone.", "uk": "Кожна група — часті слова одного стилю. Довші смуги означають частіше слово в уривках цього стилю. Порівнюйте групи, щоб побачити слова кожного тону."},
    "viz_read_term_framing_heatmap": {"en": "Rows are words and columns are writing styles. Darker cells mean the word appears more often in passages with that style. Look down a column for words tied to one tone, or across a row for where one word shows up.", "uk": "Рядки — слова, стовпці — стилі. Темніші клітинки означають частіше слово в уривках цього стилю. Дивіться вниз по стовпцю для слів одного тону або вздовж рядка для одного слова."},
    "viz_read_agreement_cat": {"en": "Each bar is one content topic. Height shows what share of human-labelled passages the AI got right for that topic. Lower bars flag topics where the model struggles.", "uk": "Кожен стовпчик — одна тема. Висота показує частку правильних міток ШІ для цієї теми. Нижчі стовпчики позначають теми, де модель часто помиляється."},
    "viz_read_agreement_fram": {"en": "Each bar is one writing style. Height shows what share of human-labelled passages the AI matched for that style. Lower bars flag styles the model often misses.", "uk": "Кожен стовпчик — один стиль. Висота показує частку збігів ШІ для цього стилю. Нижчі стовпчики позначають стилі, які модель часто пропускає."},
    "viz_read_confusion_cat": {"en": "Rows are human labels and columns are AI labels. Darker cells mean more passages landed in that pairing. Look off the diagonal to see common mislabels.", "uk": "Рядки — мітки експерта, стовпці — мітки ШІ. Темніші клітинки означають більше уривків у цій парі. Поза діагоналлю видно типові помилки."},
    "viz_read_confusion_fram": {"en": "Rows are human writing styles and columns are AI styles. Darker cells mean more passages were paired that way. Cells off the diagonal show where the AI picked a different style.", "uk": "Рядки — стилі експерта, стовпці — стилі ШІ. Темніші клітинки означають більше таких пар. Поза діагоналлю видно, де ШІ обрав інший стиль."},
    "viz_read_mismatch": {"en": "Bars split mismatches into four types: both labels wrong, category only wrong, framing only wrong, or both correct. See which error type is largest to know what to improve first.", "uk": "Стовпчики ділять розбіжності на чотири типи: обидві мітки невірні, лише категорія, лише стиль, або обидві вірні. Найбільший тип помилки показує, з чого почати покращення."},
}


def _effective_ui_translations(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Deep copy of UI strings with optional merges from config.report.ui_translation_overrides."""
    merged = copy.deepcopy(_UI_TRANSLATIONS)
    overrides = ((config or {}).get("report") or {}).get("ui_translation_overrides") or {}
    if not isinstance(overrides, dict):
        return merged
    for key, langs in overrides.items():
        if not isinstance(key, str) or not isinstance(langs, dict):
            continue
        base = merged.setdefault(key, {"en": "", "uk": ""})
        for lg in ("en", "uk"):
            val = langs.get(lg)
            if isinstance(val, str) and val.strip():
                base[lg] = val
    return merged


def _framings_excluded_from_document_ui(config: Optional[Dict[str, Any]]) -> Set[str]:
    """Framing ids (canonical labels) omitted from the HTML report: doc view, glossary, Research Lab viz, heatmaps, etc.

    If ``report.document_ui_exclude_framings`` is absent, omit Generic variants (experiment GT commonly drops these rows).
    If set to an empty list, nothing is omitted (full taxonomy in UI).
    """
    rep = (config or {}).get("report") or {}
    raw = rep.get("document_ui_exclude_framings")
    if raw is None:
        return {"Generic / Neutral Language", "Generic / Neutral"}
    if not isinstance(raw, list):
        return set()
    return {str(x).strip() for x in raw if str(x).strip()}


def _filter_framings_for_document_ui(
    framings: List[Dict[str, Any]],
    config: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    excl = _framings_excluded_from_document_ui(config)
    if not excl:
        return list(framings)
    out: List[Dict[str, Any]] = []
    for f in framings:
        fid = str(f.get("id") or f.get("label_en") or "").strip()
        if not fid:
            continue
        disp = display_framing_for_ui(fid)
        if fid in excl or disp in excl:
            continue
        out.append(f)
    return out


def _framing_label_excluded_from_report_ui(framing_label: Optional[str], config: Optional[Dict[str, Any]]) -> bool:
    """True if a stats/comparison framing key should be dropped from viz payloads and glossary term grouping."""
    if not framing_label or not str(framing_label).strip():
        return False
    excl = _framings_excluded_from_document_ui(config)
    if not excl:
        return False
    s = str(framing_label).strip()
    canon = display_framing_for_ui(s)
    checks = {s, canon} - {""}
    return bool(checks & excl)


def _filter_framing_counts_dict_for_report_ui(
    d: Dict[str, Any],
    cat_ids: Set[str],
    config: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Drop glossary-category bleed-through and report-excluded framings from count maps embedded in viz JSON."""
    if not d:
        return {}
    out: Dict[str, Any] = {}
    for k, v in d.items():
        if k in cat_ids or _normalize_for_group(k) in cat_ids:
            continue
        if _framing_label_excluded_from_report_ui(str(k), config):
            continue
        out[k] = v
    return out


# Canonical framing colours so server and JS text view always use them
_FRAMING_COLOUR_FALLBACK = {
    "Action-Focused Language": "#9333ea",
    "Ideological Phrasing (Normalizing)": "#ca8a04",
    "Generic / Neutral Language": "#15803d",
    "Generic / Neutral": "#15803d",
    "Institutional / Bureaucratic Lingo": "#2563eb",
    "Ideological Framing (Discrediting)": "#dc2626",
}

# Ukrainian JCUKEN. Letters ё ы э ъ share the bottom row with Shift / Space / Backspace for Russian originals text.
_CYRILLIC_KEYBOARD_UA_ROWS: Tuple[Tuple[str, ...], ...] = (
    ("й", "ц", "у", "к", "е", "н", "г", "ш", "щ", "з", "х", "ї"),
    ("ф", "і", "в", "а", "п", "р", "о", "л", "д", "ж", "є"),
    ("я", "ч", "с", "м", "и", "т", "ь", "б", "ю", "ґ"),
)
_CYRILLIC_KEYBOARD_RU_ACCESSORY: Tuple[str, ...] = ("ё", "ы", "э", "ъ")


def _cyrillic_keyboard_html(doc_id: str, *, logo_href: Optional[str] = None) -> str:
    esc_id = html_module.escape(doc_id)

    def letter_key(ch: str, extra_class: str = "") -> str:
        lo = ch.lower()
        ec = f" {extra_class}" if extra_class else ""
        return (
            f'<button type="button" class="cyr-key-ins{ec}" data-tab="{esc_id}" '
            f'data-base="{html_module.escape(lo)}">{html_module.escape(lo)}</button>'
        )

    rows_out: List[str] = []
    r0 = "".join(letter_key(c) for c in _CYRILLIC_KEYBOARD_UA_ROWS[0])
    rows_out.append(f'<div class="cyrillic-keyboard-row kb-row-top kb-stagger-1">{r0}</div>')
    rk_mid = "".join(letter_key(c) for c in _CYRILLIC_KEYBOARD_UA_ROWS[1])
    rows_out.append(f'<div class="cyrillic-keyboard-row kb-stagger-2">{rk_mid}</div>')
    letters_bottom = "".join(letter_key(c) for c in _CYRILLIC_KEYBOARD_UA_ROWS[2])
    caps_btn = (
        f'<button type="button" class="cyr-key-mod cyr-key-caps" data-tab="{esc_id}" '
        f'data-i18n="cyrillic_key_caps" data-i18n-title="cyrillic_key_caps_title">Caps Lock</button>'
    )
    rows_out.append(f'<div class="cyrillic-keyboard-row kb-stagger-2">{caps_btn}{letters_bottom}</div>')
    ru_keys = "".join(letter_key(c, "cyr-key-bottom-letter") for c in _CYRILLIC_KEYBOARD_RU_ACCESSORY)
    shift_btn = (
        f'<button type="button" class="cyr-key-mod cyr-key-shift" data-tab="{esc_id}" '
        f'data-i18n="cyrillic_key_shift" data-i18n-title="cyrillic_key_shift_title">⇧ Shift</button>'
    )
    space_btn = (
        f'<button type="button" class="cyr-key-ins cyr-key-space" data-tab="{esc_id}" data-base=" ">Space</button>'
    )
    back_btn = (
        f'<button type="button" class="cyr-key-mod cyr-key-backsp" data-tab="{esc_id}" '
        f'data-i18n="cyrillic_key_backspace">⌫</button>'
    )
    rows_out.append(
        f'<div class="cyrillic-keyboard-row kb-stagger-1 kb-row-bottom">{shift_btn}{ru_keys}{space_btn}{back_btn}</div>'
    )
    inner = "\n".join(rows_out)
    logo_cell = ""
    brand_mod = ""
    text_mod = ""
    if logo_href:
        esc_logo = html_module.escape(logo_href, quote=True)
        logo_cell = (
            '<div class="typewriter-plaque-brand-logo-cell"><img class="typewriter-plaque-logo" '
            f'src="{esc_logo}" width="48" height="40" alt="Canadian Institute of Ukrainian Studies" '
            'loading="lazy" decoding="async"/></div>'
        )
    else:
        brand_mod = " typewriter-plaque-brand--solo"
        text_mod = " typewriter-plaque-brand-text--solo"
    text_block = (
        f'<div class="typewriter-plaque-brand-text{text_mod}">'
        '<span class="typewriter-plaque-adalet">Adalet</span>'
        "</div>"
    )
    model_strip = (
        '<div class="typewriter-plaque-model-strip" role="group" '
        f'aria-label="Model designation Liščák">'
        '<span class="typewriter-plaque-model-codicil" lang="en">Model</span>'
        f'<span class="typewriter-plaque-mark" lang="cs">Liščák</span>'
        "</div>"
    )
    if logo_cell:
        brand_row = f'<div class="typewriter-plaque-brand-top">{logo_cell}{text_block}</div>'
    else:
        brand_row = text_block
    return (
        f'<div class="typewriter-keyboard cyrillic-keyboard" data-caps-on="0" data-shift-next="0">'
        f'<div class="typewriter-plaque typewriter-plaque-brand{brand_mod}" id="cyrillic-popup-label-{esc_id}">'
        f"{brand_row}{model_strip}"
        f"</div>"
        f'<div class="cyrillic-keyboard-frame">{inner}</div></div>'
    )


def _pdf_repo_relative_path(
    doc: Dict[str, Any],
    *,
    pdf_root: str,
) -> Optional[str]:
    """Path to PDF relative to project root (posix), or None."""
    prp = doc.get("pdf_relative_path")
    if isinstance(prp, str) and prp.strip():
        parts = Path(prp.strip()).parts
        if ".." in parts:
            return None
        return Path(prp.strip()).as_posix()
    doc_id = doc.get("document_id", "")
    if not doc_id:
        return None
    found = _find_original_pdf(_REPORT_ROOT, str(doc_id), pdf_root=pdf_root)
    if not found:
        return None
    parts = Path(found).parts
    if ".." in parts:
        return None
    return Path(found).as_posix()


def _pdf_href_for_report(
    doc: Dict[str, Any],
    _out_dir: Path,
    *,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """PDF URL for iframe embed and open-in-tab.

    Magic pdf_public_base_url \"__SITE_RELATIVE__\": URL path only (same-origin as the
    published HTML). Use when PDFs are deployed alongside the report (e.g.
    docs/original_pdfs/ on GitHub Pages).

    Otherwise use an absolute HTTPS base (e.g. jsDelivr). raw.githubusercontent.com
    sends X-Frame-Options: deny and breaks embedded viewers.
    """
    doc_cfg = (config or {}).get("documents", {}) if config else {}
    pdf_root = _sanitize_pdf_root_rel(doc_cfg.get("original_pdfs_dir"))
    raw_base = (doc_cfg.get("pdf_public_base_url") or "").strip()

    repo_rel = _pdf_repo_relative_path(doc, pdf_root=pdf_root)
    if not repo_rel:
        return None

    segments = [s for s in repo_rel.split("/") if s != ""]
    encoded_rel = "/".join(quote(seg, safe="") for seg in segments)

    if raw_base == "__SITE_RELATIVE__":
        return encoded_rel

    public_base = raw_base.rstrip("/")
    if not public_base:
        return None
    return f"{public_base}/{encoded_rel}"


def _json_for_html_script(payload: Any) -> str:
    """Serialize JSON for embedding inside <script type=\"application/json\"> (avoid </script> break-out)."""
    return json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")


def _ensure_colours(categories: List[Dict], framings: List[Dict]) -> None:
    """In-place: assign a colour from the palette to any category or framing that has none or only #333."""
    used = set()
    for lst in (categories, framings):
        idx = 0
        for item in lst:
            c = (item.get("colour") or "").strip().lower()
            if not c or c in ("#333", "#333333"):
                while idx < len(_DEFAULT_PALETTE) and _DEFAULT_PALETTE[idx] in used:
                    idx += 1
                if idx < len(_DEFAULT_PALETTE):
                    item["colour"] = _DEFAULT_PALETTE[idx]
                    used.add(_DEFAULT_PALETTE[idx])
                    idx += 1
                else:
                    item["colour"] = "#333333"
            else:
                used.add(c)


from report.text_anchor import (
    assign_row_occurrence_in_full_text as _assign_row_occurrence_in_full_text,
    illuminator_nav_occurrences as _illuminator_nav_occurrences_from_anchor,
    normalize_segment_for_search as _normalize_segment_for_search,
    segment_occurrences as _segment_occurrences,
    segment_search_candidates as _segment_search_candidates,
)


def _normalize_term_key(s: str) -> str:
    """Normalize for term_synonyms lookup: strip, collapse whitespace."""
    if not s:
        return ""
    return " ".join((s or "").split())


def _load_term_synonyms() -> Dict[str, Dict[str, Any]]:
    """Load term_synonyms.json and build lookup map keyed by normalized (entry_eng, entry_rus).
    Returns dict: normalized_key -> {definition_eng, definition_rus, synonyms_eng, synonyms_rus}.
    Key format: normalize(entry_eng) + '\\t' + normalize(entry_rus) for JS compatibility."""
    path = _REPORT_ROOT / "config" / "term_synonyms.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    terms = data.get("term_synonyms", [])
    if not isinstance(terms, list):
        return {}
    lookup: Dict[str, Dict[str, Any]] = {}
    sep = "\t"
    for t in terms:
        eng = _normalize_term_key(t.get("entry_eng") or "")
        rus = _normalize_term_key(t.get("entry_rus") or "")
        if not eng and not rus:
            continue
        val = {
            "definition_eng": t.get("definition_eng") or "",
            "definition_rus": t.get("definition_rus") or "",
            "synonyms_eng": t.get("synonyms_eng") or [],
            "synonyms_rus": t.get("synonyms_rus") or [],
        }
        key = eng + sep + rus
        lookup[key] = val
        if eng and rus:
            rev_key = rus + sep + eng
            lookup[rev_key] = val
    return lookup


def _get_accepted_segments(
    full_text: str,
    aligned: List[Dict],
    entry_key: str,
) -> List[Tuple[int, int, str, Dict, int]]:
    """Return list of (idx, length, segment, row_dict, row_index) for segments that fit without overlap.

    Rows are matched to successive occurrences of the same substring (1st row → 1st ``foo``, 2nd → 2nd ``foo``),
    so repeated English phrases do not all collapse onto the first hit (which made the EN panel look truncated
    compared to Russian).

    Shorter segments still win when spans overlap (e.g. ``arrived`` vs ``delegation arrived``).
    Row index is position in aligned (so Eng and Rus panels pair by row).
    """
    if not full_text or not aligned:
        return []
    next_occurrence: Dict[str, int] = defaultdict(int)
    candidates: List[Tuple[int, int, str, Dict, int]] = []
    for row_index, r in enumerate(aligned):
        idx, length, matched, found = _assign_row_occurrence_in_full_text(
            full_text, r, entry_key, next_occurrence,
        )
        if not found:
            continue
        candidates.append((idx, length, matched, r, row_index))
    candidates.sort(key=lambda x: (x[1], x[0]))
    accepted: List[Tuple[int, int, str, Dict, int]] = []
    for item in candidates:
        idx, length, segment, r, row_index = item
        start, end = idx, idx + length
        if any(s < end and e > start for (s, e) in [(a[0], a[0] + a[1]) for a in accepted]):
            continue
        accepted.append(item)
    return accepted


def _illuminator_nav_occurrences(
    full_text: str,
    aligned: List[Dict],
    entry_key: str,
) -> Dict[int, Dict[str, Any]]:
    return _illuminator_nav_occurrences_from_anchor(full_text, aligned, entry_key)


def _bilingual_alignments_path(config: Dict[str, Any]) -> Path:
    out = config.get("output", {}).get("dir", "data/output")
    path = Path(out)
    if not path.is_absolute():
        path = _REPORT_ROOT / path
    return path / "bilingual_alignments.json"


def _illuminator_nav_index_script(
    doc_id: str,
    aligned: List[Dict],
    full_text_eng: str,
    full_text_rus: str,
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """Embedded JSON for bilingual illuminator navigation (precomputed EN↔RU passage anchors)."""
    payload_obj: Optional[Dict[str, Any]] = None
    if config:
        try:
            from align.bilingual import load_bilingual_alignments, nav_index_from_document

            align_path = _bilingual_alignments_path(config)
            align_data = load_bilingual_alignments(align_path)
            doc_align = (align_data.get("by_doc") or {}).get(doc_id)
            if doc_align:
                payload_obj = nav_index_from_document(doc_align)
        except Exception:
            payload_obj = None
    if payload_obj is None:
        eng = _illuminator_nav_occurrences(full_text_eng or "", aligned, "entry_eng")
        rus = _illuminator_nav_occurrences(full_text_rus or "", aligned, "entry_rus")
        payload_obj = {"eng": eng, "rus": rus, "rows": {}}
    payload = json.dumps(payload_obj, separators=(",", ":"), ensure_ascii=False)
    esc_id = html_module.escape(doc_id)
    return (
        f'<script type="application/json" id="illuminator-nav-{esc_id}" '
        f'class="illuminator-nav-data">{payload}</script>'
    )


def _import_extract_places_module() -> Any:
    import importlib.util

    path = _REPORT_ROOT / "scripts" / "extract_places.py"
    spec = importlib.util.spec_from_file_location("vozmezdie_extract_places", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load extract_places from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _import_geocode_places_module() -> Any:
    import importlib.util

    path = _REPORT_ROOT / "scripts" / "geocode_places.py"
    spec = importlib.util.spec_from_file_location("vozmezdie_geocode_places", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load geocode_places from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod



# ---------------------------------------------------------------------------
# Illuminator reading layout (display only).
#
# Panel text must stay character-for-character identical to the ingested
# document text: bilingual navigation, places-map links and range highlighting
# count characters across the panel's text nodes. Readability therefore comes
# from markup alone:
#   * newline runs are wrapped in small block "break" spans sized by CSS
#     (one size for a line break, a larger one for blank lines and headings);
#   * typed line wraps inside a sentence are left as plain whitespace, so the
#     sentence reflows, and line-end hyphenation ("ус-\nтановки") is hidden;
#   * archival markings such as "[Soviet emblem]" or "[закреслено]" get their
#     own muted gap span;
#   * short section titles in the body ("Discovery of a Leaflet") are flagged
#     as headings.
# Runs of spaces, tabs and indentation collapse because readable panels use
# ``white-space: normal``. Segment spans are never split or rewritten, because
# the page's filter script replaces their contents with plain text.
# ---------------------------------------------------------------------------

_TL_GAP_ATTRS = (
    'data-entry-eng="" data-entry-rus="" '
    'data-category="" data-framing="" data-category-colour="#333" data-framing-colour="#333" '
    'data-human-category="" data-human-framing="" data-human-category-colour="#333" data-human-framing-colour="#333" '
    'data-has-partner="true"'
)
_TL_BREAK_RE = re.compile(r"[ \t\u00a0\ufeff\r]*(?:\n[ \t\u00a0\ufeff\r]*)+")
_TL_NOTE_RE = re.compile(
    r"\[[^\[\]{}\n]{0,80}?"
    r"(?:emblem|manuscript|handwrit|crossed|stricken|stamp|seal|signature|signed|illegible|resolution|next page"
    r"|герб|рукопис|закреслен|печатк|штамп|підпис|нерозбірлив|резолюц)"
    r"[^\[\]{}\n]{0,80}?[\]}]",
    re.IGNORECASE,
)
_TL_LIST_RE = re.compile(r"^(?:[-–—*•·]|\d{1,2}[.)])\s")
_TL_SENTENCE_END_RE = re.compile(r"[.:;!?…»\"”)\]\d]$")
_TL_WS = " \t\u00a0\ufeff\r"
_TL_DANGLING_RE = re.compile(
    r"(?:^|\s)(?:of|the|a|an|and|or|in|on|at|to|for|with|by|from|about|against|as|into|over|under"
    r"|и|в|во|на|с|со|по|к|ко|о|об|от|для|из|у|за|над|под|при|без|или|а|но|что|й|та|до)$",
    re.IGNORECASE,
)


def _tl_layout(text: str) -> Dict[str, Any]:
    """Compute display-only layout marks for one document text (see block comment above)."""
    import bisect

    line_starts = [0] + [m.end() for m in re.finditer(r"\n", text)]
    n_lines = len(line_starts)
    stripped = []
    for i, start in enumerate(line_starts):
        end = (line_starts[i + 1] - 1) if i + 1 < n_lines else len(text)
        stripped.append(text[start:end].strip(_TL_WS))

    def is_heading_candidate(i: int) -> bool:
        s = stripped[i]
        if not (3 <= len(s) <= 90):
            return False
        if not (s[0].isupper() or s[0] in "«\"“"):
            return False
        if re.search(r"[.,;:!?…]$", s) or re.search(r"\d", s) or len(s.split()) > 12:
            return False
        if not re.search(r"[a-zа-яёіїєґ]", s):
            return False  # all-caps lines in the body are signature or addressee blocks
        if re.match(r"^[A-ZА-ЯЁІЇЄҐ]\.\s?[A-ZА-ЯЁІЇЄҐ]", s):
            return False  # initials: a signature such as "S. Mukha"
        if re.match(r"^(?:В|Во|На|По|При|За|С|Со|In|At|During|According|After|Before)\s", s):
            return False  # sentence openings ("В ходе расследования…") rather than section titles
        if _TL_LIST_RE.match(s) or _TL_NOTE_RE.search(s) or _TL_DANGLING_RE.search(s):
            return False  # a line ending in "of" / "по" is a wrapped sentence, not a title
        return True

    def is_place_line(i: int) -> bool:
        # Place line under a section title, e.g. "г. Черновцы" (lower-case abbreviation).
        s = stripped[i]
        return len(s) <= 40 and re.match(r"^(?:г|гор|с|пос|пгт|м|смт)\.\s?[A-ZА-ЯЁІЇЄҐ][^.,;:!?]*$", s) is not None

    def next_nonblank(i: int) -> Optional[int]:
        j = i + 1
        while j < n_lines and not stripped[j]:
            j += 1
        return j if j < n_lines else None

    # Headings only after the first real paragraph, so letterheads, stamps and
    # addressee blocks at the top of a document keep their plain look.
    body_line = next((i for i in range(n_lines) if len(stripped[i]) >= 110), n_lines)
    heading: Dict[int, str] = {}
    i = body_line + 1
    def prev_nonblank(i: int) -> Optional[int]:
        j = i - 1
        while j >= 0 and not stripped[j]:
            j -= 1
        return j if j >= 0 else None

    while i < n_lines:
        p = prev_nonblank(i)
        continues_title = p is not None and _TL_DANGLING_RE.search(stripped[p]) is not None
        if stripped[i] and is_heading_candidate(i) and not continues_title:
            chain = [i]
            j = next_nonblank(i)
            while j is not None and len(chain) < 3 and (is_heading_candidate(j) or is_place_line(j)):
                chain.append(j)
                j = next_nonblank(j)
            if j is not None and len(stripped[j]) >= 100 and not stripped[j][0].islower():
                heading[chain[0]] = "h"
                for k in chain[1:]:
                    heading[k] = "h2"
                i = j
                continue
            i = chain[-1] + 1
            continue
        i += 1

    marks: List[Tuple[int, int, str, str]] = []
    for m in _TL_BREAK_RE.finditer(text):
        s, e = m.start(), m.end()
        n_nl = text.count("\n", s, e)
        if n_nl == 0 or s == 0 or e >= len(text):
            continue  # leading/trailing whitespace simply collapses
        li = bisect.bisect_right(line_starts, s) - 1
        lj = bisect.bisect_right(line_starts, e) - 1
        prev_s, next_ch = stripped[li], text[e]
        if n_nl == 1:
            if s >= 2 and text[s - 1] == "-" and text[s - 2].isalpha() and next_ch.islower():
                marks.append((s - 1, e, "hy", ""))
                continue
            if (
                len(prev_s) >= 45
                and not _TL_SENTENCE_END_RE.search(prev_s)
                and not _TL_LIST_RE.match(prev_s)
                and (next_ch.islower() or next_ch == "(")
                and li not in heading
                and lj not in heading
            ):
                continue  # typed line wrap mid-sentence: let it reflow
        kind = "line" if n_nl == 1 else "para"
        if kind == "line" and li < body_line:
            kind = "hline"  # letterhead, stamps and file numbers stay compact
        if li in heading:
            kind = "after-head"  # also between a title and its place line
        elif lj in heading:
            kind = "head"
        marks.append((s, e, "br", kind))
    for m in _TL_NOTE_RE.finditer(text):
        marks.append((m.start(), m.end(), "note", ""))
    marks.sort()

    heading_ranges = []
    for li, cls in sorted(heading.items()):
        start = line_starts[li]
        end = (line_starts[li + 1] - 1) if li + 1 < n_lines else len(text)
        heading_ranges.append((start, end, cls))
    return {
        "marks": marks,
        "mark_starts": [m[0] for m in marks],
        "headings": heading_ranges,
        "heading_starts": [h[0] for h in heading_ranges],
    }


def _tl_heading_class(layout: Optional[Dict[str, Any]], pos: int) -> str:
    if not layout or not layout["headings"]:
        return ""
    import bisect

    k = bisect.bisect_right(layout["heading_starts"], pos) - 1
    if k >= 0:
        start, end, cls = layout["headings"][k]
        if start <= pos < end:
            return cls
    return ""


def _tl_render_gap(text: str, a: int, b: int, layout: Optional[Dict[str, Any]]) -> str:
    """HTML for unlabelled text text[a:b]: gap spans plus layout marks. Text content is unchanged."""
    if a >= b:
        return ""
    out: List[str] = []

    def emit(s: int, e: int, extra: str = "") -> None:
        if s >= e:
            return
        cls = "doc-entry doc-gap" + extra
        if " tl-note" in extra:
            frag = text[s:e].casefold()
            if any(
                mark in frag
                for mark in ("crossed out", "stricken", "закреслен", "закрещен", "crossed-out")
            ):
                cls += " tl-note-struck"
        h = _tl_heading_class(layout, s)
        if h:
            cls += f" tl-{h}"
        out.append(f'<span class="{cls}" {_TL_GAP_ATTRS}>{html_module.escape(text[s:e])}</span>')

    if not layout:
        emit(a, b)
        return "".join(out)
    import bisect

    pos = a
    k = max(bisect.bisect_left(layout["mark_starts"], a) - 1, 0)
    marks = layout["marks"]
    while k < len(marks) and marks[k][0] < b:
        s, e, typ, kind = marks[k]
        k += 1
        s, e = max(s, pos), min(e, b)
        if s >= e:
            continue
        emit(pos, s)
        piece = html_module.escape(text[s:e])
        if typ == "br":
            out.append(f'<span class="tl-br tl-br-{kind}" aria-hidden="true">{piece}</span>')
        elif typ == "hy":
            out.append(f'<span class="tl-hy" aria-hidden="true">{piece}</span>')
        else:
            emit(s, e, " tl-note")
        pos = e
    emit(pos, b)
    return "".join(out)


def _spans_to_html(
    full_text: str,
    accepted: List[Tuple],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
    partner_row_indices: Optional[Set[int]] = None,
) -> str:
    """Build HTML from full text and list of (idx, length, segment, row_dict) or (idx, length, segment, row_dict, row_index).
    When partner_row_indices is set, accepted must be 5-tuples; spans with row_index not in partner_row_indices get
    data-has-partner=\"false\" (no public styling or tooltip — avoids implying translation issues)."""
    if not full_text and not accepted:
        return ""
    accepted_sorted = sorted(accepted, key=lambda x: x[0])
    layout = _tl_layout(full_text) if full_text else None
    parts: List[str] = []
    pos = 0
    for item in accepted_sorted:
        if len(item) == 5:
            idx, length, segment, r, row_index = item
            has_partner = partner_row_indices is not None and row_index in partner_row_indices
        else:
            idx, length, segment, r = item
            has_partner = True
        if idx > pos:
            gap_html = _tl_render_gap(full_text, pos, idx, layout)
            if gap_html:
                parts.append(gap_html)
        cat_raw = str(r.get("llm_category") or "")
        human_cat_raw = str(r.get("human_category") or "")
        fram_raw = str(r.get("llm_framing") or "")
        human_fram_raw = str(r.get("human_framing") or "")
        cat = display_content_category_for_ui(cat_raw)
        fram = _normalize_framing_label(fram_raw)
        human_cat = display_content_category_for_ui(human_cat_raw)
        human_fram = _normalize_framing_label(human_fram_raw)
        cat_col = _report_category_colour(cat_raw, cat_colours)
        fram_col = _report_framing_colour(fram_raw, fram_colours)
        human_cat_col = _report_category_colour(human_cat_raw, cat_colours)
        human_fram_col = _report_framing_colour(human_fram_raw, fram_colours)
        cls = "doc-entry"
        heading_cls = _tl_heading_class(layout, idx)
        if heading_cls:
            cls += f" tl-{heading_cls}"
        extra = ' data-has-partner="true"' if has_partner else ' data-has-partner="false"'
        entry_eng = (r.get("entry_eng") or "").strip()
        entry_rus = (r.get("entry_rus") or "").strip()
        entry_attrs = f' data-entry-eng="{html_module.escape(entry_eng)}" data-entry-rus="{html_module.escape(entry_rus)}"'
        row_idx_attr = f' data-row-index="{row_index}"' if len(item) == 5 else ""
        attrs = (
            f' class="{cls}" data-category="{html_module.escape(cat)}" data-framing="{html_module.escape(fram)}"'
            f' data-category-colour="{html_module.escape(cat_col)}" data-framing-colour="{html_module.escape(fram_col)}"'
            f' data-human-category="{html_module.escape(human_cat)}" data-human-framing="{html_module.escape(human_fram)}"'
            f' data-human-category-colour="{html_module.escape(human_cat_col)}" data-human-framing-colour="{html_module.escape(human_fram_col)}"{entry_attrs}{row_idx_attr}{extra}'
        )
        parts.append(f"<span{attrs}>{html_module.escape(segment)}</span>")
        pos = idx + length
    if pos < len(full_text):
        gap_html = _tl_render_gap(full_text, pos, len(full_text), layout)
        if gap_html:
            parts.append(gap_html)
    if parts:
        return "".join(parts)
    if full_text:
        return _tl_render_gap(full_text, 0, len(full_text), layout)
    return ""


def _full_text_with_spans(
    full_text: str,
    aligned: List[Dict],
    entry_key: str,
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
) -> str:
    """Build HTML: full text with aligned segments wrapped in <span class=\"doc-entry\" ...>.
    Used when only one panel has text. For dual Eng+Rus panels, the caller uses _get_accepted_segments and _spans_to_html with row intersection so both panels stay in sync."""
    accepted = _get_accepted_segments(full_text, aligned, entry_key)
    accepted_no_idx = [(idx, length, segment, r) for (idx, length, segment, r, _) in accepted]
    return _spans_to_html(full_text, accepted_no_idx, cat_colours, fram_colours)


def run(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    taxonomy: Dict[str, Any],
    config: Dict[str, Any],
) -> Path:
    """
    Produce a single HTML report. Uses minimal template: tabs per doc, table, stats.
    Document text view and full glossary can be added later; structure matches FRAMEWORK.
    """
    comparison_by_doc = normalize_comparison_by_doc(comparison_by_doc or {})

    ui_tr = _effective_ui_translations(config)

    out_config = config.get("output", {})
    out_dir = Path(out_config.get("dir", "data/output"))
    report_root = _REPORT_ROOT
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        from align.bilingual import build_bilingual_alignments, write_bilingual_alignments

        align_payload = build_bilingual_alignments(documents, comparison_by_doc)
        write_bilingual_alignments(align_payload, _bilingual_alignments_path(config))
    except Exception as exc:
        print(f"Warning: bilingual alignment skipped ({exc})", file=sys.stderr)
    try:
        from report.places_sync import sync_places_artifacts

        sync_places_artifacts(
            documents,
            config,
            report_root,
            comparison_by_doc=comparison_by_doc,
        )
    except Exception as exc:
        print(f"Warning: places sync skipped ({exc})", file=sys.stderr)
    partner_logos = _copy_partner_logos_for_report(out_dir.resolve())
    keyboard_logo_href = next(
        (filename for filename, _alt, _slug in partner_logos if filename == _CUIS_LOGO_REPORT_NAME),
        None,
    )
    html_name = out_config.get("report_html", "manual_analysis_report.html")
    viz_html_name = out_config.get("lab_visualization_html", "lab_visualization.html")
    out_path = out_dir / html_name
    viz_out_path = out_dir / viz_html_name

    _docs_root = (_REPORT_ROOT / "docs").resolve()
    # Full introduction lives on the Introduction tab; no separate header link.
    hdr_guide: Dict[str, str] = {}

    categories = filter_content_categories_for_taxonomy(list(taxonomy.get("content_categories", [])))
    framings = list(taxonomy.get("framing_strategies", []))
    allowed_cat_ids, allowed_fram_ids = _load_allowed_taxonomy_ids_from_json(config)
    if allowed_cat_ids:
        categories = restrict_content_categories_to_allowed_ids(categories, allowed_cat_ids)
    if allowed_fram_ids:
        framings = restrict_framing_strategies_to_allowed_ids(framings, allowed_fram_ids)
    _ensure_colours(categories, framings)
    cat_colours = {c["id"]: c.get("colour", "#333") for c in categories}
    fram_colours = {f["id"]: f.get("colour", "#333") for f in framings}
    for fid, col in _FRAMING_COLOUR_FALLBACK.items():
        if fid not in fram_colours or fram_colours[fid] in ("#333", "#333333"):
            fram_colours[fid] = col

    framings_ui = _filter_framings_for_document_ui(framings, config)

    # Glossary uses Categories Explained.html as the basis for definitions
    glossary_cats, glossary_fram = _load_glossary_taxonomy_from_categories_explained(config)
    if glossary_cats or glossary_fram:
        _ensure_colours(glossary_cats, glossary_fram)
        for c in glossary_cats:
            if c.get("id") and c.get("id") in cat_colours:
                c["colour"] = cat_colours[c["id"]]
        for f in glossary_fram:
            if f.get("id") and f.get("id") in fram_colours:
                f["colour"] = fram_colours[f["id"]]
        glossary_categories = restrict_content_categories_to_allowed_ids(
            filter_content_categories_for_taxonomy(list(glossary_cats)), allowed_cat_ids,
        ) if allowed_cat_ids else filter_content_categories_for_taxonomy(list(glossary_cats))
        glossary_framings = restrict_framing_strategies_to_allowed_ids(
            list(glossary_fram), allowed_fram_ids,
        ) if allowed_fram_ids else list(glossary_fram)
    else:
        glossary_categories = list(categories)
        glossary_framings = list(framings)

    glossary_framings = _filter_framings_for_document_ui(glossary_framings, config)

    from datetime import datetime, timezone

    build_stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    build_meta = (
        f'<meta name="vozmezdie-report-built" content="{html_module.escape(build_stamp, quote=True)}"/>'
    )

    body_attrs = (
        f'data-main-report="{html_module.escape(html_name, quote=True)}" '
        f'data-lab-viz="{html_module.escape(viz_html_name, quote=True)}"'
    )
    sec_cbd_docs = _load_secondary_comparison_by_doc(config)
    exp_b_agent_by_doc = _load_experiment_b_agent_assessments(config)
    report_cfg_docs = config.get("report") or {}
    labels_raw = report_cfg_docs.get("viz_experiment_labels")
    if isinstance(labels_raw, list) and len(labels_raw) >= 2:
        viz_lab_a, viz_lab_b = str(labels_raw[0]), str(labels_raw[1])
    else:
        viz_lab_a, viz_lab_b = "Human Segmented", "AI Segmented"

    from_ce = bool(glossary_cats or glossary_fram)
    glossary_panel_html = _glossary_tab(
        glossary_categories,
        glossary_framings,
        comparison_by_doc,
        documents,
        cat_colours,
        fram_colours,
        from_categories_explained=from_ce,
        config=config,
        comparison_secondary_by_doc=sec_cbd_docs,
        viz_experiment_labels=(viz_lab_a, viz_lab_b),
        keyboard_logo_href=keyboard_logo_href,
    )
    home_html, viz_json, heatmap_html, places_map_srcdoc = _homepage(
        comparison_by_doc,
        documents,
        config,
        cat_colours,
        fram_colours,
        glossary_categories,
        glossary_framings,
        taxonomy_framings=framings_ui,
        glossary_panel_html=glossary_panel_html,
    )
    parts = [
        _head(body_attrs=body_attrs, build_meta=build_meta),
        _master_header(**hdr_guide),
        '<div class="app-container">',
        _sidebar(documents, _feedback_section_html(config)),
        '<div class="main-content" id="tab-contents">',
        _intro_tab(),
        home_html,
    ]

    for idx, doc in enumerate(documents):
        doc_id = doc.get("document_id", "")
        display_name = doc.get("display_name", doc_id)
        page_heading = str(doc.get("bibliographic_title") or "").strip() or display_name
        comp = comparison_by_doc.get(doc_id, {})
        aligned = comp.get("aligned_rows", [])
        cat_pct = comp.get("category_accuracy_pct", 0)
        fram_pct = comp.get("framing_accuracy_pct", 0)
        both_pct = comp.get("both_match_pct", 0)
        n_human = comp.get("n_human", 0)
        n_llm = comp.get("n_llm", 0)
        n_matched = comp.get("n_matched", len(aligned))
        full_eng = doc.get("raw_text_en") or ""
        full_rus = doc.get("raw_text") or ""
        pdf_href = _pdf_href_for_report(doc, out_path.parent, config=config)
        comparison_script = _json_for_html_script(aligned)
        comp_b = (sec_cbd_docs.get(doc_id) if sec_cbd_docs else None) or {}
        aligned_b = comp_b.get("aligned_rows", []) if sec_cbd_docs else None
        exp_b_agent_rows_arg = None
        if exp_b_agent_by_doc is not None:
            raw_agent = exp_b_agent_by_doc.get(doc_id)
            exp_b_agent_rows_arg = list(raw_agent) if isinstance(raw_agent, list) else []
        doc_viz_section_html = _build_per_document_viz_section(
            doc_id,
            comparison_by_doc,
            documents,
            config,
            cat_colours,
            fram_colours,
            glossary_categories,
            glossary_framings,
            framings_ui,
            comparison_secondary_by_doc=sec_cbd_docs,
            viz_experiment_labels=(viz_lab_a, viz_lab_b) if sec_cbd_docs else None,
        )
        viz_dom_suffix = _viz_dom_suffix(doc_id) if doc_viz_section_html else ""
        parts.append(
            _doc_tab(
                doc_id,
                page_heading,
                aligned,
                cat_pct,
                fram_pct,
                both_pct,
                cat_colours,
                fram_colours,
                categories,
                framings_ui,
                full_text_eng=full_eng,
                full_text_rus=full_rus,
                n_human=n_human,
                n_llm=n_llm,
                n_matched=n_matched,
                active=False,
                pdf_href=pdf_href,
                comparison_json_script=comparison_script,
                doc_viz_section_html=doc_viz_section_html,
                viz_dom_suffix=viz_dom_suffix,
                comparison_secondary_aligned=aligned_b,
                secondary_cat_pct=comp_b.get("category_accuracy_pct", 0) if sec_cbd_docs else None,
                secondary_fram_pct=comp_b.get("framing_accuracy_pct", 0) if sec_cbd_docs else None,
                secondary_both_pct=comp_b.get("both_match_pct", 0) if sec_cbd_docs else None,
                secondary_n_human=comp_b.get("n_human", 0) if sec_cbd_docs else None,
                secondary_n_llm=comp_b.get("n_llm", 0) if sec_cbd_docs else None,
                secondary_n_matched=comp_b.get("n_matched", len(aligned_b or [])) if sec_cbd_docs else None,
                viz_experiment_labels=(viz_lab_a, viz_lab_b) if sec_cbd_docs else None,
                experiment_b_agent_rows=exp_b_agent_rows_arg,
                keyboard_logo_href=keyboard_logo_href,
                config=config,
            )
        )

    parts.append(_dev_label_export_tab())
    parts.append("</div></div>")
    doc_tab_order = [str(doc.get("document_id", "")) for doc in documents if doc.get("document_id")]
    parts.append(
        f'<script type="application/json" id="document-tab-order">{json.dumps(doc_tab_order)}</script>'
    )
    parts.append(_label_suggestion_modal_html())
    term_synonyms = _load_term_synonyms()
    parts.append(_script(
        categories,
        framings_ui,
        term_synonyms,
        standalone_viz=False,
        ui_translations=ui_tr,
        taxonomy_definitions=_build_taxonomy_definitions(glossary_categories, glossary_framings),
    ))
    parts.append(_partner_logos_footer_html(partner_logos))
    parts.append("</body></html>")

    standalone_parts = [
        _head(body_attrs='class="standalone-viz-page"', build_meta=build_meta),
        _master_header(
            link_href=html_name,
            link_i18n_key="viz_standalone_full_report",
            **hdr_guide,
        ),
        '<div class="standalone-viz-wrap">',
        '<p class="viz-standalone-subtitle" data-i18n="viz_standalone_subtitle">Single-chart view. Language and chart choice sync with the main lab when possible.</p>',
        _viz_lab_visualizations_section(
            viz_json,
            heatmap_html,
            places_map_srcdoc,
            lab_viz_dual=bool(sec_cbd_docs),
            experiment_label_a=viz_lab_a,
            experiment_label_b=viz_lab_b,
        ),
        "</div>",
        _script(
            categories,
            framings_ui,
            term_synonyms,
            standalone_viz=True,
            ui_translations=ui_tr,
            taxonomy_definitions=_build_taxonomy_definitions(glossary_categories, glossary_framings),
        ),
        _partner_logos_footer_html(partner_logos),
        "</body></html>",
    ]
    _write_html_parts(viz_out_path, standalone_parts)
    _write_html_parts(out_path, parts)
    _write_places_map_html(
        config, out_dir, comparison_by_doc=comparison_by_doc, documents=documents,
    )
    return out_path


def _head(*, body_attrs: str = "", build_meta: str = "") -> str:
    body_open = "<body>" if not body_attrs.strip() else f"<body {body_attrs.strip()}>"
    meta_extra = (build_meta.strip() + "\n") if build_meta.strip() else ""
    return (
        """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<meta http-equiv="Cache-Control" content="max-age=0, must-revalidate"/>
"""
        + meta_extra
        + """<title>KGB and the Ukrainian Diaspora</title>
<link href="https://fonts.googleapis.com/css2?family=Cormorant:ital,wght@0,400;0,500;0,600;0,700;1,400&family=Crimson+Text:ital,wght@0,400;0,600;0,700;1,400&family=Fraunces:wght@600;700&family=JetBrains+Mono:wght@400;500&family=PT+Serif:ital,wght@0,400;0,700;1,400&family=Source+Serif+4:ital,opsz,wght@0,8..60,400;0,8..60,600;1,8..60,400&family=Stardos+Stencil:wght@400;700&display=swap" rel="stylesheet"/>
<script src="https://cdnjs.cloudflare.com/ajax/libs/wordcloud2.js/1.0.2/wordcloud2.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
:root {
  --archive-cream: #f5f0e6;
  --archive-paper: #fffef9;
  --archive-sepia: #8b7355;
  --archive-red: #8b0000;
  --archive-red-dark: #6b0000;
  --archive-ink: #4a5568;
  --archive-control-h: 2.5rem;
  --archive-radius: 4px;
  --archive-focus: rgba(139, 0, 0, 0.45);
}
body { font-family: 'Crimson Text', Georgia, serif; line-height: 1.6; color: #4a5568; background: #f5f0e6; }
button:focus-visible, a:focus-visible, select:focus-visible, input:focus-visible, summary:focus-visible, .doc-nav-btn:focus-visible, .reader-layout-btn:focus-visible {
  outline: 2px solid var(--archive-focus);
  outline-offset: 2px;
}
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: var(--archive-control-h);
  padding: 0.45rem 1rem;
  border-radius: var(--archive-radius);
  font-family: inherit;
  font-size: 0.88rem;
  line-height: 1.2;
  cursor: pointer;
  box-sizing: border-box;
  transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}
.btn-primary {
  background: var(--archive-red);
  color: var(--archive-cream);
  border: 1px solid var(--archive-red-dark);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.12);
}
.btn-primary:hover { background: var(--archive-red-dark); color: var(--archive-cream); }
.btn-secondary {
  background: var(--archive-paper);
  color: var(--archive-ink);
  border: 1px solid var(--archive-sepia);
}
.btn-secondary:hover { background: #e8e4dc; }
.reader-layout-toggle.btn-segmented {
  display: inline-flex;
  border: 1px solid var(--archive-sepia);
  border-radius: var(--archive-radius);
  overflow: hidden;
  margin-right: 0.35rem;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
}
.archive-filter-card {
  background: var(--archive-paper);
  border: 1px solid rgba(139, 115, 85, 0.38);
  border-radius: 6px;
  padding: 0.85rem 1rem;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.65);
}
.archive-filter-card input,
.archive-filter-card select {
  min-height: var(--archive-control-h);
}
.archive-control-field {
  min-height: var(--archive-control-h);
}
.master-header { background: linear-gradient(180deg, #4a4038 0%, #3d352e 100%); color: #f5f0e6; padding: 1.5rem 2rem; border-bottom: 2px solid #8b7355; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 1rem; }
.master-header-link { color: #e8e4dc; text-decoration: underline; text-underline-offset: 3px; font-size: 0.95rem; margin-left: 1rem; }
.master-header-link:hover { color: #fff; }
.master-header-links { display: flex; flex-wrap: wrap; gap: 0.75rem 1.25rem; align-items: center; margin-left: 1rem; }
.master-header-links .master-header-link { margin-left: 0; }
.master-header-brand { display: flex; align-items: center; gap: 0.85rem 1.25rem; flex-wrap: wrap; }
.master-header h1 { font-family: 'Crimson Text', Georgia, serif; font-weight: 700; letter-spacing: 0.02em; margin: 0; }
.site-partner-footer {
  background: linear-gradient(180deg, #efe8da 0%, #e6ddcc 100%);
  border-top: 2px solid #8b7355;
  padding: 1.85rem 1.5rem 2.15rem;
  margin-top: 2.5rem;
}
.site-partner-footer-inner {
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 2.25rem 3.25rem;
  flex-wrap: wrap;
  max-width: none;
  margin: 0;
  padding: 0 0.5rem;
}
.site-partner-footer-logo {
  display: block;
  width: auto;
  object-fit: contain;
  background: transparent;
  border: none;
  border-radius: 0;
  padding: 0;
  box-shadow: none;
}
.site-partner-footer-logo--cius { height: 5.75rem; max-width: 26rem; background: transparent; }
.site-partner-footer-logo--ualberta { height: 5.75rem; max-width: 26rem; background: transparent; }
.site-partner-footer-logo--sbu { height: 5.75rem; max-width: 26rem; background: transparent; }
@media (max-width: 720px) {
  .site-partner-footer { padding: 1.35rem 1rem 1.6rem; }
  .site-partner-footer-inner { gap: 1.35rem 1.75rem; justify-content: flex-start; }
  .site-partner-footer-logo--cius,
  .site-partner-footer-logo--ualberta,
  .site-partner-footer-logo--sbu { height: 4.25rem; max-width: 18rem; }
}
.master-header-badge {
  display: inline-block;
  flex-shrink: 0;
  align-self: center;
  margin-left: 0;
  cursor: pointer;
  user-select: none;
  font-family: 'Stardos Stencil', 'Impact', sans-serif;
  font-size: 0.96rem;
  font-weight: 700;
  letter-spacing: 0.26em;
  text-transform: uppercase;
  white-space: nowrap;
  padding: 0.42rem 1.08rem 0.38rem;
  border-radius: 3px 2px 4px 3px;
  overflow: hidden;
  box-sizing: border-box;
  color: #c92f3e;
  background:
    radial-gradient(ellipse 125% 95% at 35% 18%, rgba(255, 252, 248, 0.97), transparent 52%),
    linear-gradient(175deg, #fefcfa 0%, #fcefea 42%, #f8e4df 100%);
  background-clip: padding-box;
  border: 3px solid #c93644;
  box-shadow:
    0 4px 14px rgba(160, 42, 52, 0.32),
    inset 0 1px 1px rgba(255, 248, 246, 0.55),
    inset 0 -2px 10px rgba(235, 160, 155, 0.14);
  text-shadow:
    0 0 2px rgba(185, 45, 58, 0.28),
    0 1px 3px rgba(165, 38, 48, 0.22);
  transform: rotate(-4.75deg);
  transform-origin: 50% 50%;
}
html.easter-invert-colors {
  filter: invert(1) hue-rotate(180deg);
}
html.easter-invert-colors img,
html.easter-invert-colors iframe,
html.easter-invert-colors .master-header-badge {
  filter: invert(1) hue-rotate(180deg);
}
@media (max-width: 560px) {
  .master-header-badge {
    letter-spacing: 0.13em;
    font-size: 0.74rem;
    padding: 0.34rem 0.62rem 0.3rem;
    margin-left: 0.22rem;
    transform: rotate(-3deg);
  }
}
.master-header .lang-toggle { margin-left: auto; }
.lang-btn { font-size: 1.25rem; padding: 0.25rem 0.5rem; border: 1px solid rgba(245,240,230,0.4); border-radius: 4px; background: rgba(0,0,0,0.2); color: inherit; cursor: pointer; transition: background 0.2s, border-color 0.2s; }
.lang-btn:hover { background: rgba(255,255,255,0.1); border-color: rgba(245,240,230,0.6); }
.lang-btn.active { background: rgba(139,0,0,0.3); border-color: #8b0000; }
.app-container { display: flex; min-height: calc(100vh - 70px); }
.sidebar { width: 240px; min-width: 240px; background: #2a2a2a; color: #e8e4dc; padding: 1rem 0; flex-shrink: 0; border-right: 1px solid #4a5568; overflow: visible; align-self: stretch; }
.sidebar-nav-item { display: block; width: 100%; padding: 0.62rem 1.25rem; border: none; background: none; color: #c4bfb4; text-align: left; cursor: pointer; font-size: 1rem; line-height: 1.4; font-family: inherit; border-left: 3px solid transparent; margin-bottom: 1px; }
.sidebar-nav-item:hover { background: rgba(255,255,255,0.06); color: #f5f0e6; }
.sidebar-nav-item.active { background: rgba(139,0,0,0.2); color: #f5f0e6; border-left-color: #8b0000; box-shadow: inset -2px 0 0 rgba(245, 240, 230, 0.28); }
.sidebar-nav-item.sidebar-nav-primary { font-size: 1.08rem; font-weight: 600; color: #d8d2c8; }
.sidebar-nav-item.sidebar-nav-primary:hover { color: #f5f0e6; }
.sidebar-nav-item.sidebar-nav-primary.active { color: #fffef9; }
.sidebar-section-title { padding: 0.75rem 1.25rem 0.35rem; font-size: 0.78rem; font-weight: 600; color: #8b7355; text-transform: uppercase; letter-spacing: 0.08em; }
.sidebar-doc-stat { font-size: 0.75rem; color: #8b7355; margin-left: 0.5rem; font-family: 'JetBrains Mono', monospace; }
.sidebar-divider { border: none; border-top: 1px solid rgba(139,115,85,0.35); margin: 1rem 1rem 0.75rem; padding: 0; height: 0; background: none; }
.sidebar .sidebar-feedback-section { margin: 0 0.75rem 1rem; border-radius: 3px; border: 2px solid #9a855c; box-shadow: 3px 4px 0 rgba(45,34,20,0.12); background: #e8dcc8; overflow: hidden; }
.sidebar .sidebar-feedback-section > summary { display: block; padding: 0.55rem 1rem; background: linear-gradient(180deg, #d8c8a8 0%, #cbb896 100%); color: #2c2419; border-bottom: 1px solid #9a855c; font-size: 0.88rem; font-weight: 600; cursor: pointer; list-style: none; overflow-wrap: break-word; word-wrap: break-word; }
.sidebar .sidebar-feedback-section > summary::-webkit-details-marker { display: none; }
.sidebar .sidebar-feedback-section > summary::marker { content: ""; }
.sidebar .sidebar-feedback-section .collapsible-body { padding: 0.75rem 1rem 1rem; background: #f4ecd8; color: #2c2419; font-size: 0.88rem; line-height: 1.5; min-width: 0; overflow-wrap: break-word; word-wrap: break-word; }
.sidebar .sidebar-feedback-section .feedback-input,
.sidebar .sidebar-feedback-section .feedback-textarea { background: #fffdf7; color: #2d3748; border: 1px solid #9a855c; width: 100%; max-width: 100%; min-width: 0; box-sizing: border-box; }
.sidebar .feedback-form { max-width: none; width: 100%; min-width: 0; }
.main-content { flex: 1; padding: 2rem; overflow: auto; background: #f5f0e6; }
@media (min-width: 1100px) {
  #tab-home .research-lab-sections { max-width: 76rem; margin-left: auto; margin-right: auto; width: 100%; }
}
.tabs { display: none; }
.tab-button { padding: 0.75rem 1.5rem; background: #e8e4dc; border: 1px solid #8b7355; border-radius: 4px; cursor: pointer; font-size: 0.9rem; font-family: inherit; }
.tab-button:hover { background: #ddd9d0; }
.tab-button.active { background: #8b0000; color: #f5f0e6; border-color: #8b0000; }
.tab-content { display: none; }
.tab-content.active { display: block; }
@media (max-width: 768px) { .sidebar { width: 100%; min-width: auto; } .app-container { flex-direction: column; } }
.header { background: linear-gradient(180deg, #4a5568 0%, #2d3748 100%); color: #f5f0e6; padding: 1.25rem 1.5rem; border-radius: 4px; margin-bottom: 2rem; border: 1px solid #8b7355; box-shadow: 0 1px 3px rgba(0,0,0,0.12); }
.header h2 { font-family: 'Crimson Text', Georgia, serif; font-size: 1.05rem; line-height: 1.55; font-weight: 600; margin: 0; max-width: 100%; overflow-wrap: anywhere; }
.doc-page-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; }
.doc-page-header h2 { flex: 1; min-width: 0; }
.doc-nav-arrows { display: flex; gap: 0.35rem; flex-shrink: 0; margin-top: 0.05rem; }
.doc-nav-btn { display: inline-flex; align-items: center; justify-content: center; width: 2.25rem; height: 2.25rem; padding: 0; border: 1px solid #8b7355; border-radius: 4px; background: rgba(245, 240, 230, 0.12); color: #f5f0e6; font-size: 1.35rem; line-height: 1; cursor: pointer; font-family: inherit; transition: background 0.15s ease, border-color 0.15s ease; }
.doc-nav-btn:hover:not(:disabled) { background: rgba(245, 240, 230, 0.22); border-color: #c4b8a8; }
.doc-nav-btn:focus-visible { outline: 2px solid #c4b8a8; outline-offset: 2px; }
.doc-nav-btn:disabled { opacity: 0.35; cursor: not-allowed; }
.stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 1rem; margin: 2rem 0; }
.stat-card { background: #e8e4dc; padding: 1.5rem; border-radius: 4px; text-align: center; border: 1px solid #8b7355; }
.stat-number { font-size: 2rem; font-weight: bold; color: #2d3748; font-family: 'JetBrains Mono', monospace; }
.stat-label { font-size: 0.9rem; color: #4a5568; }
.compare-units-summary { font-size: 0.9rem; color: #4a5568; margin: -0.5rem 0 1rem 0; }
.comparison-table { width: 100%; border-collapse: collapse; background: #fff; border-radius: 4px; overflow: hidden; border: 1px solid #8b7355; box-shadow: 0 1px 3px rgba(0,0,0,0.08); margin-top: 2rem; }
.comparison-table th { background: #4a5568; color: #f5f0e6; padding: 1rem; text-align: left; font-weight: 600; border-bottom: 1px solid #8b7355; }
.comparison-table td { padding: 1rem; border-bottom: 1px solid #e8e4dc; vertical-align: top; }
.comparison-table tbody td { padding: 0.75rem 0.85rem; line-height: 1.45; }
.comparison-table tbody tr:nth-child(even) { background: #faf8f4; }
.comparison-table tbody tr:hover { background: #f5f0e6; }
.comparison-table tbody tr:has(td.category-mismatch):has(td.framing-mismatch) { background: rgba(139, 0, 0, 0.045); }
.comparison-table tbody tr:has(td.category-mismatch):has(td.framing-mismatch):hover { background: rgba(139, 0, 0, 0.07); }
.comparison-run-stack { margin-top: 1rem; }
.exp-b-prelim-intro { font-size: 0.88rem; color: #4a5568; margin: 0 0 1rem; max-width: 52rem; line-height: 1.5; }
.exp-b-prelim-empty { color: #6b7280; font-size: 0.92rem; margin: 0; }
.exp-b-prelim-pill { display: inline-block; padding: 0.12rem 0.45rem; border-radius: 3px; font-size: 0.78rem; line-height: 1.35; border: 1px solid; background: rgba(255,255,255,0.85); max-width: 100%; word-break: break-word; }
.table-exp-b-prelim { margin-top: 0; }
.table-exp-b-prelim.comparison-table { margin-top: 0; }
.comparison-run-table-panel .comparison-table { margin-top: 0; border-radius: 0 0 4px 4px; }
.comparison-run-table-panel.comparison-run-table-panel-no-top-banner .comparison-table { border-radius: 4px; }
.comparison-run-table-banner { font-size: 0.95rem; font-weight: 700; padding: 0.5rem 0.75rem; border: 1px solid #8b7355; border-bottom: none; border-radius: 4px 4px 0 0; font-family: inherit; }
.comparison-run-table-banner-a { background: #4a5568; color: #f5f0e6; }
.comparison-run-table-banner-b { background: #5c4d3d; color: #f5f0e6; border-color: #6b5344; }
.comparison-run-table-blurb { font-size: 0.82rem; line-height: 1.45; color: #4a453c; margin: 0; padding: 0.45rem 0.65rem; background: #ebe4d8; border: 1px solid #c4b8a8; border-top: none; }
.comparison-table-experiment-b { border-color: #7a6555; box-shadow: 0 2px 6px rgba(60, 48, 36, 0.12); }
.comparison-table-experiment-b th { background: #6b5344; color: #faf6ef; border-bottom-color: #5c4d3d; }
.comparison-table-experiment-b td { font-size: 0.92rem; }
.comparison-cell-segment-rus { font-family: "PT Serif", "Times New Roman", Times, serif; font-size: 0.9rem; line-height: 1.55; white-space: pre-wrap; word-break: break-word; color: #2d3748; }
.comparison-cell-segment-eng { max-width: 28rem; font-family: "Source Serif 4", "Times New Roman", Times, serif; font-size: 0.9rem; line-height: 1.55; color: #2d3748; }
.comparison-row-index-num { text-align: center; width: 2.25rem; color: #64748b; font-variant-numeric: tabular-nums; font-weight: 600; }
.comparison-table-controls { display: grid; grid-template-columns: repeat(auto-fill, minmax(11rem, 1fr)); gap: 0.65rem 0.85rem; align-items: end; margin-bottom: 1rem; }
.comparison-table-controls input, .comparison-table-controls select { padding: 0.5rem 0.65rem; border: 1px solid #8b7355; border-radius: 4px; font-size: 0.9rem; background: #fff; width: 100%; max-width: 100%; box-sizing: border-box; min-height: var(--archive-control-h); }
.comparison-table-controls .comparison-table-search { grid-column: 1 / -1; min-width: 0; max-width: min(100%, 40rem); width: 100%; }
.comparison-toolbar-actions { grid-column: 1 / -1; display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; margin-top: 0.15rem; }
.comparison-table tr.table-row-hidden { display: none; }
.section-click-to-view { background: none; border: none; padding: 0; font: inherit; color: inherit; cursor: pointer; text-decoration: underline; text-decoration-style: dotted; }
.section-click-to-view:hover { color: #8b0000; }
.suggest-label-btn { background: rgba(139,115,85,0.2); border: 1px solid #8b7355; border-radius: 3px; width: 1.5rem; height: 1.5rem; font-size: 1rem; line-height: 1; cursor: pointer; color: #4a5568; margin-left: 0.25rem; vertical-align: middle; }
.suggest-label-btn:hover { background: rgba(139,0,0,0.2); color: #8b0000; }
.label-suggestion-modal { display: none; position: fixed; inset: 0; z-index: 500; align-items: center; justify-content: center; padding: 1rem; box-sizing: border-box; }
.label-suggestion-modal.is-open { display: flex; }
.label-suggestion-modal-backdrop { position: absolute; inset: 0; background: rgba(45, 55, 72, 0.55); cursor: pointer; }
.label-suggestion-modal-panel { position: relative; max-width: min(100%, 26rem); width: 100%; max-height: min(90vh, 36rem); overflow-y: auto; background: #fffef9; border: 2px solid #8b7355; border-radius: 8px; box-shadow: 0 12px 40px rgba(0,0,0,0.2); padding: 1.25rem 1.5rem; font-size: 0.95rem; color: #2d3748; }
.label-suggestion-modal-panel h3 { margin: 0 0 0.75rem; font-size: 1.25rem; color: #4a4038; font-weight: 700; }
.label-suggestion-context { font-size: 0.88rem; line-height: 1.45; margin-bottom: 1rem; padding: 0.75rem; background: #e8e4dc; border-radius: 4px; border: 1px solid rgba(139,115,85,0.35); }
.label-suggestion-dl { margin: 0; display: grid; grid-template-columns: auto 1fr; gap: 0.25rem 0.75rem; }
.label-suggestion-dl dt { font-weight: 700; color: #4a5568; margin: 0; }
.label-suggestion-dl dd { margin: 0; word-break: break-word; }
.label-suggestion-field { margin-bottom: 0.85rem; }
.label-suggestion-field label { display: block; font-weight: 600; font-size: 0.82rem; color: #4a5568; margin-bottom: 0.35rem; text-transform: uppercase; letter-spacing: 0.03em; }
.label-suggestion-field select, .label-suggestion-field textarea { width: 100%; max-width: 100%; box-sizing: border-box; padding: 0.45rem 0.5rem; border: 1px solid #8b7355; border-radius: 4px; font-family: inherit; font-size: 0.92rem; background: #fff; }
.label-suggestion-field textarea { min-height: 4rem; resize: vertical; }
.label-suggestion-actions { display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; margin-top: 1rem; padding-top: 0.75rem; border-top: 1px solid rgba(139,115,85,0.3); }
.label-suggestion-actions button { padding: 0.45rem 0.9rem; border-radius: 4px; font-family: inherit; font-size: 0.9rem; cursor: pointer; border: 1px solid #8b7355; }
.label-suggestion-actions .btn-primary { font-weight: 600; }
.label-suggestion-cancel-btn.btn-secondary { background: #fff; }
.label-suggestion-cancel-btn.btn-secondary:hover { background: #f5f0e6; }
.label-suggestion-download-btn { background: transparent; color: #2563eb; border-color: transparent; text-decoration: underline; margin-left: auto; }
.label-suggestion-download-btn:hover { color: #1d4ed8; }
.label-suggestion-status { font-size: 0.85rem; color: #15803d; margin-top: 0.5rem; min-height: 1.25rem; }
.label-suggestions-json-store { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }
.doc-entry-highlight-brief { animation: highlightBrief 2s ease-out forwards; }
@keyframes highlightBrief { 0% { background-color: rgba(255, 235, 59, 0.7); } 70% { background-color: rgba(255, 235, 59, 0.4); } 100% { background-color: transparent; } }
.category-match, .framing-match { background: transparent; box-shadow: inset 3px 0 0 rgba(45, 90, 39, 0.42); }
.category-mismatch, .framing-mismatch { background: transparent; box-shadow: inset 3px 0 0 rgba(180, 55, 55, 0.42); }
.comparison-axis-cell { vertical-align: top; }
.comparison-pill { display: inline-block; padding: 0.12rem 0.48rem; border-radius: 3px; font-size: 0.74rem; line-height: 1.35; font-weight: 600; white-space: nowrap; border: 1px solid; max-width: 100%; box-sizing: border-box; vertical-align: middle; }
.comparison-taxonomy-trigger {
  display: inline; margin: 0; padding: 0; border: none; background: transparent; cursor: pointer;
  font: inherit; color: inherit; vertical-align: middle; line-height: inherit; max-width: 100%;
}
.comparison-taxonomy-trigger:hover .comparison-pill,
.comparison-taxonomy-trigger:hover .exp-b-prelim-pill,
.comparison-taxonomy-trigger:hover .comparison-human-value,
.comparison-taxonomy-trigger:focus-visible .comparison-pill,
.comparison-taxonomy-trigger:focus-visible .exp-b-prelim-pill,
.comparison-taxonomy-trigger:focus-visible .comparison-human-value {
  text-decoration: underline;
}
.comparison-taxonomy-trigger:focus-visible { outline: none; }
.comparison-taxonomy-trigger:focus-visible .comparison-pill,
.comparison-taxonomy-trigger:focus-visible .exp-b-prelim-pill {
  box-shadow: 0 0 0 2px rgba(139,115,85,0.35);
}
.comparison-annotator-ref { margin-top: 0.32rem; font-size: 0.68rem; line-height: 1.35; color: #64748b; max-width: 22rem; }
.comparison-annotator-tag { font-weight: 600; color: #94a3b8; }
.comparison-annotator-sep { margin: 0 0.28rem; color: #cbd5e1; font-weight: 400; }
.comparison-human-value { font-weight: 500; opacity: 0.88; }
.comparison-axis-expert-pair .comparison-side-line { margin-top: 0.28rem; line-height: 1.45; }
.comparison-axis-expert-pair .comparison-side-line:first-child { margin-top: 0; }
.context-cell { max-width: 300px; font-size: 0.85rem; color: #4a5568; }
.document-text-view { margin-bottom: 2rem; scroll-margin-top: 1rem; }
details[id^="doc-section-text-"] { scroll-margin-top: 1rem; }
.document-text-controls { display: flex; flex-wrap: wrap; gap: 0.75rem; align-items: flex-end; margin-bottom: 0.75rem; }
.document-text-controls input, .document-text-controls select { padding: 0.5rem 0.65rem; border: 1px solid #8b7355; border-radius: 4px; font-size: 0.9rem; background: #fff; max-width: 100%; box-sizing: border-box; min-height: var(--archive-control-h); }
.document-text-controls-row1 { margin-bottom: 0.35rem; }
.document-text-controls-row1 .document-search { width: 100%; max-width: min(100%, 40rem); min-width: min(100%, 240px); }
.document-search-cyrillic-anchor,
.glossary-search-cyrillic-anchor { position: relative; z-index: 12; }
.glossary-search-cyrillic-anchor { flex: 1 1 520px; min-width: min(100%, 520px); }
.cyrillic-keyboard-popup-wrap {
  display: none;
  position: absolute;
  left: 0;
  right: 0;
  top: calc(100% + 0.3rem);
  width: min(100vw - 2rem, 52rem);
  max-width: 100%;
  box-sizing: border-box;
  padding: 0.32rem 0.58rem 0.46rem;
  background: linear-gradient(180deg, #45403b 0%, #302d2a 100%);
  border: 1px solid #242220;
  border-radius: 10px;
  box-shadow: 0 18px 44px rgba(0,0,0,0.42), 0 6px 14px rgba(0,0,0,0.26);
  z-index: 50;
}
/* Per-document keyboard lives outside <details> so it stays visible when only Comparison (or other) sections are open */
.cyrillic-keyboard-popup-wrap.doc-cyrillic-popup-floating {
  position: fixed;
  left: 50%;
  right: auto;
  top: auto;
  bottom: max(1rem, env(safe-area-inset-bottom, 0px));
  transform: translateX(-50%);
  width: min(100vw - 2rem, 52rem);
  max-width: min(100vw - 2rem, 52rem);
  z-index: 300;
}
.cyrillic-keyboard-popup-wrap.is-open { display: block; }
/* Tab-local wrapper: never steal clicks when keyboard is closed (avoids fixed-popup stacking quirks on some hosts). */
.doc-tab-cyrillic-keyboard { pointer-events: none; }
.doc-tab-cyrillic-keyboard .cyrillic-keyboard-popup-wrap.is-open { pointer-events: auto; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard { margin-top: 0.08rem; margin-bottom: 0.26rem; max-width: 100%; }
.document-text-controls-filters, .comparison-table-controls-filters { display: grid; grid-template-columns: repeat(auto-fill, minmax(11rem, 1fr)); gap: 0.65rem 1rem; align-items: end; margin-bottom: 0.45rem; }
.comparison-table-controls-filters { margin-bottom: 0; grid-column: 1 / -1; }
.document-text-controls-actions { display: flex; flex-wrap: wrap; gap: 0.65rem; align-items: center; margin-bottom: 0.35rem; }
.document-text-controls-filters .document-colour-by { min-width: 12rem; max-width: 100%; }
.document-text-controls-filters .comparison-run-toolbar-group { position: relative; z-index: 30; }
.document-text-intro-block { font-size: 0.9rem; color: #5a5348; margin-bottom: 1rem; line-height: 1.55; }
.doc-controls-capabilities { margin: 0.35rem 0 0.5rem 1.25rem; padding: 0; }
.doc-controls-capabilities li { margin-bottom: 0.35rem; }
.document-text-filter-head { display: block; font-weight: 600; font-size: 0.72rem; color: #5a5348; margin-bottom: 0.35rem; text-transform: uppercase; letter-spacing: 0.08em; font-family: 'JetBrains Mono', monospace; }
.document-text-controls .ctl-group, .comparison-table-controls .ctl-group { display: flex; flex-direction: column; align-items: stretch; min-width: 140px; }
.cyrillic-keyboard { margin: 0.35rem 0 0.65rem; max-width: min(100%, 52rem); }
.cyrillic-keyboard-frame {
  background: linear-gradient(168deg, #ddd9d0 0%, #c9c3b8 42%, #bcb6ab 100%);
  border: 1px solid #5c554c;
  border-radius: 9px;
  padding: 0.65rem 0.72rem 0.78rem;
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.45), 0 4px 14px rgba(0,0,0,0.12);
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
}
.cyrillic-keyboard-row {
  display: flex;
  flex-wrap: nowrap;
  gap: 0.38rem;
  margin-bottom: 0.48rem;
  align-items: stretch;
}
.cyrillic-keyboard-row:last-child { margin-bottom: 0; }
.kb-row-top { justify-content: center; padding-left: 0; }
.kb-stagger-1 { padding-left: 1rem; }
.kb-stagger-2 { padding-left: 2rem; }
.kb-stagger-3 { padding-left: 3rem; }
.cyr-key-ins {
  flex: 1 1 auto;
  min-width: 1.75rem;
  font-family: inherit;
  font-size: 0.9rem;
  font-weight: 600;
  padding: 0.48rem 0.32rem;
  border: 1px solid #4a453e;
  border-radius: 5px;
  background: linear-gradient(180deg, #fefdfb 0%, #eae5dc 48%, #dcd6cb 100%);
  cursor: pointer;
  color: #1e293b;
  line-height: 1.15;
  box-shadow: 0 2px 0 #8a8379, 0 3px 5px rgba(0,0,0,0.1);
  transition: transform 0.06s ease, box-shadow 0.06s ease;
}
.cyr-key-ins:hover { background: linear-gradient(180deg, #fffefb 0%, #f0ebe3 50%, #e5dfd5 100%); }
.cyr-key-ins:active {
  transform: translateY(2px);
  box-shadow: 0 0 0 #8a8379, 0 1px 2px rgba(0,0,0,0.08);
}
.cyr-key-ins.cyr-key-minor {
  flex: 0 0 auto;
  font-size: 0.78rem;
  padding: 0.42rem 0.26rem;
  opacity: 0.92;
  border-style: dashed;
}
.cyrillic-keyboard-row.kb-row-bottom {
  flex-wrap: wrap;
  align-items: stretch;
}
.cyr-key-ins.cyr-key-bottom-letter {
  flex: 0 0 auto;
  min-width: 1.65rem;
  padding-left: 0.3rem;
  padding-right: 0.3rem;
}
.cyr-key-mod {
  flex: 0 0 auto;
  font-family: inherit;
  font-size: 0.68rem;
  font-weight: 700;
  padding: 0.48rem 0.55rem;
  border: 1px solid #4a453e;
  border-radius: 5px;
  background: linear-gradient(180deg, #dcd7cf 0%, #c4bfb5 55%, #b5afa5 100%);
  cursor: pointer;
  color: #334155;
  line-height: 1.2;
  letter-spacing: 0.03em;
  text-transform: uppercase;
  box-shadow: 0 2px 0 #7a7269, 0 2px 4px rgba(0,0,0,0.08);
  transition: transform 0.06s ease;
}
.cyr-key-mod:hover { filter: brightness(1.04); }
.cyr-key-mod:active { transform: translateY(2px); box-shadow: 0 0 0 #7a7269; }
.cyr-key-caps { min-width: 4.6rem; }
.cyr-key-caps.active {
  background: linear-gradient(180deg, #d4ecd2 0%, #9fcf98 45%, #7fb87a 100%);
  border-color: #2d5a27;
  color: #14532d;
  box-shadow: inset 0 2px 5px rgba(45,90,39,0.2), 0 1px 0 rgba(255,255,255,0.35);
}
.cyr-key-shift { min-width: 4rem; }
.cyr-key-shift.active {
  background: linear-gradient(180deg, #dbeafe 0%, #93c5fd 50%, #60a5fa 100%);
  border-color: #1d4ed8;
  color: #1e3a8a;
}
.cyr-key-space {
  flex: 4 1 7rem;
  min-width: 5rem;
  font-size: 0.72rem;
  font-weight: 700;
  text-transform: none;
  letter-spacing: 0.06em;
}
.cyr-key-backsp { min-width: 3.35rem; font-size: 0.65rem; }
.colour-legend-details { margin-top: 0.5rem; margin-bottom: 0.75rem; border: 1px solid rgba(139,115,85,0.35); border-radius: 4px; background: #f8f6f2; }
.colour-legend-details > summary { cursor: pointer; padding: 0.6rem 1rem; font-weight: 600; color: #4a5568; list-style: none; position: sticky; top: 0; z-index: 11; background: #f8f6f2; box-shadow: 0 1px 0 rgba(139,115,85,0.18); }
.taxonomy-ref-details > summary { position: sticky; top: 0; z-index: 9; background: #f5f0e6; box-shadow: 0 1px 0 rgba(139,115,85,0.2); }
.colour-legend-details > summary::-webkit-details-marker { display: none; }
.colour-legend-details .colour-legend { margin-top: 0; border: none; background: transparent; }
.pdf-external-wrap { margin: 0 0 0.5rem; font-size: 0.9rem; }
.pdf-open-tab-btn { background: none; border: none; padding: 0; margin: 0; font: inherit; cursor: pointer; color: #7c2d12; font-weight: 500; text-decoration: underline; text-align: left; }
.pdf-open-tab-btn:hover { color: #991b1b; }
.pdf-view-section .pdf-view-wrap { margin-top: 0.5rem; border: 1px solid #8b7355; border-radius: 4px; overflow: hidden; background: #fffef9; min-height: 120px; }
.pdf-view-section iframe { width: 100%; height: 72vh; min-height: 440px; border: none; display: block; }
.places-srcdoc-store { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
.doc-viz-places-embed-wrap { position: relative; }
.pdf-view-placeholder { padding: 1.25rem; color: #6b7280; font-size: 0.95rem; line-height: 1.5; }
.hidden-comparison-json { display: none !important; }
.colour-legend { margin-top: 1rem; padding: 1.25rem; background: #e8e4dc; border-radius: 6px; font-size: 0.95rem; border: 1px solid rgba(139,115,85,0.4); }
.colour-legend-section { margin-bottom: 1rem; }
.colour-legend-section:last-child { margin-bottom: 0; }
.colour-legend-section-title { font-weight: 700; color: #2d3748; margin-bottom: 0.5rem; font-size: 1rem; letter-spacing: 0.02em; }
.colour-legend-items { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 0.5rem 1.25rem; }
.colour-legend-item { display: flex; align-items: center; gap: 0.5rem; padding: 0.25rem 0; }
.colour-legend-trigger {
  display: flex; align-items: center; gap: 0.5rem; width: 100%; margin: 0; padding: 0.35rem 0.45rem;
  border: none; border-radius: 4px; background: transparent; cursor: pointer; text-align: left;
  font: inherit; color: inherit;
}
.colour-legend-trigger:hover, .colour-legend-trigger:focus-visible {
  background: rgba(139,115,85,0.14); outline: 2px solid rgba(139,115,85,0.35); outline-offset: 1px;
}
.colour-swatch { width: 16px; height: 16px; border-radius: 3px; border: 1px solid rgba(0,0,0,0.25); flex-shrink: 0; }
.colour-legend-narrative-block { font-size: 0.85rem; color: #5a5348; margin-top: 0.5rem; line-height: 1.5; }
.legend-narrative-prose { margin-bottom: 0.35rem; max-width: 54rem; }
.legend-highlighting-details { margin-top: 0.35rem; border: 1px solid rgba(139,115,85,0.45); border-radius: 8px; background: linear-gradient(165deg, #f1ebe1 0%, #e8e0d4 100%); box-shadow: inset 0 1px 0 rgba(255,255,255,0.72); overflow: hidden; }
.legend-highlighting-details[open] { background: linear-gradient(165deg, #f7f1e8 0%, #ece5da 100%); }
.legend-highlighting-summary { list-style: none; cursor: pointer; padding: 0.48rem 0.75rem 0.48rem 0.65rem; font-weight: 700; font-size: 0.82rem; color: #3d2f24; letter-spacing: 0.03em; background: linear-gradient(180deg,#ebe4d6,#dfd6c4); border-bottom: 1px solid rgba(139,115,85,0.38); display: block; user-select: none; }
.legend-highlighting-summary::-webkit-details-marker { display: none; }
.legend-highlighting-summary-text { font-family: ui-serif, Georgia, 'Times New Roman', serif; display: inline; }
.legend-highlighting-summary-text::after {
  content: '';
  display: inline-block;
  margin-left: 0.38rem;
  vertical-align: 0.15em;
  width: 0.42rem;
  height: 0.42rem;
  border-right: 2px solid #6b5344;
  border-bottom: 2px solid #6b5344;
  transform: rotate(45deg);
  transition: transform 0.15s ease;
  opacity: 0.85;
}
.legend-highlighting-details[open] > .legend-highlighting-summary .legend-highlighting-summary-text::after {
  transform: rotate(-135deg);
  vertical-align: 0.08em;
}
.legend-highlighting-summary:focus-visible { outline: 2px solid rgba(139,0,0,0.45); outline-offset: 2px; }
.legend-note-tab-list {
  display: flex;
  flex-direction: column;
  gap: 0.52rem;
  padding: 0.68rem 0.72rem 0.88rem 0.88rem;
  background:
    repeating-linear-gradient(0deg, transparent, transparent 11px, rgba(139,115,85,0.055) 11px, rgba(139,115,85,0.055) 12px),
    linear-gradient(180deg, rgba(255,254,249,0.65), rgba(246,241,230,0.98));
  border-top: 1px solid rgba(139,115,85,0.14);
}
.legend-note-tab { margin: 0; }
.legend-note-tab-sheet {
  position: relative;
  padding: 0.32rem 0.55rem 0.4rem 1rem;
  border-radius: 3px 11px 11px 4px;
  background: linear-gradient(180deg, #fffef9 0%, #faf6ec 100%);
  border: 1px solid rgba(90,72,58,0.2);
  border-left: none;
  box-shadow:
    inset 0 1px 0 rgba(255,255,255,0.92),
    0 2px 5px rgba(45,34,20,0.06),
    1px 3px 0 rgba(70,52,38,0.04);
  transform-origin: 8% 50%;
  transition: transform 0.24s ease, box-shadow 0.24s ease, border-color 0.24s ease;
}
.legend-note-tab-sheet::before {
  content: '';
  position: absolute;
  left: 0;
  top: 5px;
  bottom: 5px;
  width: 6px;
  border-radius: 3px 0 0 3px;
  box-shadow: inset 0 0 0 1px rgba(0,0,0,0.11);
}
.legend-note-tab:nth-child(1) .legend-note-tab-sheet::before {
  background: linear-gradient(180deg, #c02626 0%, #991b1b 52%, #7f1d1d 100%);
}
.legend-note-tab:nth-child(2) .legend-note-tab-sheet::before {
  background: linear-gradient(180deg, #14b8a6 0%, #0d9488 52%, #115e59 100%);
}
.legend-note-tab:nth-child(3) .legend-note-tab-sheet::before {
  background: linear-gradient(180deg, #818cf8 0%, #6366f1 52%, #4338ca 100%);
}
.legend-note-tab:nth-child(4) .legend-note-tab-sheet::before {
  background: linear-gradient(180deg, #eab308 0%, #ca8a04 52%, #a16207 100%);
}
.legend-note-tab:nth-child(n+5) .legend-note-tab-sheet::before {
  background: linear-gradient(180deg, #78716c 0%, #57534e 52%, #44403c 100%);
}
.legend-note-tab-inner { padding: 0.28rem 0.08rem 0.34rem 0.05rem; font-size: 0.82rem; line-height: 1.52; color: #4a5568; }
.legend-note-tab-inner strong { color: #2d3748; }
.legend-note-tab:hover .legend-note-tab-sheet {
  transform: translateY(-3px) rotate(-0.4deg);
  box-shadow:
    inset 0 1px 0 rgba(255,255,255,0.98),
    0 12px 24px rgba(45,34,20,0.09),
    2px 5px 0 rgba(70,52,38,0.06);
  border-color: rgba(139,115,85,0.42);
}
.legend-highlighting-details[open] .legend-note-tab .legend-note-tab-sheet {
  animation: legendSheetLand 0.46s cubic-bezier(0.22, 1, 0.36, 1) backwards;
}
.legend-highlighting-details[open] .legend-note-tab:nth-child(1) .legend-note-tab-sheet { animation-delay: 0.03s; }
.legend-highlighting-details[open] .legend-note-tab:nth-child(2) .legend-note-tab-sheet { animation-delay: 0.09s; }
.legend-highlighting-details[open] .legend-note-tab:nth-child(3) .legend-note-tab-sheet { animation-delay: 0.15s; }
.legend-highlighting-details[open] .legend-note-tab:nth-child(4) .legend-note-tab-sheet { animation-delay: 0.21s; }
@keyframes legendSheetLand {
  from {
    opacity: 0;
    transform: translateY(16px) rotate(-1.1deg) scale(0.98);
  }
  to {
    opacity: 1;
    transform: translateY(0) rotate(0deg) scale(1);
  }
}
@media (prefers-reduced-motion: reduce) {
  .document-text-panels.illuminator-vignette-pulse::after {
    animation: none !important;
    opacity: 0 !important;
  }
  .collapsible-section[open] > .collapsible-body,
  .legend-highlighting-details[open] .legend-note-tab .legend-note-tab-sheet {
    animation: none !important;
  }
  .tab-content:not(#tab-intro):not(#tab-dev-label-export) .collapsible-section[open] > summary::after,
  .tab-content:not(#tab-intro):not(#tab-dev-label-export) .colour-legend-details[open] > summary::after,
  .tab-content:not(#tab-intro):not(#tab-dev-label-export) .legend-highlighting-details[open] > .legend-highlighting-summary::after,
  .tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-config-panel[open] > summary::after,
  .tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-calculated[open] > summary::after,
  .tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-to-read[open] > summary::after,
  .tab-content:not(#tab-intro):not(#tab-dev-label-export) .glossary-how-search-details[open] > summary::after,
  body.standalone-viz-page .viz-config-panel[open] > summary::after,
  body.standalone-viz-page .viz-how-calculated[open] > summary::after,
  body.standalone-viz-page .viz-how-to-read[open] > summary::after {
    animation: none !important;
    opacity: 0.94;
    transform: translateY(-50%) rotate(-2.5deg);
  }
  .legend-note-tab:hover .legend-note-tab-sheet {
    transform: none;
    box-shadow:
      inset 0 1px 0 rgba(255,255,255,0.92),
      0 2px 5px rgba(45,34,20,0.06),
      1px 3px 0 rgba(70,52,38,0.04);
    border-color: rgba(90,72,58,0.2);
  }
}
.document-text-panels { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; align-items: start; position: relative; }
.document-text-panels::after {
  content: "";
  pointer-events: none;
  position: absolute;
  inset: 0;
  border-radius: 6px;
  box-shadow: inset 0 0 0 0 rgba(120, 55, 20, 0);
  opacity: 0;
  z-index: 4;
  transition: opacity 0.35s ease;
}
.document-text-panels.illuminator-vignette-pulse::after {
  animation: illuminatorVignetteWarm 1.15s ease-out forwards;
}
@keyframes illuminatorVignetteWarm {
  0% { opacity: 0; box-shadow: inset 0 0 0 0 rgba(120, 55, 20, 0); }
  40% { opacity: 1; box-shadow: inset 0 0 5rem 1.5rem rgba(210, 120, 48, 0.33); }
  100% { opacity: 0; box-shadow: inset 0 0 4rem 1rem rgba(210, 120, 48, 0); }
}
.illuminator-vignette-opt {
  display: inline-flex;
  align-items: center;
  gap: 0.38rem;
  font-size: 0.82rem;
  color: #4a5568;
  cursor: pointer;
  user-select: none;
  margin-left: 0.15rem;
}
.illuminator-vignette-opt input { accent-color: #8b0000; cursor: pointer; }
.typewriter-plaque-logo {
  display: block;
  width: auto;
  height: auto;
  max-width: 2.55rem;
  max-height: 2.05rem;
  margin: 0;
  object-fit: contain;
  filter: drop-shadow(0 1px 2px rgba(0, 0, 0, 0.14));
}
.typewriter-plaque-brand {
  display: flex;
  flex-direction: column;
  align-items: center;
  row-gap: 0.16rem;
  width: 100%;
  box-sizing: border-box;
  margin: 0 0 0.22rem;
  padding: 0.14rem 0.38rem 0.16rem;
  border: 1px solid rgba(105, 82, 62, 0.52);
  border-radius: 3px;
  background: linear-gradient(168deg, #f3ebe0 0%, #dfd3c5 42%, #cbbdae 100%);
  box-shadow:
    inset 0 2px 5px rgba(255,255,255,0.65),
    inset 0 -4px 12px rgba(55, 42, 32, 0.07),
    0 2px 8px rgba(0,0,0,0.12);
}
.typewriter-plaque-brand-top {
  display: inline-flex;
  flex-direction: row;
  align-items: center;
  justify-content: center;
  gap: 0.28rem;
  width: auto;
  max-width: 100%;
  margin: 0 auto;
}
.typewriter-plaque-brand--solo .typewriter-plaque-brand-text {
  align-items: center;
  padding: 0;
}
.typewriter-plaque-model-strip {
  width: 100%;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0.06rem;
  padding: 0.24rem 0.55rem 0.28rem;
  margin: 0.02rem 0 0;
  border-radius: 2px;
  background:
    linear-gradient(165deg, rgba(56, 50, 44, 0.16) 0%, rgba(24, 22, 20, 0.26) 48%, rgba(18, 16, 15, 0.32) 100%);
  border: 1px solid rgba(62, 54, 46, 0.65);
  box-shadow:
    inset 0 4px 14px rgba(0, 0, 0, 0.35),
    inset 0 -3px 8px rgba(255, 250, 242, 0.05),
    inset 0 1px 0 rgba(255, 255, 255, 0.1),
    0 1px 0 rgba(255, 255, 255, 0.45);
}
.typewriter-plaque-model-codicil {
  font-family: 'JetBrains Mono', ui-monospace, monospace;
  font-size: 0.46rem;
  font-weight: 500;
  letter-spacing: 0.48em;
  text-transform: uppercase;
  color: rgba(62, 52, 42, 0.78);
  text-shadow: 0 1px 0 rgba(255, 255, 255, 0.42);
  padding-left: 0.48em;
  line-height: 1;
}
.typewriter-plaque-brand-logo-cell {
  display: flex;
  justify-content: center;
  align-items: center;
  flex-shrink: 0;
  padding: 0;
}
.typewriter-plaque-brand-text {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0;
  padding: 0;
  line-height: 1.05;
  min-width: 0;
  text-align: center;
  flex-shrink: 0;
}
.typewriter-plaque-brand-text--solo {
  align-items: center;
  padding: 0;
}
.typewriter-plaque-adalet {
  font-family: "Cormorant", "Crimson Text", Georgia, serif;
  font-size: 1.02rem;
  font-weight: 600;
  letter-spacing: 0.2em;
  padding-left: 0.2em;
  line-height: 1;
  color: #251c17;
  font-variant: small-caps;
  text-align: center;
  white-space: nowrap;
  text-shadow: 0 1px 0 rgba(255,255,255,0.5);
}
.typewriter-plaque-mark {
  display: inline-block;
  position: relative;
  margin-top: 0;
  padding-top: 0;
  font-family: "Fraunces", "Cormorant", Georgia, serif;
  font-size: 0.84rem;
  font-weight: 700;
  font-style: normal;
  font-optical-sizing: auto;
  letter-spacing: 0.17em;
  line-height: 1.15;
  color: #b24c22;
  text-shadow:
    0 1px 0 rgba(255, 240, 224, 0.92),
    0 -1px 1px rgba(56, 26, 14, 0.42),
    0 2px 5px rgba(200, 96, 48, 0.28);
}
@supports ((-webkit-background-clip: text) or (background-clip: text)) {
  .typewriter-plaque-mark {
    background-image: linear-gradient(
      168deg,
      #fce8b8 0%,
      #e89438 32%,
      #c24e1f 62%,
      #742314 100%
    );
    -webkit-background-clip: text;
    background-clip: text;
    color: transparent;
    -webkit-text-fill-color: transparent;
    text-shadow: none;
    filter: drop-shadow(0 1px 0 rgba(255, 247, 236, 0.92)) drop-shadow(0 2px 5px rgba(90, 42, 22, 0.38));
  }
}
.cyrillic-keyboard-popup-wrap .typewriter-plaque-brand-top {
  gap: 0.24rem;
}
.cyrillic-keyboard-popup-wrap .typewriter-plaque-logo {
  max-width: 2.35rem;
  max-height: 1.9rem;
}
.cyrillic-keyboard-popup-wrap .typewriter-plaque-adalet {
  font-size: 0.96rem;
  letter-spacing: 0.18em;
  padding-left: 0.18em;
}
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyrillic-keyboard-frame { padding: 0.48rem 0.52rem 0.56rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyrillic-keyboard-row { gap: 0.3rem; margin-bottom: 0.34rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .kb-stagger-1 { padding-left: 0.72rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .kb-stagger-2 { padding-left: 1.42rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-ins { font-size: 0.8rem; padding: 0.38rem 0.24rem; min-width: 1.56rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-ins.cyr-key-bottom-letter { min-width: 1.48rem; padding-left: 0.24rem; padding-right: 0.24rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-mod { font-size: 0.61rem; padding: 0.4rem 0.46rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-space { min-width: 4.4rem; font-size: 0.65rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-caps { min-width: 4.05rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-shift { min-width: 3.55rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-backsp { min-width: 2.95rem; font-size: 0.6rem; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyrillic-keyboard-frame {
  background: linear-gradient(168deg, #3f3c38 0%, #282624 45%, #1b1a18 100%);
  border: 1px solid #0f0e0d;
  box-shadow: inset 0 3px 14px rgba(0,0,0,0.55), 0 6px 22px rgba(0,0,0,0.38), inset 0 1px 0 rgba(255,255,255,0.05);
}
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-ins {
  background: linear-gradient(180deg, #504c47 0%, #353330 48%, #262422 100%);
  color: #f4f1ea;
  border-color: #0c0c0c;
  box-shadow: 0 2px 0 #121110, 0 4px 8px rgba(0,0,0,0.35), inset 0 1px 0 rgba(255,255,255,0.07);
}
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-ins:hover {
  background: linear-gradient(180deg, #5c5853 0%, #3d3a37 50%, #2f2c29 100%);
}
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-ins:active {
  box-shadow: 0 0 0 #121110, 0 1px 3px rgba(0,0,0,0.28), inset 0 2px 6px rgba(0,0,0,0.35);
}
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-mod {
  background: linear-gradient(180deg, #6f726d 0%, #4a4d48 52%, #3a3d38 100%);
  color: #eceae5;
  border-color: #1e201d;
  box-shadow: 0 2px 0 #252824, 0 3px 6px rgba(0,0,0,0.28), inset 0 1px 0 rgba(255,255,255,0.12);
}
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-mod:hover { filter: brightness(1.06); }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-mod:active { box-shadow: 0 0 0 #252824; }
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-caps.active {
  background: linear-gradient(180deg, #b8d4b4 0%, #6a9a62 45%, #4a7a42 100%);
  border-color: #2d5a27;
  color: #0f2410;
}
.cyrillic-keyboard-popup-wrap .cyrillic-keyboard .cyr-key-shift.active {
  background: linear-gradient(180deg, #93b8e8 0%, #4a78c4 50%, #355fa8 100%);
  border-color: #1d4ed8;
  color: #e8eefc;
}
.document-text-view.layout-stacked .document-text-panels { grid-template-columns: 1fr !important; }
.reader-layout-toggle.btn-segmented,
.reader-layout-toggle { display: inline-flex; border: 1px solid #8b7355; border-radius: 4px; overflow: hidden; margin-right: 0.35rem; box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06); }
.reader-layout-btn { padding: 0 0.85rem; min-height: var(--archive-control-h); border: none; background: #fffef9; cursor: pointer; font-family: inherit; font-size: 0.88rem; color: #4a5568; }
.reader-layout-btn.active { background: #8b0000; color: #f5f0e6; }
.reader-layout-btn:hover:not(.active) { background: #e8e4dc; }
.doc-tab-quick-nav { display: flex; flex-wrap: wrap; gap: 0.35rem 1rem; align-items: center; margin: 0 0 1rem 0; font-size: 0.88rem; color: #4a5568; }
.doc-tab-quick-nav .doc-quick-nav-label { font-weight: 600; margin-right: 0.25rem; }
.doc-tab-quick-nav a { color: #8b0000; font-weight: 600; text-decoration: none; border-bottom: 1px dotted rgba(139,0,0,0.45); }
.doc-tab-quick-nav a:hover { text-decoration: underline; }
.doc-tab-quick-nav .doc-quick-nav-sep { color: #a8a29e; user-select: none; }
.viz-open-new-tab-btn { margin-left: 0.75rem; }
.viz-open-new-tab-btn.btn-secondary:hover { background: #ddd9d0; }
body.standalone-viz-page { min-height: 100vh; }
.standalone-viz-wrap { width: 100%; max-width: 1400px; margin: 0 auto; padding: 0 1.5rem 2rem; box-sizing: border-box; }
body.standalone-viz-page #viz-open-new-tab { display: none !important; }
.viz-standalone-subtitle { font-size: 0.95rem; color: #5a5348; margin: -0.5rem 0 1.25rem; max-width: 52rem; line-height: 1.55; }
.document-text-panel { display: flex; flex-direction: column; min-width: 0; }
.document-text-panel-label { font-weight: 700; font-size: 0.78rem; color: #4a5568; margin-bottom: 0.6rem; padding-bottom: 0.35rem; border-bottom: 1px solid #8b7355; text-transform: uppercase; letter-spacing: 0.06em; }
.document-text-content { line-height: 1.8; padding: 1rem; background: #fffef9; border-radius: 4px; border: 1px solid #8b7355; min-height: 80px; max-height: min(70vh, 720px); overflow: auto; white-space: pre-wrap; box-shadow: inset 0 1px 2px rgba(0,0,0,0.03); }
.document-text-content .doc-entry { margin-right: 0; padding: 0 1px; border-radius: 2px; box-decoration-break: clone; -webkit-box-decoration-break: clone; }
/* Illuminator transcript panes: period-documentary typography (UI chrome stays Crimson Text). */
.document-text-panel--eng .document-text-content,
.document-text-content--eng {
  font-family: "Source Serif 4", "Times New Roman", Times, serif;
  font-optical-sizing: auto;
  font-feature-settings: "kern" 1, "liga" 1;
}
.document-text-panel--rus .document-text-content,
.document-text-content--rus {
  font-family: "PT Serif", "Times New Roman", Times, serif;
  font-feature-settings: "kern" 1, "liga" 1;
}
.document-text-panel--eng .document-text-content,
.document-text-panel--rus .document-text-content {
  background:
    linear-gradient(165deg, rgba(255, 254, 249, 0.98) 0%, rgba(252, 248, 238, 0.99) 48%, rgba(248, 242, 230, 1) 100%);
  border-color: #9a8268;
  box-shadow:
    inset 0 0 0 1px rgba(255, 255, 255, 0.65),
    inset 0 2px 8px rgba(62, 52, 42, 0.06),
    0 1px 2px rgba(62, 52, 42, 0.08);
}
/* Readable illuminator: display-only layout marks from _tl_render_gap (text content unchanged). */
.document-text-content.tl-readable { white-space: normal; font-size: 1.02rem; line-height: 1.72; padding: 1.25rem clamp(0.9rem, 3vw, 1.5rem) 1.5rem; overflow-wrap: break-word; color: #2a3340; }
.document-text-view.layout-stacked .document-text-content.tl-readable { padding-left: max(1.5rem, calc((100% - 46rem) / 2)); padding-right: max(1.5rem, calc((100% - 46rem) / 2)); }
.document-text-panel--eng .document-text-content.tl-readable,
.document-text-panel--rus .document-text-content.tl-readable {
  max-width: 42rem;
  margin-left: auto;
  margin-right: auto;
}
.document-text-content.tl-readable .tl-br { display: block; margin: 0; padding: 0; }
.document-text-content.tl-readable .tl-br-line { height: 0.45em; }
.document-text-content.tl-readable .tl-br-hline { height: 0.05em; }
.document-text-content.tl-readable .doc-entry { padding: 0; }
.document-text-content.tl-readable .tl-br-para { height: 1.1em; }
.document-text-content.tl-readable .tl-br-head { height: 1.6em; }
.document-text-content.tl-readable .tl-br-after-head { height: 0.35em; }
.document-text-content.tl-readable .tl-hy { display: none; }
.document-text-content.tl-readable .doc-entry.tl-note { font-size: 0.84em; font-style: italic; opacity: 0.62; letter-spacing: 0.01em; color: #4a5568; }
.document-text-content.tl-readable .doc-entry.tl-note.tl-note-struck { text-decoration: line-through; text-decoration-color: rgba(74, 85, 104, 0.55); opacity: 0.48; }
.document-text-content.tl-readable .doc-entry.tl-h { font-weight: 700; letter-spacing: 0.03em; }
.document-text-content.tl-readable .doc-entry.tl-h2 { font-style: italic; letter-spacing: 0.02em; }
.document-clear-filters.btn-secondary:hover { background: #e8e4dc; }
.comparison-table-clear.btn-secondary:hover { background: #e8e4dc; }
.comparison-export-json.btn-secondary:hover { background: #ddd9d0; }
.document-text-content .doc-entry.doc-gap { margin-right: 0; }
.document-text-content.filter-active .doc-entry.dimmed { color: #999 !important; opacity: 0.4 !important; }
.document-text-content:not(.filter-active) .doc-entry.dimmed { color: inherit !important; opacity: 1 !important; }
.document-text-content.filter-active .doc-entry { color: #aaa !important; opacity: 0.25 !important; }
.document-text-content.filter-active .doc-entry.filter-match { opacity: 1 !important; color: inherit !important; }
.document-text-content.filter-active .doc-entry.doc-entry-highlight-brief { opacity: 1 !important; color: inherit !important; }
.document-text-content.filter-active .doc-entry.filter-match mark.doc-search-hit { opacity: 1 !important; color: inherit !important; background: rgba(255, 193, 7, 0.82) !important; }
mark.illuminator-range-hit { background: rgba(255, 193, 7, 0.88); color: inherit; padding: 0 1px; border-radius: 2px; box-shadow: 0 0 0 1px rgba(139, 0, 0, 0.25); animation: illuminatorRangeFade 2.1s ease-out forwards; }
mark.illuminator-range-hit.filter-match { opacity: 1 !important; }
@keyframes illuminatorRangeFade { 0% { background: rgba(255, 193, 7, 0.92); } 65% { background: rgba(255, 193, 7, 0.55); } 100% { background: transparent; box-shadow: none; } }
.document-text-content mark.doc-search-hit { background: rgba(255, 193, 7, 0.72) !important; color: inherit !important; padding: 0 1px; border-radius: 2px; box-decoration-break: clone; -webkit-box-decoration-break: clone; }
@media (max-width: 900px) { .document-text-panels { grid-template-columns: 1fr; } }
/* Glossary search and filter */
.glossary-controls { display: flex; flex-wrap: wrap; gap: 1rem; align-items: center; margin-bottom: 0; }
.glossary-controls-search { margin-bottom: 0.75rem; }
.glossary-controls-filters { margin-bottom: 1.5rem; align-items: flex-end; }
.glossary-controls .glossary-search { min-width: min(100%, 520px); flex: 1 1 520px; padding: 0.5rem 1rem; border: 1px solid #8b7355; border-radius: 4px; font-size: 1rem; background: #fff; height: 2.5rem; }
.glossary-how-search-details { margin: 0 0 1rem 0; border: 1px solid rgba(139,115,85,0.45); border-radius: 4px; background: #faf8f4; width: 100%; max-width: 100%; box-sizing: border-box; }
.glossary-how-search-details > summary { padding: 0.55rem 0.9rem; cursor: pointer; font-weight: 600; color: #4a5568; font-size: 0.92rem; list-style: none; white-space: normal; line-height: 1.35; min-height: 2.5rem; display: flex; align-items: center; box-sizing: border-box; }
.glossary-how-search-details > summary::-webkit-details-marker { display: none; }
.glossary-how-search-body { padding: 0.6rem 0.85rem 0.85rem; font-size: 0.88rem; line-height: 1.55; color: #4a5568; border-top: 1px dashed rgba(139,115,85,0.35); }
.glossary-how-search-body code { font-family: 'JetBrains Mono', monospace; font-size: 0.82rem; background: rgba(139,115,85,0.12); padding: 0.08rem 0.28rem; border-radius: 3px; }
.colour-legend-narrative { font-size: 0.88rem; line-height: 1.55; color: #4a5568; text-align: left; }
.colour-legend-narrative strong { color: #2d3748; }
.glossary-controls .glossary-filter-wrap { display: flex; align-items: center; gap: 0.5rem; }
.glossary-controls .glossary-filter-wrap label { font-size: 0.9rem; color: #4a5568; white-space: nowrap; }
.glossary-controls .glossary-doc-filter { min-width: 200px; padding: 0.5rem 1rem; border: 1px solid #8b7355; border-radius: 4px; font-size: 1rem; background: #fff; height: 2.5rem; }
.glossary-controls .glossary-label-source-wrap { display: flex; align-items: center; gap: 0.5rem; flex: 1 1 100%; }
.glossary-controls .glossary-label-source-wrap label { font-size: 0.9rem; color: #4a5568; white-space: nowrap; }
.glossary-controls .glossary-label-source { min-width: 220px; padding: 0.5rem 1rem; border: 1px solid #8b7355; border-radius: 4px; font-size: 1rem; background: #fff; height: 2.5rem; }
.glossary-terms-layer.glossary-layer-hidden { display: none !important; }
.table-comparison-run-select, .doc-comparison-run-select { padding: 0.45rem 0.6rem; border: 1px solid #8b7355; border-radius: 4px; font-size: 0.9rem; background: #fff; max-width: 100%; }
.comparison-table-controls .comparison-run-toolbar-group { position: relative; z-index: 30; }
.glossary-searchable-section.hidden { display: none; }
.glossary-term-item.hidden { display: none; }
.glossary-view-link { color: #8b0000; text-decoration: none; font-weight: 600; }
.glossary-view-link:hover { text-decoration: underline; }
/* Collapsible sections: style direct child summary only so unrelated nested <details> are not styled as section headers. */
.collapsible-section {
  margin-bottom: 1rem;
  border: 1px solid #8b7355;
  border-radius: 4px;
  overflow: visible;
  box-shadow: 0 2px 8px rgba(0,0,0,0.08);
}
.collapsible-section:not([open]) > summary {
  border-radius: 4px;
}
.collapsible-section[open] > summary {
  border-radius: 4px 4px 0 0;
  border-bottom: 1px dashed rgba(139,115,85,0.4);
}
.collapsible-section > summary {
  position: relative;
  display: flex;
  align-items: center;
  gap: 0.65rem;
  padding: 1rem 1.25rem;
  min-width: 0;
  font-weight: 600;
  cursor: pointer;
  list-style: none;
  background: linear-gradient(135deg, #e8e4dc 0%, #ddd9d0 100%);
  user-select: none;
}
.collapsible-section > summary > * { min-width: 0; }
.collapsible-section > summary::-webkit-details-marker { display: none; }
.collapsible-section > summary::before {
  content: "";
  display: inline-block;
  width: 1rem;
  height: 1rem;
  margin-right: 0;
  background: radial-gradient(circle at 30% 30%, #8b0000, #6b0000);
  border-radius: 50%;
  border: 1px solid #4a0000;
  box-shadow: inset 0 1px 2px rgba(255,255,255,0.2);
  flex-shrink: 0;
}
.collapsible-section[open] > summary::before {
  background: radial-gradient(circle at 30% 30%, #2d5a27, #1a3518);
  border-color: #1a3518;
}
.collapsible-section > summary:hover { background: linear-gradient(135deg, #ddd9d0 0%, #d0ccc4 100%); }
.collapsible-section .collapsible-body {
  padding: 1.25rem;
  background: #fffef9;
  border-radius: 0 0 4px 4px;
}
.collapsible-section[open] > .collapsible-body { animation: collapsibleBodyReveal 0.38s cubic-bezier(0.22, 1, 0.36, 1); }
@keyframes collapsibleBodyReveal {
  from { opacity: 0; transform: translateY(8px); }
  to { opacity: 1; transform: translateY(0); }
}
/* Nested <details> (colour legend, highlighting notes, viz config, glossary help): same status dot + stamp as collapsibles; each row's [open] only — never inherited from parent sections */
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .colour-legend-details > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .legend-highlighting-details > .legend-highlighting-summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-config-panel > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-calculated > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-to-read > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .glossary-how-search-details > summary,
body.standalone-viz-page .viz-config-panel > summary,
body.standalone-viz-page .viz-how-calculated > summary,
body.standalone-viz-page .viz-how-to-read > summary {
  position: relative;
  display: flex;
  align-items: center;
  gap: 0.65rem;
}
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .legend-highlighting-details > .legend-highlighting-summary .legend-highlighting-summary-text {
  min-width: 0;
}
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .colour-legend-details > summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .legend-highlighting-details > .legend-highlighting-summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-config-panel > summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-calculated > summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-to-read > summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .glossary-how-search-details > summary::before,
body.standalone-viz-page .viz-config-panel > summary::before,
body.standalone-viz-page .viz-how-calculated > summary::before,
body.standalone-viz-page .viz-how-to-read > summary::before {
  content: "";
  display: inline-block;
  width: 1rem;
  height: 1rem;
  flex-shrink: 0;
  background: radial-gradient(circle at 30% 30%, #8b0000, #6b0000);
  border-radius: 50%;
  border: 1px solid #4a0000;
  box-shadow: inset 0 1px 2px rgba(255,255,255,0.2);
}
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .colour-legend-details[open] > summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .legend-highlighting-details[open] > .legend-highlighting-summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-config-panel[open] > summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-calculated[open] > summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-to-read[open] > summary::before,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .glossary-how-search-details[open] > summary::before,
body.standalone-viz-page .viz-config-panel[open] > summary::before,
body.standalone-viz-page .viz-how-calculated[open] > summary::before,
body.standalone-viz-page .viz-how-to-read[open] > summary::before {
  background: radial-gradient(circle at 30% 30%, #2d5a27, #1a3518);
  border-color: #1a3518;
}
/* CLASSIFIED / DECLASSIFIED (Intro & dev export excluded); scoped per <details> row */
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .collapsible-section > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .colour-legend-details > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .legend-highlighting-details > .legend-highlighting-summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-config-panel > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-calculated > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-to-read > summary,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .glossary-how-search-details > summary,
body.standalone-viz-page .viz-config-panel > summary,
body.standalone-viz-page .viz-how-calculated > summary,
body.standalone-viz-page .viz-how-to-read > summary {
  padding-right: 7.25rem;
}
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .collapsible-section:not([open]) > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .colour-legend-details:not([open]) > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .legend-highlighting-details:not([open]) > .legend-highlighting-summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-config-panel:not([open]) > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-calculated:not([open]) > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-to-read:not([open]) > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .glossary-how-search-details:not([open]) > summary::after,
body.standalone-viz-page .viz-config-panel:not([open]) > summary::after,
body.standalone-viz-page .viz-how-calculated:not([open]) > summary::after,
body.standalone-viz-page .viz-how-to-read:not([open]) > summary::after {
  content: "CLASSIFIED";
  position: absolute;
  top: 50%;
  right: 0.55rem;
  display: block;
  margin: 0;
  padding: 0.08rem 0.28rem 0.12rem;
  font-family: 'JetBrains Mono', monospace;
  font-size: clamp(0.52rem, 1.65vw, 0.62rem);
  letter-spacing: 0.1em;
  line-height: 1.15;
  white-space: nowrap;
  color: #6b1212;
  pointer-events: none;
  text-align: center;
  border: 1px solid rgba(139, 0, 0, 0.42);
  border-radius: 2px;
  background: linear-gradient(180deg, rgba(255,255,255,0.38) 0%, rgba(254, 226, 226, 0.58) 100%);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.65), 0 1px 2px rgba(0,0,0,0.12);
  transform-origin: 50% 55%;
  opacity: 0.88;
  transform: translateY(-50%) rotate(-2.5deg);
}
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .collapsible-section[open] > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .colour-legend-details[open] > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .legend-highlighting-details[open] > .legend-highlighting-summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-config-panel[open] > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-calculated[open] > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .viz-how-to-read[open] > summary::after,
.tab-content:not(#tab-intro):not(#tab-dev-label-export) .glossary-how-search-details[open] > summary::after,
body.standalone-viz-page .viz-config-panel[open] > summary::after,
body.standalone-viz-page .viz-how-calculated[open] > summary::after,
body.standalone-viz-page .viz-how-to-read[open] > summary::after {
  content: "DECLASSIFIED";
  position: absolute;
  top: 50%;
  right: 0.55rem;
  display: block;
  margin: 0;
  padding: 0.08rem 0.28rem 0.12rem;
  font-family: 'JetBrains Mono', monospace;
  font-size: clamp(0.52rem, 1.65vw, 0.62rem);
  letter-spacing: 0.1em;
  line-height: 1.15;
  white-space: nowrap;
  color: #1e4620;
  pointer-events: none;
  text-align: center;
  border: 1px solid rgba(45, 90, 39, 0.55);
  border-radius: 2px;
  background: linear-gradient(180deg, rgba(255,255,255,0.35) 0%, rgba(220, 237, 220, 0.65) 100%);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.65), 0 1px 2px rgba(0,0,0,0.12);
  transform-origin: 50% 55%;
  animation: declassifiedStampIn 0.58s cubic-bezier(0.33, 1.24, 0.48, 1) forwards;
}
@keyframes declassifiedStampIn {
  0% {
    opacity: 0;
    transform: translateY(-50%) translate(12px, -28px) scale(1.42) rotate(-22deg);
  }
  52% {
    opacity: 1;
    transform: translateY(-50%) translate(-3px, 5px) scale(0.86) rotate(-7deg);
  }
  72% {
    transform: translateY(-50%) translate(2px, -3px) scale(1.05) rotate(-4deg);
  }
  100% {
    opacity: 0.95;
    transform: translateY(-50%) translate(0, 0) scale(1) rotate(-2.5deg);
  }
}
/* Sticky document text controls */
.document-text-controls-sticky { position: sticky; top: 0; z-index: 10; background: #f5f0e6; padding: 0.85rem 0 0.65rem; margin-bottom: 0.65rem; border-bottom: 1px solid rgba(139,115,85,0.35); box-shadow: 0 4px 12px rgba(62, 52, 42, 0.06); }
.document-text-controls-filters.archive-filter-card { margin-bottom: 0.5rem; }
.comparison-table-controls .archive-filter-card { margin-bottom: 0.35rem; }
/* Segment spans in illuminator (no click popover) */
.term-definition-popover { position: fixed; z-index: 1000; max-width: 420px; background: #fffef9; border: 1px solid #8b7355; border-radius: 4px; box-shadow: 0 4px 12px rgba(0,0,0,0.15); padding: 1rem 1.25rem; font-size: 0.9rem; line-height: 1.5; color: #4a5568; }
.term-definition-popover .term-def-title { font-weight: 600; color: #2d3748; margin-bottom: 0.5rem; font-size: 0.85rem; }
.term-definition-popover .term-def-section { margin-bottom: 0.75rem; }
.term-definition-popover .term-def-section:last-child { margin-bottom: 0; }
.term-definition-popover .term-def-label { font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em; color: #8b7355; margin-bottom: 0.25rem; }
.term-definition-popover .term-def-fallback { font-style: italic; color: #8b7355; }
/* Homepage */
.homepage-content { background: #fffef9; padding: 2rem 2rem 3rem; border-radius: 4px; border: 1px solid #8b7355; box-shadow: 0 1px 3px rgba(0,0,0,0.08); }
.homepage-section { margin-bottom: 2.5rem; }
.homepage-section:last-child { margin-bottom: 0; }
.homepage-section h3 { color: #4a5568; margin-bottom: 1rem; font-size: 1.25rem; border-bottom: 1px solid rgba(139,115,85,0.3); padding-bottom: 0.5rem; }
.homepage-section h4 { color: #4a5568; font-size: 1rem; margin-bottom: 0.75rem; }
.intro-video-note { font-size: 0.95rem; color: #4a5568; margin-bottom: 0.75rem; line-height: 1.5; }
.intro-video-section { max-width: 28rem; margin-left: auto; margin-right: auto; }
.intro-video-wrap { position: relative; width: 100%; max-width: 28rem; margin: 0 auto; aspect-ratio: 16 / 9; overflow: hidden; border-radius: 6px; border: 1px solid #8b7355; background: #1a1a1a; box-shadow: 0 2px 12px rgba(0,0,0,0.12); }
.intro-video-wrap iframe { display: block; width: 100%; height: 100%; border: 0; }
.intro-reading-list-section { max-width: 46rem; margin: 2.5rem 0 0; text-align: left; }
.intro-reading-list-subtitle { font-size: 1.05rem; color: #5a5348; margin: 0 0 1.35rem 0; line-height: 1.5; }
.intro-reading-list-section h4 {
  color: #4a4038;
  font-size: 1.08rem;
  margin: 1.75rem 0 0.85rem 0;
  padding-bottom: 0.4rem;
  border-bottom: 1px solid rgba(139,115,85,0.28);
  line-height: 1.4;
}
.intro-reading-list-section h4:first-of-type { margin-top: 0.35rem; }
.intro-reading-list { list-style: none; padding: 0; margin: 0; }
.intro-reading-list li {
  margin: 0 0 0.95rem 0;
  padding: 0;
  font-size: 1.02rem;
  line-height: 1.55;
  color: #4a4038;
}
.intro-reading-list li:last-child { margin-bottom: 0; }
.intro-reading-list em { font-style: italic; }
.intro-reading-list a { color: #8b0000; text-decoration: underline; text-underline-offset: 2px; word-break: break-word; }
.intro-reading-list a:hover { color: #6b0000; }
.intro-lead { font-size: 1.28rem; color: #4a4038; line-height: 1.65; margin: 0 0 1.25rem 0; font-weight: 600; }
.intro-team-list { list-style: none; padding: 0; margin: 0; }
.intro-team-list li {
  margin: 0 0 0.85rem 0;
  padding: 0;
  font-size: 1.08rem;
  line-height: 1.6;
  color: #4a4038;
  text-align: left;
}
.intro-team-list li:last-child { margin-bottom: 0; }
.intro-cite-section h4 {
  color: #4a4038;
  font-size: 1.08rem;
  margin: 1.75rem 0 0.85rem 0;
  padding-bottom: 0.4rem;
  border-bottom: 1px solid rgba(139,115,85,0.28);
  line-height: 1.4;
}
.intro-cite-section h4:first-of-type { margin-top: 0.35rem; }
.intro-cite-entry {
  font-size: 1.05rem;
  line-height: 1.65;
  color: #4a4038;
  margin: 0 0 1.1rem 0;
  padding-left: 1.25rem;
  text-indent: -1.25rem;
}
.intro-cite-entry em { font-style: italic; }
.intro-cite-entry a { color: #8b0000; text-decoration: underline; text-underline-offset: 2px; word-break: break-word; }
.intro-cite-entry a:hover { color: #6b0000; }
#tab-intro .homepage-section p { font-size: 1.12rem; line-height: 1.72; color: #4a4038; margin: 0 0 1.1rem 0; }
/* Comfortable reading measure for the introduction prose and citation entries. */
#tab-intro .homepage-section p, #tab-intro .homepage-section ul, #tab-intro .homepage-section ol, #tab-intro .homepage-section h3, #tab-intro .homepage-section h4, #tab-intro .intro-cite-entry { max-width: 48rem; }
#tab-intro .homepage-section p:last-child { margin-bottom: 0; }
.intro-dual-cta { display: flex; flex-wrap: wrap; gap: 1rem; align-items: stretch; margin: 1rem 0 0.5rem; }
.intro-cta-btn.btn { display: inline-flex; flex: 1 1 12rem; max-width: 22rem; font-size: 1rem; padding: 0.75rem 1.35rem; text-align: center; text-decoration: none; }
.intro-cta-btn.btn-primary:hover { color: var(--archive-cream); }
.intro-cta-btn.btn.outline-secondary { background: transparent; color: #8b0000; border: 1px solid #8b0000; box-shadow: none; }
.intro-cta-btn.btn.outline-secondary:hover { background: rgba(139,0,0,0.08); color: #8b0000; }
.intro-cta-note { font-size: 0.82rem; color: #6b7280; margin-top: 0.75rem; font-family: 'JetBrains Mono', monospace; line-height: 1.5; }
.intro-tools-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(14rem, 1fr)); gap: 1rem 1.15rem; margin-top: 1rem; }
.intro-tool-card { background: #fff; border: 1px solid rgba(139,115,85,0.35); border-radius: 6px; padding: 1rem 1.1rem; box-shadow: 0 1px 4px rgba(0,0,0,0.06); }
.intro-tool-tag { font-family: 'JetBrains Mono', monospace; font-size: 0.7rem; color: #8b7355; text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 0.35rem; display: block; }
.intro-tool-card h4 { font-size: 1rem; color: #8b0000; letter-spacing: 0.02em; margin-bottom: 0.4rem; font-weight: 600; }
.intro-tool-card p { font-size: 0.9rem; color: #5a5348; line-height: 1.55; margin: 0; }
.intro-cap-list { list-style: none; padding: 0; margin-top: 0.75rem; }
.intro-cap-list li { position: relative; padding-left: 1.35rem; margin-bottom: 0.7rem; color: #5a5348; font-size: 0.95rem; line-height: 1.5; }
.intro-cap-list li::before { content: ""; position: absolute; left: 0; top: 0.52rem; width: 0.42rem; height: 0.42rem; background: #8b0000; border-radius: 50%; opacity: 0.85; }
.intro-framework-visual { border: 1px solid rgba(139,115,85,0.5); border-radius: 6px; padding: 1.1rem 1rem; background: #f8f6f2; margin-top: 0.75rem; text-align: center; box-shadow: 0 1px 6px rgba(0,0,0,0.06); }
.intro-framework-visual h4 { font-size: 1rem; color: #8b0000; letter-spacing: 0.06em; text-transform: uppercase; margin-bottom: 1rem; font-weight: 600; }
.intro-fw-columns { display: flex; flex-wrap: wrap; gap: 1rem; justify-content: center; }
.intro-fw-col { flex: 1 1 11rem; padding: 1rem; border-radius: 4px; border: 1px dashed rgba(139,115,85,0.5); background: #fffef9; }
.intro-fw-col strong { display: block; font-size: 0.95rem; margin-bottom: 0.35rem; color: #2d3748; }
.intro-fw-col span.tech { font-size: 0.8rem; color: #6b7280; font-family: 'JetBrains Mono', monospace; }
.intro-fw-rule { height: 0; border: none; border-top: 1px dashed rgba(139,115,85,0.45); margin: 1.15rem 0 0.85rem; }
.intro-seg-band-label { font-family: 'JetBrains Mono', monospace; font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.14em; color: #8b7355; margin-bottom: 0.65rem; }
.intro-segmentation-split { display: grid; grid-template-columns: 1fr auto 1fr; gap: 0.65rem 0.75rem; align-items: stretch; text-align: left; max-width: 46rem; margin: 0 auto; }
.intro-seg-card { position: relative; padding: 0.95rem 1rem 1rem 1rem; border-radius: 6px; background: #fffef9; overflow: hidden; }
.intro-seg-card.intro-seg-human { border: 1px solid rgba(139,0,0,0.35); box-shadow: inset 3px 0 0 #8b0000; }
.intro-seg-card.intro-seg-ai { border: 1px dashed rgba(13,148,136,0.55); box-shadow: inset 3px 0 0 #0d9488; }
.intro-seg-title { display: block; font-weight: 700; font-size: 0.92rem; color: #2d3748; letter-spacing: 0.02em; margin-bottom: 0.4rem; }
.intro-seg-human .intro-seg-title { color: #7f1d1d; }
.intro-seg-ai .intro-seg-title { color: #115e59; }
.intro-seg-desc { margin: 0; font-size: 0.88rem; line-height: 1.55; color: #4a5568; }
.intro-seg-connector { display: flex; align-items: center; justify-content: center; min-width: 2rem; }
.intro-seg-vs { font-family: 'JetBrains Mono', monospace; font-size: 0.72rem; font-weight: 600; color: #8b7355; text-transform: uppercase; letter-spacing: 0.08em; padding: 0.35rem 0.45rem; border-radius: 4px; border: 1px solid rgba(139,115,85,0.35); background: rgba(245,240,230,0.85); }
.intro-seg-footnote { margin: 0.85rem auto 0; max-width: 42rem; font-size: 0.82rem; line-height: 1.5; color: #6b7280; font-style: italic; text-align: center; }
@media (max-width: 640px) {
  .intro-segmentation-split { grid-template-columns: 1fr; }
  .intro-seg-connector { min-height: auto; padding: 0.25rem 0; }
}
.research-lab-sections > .collapsible-section,
.research-lab-sections > .colour-legend-details,
.research-lab-sections > details.taxonomy-ref-details { margin-bottom: 1.35rem; }
.research-lab-sections > .collapsible-section:last-child { margin-bottom: 0; }
.research-lab-sections > details:not(:last-child) { margin-bottom: 1.35rem; }
.tab-content[id^="tab-"]:not(#tab-home):not(#tab-intro) .header.doc-page-header { margin-bottom: 1.35rem; }
.tab-content[id^="tab-"]:not(#tab-home):not(#tab-intro) .collapsible-section { margin-bottom: 1.15rem; }
@media (min-width: 900px) {
  .collapsible-section .collapsible-body { padding: 1.35rem 1.5rem; }
}
.lab-glossary-root { margin-top: 0; padding-top: 0; border-top: none; scroll-margin-top: 1rem; }
.lab-glossary-root .header { margin-bottom: 1.25rem; }
.lab-glossary-collapsible-body > p:first-child { margin-top: 0; }
.lab-visualizations-inner .viz-controls {
  margin-top: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 0.65rem 1rem;
  align-items: end;
}
.lab-visualizations-inner .viz-controls > label[for="viz-select"] {
  grid-column: 1 / -1;
  margin-bottom: 0;
}
.lab-visualizations-inner .viz-controls .viz-select {
  grid-column: 1;
  width: 100%;
  max-width: 420px;
  min-width: 0;
  box-sizing: border-box;
}
.lab-visualizations-inner .viz-controls .viz-open-new-tab-btn {
  grid-column: 2;
  align-self: end;
  white-space: nowrap;
  margin-left: 0;
}
@media (max-width: 540px) {
  .lab-visualizations-inner .viz-controls .viz-open-new-tab-btn {
    grid-column: 1 / -1;
    justify-self: start;
  }
}
.lab-visualizations-inner .viz-controls .viz-config-panel {
  grid-column: 1 / -1;
  width: 100%;
  min-width: 0;
  box-sizing: border-box;
  margin-top: 0;
}
.taxonomy-ref-body .taxonomy-ref-block:first-child { margin-top: 0; }
.stat-summary { margin-bottom: 1rem; font-size: 1rem; }
.stat-bars-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 1.5rem; margin-bottom: 1.5rem; }
@media (max-width: 700px) { .stat-bars-grid { grid-template-columns: 1fr; } }
.stat-bars-block { background: #e8e4dc; padding: 1rem; border-radius: 4px; border: 1px solid rgba(139,115,85,0.3); }
.stat-bar-row { display: flex; align-items: center; gap: 0.5rem; margin-bottom: 0.4rem; font-size: 0.9rem; }
.stat-bar-label { flex: 0 0 45%; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.stat-bar-fill { height: 8px; background: #b91c1c; border-radius: 2px; min-width: 4px; }
.stat-bar-value { flex: 0 0 auto; font-family: 'JetBrains Mono', monospace; font-size: 0.8rem; color: #4a5568; }
.viz-controls { margin-bottom: 1.5rem; display: flex; flex-wrap: wrap; align-items: flex-end; gap: 0.75rem 1rem; }
.viz-controls label { display: block; font-weight: 600; color: #4a5568; margin-bottom: 0.5rem; }
.viz-select { padding: 0.5rem 1rem; border: 1px solid #8b7355; border-radius: 4px; font-size: 1rem; background: #fff; min-width: 260px; }
.viz-config-panel { margin-top: 1rem; border: 1px solid rgba(139,115,85,0.4); border-radius: 4px; background: #e8e4dc; }
.viz-config-panel summary { padding: 0.5rem 1rem; cursor: pointer; font-weight: 500; }
.lab-visualizations-inner .viz-controls .lab-viz-experiment-row { grid-column: 1 / -1; width: 100%; margin-bottom: 0.35rem; }
.lab-viz-experiment-row, .doc-viz-experiment-row { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem 1rem; }
.lab-viz-experiment-row label, .doc-viz-experiment-row label { font-size: 0.9rem; color: #4a5568; }
.lab-viz-experiment-select, .doc-viz-experiment-select { min-width: 12rem; max-width: 100%; padding: 0.45rem 0.6rem; border: 1px solid #8b7355; border-radius: 4px; font-size: 0.9rem; background: #fff; font-family: inherit; box-sizing: border-box; }
.doc-viz-controls .doc-viz-experiment-row { width: 100%; }
.doc-viz-controls > label { margin-bottom: 0; }
.doc-viz-controls .doc-viz-select { width: 100%; max-width: 100%; min-width: 0; box-sizing: border-box; }
.doc-viz-controls .doc-viz-config-panel { margin-top: 0; width: 100%; min-width: 0; align-self: stretch; box-sizing: border-box; }
.doc-viz-controls .doc-viz-config-panel summary { white-space: normal; line-height: 1.4; }
.viz-config-body { padding: 1rem; display: flex; flex-wrap: wrap; gap: 1rem; align-items: flex-end; }
.viz-config-row { display: flex; align-items: center; gap: 0.5rem; }
.viz-config-row label { margin: 0; font-weight: normal; font-size: 0.9rem; }
.viz-config-row input { width: 5rem; padding: 0.35rem; border: 1px solid #8b7355; border-radius: 4px; }
.viz-config-full { flex-basis: 100%; }
.viz-config-full select { padding: 0.35rem; border: 1px solid #8b7355; border-radius: 4px; min-width: 120px; }
.viz-config-full textarea { padding: 0.5rem; border: 1px solid #8b7355; border-radius: 4px; font-family: inherit; font-size: 0.9rem; }
.viz-apply-btn { padding: 0.5rem 1rem; border: 1px solid #8b7355; border-radius: 4px; background: #8b7355; color: #fff; font-size: 0.9rem; cursor: pointer; margin-top: 0.5rem; }
.viz-apply-btn:hover { background: #7a6349; }
.viz-panels { margin-top: 1rem; }
.viz-panel { display: none; }
.viz-panel.active { display: block; }
.places-map-open-btn { padding: 0.75rem 1.5rem; background: #8b0000; color: #f5f0e6; border: 1px solid #6b0000; border-radius: 4px; font-size: 1rem; font-family: inherit; cursor: pointer; }
.places-map-open-btn:hover { background: #6b0000; }
.viz-section { margin-bottom: 2rem; }
.viz-section:last-of-type { margin-bottom: 0; }
.viz-intro { font-size: 0.9rem; color: #6b7280; margin-bottom: 0.75rem; }
.voyant-iframe-wrap { overflow-x: auto; overflow-y: hidden; margin-top: 0.5rem; border-radius: 4px; border: 1px solid #8b7355; -webkit-overflow-scrolling: touch; }
.voyant-iframe-wrap iframe { display: block; width: 100%; min-width: 1100px; height: 70vh; min-height: 500px; border: none; border-radius: 4px; }
.wordcloud-dual { display: flex; flex-direction: column; gap: 1.5rem; }
.wordcloud-single { background: #fff; border: 1px solid #8b7355; border-radius: 4px; padding: 1rem; }
.wordcloud-single.hidden { display: none; }
.wordcloud-label { font-weight: 600; color: #4a5568; margin-bottom: 0.5rem; font-size: 0.95rem; }
.wordcloud-canvas-wrap { min-height: 300px; display: flex; align-items: center; justify-content: center; }
.wordcloud-canvas-wrap canvas { max-width: 100%; }
.heatmap-legend { display: flex; align-items: center; gap: 0.5rem; margin-bottom: 0.75rem; font-size: 0.8rem; color: #4a5568; }
.heatmap-legend-bar { width: 120px; height: 12px; border-radius: 2px; background: linear-gradient(to right, #f0fdfa 0%, #99f6e4 20%, #2dd4bf 40%, #0d9488 60%, #0f766e 80%, #134e4a 100%); border: 1px solid rgba(139,115,85,0.3); }
.heatmap-legend-label { font-family: 'JetBrains Mono', monospace; }
.heatmap-table { border-collapse: collapse; font-size: 0.85rem; margin: 1rem 0; }
.heatmap-table th, .heatmap-table td { border: 1px solid rgba(139,115,85,0.4); padding: 0.4rem 0.65rem; text-align: center; }
.heatmap-table th { background: #e8e4dc; font-weight: 600; color: #4a5568; }
.heatmap-table td { background: #fffef9; font-weight: 500; }
.heatmap-table td.cell-high { background: #0f766e !important; color: #f0fdfa; }
.heatmap-table td.cell-mid { background: #2dd4bf !important; color: #134e4a; }
.heatmap-table td.cell-low { background: #99f6e4 !important; color: #134e4a; }
.heatmap-table td.cell-none { background: #fffef9 !important; color: #9ca3af; }
.heatmap-cell { min-width: 2.5rem; }
.heatmap-table .term-col { min-width: 8rem; text-align: left; white-space: nowrap; }
.heatmap-table .fram-col { min-width: 11rem; text-align: center; white-space: normal; }
.flow-matrix { width: 100%; border-collapse: collapse; background: #fff; border-radius: 4px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.08); border: 1px solid #8b7355; margin: 1rem 0; }
.flow-matrix th, .flow-matrix td { padding: 0.5rem 0.75rem; text-align: center; border: 1px solid #e8e4dc; font-size: 0.85rem; }
.flow-matrix th { background: #2d3748; color: #e8e4dc; font-weight: 600; }
.flow-matrix th.axis-corner { background: #1a202c; }
.flow-matrix th.axis-human { background: #4a5568; text-align: center; font-size: 0.8rem; }
.flow-matrix th.axis-llm { background: #4a5568; text-align: left; padding-left: 0.75rem; font-size: 0.8rem; }
.flow-matrix .row-label { text-align: left; font-weight: 500; color: #4a5568; }
.flow-matrix .cell-match { background: #2d5a27; color: #f0fdfa; }
.flow-matrix .cell-mismatch { background: rgba(139, 0, 0, 0.15); color: #1a0000; }
.flow-matrix .cell-empty { background: #fffef9; color: #9ca3af; }
.confusions-callout { background: #fff; border: 1px solid #8b7355; border-radius: 4px; padding: 1rem 1.25rem; margin-bottom: 1rem; font-size: 0.9rem; }
.confusions-callout h4 { margin: 0 0 0.75rem; font-size: 1rem; color: #8b0000; }
.confusions-callout ul { margin: 0; padding-left: 1.25rem; }
.confusions-callout li { margin-bottom: 0.35rem; }
.confusions-callout .interpret { font-style: italic; color: #6b7280; margin-left: 0.25rem; }
.fingerprint-item { background: #fff; border: 1px solid #8b7355; border-radius: 4px; padding: 0.75rem 1rem; display: flex; align-items: center; gap: 1rem; margin-bottom: 0.75rem; box-shadow: 0 1px 3px rgba(0,0,0,0.06); }
.fingerprint-doc { font-family: 'JetBrains Mono', monospace; font-weight: 500; min-width: 140px; color: #4a5568; }
.fingerprint-bar { flex: 1; display: flex; height: 24px; border-radius: 2px; overflow: hidden; }
.fingerprint-bar span { display: block; transition: flex 0.3s; }
.fingerprint-legend { display: flex; flex-wrap: wrap; gap: 0.75rem 1.5rem; margin-top: 1rem; font-size: 0.8rem; }
.fingerprint-legend span { display: flex; align-items: center; gap: 0.35rem; }
.fingerprint-legend .swatch { width: 0.75rem; height: 0.75rem; border-radius: 2px; }
.sim-matrix { border-collapse: collapse; font-size: 0.8rem; background: #fff; border: 1px solid #8b7355; margin: 1rem 0; }
.sim-matrix th, .sim-matrix td { padding: 0.4rem 0.6rem; border: 1px solid #e8e4dc; text-align: center; min-width: 2.5rem; }
.sim-matrix th { background: #4a5568; color: #e8e4dc; font-weight: 600; }
.sim-matrix .cell-diag { background: #e8e4dc; color: #6b7280; font-weight: 600; }
.sim-matrix .cell-high { background: #0f766e; color: #f0fdfa; }
.sim-matrix .cell-mid { background: #2dd4bf; color: #134e4a; }
.sim-matrix .cell-low { background: #99f6e4; color: #134e4a; }
.framing-section { margin-bottom: 2rem; }
.framing-section h4 { font-size: 1rem; color: #4a5568; margin-bottom: 0.5rem; padding-bottom: 0.25rem; border-bottom: 2px solid; }
.term-bars { display: flex; flex-wrap: wrap; gap: 0.5rem; }
.term-bar { display: flex; align-items: center; gap: 0.5rem; font-size: 0.85rem; }
.term-bar .label { min-width: 100px; }
.term-bar .bar-wrap { width: 120px; height: 18px; background: #e8e4dc; border-radius: 2px; overflow: hidden; }
.term-bar .bar-fill { height: 100%; border-radius: 2px; }
.heatmap-wrap { overflow-x: auto; }
.flow-matrix { border-collapse: collapse; font-size: 0.85rem; background: #fff; border: 1px solid #8b7355; }
.flow-matrix th, .flow-matrix td { padding: 0.4rem 0.6rem; border: 1px solid #e8e4dc; text-align: center; }
.flow-matrix th { background: #4a5568; color: #e8e4dc; font-weight: 600; }
.flow-matrix .row-label { text-align: left; }
.flow-matrix .cell-match { background: #2d5a27; color: #f0fdfa; }
.flow-matrix .cell-mismatch { background: rgba(139,0,0,0.2); color: #1a0000; }
.confusions-callout { background: #fff; border: 1px solid #8b7355; border-radius: 4px; padding: 1rem 1.25rem; margin-bottom: 1.5rem; font-size: 0.9rem; }
.confusions-callout h4 { margin: 0 0 0.75rem; font-size: 1rem; color: #8b0000; }
.confusions-callout ul { margin: 0; padding-left: 1.25rem; }
.confusions-callout li { margin-bottom: 0.35rem; }
.confusions-callout .interpret { font-style: italic; color: #6b7280; margin-left: 0.25rem; }
.fingerprint-item { display: flex; align-items: center; gap: 1rem; margin-bottom: 0.75rem; }
.fingerprint-doc { font-family: 'JetBrains Mono', monospace; min-width: 120px; font-weight: 500; }
.fingerprint-bar { flex: 1; display: flex; height: 22px; border-radius: 2px; overflow: hidden; }
.fingerprint-bar span { display: block; }
.fingerprint-legend { display: flex; flex-wrap: wrap; gap: 0.75rem 1.5rem; margin-top: 1rem; font-size: 0.8rem; }
.fingerprint-legend span { display: flex; align-items: center; gap: 0.35rem; }
.fingerprint-legend .swatch { width: 0.75rem; height: 0.75rem; border-radius: 2px; }
.sim-matrix { border-collapse: collapse; font-size: 0.8rem; background: #fff; border: 1px solid #8b7355; }
.sim-matrix th, .sim-matrix td { padding: 0.35rem 0.5rem; border: 1px solid #e8e4dc; text-align: center; }
.sim-matrix th { background: #4a5568; color: #e8e4dc; }
.sim-matrix .cell-diag { background: #e8e4dc; color: #6b7280; }
.sim-matrix .cell-high { background: #0f766e; color: #f0fdfa; }
.sim-matrix .cell-mid { background: #2dd4bf; color: #134e4a; }
.sim-matrix .cell-low { background: #99f6e4; color: #134e4a; }
.terms-by-framing-section { margin-bottom: 1.5rem; }
.terms-by-framing-section h4 { font-size: 1rem; margin-bottom: 0.5rem; border-bottom: 2px solid; padding-bottom: 0.25rem; }
.term-bar-row { display: flex; align-items: center; gap: 0.5rem; margin-bottom: 0.25rem; font-size: 0.9rem; }
.term-bar-row .label { min-width: 100px; }
.term-bar-row .bar-wrap { width: 100px; height: 16px; background: #e8e4dc; border-radius: 2px; overflow: hidden; }
.term-bar-row .bar-fill { height: 100%; border-radius: 2px; }
.charts-row { display: grid; grid-template-columns: 1fr 1fr; gap: 1.5rem; }
@media (max-width: 800px) { .charts-row { grid-template-columns: 1fr; } }
.chart-wrap { position: relative; height: 280px; margin: 1rem 0; }
.chart-wrap canvas { max-width: 100%; }
.viz-how-calculated, .viz-how-to-read { margin-top: 1rem; border: 1px solid rgba(139,115,85,0.4); border-radius: 4px; background: #f8f6f2; }
.viz-how-calculated summary, .viz-how-to-read summary { padding: 0.5rem 1rem; cursor: pointer; font-weight: 500; color: #4a5568; }
.viz-how-calculated .viz-calculation-desc, .viz-how-to-read .viz-read-desc { padding: 1rem; font-size: 0.9rem; line-height: 1.5; color: #4a5568; }
.viz-read-body { margin: 0; }
.viz-calc-simple { margin: 0 0 0.75rem 0; }
.viz-calc-equations { margin: 0 0 0.75rem 0; padding: 0.75rem; background: #fff; border: 1px solid rgba(139,115,85,0.3); border-radius: 4px; overflow-x: auto; }
.viz-calc-equations math { font-size: 1rem; }
.viz-calc-technical { margin: 0; font-size: 0.85rem; color: #6b7280; }
.feedback-form { display: flex; flex-direction: column; gap: 0.75rem; max-width: 500px; }
.feedback-input, .feedback-textarea { padding: 0.5rem; border: 1px solid #8b7355; border-radius: 4px; font-family: inherit; font-size: 0.9rem; }
.feedback-textarea { resize: vertical; min-height: 80px; }
.feedback-submit { padding: 0.5rem 1rem; background: #8b0000; color: #f5f0e6; border: none; border-radius: 4px; cursor: pointer; font-family: inherit; font-size: 0.9rem; align-self: flex-start; }
.feedback-submit:hover { background: #6b0000; }
.hidden-stats-data { display: none; }
/* HIDDEN: AGREEMENT/ACCURACY - To unhide: remove .agreement-hidden class from the agreement viz section and add options to viz-select */
.agreement-hidden { display: none !important; }
</style>
</head>
"""
        + body_open
    )


def _master_header(
    *,
    link_href: Optional[str] = None,
    link_i18n_key: Optional[str] = None,
    guide_href: Optional[str] = None,
    guide_i18n_key: Optional[str] = None,
) -> str:
    """Top bar: optional links (e.g. full lab link from standalone viz page). Site guide lives on the Introduction tab."""
    links: List[str] = []
    if guide_href and guide_i18n_key:
        links.append(
            f'<a class="master-header-link" href="{html_module.escape(guide_href, quote=True)}">'
            f'<span data-i18n="{html_module.escape(guide_i18n_key)}"></span></a>'
        )
    if link_href and link_i18n_key:
        links.append(
            f'<a class="master-header-link" href="{html_module.escape(link_href, quote=True)}">'
            f'<span data-i18n="{html_module.escape(link_i18n_key)}"></span></a>'
        )
    extra = f'<span class="master-header-links">{"".join(links)}</span>' if links else ""
    return (
        '<div class="master-header">'
        '<div class="master-header-brand">'
        '<h1 data-i18n="site_title">KGB and the Ukrainian Diaspora</h1>'
        '<span class="master-header-badge" data-i18n="declassified">Declassified</span>'
        '</div>'
        + extra
        + '<div class="lang-toggle">'
        '<button type="button" class="lang-btn active" data-lang="en" title="English" aria-label="English">\U0001f1e8\U0001f1e6</button>'
        '<button type="button" class="lang-btn" data-lang="uk" title="Ukrainian" aria-label="Ukrainian">\U0001f1fa\U0001f1e6</button>'
        '</div>'
        '</div>'
    )


# Canonical place name -> historical/Soviet-era name for popup notes
_PLACES_HISTORICAL: Dict[str, str] = {
    "Kyiv": "Kiev (pre-1991)",
    "Mariupol": "Zhdanov",
    "Kropyvnytskyi": "Kirovohrad",
    "Luhansk": "Voroshylovhrad",
    "Dnipro": "Dnipropetrovsk",
    "Donetsk": "Stalino",
}


def _places_map_data_dir(config: Dict[str, Any]) -> Path:
    """Directory containing places_geocoded.json (and places_extracted.json).

    GitHub Pages builds set output.dir to docs/; pipeline artifacts stay in data/output/.
    Prefer configured dir when the file exists there, otherwise fall back to data/output,
    then docs/fixtures/ (committed snapshot for CI and reproducible Pages builds).
    """
    configured = Path(config.get("output", {}).get("dir", "data/output"))
    primary = _REPORT_ROOT / configured
    if (primary / "places_geocoded.json").exists():
        return primary
    fallback = _REPORT_ROOT / "data" / "output"
    if (fallback / "places_geocoded.json").exists():
        return fallback
    fixtures = _REPORT_ROOT / "docs" / "fixtures"
    if (fixtures / "places_geocoded.json").exists():
        return fixtures
    return primary


def _load_secondary_comparison_by_doc(config: Dict[str, Any]) -> Optional[Dict[str, Dict[str, Any]]]:
    """Optional second comparison payload (e.g. Experiment B) for dual Research Lab viz."""
    report_cfg = config.get("report") or {}
    rel = (report_cfg.get("secondary_comparison_json") or "").strip()
    if not rel:
        return None
    path = Path(rel)
    if not path.is_absolute():
        path = _REPORT_ROOT / path
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    cbd = raw.get("comparison_by_doc") or {}
    if not isinstance(cbd, dict) or not cbd:
        return None
    return normalize_comparison_by_doc(cbd)


def _load_experiment_b_agent_assessments(config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Optional Experiment B assessor segments file (same source as preliminary_results.html).

    Keys are document IDs; values are lists of segment dicts with content_category, framing,
    entry_eng, entry_rus, context, section. Controlled by ``report.experiment_b_agent_assessments_json``.
    """
    report_cfg = config.get("report") or {}
    rel = (report_cfg.get("experiment_b_agent_assessments_json") or "").strip()
    if not rel:
        return None
    path = Path(rel)
    if not path.is_absolute():
        path = _REPORT_ROOT / path
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def _experiment_b_agent_only_table_rows_html(
    rows: List[Dict[str, Any]],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
) -> str:
    """Single-axis assessor table: # · category · framing · RU · EN (no GT/model comparison)."""
    sorted_rows = sorted(rows, key=lambda r: r.get("section", 0))
    out: List[str] = []
    for i, r in enumerate(sorted_rows, start=1):
        cc_raw = (r.get("content_category") or "").strip()
        fr_raw = (r.get("framing") or "").strip()
        cc_hex = html_module.escape(_report_category_colour(cc_raw, cat_colours))
        fr_hex = html_module.escape(_report_framing_colour(fr_raw, fram_colours))
        rus_plain = str(r.get("entry_rus") or "")
        eng_plain = str(r.get("entry_eng") or "")
        rus_cell = html_module.escape(rus_plain).replace("\n", "<br />\n")
        eng_cell = html_module.escape(eng_plain).replace("\n", "<br />\n")
        cc_disp = display_content_category_for_ui(cc_raw) or cc_raw
        fr_disp = _normalize_framing_label(fr_raw) or fr_raw
        cc_esc = html_module.escape(cc_disp)
        fr_esc = html_module.escape(fr_disp)
        cc_pill = _comparison_taxonomy_pill_html(
            disp_esc=cc_esc,
            raw=cc_raw,
            hex_col=cc_hex,
            bg_css="rgba(255,255,255,0.85)",
            pill_cls="exp-b-prelim-pill exp-b-prelim-pill-cat",
            framing=False,
        )
        fr_pill = _comparison_taxonomy_pill_html(
            disp_esc=fr_esc,
            raw=fr_raw,
            hex_col=fr_hex,
            bg_css="rgba(255,255,255,0.85)",
            pill_cls="exp-b-prelim-pill exp-b-prelim-pill-fram",
            framing=True,
        )
        out.append(
            "<tr>"
            f'<td class="comparison-row-index-num">{i}</td>'
            f"<td>{cc_pill}</td>"
            f"<td>{fr_pill}</td>"
            f'<td class="comparison-cell-segment-rus">{rus_cell}</td>'
            f'<td class="comparison-cell-segment-eng">{eng_cell}</td>'
            "</tr>"
        )
    return "\n".join(out)


def _load_places_map_data(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Load geocoded places from places_geocoded.json under output dir or data/output."""
    base = _places_map_data_dir(config)
    path = base / "places_geocoded.json"
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        places = data.get("places", [])
        skip = {"the yard of building No"}
        return [
            {"name": p["name"], "count": p["count"], "coords": p["coords"]}
            for p in places
            if p.get("coords") and len(p.get("coords", [])) == 2 and p.get("name") not in skip
        ]
    except Exception:
        return []


def _load_bilingual_alignments_by_doc(config: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    try:
        from align.bilingual import load_bilingual_alignments

        data = load_bilingual_alignments(_bilingual_alignments_path(config))
        return data.get("by_doc") or {}
    except Exception:
        return {}


def _document_texts_by_id(
    documents: Optional[List[Dict[str, Any]]],
) -> Dict[str, Dict[str, str]]:
    out: Dict[str, Dict[str, str]] = {}
    for doc in documents or []:
        doc_id = doc.get("document_id") or doc.get("doc_id") or ""
        if not doc_id:
            continue
        out[doc_id] = {
            "en": doc.get("raw_text_en") or "",
            "ru": doc.get("raw_text") or doc.get("raw_text_rus") or "",
        }
    return out


def _place_segment_nav_fields(
    seg: Dict[str, Any],
    place_name: str,
    doc_texts: Dict[str, Dict[str, str]],
    alignments_by_doc: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Tight mention offsets for places map View (not whole comparison rows or paragraphs)."""
    from places.mention_nav import tight_mention_nav_fields

    doc_id = seg.get("doc_id", "")
    texts = doc_texts.get(doc_id) or {}
    doc_align = (alignments_by_doc or {}).get(doc_id)
    return tight_mention_nav_fields(
        seg,
        place_name or seg.get("place", ""),
        texts.get("en", ""),
        texts.get("ru", ""),
        doc_align=doc_align,
    )


def _load_places_map_data_enriched(
    config: Dict[str, Any],
    comparison_by_doc: Optional[Dict[str, Dict[str, Any]]] = None,
    documents: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Load geocoded places with segments, doc counts, doc names, and historical notes."""
    base_list = _load_places_map_data(config)
    base_dir = _places_map_data_dir(config)
    doc_map_path = _REPORT_ROOT / "config" / "document_map.json"
    doc_names: Dict[str, str] = {}
    if doc_map_path.exists():
        try:
            with open(doc_map_path, encoding="utf-8") as f:
                dm = json.load(f)
            for d in dm.get("documents", []):
                doc_names[d.get("document_id", "")] = _nav_label(d)
        except Exception:
            pass
    place_segments: Dict[str, List[Dict[str, Any]]] = {}
    extracted_path = base_dir / "places_extracted.json"
    if extracted_path.exists():
        try:
            with open(extracted_path, encoding="utf-8") as f:
                ext = json.load(f)
            place_segments = ext.get("place_segments", {})
        except Exception:
            pass
    coords_by_name = {p["name"]: p["coords"] for p in base_list if p.get("coords")}
    if comparison_by_doc and place_segments:
        try:
            geo_mod = _import_geocode_places_module()
            static = getattr(geo_mod, "STATIC_COORDS", {})
            for place_name in place_segments:
                if place_name in coords_by_name:
                    continue
                static_pair = static.get(place_name)
                if static_pair:
                    lat, lon = static_pair
                    coords_by_name[place_name] = [lat, lon]
        except Exception:
            pass
    doc_texts = _document_texts_by_id(documents)
    alignments_by_doc = _load_bilingual_alignments_by_doc(config)
    enriched: List[Dict[str, Any]] = []
    for place_name, coords in coords_by_name.items():
        name = place_name
        segs = place_segments.get(name, [])
        doc_counts: Dict[str, int] = {}
        for s in segs:
            did = s.get("doc_id", "")
            doc_counts[did] = doc_counts.get(did, 0) + 1
        sample_segs = segs[:40]
        historical = _PLACES_HISTORICAL.get(name)
        segment_count = len(segs)
        enriched.append({
            "name": name,
            "count": segment_count,
            "coords": coords,
            "segments": [
                _place_segment_nav_fields(s, name, doc_texts, alignments_by_doc)
                for s in sample_segs
            ],
            "doc_counts": [{"doc_id": did, "display_name": doc_names.get(did, did), "count": c} for did, c in sorted(doc_counts.items(), key=lambda x: -x[1])],
            "historical": historical,
        })
    return enriched


def _filter_places_enriched_for_doc(places: List[Dict[str, Any]], doc_id: str) -> List[Dict[str, Any]]:
    """Keep only places mentioned in segments belonging to doc_id; adjust counts."""
    if not doc_id or not places:
        return []
    out: List[Dict[str, Any]] = []
    for p in places:
        dc_list = p.get("doc_counts") or []
        total_here = sum(int(d.get("count", 0)) for d in dc_list if d.get("doc_id") == doc_id)
        if total_here <= 0:
            continue
        segs_all = p.get("segments") or []
        segs = [s for s in segs_all if s.get("doc_id") == doc_id]
        doc_counts_f = [d for d in dc_list if d.get("doc_id") == doc_id]
        row = dict(p)
        row["count"] = total_here
        row["segments"] = segs[:15]
        row["doc_counts"] = doc_counts_f
        out.append(row)
    return out


def _viz_dom_suffix(doc_id: str) -> str:
    """Stable HTML id fragment for per-document viz (no entities)."""
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", (doc_id or "").strip()).strip("_")
    if not s:
        s = "doc"
    if s[0].isdigit():
        s = "d_" + s
    return s


def _taxonomy_orders_for_viz(
    stats: Dict[str, Any],
    glossary_categories: Optional[List[Dict[str, Any]]],
    glossary_framings: Optional[List[Dict[str, Any]]],
    taxonomy_framings: Optional[List[Dict[str, Any]]],
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], List[str], Set[str]]:
    """Category sort order, framing sort order, and glossary category ids (to exclude from framing axis)."""
    cat_order = sorted(stats["categories"].keys(), key=lambda c: -stats["categories"].get(c, 0))
    cat_ids = {c.get("id", "").strip() for c in (glossary_categories or []) if c.get("id")}
    canonical_fram_ids: List[str] = []
    seen_norm: Set[str] = set()
    for f in (glossary_framings or []):
        fid = (f.get("id") or "").strip()
        if not fid or fid in cat_ids:
            continue
        norm = _normalize_for_group(fid)
        if norm and norm not in seen_norm:
            seen_norm.add(norm)
            canonical_fram_ids.append(norm)
    if canonical_fram_ids:
        fram_order = sorted(
            canonical_fram_ids,
            key=lambda f: -sum(stats["framings"].get(k, 0) for k in stats["framings"] if _normalize_for_group(k) == f),
        )
    else:
        filtered = [f for f in stats["framings"] if f not in cat_ids and _normalize_for_group(f) not in cat_ids]
        if config and _framings_excluded_from_document_ui(config):
            filtered = [f for f in filtered if not _framing_label_excluded_from_report_ui(f, config)]
        if filtered:
            fram_order = sorted(filtered, key=lambda f: -stats["framings"].get(f, 0))
        else:
            src = (glossary_framings or []) or (taxonomy_framings or [])
            fallback_ids = [f.get("id") for f in src if f.get("id") and f.get("id") not in cat_ids]
            seen_f = set()
            deduped: List[str] = []
            for fid in fallback_ids:
                norm = _normalize_for_group(fid or "")
                if norm and norm not in seen_f:
                    seen_f.add(norm)
                    deduped.append(norm)
            fram_order = sorted(
                deduped,
                key=lambda f: -sum(stats["framings"].get(k, 0) for k in stats["framings"] if _normalize_for_group(k) == f or k == f),
            ) if deduped else []
    if config and _framings_excluded_from_document_ui(config):
        fram_order = [f for f in fram_order if not _framing_label_excluded_from_report_ui(f, config)]
    return cat_order, fram_order, cat_ids


def _fram_colours_for_viz_order(fram_order: List[str], fram_colours: Dict[str, str]) -> Dict[str, str]:
    fram_colours_for_viz = dict(fram_colours)
    for f in fram_order:
        if f not in fram_colours_for_viz:
            fram_colours_for_viz[f] = next(
                (fram_colours_for_viz[k] for k in fram_colours_for_viz if _normalize_for_group(k) == f),
                "#8b7355",
            )
    return fram_colours_for_viz


def _places_map_doc_embed_markup(dom_suffix: str, places_html: str) -> str:
    """Per-document viz: avoid giant iframe srcdoc attributes (breaks HTML parsing). Load via JS."""
    esc_body = html_module.escape(places_html)
    return (
        f'<textarea id="places-srcdoc-{dom_suffix}" class="places-srcdoc-store" '
        f'aria-hidden="true" readonly tabindex="-1">{esc_body}</textarea>'
        f'<iframe class="doc-places-map-iframe" title="Places map" '
        f'data-srcdoc-from="places-srcdoc-{dom_suffix}" src="about:blank" '
        f'style="width:100%;height:100%;min-height:500px;border:none;"></iframe>'
    )


def _places_map_lab_embed_markup(places_html: str) -> str:
    """Research Lab viz: same deferred srcdoc pattern as per-document maps (inline srcdoc breaks large maps)."""
    esc_body = html_module.escape(places_html)
    return (
        '<textarea id="places-srcdoc-lab" class="places-srcdoc-store" '
        'aria-hidden="true" readonly tabindex="-1">' + esc_body + "</textarea>"
        '<iframe class="doc-places-map-iframe" title="Places map" '
        'data-srcdoc-from="places-srcdoc-lab" src="about:blank" '
        'style="width:100%;height:100%;min-height:500px;border:none;"></iframe>'
    )


def _build_per_document_viz_section(
    doc_id: str,
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    config: Dict[str, Any],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
    glossary_categories: Optional[List[Dict[str, Any]]],
    glossary_framings: Optional[List[Dict[str, Any]]],
    taxonomy_framings: Optional[List[Dict[str, Any]]],
    *,
    comparison_secondary_by_doc: Optional[Dict[str, Dict[str, Any]]] = None,
    viz_experiment_labels: Optional[Tuple[str, str]] = None,
) -> str:
    """Collapsible HTML block: Research Lab charts filtered to one document."""
    if not doc_id:
        return ""
    suffix = _viz_dom_suffix(doc_id)
    docs_one = [d for d in documents if d.get("document_id") == doc_id]
    comp_one = {doc_id: comparison_by_doc.get(doc_id, {})}
    if not docs_one:
        return ""
    stats = _compute_dataset_stats(comp_one, docs_one)
    cat_order, fram_order, cat_ids = _taxonomy_orders_for_viz(
        stats, glossary_categories, glossary_framings, taxonomy_framings, config,
    )
    viz_config = config.get("report", {}).get("visualizations", {})
    wc_cfg = viz_config.get("word_cloud", {})
    wc_min_len = int(wc_cfg.get("min_word_length", 3) or 3)
    stopwords_eng = set(wc_cfg.get("stopwords_eng", [])) | set(wc_cfg.get("stopwords", []))
    stopwords_rus = set(wc_cfg.get("stopwords_rus", [])) | set(wc_cfg.get("stopwords", []))
    word_data_eng, word_data_rus = _word_frequencies_from_documents(
        docs_one,
        min_len=wc_min_len,
        stopwords_eng=stopwords_eng if stopwords_eng else None,
        stopwords_rus=stopwords_rus if stopwords_rus else None,
    )
    word_cloud_presets = _word_cloud_presets_from_comparison(
        comp_one,
        doc_ids={doc_id},
        min_len=wc_min_len,
        stopwords_eng=stopwords_eng if stopwords_eng else None,
        stopwords_rus=stopwords_rus if stopwords_rus else None,
    )
    agreement_stats = _compute_agreement_stats(comp_one, docs_one, config)
    terms_by_cat, terms_by_fram = _compute_terms_counts_for_viz(comp_one)
    tc_eng_cat, tc_rus_cat, tc_eng_fram, tc_rus_fram = _terms_counts_for_viz_by_language(comp_one)
    vocab_diversity = _compute_vocab_diversity(docs_one)
    segment_length_vs_accuracy = _compute_segment_length_vs_accuracy(comp_one, docs_one)
    mismatch_flow = _compute_mismatch_flow(comp_one, fram_order)
    doc_fingerprint = _compute_document_fingerprint(stats, fram_order)
    terms_by_framing_detailed = _compute_terms_by_framing_detailed(
        comp_one, fram_order, language="both", top_n=30,
    )
    terms_by_framing_detailed_en = _compute_terms_by_framing_detailed(
        comp_one, fram_order, language="en", top_n=30,
    )
    terms_by_framing_detailed_ru = _compute_terms_by_framing_detailed(
        comp_one, fram_order, language="ru", top_n=30,
    )
    term_framing_heatmap = _compute_term_framing_heatmap(comp_one, fram_order, top_n_terms=30)
    term_framing_heatmap_en = _compute_term_framing_heatmap(
        comp_one, fram_order, top_n_terms=30, language="en",
    )
    term_framing_heatmap_ru = _compute_term_framing_heatmap(
        comp_one, fram_order, top_n_terms=30, language="ru",
    )
    label_variants = _build_viz_label_variants(comp_one, docs_one, config, cat_ids, fram_order)

    fram_colours_for_viz = _fram_colours_for_viz_order(fram_order, fram_colours)

    viz_data: Dict[str, Any] = {
        "wordCloudEng": [[w, c] for w, c in word_data_eng],
        "wordCloudRus": [[w, c] for w, c in word_data_rus],
        "wordCloudPresets": word_cloud_presets,
        "perDoc": [
            {
                "doc_id": pd["doc_id"],
                "display_name": pd["display_name"],
                "categories": pd["categories"],
                "framings": _filter_framing_counts_dict_for_report_ui(pd.get("framings", {}), cat_ids, config),
            }
            for pd in stats["per_doc"]
        ],
        "catColours": cat_colours,
        "framColours": fram_colours_for_viz,
        "categories": stats["categories"],
        "framings": _filter_framing_counts_dict_for_report_ui(dict(stats["framings"]), cat_ids, config),
        "catOrder": cat_order,
        "framOrder": fram_order,
        "termsByCat": terms_by_cat,
        "termsByCatEng": tc_eng_cat,
        "termsByCatRus": tc_rus_cat,
        "termsByFram": _filter_framing_counts_dict_for_report_ui(dict(terms_by_fram), cat_ids, config),
        "termsByFramEng": _filter_framing_counts_dict_for_report_ui(dict(tc_eng_fram), cat_ids, config),
        "termsByFramRus": _filter_framing_counts_dict_for_report_ui(dict(tc_rus_fram), cat_ids, config),
        "vocabDiversity": vocab_diversity,
        "segmentLengthVsAccuracy": segment_length_vs_accuracy,
        "agreementStats": agreement_stats,
        "placesMap": [],
        "mismatchFlow": mismatch_flow,
        "docFingerprint": doc_fingerprint,
        "termsByFramingDetailed": terms_by_framing_detailed,
        "termsByFramingDetailedEn": terms_by_framing_detailed_en,
        "termsByFramingDetailedRu": terms_by_framing_detailed_ru,
        "termFramingHeatmap": term_framing_heatmap,
        "termFramingHeatmapEn": term_framing_heatmap_en,
        "termFramingHeatmapRu": term_framing_heatmap_ru,
        "labelVariants": label_variants,
        "configDefaults": {
            "word_cloud": _word_cloud_config_defaults(wc_cfg),
            "chart_text": {"language": "both"},
            "label_source": "llm",
            "terms_top_n": 10,
            "segment_length": {"scale": 100, "x_tick_step": 0},
        },
    }
    heatmap_html = _heatmap_html(stats, cat_ids=cat_ids, config=config)

    places_html = _build_places_map_html(
        config,
        embedded=True,
        doc_id_filter=doc_id,
        comparison_by_doc=comparison_by_doc,
        documents=documents,
    )
    places_fallback = '<p style="padding:2rem;color:#6b7280;">No places data for this document.</p>'
    lab_a, lab_b = viz_experiment_labels if viz_experiment_labels else _DEFAULT_VIZ_EXPERIMENT_LABELS

    if comparison_secondary_by_doc:
        places_key_primary = f"{suffix}_v0"
        comp_one_b: Dict[str, Dict[str, Any]] = {doc_id: comparison_secondary_by_doc.get(doc_id, {})}
        stats_b = _compute_dataset_stats(comp_one_b, docs_one)
        cat_order_b, fram_order_b, cat_ids_b = _taxonomy_orders_for_viz(
            stats_b, glossary_categories, glossary_framings, taxonomy_framings, config,
        )
        agreement_stats_b = _compute_agreement_stats(comp_one_b, docs_one, config)
        terms_by_cat_b, terms_by_fram_b = _compute_terms_counts_for_viz(comp_one_b)
        tc_eng_cat_b, tc_rus_cat_b, tc_eng_fram_b, tc_rus_fram_b = _terms_counts_for_viz_by_language(comp_one_b)
        vocab_diversity_b = _compute_vocab_diversity(docs_one)
        segment_length_vs_accuracy_b = _compute_segment_length_vs_accuracy(comp_one_b, docs_one)
        mismatch_flow_b = _compute_mismatch_flow(comp_one_b, fram_order_b)
        doc_fingerprint_b = _compute_document_fingerprint(stats_b, fram_order_b)
        terms_by_framing_detailed_b = _compute_terms_by_framing_detailed(
            comp_one_b, fram_order_b, language="both", top_n=30,
        )
        terms_by_framing_detailed_en_b = _compute_terms_by_framing_detailed(
            comp_one_b, fram_order_b, language="en", top_n=30,
        )
        terms_by_framing_detailed_ru_b = _compute_terms_by_framing_detailed(
            comp_one_b, fram_order_b, language="ru", top_n=30,
        )
        term_framing_heatmap_b = _compute_term_framing_heatmap(comp_one_b, fram_order_b, top_n_terms=30)
        term_framing_heatmap_en_b = _compute_term_framing_heatmap(
            comp_one_b, fram_order_b, top_n_terms=30, language="en",
        )
        term_framing_heatmap_ru_b = _compute_term_framing_heatmap(
            comp_one_b, fram_order_b, top_n_terms=30, language="ru",
        )
        label_variants_b = _build_viz_label_variants(
            comp_one_b, docs_one, config, cat_ids_b, fram_order_b,
        )
        fram_colours_for_viz_b = _fram_colours_for_viz_order(fram_order_b, fram_colours)
        word_cloud_presets_b = _word_cloud_presets_from_comparison(
            comp_one_b,
            doc_ids={doc_id},
            min_len=wc_min_len,
            stopwords_eng=stopwords_eng if stopwords_eng else None,
            stopwords_rus=stopwords_rus if stopwords_rus else None,
        )
        viz_data_b: Dict[str, Any] = {
            "wordCloudEng": [[w, c] for w, c in word_data_eng],
            "wordCloudRus": [[w, c] for w, c in word_data_rus],
            "wordCloudPresets": word_cloud_presets_b,
            "perDoc": [
                {
                    "doc_id": pd["doc_id"],
                    "display_name": pd["display_name"],
                    "categories": pd["categories"],
                    "framings": _filter_framing_counts_dict_for_report_ui(pd.get("framings", {}), cat_ids_b, config),
                }
                for pd in stats_b["per_doc"]
            ],
            "catColours": cat_colours,
            "framColours": fram_colours_for_viz_b,
            "categories": stats_b["categories"],
            "framings": _filter_framing_counts_dict_for_report_ui(dict(stats_b["framings"]), cat_ids_b, config),
            "catOrder": cat_order_b,
            "framOrder": fram_order_b,
            "termsByCat": terms_by_cat_b,
            "termsByCatEng": tc_eng_cat_b,
            "termsByCatRus": tc_rus_cat_b,
            "termsByFram": _filter_framing_counts_dict_for_report_ui(dict(terms_by_fram_b), cat_ids_b, config),
            "termsByFramEng": _filter_framing_counts_dict_for_report_ui(dict(tc_eng_fram_b), cat_ids_b, config),
            "termsByFramRus": _filter_framing_counts_dict_for_report_ui(dict(tc_rus_fram_b), cat_ids_b, config),
            "vocabDiversity": vocab_diversity_b,
            "segmentLengthVsAccuracy": segment_length_vs_accuracy_b,
            "agreementStats": agreement_stats_b,
            "placesMap": [],
            "mismatchFlow": mismatch_flow_b,
            "docFingerprint": doc_fingerprint_b,
            "termsByFramingDetailed": terms_by_framing_detailed_b,
            "termsByFramingDetailedEn": terms_by_framing_detailed_en_b,
            "termsByFramingDetailedRu": terms_by_framing_detailed_ru_b,
            "termFramingHeatmap": term_framing_heatmap_b,
            "termFramingHeatmapEn": term_framing_heatmap_en_b,
            "termFramingHeatmapRu": term_framing_heatmap_ru_b,
            "labelVariants": label_variants_b,
            "configDefaults": {
                "word_cloud": _word_cloud_config_defaults(wc_cfg),
                "chart_text": {"language": "both"},
                "label_source": "llm",
                "terms_top_n": 10,
                "segment_length": {"scale": 100, "x_tick_step": 0},
            },
        }
        heatmap_html_b = _heatmap_html(stats_b, cat_ids=cat_ids_b, config=config)
        if places_html:
            places_map_srcdoc = _places_map_doc_embed_markup(places_key_primary, places_html)
            places_map_srcdoc_b = _places_map_doc_embed_markup(f"{suffix}_v1", places_html)
        else:
            places_map_srcdoc = places_fallback
            places_map_srcdoc_b = places_fallback
        viz_bundle = {
            "vizMultiMode": True,
            "vizExperiments": [
                {"label": lab_a, "heatmapHtml": heatmap_html, "payload": viz_data, "placesEmbedHtml": places_map_srcdoc},
                {"label": lab_b, "heatmapHtml": heatmap_html_b, "payload": viz_data_b, "placesEmbedHtml": places_map_srcdoc_b},
            ],
        }
        viz_json = json.dumps(viz_bundle, ensure_ascii=False)
        return _per_document_viz_section(
            suffix,
            viz_json,
            heatmap_html,
            places_map_srcdoc,
            report_doc_id=doc_id,
            viz_dual_experiment=True,
            experiment_label_a=lab_a,
            experiment_label_b=lab_b,
        )

    viz_json = json.dumps(viz_data, ensure_ascii=False)
    if places_html:
        places_map_srcdoc = _places_map_doc_embed_markup(suffix, places_html)
    else:
        places_map_srcdoc = places_fallback

    return _per_document_viz_section(
        suffix, viz_json, heatmap_html, places_map_srcdoc, report_doc_id=doc_id,
    )


def _build_places_map_html(
    config: Dict[str, Any],
    embedded: bool = False,
    doc_id_filter: Optional[str] = None,
    comparison_by_doc: Optional[Dict[str, Dict[str, Any]]] = None,
    documents: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Build places map HTML. If embedded=True, View links use parent.location.hash for same-doc navigation."""
    places = _load_places_map_data_enriched(
        config, comparison_by_doc=comparison_by_doc, documents=documents,
    )
    if doc_id_filter:
        places = _filter_places_enriched_for_doc(places, doc_id_filter)
    if not places:
        return ""
    report_name = config.get("output", {}).get("report_html", "manual_analysis_report.html")
    places_js = json.dumps([
        {
            "name": p["name"],
            "count": p["count"],
            "coords": p["coords"],
            "segments": p.get("segments", []),
            "doc_counts": p.get("doc_counts", []),
            "historical": p.get("historical"),
            "report": report_name,
        }
        for p in places
    ], ensure_ascii=False)
    use_embedded = "true" if embedded else "false"
    host_doc_js = json.dumps(doc_id_filter) if doc_id_filter else "null"
    html = f'''<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>Places Map | Vozmezdie</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin=""/>
  <link href="https://fonts.googleapis.com/css2?family=Cormorant:ital,wght@0,400;0,500;0,600;0,700;1,400&family=Crimson+Text:ital,wght@0,400;0,600;1,400&family=JetBrains+Mono:wght@400;500&family=Stardos+Stencil:wght@400;700&display=swap" rel="stylesheet"/>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; font-family: 'Crimson Text', Georgia, serif; background: #f5f0e6; color: #4a5568; }}
    .demo-header {{ padding: 1rem 1.5rem; background: #2d3748; color: #e8e4dc; border-bottom: 1px solid rgba(139,0,0,0.3); }}
    .demo-header h1 {{ margin: 0; font-size: 1.5rem; font-weight: 600; }}
    .demo-header p {{ margin: 0.5rem 0 0; font-size: 0.9rem; opacity: 0.9; }}
    .demo-header .demo-header-tagline {{ margin: 0.35rem 0 0; font-size: 0.82rem; opacity: 0.85; font-style: italic; }}
    #map {{ height: calc(100vh - 100px); min-height: 400px; }}
    /* Mute the full-colour OpenStreetMap tiles to the site's archival palette so the red markers stand out. */
    .leaflet-tile-pane {{ filter: grayscale(0.6) sepia(0.18) brightness(1.03) contrast(0.95); }}
    .places-map-popup.leaflet-popup {{ margin-bottom: 14px; }}
    .places-map-popup .leaflet-popup-content-wrapper {{
      width: 440px !important;
      max-width: min(440px, calc(100vw - 28px)) !important;
    }}
    .places-map-popup .leaflet-popup-content {{
      margin: 0;
      width: 440px;
      max-width: min(440px, calc(100vw - 28px));
      font-family: 'Crimson Text', Georgia, serif;
      font-size: 0.9rem;
      line-height: 1.35;
      overflow: visible;
    }}
    .places-popup-inner {{ display: flex; flex-direction: column; max-width: 100%; }}
    .places-popup-header {{
      flex: 0 0 auto;
      padding: 0.55rem 0.75rem 0.45rem;
      border-bottom: 1px solid #e8e4dc;
    }}
    .places-popup-header strong {{ color: #8b0000; }}
    .places-popup-scroll {{
      flex: 1 1 auto;
      max-height: min(340px, 58vh);
      overflow-x: hidden;
      overflow-y: scroll;
      padding: 0.45rem 0.75rem 0.6rem;
      scrollbar-gutter: stable;
      -webkit-overflow-scrolling: touch;
    }}
    .places-popup-scroll details {{ margin-top: 0.5rem; }}
    .places-popup-scroll details:first-child {{ margin-top: 0.15rem; }}
    .places-popup-scroll details summary {{ cursor: pointer; font-weight: 600; color: #4a5568; }}
    .places-popup-scroll ul {{ margin: 0.25rem 0 0 1rem; padding: 0; }}
    .places-popup-scroll li {{ margin-bottom: 0.25rem; word-break: break-word; }}
    .places-popup-scroll .popup-historical {{
      font-style: italic; color: #6b7280; margin: 0.5rem 0 0; font-size: 0.85rem; word-break: break-word;
    }}
    .places-popup-scroll .popup-doc-link,
    .places-popup-scroll .popup-doc-view-btn {{
      color: #8b0000; text-decoration: none; font-weight: 600; white-space: nowrap;
      font-family: inherit; font-size: inherit;
    }}
    .places-popup-scroll .popup-doc-link:hover,
    .places-popup-scroll .popup-doc-view-btn:hover {{ text-decoration: underline; }}
    .places-popup-scroll .popup-doc-view-btn {{
      background: none; border: none; padding: 0; cursor: pointer;
    }}
    .places-popup-scroll .popup-segments-table {{
      width: 100%; border-collapse: collapse; margin-top: 0.25rem; font-size: 0.85rem;
      table-layout: fixed;
    }}
    .places-popup-scroll .popup-segments-table th {{
      text-align: left; padding: 0.2rem 0.35rem; border-bottom: 1px solid #c4b5a0; color: #4a5568;
    }}
    .places-popup-scroll .popup-segments-table td {{
      padding: 0.25rem 0.35rem; border-bottom: 1px solid #e8e4dc; vertical-align: top;
      word-break: break-word; overflow-wrap: anywhere;
    }}
    .places-popup-scroll .popup-segments-table .col-segment {{ width: 50%; }}
    .places-popup-scroll .popup-segments-table .col-doc {{ width: 34%; }}
    .places-popup-scroll .popup-segments-table .col-action {{ width: 16%; text-align: right; white-space: nowrap; }}
    .places-popup-scroll .popup-segments-table .segment-text {{
      display: block; max-height: 4.5em; overflow: hidden; text-overflow: ellipsis;
    }}
    .eye-marker {{ background: transparent; border: none; }}
  </style>
</head>
<body>
  <div class="demo-header">
    <h1>Places Map</h1>
    <p class="demo-header-tagline">The eyes of the KGB are upon you.</p>
  </div>
  <div id="map"></div>

  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
  <script>
    (function() {{
      var places = {places_js};
      var reportFile = places[0] && places[0].report ? places[0].report : 'manual_analysis_report.html';
      var useEmbedded = {use_embedded};
      var hostDocId = {host_doc_js};
      function esc(s) {{ return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }}
      function placesMapLabHost() {{
        var cur = window;
        for (var depth = 0; depth < 10; depth++) {{
          try {{
            if (cur.placesMapNavigateToSegment && typeof cur.placesMapNavigateToSegment === 'function') return cur;
          }} catch (e) {{}}
          if (!cur.parent || cur.parent === cur) break;
          cur = cur.parent;
        }}
        try {{
          if (window.top && window.top !== window && window.top.placesMapNavigateToSegment) return window.top;
        }} catch (e2) {{}}
        return (window.parent && window.parent !== window) ? window.parent : null;
      }}
      function placesMapSendNavigate(docId, rowIdx, eng, rus, navExtra) {{
        navExtra = navExtra || {{}};
        try {{ if (typeof map !== 'undefined' && map && map.closePopup) map.closePopup(); }} catch (e) {{}}
        var navDocId = (hostDocId && useEmbedded) ? hostDocId : docId;
        if (!navDocId) return;
        var host = placesMapLabHost();
        if (host && typeof host.placesMapNavigateToSegment === 'function') {{
          host.placesMapNavigateToSegment(navDocId, rowIdx, eng, rus, hostDocId, navExtra);
          return;
        }}
        if (useEmbedded && navDocId && rowIdx >= 0 && host) {{
          try {{ host.location.hash = '#tab-' + navDocId + '-row-' + rowIdx; }} catch (e3) {{}}
          return;
        }}
        try {{
          var target = host || window.parent;
          if (target && target !== window) {{
            target.postMessage({{
              type: 'places-map-navigate',
              docId: navDocId,
              rowIndex: rowIdx,
              entryEng: eng || '',
              entryRus: rus || '',
              hostDocId: hostDocId || '',
              offsetEng: navExtra.offsetEng,
              lengthEng: navExtra.lengthEng,
              offsetRus: navExtra.offsetRus,
              lengthRus: navExtra.lengthRus,
              place: navExtra.place || ''
            }}, '*');
          }}
        }} catch (e4) {{}}
      }}
      function placesMapViewClick(anchor) {{
        if (!anchor) return false;
        var docId = anchor.getAttribute('data-doc-id') || '';
        var rowIdx = parseInt(anchor.getAttribute('data-row-index'), 10);
        if (isNaN(rowIdx)) rowIdx = -1;
        var eng = anchor.getAttribute('data-entry-eng') || '';
        var rus = anchor.getAttribute('data-entry-rus') || '';
        var navExtra = {{}};
        var oEng = parseInt(anchor.getAttribute('data-offset-eng'), 10);
        var lEng = parseInt(anchor.getAttribute('data-length-eng'), 10);
        var oRus = parseInt(anchor.getAttribute('data-offset-rus'), 10);
        var lRus = parseInt(anchor.getAttribute('data-length-rus'), 10);
        if (!isNaN(oEng) && oEng >= 0) {{ navExtra.offsetEng = oEng; navExtra.lengthEng = isNaN(lEng) ? 0 : lEng; }}
        if (!isNaN(oRus) && oRus >= 0) {{ navExtra.offsetRus = oRus; navExtra.lengthRus = isNaN(lRus) ? 0 : lRus; }}
        var placeName = anchor.getAttribute('data-place') || '';
        if (placeName) navExtra.place = placeName;
        placesMapSendNavigate(docId, rowIdx, eng, rus, navExtra);
        return false;
      }}
      function placesMapBindPopupViewButtons(popupEl) {{
        if (!popupEl) return;
        popupEl.querySelectorAll('.popup-doc-view-btn, .popup-doc-link').forEach(function(btn) {{
          if (btn.getAttribute('data-places-view-bound') === '1') return;
          btn.setAttribute('data-places-view-bound', '1');
          btn.addEventListener('click', function(ev) {{
            ev.preventDefault();
            placesMapViewClick(btn);
          }});
        }});
      }}
      window.placesMapViewClick = placesMapViewClick;
      var PLACES_POPUP_WIDTH = 440;
      function popupHtml(p) {{
        var h = '<div class="places-popup-inner">';
        h += '<div class="places-popup-header"><strong>' + esc(p.name) + '</strong><br/>' + p.count + ' segment(s)</div>';
        h += '<div class="places-popup-scroll">';
        if (p.segments && p.segments.length > 0) {{
          h += '<details><summary>Segments mentioning this place</summary>';
          h += '<table class="popup-segments-table"><thead><tr>'
            + '<th class="col-segment">Segment</th><th class="col-doc">Document</th><th class="col-action"></th>'
            + '</tr></thead><tbody>';
          p.segments.forEach(function(s) {{
            var eng = esc(s.eng), rus = esc(s.rus), docId = s.doc_id || '', rowIdx = s.row_index;
            var preview = esc((s.preview || '').trim());
            var text = preview;
            if (!text) {{
              if (eng && rus) text = eng + ' · ' + rus;
              else text = eng || rus;
            }}
            var docName = (p.doc_counts || []).find(function(d) {{ return d.doc_id === docId; }});
            docName = docName ? esc(docName.display_name) : esc(docId);
            var link = '';
            var offEng = (typeof s.offset_eng === 'number' && s.offset_eng >= 0) ? s.offset_eng
              : ((s.lang === 'eng' && s.offset >= 0) ? s.offset : -1);
            var lenEng = (typeof s.length_eng === 'number' && s.length_eng > 0) ? s.length_eng
              : ((s.lang === 'eng' && s.length > 0) ? s.length : 0);
            var offRus = (typeof s.offset_rus === 'number' && s.offset_rus >= 0) ? s.offset_rus
              : ((s.lang === 'rus' && s.offset >= 0) ? s.offset : -1);
            var lenRus = (typeof s.length_rus === 'number' && s.length_rus > 0) ? s.length_rus
              : ((s.lang === 'rus' && s.length > 0) ? s.length : 0);
            var placeAttr = esc(s.place || p.name || '');
            if (docId && (!hostDocId || docId === hostDocId)) {{
              var attrs = ' data-doc-id="' + esc(docId) + '" data-row-index="' + rowIdx
                + '" data-entry-eng="' + esc(s.eng || '') + '" data-entry-rus="' + esc(s.rus || '') + '"'
                + ' data-place="' + placeAttr + '"'
                + ' data-offset-eng="' + offEng + '" data-length-eng="' + lenEng
                + '" data-offset-rus="' + offRus + '" data-length-rus="' + lenRus + '"'
                + ' onclick="return placesMapViewClick(this);"';
              if (useEmbedded) {{
                link = '<button type="button" class="popup-doc-view-btn"' + attrs + '>View</button>';
              }} else {{
                var href = esc(reportFile) + '#tab-' + esc(docId) + '-row-' + rowIdx;
                link = '<a class="popup-doc-link" href="' + href + '" target="_blank" rel="noopener"' + attrs + '>View</a>';
              }}
            }}
            h += '<tr><td class="segment-text col-segment" title="' + text + '">' + text + '</td>'
              + '<td class="col-doc">' + docName + '</td><td class="col-action">' + link + '</td></tr>';
          }});
          h += '</tbody></table></details>';
        }}
        if (p.doc_counts && p.doc_counts.length > 0) {{
          h += '<details><summary>By document</summary><ul>';
          p.doc_counts.forEach(function(d) {{
            h += '<li>' + esc(d.display_name) + ': ' + d.count + '</li>';
          }});
          h += '</ul></details>';
        }}
        if (p.historical) {{
          h += '<p class="popup-historical">Historical: ' + esc(p.historical) + ' (Soviet era)</p>';
        }}
        h += '</div></div>';
        return h;
      }}
      var counts = places.map(function(p) {{ return p.count; }});
      var minCount = Math.min.apply(null, counts);
      var maxCount = Math.max.apply(null, counts);
      function sizeForCount(c) {{ return 12 + Math.sqrt((c - minCount) / (maxCount - minCount || 1)) * 36; }}
      function eyeSvg(size) {{
        var s = Math.round(size);
        return '<svg viewBox="0 0 24 24" width="' + s + '" height="' + s + '" class="eye-marker"><ellipse cx="12" cy="12" rx="10" ry="6" fill="#8b0000" stroke="#4a0000" stroke-width="1"/><ellipse cx="12" cy="12" rx="4" ry="3" fill="#1a0000"/><circle cx="13" cy="11" r="1" fill="rgba(255,255,255,0.4)"/></svg>';
      }}
      var map = L.map('map').setView([48.5, 31.5], 6);
      // OpenStreetMap standard tiles need no API key (CARTO basemaps now require one); attribution is required.
      L.tileLayer('https://tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png', {{ attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors', maxZoom: 19 }}).addTo(map);
      map.on('popupopen', function(ev) {{
        var popupEl = ev.popup && ev.popup.getElement ? ev.popup.getElement() : null;
        placesMapBindPopupViewButtons(popupEl);
      }});
      function spreadMarkerLatLngs(placesList) {{
        var out = placesList.map(function(p) {{ return {{ lat: p.coords[0], lng: p.coords[1] }}; }});
        var buckets = {{}};
        placesList.forEach(function(p, idx) {{
          var key = p.coords[0].toFixed(4) + ',' + p.coords[1].toFixed(4);
          if (!buckets[key]) buckets[key] = [];
          buckets[key].push(idx);
        }});
        Object.keys(buckets).forEach(function(key) {{
          var idxs = buckets[key];
          if (idxs.length <= 1) return;
          var base = placesList[idxs[0]].coords;
          var latRad = base[0] * Math.PI / 180;
          var ring = 0.12 + Math.min(idxs.length * 0.02, 0.15);
          idxs.forEach(function(pi, j) {{
            var angle = (2 * Math.PI * j) / idxs.length;
            out[pi].lat = base[0] + ring * Math.cos(angle);
            out[pi].lng = base[1] + (ring * Math.sin(angle)) / Math.max(Math.cos(latRad), 0.35);
          }});
        }});
        return out;
      }}
      var markerPositions = spreadMarkerLatLngs(places);
      places.forEach(function(p, idx) {{
        var sz = sizeForCount(p.count);
        var icon = L.divIcon({{ html: eyeSvg(sz), className: 'eye-marker', iconSize: [sz, sz], iconAnchor: [sz/2, sz/2] }});
        var pos = markerPositions[idx];
        L.marker([pos.lat, pos.lng], {{ icon: icon }}).addTo(map).bindPopup(popupHtml(p), {{
          className: 'places-map-popup',
          maxWidth: PLACES_POPUP_WIDTH,
          minWidth: PLACES_POPUP_WIDTH,
          autoPan: true,
          keepInView: true
        }});
      }});
    }})();
  </script>
</body>
</html>
'''
    return html


def _write_places_map_html(
    config: Dict[str, Any],
    out_dir: Path,
    comparison_by_doc: Optional[Dict[str, Dict[str, Any]]] = None,
    documents: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Write places_map.html to output dir for opening in new window."""
    if documents is None:
        try:
            from ingest import run as ingest_run

            documents = ingest_run(config, _REPORT_ROOT)
        except Exception:
            documents = []
    html = _build_places_map_html(
        config, embedded=False, comparison_by_doc=comparison_by_doc, documents=documents,
    )
    if html:
        (out_dir / "places_map.html").write_text(html, encoding="utf-8")


def _row_category_and_framing(
    r: Dict[str, Any],
    label_source: str = "llm",
) -> Tuple[Optional[str], str]:
    """Resolved canonical category id and framing label for one aligned row."""
    if label_source == "human":
        cat_raw = r.get("human_category") or r.get("llm_category") or ""
        fram_raw = r.get("human_framing") or r.get("llm_framing") or ""
    else:
        cat_raw = r.get("llm_category") or r.get("human_category") or ""
        fram_raw = r.get("llm_framing") or r.get("human_framing") or ""
    cat_fold = display_content_category_for_ui(cat_raw.strip()) if cat_raw else ""
    cat = canonical_content_category_id(cat_fold) if cat_fold else None
    fram_n = _normalize_framing_label(str(fram_raw)) if fram_raw else ""
    return cat, fram_n


def _compute_dataset_stats(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    *,
    label_source: str = "llm",
) -> Dict[str, Any]:
    """Compute proportional stats for whole dataset and per document."""
    from collections import Counter
    cat_counts: Counter = Counter()
    fram_counts: Counter = Counter()
    heatmap: Counter = Counter()  # (cat, fram) -> count
    total_segments = 0
    per_doc: List[Dict[str, Any]] = []
    for doc in documents:
        doc_id = doc.get("document_id", "")
        comp = comparison_by_doc.get(doc_id, {})
        aligned = comp.get("aligned_rows", [])
        doc_cats: Counter = Counter()
        doc_frams: Counter = Counter()
        for r in aligned:
            cat, fram_n = _row_category_and_framing(r, label_source)
            if cat:
                cat_counts[cat] += 1
                doc_cats[cat] += 1
            if fram_n:
                fram_counts[fram_n] += 1
                doc_frams[fram_n] += 1
            if cat and fram_n:
                heatmap[(cat, fram_n)] += 1
            total_segments += 1
        per_doc.append({
            "doc_id": doc_id,
            "display_name": _nav_label(doc),
            "n_segments": len(aligned),
            "categories": dict(doc_cats),
            "framings": dict(doc_frams),
        })
    heatmap_list = [{"cat": c, "fram": f, "count": n} for (c, f), n in heatmap.items()]
    return {
        "total_segments": total_segments,
        "n_documents": len(documents),
        "categories": dict(cat_counts),
        "framings": dict(fram_counts),
        "heatmap": heatmap_list,
        "per_doc": per_doc,
    }


def _compute_agreement_stats(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute agreement/accuracy stats: confusion matrices, agreement by category/framing, mismatch breakdown.
    Used for HIDDEN agreement/accuracy visualizations."""
    from collections import Counter
    cat_confusion: Counter = Counter()  # (human_cat, llm_cat) -> count
    fram_confusion: Counter = Counter()  # (human_fram, llm_fram) -> count
    agreement_by_cat: Dict[str, Dict[str, int]] = {}  # cat -> {matched: n, total: n}
    agreement_by_fram: Dict[str, Dict[str, int]] = {}  # fram -> {matched: n, total: n}
    mismatch_breakdown = {"both_match": 0, "cat_only_mismatch": 0, "fram_only_mismatch": 0, "both_mismatch": 0}
    for doc in documents:
        doc_id = doc.get("document_id", "")
        comp = comparison_by_doc.get(doc_id, {})
        for r in comp.get("aligned_rows", []):
            human_cat = display_content_category_for_ui(str(r.get("human_category") or ""))
            llm_cat = display_content_category_for_ui(str(r.get("llm_category") or ""))
            human_fram = _normalize_framing_label(str(r.get("human_framing") or ""))
            llm_fram = _normalize_framing_label(str(r.get("llm_framing") or ""))
            cat_match = r.get("category_match", False)
            fram_match = r.get("framing_match", False)
            both_match = r.get("both_match", False)
            if human_cat and llm_cat:
                cat_confusion[(human_cat, llm_cat)] += 1
                agreement_by_cat.setdefault(human_cat, {"matched": 0, "total": 0})
                agreement_by_cat[human_cat]["total"] += 1
                if cat_match:
                    agreement_by_cat[human_cat]["matched"] += 1
            if human_fram and llm_fram:
                fram_confusion[(human_fram, llm_fram)] += 1
                agreement_by_fram.setdefault(human_fram, {"matched": 0, "total": 0})
                agreement_by_fram[human_fram]["total"] += 1
                if fram_match:
                    agreement_by_fram[human_fram]["matched"] += 1
            if both_match:
                mismatch_breakdown["both_match"] += 1
            elif cat_match and not fram_match:
                mismatch_breakdown["fram_only_mismatch"] += 1
            elif fram_match and not cat_match:
                mismatch_breakdown["cat_only_mismatch"] += 1
            else:
                mismatch_breakdown["both_mismatch"] += 1
    fram_confusion_rows = [{"human": h, "llm": l, "count": c} for (h, l), c in fram_confusion.items()]
    agreement_by_fram_out = dict(agreement_by_fram)
    if config and _framings_excluded_from_document_ui(config):
        fram_confusion_rows = [
            row
            for row in fram_confusion_rows
            if not _framing_label_excluded_from_report_ui(row.get("human"), config)
            and not _framing_label_excluded_from_report_ui(row.get("llm"), config)
        ]
        agreement_by_fram_out = {
            k: v
            for k, v in agreement_by_fram.items()
            if not _framing_label_excluded_from_report_ui(k, config)
        }
    return {
        "cat_confusion": [{"human": h, "llm": l, "count": c} for (h, l), c in cat_confusion.items()],
        "fram_confusion": fram_confusion_rows,
        "agreement_by_cat": agreement_by_cat,
        "agreement_by_fram": agreement_by_fram_out,
        "mismatch_breakdown": mismatch_breakdown,
    }


def _compute_terms_counts_for_viz(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    *,
    label_source: str = "llm",
) -> Tuple[Dict[str, int], Dict[str, int]]:
    """Returns (terms_by_cat, terms_by_fram): unique bilingual pair count per category/framing."""
    terms_by_cat, terms_by_fram, _, _, _ = _collect_terms_from_comparison(
        comparison_by_doc, label_source=label_source,
    )
    return {c: len(s) for c, s in terms_by_cat.items()}, {f: len(s) for f, s in terms_by_fram.items()}


def _terms_counts_for_viz_by_language(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    *,
    label_source: str = "llm",
) -> Tuple[Dict[str, int], Dict[str, int], Dict[str, int], Dict[str, int]]:
    """Unique segment strings per EN-only / RU-only slices (grouped by category/framing from label_source)."""
    from collections import defaultdict

    en_cat: Dict[str, Set[str]] = defaultdict(set)
    ru_cat: Dict[str, Set[str]] = defaultdict(set)
    en_fram: Dict[str, Set[str]] = defaultdict(set)
    ru_fram: Dict[str, Set[str]] = defaultdict(set)
    for comp in (comparison_by_doc or {}).values():
        for r in comp.get("aligned_rows", []):
            eng = (r.get("entry_eng") or "").strip()
            rus = (r.get("entry_rus") or "").strip()
            cat, fram = _row_category_and_framing(r, label_source)
            cat = cat or ""
            if eng:
                if cat:
                    en_cat[cat].add(eng)
                if fram:
                    en_fram[fram].add(eng)
            if rus:
                if cat:
                    ru_cat[cat].add(rus)
                if fram:
                    ru_fram[fram].add(rus)
    return (
        {c: len(s) for c, s in en_cat.items()},
        {c: len(s) for c, s in ru_cat.items()},
        {f: len(s) for f, s in en_fram.items()},
        {f: len(s) for f, s in ru_fram.items()},
    )


def _compute_mismatch_flow(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    fram_order: List[str],
) -> List[Dict[str, Any]]:
    """LLM framing x Human framing matrix. Returns list of {llm, human, count}.
    Only includes pairs where both llm and human are in fram_order (taxonomy framings)."""
    from collections import Counter
    fram_set = set(fram_order)
    counts: Counter = Counter()
    for comp in (comparison_by_doc or {}).values():
        for r in comp.get("aligned_rows", []):
            llm = _normalize_for_group(r.get("llm_framing") or "")
            human = _normalize_for_group(r.get("human_framing") or "")
            if llm and human and llm in fram_set and human in fram_set:
                counts[(llm, human)] += 1
    return [{"llm": llm, "human": human, "count": c} for (llm, human), c in counts.items()]


def _compute_document_fingerprint(
    stats: Dict[str, Any],
    fram_order: List[str],
) -> List[Dict[str, Any]]:
    """Per-doc framing mix for fingerprint bars. Returns [{doc_id, display_name, mix: [n1,n2,...]}]."""
    result: List[Dict[str, Any]] = []
    for pd in stats.get("per_doc", []):
        frams = pd.get("framings", {})
        mix = [sum(frams.get(k, 0) for k in frams if _normalize_for_group(k) == f) for f in fram_order]
        result.append({
            "doc_id": pd.get("doc_id", ""),
            "display_name": pd.get("display_name", pd.get("doc_id", "")),
            "mix": mix,
        })
    return result


def _compute_document_similarity(
    stats: Dict[str, Any],
    fram_order: List[str],
) -> Dict[str, Dict[str, float]]:
    """Document similarity matrix by framing profile. doc_id -> doc_id -> similarity 0-1."""
    per_doc = stats.get("per_doc", [])
    if not per_doc or not fram_order:
        return {}
    vectors: Dict[str, List[float]] = {}
    for pd in per_doc:
        doc_id = pd.get("doc_id", "")
        frams = pd.get("framings", {})
        total = sum(sum(frams.get(k, 0) for k in frams if _normalize_for_group(k) == f) for f in fram_order) or 1
        vec = [sum(frams.get(k, 0) for k in frams if _normalize_for_group(k) == f) / total for f in fram_order]
        vectors[doc_id] = vec

    def cosine(a: List[float], b: List[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na = (sum(x * x for x in a)) ** 0.5 or 1
        nb = (sum(y * y for y in b)) ** 0.5 or 1
        return max(0, min(1, dot / (na * nb)))

    out: Dict[str, Dict[str, float]] = {}
    ids = [pd.get("doc_id", "") for pd in per_doc]
    for i, di in enumerate(ids):
        out[di] = {}
        for j, dj in enumerate(ids):
            out[di][dj] = round(cosine(vectors[di], vectors[dj]), 3)
    return out


def _compute_terms_by_framing_detailed(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    fram_order: List[str],
    *,
    language: str = "both",
    label_source: str = "llm",
    top_n: int = 30,
) -> Dict[str, List[Tuple[str, int]]]:
    """Framing -> [(term, count), ...]. ``language``: en | ru | both (preferred phrase for both)."""
    from collections import Counter
    fram_set = set(fram_order)
    fram_terms: Dict[str, Counter] = {}
    lang = (language or "both").strip().lower()
    cap = max(1, int(top_n or 30))
    for comp in (comparison_by_doc or {}).values():
        for r in comp.get("aligned_rows", []):
            _, fram = _row_category_and_framing(r, label_source)
            if not fram or fram not in fram_set:
                continue
            eng = (r.get("entry_eng") or "").strip()
            rus = (r.get("entry_rus") or "").strip()
            if lang == "en":
                term = eng
            elif lang == "ru":
                term = rus
            else:
                term = eng or rus
            if term:
                fram_terms.setdefault(fram, Counter())[term] += 1
    result: Dict[str, List[Tuple[str, int]]] = {}
    for fram in fram_order:
        c = fram_terms.get(fram, Counter())
        result[fram] = c.most_common(cap)
    return result


def _compute_term_framing_heatmap(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    fram_order: List[str],
    top_n_terms: int = 30,
    min_word_len: int = 3,
    *,
    language: str = "both",
    label_source: str = "llm",
) -> Dict[str, Dict[str, int]]:
    """Term -> framing -> count. Token source depends on ``language`` (en | ru | both)."""
    from collections import Counter
    fram_set = set(fram_order)
    term_fram: Counter = Counter()
    sw = _DEFAULT_STOPWORDS_EN | _DEFAULT_STOPWORDS_RU
    lang = (language or "both").strip().lower()

    def tokens_from_row(r: Dict[str, Any]) -> List[str]:
        eng = (r.get("entry_eng") or "").strip()
        rus = (r.get("entry_rus") or "").strip()
        if lang == "en":
            blob = _wordcloud_english_source_text(eng.lower())
        elif lang == "ru":
            blob = rus.lower()
        else:
            blob = ((eng + " " + rus) if (eng and rus) else (eng or rus)).lower()
        out: List[str] = []
        for word in re.findall(r"\b[\w\u0400-\u04ff]+\b", blob):
            wl = word.lower()
            if len(wl) < min_word_len or wl in sw:
                continue
            if lang == "en" and not _wordcloud_token_ok_english(wl):
                continue
            out.append(wl)
        return out

    cap = max(1, int(top_n_terms or 30))
    for comp in (comparison_by_doc or {}).values():
        for r in comp.get("aligned_rows", []):
            _, fram = _row_category_and_framing(r, label_source)
            if fram not in fram_set:
                continue
            for word in tokens_from_row(r):
                term_fram[(word, fram)] += 1
    all_terms = sorted(
        set(t for t, _ in term_fram.keys()),
        key=lambda t: -sum(term_fram.get((t, f), 0) for f in fram_order),
    )[:cap]
    result: Dict[str, Dict[str, int]] = {}
    for term in all_terms:
        result[term] = {f: term_fram.get((term, f), 0) for f in fram_order}
    return result


def _compute_vocab_diversity(
    documents: List[Dict[str, Any]],
    min_len: int = 3,
) -> List[Dict[str, Any]]:
    """Type-token ratio per document (combined + English-only + Russian-only full-document text)."""
    sw_eng = _DEFAULT_STOPWORDS_EN
    sw_rus = _DEFAULT_STOPWORDS_RU
    result: List[Dict[str, Any]] = []
    for doc in documents:
        eng_blob = _wordcloud_english_source_text((doc.get("raw_text_en") or "").lower())
        rus_blob = (doc.get("raw_text") or "").lower()
        tokens_eng = [
            t.lower()
            for t in re.findall(r"\b[\w\u0400-\u04ff]+\b", eng_blob)
            if len(t) >= min_len and t.lower() not in sw_eng and _wordcloud_token_ok_english(t.lower())
        ]
        tokens_rus = [
            t.lower()
            for t in re.findall(r"\b[\w\u0400-\u04ff]+\b", rus_blob)
            if len(t) >= min_len and t.lower() not in sw_rus
        ]
        tokens_combined = tokens_eng + tokens_rus
        types_c = len(set(tokens_combined))
        n_c = len(tokens_combined)
        types_e = len(set(tokens_eng))
        n_e = len(tokens_eng)
        types_r = len(set(tokens_rus))
        n_r = len(tokens_rus)
        result.append({
            "display_name": _nav_label(doc),
            "doc_id": doc.get("document_id", ""),
            "types": types_c,
            "tokens": n_c,
            "ratio": round(types_c / n_c, 4) if n_c else 0,
            "types_eng": types_e,
            "tokens_eng": n_e,
            "ratio_eng": round(types_e / n_e, 4) if n_e else 0,
            "types_rus": types_r,
            "tokens_rus": n_r,
            "ratio_rus": round(types_r / n_r, 4) if n_r else 0,
        })
    return result


def _compute_segment_length_vs_accuracy(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Scatter data: {length, doc_id, both_match, category_match, framing_match, display_name} per segment."""
    points: List[Dict[str, Any]] = []
    doc_by_id = {d.get("document_id", ""): _nav_label(d) for d in documents}
    for doc_id, comp in (comparison_by_doc or {}).items():
        display_name = doc_by_id.get(doc_id, doc_id)
        for r in comp.get("aligned_rows", []):
            eng = (r.get("entry_eng") or "").strip()
            rus = (r.get("entry_rus") or "").strip()
            len_eng = len(eng)
            len_rus = len(rus)
            length = max(len_eng, len_rus) if (eng or rus) else 0
            both_match = r.get("both_match", False)
            category_match = r.get("category_match", False)
            framing_match = r.get("framing_match", False)
            points.append({
                "length": length,
                "length_eng": len_eng,
                "length_rus": len_rus,
                "doc_id": doc_id,
                "display_name": display_name,
                "both_match": both_match,
                "category_match": category_match,
                "framing_match": framing_match,
            })
    return points


def _compute_trends(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    cat_order: List[str],
    fram_order: List[str],
    *,
    label_source: str = "llm",
) -> Dict[str, Any]:
    """Line chart: per-document category/framing counts. Returns {labels, catData, framData}."""
    from collections import Counter
    labels = [_nav_label(d) for d in documents]
    cat_data = {c: [] for c in cat_order}
    fram_data = {f: [] for f in fram_order}
    for doc in documents:
        doc_id = doc.get("document_id", "")
        comp = comparison_by_doc.get(doc_id, {})
        aligned = comp.get("aligned_rows", [])
        doc_cats: Counter = Counter()
        doc_frams: Counter = Counter()
        for r in aligned:
            cat, fram_n = _row_category_and_framing(r, label_source)
            if cat:
                doc_cats[cat] += 1
            if fram_n:
                doc_frams[fram_n] += 1
        for c in cat_order:
            cat_data[c].append(doc_cats.get(c, 0))
        for f in fram_order:
            fram_data[f].append(doc_frams.get(f, 0))
    return {"labels": labels, "catData": cat_data, "framData": fram_data}


# Default stopwords for word cloud (EN and RU)
_DEFAULT_STOPWORDS_EN = frozenset([
    "the", "and", "for", "are", "but", "not", "you", "all", "can", "had", "her", "was", "one", "our", "out", "has", "him", "his", "how", "its", "may", "new", "now", "old", "see", "way", "who", "been", "did", "get", "got", "let", "put", "say", "she", "too", "use", "that", "this", "with", "from", "have", "were", "will", "would", "could", "should", "about", "into", "over", "after", "before", "between", "under", "again", "then", "once", "here", "there", "when", "where", "which", "while", "their", "them", "they", "what", "some", "more", "most", "other", "only", "just", "also", "very", "such", "than", "these", "those",
])
_DEFAULT_STOPWORDS_RU = frozenset([
    "и", "в", "во", "не", "что", "он", "на", "я", "с", "со", "как", "а", "то", "все", "она", "так", "его", "но", "да", "ты", "к", "у", "же", "вы", "за", "бы", "по", "только", "ее", "мне", "было", "вот", "от", "меня", "еще", "нет", "о", "из", "ему", "теперь", "когда", "уже", "вам", "ни", "быть", "был", "него", "до", "вас", "нибудь", "опять", "уж", "вам", "ведь", "там", "потом", "себя", "ничего", "ей", "им", "была", "нас", "над", "вами", "ними", "это", "этого", "этому", "этой", "этом", "этот", "эту", "эти", "этих", "этим", "этими", "какой", "какая", "какое", "какие", "который", "которая", "которое", "которые", "свой", "своя", "свое", "свои", "наш", "наша", "наше", "наши", "ваш", "ваша", "ваше", "ваши", "или", "если", "при", "под", "через", "после", "перед", "между", "без", "для", "до", "из-за", "кроме",
])

# Non-Latin script letter runs stripped from EN cloud sources so Cyrillic (e.g. ценностный) never tokenizes as EN.
_RE_WORDCLOUD_STRIP_NON_LATIN_FOR_EN = re.compile(
    "["
    "\u0400-\u04FF\u0500-\u052F"
    "\u2DE0-\u2DFF\uFE20-\uFE2F"
    "\uA640-\uA69F\u1C80-\u1C88"
    "\u0370-\u03FF\u1F00-\u1FFF"
    "\u0590-\u05FF"
    "\u0600-\u06FF\u0750-\u077F"
    "\u3040-\u30FF\u4E00-\u9FFF"
    "]+"
)


def _wordcloud_english_source_text(raw: str) -> str:
    """Lowercase text with Cyrillic/Greek/Arabic/… runs replaced by spaces before EN tokenization."""
    return _RE_WORDCLOUD_STRIP_NON_LATIN_FOR_EN.sub(" ", (raw or "").lower())


def _wordcloud_token_ok_english(t: str) -> bool:
    """English clouds: Latin-script letters only (excludes Cyrillic homoglyphs, Greek, etc.)."""
    if not t:
        return False
    saw_latin = False
    for ch in t:
        cat = unicodedata.category(ch)
        if cat in ("Nd", "Nl", "No"):
            continue
        if cat.startswith("M"):
            continue
        if ch in "_'-·":
            continue
        if cat == "Pc" and ch == "_":
            continue
        if not cat.startswith("L"):
            return False
        name = unicodedata.name(ch, "")
        if name.startswith("LATIN "):
            saw_latin = True
        else:
            return False
    return saw_latin


def _word_frequencies_from_documents(
    documents: List[Dict[str, Any]],
    min_len: int = 3,
    stopwords_eng: Optional[Set[str]] = None,
    stopwords_rus: Optional[Set[str]] = None,
) -> Tuple[List[Tuple[str, int]], List[Tuple[str, int]]]:
    """Extract word frequencies separately for English and Russian. Returns (eng_list, rus_list)."""
    from collections import Counter
    sw_eng = (stopwords_eng or set()) | _DEFAULT_STOPWORDS_EN
    sw_rus = (stopwords_rus or set()) | _DEFAULT_STOPWORDS_RU
    words_eng: Counter = Counter()
    words_rus: Counter = Counter()
    for doc in documents:
        text_eng = _wordcloud_english_source_text(doc.get("raw_text_en") or "")
        text_rus = (doc.get("raw_text") or "").lower()
        for t in re.findall(r"\b[\w\u0400-\u04ff]+\b", text_eng):
            tl = t.lower()
            if len(tl) >= min_len and tl not in sw_eng and _wordcloud_token_ok_english(tl):
                words_eng[tl] += 1
        for t in re.findall(r"\b[\w\u0400-\u04ff]+\b", text_rus):
            if len(t) >= min_len and t not in sw_rus:
                words_rus[t] += 1
    return words_eng.most_common(150), words_rus.most_common(150)


def _word_cloud_presets_from_comparison(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    *,
    doc_ids: Optional[Set[str]] = None,
    min_len: int = 3,
    stopwords_eng: Optional[Set[str]] = None,
    stopwords_rus: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Word-frequency buckets from aligned comparison rows (human labels for filters)."""
    from collections import Counter, defaultdict

    sw_eng = (stopwords_eng or set()) | _DEFAULT_STOPWORDS_EN
    sw_rus = (stopwords_rus or set()) | _DEFAULT_STOPWORDS_RU

    def feed_text(counter_eng: Counter, counter_rus: Counter, eng_blob: str, rus_blob: str) -> None:
        eb = _wordcloud_english_source_text(eng_blob or "")
        rb = (rus_blob or "").lower()
        for t in re.findall(r"\b[\w\u0400-\u04ff]+\b", eb):
            tl = t.lower()
            if len(tl) >= min_len and tl not in sw_eng and _wordcloud_token_ok_english(tl):
                counter_eng[tl] += 1
        for t in re.findall(r"\b[\w\u0400-\u04ff]+\b", rb):
            if len(t) >= min_len and t not in sw_rus:
                counter_rus[t] += 1

    aligned_eng: Counter = Counter()
    aligned_rus: Counter = Counter()
    by_cat_eng: Dict[str, Counter] = defaultdict(Counter)
    by_cat_rus: Dict[str, Counter] = defaultdict(Counter)
    by_fram_eng: Dict[str, Counter] = defaultdict(Counter)
    by_fram_rus: Dict[str, Counter] = defaultdict(Counter)
    by_cf_eng: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    by_cf_rus: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))

    for doc_id, comp in comparison_by_doc.items():
        if doc_ids is not None and doc_id not in doc_ids:
            continue
        for row in comp.get("aligned_rows") or []:
            eng_blob = (row.get("entry_eng") or "") + " " + (row.get("context") or "")
            rus_blob = row.get("entry_rus") or ""
            hc = (row.get("human_category") or "").strip()
            hf = (row.get("human_framing") or "").strip()
            feed_text(aligned_eng, aligned_rus, eng_blob, rus_blob)
            if hc:
                feed_text(by_cat_eng[hc], by_cat_rus[hc], eng_blob, rus_blob)
            if hf:
                feed_text(by_fram_eng[hf], by_fram_rus[hf], eng_blob, rus_blob)
            if hc and hf:
                feed_text(by_cf_eng[hc][hf], by_cf_rus[hc][hf], eng_blob, rus_blob)

    def pairs(c: Counter) -> List[List[Any]]:
        return [[w, n] for w, n in c.most_common(150)]

    out_by_cat = {
        k: {"eng": pairs(by_cat_eng[k]), "rus": pairs(by_cat_rus[k])}
        for k in set(by_cat_eng.keys()) | set(by_cat_rus.keys())
    }
    out_by_fram = {
        k: {"eng": pairs(by_fram_eng[k]), "rus": pairs(by_fram_rus[k])}
        for k in set(by_fram_eng.keys()) | set(by_fram_rus.keys())
    }
    out_cf: Dict[str, Any] = {}
    for cat, inner in by_cf_eng.items():
        out_cf[cat] = {}
        for fram in inner.keys():
            out_cf[cat][fram] = {
                "eng": pairs(by_cf_eng[cat][fram]),
                "rus": pairs(by_cf_rus[cat][fram]),
            }

    return {
        "alignedSegments": {"eng": pairs(aligned_eng), "rus": pairs(aligned_rus)},
        "byCategory": out_by_cat,
        "byFraming": out_by_fram,
        "byCategoryAndFraming": out_cf,
    }


def _word_cloud_config_defaults(wc_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Merged defaults for embedded viz JSON (single place for keys)."""
    return {
        "max_words": wc_cfg.get("max_words", 80),
        "weight_factor": wc_cfg.get("weight_factor", 15),
        "min_word_length": wc_cfg.get("min_word_length", 3),
        "language": wc_cfg.get("language", "both"),
        "stopwords_extra": "",
        "text_source": wc_cfg.get("text_source", "full_documents"),
        "filter_category": wc_cfg.get("filter_category", "") or "",
        "filter_framing": wc_cfg.get("filter_framing", "") or "",
    }


# Heatmap colour stops: (threshold, hex) from low to high intensity
_HEATMAP_COLOUR_STOPS = [
    (0.0, "#f0fdfa"),   # very light teal
    (0.2, "#99f6e4"),   # light teal
    (0.4, "#2dd4bf"),   # teal
    (0.6, "#0d9488"),   # darker teal
    (0.8, "#0f766e"),   # deep teal
    (1.0, "#134e4a"),   # dark teal
]


def _heatmap_colour(intensity: float) -> str:
    """Interpolate colour from stops based on intensity 0-1."""
    if intensity <= 0:
        return _HEATMAP_COLOUR_STOPS[0][1]
    if intensity >= 1:
        return _HEATMAP_COLOUR_STOPS[-1][1]
    for i, (t, c) in enumerate(_HEATMAP_COLOUR_STOPS[1:], 1):
        if intensity <= t:
            t0, c0 = _HEATMAP_COLOUR_STOPS[i - 1]
            r0, g0, b0 = int(c0[1:3], 16), int(c0[3:5], 16), int(c0[5:7], 16)
            r1, g1, b1 = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
            frac = (intensity - t0) / (t - t0)
            r = int(r0 + (r1 - r0) * frac)
            g = int(g0 + (g1 - g0) * frac)
            b = int(b0 + (b1 - b0) * frac)
            return f"#{r:02x}{g:02x}{b:02x}"
    return _HEATMAP_COLOUR_STOPS[-1][1]


def _heatmap_html(
    stats: Dict[str, Any],
    cat_ids: Optional[Set[str]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """Render category x framing heatmap as HTML table with teal gradient.
    Excludes content categories (e.g. Legal Framework) from framing axis."""
    heatmap = {(h["cat"], h["fram"]): h["count"] for h in stats.get("heatmap", [])}
    cats = sorted(stats.get("categories", {}).keys(), key=lambda c: -stats["categories"].get(c, 0))
    all_frams = sorted(stats.get("framings", {}).keys(), key=lambda f: -stats["framings"].get(f, 0))
    cat_ids = cat_ids or set()
    frams = [f for f in all_frams if f not in cat_ids and _normalize_for_group(f) not in cat_ids]
    if config and _framings_excluded_from_document_ui(config):
        frams = [f for f in frams if not _framing_label_excluded_from_report_ui(f, config)]
    if not cats or not frams:
        return '<p class="viz-intro" data-i18n="no_data">No data available.</p>'
    max_val = max(heatmap.values()) if heatmap else 1
    rows = ['<tr><th></th>' + "".join(f'<th>{html_module.escape(f)}</th>' for f in frams) + '</tr>']
    for cat in cats:
        cells = [f'<th>{html_module.escape(cat)}</th>']
        for fram in frams:
            cnt = heatmap.get((cat, fram), 0)
            intensity = cnt / max_val if max_val else 0
            bg = _heatmap_colour(intensity)
            text_colour = "#134e4a" if intensity < 0.5 else "#f0fdfa"
            cells.append(f'<td class="heatmap-cell" style="background:{bg};color:{text_colour}" title="{html_module.escape(cat)} x {html_module.escape(fram)}: {cnt}">{cnt}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    legend = '<div class="heatmap-legend"><span class="heatmap-legend-label">0</span><div class="heatmap-legend-bar"></div><span class="heatmap-legend-label">' + str(max_val) + '</span></div>'
    return legend + '<table class="heatmap-table"><thead>' + rows[0] + '</thead><tbody>' + "".join(rows[1:]) + '</tbody></table>'


def _taxonomy_reference_section(
    categories: List[Dict[str, Any]],
    framings: List[Dict[str, Any]],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
) -> str:
    """Build HTML for the 'How Categories and Framing Are Qualified' section from reference taxonomy."""
    if not categories and not framings:
        return ""
    parts: List[str] = []
    if categories:
        parts.append('<div class="taxonomy-ref-block" style="margin-bottom: 2rem;">')
        parts.append('<h4 style="color: #4a5568; margin-bottom: 1rem; font-size: 1.1rem;" data-i18n="content_categories">Content Categories</h4>')
        parts.append('<p style="margin-bottom: 1rem; font-size: 0.95rem; color: #4a5568;" data-i18n="content_categories_desc">Specific details describe what the text refers to at surface level: people, places, events, documents, and similar concrete references.</p>')
        for c in categories:
            cid = c.get("id", "")
            label = c.get("label_en", cid)
            desc = scrub_retired_multiword_category_labels(c.get("description", "") or "")
            example_items = [
                scrub_retired_multiword_category_labels(x).strip()
                for x in (c.get("examples_items") or [])
                if str(x).strip()
            ]
            examples = (
                "; ".join(example_items)
                if example_items
                else scrub_retired_multiword_category_labels(c.get("examples", "") or "")
            )
            colour = cat_colours.get(cid, "#8b7355")
            parts.append(
                f'<div class="taxonomy-ref-item" style="margin-bottom: 1rem; padding: 1rem; background: #fffef9; border-radius: 4px; border-left: 4px solid {colour}; border: 1px solid rgba(139,115,85,0.25); border-left: 4px solid {colour};">'
                f'<strong style="color: #2d3748;">{html_module.escape(label)}</strong>'
                f'<p style="margin: 0.5rem 0 0; font-size: 0.9rem; color: #4a5568;">{html_module.escape(desc)}</p>'
            )
            if examples:
                parts.append(f'<p style="margin: 0.35rem 0 0; font-size: 0.85rem; font-style: italic; color: #6b7280;">{html_module.escape(examples)}</p>')
            parts.append("</div>")
        parts.append("</div>")
    if framings:
        parts.append('<div class="taxonomy-ref-block" style="margin-bottom: 2rem;">')
        parts.append('<h4 style="color: #4a5568; margin-bottom: 1rem; font-size: 1.1rem;" data-i18n="framing_categories">Framing and Language Strategy Categories</h4>')
        parts.append('<p style="margin-bottom: 1rem; font-size: 0.95rem; color: #4a5568;" data-i18n="framing_categories_desc">Ideological layers describe how language positions the material: neutral, bureaucratic, ideological, or action-focused.</p>')
        for f in framings:
            fid = f.get("id", "")
            label = f.get("label_en", fid)
            desc = scrub_retired_multiword_category_labels(f.get("description", "") or "")
            examples = scrub_retired_multiword_category_labels(f.get("examples", "") or "")
            colour = fram_colours.get(fid, "#8b7355")
            parts.append(
                f'<div class="taxonomy-ref-item" style="margin-bottom: 1rem; padding: 1rem; background: #fffef9; border-radius: 4px; border-left: 4px solid {colour}; border: 1px solid rgba(139,115,85,0.25); border-left: 4px solid {colour};">'
                f'<strong style="color: #2d3748;">{html_module.escape(label)}</strong>'
                f'<p style="margin: 0.5rem 0 0; font-size: 0.9rem; color: #4a5568;">{html_module.escape(desc)}</p>'
            )
            if examples:
                parts.append(f'<p style="margin: 0.35rem 0 0; font-size: 0.85rem; font-style: italic; color: #6b7280;">{html_module.escape(examples)}</p>')
            parts.append("</div>")
        parts.append("</div>")
    return "\n".join(parts)


def _dev_label_export_tab() -> str:
    """Hidden-by-navigation tab: export notes + JSON download (open via URL `#tab-dev-label-export`)."""
    return """
<div class="tab-content" id="tab-dev-label-export">
<div class="header"><h2 data-i18n="dev_label_export_title">Download label suggestions</h2></div>
<div class="homepage-content">
  <section class="homepage-section">
    <p style="color:#5a5348;line-height:1.55;margin-bottom:1rem;" data-i18n="dev_label_export_intro">Label suggestions you save from comparison rows are kept in this browser. Use the button below to download them as a JSON file.</p>
    <button type="button" class="comparison-export-json btn btn-secondary" id="dev-label-suggestion-download-btn" data-i18n="label_suggestion_download">Download all suggestions (JSON)</button>
  </section>
</div>
</div>"""


def _analytical_framework_collapsible() -> str:
    """Research Lab dropdown: Specific Details / Ideological Layers framework (moved from Introduction)."""
    return """
  <details class="collapsible-section lab-framework-details" id="lab-analytical-framework">
    <summary><span data-i18n="intro_framework_heading">Analytical framework</span></summary>
    <div class="collapsible-body">
      <div class="intro-framework-visual">
        <h4 data-i18n="intro_framework_visual_title">Vozmezdie analytical framework</h4>
        <div class="intro-fw-columns">
          <div class="intro-fw-col">
            <strong data-i18n="intro_fw_specific_label">Specific Details</strong>
            <span class="tech" data-i18n="intro_fw_specific_sub">Content data · categories</span>
          </div>
          <div class="intro-fw-col">
            <strong data-i18n="intro_fw_ideo_label">Ideological Layers</strong>
            <span class="tech" data-i18n="intro_fw_ideo_sub">Language data · framing</span>
          </div>
        </div>
        <hr class="intro-fw-rule" aria-hidden="true"/>
        <p class="intro-seg-band-label" data-i18n="intro_seg_band_label">Segmentation in comparisons</p>
        <div class="intro-segmentation-split" role="group" aria-label="Segmentation modes">
          <div class="intro-seg-card intro-seg-human">
            <span class="intro-seg-title" data-i18n="intro_seg_human_title">Human Segmented</span>
            <p class="intro-seg-desc" data-i18n="intro_seg_human_desc">Slices follow the expert reference: each segment lines up with the same paragraph boundaries the human analysts used.</p>
          </div>
          <div class="intro-seg-connector" aria-hidden="true"><span class="intro-seg-vs" data-i18n="intro_seg_vs">vs</span></div>
          <div class="intro-seg-card intro-seg-ai">
            <span class="intro-seg-title" data-i18n="intro_seg_ai_title">Independent AI Assessment</span>
            <p class="intro-seg-desc" data-i18n="intro_seg_ai_desc">The model draws its own spans first, then assigns labels. Row counts and alignment therefore need not match the human-sliced run.</p>
          </div>
        </div>
      </div>
    </div>
  </details>"""


def _format_reading_list_inline(text: str) -> str:
    """Escape bibliography prose and restore italics plus bare DOI/URL links."""
    text = text.replace("\\.", ".")
    text = re.sub(
        r"\*(.+?)\*",
        lambda m: f"\x00EM\x00{m.group(1)}\x00/EM\x00",
        text,
    )
    escaped = html_module.escape(text)
    escaped = escaped.replace("\x00EM\x00", "<em>").replace("\x00/EM\x00", "</em>")

    def _link(match: re.Match) -> str:
        url = match.group(0)
        return (
            f'<a href="{html_module.escape(url, quote=True)}" '
            f'target="_blank" rel="noopener noreferrer">{html_module.escape(url)}</a>'
        )

    escaped = re.sub(r"https?://[^\s<>\"]+", _link, escaped)
    return escaped


def _reading_list_section_html() -> str:
    """Load Selected Reading List markdown and render HTML for the Introduction tab."""
    candidates = (
        _REPORT_ROOT / "docs" / "Vozmezdie_Selected_Reading_List.md",
        _REPORT_ROOT / "dev" / "Vozmezdie_Selected_Reading_List.md",
    )
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        return ""

    raw = path.read_text(encoding="utf-8")
    lines = [ln.rstrip() for ln in raw.splitlines()]
    subtitle = ""
    sections: List[Tuple[str, List[str]]] = []
    current_title = ""
    current_entries: List[str] = []
    saw_main_title = False

    def _flush() -> None:
        nonlocal current_title, current_entries
        if current_title and current_entries:
            sections.append((current_title, list(current_entries)))
        current_title = ""
        current_entries = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        heading = re.match(r"^#\s+\*\*(.+?)\*\*\s*$", stripped)
        if heading:
            title = heading.group(1).strip()
            if not saw_main_title and title.lower().startswith("selected reading list"):
                saw_main_title = True
                continue
            _flush()
            current_title = title
            continue
        if not current_title and not subtitle and not stripped.startswith("#"):
            subtitle = stripped.replace("\\.", ".")
            continue
        if current_title:
            current_entries.append(stripped)
    _flush()

    if not sections:
        return ""

    parts: List[str] = [
        '<section class="homepage-section intro-reading-list-section">',
        '<h3 data-i18n="intro_reading_list_heading">Selected Reading List</h3>',
    ]
    if subtitle:
        parts.append(
            f'<p class="intro-reading-list-subtitle">{html_module.escape(subtitle)}</p>'
        )
    for title, entries in sections:
        parts.append(f"<h4>{html_module.escape(title)}</h4>")
        parts.append('<ul class="intro-reading-list">')
        for entry in entries:
            parts.append(f"<li>{_format_reading_list_inline(entry)}</li>")
        parts.append("</ul>")
    parts.append("</section>")
    return "\n".join(parts)


def _intro_tab() -> str:
    """Sidebar tab: introduction and project context (above Research Lab)."""
    reading_list = _reading_list_section_html()
    return f"""
<div class="tab-content active" id="tab-intro">
<div class="header"><h2 data-i18n="intro_vozmezdie_title">KGB and the Ukrainian Diaspora: Operation Vozmezdie</h2></div>
<div class="homepage-content">
  <section class="homepage-section">
    <p class="intro-lead" data-i18n="intro_vozmezdie_welcome">Welcome to the Vozmezdie Files</p>
    <p data-i18n="intro_vozmezdie_p1">This site presents a small selection of declassified documents from the former KGB archives of the Ukrainian SSR. KGB, or Komitet Gosudarstvennoi Bezopasnosti, translates as the State Security Committee and is commonly referred to in English as the Soviet security services.</p>
    <p data-i18n="intro_vozmezdie_p2">The files gathered here reveal how the Soviet security services monitored, described, and sought to undermine the Ukrainian diaspora in North America.</p>
    <p data-i18n="intro_vozmezdie_p3">As part of its broader effort to construct a single Soviet nation from the many peoples brought under Russian imperial and later Soviet rule, the USSR systematically suppressed dissent and resistance to this effort. Formed in North America before the establishment of the Soviet Union in 1922, the Ukrainian diaspora continued to advocate for an independent and sovereign Ukraine throughout the twentieth century. Soviet authorities increasingly viewed pro-independent Ukrainian diaspora activities as a threat to Soviet domestic stability and foreign policy.</p>
    <p data-i18n="intro_vozmezdie_p4">Following the Second World War and the displacement of hundreds of thousands of Ukrainians who refused repatriation to the USSR, resistance to Soviet rule in Western Ukraine continued. As a result, Soviet surveillance and operational activities targeting Ukrainians abroad intensified. Some of these operations were conducted under the code name Vozmezdie.</p>
    <p data-i18n="intro_vozmezdie_p5">Through this operation, the KGB sought to undermine émigré organizations, discredit institutions of Ukrainian studies abroad, and weaken public commemoration of the Holodomor. The Canadian Institute of Ukrainian Studies at the University of Alberta also appears in these files.</p>
    <p data-i18n="intro_vozmezdie_p6">The sixteen documents presented on this site date primarily from the early 1980s and originate from a single archival fond held at the HDA SBU archive in Ukraine. Each document appears in the original Russian alongside an English translation, with the two texts aligned for parallel reading. We invite you to explore both the documents themselves and the analytical tools developed as part of this project.</p>
    <p data-i18n="intro_vozmezdie_p7">This site represents an opening step in a broader CIUS initiative that critically re-reads the language of the KGB archives and examines how that language continues to shape contemporary understandings of the people, events, and histories it claimed to describe. Rather than treating archival language as neutral evidence, the project approaches it as part of a broader system of Soviet ideological and epistemic production.</p>
    <p data-i18n="intro_vozmezdie_p8">Read on. Explore the files. To learn more about the project and the questions guiding this work, follow the link below to our article and selected reading list.</p>
  </section>
  <section class="homepage-section intro-cite-section">
    <h3 data-i18n="intro_cite_heading">Citing this project</h3>
    <p data-i18n="intro_cite_p1">This site is a research publication of the Canadian Institute of Ukrainian Studies. If you draw on the documents, the translations, or the analytical categories presented here, please cite the project, and the individual document where you refer to one.</p>
    <h4 data-i18n="intro_cite_project_h">The project as a whole</h4>
    <p class="intro-cite-entry" data-i18n-html="intro_cite_project_entry">Khanenko-Friesen, Natalia, Larysa Bilous, Andriy Kohut, and Sean Lis. <em>KGB and the Ukrainian Diaspora: Operation Vozmezdie</em>. Edmonton: Canadian Institute of Ukrainian Studies, University of Alberta, 2026. <a href="https://cius-kgb.com">https://cius-kgb.com</a>.</p>
    <h4 data-i18n="intro_cite_doc_h">An individual document</h4>
    <p class="intro-cite-entry" data-i18n-html="intro_cite_doc_entry">"Memorandum, October 1985: Active Measures against the OUN ('Vozmezdie')." <em>KGB and the Ukrainian Diaspora: Operation Vozmezdie</em>. Canadian Institute of Ukrainian Studies, University of Alberta, 2026. Accessed 22 September 2026. [document URL].</p>
    <p data-i18n="intro_cite_p2">The original records are held at the Sectoral State Archive of the Security Service of Ukraine (HDA SBU) in Kyiv. If you quote the Russian original, give the archival reference together with the reference to this site. The English translations, the category tables, and the comparison of human and machine coding were produced by the project team and should be attributed to it.</p>
    <p data-i18n="intro_cite_p3">Quotation for research and teaching is welcome with attribution. For reuse of larger portions, or to tell us how you have used the material, please write to us through the feedback form.</p>
  </section>
  <section class="homepage-section intro-team-section">
    <h3 data-i18n="intro_team_heading">Team of the Project</h3>
    <ul class="intro-team-list">
      <li data-i18n="intro_team_natalia">Natalia Khanenko-Friesen, Principal Investigator. Canadian Institute of Ukrainian Studies (CIUS), University of Alberta, Edmonton.</li>
      <li data-i18n="intro_team_andriy">Andriy Kohut, Director. Sectoral State Archive of the Security Service of Ukraine (HDA SBU), Kyiv.</li>
      <li data-i18n="intro_team_larysa">Larysa Bilous, Research Associate and Project Coordinator. CIUS, University of Alberta, Edmonton.</li>
      <li data-i18n="intro_team_sean">Sean Lis, Graduate Research Assistant. CIUS, University of Alberta, Edmonton.</li>
    </ul>
  </section>
  <section class="homepage-section">
    <div class="intro-dual-cta">
      <button type="button" class="intro-cta-btn btn btn-primary" data-i18n="intro_go_lab_btn" onclick="showTab('tab-home'); if (typeof history !== 'undefined' && history.replaceState) history.replaceState(null, '', '#tab-home');">Open Research Lab</button>
      <button type="button" class="intro-cta-btn btn outline-secondary" data-i18n="intro_go_docs_btn" onclick="openFirstDocumentTab();">Individual Documents</button>
    </div>
  </section>
  <section class="homepage-section">
    <h3 data-i18n="intro_capabilities_heading">What you can do here</h3>
    <ul class="doc-controls-capabilities">
      <li data-i18n="intro_cap_a">Compare how human experts and AI classified the same passages in each document's Human vs AI Comparison Table, including agreement and disagreement on specific details and ideological layers.</li>
      <li data-i18n="intro_cap_b">Use the Document Text Illuminator to read English and Russian side by side, highlight segments by category or framing, and search within a file.</li>
      <li data-i18n="intro_cap_c">On All Documents, explore corpus-wide charts, the places map, shared terms, and the framework that explains how passages are classified.</li>
      <li data-i18n="intro_cap_d">Open any single document for its own illuminator, comparison table, visualizations, and Independent AI Assessment.</li>
      <li data-i18n="intro_cap_e">View the Independent AI Assessment in a document when you want passages the model coded on its own, without a paired expert row in the comparison table.</li>
    </ul>
  </section>
  <section class="homepage-section intro-video-section">
    <h3 data-i18n="intro_video_heading">How to use this site (video)</h3>
    <p class="intro-video-note" data-i18n="intro_video_note">A short walkthrough of the site layout and main analytical tools.</p>
    <div class="intro-video-wrap" aria-label="YouTube video player">
      <iframe width="560" height="315" src="https://www.youtube.com/embed/2-fEzEugKpw" title="YouTube video player" allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share" referrerpolicy="strict-origin-when-cross-origin" allowfullscreen></iframe>
    </div>
  </section>
{reading_list}
</div>
</div>"""


def _label_suggestion_modal_html() -> str:
    """Modal + visually hidden JSON store for comparison-table label suggestions (main report only)."""
    return """
<div id="label-suggestion-modal" class="label-suggestion-modal" role="dialog" aria-modal="true" aria-labelledby="label-suggestion-modal-title" aria-hidden="true">
  <div class="label-suggestion-modal-backdrop" data-close-label-modal="1"></div>
  <div class="label-suggestion-modal-panel" tabindex="-1">
    <h3 id="label-suggestion-modal-title" data-i18n="label_suggestion_modal_title">Suggest alternative labels</h3>
    <div id="label-suggestion-context" class="label-suggestion-context" aria-live="polite"></div>
    <div class="label-suggestion-field">
      <label for="label-suggestion-cat" data-i18n="label_suggestion_suggested_category">Suggested specific detail</label>
      <select id="label-suggestion-cat" autocomplete="off"></select>
    </div>
    <div class="label-suggestion-field">
      <label for="label-suggestion-fram" data-i18n="label_suggestion_suggested_framing">Suggested ideological layer</label>
      <select id="label-suggestion-fram" autocomplete="off"></select>
    </div>
    <div class="label-suggestion-field">
      <label for="label-suggestion-notes" data-i18n="label_suggestion_notes">Notes (optional)</label>
      <textarea id="label-suggestion-notes" rows="3" data-i18n-placeholder="label_suggestion_notes_placeholder" placeholder="Reasoning, citations, or other context…"></textarea>
    </div>
    <div id="label-suggestion-status" class="label-suggestion-status" role="status"></div>
    <div class="label-suggestion-actions">
      <button type="button" class="label-suggestion-save-btn btn btn-primary" id="label-suggestion-save-btn" data-i18n="label_suggestion_save">Save suggestion</button>
      <button type="button" class="label-suggestion-cancel-btn btn btn-secondary" id="label-suggestion-cancel-btn" data-i18n="label_suggestion_cancel">Cancel</button>
    </div>
  </div>
</div>
<script type="application/json" id="label-suggestions-export-json" class="label-suggestions-json-store">[]</script>
"""


def _build_viz_payload_and_heatmap(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    config: Dict[str, Any],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
    glossary_categories: Optional[List[Dict[str, Any]]],
    glossary_framings: Optional[List[Dict[str, Any]]],
    taxonomy_framings: Optional[List[Dict[str, Any]]],
) -> Tuple[Dict[str, Any], str]:
    stats = _compute_dataset_stats(comparison_by_doc, documents)
    viz_config = config.get("report", {}).get("visualizations", {})
    wc_cfg = viz_config.get("word_cloud", {})
    wc_min_len = int(wc_cfg.get("min_word_length", 3) or 3)
    stopwords_eng = set(wc_cfg.get("stopwords_eng", [])) | set(wc_cfg.get("stopwords", []))
    stopwords_rus = set(wc_cfg.get("stopwords_rus", [])) | set(wc_cfg.get("stopwords", []))
    word_data_eng, word_data_rus = _word_frequencies_from_documents(
        documents,
        min_len=wc_min_len,
        stopwords_eng=stopwords_eng if stopwords_eng else None,
        stopwords_rus=stopwords_rus if stopwords_rus else None,
    )
    word_cloud_presets_corpus = _word_cloud_presets_from_comparison(
        comparison_by_doc,
        doc_ids=None,
        min_len=wc_min_len,
        stopwords_eng=stopwords_eng if stopwords_eng else None,
        stopwords_rus=stopwords_rus if stopwords_rus else None,
    )

    cat_order, fram_order, cat_ids = _taxonomy_orders_for_viz(
        stats, glossary_categories, glossary_framings, taxonomy_framings, config,
    )
    agreement_stats = _compute_agreement_stats(comparison_by_doc, documents, config)
    terms_by_cat, terms_by_fram = _compute_terms_counts_for_viz(comparison_by_doc)
    tc_eng_cat, tc_rus_cat, tc_eng_fram, tc_rus_fram = _terms_counts_for_viz_by_language(comparison_by_doc)
    vocab_diversity = _compute_vocab_diversity(documents)
    segment_length_vs_accuracy = _compute_segment_length_vs_accuracy(comparison_by_doc, documents)
    trends = _compute_trends(comparison_by_doc, documents, cat_order, fram_order)
    mismatch_flow = _compute_mismatch_flow(comparison_by_doc, fram_order)
    doc_fingerprint = _compute_document_fingerprint(stats, fram_order)
    doc_similarity = _compute_document_similarity(stats, fram_order)
    terms_by_framing_detailed = _compute_terms_by_framing_detailed(
        comparison_by_doc, fram_order, language="both", top_n=30,
    )
    terms_by_framing_detailed_en = _compute_terms_by_framing_detailed(
        comparison_by_doc, fram_order, language="en", top_n=30,
    )
    terms_by_framing_detailed_ru = _compute_terms_by_framing_detailed(
        comparison_by_doc, fram_order, language="ru", top_n=30,
    )
    term_framing_heatmap = _compute_term_framing_heatmap(comparison_by_doc, fram_order, top_n_terms=30)
    term_framing_heatmap_en = _compute_term_framing_heatmap(
        comparison_by_doc, fram_order, top_n_terms=30, language="en",
    )
    term_framing_heatmap_ru = _compute_term_framing_heatmap(
        comparison_by_doc, fram_order, top_n_terms=30, language="ru",
    )
    label_variants = _build_viz_label_variants(
        comparison_by_doc, documents, config, cat_ids, fram_order,
    )

    fram_colours_for_viz = _fram_colours_for_viz_order(fram_order, fram_colours)

    viz_data: Dict[str, Any] = {
        "wordCloudEng": [[w, c] for w, c in word_data_eng],
        "wordCloudRus": [[w, c] for w, c in word_data_rus],
        "wordCloudPresets": word_cloud_presets_corpus,
        "perDoc": [
            {
                "doc_id": pd["doc_id"],
                "display_name": pd["display_name"],
                "categories": pd["categories"],
                "framings": _filter_framing_counts_dict_for_report_ui(pd.get("framings", {}), cat_ids, config),
            }
            for pd in stats["per_doc"]
        ],
        "catColours": cat_colours,
        "framColours": fram_colours_for_viz,
        "categories": stats["categories"],
        "framings": _filter_framing_counts_dict_for_report_ui(dict(stats["framings"]), cat_ids, config),
        "catOrder": cat_order,
        "framOrder": fram_order,
        "termsByCat": terms_by_cat,
        "termsByCatEng": tc_eng_cat,
        "termsByCatRus": tc_rus_cat,
        "termsByFram": _filter_framing_counts_dict_for_report_ui(dict(terms_by_fram), cat_ids, config),
        "termsByFramEng": _filter_framing_counts_dict_for_report_ui(dict(tc_eng_fram), cat_ids, config),
        "termsByFramRus": _filter_framing_counts_dict_for_report_ui(dict(tc_rus_fram), cat_ids, config),
        "vocabDiversity": vocab_diversity,
        "segmentLengthVsAccuracy": segment_length_vs_accuracy,
        "trends": trends,
        "agreementStats": agreement_stats,
        "placesMap": _load_places_map_data(config),
        "mismatchFlow": mismatch_flow,
        "docFingerprint": doc_fingerprint,
        "docSimilarity": doc_similarity,
        "docSimilarityIds": [pd["doc_id"] for pd in stats["per_doc"]],
        "docSimilarityDisplayNames": [pd.get("display_name", pd["doc_id"]) for pd in stats["per_doc"]],
        "termsByFramingDetailed": terms_by_framing_detailed,
        "termsByFramingDetailedEn": terms_by_framing_detailed_en,
        "termsByFramingDetailedRu": terms_by_framing_detailed_ru,
        "termFramingHeatmap": term_framing_heatmap,
        "termFramingHeatmapEn": term_framing_heatmap_en,
        "termFramingHeatmapRu": term_framing_heatmap_ru,
        "labelVariants": label_variants,
        "configDefaults": {
            "word_cloud": _word_cloud_config_defaults(wc_cfg),
            "chart_text": {"language": "both"},
            "label_source": "llm",
            "terms_top_n": 10,
            "radar": {
                "mode": "single",
                "compare_count": 3,
                "selected_indices": [],
            },
            "segment_length": {
                "scale": 100,
                "x_tick_step": 0,
            },
        },
    }
    heatmap_html = _heatmap_html(stats, cat_ids=cat_ids, config=config)
    return viz_data, heatmap_html


def _feedback_section_html(config: Dict[str, Any]) -> str:
    """Collapsible feedback block for sidebar bottom."""
    feedback_url = config.get("feedback", {}).get("url", "")
    feedback_email = config.get("feedback", {}).get("email", "")
    feedback_form = ""
    if feedback_url:
        feedback_form = f'<form action="{html_module.escape(feedback_url)}" method="POST" target="_blank" class="feedback-form">'
    elif feedback_email:
        feedback_form = f'<form action="mailto:{html_module.escape(feedback_email)}" method="GET" class="feedback-form">'
    else:
        feedback_form = '<form class="feedback-form" onsubmit="return false;">'
    feedback_form += """
        <input type="text" name="feedback_type" id="feedback-type" placeholder="Type: general request / label suggestion" class="feedback-input"/>
        <textarea name="message" id="feedback-message" placeholder="Your message or suggested label..." rows="3" class="feedback-textarea"></textarea>
        <input type="hidden" name="source" value="vozmezdie_report"/>
        <button type="submit" class="feedback-submit" data-i18n="submit_feedback">Submit</button>
      </form>"""
    return f"""  <details class="sidebar-feedback-section" id="sidebar-feedback">
    <summary><span data-i18n="feedback">Feedback</span></summary>
    <div class="collapsible-body">
    <p data-i18n="feedback_intro">Submit general requests or suggest labels for tagged sections.</p>
    {feedback_form}
    </div>
  </details>"""


def _homepage(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    config: Dict[str, Any],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
    glossary_categories: Optional[List[Dict[str, Any]]] = None,
    glossary_framings: Optional[List[Dict[str, Any]]] = None,
    taxonomy_framings: Optional[List[Dict[str, Any]]] = None,
    *,
    glossary_panel_html: str = "",
) -> Tuple[str, str, str, str]:
    """Research Lab tab HTML plus viz payload for standalone chart page."""
    viz_primary, heatmap_html = _build_viz_payload_and_heatmap(
        comparison_by_doc,
        documents,
        config,
        cat_colours,
        fram_colours,
        glossary_categories,
        glossary_framings,
        taxonomy_framings,
    )
    report_cfg = config.get("report") or {}
    sec_cbd = _load_secondary_comparison_by_doc(config)
    labels = report_cfg.get("viz_experiment_labels")
    if isinstance(labels, list) and len(labels) >= 2:
        lab_a, lab_b = str(labels[0]), str(labels[1])
    else:
        lab_a, lab_b = _DEFAULT_VIZ_EXPERIMENT_LABELS

    if sec_cbd:
        viz_b, heatmap_b = _build_viz_payload_and_heatmap(
            sec_cbd,
            documents,
            config,
            cat_colours,
            fram_colours,
            glossary_categories,
            glossary_framings,
            taxonomy_framings,
        )
        viz_bundle = {
            "vizMultiMode": True,
            "vizExperiments": [
                {"label": lab_a, "heatmapHtml": heatmap_html, "payload": viz_primary},
                {"label": lab_b, "heatmapHtml": heatmap_b, "payload": viz_b},
            ],
        }
        viz_json = json.dumps(viz_bundle, ensure_ascii=False)
    else:
        viz_json = json.dumps(viz_primary, ensure_ascii=False)

    taxonomy_ref_html = _taxonomy_reference_section(
        glossary_categories or [],
        glossary_framings or [],
        cat_colours,
        fram_colours,
    )

    places_map_html = _build_places_map_html(
        config, embedded=True, comparison_by_doc=comparison_by_doc, documents=documents,
    )
    if places_map_html:
        places_map_srcdoc = _places_map_lab_embed_markup(places_map_html)
    else:
        places_map_srcdoc = '<p style="padding:2rem;color:#6b7280;" data-i18n="places_map_no_data">No places to show on the map yet.</p>'

    viz_section_markup = _viz_lab_visualizations_section(
        viz_json,
        heatmap_html,
        places_map_srcdoc,
        lab_viz_dual=bool(sec_cbd),
        experiment_label_a=lab_a,
        experiment_label_b=lab_b,
    )
    taxonomy_section = (
        f'<details class="collapsible-section taxonomy-ref-details" id="lab-feature-taxonomy">'
        f'<summary><span data-i18n="taxonomy_reference">Terms Explained</span></summary>'
        f'<div class="collapsible-body taxonomy-ref-body">'
        f'<p data-i18n="taxonomy_reference_intro" style="margin: 0 0 1rem; color: #4a5568; line-height: 1.55;">This site uses a reference taxonomy from Categories Explained. Segments are tagged for specific details (what is discussed) and ideological layers (how it is phrased). Below is how each is defined and qualified.</p>'
        f"{taxonomy_ref_html}</div></details>"
        if taxonomy_ref_html else ""
    )
    home_html = f"""
<div class="tab-content" id="tab-home">
<div class="header"><h2 data-i18n="home">Research Lab</h2></div>
<div class="homepage-content research-lab-sections">
{taxonomy_section}
{glossary_panel_html}
{viz_section_markup}
</div>
</div>"""
    return home_html, viz_json, heatmap_html, places_map_srcdoc



def _sidebar(documents: List[Dict[str, Any]], feedback_html: str = "") -> str:
    """Sidebar navigation: Introduction, Research Lab, documents; Feedback at bottom."""
    items = []
    items.append('<div class="sidebar-section-title" data-i18n="navigation">Navigation</div>')
    items.append('<button class="sidebar-nav-item sidebar-nav-primary active" onclick="showTab(\'tab-intro\')" data-i18n="intro_landing_link">Introduction</button>')
    items.append('<button class="sidebar-nav-item sidebar-nav-primary" onclick="showTab(\'tab-home\')" data-i18n="home">Research Lab</button>')
    items.append('<div class="sidebar-section-title" data-i18n="documents">Reading Room</div>')
    for doc in documents:
        doc_id = doc.get("document_id", "")
        nav = html_module.escape(_nav_label(doc))
        items.append(f'<button class="sidebar-nav-item" onclick="showTab(\'tab-{doc_id}\')">{nav}</button>')
    tail = ""
    if feedback_html.strip():
        tail = '<hr class="sidebar-divider" aria-hidden="true"/>\n' + feedback_html.strip()
    return '<div class="sidebar" id="sidebar">' + "\n".join(items) + tail + "</div>"


def _tabs(documents: List[Dict[str, Any]]) -> str:
    buttons = []
    for doc in documents:
        doc_id = doc.get("document_id", "")
        nav = html_module.escape(_nav_label(doc))
        active = " active" if doc == documents[0] else ""
        buttons.append(f'<button class="tab-button{active}" onclick="showTab(\'tab-{doc_id}\')">{nav}</button>')
    return '<div class="tabs" id="tabs-container">' + "\n".join(buttons) + "</div>"


def _comparison_table_rows_html(
    doc_id: str,
    aligned: List[Dict],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
    *,
    expert_ground_truth_compare: bool = False,
    segment_column_layout: str = "eng_then_rus",
) -> str:
    """Generate <tr> rows for one comparison run.

    Primary pipeline rows are LLM vs expert ground truth — use ``expert_ground_truth_compare=True``.
    Secondary experiment rows (e.g. free segmentation) use ``False`` for compact model-first cells.

    ``segment_column_layout``:
      - ``eng_then_rus`` — Section | ENG | RUS | category | framing (Experiment A).
      - ``preliminary_b`` — Section | # | category | framing | Russian | English (Experiment B / preliminary HTML shape).
    """
    rows_html: List[str] = []
    for row_idx, r in enumerate(aligned):
        cat_cls = "category-match" if r.get("category_match") else "category-mismatch"
        fram_cls = "framing-match" if r.get("framing_match") else "framing-mismatch"
        cat_match = bool(r.get("category_match"))
        fram_match = bool(r.get("framing_match"))
        llm_cat_raw = str(r.get("llm_category", "") or "")
        human_cat_raw = str(r.get("human_category", "") or "")
        llm_fram_raw = str(r.get("llm_framing", "") or "")
        human_fram_raw = str(r.get("human_framing", "") or "")
        llm_cat_disp = display_content_category_for_ui(llm_cat_raw)
        human_cat_disp = display_content_category_for_ui(human_cat_raw)
        llm_fram_disp = _normalize_framing_label(llm_fram_raw)
        human_fram_disp = _normalize_framing_label(human_fram_raw)
        llm_cat_hex = _report_category_colour(llm_cat_raw, cat_colours)
        human_cat_hex = _report_category_colour(human_cat_raw, cat_colours)
        llm_fram_hex = _report_framing_colour(llm_fram_raw, fram_colours)
        human_fram_hex = _report_framing_colour(human_fram_raw, fram_colours)
        # Reader-facing 1…N row label; navigation stays on data-row-index (0-based).
        display_section = str(row_idx + 1)
        section = html_module.escape(display_section)
        entry_eng_plain = str(r.get("entry_eng", ""))
        entry_rus_plain = str(r.get("entry_rus", ""))
        entry_eng = html_module.escape(entry_eng_plain)
        entry_rus = html_module.escape(entry_rus_plain)
        entry_eng_cell = html_module.escape(entry_eng_plain).replace("\n", "<br />\n")
        entry_rus_cell = html_module.escape(entry_rus_plain).replace("\n", "<br />\n")
        llm_cat = html_module.escape(llm_cat_disp)
        human_cat = html_module.escape(human_cat_disp)
        llm_fram = html_module.escape(llm_fram_disp)
        human_fram = html_module.escape(human_fram_disp)
        ctx_plain = str(r.get("context") or "")
        context_attr = html_module.escape(ctx_plain, quote=True)
        table_layout_attr = "preliminary-b" if segment_column_layout == "preliminary_b" else "standard"
        data_attrs = (
            f' data-table-layout="{table_layout_attr}"'
            f' data-section="{section}" data-entry-eng="{entry_eng}" data-entry-rus="{entry_rus}"'
            f' data-llm-category="{llm_cat}" data-human-category="{human_cat}"'
            f' data-llm-framing="{llm_fram}" data-human-framing="{human_fram}" data-context="{context_attr}"'
            f' data-row-index="{row_idx}"'
            f' data-llm-category-colour="{html_module.escape(llm_cat_hex, quote=True)}"'
            f' data-human-category-colour="{html_module.escape(human_cat_hex, quote=True)}"'
            f' data-llm-framing-colour="{html_module.escape(llm_fram_hex, quote=True)}"'
            f' data-human-framing-colour="{html_module.escape(human_fram_hex, quote=True)}"'
        )
        cat_cell_inner = _comparison_axis_cell_html(
            match=cat_match,
            llm_disp=llm_cat_disp,
            human_disp=human_cat_disp,
            llm_raw=llm_cat_raw,
            human_raw=human_cat_raw,
            colour_map=cat_colours,
            framing=False,
            expert_compare=expert_ground_truth_compare,
        )
        fram_cell_inner = _comparison_axis_cell_html(
            match=fram_match,
            llm_disp=llm_fram_disp,
            human_disp=human_fram_disp,
            llm_raw=llm_fram_raw,
            human_raw=human_fram_raw,
            colour_map=fram_colours,
            framing=True,
            expert_compare=expert_ground_truth_compare,
        )
        section_btn = (
            f'<button type="button" class="section-click-to-view" data-tab="{doc_id}" data-row-index="{row_idx}" '
            f'data-entry-eng="{entry_eng}" data-entry-rus="{entry_rus}" '
            f'data-i18n-title="comparison_open_illuminator_tooltip" '
            f'title="Open the Document Text Illuminator and highlight this passage">{display_section}</button>'
        )
        doc_id_esc = html_module.escape(doc_id)
        suggest_btn = (
            f'<button type="button" class="suggest-label-btn" data-doc="{doc_id_esc}" data-row-index="{row_idx}" '
            f'data-section="{section}" data-entry-eng="{entry_eng}" data-entry-rus="{entry_rus}" '
            f'data-llm-cat="{llm_cat}" data-human-cat="{human_cat}" data-llm-fram="{llm_fram}" '
            f'data-human-fram="{human_fram}" data-i18n-title="suggest_label_tooltip">+</button>'
        )
        if segment_column_layout == "preliminary_b":
            rus_plain = str(r.get("entry_rus") or "")
            eng_plain = str(r.get("entry_eng") or "")
            rus_cell_inner = html_module.escape(rus_plain).replace("\n", "<br />\n")
            eng_cell_inner = html_module.escape(eng_plain).replace("\n", "<br />\n")
            rows_html.append(
                f"<tr{data_attrs}>"
                f"<td class=\"section-cell\">{section_btn} {suggest_btn}</td>"
                f"<td class=\"comparison-row-index-num\">{row_idx + 1}</td>"
                f'<td class="{cat_cls}">{cat_cell_inner}</td>'
                f'<td class="{fram_cls}">{fram_cell_inner}</td>'
                f"<td class=\"comparison-cell-segment-rus\">{rus_cell_inner}</td>"
                f"<td class=\"comparison-cell-segment-eng\">{eng_cell_inner}</td>"
                f"</tr>"
            )
        else:
            rows_html.append(
                f"<tr{data_attrs}>"
                f"<td class=\"section-cell\">{section_btn} {suggest_btn}</td>"
                f"<td>{entry_eng_cell}</td>"
                f"<td>{entry_rus_cell}</td>"
                f'<td class="{cat_cls}">{cat_cell_inner}</td>'
                f'<td class="{fram_cls}">{fram_cell_inner}</td>'
                f"</tr>"
            )
    return "\n".join(rows_html)


def _document_text_panels_html_from_aligned(
    full_text_eng: str,
    full_text_rus: str,
    aligned: List[Dict],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
) -> Tuple[str, str]:
    """Build English and Russian panel HTML for document text view."""
    if full_text_eng or full_text_rus:
        accepted_eng = _get_accepted_segments(full_text_eng or "", aligned, "entry_eng")
        accepted_rus = _get_accepted_segments(full_text_rus or "", aligned, "entry_rus")
        rows_eng = {row_idx for (_, _, _, _, row_idx) in accepted_eng}
        rows_rus = {row_idx for (_, _, _, _, row_idx) in accepted_rus}
        eng_html = _spans_to_html(
            full_text_eng or "", accepted_eng, cat_colours, fram_colours, partner_row_indices=rows_rus,
        )
        rus_html = _spans_to_html(
            full_text_rus or "", accepted_rus, cat_colours, fram_colours, partner_row_indices=rows_eng,
        )
    else:
        eng_html = ""
        rus_html = ""
    if not eng_html and full_text_eng:
        eng_html = _tl_render_gap(full_text_eng, 0, len(full_text_eng), _tl_layout(full_text_eng))
    if not rus_html and full_text_rus:
        rus_html = _tl_render_gap(full_text_rus, 0, len(full_text_rus), _tl_layout(full_text_rus))
    return eng_html, rus_html


def _doc_tab(
    doc_id: str,
    page_heading: str,
    aligned: List[Dict],
    cat_pct: float,
    fram_pct: float,
    both_pct: float,
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
    categories: List[Dict],
    framings: List[Dict],
    *,
    full_text_eng: str = "",
    full_text_rus: str = "",
    n_human: int = 0,
    n_llm: int = 0,
    n_matched: int = 0,
    active: bool = False,
    pdf_href: Optional[str] = None,
    comparison_json_script: str = "[]",
    doc_viz_section_html: str = "",
    viz_dom_suffix: str = "",
    comparison_secondary_aligned: Optional[List[Dict]] = None,
    secondary_cat_pct: Optional[float] = None,
    secondary_fram_pct: Optional[float] = None,
    secondary_both_pct: Optional[float] = None,
    secondary_n_human: Optional[int] = None,
    secondary_n_llm: Optional[int] = None,
    secondary_n_matched: Optional[int] = None,
    viz_experiment_labels: Optional[Tuple[str, str]] = None,
    experiment_b_agent_rows: Optional[List[Dict[str, Any]]] = None,
    keyboard_logo_href: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """One document tab: ``page_heading`` is the blue-gradient banner title (bibliographic citation when configured)."""
    active_class = " active" if active else ""
    dual_compare = comparison_secondary_aligned is not None
    aligned_b = comparison_secondary_aligned if dual_compare else []
    table_body = _comparison_table_rows_html(
        doc_id, aligned, cat_colours, fram_colours, expert_ground_truth_compare=True,
    )
    doc_cyrillic_popup = (
        f'<div class="doc-tab-cyrillic-keyboard">'
        f'<div class="cyrillic-keyboard-popup-wrap doc-cyrillic-popup-floating" id="cyrillic-popup-{doc_id}" '
        f'role="dialog" aria-modal="false" aria-hidden="true" aria-labelledby="cyrillic-popup-label-{doc_id}">'
        f'{_cyrillic_keyboard_html(doc_id, logo_href=keyboard_logo_href)}'
        f"</div></div>"
    )
    cat_opts = "".join(
        f'<option value="{html_module.escape(c.get("id", ""))}">{html_module.escape(c.get("id", ""))}</option>'
        for c in categories
        if c.get("id")
    )
    fram_opts = "".join(
        f'<option value="{html_module.escape(f.get("id", ""))}">{html_module.escape(f.get("id", ""))}</option>'
        for f in framings
        if f.get("id")
    )
    exp_lab_a, exp_lab_b = (
        (viz_experiment_labels[0], viz_experiment_labels[1])
        if viz_experiment_labels
        else _DEFAULT_VIZ_EXPERIMENT_LABELS
    )
    eng_html, rus_html = _document_text_panels_html_from_aligned(
        full_text_eng, full_text_rus, aligned, cat_colours, fram_colours,
    )
    text_view = _document_text_view(
        doc_id,
        categories,
        framings,
        full_text_eng_html=eng_html,
        full_text_rus_html=rus_html,
    )
    illuminator_nav_script = _illuminator_nav_index_script(
        doc_id, aligned, full_text_eng, full_text_rus, config=config,
    )
    if dual_compare:
        sc = secondary_cat_pct if secondary_cat_pct is not None else 0
        sf = secondary_fram_pct if secondary_fram_pct is not None else 0
        sb = secondary_both_pct if secondary_both_pct is not None else 0
        nh = secondary_n_human if secondary_n_human is not None else 0
        nl = secondary_n_llm if secondary_n_llm is not None else 0
        nm = secondary_n_matched if secondary_n_matched is not None else len(aligned_b)
        hidden_stats = (
            f'<div id="hidden-stats-{doc_id}-run-0" class="hidden-stats-data hidden-stats-run" data-run-index="0" '
            f'data-cat-pct="{cat_pct}" data-fram-pct="{fram_pct}" data-both-pct="{both_pct}" '
            f'data-n-human="{n_human}" data-n-llm="{n_llm}" data-n-matched="{n_matched}"></div>'
            f'<div id="hidden-stats-{doc_id}-run-1" class="hidden-stats-data hidden-stats-run" data-run-index="1" '
            f'style="display:none;" data-cat-pct="{sc}" data-fram-pct="{sf}" data-both-pct="{sb}" '
            f'data-n-human="{nh}" data-n-llm="{nl}" data-n-matched="{nm}"></div>'
        )
    else:
        hidden_stats = (
            f'<div id="hidden-stats-{doc_id}" class="hidden-stats-data" '
            f'data-cat-pct="{cat_pct}" data-fram-pct="{fram_pct}" data-both-pct="{both_pct}" '
            f'data-n-human="{n_human}" data-n-llm="{n_llm}" data-n-matched="{n_matched}"></div>'
        )
    comparison_runs_embed = ""
    if dual_compare:
        comparison_runs_embed = (
            f'<script type="application/json" id="comparison-runs-{doc_id}" class="comparison-runs-bundle">'
            f"{_json_for_html_script({'runs': [aligned, aligned_b]})}</script>"
        )
    if pdf_href:
        esc_pdf = html_module.escape(pdf_href, quote=True)
        pdf_section = f"""<details class="collapsible-section pdf-view-section" id="doc-section-pdf-{doc_id}">
  <summary data-i18n="pdf_view_summary">PDF view</summary>
  <div class="collapsible-body">
    <p class="pdf-external-wrap"><button type="button" class="pdf-open-tab-btn" data-pdf-src="{esc_pdf}" data-i18n="pdf_open_new_tab">Open PDF in new tab</button></p>
    <div class="pdf-view-wrap pdf-view-mount" data-pdf-src="{esc_pdf}"></div>
  </div>
</details>"""
    else:
        pdf_section = f"""<details class="collapsible-section pdf-view-section" id="doc-section-pdf-{doc_id}">
  <summary data-i18n="pdf_view_summary">PDF view</summary>
  <div class="collapsible-body">
    <div class="pdf-view-placeholder" data-i18n="pdf_view_missing">No PDF configured.</div>
  </div>
</details>"""
    tab_attrs = f'<div class="tab-content{active_class}" id="tab-{doc_id}"'
    if viz_dom_suffix:
        tab_attrs += f' data-doc-viz-suffix="{viz_dom_suffix}"'
    if dual_compare:
        tab_attrs += ' data-comparison-dual="1"'
        if viz_experiment_labels:
            tab_attrs += (
                ' data-viz-exp-label-0="' + html_module.escape(viz_experiment_labels[0], quote=True) + '"'
                + ' data-viz-exp-label-1="' + html_module.escape(viz_experiment_labels[1], quote=True) + '"'
            )
    tab_attrs += ">"
    thead_experiment_a = (
        '<thead><tr><th data-i18n="section">Section</th><th data-i18n="entry_eng">Entry (ENG)</th>'
        '<th data-i18n="entry_rus">Entry (Original)</th><th data-i18n="content_category">Specific detail</th>'
        '<th data-i18n="framing">Ideological layer</th></tr></thead>'
    )
    tbody_id = f"table-{doc_id}-run-0" if dual_compare else f"table-{doc_id}"
    comparison_tables_markup = (
        f'    <table class="comparison-table comparison-table-experiment-a">\n'
        f"    {thead_experiment_a}\n"
        f'    <tbody id="{tbody_id}">{table_body}</tbody>\n'
        f"    </table>"
    )
    esc_cmp = html_module.escape(doc_id)
    experiment_b_prelim_section = ""
    if experiment_b_agent_rows is not None:
        if experiment_b_agent_rows:
            tbody_agent = _experiment_b_agent_only_table_rows_html(
                experiment_b_agent_rows, cat_colours, fram_colours,
            )
            inner_tbl = (
                '<table class="comparison-table comparison-table-experiment-b table-exp-b-prelim">\n'
                "<thead><tr>"
                '<th data-i18n="comparison_b_col_row_num">#</th>'
                '<th data-i18n="content_category">Specific detail</th>'
                '<th data-i18n="framing">Ideological layer</th>'
                '<th data-i18n="entry_rus">Entry (Original)</th>'
                '<th data-i18n="entry_eng">Entry (ENG)</th>'
                "</tr></thead>\n"
                f"<tbody>{tbody_agent}</tbody>\n</table>"
            )
        else:
            inner_tbl = (
                '<p class="exp-b-prelim-empty" data-i18n="exp_b_prelim_empty_doc">'
                "No Independent AI Assessment passages are loaded for this document."
                "</p>"
            )
        experiment_b_prelim_section = (
            f'<details class="collapsible-section exp-b-prelim-details" id="doc-section-exp-b-prelim-{esc_cmp}">\n'
            '  <summary data-i18n="exp_b_prelim_summary">Independent AI Assessment</summary>\n'
            '  <div class="collapsible-body">\n'
            f"    {inner_tbl}\n"
            "  </div>\n"
            "</details>\n"
        )
    return f"""
{tab_attrs}
<div class="header doc-page-header">
  <h2>{html_module.escape(page_heading)}</h2>
  <div class="doc-nav-arrows" data-doc-id="{html_module.escape(doc_id)}">
    <button type="button" class="doc-nav-btn doc-nav-prev" data-doc-nav="prev" data-i18n-title="doc_nav_prev" aria-label="Previous document" title="Previous document">&#8249;</button>
    <button type="button" class="doc-nav-btn doc-nav-next" data-doc-nav="next" data-i18n-title="doc_nav_next" aria-label="Next document" title="Next document">&#8250;</button>
  </div>
</div>
{hidden_stats}
{pdf_section}
<details class="collapsible-section" id="doc-section-text-{doc_id}">
  <summary data-i18n="document_text_view">Document Text Illuminator</summary>
  <div class="collapsible-body">
    {text_view}
    {illuminator_nav_script}
  </div>
</details>
{doc_viz_section_html}
<details class="collapsible-section" id="doc-section-compare-{doc_id}">
  <summary data-i18n="comparison_table">Human vs AI Comparison Table</summary>
  <div class="collapsible-body">
    <div class="comparison-table-controls" data-tab="{doc_id}">
      <input type="text" id="table-search-{doc_id}" class="comparison-table-search" placeholder="Search in table..." data-tab="{doc_id}" data-i18n="table_search_placeholder"/>
      <div class="comparison-table-controls-filters archive-filter-card">
        <div class="ctl-group">
          <span class="document-text-filter-head" data-i18n="specific_detail_filter_head">Specific Details</span>
          <select id="table-cat-{doc_id}" class="comparison-table-cat" data-tab="{doc_id}"><option value="" data-i18n="table_all_categories">All specific details</option>{cat_opts}</select>
        </div>
        <div class="ctl-group">
          <span class="document-text-filter-head" data-i18n="ideological_layer_filter_head">Ideological Layers</span>
          <select id="table-fram-{doc_id}" class="comparison-table-fram" data-tab="{doc_id}"><option value="" data-i18n="table_all_framings">All ideological layers</option>{fram_opts}</select>
        </div>
        <div class="comparison-toolbar-actions">
          <button type="button" class="comparison-export-json btn btn-secondary" data-doc-id="{html_module.escape(doc_id)}" data-i18n="export_comparison_json" data-i18n-title="export_comparison_json_title" title="Download aligned comparison rows for this document as JSON">Export table as JSON</button>
          <button type="button" class="comparison-table-clear btn btn-secondary" data-tab="{doc_id}" data-i18n="clear_filters">Clear filters</button>
        </div>
      </div>
    </div>
    {comparison_runs_embed}
    <script type="application/json" id="comparison-export-{doc_id}" class="hidden-comparison-json">{comparison_json_script}</script>
{comparison_tables_markup}
  </div>
</details>
{experiment_b_prelim_section}
{doc_cyrillic_popup}
</div>"""


def _build_taxonomy_definitions(
    categories: List[Dict[str, Any]],
    framings: List[Dict[str, Any]],
) -> Dict[str, Dict[str, str]]:
    """Map taxonomy id → label, description, examples for legend popovers."""
    defs: Dict[str, Dict[str, str]] = {}
    for c in categories:
        cid = (c.get("id") or "").strip()
        if not cid:
            continue
        defs[cid] = {
            "kind": "category",
            "label": (c.get("label_en") or cid).strip(),
            "description": scrub_retired_multiword_category_labels(c.get("description") or ""),
            "examples": scrub_retired_multiword_category_labels(
                "; ".join(str(x).strip() for x in (c.get("examples_items") or []) if str(x).strip())
                or c.get("examples")
                or ""
            ),
        }
    for f in framings:
        fid = (f.get("id") or "").strip()
        if not fid:
            continue
        defs[fid] = {
            "kind": "framing",
            "label": (f.get("label_en") or fid).strip(),
            "description": scrub_retired_multiword_category_labels(f.get("description") or ""),
            "examples": scrub_retired_multiword_category_labels(f.get("examples") or ""),
        }
    return defs


def _colour_legend(categories: List[Dict], framings: List[Dict]) -> str:
    """HTML for colour legend: content categories and framing strategies with swatches."""
    def items_html(items: List[Dict], kind: str) -> str:
        out = []
        for c in items:
            cid = (c.get("id") or "").strip()
            if not cid:
                continue
            colour = c.get("colour", "#333")
            label = c.get("label_en", cid)
            esc_id = html_module.escape(cid, quote=True)
            out.append(
                f'<button type="button" class="colour-legend-item colour-legend-trigger" '
                f'data-taxonomy-id="{esc_id}" data-taxonomy-kind="{kind}" '
                f'title="Click for definition">'
                f'<span class="colour-swatch" style="background:{colour}"></span>'
                f'<span class="colour-legend-label">{html_module.escape(label)}</span>'
                f"</button>"
            )
        return "".join(out)
    cat_html = items_html(categories, "category") if categories else ""
    fram_html = items_html(framings, "framing") if framings else ""
    caps_intro = """
    <div class="colour-legend-section document-text-intro-block">
      <p data-i18n="doc_text_capabilities_intro">In the Document Text Illuminator you can:</p>
      <ul class="doc-controls-capabilities">
        <li data-i18n="doc_text_cap_search">Search in text for specific information (such as date/time, place, people, etc.), in English and Russian.</li>
        <li data-i18n="doc_text_cap_highlight">Find and highlight different ideological layers in the text.</li>
        <li data-i18n="doc_text_cap_compare">Compare how specific details and ideological layers intersect within segments.</li>
        <li data-i18n="doc_text_cap_lab">Pair this illuminator with Research Lab charts; those charts reflect whichever segmentation pass is loaded (expert-drawn vs AI-drawn).</li>
      </ul>
    </div>"""
    inner = (
        caps_intro
        + f"""
  <div class="colour-legend">
    <div class="colour-legend-section">
      <div class="colour-legend-section-title" data-i18n="content_category_highlight">Content category (highlight)</div>
      <div class="colour-legend-items">{cat_html}</div>
    </div>
    <div class="colour-legend-section">
      <div class="colour-legend-section-title" data-i18n="framing_text_colour">Framing (text colour)</div>
      <div class="colour-legend-items">{fram_html}</div>
    </div>
    <div class="colour-legend-section">
      <div class="colour-legend-narrative-block colour-legend-narrative" data-i18n-html="document_text_legend_note">Legend narrative placeholder.</div>
    </div>
  </div>"""
    )
    return (
        '<details class="colour-legend-details"><summary data-i18n="legend_toggle_summary">Colour legend & notes</summary>'
        + inner
        + "</details>"
    )


def _document_text_colour_by_select_html(doc_id_esc: str) -> str:
    """Analysis by: Human, AI, or Both label tinting on human-segmented passages."""
    return (
        f'        <select id="doc-colour-by-{doc_id_esc}" class="document-colour-by" '
        f'data-tab="{doc_id_esc}" data-i18n-title="colour_by_select_title" '
        f'title="Whose labels tint each segment">\n'
        '          <option value="llm" data-i18n="colour_by_llm">AI</option>\n'
        '          <option value="human" data-i18n="colour_by_human">Human</option>\n'
        '          <option value="both" data-i18n="colour_by_both">Both</option>\n'
        "        </select>"
    )



def _document_text_view(
    doc_id: str,
    categories: List[Dict],
    framings: List[Dict],
    *,
    full_text_eng_html: str = "",
    full_text_rus_html: str = "",
) -> str:
    """Block: search, category/framing filters; two panels show full document text (with aligned segments as spans when provided)."""
    legend = _colour_legend(categories, framings)
    esc_id = html_module.escape(doc_id)
    colour_by_sel = _document_text_colour_by_select_html(esc_id)
    return f"""
<div class="document-text-view layout-split" data-tab-id="{esc_id}">
  <div class="document-text-controls-sticky">
    <div class="document-search-cyrillic-anchor">
      <div class="document-text-controls document-text-controls-row1">
        <input type="text" id="doc-search-{esc_id}" class="document-search" placeholder="Search in text (English or Original Language)..." data-tab="{esc_id}" data-i18n="search_placeholder" autocomplete="off"/>
      </div>
    </div>
    <div class="document-text-controls document-text-controls-filters archive-filter-card">
      <div class="ctl-group">
        <span class="document-text-filter-head" data-i18n="specific_detail_filter_head">Specific Details</span>
        <select id="doc-cat-{esc_id}" class="document-category-filter" data-tab="{esc_id}"><option value="" data-i18n="none">None</option></select>
      </div>
      <div class="ctl-group">
        <span class="document-text-filter-head" data-i18n="ideological_layer_filter_head">Ideological Layers</span>
        <select id="doc-fram-{esc_id}" class="document-framing-filter" data-tab="{esc_id}"><option value="" data-i18n="none">None</option></select>
      </div>
      <div class="ctl-group">
        <span class="document-text-filter-head" data-i18n="analysis_by_head">Analysis by</span>
{colour_by_sel}
      </div>
    </div>
    <div class="document-text-controls-actions">
      <div class="reader-layout-toggle btn-segmented" data-tab="{esc_id}">
        <button type="button" class="reader-layout-btn active" data-layout="split" data-tab="{esc_id}" data-i18n="reader_layout_split">Side-by-side</button>
        <button type="button" class="reader-layout-btn" data-layout="stacked" data-tab="{esc_id}" data-i18n="reader_layout_stacked">Stacked</button>
      </div>
      <button type="button" class="document-clear-filters btn btn-secondary" data-tab="{esc_id}" data-i18n="clear_filters">Clear filters</button>
      <label class="illuminator-vignette-opt" data-i18n-title="illuminator_vignette_hint" title="Briefly dims panel edges when you open a passage from the comparison table (preference saved in this browser).">
        <input type="checkbox" class="illuminator-vignette-toggle" data-tab="{esc_id}" id="illuminator-vignette-{esc_id}" />
        <span data-i18n="illuminator_vignette_label">Warm edge vignette when jumping from the table</span>
      </label>
    </div>
  </div>
{legend}
  <div class="document-text-panels">
    <div class="document-text-panel document-text-panel--eng">
      <div class="document-text-panel-label" data-i18n="illuminator_panel_english">English Translation</div>
      <div class="document-text-content document-text-content--eng tl-readable" id="doc-text-eng-{esc_id}">{full_text_eng_html}</div>
    </div>
    <div class="document-text-panel document-text-panel--rus">
      <div class="document-text-panel-label" data-i18n="illuminator_panel_original">Original</div>
      <div class="document-text-content document-text-content--rus tl-readable" id="doc-text-rus-{esc_id}">{full_text_rus_html}</div>
    </div>
  </div>
</div>"""


def _load_glossary_taxonomy_from_categories_explained(config: Dict[str, Any]) -> Tuple[List[Dict], List[Dict]]:
    """
    Load content categories and framing strategies from Categories Explained.html.
    Used as the authoritative source for glossary definitions.
    Returns (categories, framings); falls back to empty lists if not available.
    """
    tax_cfg = config.get("taxonomy")
    if not isinstance(tax_cfg, dict) or not tax_cfg.get("source_html"):
        return [], []
    try:
        from config.taxonomy_from_html import load_taxonomy_from_html
        html_path = _REPORT_ROOT / tax_cfg["source_html"]
        merge_path = _REPORT_ROOT / tax_cfg.get("path", "config/taxonomy.json")
        if not html_path.exists():
            return [], []
        taxonomy = load_taxonomy_from_html(html_path, merge_path if merge_path.exists() else None)
        return (
            taxonomy.get("content_categories", []),
            taxonomy.get("framing_strategies", []),
        )
    except Exception:
        return [], []


def _normalize_for_group(s: str) -> str:
    """Map variant labels to canonical form for grouping (e.g. Generic/Neutral variants)."""
    return _normalize_framing_label(s)


def _collect_terms_from_comparison_fields(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    cat_field: str,
    fram_field: str,
) -> Tuple[
    Dict[str, Set[Tuple[str, str]]],
    Dict[str, Set[Tuple[str, str]]],
    Set[Tuple[str, str]],
    Dict[Tuple[str, str], Set[str]],
    Dict[Tuple[str, str], List[Tuple[str, int]]],
]:
    """Extract terms keyed by category/framing using the given aligned row fields (e.g. human vs LLM)."""
    terms_by_cat: Dict[str, Set[Tuple[str, str]]] = {}
    terms_by_fram: Dict[str, Set[Tuple[str, str]]] = {}
    all_terms: Set[Tuple[str, str]] = set()
    term_docs: Dict[Tuple[str, str], Set[str]] = {}
    term_locations: Dict[Tuple[str, str], List[Tuple[str, int]]] = {}
    for doc_id, comp in (comparison_by_doc or {}).items():
        for row_idx, r in enumerate(comp.get("aligned_rows", [])):
            eng = (r.get("entry_eng") or "").strip()
            rus = (r.get("entry_rus") or "").strip()
            if not eng and not rus:
                continue
            pair = (eng or rus, rus or eng)
            all_terms.add(pair)
            term_docs.setdefault(pair, set()).add(doc_id)
            term_locations.setdefault(pair, []).append((doc_id, row_idx))
            cat_raw = r.get(cat_field) or ""
            cat_fold = display_content_category_for_ui(cat_raw.strip()) if cat_raw else ""
            cat = canonical_content_category_id(cat_fold) if cat_fold else ""
            fram = _normalize_for_group(r.get(fram_field) or "")
            if cat:
                terms_by_cat.setdefault(cat, set()).add(pair)
            if fram:
                terms_by_fram.setdefault(fram, set()).add(pair)
    return terms_by_cat, terms_by_fram, all_terms, term_docs, term_locations


def _collect_terms_from_comparison(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    *,
    label_source: str = "llm",
) -> Tuple[
    Dict[str, Set[Tuple[str, str]]],
    Dict[str, Set[Tuple[str, str]]],
    Set[Tuple[str, str]],
    Dict[Tuple[str, str], Set[str]],
    Dict[Tuple[str, str], List[Tuple[str, int]]],
]:
    """Extract unique (entry_eng, entry_rus) terms by content category and framing from aligned rows."""
    if label_source == "human":
        return _collect_terms_from_comparison_fields(
            comparison_by_doc, "human_category", "human_framing",
        )
    return _collect_terms_from_comparison_fields(
        comparison_by_doc, "llm_category", "llm_framing",
    )


def _build_viz_label_variants(
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    config: Dict[str, Any],
    cat_ids: Set[str],
    fram_order: List[str],
) -> Dict[str, Dict[str, Any]]:
    """Per-label-source slices for charts that count segments by category/framing."""
    out: Dict[str, Dict[str, Any]] = {}
    for src in ("llm", "human"):
        stats = _compute_dataset_stats(comparison_by_doc, documents, label_source=src)
        terms_by_cat, terms_by_fram = _compute_terms_counts_for_viz(
            comparison_by_doc, label_source=src,
        )
        tc_eng_cat, tc_rus_cat, tc_eng_fram, tc_rus_fram = _terms_counts_for_viz_by_language(
            comparison_by_doc, label_source=src,
        )
        trends = _compute_trends(
            comparison_by_doc, documents, list(stats["categories"].keys()), fram_order,
            label_source=src,
        )
        doc_fp = _compute_document_fingerprint(stats, fram_order)
        tbf = _compute_terms_by_framing_detailed(
            comparison_by_doc, fram_order, language="both", label_source=src, top_n=30,
        )
        tbf_en = _compute_terms_by_framing_detailed(
            comparison_by_doc, fram_order, language="en", label_source=src, top_n=30,
        )
        tbf_ru = _compute_terms_by_framing_detailed(
            comparison_by_doc, fram_order, language="ru", label_source=src, top_n=30,
        )
        tfh = _compute_term_framing_heatmap(
            comparison_by_doc, fram_order, top_n_terms=30, label_source=src,
        )
        tfh_en = _compute_term_framing_heatmap(
            comparison_by_doc, fram_order, top_n_terms=30, language="en", label_source=src,
        )
        tfh_ru = _compute_term_framing_heatmap(
            comparison_by_doc, fram_order, top_n_terms=30, language="ru", label_source=src,
        )
        out[src] = {
            "categories": stats["categories"],
            "framings": _filter_framing_counts_dict_for_report_ui(
                dict(stats["framings"]), cat_ids, config,
            ),
            "perDoc": [
                {
                    "doc_id": pd["doc_id"],
                    "display_name": pd["display_name"],
                    "categories": pd["categories"],
                    "framings": _filter_framing_counts_dict_for_report_ui(
                        pd.get("framings", {}), cat_ids, config,
                    ),
                }
                for pd in stats["per_doc"]
            ],
            "heatmap": stats["heatmap"],
            "termsByCat": terms_by_cat,
            "termsByCatEng": tc_eng_cat,
            "termsByCatRus": tc_rus_cat,
            "termsByFram": _filter_framing_counts_dict_for_report_ui(
                dict(terms_by_fram), cat_ids, config,
            ),
            "termsByFramEng": _filter_framing_counts_dict_for_report_ui(
                dict(tc_eng_fram), cat_ids, config,
            ),
            "termsByFramRus": _filter_framing_counts_dict_for_report_ui(
                dict(tc_rus_fram), cat_ids, config,
            ),
            "trends": trends,
            "docFingerprint": doc_fp,
            "termsByFramingDetailed": tbf,
            "termsByFramingDetailedEn": tbf_en,
            "termsByFramingDetailedRu": tbf_ru,
            "termFramingHeatmap": tfh,
            "termFramingHeatmapEn": tfh_en,
            "termFramingHeatmapRu": tfh_ru,
        }
    return out


def _glossary_sorted_terms_block(
    terms_set: Set[Tuple[str, str]],
    term_docs: Dict[Tuple[str, str], Set[str]],
    term_locations: Dict[Tuple[str, str], List[Tuple[str, int]]],
    colour: str,
    doc_names: Dict[str, str],
) -> Tuple[str, int]:
    terms_html_parts: List[str] = []
    for (eng, rus) in sorted(terms_set, key=lambda x: (x[0] or x[1]).lower()):
        doc_ids = term_docs.get((eng, rus), set())
        locs = term_locations.get((eng, rus), [])
        terms_html_parts.append(_glossary_term_item(eng, rus, colour, doc_ids, locs, doc_names))
    terms_html = (
        "\n".join(terms_html_parts)
        if terms_html_parts
        else '<p style="color: #999;"><span data-i18n="glossary_no_terms_in_docs">No terms in analyzed documents.</span></p>'
    )
    return terms_html, len(terms_set)


def _glossary_term_item(
    eng: str,
    rus: str,
    colour: str,
    doc_ids: Optional[Set[str]] = None,
    locations: Optional[List[Tuple[str, int]]] = None,
    doc_names: Optional[Dict[str, str]] = None,
) -> str:
    esc_eng = html_module.escape(eng or rus)
    esc_rus = html_module.escape(rus or eng)
    search_blob = html_module.escape(f"{eng or ''} {rus or ''}".strip().lower())
    data_search = f' data-search-text="{search_blob}"' if search_blob else ""
    data_docs = ""
    if doc_ids:
        data_docs = f' data-docs="{html_module.escape(",".join(sorted(doc_ids)))}"'
    links_html = ""
    if locations and doc_names:
        seen_docs: Set[str] = set()
        link_parts: List[str] = []
        for doc_id, row_idx in locations:
            if doc_id in seen_docs:
                continue
            seen_docs.add(doc_id)
            display = doc_names.get(doc_id, doc_id)
            href = f"#tab-{html_module.escape(doc_id)}-row-{row_idx}"
            link_parts.append(f'<a class="glossary-view-link" href="{href}" data-i18n-title="glossary_link_view_tooltip">{html_module.escape(display)}</a>')
        if link_parts:
            links_html = f'<div class="glossary-term-links" style="margin-top: 0.35rem; font-size: 0.85rem;"><span data-i18n="view_in_document">View in document:</span> ' + " | ".join(link_parts) + "</div>"
    return (
        f'<div class="glossary-term-item"{data_search}{data_docs} style="padding: 0.5rem; background: #e8e4dc; border-radius: 4px; border: 1px solid rgba(139,115,85,0.25); '
        f'border-left: 3px solid {colour}; margin-bottom: 0.5rem;">'
        f'<div class="term-eng" style="font-weight: 500; margin-bottom: 0.25rem;">{esc_eng}</div>'
        f'<div class="term-rus" style="font-size: 0.9rem; color: #4a5568; font-style: italic;">{esc_rus}</div>'
        f'{links_html}'
        '</div>'
    )


def _glossary_tab(
    categories: List[Dict],
    framings: List[Dict],
    comparison_by_doc: Dict[str, Dict[str, Any]],
    documents: List[Dict[str, Any]],
    cat_colours: Dict[str, str],
    fram_colours: Dict[str, str],
    *,
    from_categories_explained: bool = False,
    config: Optional[Dict[str, Any]] = None,
    comparison_secondary_by_doc: Optional[Dict[str, Dict[str, Any]]] = None,
    viz_experiment_labels: Optional[Tuple[str, str]] = None,
    keyboard_logo_href: Optional[str] = None,
) -> str:
    """Build glossary HTML embedded at the bottom of the Research Lab tab."""
    dual_exp = bool(comparison_secondary_by_doc)
    sec_map = comparison_secondary_by_doc or {}
    lab_a = (viz_experiment_labels or _DEFAULT_VIZ_EXPERIMENT_LABELS)[0]
    lab_b = (viz_experiment_labels or _DEFAULT_VIZ_EXPERIMENT_LABELS)[1]
    esc_lab_a = html_module.escape(lab_a)
    esc_lab_b = html_module.escape(lab_b)

    h_cat, h_fram, h_all, h_docs, h_locs = _collect_terms_from_comparison_fields(
        comparison_by_doc, "human_category", "human_framing",
    )
    a_cat, a_fram, a_all, a_docs, a_locs = _collect_terms_from_comparison_fields(
        comparison_by_doc, "llm_category", "llm_framing",
    )
    if dual_exp:
        b_cat, b_fram, b_all, b_docs, b_locs = _collect_terms_from_comparison_fields(
            sec_map, "llm_category", "llm_framing",
        )
    else:
        b_cat = {}
        b_fram = {}
        b_all = set()
        b_docs = {}
        b_locs = {}

    def _filter_fram_terms(d: Dict[str, Set[Tuple[str, str]]]) -> Dict[str, Set[Tuple[str, str]]]:
        if not _framings_excluded_from_document_ui(config):
            return dict(d)
        return {
            k: v
            for k, v in d.items()
            if not _framing_label_excluded_from_report_ui(k, config)
        }

    h_fram = _filter_fram_terms(h_fram)
    a_fram = _filter_fram_terms(a_fram)
    b_fram = _filter_fram_terms(b_fram)

    doc_names = {
        d.get("document_id", ""): _nav_label(d)
        for d in (documents or [])
        if d.get("document_id")
    }

    fram_by_id = {f.get("id", ""): f for f in framings}
    for fid in list(fram_by_id.keys()):
        if fid not in fram_colours and "Generic" in fid:
            fram_colours[fid] = fram_colours.get("Generic / Neutral Language", fram_colours.get("Generic / Neutral", "#15803d"))

    cat_sections: List[str] = []
    for c in categories:
        cid = c.get("id", "")
        if not cid:
            continue
        colour = cat_colours.get(cid, "#8b7355")
        terms_set_h = h_cat.get(cid) or h_cat.get(c.get("label_en", "")) or set()
        terms_set_a = a_cat.get(cid) or a_cat.get(c.get("label_en", "")) or set()
        terms_set_b = b_cat.get(cid) or b_cat.get(c.get("label_en", "")) or set()
        html_h, nh = _glossary_sorted_terms_block(terms_set_h, h_docs, h_locs, colour, doc_names)
        html_a, na = _glossary_sorted_terms_block(terms_set_a, a_docs, a_locs, colour, doc_names)
        html_b, nb = _glossary_sorted_terms_block(terms_set_b, b_docs, b_locs, colour, doc_names)
        if not dual_exp:
            html_b = (
                '<p style="color:#6b7280;font-size:0.9rem;" data-i18n="glossary_ai_segmented_unavailable">'
                "Independent AI Assessment terms are not available in this view.</p>"
            )
            nb = 0
        layers_inner = (
            f'<div class="glossary-terms-layers">'
            f'<div class="glossary-terms-layer" data-glossary-layer="human">{html_h}</div>'
            f'<div class="glossary-terms-layer glossary-layer-hidden" data-glossary-layer="exp_a">{html_a}</div>'
            f'<div class="glossary-terms-layer glossary-layer-hidden" data-glossary-layer="exp_b">{html_b}</div>'
            f"</div>"
        )
        search_text = " ".join(filter(None, [cid, c.get("label_en", "")])).lower()
        params_summary = json.dumps({"n": nh})
        cat_sections.append(f'''
<div class="glossary-category-section glossary-searchable-section" data-text="{html_module.escape(search_text)}" style="margin-bottom: 2rem;">
<h4 style="color: {colour}; margin-bottom: 0.5rem; font-size: 1.2rem;">{html_module.escape(c.get("label_en", cid))}</h4>
<details style="margin-top: 0.75rem;">
<summary style="cursor: pointer; font-weight: 500;" data-total-human="{nh}" data-total-exp-a="{na}" data-total-exp-b="{nb}" data-total="{nh}"><span class="glossary-terms-summary-label" data-i18n="glossary_terms_from_documents_count" data-i18n-params='{params_summary}'></span></summary>
<div style="margin-top: 0.5rem;">{layers_inner}</div>
</details>
</div>''')

    fram_sections: List[str] = []
    for f in framings:
        fid = f.get("id", "")
        if not fid:
            continue
        colour = fram_colours.get(fid, "#8b7355")
        canon = _normalize_for_group(fid) or _normalize_for_group(f.get("label_en", ""))
        terms_set_h = h_fram.get(fid) or h_fram.get(canon) or h_fram.get(f.get("label_en", "")) or set()
        terms_set_a = a_fram.get(fid) or a_fram.get(canon) or a_fram.get(f.get("label_en", "")) or set()
        terms_set_b = b_fram.get(fid) or b_fram.get(canon) or b_fram.get(f.get("label_en", "")) or set()
        html_h, nh = _glossary_sorted_terms_block(terms_set_h, h_docs, h_locs, colour, doc_names)
        html_a, na = _glossary_sorted_terms_block(terms_set_a, a_docs, a_locs, colour, doc_names)
        html_b, nb = _glossary_sorted_terms_block(terms_set_b, b_docs, b_locs, colour, doc_names)
        if not dual_exp:
            html_b = (
                '<p style="color:#6b7280;font-size:0.9rem;" data-i18n="glossary_ai_segmented_unavailable">'
                "Independent AI Assessment terms are not available in this view.</p>"
            )
            nb = 0
        layers_inner = (
            f'<div class="glossary-terms-layers">'
            f'<div class="glossary-terms-layer" data-glossary-layer="human">{html_h}</div>'
            f'<div class="glossary-terms-layer glossary-layer-hidden" data-glossary-layer="exp_a">{html_a}</div>'
            f'<div class="glossary-terms-layer glossary-layer-hidden" data-glossary-layer="exp_b">{html_b}</div>'
            f"</div>"
        )
        search_text = " ".join(filter(None, [fid, f.get("label_en", "")])).lower()
        params_summary = json.dumps({"n": nh})
        fram_sections.append(f'''
<div class="glossary-framing-section glossary-searchable-section" data-text="{html_module.escape(search_text)}" style="margin-bottom: 2rem;">
<h4 style="color: {colour}; margin-bottom: 0.5rem; font-size: 1.2rem;">{html_module.escape(f.get("label_en", fid))}</h4>
<details style="margin-top: 0.75rem;">
<summary style="cursor: pointer; font-weight: 500;" data-total-human="{nh}" data-total-exp-a="{na}" data-total-exp-b="{nb}" data-total="{nh}"><span class="glossary-terms-summary-label" data-i18n="glossary_terms_from_documents_count" data-i18n-params='{params_summary}'></span></summary>
<div style="margin-top: 0.5rem;">{layers_inner}</div>
</details>
</div>''')

    opt_b_dis = "" if dual_exp else " disabled"
    glossary_src_opts = (
        f'<div class="glossary-filter-wrap glossary-label-source-wrap">'
        f'<label for="glossary-label-source" data-i18n="glossary_group_terms_by">Group terms by</label>'
        f'<select id="glossary-label-source" class="glossary-label-source">'
        f'<option value="human" data-i18n="glossary_group_expert_coder">Expert coder labels</option>'
        f'<option value="exp_a">{esc_lab_a}</option>'
        f'<option value="exp_b"{opt_b_dis}>{esc_lab_b}</option>'
        f"</select></div>"
    )

    doc_opts = "\n".join(
        f'<option value="{html_module.escape(doc.get("document_id", ""))}">{html_module.escape(_nav_label(doc))}</option>'
        for doc in (documents or [])
        if doc.get("document_id")
    )
    glossary_cyr = _cyrillic_keyboard_html("glossary", logo_href=keyboard_logo_href)
    return (
        """<details class="collapsible-section lab-glossary-root" id="lab-glossary" aria-labelledby="lab-glossary-heading">
<summary><span id="lab-glossary-heading" data-i18n="glossary_of_terms">Terms Search</span></summary>
<div class="collapsible-body lab-glossary-collapsible-body">
<div class="glossary-controls glossary-controls-search">
<div class="glossary-search-cyrillic-anchor">
<input type="search" id="glossary-search" class="glossary-search" placeholder="Search corpus terms (English, original language, or category)..." data-i18n="glossary_search_placeholder" autocomplete="off"/>
<div class="cyrillic-keyboard-popup-wrap" id="cyrillic-popup-glossary" role="dialog" aria-modal="false" aria-hidden="true" aria-labelledby="cyrillic-popup-label-glossary">
"""
        + glossary_cyr
        + """
</div>
</div>
</div>
<details class="glossary-how-search-details">
<summary data-i18n="glossary_how_search_summary">How do I search?</summary>
<div class="glossary-how-search-body" data-i18n-html="glossary_how_search_html"></div>
</details>
<div class="glossary-controls glossary-controls-filters">
<div class="glossary-filter-wrap">
<label for="glossary-doc-filter" data-i18n="filter_by_document">Filter by document:</label>
<select id="glossary-doc-filter" class="glossary-doc-filter">
<option value="" data-i18n="all_documents">All documents</option>"""
        + doc_opts
        + """
</select>
</div>
"""
        + glossary_src_opts
        + """
</div>
<h3 style="color: #4a5568; margin-bottom: 1.5rem; font-size: 1.5rem;" data-i18n="content_categories">Content Categories</h3>
"""
        + chr(10).join(cat_sections)
        + """
<h3 style="color: #4a5568; margin-bottom: 1.5rem; font-size: 1.5rem; margin-top: 3rem;" data-i18n="framing_categories">Framing and Language Strategy Categories</h3>
"""
        + chr(10).join(fram_sections)
        + """
</div>
</details>"""
    )


def _place_mention_patterns_json() -> str:
    """Canonical place name -> regex strings for illuminator text search (RU aliases + Latin)."""
    from places.ru_gazetteer import mention_patterns_for_js

    return json.dumps(mention_patterns_for_js(), ensure_ascii=False)


def _script(
    categories: List[Dict],
    framings: List[Dict],
    term_synonyms: Optional[Dict[str, Dict[str, Any]]] = None,
    *,
    standalone_viz: bool = False,
    ui_translations: Optional[Dict[str, Any]] = None,
    taxonomy_definitions: Optional[Dict[str, Dict[str, str]]] = None,
) -> str:
    cat_ids = [c.get("id", "") for c in categories if c.get("id")]
    fram_ids = [f.get("id", "") for f in framings if f.get("id")]
    cat_json = json.dumps(cat_ids)
    fram_json = json.dumps(fram_ids)
    cat_redirect_json = json.dumps(GROUND_TRUTH_CONTENT_CATEGORY_REDIRECT, ensure_ascii=False)
    term_synonyms = term_synonyms or {}
    term_synonyms_json = json.dumps(term_synonyms, ensure_ascii=False)
    taxonomy_defs_json = json.dumps(taxonomy_definitions or {}, ensure_ascii=False)
    tr_src = ui_translations if ui_translations is not None else _UI_TRANSLATIONS
    ui_translations_json = json.dumps(tr_src, ensure_ascii=False)
    standalone_js = "var STANDALONE_VIZ = true;\n" if standalone_viz else "var STANDALONE_VIZ = false;\n"
    prefix = (
        "\n<script>\n"
        + standalone_js
        + "var TAXONOMY_ALL_CATEGORIES = " + cat_json + ";\n"
        "var TAXONOMY_ALL_FRAMINGS = " + fram_json + ";\n"
        "var CATEGORY_LABEL_REDIRECT = " + cat_redirect_json + ";\n"
        "var TERM_SYNONYMS = " + term_synonyms_json + ";\n"
        "var TAXONOMY_DEFINITIONS = " + taxonomy_defs_json + ";\n"
        "var UI_TRANSLATIONS = " + ui_translations_json + ";\n"
        "var PLACE_MENTION_PATTERNS = " + _place_mention_patterns_json() + ";\n"
    )
    return prefix + """
var UI_LANG = (function(){ try { return localStorage.getItem('vozmezdie_ui_lang') || 'en'; } catch(e){ return 'en'; } })();
function t(key, params) {
  var tr = (typeof UI_TRANSLATIONS !== 'undefined' && UI_TRANSLATIONS[key]) ? UI_TRANSLATIONS[key] : null;
  var s = tr ? (tr[UI_LANG] || tr['en'] || key) : key;
  if (params && typeof params === 'object') { for (var k in params) s = s.replace(new RegExp('\\\\{' + k + '\\\\}', 'g'), params[k]); }
  return s;
}
var LABEL_SUGGESTIONS_STORAGE_KEY = 'vozmezdie_label_suggestions_v1';
var labelSuggestionDraft = null;
function escapeHtmlLS(s) {
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function getLabelSuggestions() {
  try {
    var raw = localStorage.getItem(LABEL_SUGGESTIONS_STORAGE_KEY);
    if (!raw) return [];
    var parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch (e1) {
    return [];
  }
}
function saveLabelSuggestions(arr) {
  try {
    localStorage.setItem(LABEL_SUGGESTIONS_STORAGE_KEY, JSON.stringify(arr));
  } catch (e2) {}
  syncLabelSuggestionsHiddenJson();
}
function syncLabelSuggestionsHiddenJson() {
  var el = document.getElementById('label-suggestions-export-json');
  if (!el) return;
  el.textContent = JSON.stringify(getLabelSuggestions(), null, 2);
}
function fillLabelSuggestionTaxonomySelects() {
  var catSel = document.getElementById('label-suggestion-cat');
  var framSel = document.getElementById('label-suggestion-fram');
  if (!catSel || !framSel) return;
  var blankLabel = t('label_suggestion_optional_blank');
  catSel.innerHTML = '';
  framSel.innerHTML = '';
  var blankOpt = document.createElement('option');
  blankOpt.value = '';
  blankOpt.textContent = blankLabel;
  catSel.appendChild(blankOpt.cloneNode(true));
  framSel.appendChild(blankOpt.cloneNode(true));
  (typeof TAXONOMY_ALL_CATEGORIES !== 'undefined' ? TAXONOMY_ALL_CATEGORIES : []).forEach(function(cid) {
    var oc = document.createElement('option');
    oc.value = cid;
    oc.textContent = cid;
    catSel.appendChild(oc);
  });
  (typeof TAXONOMY_ALL_FRAMINGS !== 'undefined' ? TAXONOMY_ALL_FRAMINGS : []).forEach(function(fid) {
    var of = document.createElement('option');
    of.value = fid;
    of.textContent = fid;
    framSel.appendChild(of);
  });
}
function openLabelSuggestionModal(btn) {
  var modal = document.getElementById('label-suggestion-modal');
  if (!modal || !btn) return;
  fillLabelSuggestionTaxonomySelects();
  var docId = btn.getAttribute('data-doc') || '';
  var rowIdx = btn.getAttribute('data-row-index');
  var section = btn.getAttribute('data-section') || '';
  var entryEng = btn.getAttribute('data-entry-eng') || '';
  var entryRus = btn.getAttribute('data-entry-rus') || '';
  var llmCat = btn.getAttribute('data-llm-cat') || '';
  var humanCat = btn.getAttribute('data-human-cat') || '';
  var llmFram = btn.getAttribute('data-llm-fram') || '';
  var humanFram = btn.getAttribute('data-human-fram') || '';
  labelSuggestionDraft = {
    document_id: docId,
    row_index: rowIdx !== null && rowIdx !== '' ? parseInt(rowIdx, 10) : null,
    section: section,
    entry_eng: entryEng,
    entry_rus: entryRus,
    current_model_category: llmCat,
    current_human_category: humanCat,
    current_model_framing: llmFram,
    current_human_framing: humanFram
  };
  var ctx = document.getElementById('label-suggestion-context');
  if (ctx) {
    var curLbl = t('comparison_model_side_short') + ': ' + llmCat + ' / ' + llmFram + '; ' + t('comparison_human_side_short') + ': ' + humanCat + ' / ' + humanFram;
    ctx.innerHTML =
      '<p style="margin:0 0 0.5rem;font-weight:600;color:#4a5568;font-size:0.82rem;">' + escapeHtmlLS(t('label_suggestion_context_intro')) + '</p>' +
      '<dl class="label-suggestion-dl">' +
      '<dt>' + escapeHtmlLS(t('label_suggestion_document_id')) + '</dt><dd>' + escapeHtmlLS(docId) + '</dd>' +
      '<dt>' + escapeHtmlLS(t('label_suggestion_row_index')) + '</dt><dd>' + escapeHtmlLS(rowIdx !== null && rowIdx !== '' ? String(rowIdx) : '') + '</dd>' +
      '<dt>' + escapeHtmlLS(t('section')) + '</dt><dd>' + escapeHtmlLS(section) + '</dd>' +
      '<dt>' + escapeHtmlLS(t('entry_eng')) + '</dt><dd>' + escapeHtmlLS(entryEng) + '</dd>' +
      '<dt>' + escapeHtmlLS(t('entry_rus')) + '</dt><dd>' + escapeHtmlLS(entryRus) + '</dd>' +
      '<dt>' + escapeHtmlLS(t('label_suggestion_current_labels')) + '</dt><dd>' + escapeHtmlLS(curLbl) + '</dd>' +
      '</dl>';
  }
  var notes = document.getElementById('label-suggestion-notes');
  if (notes) notes.value = '';
  var catSel2 = document.getElementById('label-suggestion-cat');
  var framSel2 = document.getElementById('label-suggestion-fram');
  if (catSel2) catSel2.value = '';
  if (framSel2) framSel2.value = '';
  var st = document.getElementById('label-suggestion-status');
  if (st) st.textContent = '';
  modal.classList.add('is-open');
  modal.setAttribute('aria-hidden', 'false');
  var panel = modal.querySelector('.label-suggestion-modal-panel');
  if (panel) panel.focus();
}
function closeLabelSuggestionModal() {
  var modal = document.getElementById('label-suggestion-modal');
  if (!modal) return;
  modal.classList.remove('is-open');
  modal.setAttribute('aria-hidden', 'true');
  labelSuggestionDraft = null;
}
function saveLabelSuggestionFromModal() {
  if (!labelSuggestionDraft) return;
  var catSel = document.getElementById('label-suggestion-cat');
  var framSel = document.getElementById('label-suggestion-fram');
  var notes = document.getElementById('label-suggestion-notes');
  var rec = {
    id: 'ls-' + Date.now() + '-' + Math.random().toString(36).slice(2, 10),
    saved_at: new Date().toISOString(),
    document_id: labelSuggestionDraft.document_id,
    row_index: labelSuggestionDraft.row_index,
    section: labelSuggestionDraft.section,
    entry_eng: labelSuggestionDraft.entry_eng,
    entry_rus: labelSuggestionDraft.entry_rus,
    current_model_category: labelSuggestionDraft.current_model_category,
    current_human_category: labelSuggestionDraft.current_human_category,
    current_model_framing: labelSuggestionDraft.current_model_framing,
    current_human_framing: labelSuggestionDraft.current_human_framing,
    suggested_category: catSel ? (catSel.value || '') : '',
    suggested_framing: framSel ? (framSel.value || '') : '',
    notes: notes ? (notes.value || '').trim() : ''
  };
  var arr = getLabelSuggestions();
  arr.push(rec);
  saveLabelSuggestions(arr);
  var st = document.getElementById('label-suggestion-status');
  if (st) st.textContent = t('label_suggestion_saved_ok');
  var btnSave = document.getElementById('label-suggestion-save-btn');
  if (btnSave) btnSave.disabled = true;
  setTimeout(function() {
    if (btnSave) btnSave.disabled = false;
    closeLabelSuggestionModal();
  }, 850);
}
function downloadLabelSuggestionsJson() {
  var arr = getLabelSuggestions();
  var blob = new Blob([JSON.stringify(arr, null, 2)], { type: 'application/json;charset=utf-8' });
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'label_suggestions.json';
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(function() { URL.revokeObjectURL(a.href); }, 1500);
}
function setLanguage(lang) {
  if (lang !== 'en' && lang !== 'uk') return;
  UI_LANG = lang;
  try { localStorage.setItem('vozmezdie_ui_lang', lang); } catch(e){}
  document.documentElement.lang = lang === 'uk' ? 'uk' : 'en';
  document.querySelectorAll('.lang-btn').forEach(function(b){ b.classList.toggle('active', b.getAttribute('data-lang') === lang); });
  document.querySelectorAll('[data-i18n]').forEach(function(el){
    var key = el.getAttribute('data-i18n');
    var paramsRaw = el.getAttribute('data-i18n-params');
    var params = null;
    if (paramsRaw) {
      try { params = JSON.parse(paramsRaw); } catch(e) { params = null; }
    }
    var txt = t(key, params);
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') { if (el.placeholder !== undefined) el.placeholder = txt; }
    else if (el.getAttribute('data-i18n-placeholder')) el.placeholder = txt;
    else el.textContent = txt;
  });
  document.querySelectorAll('[data-i18n-html]').forEach(function(el){
    var key = el.getAttribute('data-i18n-html');
    var html = t(key);
    if (html) el.innerHTML = html;
  });
  document.querySelectorAll('[data-i18n-title]').forEach(function(el){
    var key = el.getAttribute('data-i18n-title');
    if (!key) return;
    var paramsRaw = el.getAttribute('data-i18n-params');
    var params = null;
    if (paramsRaw) {
      try { params = JSON.parse(paramsRaw); } catch(e) { params = null; }
    }
    el.title = t(key, params);
  });
  if (typeof applyGlossaryFilters === 'function') applyGlossaryFilters();
  if (typeof sortAllVizSelects === 'function') sortAllVizSelects();
  var vizSel = document.getElementById('viz-select');
  if (vizSel && typeof buildConfigPanel === 'function') {
    var dataEl = document.getElementById('viz-data');
    if (dataEl) { try { buildConfigPanel('viz-' + vizSel.value, getActiveVizPayloadFromDom()); } catch(e){} }
  }
  document.querySelectorAll('[data-doc-viz-root]').forEach(function(sec) {
    var sfx = sec.getAttribute('data-doc-viz-root');
    if (!sfx || sec.getAttribute('data-doc-viz-inited') !== '1') return;
    var selEl = document.getElementById('viz-select-' + sfx);
    var dEl = document.getElementById('viz-data-' + sfx);
    if (!selEl || !dEl || typeof buildConfigPanel !== 'function') return;
    try {
      var dDoc = JSON.parse(dEl.textContent);
      buildConfigPanel('viz-' + selEl.value, dDoc, { suffix: sfx, root: sec });
    } catch (e2) {}
  });
  var visibleTab = document.querySelector('.tab-content.active');
  if (visibleTab && visibleTab.id && visibleTab.id !== 'tab-home' && visibleTab.id !== 'tab-intro') {
    var tid = visibleTab.id.replace('tab-', '');
    if (tid && typeof onDocumentTabShown === 'function') onDocumentTabShown(tid);
  }
  if (typeof refreshAllCyrillicKeyboards === 'function') refreshAllCyrillicKeyboards();
}
function openFirstDocumentTab() {
  var first = document.querySelector('.tab-content[id^="tab-"]:not(#tab-intro):not(#tab-home):not(#tab-dev-label-export)');
  if (first && first.id) showTab(first.id);
}
function getDocumentTabOrder() {
  var el = document.getElementById('document-tab-order');
  if (!el) return [];
  try { return JSON.parse(el.textContent); } catch (e) { return []; }
}
function updateDocNavButtons() {
  var order = getDocumentTabOrder();
  var active = document.querySelector('.tab-content.active');
  var curId = active && active.id ? active.id.replace('tab-', '') : '';
  var idx = order.indexOf(curId);
  document.querySelectorAll('.doc-nav-arrows').forEach(function(wrap) {
    var prev = wrap.querySelector('[data-doc-nav="prev"]');
    var next = wrap.querySelector('[data-doc-nav="next"]');
    if (prev) prev.disabled = idx <= 0;
    if (next) next.disabled = idx < 0 || idx >= order.length - 1;
  });
}
function navigateDocumentTab(delta) {
  var order = getDocumentTabOrder();
  var active = document.querySelector('.tab-content.active');
  if (!active || !active.id) return;
  var curId = active.id.replace('tab-', '');
  var idx = order.indexOf(curId);
  if (idx < 0) return;
  var nextIdx = idx + delta;
  if (nextIdx < 0 || nextIdx >= order.length) return;
  showTab('tab-' + order[nextIdx]);
}
function showTab(tabId) {
  if (typeof closeAllCyrillicKeyboardPopups === 'function') closeAllCyrillicKeyboardPopups();
  document.querySelectorAll('.tab-content').forEach(function(el) { el.classList.remove('active'); });
  document.querySelectorAll('.sidebar-nav-item').forEach(function(el) { el.classList.remove('active'); });
  var tab = document.getElementById(tabId);
  if (tab) tab.classList.add('active');
  var btns = document.querySelectorAll('.sidebar-nav-item');
  for (var i = 0; i < btns.length; i++) {
    if (btns[i].getAttribute('onclick') && btns[i].getAttribute('onclick').indexOf(tabId) !== -1) btns[i].classList.add('active');
  }
  if (tabId && tabId !== 'tab-home' && tabId !== 'tab-intro') {
    var tid = tabId.replace('tab-', '');
    if (tid && typeof onDocumentTabShown === 'function') onDocumentTabShown(tid);
  }
  if (typeof updateDocNavButtons === 'function') updateDocNavButtons();
}
function scrollIlluminatorPanelToSpan(container, span) {
  if (!container || !span || !container.contains(span)) return;
  var cRect = container.getBoundingClientRect();
  var sRect = span.getBoundingClientRect();
  var targetTop = container.scrollTop + (sRect.top - cRect.top) - (container.clientHeight - sRect.height) / 2;
  if (targetTop < 0) targetTop = 0;
  var maxTop = container.scrollHeight - container.clientHeight;
  if (targetTop > maxTop) targetTop = maxTop;
  container.scrollTo({ top: targetTop, behavior: 'smooth' });
}
function getIlluminatorTextLength(container) {
  if (!container) return 0;
  var len = 0;
  var walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, null);
  while (walker.nextNode()) len += walker.currentNode.textContent.length;
  return len;
}
function scrollIlluminatorPanelToOffset(container, offset) {
  if (!container || offset < 0) return;
  var len = getIlluminatorTextLength(container);
  if (len <= 0) return;
  var ratio = Math.max(0, Math.min(offset / len, 1));
  var maxTop = Math.max(container.scrollHeight - container.clientHeight, 0);
  container.scrollTop = ratio * maxTop;
}
function scrollIlluminatorPanelsAfterHighlight(tid, spansEng, spansRus, offsetEng, offsetRus) {
  var containerEng = document.getElementById('doc-text-eng-' + tid);
  var containerRus = document.getElementById('doc-text-rus-' + tid);
  if (!containerEng || !containerRus) return;
  if (spansEng.length > 0) scrollIlluminatorPanelToSpan(containerEng, spansEng[0]);
  else if (placesNavOffset(offsetEng) >= 0) scrollIlluminatorPanelToOffset(containerEng, placesNavOffset(offsetEng));
  if (spansRus.length > 0) scrollIlluminatorPanelToSpan(containerRus, spansRus[0]);
  else if (placesNavOffset(offsetRus) >= 0) scrollIlluminatorPanelToOffset(containerRus, placesNavOffset(offsetRus));
}
function clearIlluminatorRangeMarks(marks) {
  if (!marks || !marks.length) return;
  marks.forEach(function(mark) {
    if (!mark || !mark.parentNode) return;
    var parent = mark.parentNode;
    parent.replaceChild(document.createTextNode(mark.textContent || ''), mark);
    if (parent.normalize) parent.normalize();
  });
}
function clearPlacesMapHighlights(tid) {
  var stash = window.__illuminatorPlaceMarks && window.__illuminatorPlaceMarks[tid];
  if (!stash) return;
  clearIlluminatorRangeMarks(stash.eng || []);
  clearIlluminatorRangeMarks(stash.rus || []);
  delete window.__illuminatorPlaceMarks[tid];
}
function stashPlacesMapHighlights(tid, spansEng, spansRus) {
  if (!window.__illuminatorPlaceMarks) window.__illuminatorPlaceMarks = {};
  clearPlacesMapHighlights(tid);
  window.__illuminatorPlaceMarks[tid] = { eng: spansEng || [], rus: spansRus || [] };
}
function showTaxonomyDefinitionPopover(taxonomyId, anchorEl) {
  if (!taxonomyId || !anchorEl) return;
  var info = (typeof TAXONOMY_DEFINITIONS !== 'undefined' && TAXONOMY_DEFINITIONS) ? TAXONOMY_DEFINITIONS[taxonomyId] : null;
  var pop = document.getElementById('term-definition-popover');
  if (!pop) {
    pop = document.createElement('div');
    pop.id = 'term-definition-popover';
    pop.className = 'term-definition-popover';
    pop.style.display = 'none';
    document.body.appendChild(pop);
  }
  var label = info && info.label ? info.label : taxonomyId;
  var desc = info && info.description ? info.description : '';
  var examples = info && info.examples ? info.examples : '';
  var purposeLbl = (typeof t === 'function' ? t('glossary_purpose_label') : 'Purpose:');
  var examplesLbl = (typeof t === 'function' ? t('glossary_examples_label') : 'Examples:');
  var noDef = (typeof t === 'function' ? t('no_definition') : 'No definition available');
  var html = '<div class="term-def-title">' + escapeHtmlLS(label) + '</div>';
  if (desc) html += '<div class="term-def-section"><div class="term-def-label">' + purposeLbl + '</div><div>' + escapeHtmlLS(desc) + '</div></div>';
  if (examples) html += '<div class="term-def-section"><div class="term-def-label">' + examplesLbl + '</div><div style="font-style:italic;">' + escapeHtmlLS(examples) + '</div></div>';
  if (!desc && !examples) html += '<div class="term-def-fallback">' + escapeHtmlLS(noDef) + '</div>';
  pop.innerHTML = html;
  pop.style.display = 'block';
  var rect = anchorEl.getBoundingClientRect();
  pop.style.left = Math.max(8, Math.min(rect.left, window.innerWidth - pop.offsetWidth - 8)) + 'px';
  pop.style.top = (rect.bottom + 6) + 'px';
  var closePop = function(ev) {
    if (ev && ev.target && (pop.contains(ev.target) || (anchorEl.contains && anchorEl.contains(ev.target)))) return;
    pop.style.display = 'none';
    document.removeEventListener('click', closePop);
    document.removeEventListener('keydown', escClose);
  };
  var escClose = function(ev) {
    if (ev.key === 'Escape') {
      pop.style.display = 'none';
      document.removeEventListener('click', closePop);
      document.removeEventListener('keydown', escClose);
    }
  };
  setTimeout(function() { document.addEventListener('click', closePop); document.addEventListener('keydown', escClose); }, 0);
}
function hexToRgba(hex, a) {
  if (!hex || hex.indexOf('rgb') === 0) return hex || 'transparent';
  hex = hex.replace('#', '');
  if (hex.length === 3) hex = hex[0]+hex[0]+hex[1]+hex[1]+hex[2]+hex[2];
  var r = parseInt(hex.substr(0,2), 16), g = parseInt(hex.substr(2,2), 16), b = parseInt(hex.substr(4,2), 16);
  return 'rgba(' + r + ',' + g + ',' + b + ',' + (a !== undefined ? a : 1) + ')';
}
var framingColourFallback = { 'Action-Focused Language': '#9333ea', 'Ideological Phrasing (Normalizing)': '#ca8a04', 'Generic / Neutral Language': '#15803d', 'Generic / Neutral': '#15803d', 'Institutional / Bureaucratic Lingo': '#2563eb', 'Ideological Framing (Discrediting)': '#dc2626' };
function resolveFramingColour(fram, attrColour) {
  fram = (fram || '').trim();
  if (!fram) return (attrColour && attrColour !== '#333' && attrColour !== '#333333') ? attrColour : '#333';
  if (framingColourFallback[fram]) return framingColourFallback[fram];
  var lower = fram.toLowerCase();
  for (var k in framingColourFallback) { if (k.toLowerCase() === lower) return framingColourFallback[k]; }
  if (fram.indexOf('Action-Focused') !== -1) return '#9333ea';
  if (lower.indexOf('generic') !== -1 && lower.indexOf('neutral') !== -1) return '#15803d';
  return (attrColour && attrColour !== '#333' && attrColour !== '#333333') ? attrColour : '#333';
}
function canonicalFramingOption(fram) {
  if (!fram) return fram;
  var t = ('' + fram).trim();
  var lower = t.toLowerCase();
  if (lower === 'generic / neutral' || lower === 'generic / neutral language' || lower === 'generic') return 'Generic / Neutral Language';
  return t;
}
function framingMatch(spanFram, filterVal) {
  if (!filterVal || filterVal === 'All') return true;
  spanFram = canonicalFramingOption((spanFram || '').trim());
  var f = canonicalFramingOption((filterVal || '').trim());
  if (!spanFram && !f) return true;
  if (spanFram === f) return true;
  if (spanFram.toLowerCase() === f.toLowerCase()) return true;
  var genericNeutral = ['generic / neutral', 'generic / neutral language', 'generic'];
  var spanLower = spanFram.toLowerCase();
  var filterLower = f.toLowerCase();
  if (genericNeutral.indexOf(spanLower) !== -1 && genericNeutral.indexOf(filterLower) !== -1) return true;
  return false;
}
function canonicalCategoryOption(cat) {
  if (cat == null || cat === '') return '';
  var t = ('' + cat).trim();
  if (!t) return '';
  if (typeof CATEGORY_LABEL_REDIRECT !== 'undefined' && CATEGORY_LABEL_REDIRECT[t]) return CATEGORY_LABEL_REDIRECT[t];
  return t;
}
function categoryMatch(spanCat, filterVal) {
  if (!filterVal || filterVal === 'All') return true;
  var sc = canonicalCategoryOption((spanCat || '').trim());
  var fc = canonicalCategoryOption((filterVal || '').trim());
  if (!sc && !fc) return true;
  if (sc === fc) return true;
  if (sc.toLowerCase() === fc.toLowerCase()) return true;
  return false;
}
function illuminatorFilterIsActive(catFilter, framFilter, search) {
  if (search) return true;
  var c = catFilter != null ? String(catFilter).trim() : '';
  var f = framFilter != null ? String(framFilter).trim() : '';
  return !!(c && c !== 'All') || !!(f && f !== 'All');
}
function evaluateSegmentFilters(seg, search, catFilter, framFilter, colourBy) {
  var cat = seg.cat || '', fram = seg.fram || '', humanCat = seg.humanCat || '', humanFram = seg.humanFram || '';
  var bothMatch = categoryMatch(cat, humanCat) && framingMatch(fram, humanFram);
  var effCat = colourBy === 'human' ? humanCat : cat;
  var effFram = colourBy === 'human' ? humanFram : fram;
  var eng = (seg.entryEng || '').toLowerCase();
  var rus = (seg.entryRus || '').toLowerCase();
  var panel = (seg.text || '').toLowerCase();
  /* Visibility: match either language so users can find a row from EN or RU query. */
  var passSearch = !search || eng.indexOf(search) !== -1 || rus.indexOf(search) !== -1 || panel.indexOf(search) !== -1;
  /* Highlight only text that actually appears in this panel (avoid yellow on RU when only EN matched). */
  var passSearchInPanel = !search || panel.indexOf(search) !== -1;
  /* Visibility: when tinting by Both, match if either human or AI label fits (align with comparison table). */
  var passCat = !catFilter || catFilter === 'All' || (
    colourBy === 'both'
      ? (categoryMatch(cat, catFilter) || categoryMatch(humanCat, catFilter))
      : categoryMatch(effCat, catFilter)
  );
  var passFram = !framFilter || framFilter === 'All' || (
    colourBy === 'both'
      ? (framingMatch(fram, framFilter) || framingMatch(humanFram, framFilter))
      : framingMatch(effFram, framFilter)
  );
  var visible = passSearch && passCat && passFram;
  var useCatHighlight = catFilter !== '' && (catFilter === 'All' || (colourBy === 'both' ? (bothMatch && categoryMatch(cat, catFilter)) : categoryMatch(effCat, catFilter)));
  var useFramColour = framFilter !== '' && (framFilter === 'All' || (colourBy === 'both' ? (bothMatch && framingMatch(fram, framFilter)) : framingMatch(effFram, framFilter)));
  var catCol = seg.catCol || '#333', framCol = seg.framCol || '#333';
  if (colourBy === 'human') { catCol = seg.humanCatCol || catCol; framCol = seg.humanFramCol || framCol; }
  return { visible: visible, useCatHighlight: useCatHighlight, useFramColour: useFramColour, catCol: catCol, framCol: framCol, passSearch: passSearch, passSearchInPanel: passSearchInPanel };
}
function destroyAllDocVizChartsForSuffix(suffix) {
  var prefix = 'doc:' + suffix + ':';
  Object.keys(vizChartInstances).forEach(function(k) {
    if (k.indexOf(prefix) !== 0) return;
    var ch = vizChartInstances[k];
    if (ch && typeof ch.destroy === 'function') { try { ch.destroy(); } catch(e) {} }
    vizChartInstances[k] = null;
  });
}
function docExperimentStorageKey(docId) {
  return 'vozmezdie_doc_exp_' + docId;
}
function getDocExperimentIndex(docId) {
  var idx = 0;
  try {
    idx = parseInt(sessionStorage.getItem(docExperimentStorageKey(docId)) || '0', 10) || 0;
  } catch (e) {}
  if (idx !== 1) idx = 0;
  return idx;
}
function setDocExperimentIndex(docId, idx) {
  if (idx !== 1) idx = 0;
  try { sessionStorage.setItem(docExperimentStorageKey(docId), String(idx)); } catch (e) {}
}
function docTextExperimentStorageKey(docId) {
  return 'vozmezdie_doc_text_exp_' + docId;
}
function getDocTextExperimentIndex(docId) {
  var raw = null;
  try { raw = sessionStorage.getItem(docTextExperimentStorageKey(docId)); } catch (e) {}
  /* Until doc-text storage exists (upgrade path), match table preference */
  if (raw === null || raw === '') return getDocExperimentIndex(docId);
  var idx = parseInt(raw, 10) || 0;
  if (idx !== 1) idx = 0;
  return idx;
}
function setDocTextExperimentIndex(docId, idx) {
  if (idx !== 1) idx = 0;
  try { sessionStorage.setItem(docTextExperimentStorageKey(docId), String(idx)); } catch (e) {}
}
function getComparisonTbodyForRun(tid, idx) {
  var tab = document.getElementById('tab-' + tid);
  if (tab && tab.getAttribute('data-comparison-dual') === '1') {
    if (idx !== 1) idx = 0;
    return document.getElementById('table-' + tid + '-run-' + idx);
  }
  return document.getElementById('table-' + tid);
}
function getActiveComparisonTbody(tid) {
  return getComparisonTbodyForRun(tid, getDocExperimentIndex(tid));
}
/** Analysis by: Human, AI, and Both on human-segmented passages. */
function updateDocumentColourByOptionsForRun(docId, runIdx) {
  var sel = document.getElementById('doc-colour-by-' + docId);
  if (!sel) return;
  var optLlm = sel.querySelector('option[value="llm"]');
  var optHum = sel.querySelector('option[value="human"]');
  var optBoth = sel.querySelector('option[value="both"]');
  if (optLlm) optLlm.disabled = false;
  if (optHum) optHum.disabled = false;
  if (optBoth) optBoth.disabled = false;
  if (sel.value !== 'llm' && sel.value !== 'human' && sel.value !== 'both') sel.value = 'llm';
  sel.setAttribute('data-ai-run-active', '0');
}
function syncDocumentComparisonRun(docId, idx) {
  if (idx !== 1) idx = 0;
  var tab = document.getElementById('tab-' + docId);
  if (!tab || tab.getAttribute('data-comparison-dual') !== '1') return;
  setDocExperimentIndex(docId, idx);
  var hs0 = document.getElementById('hidden-stats-' + docId + '-run-0');
  var hs1 = document.getElementById('hidden-stats-' + docId + '-run-1');
  if (hs0) hs0.style.display = idx === 0 ? '' : 'none';
  if (hs1) hs1.style.display = idx === 1 ? '' : 'none';
  var bundle = document.getElementById('comparison-runs-' + docId);
  var main = document.getElementById('comparison-export-' + docId);
  if (bundle && main) {
    try {
      var cp = JSON.parse(bundle.textContent);
      main.textContent = JSON.stringify(cp.runs[idx]);
    } catch(e3) {}
  }
  tab.querySelectorAll('.doc-viz-experiment-select').forEach(function(sel) {
    sel.value = String(idx);
  });
  if (typeof applyComparisonTableFilters === 'function') applyComparisonTableFilters(docId);
  syncDocVizForDocument(docId, idx);
}
function initPerDocumentExperimentUIs() {
  document.querySelectorAll('.tab-content[data-comparison-dual="1"]').forEach(function(tab) {
    var tid = tab.id.replace(/^tab-/, '');
    if (!tid || tid === 'home' || tid === 'intro') return;
    syncDocumentComparisonRun(tid, getDocExperimentIndex(tid));
    if (typeof updateDocumentColourByOptionsForRun === 'function') updateDocumentColourByOptionsForRun(tid, 0);
  });
}
function syncDocVizForDocument(docId, idx) {
  if (idx !== 1) idx = 0;
  document.querySelectorAll('[data-doc-viz-root]').forEach(function(root) {
    if ((root.getAttribute('data-report-doc-id') || '') !== docId) return;
    var sfx = root.getAttribute('data-doc-viz-root');
    if (!sfx) return;
    var jsonEl = document.getElementById('viz-data-' + sfx);
    if (!jsonEl) return;
    var rawTop;
    try { rawTop = JSON.parse(jsonEl.textContent); } catch(e) { return; }
    if (!rawTop.vizMultiMode || !rawTop.vizExperiments || rawTop.vizExperiments.length < 2) return;
    destroyAllDocVizChartsForSuffix(sfx);
    var ex = rawTop.vizExperiments[idx];
    if (!ex) return;
    var hm = root.querySelector('.doc-viz-heatmap-mount');
    if (hm && ex.heatmapHtml) hm.innerHTML = ex.heatmapHtml;
    var plw = root.querySelector('.doc-viz-places-embed-wrap');
    if (plw && ex.placesEmbedHtml != null) plw.innerHTML = ex.placesEmbedHtml;
    root.removeAttribute('data-doc-viz-inited');
    var det = root.closest('details.doc-viz-details');
    if (det && det.open && typeof initDocViz === 'function') initDocViz(root);
  });
}
function buildDocumentTextView(tid, comparisonRun) {
  var tabEl = document.getElementById('tab-' + tid);
  if (!tabEl) return;
  var containerEng = document.getElementById('doc-text-eng-' + tid);
  var containerRus = document.getElementById('doc-text-rus-' + tid);
  if (!containerEng || !containerRus) return;
  // Server-rendered illuminators already contain .doc-entry spans, so the
  // client-side span-building loop below is skipped via hasPreFilled. We must
  // NOT return early here: the filter dropdowns and their change handlers are
  // wired at the end of this function and are needed in server-full-text mode too.
  var tbody = comparisonTbodyForHighlight(tid, comparisonRun);
  var catSelect = tabEl.querySelector('select.document-category-filter');
  var framSelect = tabEl.querySelector('select.document-framing-filter');
  var rows = tbody ? tbody.querySelectorAll('tr') : [];
  var hasPreFilled = containerEng.children.length > 0;
  if (!hasPreFilled && tbody) {
    var catFilter = catSelect ? catSelect.value : '';
    var framFilter = framSelect ? framSelect.value : '';
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      var tds = row.querySelectorAll('td');
      var layout = row.getAttribute('data-table-layout') || 'standard';
      if (layout === 'preliminary-b' && tds.length < 7) continue;
      if (layout !== 'preliminary-b' && tds.length < 5) continue;
      var eng = '';
      var rus = '';
      var daEng = row.getAttribute('data-entry-eng');
      var daRus = row.getAttribute('data-entry-rus');
      if (daEng !== null && daRus !== null) {
        eng = String(daEng).trim();
        rus = String(daRus).trim();
      } else {
        eng = (tds[1] && tds[1].textContent) ? tds[1].textContent.trim() : '';
        rus = (tds[2] && tds[2].textContent) ? tds[2].textContent.trim() : '';
      }
      var catIdx = layout === 'preliminary-b' ? 2 : 3;
      var framIdx = layout === 'preliminary-b' ? 3 : 4;
      var catCell = tds[catIdx], framCell = tds[framIdx];
      var catText = canonicalCategoryOption(row.getAttribute('data-llm-category') || '');
      var humanCatText = canonicalCategoryOption(row.getAttribute('data-human-category') || '');
      var framText = canonicalFramingOption(row.getAttribute('data-llm-framing') || '');
      var humanFramText = canonicalFramingOption(row.getAttribute('data-human-framing') || '');
      var catColor = row.getAttribute('data-llm-category-colour') || '#333';
      var humanCatColor = row.getAttribute('data-human-category-colour') || '#333';
      var framColor = row.getAttribute('data-llm-framing-colour') || '#333';
      var humanFramColor = row.getAttribute('data-human-framing-colour') || '#333';
      if (!row.getAttribute('data-llm-category-colour') && catCell) {
        var catSpans = catCell.querySelectorAll('span[style*="color"]');
        var llmCatSpan = catSpans[0] || null;
        var humanCatSpan = catSpans.length >= 2 ? catSpans[1] : catSpans[0];
        if (!catText && llmCatSpan) catText = canonicalCategoryOption(llmCatSpan.textContent.trim());
        if (!humanCatText && humanCatSpan) humanCatText = canonicalCategoryOption(humanCatSpan.textContent.trim());
        if (llmCatSpan && llmCatSpan.style.color) catColor = llmCatSpan.style.color;
        if (humanCatSpan && humanCatSpan.style.color) humanCatColor = humanCatSpan.style.color;
      }
      if (!row.getAttribute('data-llm-framing-colour') && framCell) {
        var framSpans = framCell.querySelectorAll('span[style*="color"]');
        var llmFramSpan = framSpans[0] || null;
        var humanFramSpan = framSpans.length >= 2 ? framSpans[1] : framSpans[0];
        if (!framText && llmFramSpan) framText = canonicalFramingOption(llmFramSpan.textContent.trim());
        if (!humanFramText && humanFramSpan) humanFramText = canonicalFramingOption(humanFramSpan.textContent.trim());
        if (llmFramSpan && llmFramSpan.style.color) framColor = llmFramSpan.style.color;
        if (humanFramSpan && humanFramSpan.style.color) humanFramColor = humanFramSpan.style.color;
      }
      framColor = (framText && typeof resolveFramingColour === 'function') ? resolveFramingColour(framText, framColor) : framColor;
      humanFramColor = (humanFramText && typeof resolveFramingColour === 'function') ? resolveFramingColour(humanFramText, humanFramColor) : humanFramColor;
      var spanEng = document.createElement('span');
      spanEng.className = 'doc-entry';
      spanEng.textContent = eng;
      spanEng.setAttribute('data-entry-eng', eng);
      spanEng.setAttribute('data-entry-rus', rus);
      spanEng.setAttribute('data-category', catText);
      spanEng.setAttribute('data-framing', framText);
      spanEng.setAttribute('data-category-colour', catColor);
      spanEng.setAttribute('data-framing-colour', framColor);
      spanEng.setAttribute('data-human-category', humanCatText);
      spanEng.setAttribute('data-human-framing', humanFramText);
      spanEng.setAttribute('data-human-category-colour', humanCatColor);
      spanEng.setAttribute('data-human-framing-colour', humanFramColor);
      var rowIndexAttr = row.getAttribute('data-row-index');
      spanEng.setAttribute('data-row-index', (rowIndexAttr !== null && rowIndexAttr !== '') ? rowIndexAttr : String(i));
      var useCatColour = catFilter !== '' && (catFilter === 'All' || (typeof categoryMatch === 'function' && categoryMatch(catText, catFilter)));
      var useFramColour = (framFilter === 'All' || (framFilter !== '' && typeof framingMatch === 'function' && framingMatch(framText, framFilter)));
      if (useCatColour) { spanEng.style.backgroundColor = hexToRgba(catColor, 0.28); } else { spanEng.style.backgroundColor = ''; }
      if (useFramColour) { spanEng.style.color = framColor; } else { spanEng.style.color = '#333'; }
      var spanRus = document.createElement('span');
      spanRus.className = 'doc-entry';
      spanRus.textContent = rus;
      spanRus.setAttribute('data-entry-eng', eng);
      spanRus.setAttribute('data-entry-rus', rus);
      spanRus.setAttribute('data-category', catText);
      spanRus.setAttribute('data-framing', framText);
      spanRus.setAttribute('data-category-colour', catColor);
      spanRus.setAttribute('data-framing-colour', framColor);
      spanRus.setAttribute('data-human-category', humanCatText);
      spanRus.setAttribute('data-human-framing', humanFramText);
      spanRus.setAttribute('data-human-category-colour', humanCatColor);
      spanRus.setAttribute('data-human-framing-colour', humanFramColor);
      spanRus.setAttribute('data-row-index', (rowIndexAttr !== null && rowIndexAttr !== '') ? rowIndexAttr : String(i));
      if (useCatColour) { spanRus.style.backgroundColor = hexToRgba(catColor, 0.28); } else { spanRus.style.backgroundColor = ''; }
      if (useFramColour) { spanRus.style.color = framColor; } else { spanRus.style.color = '#333'; }
      containerEng.appendChild(spanEng);
      var gapEng = document.createElement('span');
      gapEng.className = 'doc-entry doc-gap';
      gapEng.textContent = ' ';
      gapEng.setAttribute('data-category', ''); gapEng.setAttribute('data-framing', '');
      gapEng.setAttribute('data-entry-eng', ''); gapEng.setAttribute('data-entry-rus', '');
      gapEng.setAttribute('data-category-colour', '#333'); gapEng.setAttribute('data-framing-colour', '#333');
      gapEng.setAttribute('data-human-category', ''); gapEng.setAttribute('data-human-framing', '');
      gapEng.setAttribute('data-human-category-colour', '#333'); gapEng.setAttribute('data-human-framing-colour', '#333');
      containerEng.appendChild(gapEng);
      containerRus.appendChild(spanRus);
      var gapRus = document.createElement('span');
      gapRus.className = 'doc-entry doc-gap';
      gapRus.textContent = ' ';
      gapRus.setAttribute('data-category', ''); gapRus.setAttribute('data-framing', '');
      gapRus.setAttribute('data-entry-eng', ''); gapRus.setAttribute('data-entry-rus', '');
      gapRus.setAttribute('data-category-colour', '#333'); gapRus.setAttribute('data-framing-colour', '#333');
      gapRus.setAttribute('data-human-category', ''); gapRus.setAttribute('data-human-framing', '');
      gapRus.setAttribute('data-human-category-colour', '#333'); gapRus.setAttribute('data-human-framing-colour', '#333');
      containerRus.appendChild(gapRus);
    }
  }
  /* Dropdown options always from taxonomy (Phase A); no table/span-derived collection needed. */
  var noneOpt = document.createElement('option');
  noneOpt.value = '';
  noneOpt.textContent = (typeof t === 'function' ? t('none') : 'None');
  var allCatOpt = document.createElement('option');
  allCatOpt.value = 'All';
  allCatOpt.textContent = (typeof t === 'function' ? t('all') : 'All');
  while (catSelect.options.length > 0) catSelect.remove(0);
  catSelect.appendChild(noneOpt);
  catSelect.appendChild(allCatOpt);
  var catList = (typeof TAXONOMY_ALL_CATEGORIES !== 'undefined' && TAXONOMY_ALL_CATEGORIES.length) ? TAXONOMY_ALL_CATEGORIES : [];
  for (var ci = 0; ci < catList.length; ci++) {
    var c = catList[ci];
    var opt = document.createElement('option');
    opt.value = c;
    opt.textContent = c;
    catSelect.appendChild(opt);
  }
  var noneFram = document.createElement('option');
  noneFram.value = '';
  noneFram.textContent = (typeof t === 'function' ? t('none') : 'None');
  var allFramOpt = document.createElement('option');
  allFramOpt.value = 'All';
  allFramOpt.textContent = (typeof t === 'function' ? t('all') : 'All');
  while (framSelect.options.length > 0) framSelect.remove(0);
  framSelect.appendChild(noneFram);
  framSelect.appendChild(allFramOpt);
  var framList = (typeof TAXONOMY_ALL_FRAMINGS !== 'undefined' && TAXONOMY_ALL_FRAMINGS.length) ? TAXONOMY_ALL_FRAMINGS : [];
  var framSeen = {};
  for (var fi = 0; fi < framList.length; fi++) {
    var f = typeof canonicalFramingOption === 'function' ? canonicalFramingOption(framList[fi]) : framList[fi];
    if (framSeen[f]) continue;
    framSeen[f] = true;
    var opt = document.createElement('option');
    opt.value = f;
    opt.textContent = f;
    framSelect.appendChild(opt);
  }
  var filterHandler = function() { applyDocumentSearchAndFilter(tid); };
  var searchInput = document.getElementById('doc-search-' + tid);
  var colourByEl = document.getElementById('doc-colour-by-' + tid);
  if (colourByEl) {
    colourByEl.onchange = function() { applyDocumentSearchAndFilter(tid); };
  }
  if (catSelect) { catSelect.removeEventListener('change', filterHandler); catSelect.addEventListener('change', filterHandler); }
  if (framSelect) { framSelect.removeEventListener('change', filterHandler); framSelect.addEventListener('change', filterHandler); }
  if (searchInput) { searchInput.removeEventListener('input', filterHandler); searchInput.addEventListener('input', filterHandler); }
  var docTextView = tabEl.querySelector('.document-text-view');
  if (docTextView) {
    var detailsEl = docTextView.closest('details');
    if (detailsEl && !detailsEl.hasAttribute('data-filter-listener')) {
      detailsEl.setAttribute('data-filter-listener', '1');
      detailsEl.addEventListener('toggle', function() { if (detailsEl.open) applyDocumentSearchAndFilter(tid); });
    }
  }
}
function wrapOrphanTextNodes(container) {
  if (!container) return;
  var toWrap = [];
  for (var i = 0; i < container.childNodes.length; i++) {
    var n = container.childNodes[i];
    if (n.nodeType === 3 && n.textContent.trim()) toWrap.push(n);
  }
  toWrap.forEach(function(textNode) {
    var span = document.createElement('span');
    span.className = 'doc-entry doc-gap';
    span.setAttribute('data-category', ''); span.setAttribute('data-framing', '');
    span.setAttribute('data-entry-eng', ''); span.setAttribute('data-entry-rus', '');
    span.setAttribute('data-category-colour', '#333'); span.setAttribute('data-framing-colour', '#333');
    span.setAttribute('data-human-category', ''); span.setAttribute('data-human-framing', '');
    span.setAttribute('data-human-category-colour', '#333'); span.setAttribute('data-human-framing-colour', '#333');
    span.textContent = textNode.textContent;
    textNode.parentNode.replaceChild(span, textNode);
  });
}
/** Replace span contents with plain text + optional <mark> around each case-insensitive substring hit. */
function fillDocEntrySearchMarks(el, plain, searchLower) {
  while (el.firstChild) el.removeChild(el.firstChild);
  if (!plain) return;
  var q = searchLower || '';
  if (!q) {
    el.appendChild(document.createTextNode(plain));
    return;
  }
  var lower = plain.toLowerCase();
  var qlen = q.length;
  if (qlen === 0 || lower.indexOf(q) === -1) {
    el.appendChild(document.createTextNode(plain));
    return;
  }
  var pos = 0;
  while (pos < plain.length) {
    var idx = lower.indexOf(q, pos);
    if (idx === -1) {
      el.appendChild(document.createTextNode(plain.slice(pos)));
      break;
    }
    if (idx > pos) el.appendChild(document.createTextNode(plain.slice(pos, idx)));
    var mk = document.createElement('mark');
    mk.className = 'doc-search-hit';
    mk.appendChild(document.createTextNode(plain.slice(idx, idx + qlen)));
    el.appendChild(mk);
    pos = idx + qlen;
  }
}
function refreshCyrillicKeyboardLabels(kbd) {
  if (!kbd) return;
  var caps = kbd.getAttribute('data-caps-on') === '1';
  kbd.querySelectorAll('.cyr-key-ins[data-base]').forEach(function(btn) {
    var base = btn.getAttribute('data-base');
    if (base === null) return;
    if (base === ' ') {
      btn.textContent = typeof t === 'function' ? t('cyrillic_key_space') : 'Space';
      return;
    }
    if (base.length !== 1) return;
    var lo = base.toLowerCase();
    btn.textContent = caps ? lo.toUpperCase() : lo;
  });
  var capBtn = kbd.querySelector('.cyr-key-caps');
  if (capBtn) capBtn.classList.toggle('active', caps);
  var shBtn = kbd.querySelector('.cyr-key-shift');
  if (shBtn) shBtn.classList.toggle('active', kbd.getAttribute('data-shift-next') === '1');
}
function refreshAllCyrillicKeyboards() {
  document.querySelectorAll('.cyrillic-keyboard').forEach(refreshCyrillicKeyboardLabels);
}
function closeAllCyrillicKeyboardPopups() {
  document.querySelectorAll('.cyrillic-keyboard-popup-wrap.is-open').forEach(function(w) {
    w.classList.remove('is-open');
    w.setAttribute('aria-hidden', 'true');
  });
}
var activeCyrillicInputByTab = {};
function openCyrillicKeyboardPopup(tid) {
  var wrap = document.getElementById('cyrillic-popup-' + tid);
  if (!wrap) return;
  closeAllCyrillicKeyboardPopups();
  wrap.classList.add('is-open');
  wrap.setAttribute('aria-hidden', 'false');
  var kbd = wrap.querySelector('.cyrillic-keyboard');
  if (kbd) refreshCyrillicKeyboardLabels(kbd);
}
function getSearchInputForCyrillicTab(tid) {
  if (tid === 'glossary') return document.getElementById('glossary-search');
  var tracked = activeCyrillicInputByTab[tid];
  if (tracked && document.body.contains(tracked)) return tracked;
  return document.getElementById('doc-search-' + tid);
}
function notifyCyrillicSearchChanged(tid) {
  if (tid === 'glossary') { if (typeof applyGlossaryFilters === 'function') applyGlossaryFilters(); return; }
  var el = activeCyrillicInputByTab[tid];
  if (el && el.id && el.id.indexOf('table-search-') === 0) {
    applyComparisonTableFilters(tid);
    return;
  }
  applyDocumentSearchAndFilter(tid);
}
function effectiveCyrillicChar(kbd, baseRaw) {
  var base = baseRaw != null ? String(baseRaw) : '';
  if (base === ' ') return ' ';
  if (base.length !== 1) return base;
  var caps = kbd.getAttribute('data-caps-on') === '1';
  var shiftNext = kbd.getAttribute('data-shift-next') === '1';
  var upper = caps !== shiftNext;
  if (shiftNext) kbd.setAttribute('data-shift-next', '0');
  var lo = base.toLowerCase();
  var ch = upper ? lo.toUpperCase() : lo;
  refreshCyrillicKeyboardLabels(kbd);
  return ch;
}
function applyDocumentSearchAndFilter(tid) {
  var containerEng = document.getElementById('doc-text-eng-' + tid);
  var containerRus = document.getElementById('doc-text-rus-' + tid);
  if (!containerEng || !containerRus) return;
  wrapOrphanTextNodes(containerEng);
  wrapOrphanTextNodes(containerRus);
  var searchEl = document.getElementById('doc-search-' + tid);
  var catEl = document.getElementById('doc-cat-' + tid);
  var framEl = document.getElementById('doc-fram-' + tid);
  var colourByEl = document.getElementById('doc-colour-by-' + tid);
  var colourBy = (colourByEl && colourByEl.value) ? colourByEl.value : 'llm';
  if (colourBy !== 'llm' && colourBy !== 'human' && colourBy !== 'both') colourBy = 'llm';
  var search = (searchEl && searchEl.value) ? searchEl.value.trim().toLowerCase() : '';
  var catFilter = catEl ? catEl.value : '';
  var framFilter = framEl ? framEl.value : '';
  var hasFilter = illuminatorFilterIsActive(catFilter, framFilter, search);
  containerEng.classList.toggle('filter-active', hasFilter);
  containerRus.classList.toggle('filter-active', hasFilter);
  function applyToSpan(el) {
    var cat = el.getAttribute('data-category') || '', fram = el.getAttribute('data-framing') || '';
    var entryEng = el.getAttribute('data-entry-eng') || '';
    var entryRus = el.getAttribute('data-entry-rus') || '';
    var panelPlain = el.textContent || '';
    var seg = {
      text: panelPlain,
      entryEng: entryEng, entryRus: entryRus,
      cat: cat, fram: fram,
      humanCat: el.getAttribute('data-human-category') || '',
      humanFram: el.getAttribute('data-human-framing') || '',
      catCol: el.getAttribute('data-category-colour') || '#333',
      framCol: typeof resolveFramingColour === 'function' ? resolveFramingColour(fram, el.getAttribute('data-framing-colour') || '#333') : (el.getAttribute('data-framing-colour') || '#333'),
      humanCatCol: el.getAttribute('data-human-category-colour') || '#333',
      humanFramCol: typeof resolveFramingColour === 'function' ? resolveFramingColour(el.getAttribute('data-human-framing') || '', el.getAttribute('data-human-framing-colour') || '#333') : (el.getAttribute('data-human-framing-colour') || '#333')
    };
    var r = evaluateSegmentFilters(seg, search, catFilter, framFilter, colourBy);
    var isMatch = hasFilter && r.visible;
    el.style.backgroundColor = r.useCatHighlight ? hexToRgba(r.catCol, 0.28) : '';
    if (hasFilter) {
      if (isMatch) {
        el.style.setProperty('color', r.useFramColour ? r.framCol : '#333', 'important');
        el.classList.add('filter-match');
        el.classList.remove('dimmed');
      } else {
        el.style.removeProperty('color');
        el.classList.remove('filter-match');
        el.classList.add('dimmed');
      }
    } else {
      el.style.setProperty('color', r.useFramColour ? r.framCol : '#333', 'important');
      el.classList.remove('filter-match');
      el.classList.remove('dimmed');
    }
    var hlQuery = (search && r.passSearchInPanel) ? search : '';
    fillDocEntrySearchMarks(el, panelPlain, hlQuery);
  }
  containerEng.querySelectorAll('.doc-entry').forEach(applyToSpan);
  containerRus.querySelectorAll('.doc-entry').forEach(applyToSpan);
}
function applyComparisonTableFilters(tid) {
  var tbody = getActiveComparisonTbody(tid);
  if (!tbody) return;
  var searchEl = document.getElementById('table-search-' + tid);
  var catEl = document.getElementById('table-cat-' + tid);
  var framEl = document.getElementById('table-fram-' + tid);
  var search = (searchEl && searchEl.value) ? (searchEl.value || '').trim().toLowerCase() : '';
  var catFilter = (catEl && catEl.value) ? (catEl.value || '').trim() : '';
  var framFilter = (framEl && framEl.value) ? (framEl.value || '').trim() : '';
  var rows = tbody.querySelectorAll('tr');
  for (var i = 0; i < rows.length; i++) {
    var row = rows[i];
    var section = (row.getAttribute('data-section') || '').toLowerCase();
    var entryEng = (row.getAttribute('data-entry-eng') || '').toLowerCase();
    var entryRus = (row.getAttribute('data-entry-rus') || '').toLowerCase();
    var context = (row.getAttribute('data-context') || '').toLowerCase();
    var llmCat = row.getAttribute('data-llm-category') || '';
    var humanCat = row.getAttribute('data-human-category') || '';
    var llmFram = row.getAttribute('data-llm-framing') || '';
    var humanFram = row.getAttribute('data-human-framing') || '';
    var passSearch = !search || section.indexOf(search) !== -1 || entryEng.indexOf(search) !== -1 || entryRus.indexOf(search) !== -1 || context.indexOf(search) !== -1;
    var passCat = !catFilter || (typeof categoryMatch === 'function' && (categoryMatch(llmCat, catFilter) || categoryMatch(humanCat, catFilter)));
    var passFram = !framFilter || (typeof framingMatch === 'function' && (framingMatch(llmFram, framFilter) || framingMatch(humanFram, framFilter)));
    var visible = passSearch && passCat && passFram;
    row.classList.toggle('table-row-hidden', !visible);
  }
}
var ILLUMINATOR_VIGNETTE_LS = 'vozmezdie_illuminator_vignette';
function illuminatorVignettePreference() {
  try {
    var v = localStorage.getItem(ILLUMINATOR_VIGNETTE_LS);
    if (v === '0') return false;
    return true;
  } catch (e) {
    return true;
  }
}
function setIlluminatorVignettePreference(on) {
  try {
    localStorage.setItem(ILLUMINATOR_VIGNETTE_LS, on ? '1' : '0');
  } catch (e) {}
}
function bindIlluminatorVignetteToggles() {
  document.querySelectorAll('.illuminator-vignette-toggle').forEach(function(cb) {
    cb.checked = illuminatorVignettePreference();
    cb.addEventListener('change', function() {
      setIlluminatorVignettePreference(!!cb.checked);
    });
  });
}
function pulseIlluminatorVignette(tid) {
  if (!illuminatorVignettePreference()) return;
  var panels = document.querySelector('#tab-' + tid + ' .document-text-panels');
  if (!panels) {
    var vw = document.querySelector('.document-text-view[data-tab-id="' + tid + '"]');
    if (vw) panels = vw.querySelector('.document-text-panels');
  }
  if (!panels) return;
  panels.classList.remove('illuminator-vignette-pulse');
  void panels.offsetWidth;
  panels.classList.add('illuminator-vignette-pulse');
  window.setTimeout(function() {
    panels.classList.remove('illuminator-vignette-pulse');
  }, 1400);
}
function illuminatorUsesServerFullText(tid) {
  var c = document.getElementById('doc-text-eng-' + tid);
  return !!(c && c.querySelector('.doc-entry[data-has-partner]'));
}
function placesMapNavigateToSegment(docId, rowIndex, entryEng, entryRus, hostDocId, navExtra) {
  navExtra = navExtra || {};
  if (hostDocId) docId = hostDocId;
  if (!docId) return;
  var tabId = 'tab-' + docId;
  if (!document.getElementById(tabId)) return;
  var active = document.querySelector('.tab-content.active');
  var sameTab = active && active.id === tabId;
  if (!sameTab) showTab(tabId);
  var ri = (rowIndex !== null && rowIndex !== undefined && !isNaN(rowIndex)) ? parseInt(rowIndex, 10) : -1;
  var highlightRun = 0;
  var trigger = typeof comparisonRowForHighlight === 'function' ? comparisonRowForHighlight(docId, ri, highlightRun) : null;
  if (!trigger && (entryEng || entryRus || navExtra.place)) {
    entryEng = entryEng || '';
    entryRus = entryRus || '';
    var placeForTrigger = navExtra.place || '';
    trigger = {
      getAttribute: function(name) {
        if (name === 'data-entry-eng') return entryEng;
        if (name === 'data-entry-rus') return entryRus;
        if (name === 'data-place') return placeForTrigger;
        return '';
      }
    };
  }
  if (typeof openDocumentSection === 'function') openDocumentSection(docId, 'text');
  var highlightOpts = {
    preserveText: true,
    comparisonRun: highlightRun,
    fromPlacesMap: true,
    offsetEng: navExtra.offsetEng,
    lengthEng: navExtra.lengthEng,
    offsetRus: navExtra.offsetRus,
    lengthRus: navExtra.lengthRus,
    place: navExtra.place || ''
  };
  var delayMs = sameTab ? 120 : 320;
  setTimeout(function() {
    if (typeof onSectionClickToView === 'function') onSectionClickToView(docId, ri, trigger, highlightOpts);
    var cmpSec = document.getElementById('doc-section-compare-' + docId);
    if (cmpSec && ri >= 0) {
      var cmpRow = null;
      if (typeof getComparisonTbodyForRun === 'function') {
        var tb0 = getComparisonTbodyForRun(docId, 0);
        if (tb0) cmpRow = tb0.querySelector('tr[data-row-index="' + String(ri) + '"]');
      }
      if (!cmpRow && typeof getActiveComparisonTbody === 'function') {
        var tbAct = getActiveComparisonTbody(docId);
        if (tbAct) cmpRow = tbAct.querySelector('tr[data-row-index="' + String(ri) + '"]');
      }
      if (!cmpRow) cmpRow = cmpSec.querySelector('tr[data-row-index="' + String(ri) + '"]');
      if (cmpRow) cmpRow.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }, delayMs);
}
window.placesMapNavigateToSegment = placesMapNavigateToSegment;
if (!window.__placesMapMessageListener) {
  window.__placesMapMessageListener = true;
  window.addEventListener('message', function(ev) {
    var d = ev && ev.data;
    if (!d || d.type !== 'places-map-navigate' || !d.docId) return;
    placesMapNavigateToSegment(d.docId, d.rowIndex, d.entryEng, d.entryRus, d.hostDocId || '', {
      offsetEng: d.offsetEng,
      lengthEng: d.lengthEng,
      offsetRus: d.offsetRus,
      lengthRus: d.lengthRus,
      place: d.place || ''
    });
  });
}
function normalizeIlluminatorEntryText(s) {
  return (s || '')
    .replace(/[\\s\\u00a0\\u2000-\\u200b\\u202f\\u205f\\u3000]+/g, ' ')
    .replace(/[\\u2010-\\u2015\\u2212\\uFE58\\uFE63\\uFF0D]/g, '-')
    .trim();
}
function illuminatorEntryTextsMatch(el, engNorm, rusNorm) {
  if (!engNorm && !rusNorm) return false;
  var e = normalizeIlluminatorEntryText(el.getAttribute('data-entry-eng') || '');
  var r = normalizeIlluminatorEntryText(el.getAttribute('data-entry-rus') || '');
  if (engNorm && e !== engNorm) return false;
  if (rusNorm && r !== rusNorm) return false;
  return true;
}
function comparisonTbodyForHighlight(tid, comparisonRun) {
  if (comparisonRun === 0 || comparisonRun === 1) {
    return typeof getComparisonTbodyForRun === 'function' ? getComparisonTbodyForRun(tid, comparisonRun) : null;
  }
  return typeof getActiveComparisonTbody === 'function' ? getActiveComparisonTbody(tid) : null;
}
function comparisonRowForHighlight(tid, rowIndex, comparisonRun) {
  if (rowIndex === null || rowIndex === undefined || isNaN(rowIndex) || rowIndex < 0) return null;
  var runIdx = (comparisonRun === 0 || comparisonRun === 1) ? comparisonRun : 0;
  var tbody = comparisonTbodyForHighlight(tid, runIdx);
  if (!tbody) return null;
  return tbody.querySelector('tr[data-row-index="' + String(rowIndex) + '"]');
}
function getIlluminatorNavIndex(tid) {
  var el = document.getElementById('illuminator-nav-' + tid);
  if (!el) return null;
  try { return JSON.parse(el.textContent); } catch (e) { return null; }
}
function bilingualRowNav(tid, rowIndex) {
  var nav = getIlluminatorNavIndex(tid);
  if (!nav || !nav.rows) return null;
  if (nav.rows[rowIndex] != null) return nav.rows[rowIndex];
  return nav.rows[String(rowIndex)] || null;
}
function placesNavOffset(v) {
  var n = parseInt(v, 10);
  return (isNaN(n) || n < 0) ? -1 : n;
}
function placesNavLength(v) {
  var n = parseInt(v, 10);
  return (isNaN(n) || n < 0) ? 0 : n;
}
function rowNavSide(rowNav, lang) {
  if (!rowNav) return {};
  if (lang === 'ru' || lang === 'rus') return rowNav.ru || rowNav.rus || {};
  return rowNav.eng || {};
}
function normalizeBilingualPassage(passage) {
  if (!passage) return null;
  var ru = passage.ru || passage.rus || {};
  return {
    alignment_id: passage.alignment_id,
    eng: passage.eng || {},
    ru: ru,
    rus: ru,
    row_index: passage.row_index,
    pair_quality: passage.pair_quality
  };
}
function jsRegexFromPattern(pattern) {
  var src = String(pattern || '');
  if (/[^\\x00-\\x7F]/.test(src)) {
    src = src.replace(/\\w\*/g, '[\\u0400-\\u04FFa-zA-Z0-9_]+')
      .replace(/\\w\+/g, '[\\u0400-\\u04FFa-zA-Z0-9_]+')
      .replace(/\\w/g, '[\\u0400-\\u04FFa-zA-Z0-9_]');
  }
  return src;
}
function regexExecAllNear(re, text, center, maxHits) {
  var hits = [];
  var m;
  var guard = 0;
  var limit = maxHits || 48;
  re.lastIndex = 0;
  while ((m = re.exec(text)) !== null) {
    if (!m[0].length) {
      re.lastIndex++;
      continue;
    }
    hits.push({ index: m.index, end: m.index + m[0].length, len: m[0].length });
    if (hits.length >= limit || ++guard > 5000) break;
    if (re.lastIndex === m.index) re.lastIndex++;
  }
  if (!hits.length) return null;
  var best = hits[0];
  var bestDist = Math.abs(best.index - center);
  for (var i = 1; i < hits.length; i++) {
    var dist = Math.abs(hits[i].index - center);
    if (dist < bestDist) {
      best = hits[i];
      bestDist = dist;
    }
  }
  return { start: best.index, end: best.end };
}
function placeMentionRegexList(placeName) {
  if (!placeName) return [];
  var patterns = (typeof PLACE_MENTION_PATTERNS !== 'undefined' && PLACE_MENTION_PATTERNS)
    ? PLACE_MENTION_PATTERNS[placeName] : null;
  if (!patterns || !patterns.length) {
    var esc = String(placeName).replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
    patterns = (String(placeName).indexOf(' ') >= 0) ? [esc] : ['\\\\b' + esc + '\\\\b'];
  }
  var out = [];
  for (var i = 0; i < patterns.length; i++) {
    try { out.push(new RegExp(jsRegexFromPattern(patterns[i]), 'i')); } catch (e) {}
  }
  return out;
}
function proportionalTextOffset(srcLen, dstLen, srcOff) {
  if (!dstLen) return -1;
  if (!srcLen || srcLen <= 1) return Math.min(Math.max(srcOff, 0), Math.max(dstLen - 1, 0));
  var ratio = Math.max(0, Math.min(srcOff, srcLen)) / srcLen;
  return Math.min(Math.floor(ratio * dstLen), Math.max(dstLen - 1, 0));
}
function highlightPlacesMapMentions(tid, opts) {
  var containerEng = document.getElementById('doc-text-eng-' + tid);
  var containerRus = document.getElementById('doc-text-rus-' + tid);
  var placeName = (opts && opts.place) ? String(opts.place).trim() : '';
  var offE = placesNavOffset(opts && opts.offsetEng);
  var offR = placesNavOffset(opts && opts.offsetRus);
  var lenE = placesNavLength(opts && opts.lengthEng);
  var lenR = placesNavLength(opts && opts.lengthRus);
  if (!lenE && placeName) lenE = placeName.length;
  if (!lenR && placeName) lenR = placeName.length;
  clearPlacesMapHighlights(tid);
  var spansEng = [];
  var spansRus = [];
  if (!containerEng || !containerRus) return { spansEng: spansEng, spansRus: spansRus, offE: offE, offR: offR };
  var fullRus = containerRus.textContent || '';
  var fullEng = containerEng.textContent || '';
  if (offE < 0 && offR >= 0 && fullRus.length && fullEng.length) {
    offE = proportionalTextOffset(fullRus.length, fullEng.length, offR);
  }
  if (placeName) {
    spansEng = highlightPlaceMentionInContainer(containerEng, placeName, offE, lenE, { precise: true });
    spansRus = highlightPlaceMentionInContainer(containerRus, placeName, offR, lenR, { precise: true });
  }
  if (spansEng.length === 0 && offR >= 0 && tid) {
    var passage = findBilingualPassageAtOffset(tid, 'rus', offR);
    if (passage) {
      var enSide = passage.eng || {};
      var enStart = placesNavOffset(enSide.start);
      var enEnd = placesNavOffset(enSide.end);
      if (enStart >= 0 && enEnd > enStart) {
        if (placeName) {
          spansEng = highlightPlaceMentionInContainer(containerEng, placeName, enStart, lenE, { precise: true });
        }
        if (spansEng.length === 0) {
          spansEng = highlightIlluminatorByOffsets(containerEng, enStart, enEnd, { precise: true });
          offE = enStart;
        } else if (offE < 0) {
          offE = enStart;
        }
      }
    }
  }
  if (spansEng.length === 0 && offE >= 0) {
    spansEng = highlightIlluminatorByOffsets(containerEng, offE, offE + (lenE > 0 ? lenE : 1), { precise: true });
  }
  if (spansRus.length === 0 && offR >= 0) {
    spansRus = highlightIlluminatorByOffsets(containerRus, offR, offR + (lenR > 0 ? lenR : 1), { precise: true });
  }
  stashPlacesMapHighlights(tid, spansEng, spansRus);
  return { spansEng: spansEng, spansRus: spansRus, offE: offE, offR: offR };
}
function placeMentionAtOffset(full, off, len, placeName) {
  if (!full || off < 0 || !placeName) return false;
  var slice = full.slice(off, Math.min(full.length, off + Math.max(len, 1) + 24));
  var patterns = placeMentionRegexList(placeName);
  for (var i = 0; i < patterns.length; i++) {
    var re = patterns[i];
    re.lastIndex = 0;
    var m = re.exec(slice);
    if (m && m.index <= 12) return true;
  }
  return false;
}
function findPlaceMentionRangeInContainer(container, placeName, preferOffset, lengthHint) {
  if (!container || !placeName) return null;
  var full = container.textContent || '';
  if (!full) return null;
  var off = placesNavOffset(preferOffset);
  var hint = placesNavLength(lengthHint);
  if (!hint && placeName) hint = String(placeName).length;
  if (off >= 0 && hint > 0 && off + hint <= full.length && placeMentionAtOffset(full, off, hint, placeName)) {
    return { start: off, end: off + hint };
  }
  var center = off >= 0 ? off : Math.floor(full.length / 2);
  var SEARCH_RADIUS = 1400;
  var winStart = Math.max(0, center - SEARCH_RADIUS);
  var winEnd = Math.min(full.length, center + SEARCH_RADIUS);
  var slice = full.slice(winStart, winEnd);
  var patterns = placeMentionRegexList(placeName);
  var best = null;
  var bestDist = 1e12;
  var MAX_MENTION_LEN = 96;
  for (var p = 0; p < patterns.length; p++) {
    var hit = regexExecAllNear(patterns[p], slice, center - winStart, 48);
    if (!hit) continue;
    var dist = Math.abs(hit.start + winStart - center);
    if (dist < bestDist) {
      bestDist = dist;
      var end = hit.end + winStart;
      if (end - (hit.start + winStart) > MAX_MENTION_LEN) end = hit.start + winStart + MAX_MENTION_LEN;
      best = { start: hit.start + winStart, end: end };
    }
  }
  if (best) return best;
  if (off >= 0 && hint > 0 && off < full.length) {
    return { start: off, end: Math.min(off + hint, full.length) };
  }
  return null;
}
function highlightPlaceMentionInContainer(container, placeName, preferOffset, lengthHint, opts) {
  var range = findPlaceMentionRangeInContainer(container, placeName, preferOffset, lengthHint);
  if (!range) return [];
  return highlightIlluminatorByOffsets(container, range.start, range.end, opts || { precise: true });
}
function findBilingualPassageAtOffset(tid, lang, offset) {
  var nav = getIlluminatorNavIndex(tid);
  if (!nav || offset < 0) return null;
  var list = (lang === 'rus') ? nav.offset_index_rus : nav.offset_index_eng;
  if (!list || !list.length) return null;
  for (var i = 0; i < list.length; i++) {
    var item = list[i];
    if (item.start <= offset && offset < item.end) {
      if (item.eng && item.ru) {
        return {
          alignment_id: item.alignment_id,
          eng: item.eng,
          ru: item.ru,
          row_index: item.row_index,
          pair_quality: item.pair_quality
        };
      }
      var row = bilingualRowNav(tid, item.row_index);
      if (row) return normalizeBilingualPassage(row);
      return normalizeBilingualPassage({ alignment_id: item.alignment_id, eng: {}, rus: {}, row_index: item.row_index });
    }
  }
  return null;
}
function highlightBilingualSides(tid, rowNav, opts) {
  opts = opts || {};
  if (!rowNav) return { spansEng: [], spansRus: [] };
  var containerEng = document.getElementById('doc-text-eng-' + tid);
  var containerRus = document.getElementById('doc-text-rus-' + tid);
  var spansEng = [];
  var spansRus = [];
  var precise = !!opts.precise;
  var en = rowNavSide(rowNav, 'eng');
  var ru = rowNavSide(rowNav, 'ru');
  if (placesNavOffset(en.start) >= 0 && containerEng) {
    var enStart = placesNavOffset(en.start);
    var enEnd = placesNavOffset(en.end);
    if (enEnd <= enStart) enEnd = enStart + 1;
    spansEng = highlightIlluminatorByOffsets(containerEng, enStart, enEnd, { precise: precise });
  }
  if (placesNavOffset(ru.start) >= 0 && containerRus) {
    var ruStart = placesNavOffset(ru.start);
    var ruEnd = placesNavOffset(ru.end);
    if (ruEnd <= ruStart) ruEnd = ruStart + 1;
    spansRus = highlightIlluminatorByOffsets(containerRus, ruStart, ruEnd, { precise: precise });
  }
  return { spansEng: spansEng, spansRus: spansRus };
}
function navOccForRow(panelMap, rowIndex) {
  if (!panelMap || rowIndex < 0) return null;
  if (panelMap[rowIndex] != null) return panelMap[rowIndex];
  return panelMap[String(rowIndex)] || null;
}
function highlightIlluminatorRangePrecise(container, start, end) {
  if (!container || start < 0) return [];
  if (end <= start) end = start + 1;
  var marks = [];
  var nodes = [];
  var walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, null);
  var pos = 0;
  while (walker.nextNode()) {
    var n = walker.currentNode;
    var len = n.textContent.length;
    nodes.push({ node: n, start: pos, end: pos + len });
    pos += len;
  }
  for (var i = 0; i < nodes.length; i++) {
    var nd = nodes[i];
    if (nd.end <= start || nd.start >= end) continue;
    var sliceStart = Math.max(start, nd.start) - nd.start;
    var sliceEnd = Math.min(end, nd.end) - nd.start;
    var text = nd.node.textContent;
    var mid = text.slice(sliceStart, sliceEnd);
    if (!mid) continue;
    var mark = document.createElement('mark');
    mark.className = 'illuminator-range-hit filter-match doc-entry-highlight-brief';
    mark.textContent = mid;
    var parent = nd.node.parentNode;
    if (!parent) continue;
    var frag = document.createDocumentFragment();
    if (sliceStart > 0) frag.appendChild(document.createTextNode(text.slice(0, sliceStart)));
    frag.appendChild(mark);
    if (sliceEnd < text.length) frag.appendChild(document.createTextNode(text.slice(sliceEnd)));
    parent.replaceChild(frag, nd.node);
    marks.push(mark);
  }
  return marks;
}
function highlightIlluminatorByOffsets(container, start, end, opts) {
  opts = opts || {};
  if (opts.precise) return highlightIlluminatorRangePrecise(container, start, end);
  if (!container || start < 0) return [];
  if (end <= start) end = start + 1;
  var highlighted = [];
  var seen = new Set();
  var walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, null);
  var pos = 0;
  while (walker.nextNode()) {
    var n = walker.currentNode;
    var len = n.textContent.length;
    var nodeStart = pos;
    var nodeEnd = pos + len;
    pos = nodeEnd;
    if (nodeEnd <= start || nodeStart >= end) continue;
    var el = n.parentElement;
    while (el && el !== container) {
      if (el.classList && (el.classList.contains('doc-entry') || el.classList.contains('doc-gap'))) {
        if (!seen.has(el)) {
          seen.add(el);
          el.classList.add('doc-entry-highlight-brief', 'filter-match');
          el.classList.remove('dimmed');
          highlighted.push(el);
        }
        break;
      }
      el = el.parentElement;
    }
  }
  return highlighted;
}
function resolveHighlightTriggerRow(tid, rowIndex, triggerEl, comparisonRun) {
  if (triggerEl && triggerEl.tagName === 'TR' && triggerEl.getAttribute('data-row-index') != null) return triggerEl;
  if (triggerEl && triggerEl.closest) {
    var tr = triggerEl.closest('tr[data-row-index]');
    if (tr) return tr;
  }
  return comparisonRowForHighlight(tid, rowIndex, comparisonRun);
}
function findIlluminatorSpans(tid, rowIndex, triggerEl, comparisonRun) {
  var containerEng = document.getElementById('doc-text-eng-' + tid);
  var containerRus = document.getElementById('doc-text-rus-' + tid);
  var spansEng = [];
  var spansRus = [];
  if (!containerEng || !containerRus) {
    return { spansEng: spansEng, spansRus: spansRus, containerEng: containerEng, containerRus: containerRus };
  }
  var ri = (rowIndex !== null && rowIndex !== undefined && !isNaN(rowIndex)) ? parseInt(rowIndex, 10) : -1;
  var cmpRow = resolveHighlightTriggerRow(tid, ri, triggerEl, comparisonRun);
  if (ri >= 0) {
    var rowIdxStr = String(ri);
    spansEng = Array.prototype.slice.call(containerEng.querySelectorAll('.doc-entry[data-row-index="' + rowIdxStr + '"]'));
    spansRus = Array.prototype.slice.call(containerRus.querySelectorAll('.doc-entry[data-row-index="' + rowIdxStr + '"]'));
  }
  /* Fill each missing panel independently: server full-text often anchors only one language per row. */
  if (spansEng.length === 0 || spansRus.length === 0) {
    var nav = getIlluminatorNavIndex(tid);
    if (nav && ri >= 0) {
      var rowNav = bilingualRowNav(tid, ri);
      if (rowNav) {
        if (spansEng.length === 0) {
          var enSide = rowNavSide(rowNav, 'eng');
          var enStart = placesNavOffset(enSide.start);
          var enEnd = placesNavOffset(enSide.end);
          if (enStart >= 0) {
            if (enEnd <= enStart) enEnd = enStart + 1;
            spansEng = highlightIlluminatorByOffsets(containerEng, enStart, enEnd);
          }
        }
        if (spansRus.length === 0) {
          var ruSide = rowNavSide(rowNav, 'ru');
          var ruStart = placesNavOffset(ruSide.start);
          var ruEnd = placesNavOffset(ruSide.end);
          if (ruStart >= 0) {
            if (ruEnd <= ruStart) ruEnd = ruStart + 1;
            spansRus = highlightIlluminatorByOffsets(containerRus, ruStart, ruEnd);
          }
        }
      }
      if (spansEng.length === 0) {
        var engOcc = navOccForRow(nav.eng, ri);
        if (engOcc && engOcc.found && engOcc.start >= 0) {
          spansEng = highlightIlluminatorByOffsets(containerEng, engOcc.start, engOcc.end);
        }
      }
      if (spansRus.length === 0) {
        var rusOcc = navOccForRow(nav.rus, ri);
        if (rusOcc && rusOcc.found && rusOcc.start >= 0) {
          spansRus = highlightIlluminatorByOffsets(containerRus, rusOcc.start, rusOcc.end);
        }
      }
    }
  }
  if (spansEng.length === 0 && spansRus.length === 0) {
    var textSource = cmpRow || triggerEl;
    if (textSource) {
      var engNorm = normalizeIlluminatorEntryText(textSource.getAttribute('data-entry-eng') || '');
      var rusNorm = normalizeIlluminatorEntryText(textSource.getAttribute('data-entry-rus') || '');
      if (engNorm || rusNorm) {
        containerEng.querySelectorAll('.doc-entry').forEach(function(el) {
          if (illuminatorEntryTextsMatch(el, engNorm, rusNorm)) spansEng.push(el);
        });
        containerRus.querySelectorAll('.doc-entry').forEach(function(el) {
          if (illuminatorEntryTextsMatch(el, engNorm, rusNorm)) spansRus.push(el);
        });
      }
    }
  }
  return { spansEng: spansEng, spansRus: spansRus, containerEng: containerEng, containerRus: containerRus };
}
function onSectionClickToView(tid, rowIndex, triggerEl, opts) {
  opts = opts || {};
  var detailsEl = document.getElementById('doc-section-text-' + tid) || document.getElementById('doc-text-view-details-' + tid);
  if (!detailsEl) return;
  detailsEl.open = true;
  var containerEng = document.getElementById('doc-text-eng-' + tid);
  var containerRus = document.getElementById('doc-text-rus-' + tid);
  var ri = (rowIndex !== null && rowIndex !== undefined && !isNaN(rowIndex)) ? parseInt(rowIndex, 10) : -1;
  var cmpRun = (opts.comparisonRun === 0 || opts.comparisonRun === 1) ? opts.comparisonRun : null;
  if (ri >= 0) {
    var cmpRow = resolveHighlightTriggerRow(tid, ri, triggerEl, cmpRun);
    if (cmpRow) triggerEl = cmpRow;
  }
  if (opts.fromPlacesMap) {
    var catEl = document.getElementById('doc-cat-' + tid);
    var framEl = document.getElementById('doc-fram-' + tid);
    var searchEl = document.getElementById('doc-search-' + tid);
    if (catEl) catEl.value = '';
    if (framEl) framEl.value = '';
    if (searchEl) searchEl.value = '';
  }
  var serverLayout = illuminatorUsesServerFullText(tid);
  var hasEntries = containerEng && containerEng.querySelector('.doc-entry');
  var mustRebuild = !serverLayout && (!opts.preserveText || !hasEntries);
  if (!serverLayout && opts.preserveText && hasEntries && ri >= 0) {
    var probe = containerEng.querySelector('.doc-entry[data-row-index="' + String(ri) + '"]');
    if (!probe) mustRebuild = true;
  }
  if (mustRebuild) {
    if (containerEng) containerEng.innerHTML = '';
    if (containerRus) containerRus.innerHTML = '';
    if (opts.comparisonRun === 0 || opts.comparisonRun === 1) {
      buildDocumentTextView(tid, opts.comparisonRun);
    } else {
      buildDocumentTextView(tid);
    }
  }
  containerEng = document.getElementById('doc-text-eng-' + tid);
  containerRus = document.getElementById('doc-text-rus-' + tid);
  if (!containerEng || !containerRus) return;
  var spansEng = [];
  var spansRus = [];
  if (opts.fromPlacesMap && (placesNavOffset(opts.offsetEng) >= 0 || placesNavOffset(opts.offsetRus) >= 0 || (opts.place && String(opts.place).trim()))) {
    var placeName = (opts.place || '').trim();
    if (!placeName && triggerEl && triggerEl.getAttribute) {
      placeName = (triggerEl.getAttribute('data-place') || '').trim();
    }
    opts.place = placeName;
    var pm = highlightPlacesMapMentions(tid, opts);
    spansEng = pm.spansEng;
    spansRus = pm.spansRus;
    opts._placesOffE = pm.offE;
    opts._placesOffR = pm.offR;
  }
  if (spansEng.length === 0 && spansRus.length === 0) {
    var found = findIlluminatorSpans(tid, ri, triggerEl, cmpRun);
    spansEng = found.spansEng;
    spansRus = found.spansRus;
  }
  var allSpans = [];
  for (var i = 0; i < spansEng.length; i++) allSpans.push(spansEng[i]);
  for (var j = 0; j < spansRus.length; j++) allSpans.push(spansRus[j]);
  allSpans.forEach(function(s) {
    s.classList.add('doc-entry-highlight-brief', 'filter-match');
    s.classList.remove('dimmed');
  });
  setTimeout(function() {
    if (detailsEl) detailsEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
    if (opts.fromPlacesMap) {
      scrollIlluminatorPanelsAfterHighlight(
        tid, spansEng, spansRus,
        opts._placesOffE != null ? opts._placesOffE : (opts.offsetEng >= 0 ? opts.offsetEng : -1),
        opts._placesOffR != null ? opts._placesOffR : (opts.offsetRus >= 0 ? opts.offsetRus : -1)
      );
    } else {
      if (spansEng.length > 0) scrollIlluminatorPanelToSpan(containerEng, spansEng[0]);
      if (spansRus.length > 0) scrollIlluminatorPanelToSpan(containerRus, spansRus[0]);
    }
  }, 80);
  setTimeout(function() {
    allSpans.forEach(function(s) {
      s.classList.remove('doc-entry-highlight-brief');
    });
    if (!opts.fromPlacesMap && typeof applyDocumentSearchAndFilter === 'function') applyDocumentSearchAndFilter(tid);
  }, 2100);
  pulseIlluminatorVignette(tid);
}
function onDocumentTabShown(tid) {
  buildDocumentTextView(tid);
  var tabEl = document.getElementById('tab-' + tid);
  if (tabEl && typeof updateDocumentColourByOptionsForRun === 'function') {
    updateDocumentColourByOptionsForRun(tid, 0);
  }
  applyDocumentSearchAndFilter(tid);
  applyComparisonTableFilters(tid);
  if (tabEl) {
    var detOpen = tabEl.querySelector('details.doc-viz-details[open]');
    if (detOpen) {
      var sec = detOpen.querySelector('[data-doc-viz-root]');
      if (sec && typeof initDocViz === 'function') initDocViz(sec);
    }
  }
}
function glossaryParseSlashRegex(query) {
  var q = query || '';
  if (!q || q.charAt(0) !== '/') return null;
  var i = 1;
  var body = '';
  while (i < q.length) {
    var c = q.charAt(i);
    if (c === '\\\\' && i + 1 < q.length) {
      body += q.charAt(i) + q.charAt(i + 1);
      i += 2;
      continue;
    }
    if (c === '/') {
      var rawFlags = q.slice(i + 1);
      var flagPart = rawFlags.replace(/[^gimsuy]/gi, '');
      return { body: body, flags: flagPart };
    }
    body += c;
    i++;
  }
  return null;
}
function glossarySearchMatcher(query) {
  var q = (query || '').trim();
  if (!q) return function() { return true; };
  var parsed = glossaryParseSlashRegex(q);
  if (parsed && parsed.body.length > 0) {
    try {
      var fp = parsed.flags || '';
      var flagSet = new Set(['u', 'i']);
      if (/m/i.test(fp)) flagSet.add('m');
      if (/s/i.test(fp)) flagSet.add('s');
      /* Omit g and y: one RegExp is reused for many .test() calls; global/sticky patterns mutate lastIndex and break filtering. */
      var flags = Array.from(flagSet).join('');
      var re = new RegExp(parsed.body, flags);
      return function(text) { return re.test(text || ''); };
    } catch (e) { /* fall through to plain text */ }
  }
  var qLower = q.toLowerCase();
  return function(text) { return (text || '').toLowerCase().indexOf(qLower) !== -1; };
}
function applyGlossaryLabelLayers() {
  var sel = document.getElementById('glossary-label-source');
  var src = sel ? sel.value : 'human';
  document.querySelectorAll('#lab-glossary .glossary-terms-layer').forEach(function(layer) {
    var match = layer.getAttribute('data-glossary-layer') === src;
    layer.classList.toggle('glossary-layer-hidden', !match);
  });
  applyGlossaryFilters();
}
function glossaryTermSearchBlob(itemEl) {
  if (!itemEl) return '';
  var blob = itemEl.getAttribute('data-search-text');
  if (blob) return blob;
  var eng = itemEl.querySelector('.term-eng');
  var rus = itemEl.querySelector('.term-rus');
  return ((eng && eng.textContent) || '') + ' ' + ((rus && rus.textContent) || '');
}
function applyGlossaryFilters() {
  var searchEl = document.getElementById('glossary-search');
  var filterEl = document.getElementById('glossary-doc-filter');
  var q = (searchEl && searchEl.value) ? (searchEl.value || '').trim() : '';
  var docId = (filterEl && filterEl.value) ? filterEl.value : '';
  var matchFn = glossarySearchMatcher(q);
  var sections = document.querySelectorAll('#lab-glossary .glossary-searchable-section');
  sections.forEach(function(s) {
    var heading = s.querySelector('h4');
    var sectionBlob = (s.getAttribute('data-text') || '') + ' ' + ((heading && heading.textContent) || '');
    var sectionMatchesSearch = !q || matchFn(sectionBlob);
    var layer = s.querySelector('.glossary-terms-layer:not(.glossary-layer-hidden)');
    var items = layer ? layer.querySelectorAll('.glossary-term-item') : s.querySelectorAll('.glossary-term-item');
    items.forEach(function(it) {
      var termText = glossaryTermSearchBlob(it);
      var termMatchesSearch = !q || matchFn(termText);
      var docs = (it.getAttribute('data-docs') || '').split(',').map(function(d) { return d.trim(); }).filter(Boolean);
      var docMatch = !docId || docs.indexOf(docId) !== -1;
      var visible = (!q || termMatchesSearch || sectionMatchesSearch) && docMatch;
      it.classList.toggle('hidden', !visible);
    });
    var visibleCount = 0;
    items.forEach(function(it) { if (!it.classList.contains('hidden')) visibleCount++; });
    var hasTermItems = items.length > 0;
    var sectionVisible = hasTermItems ? visibleCount > 0 : (!q || sectionMatchesSearch);
    s.classList.toggle('hidden', !sectionVisible);
    var summaryEl = s.querySelector('summary');
    if (summaryEl) {
      var srcEl = document.getElementById('glossary-label-source');
      var src = srcEl ? srcEl.value : 'human';
      var attr = src === 'human' ? 'data-total-human' : (src === 'exp_a' ? 'data-total-exp-a' : 'data-total-exp-b');
      var totalRaw = summaryEl.getAttribute(attr) || summaryEl.getAttribute('data-total');
      var totalNum = parseInt(totalRaw, 10);
      if (isNaN(totalNum)) totalNum = items.length;
      var n = (q || docId) ? visibleCount : totalNum;
      var labelSpan = summaryEl.querySelector('.glossary-terms-summary-label');
      if (labelSpan && typeof t === 'function') {
        labelSpan.setAttribute('data-i18n-params', JSON.stringify({n: n}));
        labelSpan.textContent = t('glossary_terms_from_documents_count', {n: n});
      } else if (!labelSpan) {
        summaryEl.textContent = typeof t === 'function' ? t('glossary_terms_from_documents_count', {n: n}) : ('Terms from documents (' + n + ')');
      }
    }
  });
}
var vizChartInstances = {};
function getVizExperimentIndex() {
  var idx = 0;
  try { idx = parseInt(sessionStorage.getItem('vozmezdie_viz_exp') || '0', 10) || 0; } catch(e) {}
  return idx;
}
function setVizExperimentIndex(idx) {
  try { sessionStorage.setItem('vozmezdie_viz_exp', String(idx)); } catch(e) {}
}
var VIZ_DEFAULT_SELECTION = 'places-map';
function vizSelectionFromHash() {
  var h = window.location.hash || '';
  var m = h.match(/^#(?:tab-home-)?viz-(.+)$/);
  return m ? m[1] : null;
}
function resolveInitialVizSelection(select) {
  var fromHash = vizSelectionFromHash();
  if (fromHash && select && select.querySelector('option[value="' + fromHash + '"]')) return fromHash;
  if (select && select.querySelector('option[value="' + VIZ_DEFAULT_SELECTION + '"]')) return VIZ_DEFAULT_SELECTION;
  return (select && select.options.length) ? select.options[0].value : VIZ_DEFAULT_SELECTION;
}
function sortVizSelectOptions(select) {
  if (!select || select.options.length <= 1) return;
  var selected = select.value;
  var opts = Array.prototype.slice.call(select.options);
  var first = opts.filter(function(o) { return o.value === VIZ_DEFAULT_SELECTION; });
  var rest = opts.filter(function(o) { return o.value !== VIZ_DEFAULT_SELECTION; });
  var lang = (typeof UI_LANG !== 'undefined' && UI_LANG === 'uk') ? 'uk' : 'en';
  rest.sort(function(a, b) {
    return (a.textContent || '').localeCompare(b.textContent || '', lang, { sensitivity: 'base' });
  });
  while (select.firstChild) select.removeChild(select.firstChild);
  first.concat(rest).forEach(function(o) { select.appendChild(o); });
  if (selected) select.value = selected;
}
function sortAllVizSelects() {
  document.querySelectorAll('select.viz-select').forEach(sortVizSelectOptions);
}
function getActiveVizPayloadFromDom() {
  var jsonEl = document.getElementById('viz-data');
  if (!jsonEl) return {};
  try {
    var rawTop = JSON.parse(jsonEl.textContent);
    if (rawTop.vizMultiMode && rawTop.vizExperiments && rawTop.vizExperiments.length) {
      var idx = getVizExperimentIndex();
      if (idx < 0 || idx >= rawTop.vizExperiments.length) idx = 0;
      var ex = rawTop.vizExperiments[idx];
      return (ex && ex.payload) ? ex.payload : {};
    }
    return rawTop;
  } catch(e) { return {}; }
}
function getVizConfig() {
  var jsonEl = document.getElementById('viz-data');
  if (!jsonEl) return { selection: VIZ_DEFAULT_SELECTION, config: {} };
  var data = getActiveVizPayloadFromDom();
  var defaults = data.configDefaults || {};
  var stored;
  try { stored = JSON.parse(localStorage.getItem('vozmezdie_viz') || '{}'); } catch(e) { stored = {}; }
  var radarDefaults = (defaults && defaults.radar) ? defaults.radar : { mode: 'single', compare_count: 3, selected_indices: [] };
  var segLenDefaults = (defaults && defaults.segment_length) ? defaults.segment_length : { scale: 100, x_tick_step: 0 };
  var chartTextDefaults = (defaults && defaults.chart_text) ? defaults.chart_text : { language: 'both' };
  var labelSourceDefault = (defaults && defaults.label_source) ? defaults.label_source : 'llm';
  var termsTopNDefault = (defaults && defaults.terms_top_n != null) ? defaults.terms_top_n : 10;
  return {
    selection: stored.selection || VIZ_DEFAULT_SELECTION,
    config: {
      word_cloud: Object.assign({}, defaults.word_cloud, stored.config && stored.config.word_cloud),
      radar: Object.assign({}, radarDefaults, stored.config && stored.config.radar),
      segment_length: Object.assign({}, segLenDefaults, stored.config && stored.config.segment_length),
      chart_text: Object.assign({}, chartTextDefaults, stored.config && stored.config.chart_text),
      label_source: (stored.config && stored.config.label_source) ? stored.config.label_source : labelSourceDefault,
      terms_top_n: (stored.config && stored.config.terms_top_n != null) ? stored.config.terms_top_n : termsTopNDefault
    }
  };
}
function saveVizConfig(selection, config) {
  try { localStorage.setItem('vozmezdie_viz', JSON.stringify({ selection: selection, config: config || {} })); } catch(e) {} 
}
function resolveWordCloudLists(data, wcCfg) {
  wcCfg = wcCfg || {};
  var src = wcCfg.text_source || 'full_documents';
  var cat = String(wcCfg.filter_category || '').trim();
  var fram = String(wcCfg.filter_framing || '').trim();
  var presets = data.wordCloudPresets;
  var usePresets = src === 'aligned_segments' || !!cat || !!fram;
  if (!usePresets) {
    return { eng: data.wordCloudEng || [], rus: data.wordCloudRus || [], mode: 'full' };
  }
  if (!presets) {
    return { eng: [], rus: [], mode: 'segments' };
  }
  var bucket = null;
  if (cat && fram) {
    var cf = presets.byCategoryAndFraming && presets.byCategoryAndFraming[cat];
    bucket = cf && cf[fram];
  } else if (cat) {
    bucket = presets.byCategory && presets.byCategory[cat];
  } else if (fram) {
    bucket = presets.byFraming && presets.byFraming[fram];
  } else {
    bucket = presets.alignedSegments;
  }
  var eng = (bucket && bucket.eng) ? bucket.eng : [];
  var rus = (bucket && bucket.rus) ? bucket.rus : [];
  return { eng: eng, rus: rus, mode: 'segments' };
}
function wcNormalizeWordCloudPair(entry) {
  if (!entry || entry.length < 2) return null;
  var a = entry[0], b = entry[1];
  if (typeof a === 'string' && typeof b === 'number') return [a, b];
  if (typeof b === 'string' && typeof a === 'number') return [b, a];
  return null;
}
function wcEnglishCloudCodepointReject(cp) {
  if (cp >= 0x0400 && cp <= 0x04FF) return true;
  if (cp >= 0x0500 && cp <= 0x052F) return true;
  if (cp >= 0x0370 && cp <= 0x03FF) return true;
  if (cp >= 0x1F00 && cp <= 0x1FFF) return true;
  if (cp >= 0x0590 && cp <= 0x05FF) return true;
  if (cp >= 0x0600 && cp <= 0x06FF) return true;
  if (cp >= 0x0750 && cp <= 0x077F) return true;
  if (cp >= 0x3040 && cp <= 0x309F) return true;
  if (cp >= 0x30A0 && cp <= 0x30FF) return true;
  if (cp >= 0x4E00 && cp <= 0x9FFF) return true;
  if (cp >= 0x2DE0 && cp <= 0x2DFF) return true;
  if (cp >= 0xFE20 && cp <= 0xFE2F) return true;
  if (cp >= 0xA640 && cp <= 0xA69F) return true;
  if (cp >= 0x1C80 && cp <= 0x1C88) return true;
  return false;
}
function wcEnglishCloudTokenOk(w) {
  if (w == null || typeof w !== 'string') return false;
  var i = 0, cp, sawAsciiLatin = false;
  try {
    if (/\p{Script=Cyrillic}/u.test(w)) return false;
    if (/\p{Script=Greek}/u.test(w)) return false;
    if (/\p{Script=Arabic}/u.test(w)) return false;
    if (/\p{Script=Hebrew}/u.test(w)) return false;
    if (/\p{Script=Han}/u.test(w)) return false;
    if (/\p{Script=Hiragana}/u.test(w)) return false;
    if (/\p{Script=Katakana}/u.test(w)) return false;
    if (!/\p{Script=Latin}/u.test(w)) return false;
    return /^[\p{Script=Latin}\p{Nd}\p{Nl}\p{No}\p{M}_'\-\u00B7]+$/u.test(w);
  } catch (e) {
    for (i = 0; i < w.length; ) {
      cp = w.codePointAt(i);
      i += cp >= 0x10000 ? 2 : 1;
      if (wcEnglishCloudCodepointReject(cp)) return false;
      if ((cp >= 65 && cp <= 90) || (cp >= 97 && cp <= 122)) sawAsciiLatin = true;
    }
    return sawAsciiLatin;
  }
}
function vizPickTermsByCat(data, tvLang) {
  if (tvLang === 'en') return data.termsByCatEng || data.termsByCat || {};
  if (tvLang === 'ru') return data.termsByCatRus || data.termsByCat || {};
  return data.termsByCat || {};
}
function vizPickTermsByFram(data, tvLang) {
  if (tvLang === 'en') return data.termsByFramEng || data.termsByFram || {};
  if (tvLang === 'ru') return data.termsByFramRus || data.termsByFram || {};
  return data.termsByFram || {};
}
function vizPickTermsByFramingDetailed(data, tvLang) {
  if (tvLang === 'en') return data.termsByFramingDetailedEn || data.termsByFramingDetailed || {};
  if (tvLang === 'ru') return data.termsByFramingDetailedRu || data.termsByFramingDetailed || {};
  return data.termsByFramingDetailed || {};
}
function vizPickTermFramingHeatmap(data, tvLang) {
  if (tvLang === 'en') return data.termFramingHeatmapEn || data.termFramingHeatmap || {};
  if (tvLang === 'ru') return data.termFramingHeatmapRu || data.termFramingHeatmap || {};
  return data.termFramingHeatmap || {};
}
function vizSegmentLenAxis(p, tvLang) {
  if (tvLang === 'en') return (p.length_eng != null) ? p.length_eng : 0;
  if (tvLang === 'ru') return (p.length_rus != null) ? p.length_rus : 0;
  return p.length || 0;
}
function mergeVizLabelSource(data, cfg) {
  var src = (cfg.config && cfg.config.label_source) ? cfg.config.label_source : 'llm';
  var lv = data.labelVariants;
  if (!lv || !lv[src]) return data;
  var slice = lv[src];
  var out = Object.assign({}, data);
  ['categories','framings','perDoc','termsByCat','termsByCatEng','termsByCatRus','termsByFram','termsByFramEng','termsByFramRus','trends','docFingerprint','termsByFramingDetailed','termsByFramingDetailedEn','termsByFramingDetailedRu','termFramingHeatmap','termFramingHeatmapEn','termFramingHeatmapRu'].forEach(function(k) {
    if (slice[k] != null) out[k] = slice[k];
  });
  out._heatmapSlice = slice;
  return out;
}
function vizSliceTermsTopN(detailed, topN) {
  if (!detailed || !topN) return detailed || {};
  var cap = Math.max(1, parseInt(topN, 10) || 10);
  var out = {};
  Object.keys(detailed).forEach(function(fram) {
    out[fram] = (detailed[fram] || []).slice(0, cap);
  });
  return out;
}
function vizSliceTermHeatmapRows(heatmap, topN) {
  if (!heatmap || !topN) return heatmap || {};
  var cap = Math.max(1, parseInt(topN, 10) || 10);
  var scored = Object.keys(heatmap).map(function(t) {
    var row = heatmap[t] || {};
    var total = 0;
    Object.keys(row).forEach(function(f) { total += row[f] || 0; });
    return { t: t, total: total };
  });
  scored.sort(function(a, b) { return b.total - a.total; });
  var out = {};
  scored.slice(0, cap).forEach(function(x) { out[x.t] = heatmap[x.t]; });
  return out;
}
function vizHeatmapCellColour(intensity) {
  if (intensity <= 0) return '#fffef9';
  if (intensity < 0.2) return '#f0fdfa';
  if (intensity < 0.4) return '#99f6e4';
  if (intensity < 0.6) return '#2dd4bf';
  if (intensity < 0.8) return '#0f766e';
  return '#134e4a';
}
function vizEscapeHtml(s) {
  return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function renderCategoryFramingHeatmap(mountEl, statsSlice, catOrder, framOrder) {
  if (!mountEl || !statsSlice) return;
  var heatmap = {};
  (statsSlice.heatmap || []).forEach(function(h) { heatmap[h.cat + '|' + h.fram] = h.count; });
  var cats = (catOrder && catOrder.length) ? catOrder.slice() : Object.keys(statsSlice.categories || {}).sort(function(a, b) { return (statsSlice.categories[b] || 0) - (statsSlice.categories[a] || 0); });
  var frams = (framOrder && framOrder.length) ? framOrder.slice() : Object.keys(statsSlice.framings || {}).sort(function(a, b) { return (statsSlice.framings[b] || 0) - (statsSlice.framings[a] || 0); });
  if (!cats.length || !frams.length) {
    mountEl.innerHTML = '<p class="viz-intro" data-i18n="no_data">No data available.</p>';
    return;
  }
  var maxVal = 0;
  cats.forEach(function(cat) {
    frams.forEach(function(fram) {
      var v = heatmap[cat + '|' + fram] || 0;
      if (v > maxVal) maxVal = v;
    });
  });
  maxVal = maxVal || 1;
  var header = '<tr><th></th>' + frams.map(function(f) { return '<th>' + vizEscapeHtml(f) + '</th>'; }).join('') + '</tr>';
  var body = cats.map(function(cat) {
    var cells = frams.map(function(fram) {
      var cnt = heatmap[cat + '|' + fram] || 0;
      var intensity = cnt / maxVal;
      var bg = vizHeatmapCellColour(intensity);
      var textColour = intensity < 0.5 ? '#134e4a' : '#f0fdfa';
      return '<td class="heatmap-cell" style="background:' + bg + ';color:' + textColour + '" title="' + vizEscapeHtml(cat) + ' x ' + vizEscapeHtml(fram) + ': ' + cnt + '">' + cnt + '</td>';
    }).join('');
    return '<tr><th>' + vizEscapeHtml(cat) + '</th>' + cells + '</tr>';
  }).join('');
  var legend = '<div class="heatmap-legend"><span class="heatmap-legend-label">0</span><div class="heatmap-legend-bar"></div><span class="heatmap-legend-label">' + maxVal + '</span></div>';
  mountEl.innerHTML = legend + '<table class="heatmap-table"><thead>' + header + '</thead><tbody>' + body + '</tbody></table>';
}
function renderVizPanel(panelId, data) {
  var cfg = getVizConfig();
  data = mergeVizLabelSource(data, cfg);
  var termsTopN = Math.max(1, parseInt((cfg.config && cfg.config.terms_top_n != null) ? cfg.config.terms_top_n : 10, 10) || 10);
  var catOrder = data.catOrder || [];
  var framOrder = data.framOrder || [];
  var catCols = data.catColours || {};
  var framCols = data.framColours || {};
  var wcCfg = cfg.config.word_cloud || {};
  var tvLang = (cfg.config.chart_text && cfg.config.chart_text.language) ? cfg.config.chart_text.language : 'both';
  var maxWords = Math.min(parseInt(wcCfg.max_words, 10) || 80, 150);
  var weightFactor = parseFloat(wcCfg.weight_factor) || 15;
  var lang = wcCfg.language || 'both';
  var extraStop = (wcCfg.stopwords_extra || '').toLowerCase().split(new RegExp('[\\n\\r,;]+')).map(function(s){ return s.trim(); }).filter(Boolean);
  var wcPalette = ['#8b0000', '#2d5a27', '#4a5568', '#8b7355', '#2563eb', '#ca8a04', '#0d9488', '#7c3aed', '#dc2626', '#15803d'];
  function hashStr(s) { var h = 0; for (var i = 0; i < (s||'').length; i++) h = ((h << 5) - h) + s.charCodeAt(i) | 0; return Math.abs(h); }
  var wcColorFn = function(word) { return wcPalette[hashStr(word) % wcPalette.length]; };
  function wcFilteredPairs(list) {
    return (list || []).map(wcNormalizeWordCloudPair).filter(Boolean).filter(function(x) {
      return extraStop.indexOf(x[0].toLowerCase()) === -1;
    });
  }
  if (vizChartInstances[panelId]) { vizChartInstances[panelId].destroy(); vizChartInstances[panelId] = null; }
  if (panelId === 'viz-heatmap') {
    var hmMount = document.getElementById('viz-heatmap-mount');
    if (hmMount && data._heatmapSlice) renderCategoryFramingHeatmap(hmMount, data._heatmapSlice, catOrder, framOrder);
  } else if (panelId === 'viz-wordcloud' && typeof WordCloud !== 'undefined') {
    var engWrap = document.getElementById('wc-eng-wrap');
    var rusWrap = document.getElementById('wc-rus-wrap');
    if (engWrap) engWrap.classList.toggle('hidden', lang === 'ru');
    if (rusWrap) rusWrap.classList.toggle('hidden', lang === 'en');
    var resolvedWC = resolveWordCloudLists(data, wcCfg);
    var engList = wcFilteredPairs(resolvedWC.eng).filter(function(e) { return wcEnglishCloudTokenOk(e[0]); }).slice(0, maxWords);
    var rusList = wcFilteredPairs(resolvedWC.rus).slice(0, maxWords);
    var wcEng = document.getElementById('wordcloud-canvas-eng');
    if (wcEng && (lang === 'en' || lang === 'both') && engList.length > 0) {
      WordCloud(wcEng, { list: engList, gridSize: 8, weightFactor: weightFactor, fontFamily: 'Crimson Text, Georgia, serif', color: wcColorFn, rotateRatio: 0.25, backgroundColor: '#fff', shuffle: false });
    }
    var wcRus = document.getElementById('wordcloud-canvas-rus');
    if (wcRus && (lang === 'ru' || lang === 'both') && rusList.length > 0) {
      WordCloud(wcRus, { list: rusList, gridSize: 8, weightFactor: weightFactor, fontFamily: 'Crimson Text, Georgia, serif', color: wcColorFn, rotateRatio: 0.25, backgroundColor: '#fff', shuffle: false });
    }
  } else if (panelId === 'viz-per-doc-cat' && typeof Chart !== 'undefined') {
    var el = document.getElementById('chart-per-doc-cat');
    if (el && data.perDoc && data.perDoc.length > 0 && catOrder.length > 0) {
      var labels = data.perDoc.map(function(d) { return d.display_name; });
      var ds = catOrder.map(function(c) { return { label: c, data: data.perDoc.map(function(d) { return (d.categories && d.categories[c]) || 0; }), backgroundColor: catCols[c] || '#8b7355', borderColor: catCols[c] || '#8b7355', borderWidth: 1 }; });
      vizChartInstances[panelId] = new Chart(el, { type: 'bar', data: { labels: labels, datasets: ds }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true } }, scales: { x: { stacked: true }, y: { stacked: true, beginAtZero: true } } } });
    }
  } else if (panelId === 'viz-per-doc-fram' && typeof Chart !== 'undefined') {
    var el2 = document.getElementById('chart-per-doc-fram');
    if (el2 && data.perDoc && data.perDoc.length > 0 && framOrder.length > 0) {
      var labels2 = data.perDoc.map(function(d) { return d.display_name; });
      var ds2 = framOrder.map(function(f) { return { label: f, data: data.perDoc.map(function(d) { return (d.framings && d.framings[f]) || 0; }), backgroundColor: framCols[f] || '#8b7355', borderColor: framCols[f] || '#8b7355', borderWidth: 1 }; });
      vizChartInstances[panelId] = new Chart(el2, { type: 'bar', data: { labels: labels2, datasets: ds2 }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true } }, scales: { x: { stacked: true }, y: { stacked: true, beginAtZero: true } } } });
    }
  } else if (panelId === 'viz-pie-cat' && typeof Chart !== 'undefined') {
    var el3 = document.getElementById('chart-pie-cat');
    if (el3 && data.categories && Object.keys(data.categories).length > 0) {
      var catData = catOrder.map(function(c) { return data.categories[c] || 0; });
      var catLabels = catOrder;
      var catColors = catOrder.map(function(c) { return catCols[c] || '#8b7355'; });
      vizChartInstances[panelId] = new Chart(el3, { type: 'pie', data: { labels: catLabels, datasets: [{ data: catData, backgroundColor: catColors, borderWidth: 1 }] }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true, position: 'right' } } } });
    }
  } else if (panelId === 'viz-pie-fram' && typeof Chart !== 'undefined') {
    var el4 = document.getElementById('chart-pie-fram');
    if (el4 && data.framings && Object.keys(data.framings).length > 0) {
      var framData = framOrder.map(function(f) { return data.framings[f] || 0; });
      var framLabels = framOrder;
      var framColors = framOrder.map(function(f) { return framCols[f] || '#8b7355'; });
      vizChartInstances[panelId] = new Chart(el4, { type: 'pie', data: { labels: framLabels, datasets: [{ data: framData, backgroundColor: framColors, borderWidth: 1 }] }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true, position: 'right' } } } });
    }
  } else if (panelId === 'viz-terms-cat' && typeof Chart !== 'undefined') {
    var el5 = document.getElementById('chart-terms-cat');
    var tb = vizPickTermsByCat(data, tvLang);
    if (el5 && Object.keys(tb).length > 0) {
      var tcLabels = Object.keys(tb).sort(function(a,b){ return tb[b]-tb[a]; });
      var tcData = tcLabels.map(function(k){ return tb[k]; });
      var tcCols = tcLabels.map(function(k){ return catCols[k] || '#8b7355'; });
      vizChartInstances[panelId] = new Chart(el5, { type: 'bar', data: { labels: tcLabels, datasets: [{ label: 'Unique terms', data: tcData, backgroundColor: tcCols, borderColor: tcCols, borderWidth: 1 }] }, options: { indexAxis: 'y', responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { beginAtZero: true } } } });
    }
  } else if (panelId === 'viz-terms-fram' && typeof Chart !== 'undefined') {
    var el6 = document.getElementById('chart-terms-fram');
    var tbf = vizPickTermsByFram(data, tvLang);
    if (el6 && Object.keys(tbf).length > 0) {
      var tfLabels = Object.keys(tbf).sort(function(a,b){ return tbf[b]-tbf[a]; });
      var tfData = tfLabels.map(function(k){ return tbf[k]; });
      var tfCols = tfLabels.map(function(k){ return framCols[k] || '#8b7355'; });
      vizChartInstances[panelId] = new Chart(el6, { type: 'bar', data: { labels: tfLabels, datasets: [{ label: 'Unique terms', data: tfData, backgroundColor: tfCols, borderColor: tfCols, borderWidth: 1 }] }, options: { indexAxis: 'y', responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { beginAtZero: true } } } });
    }
  } else if (panelId === 'viz-vocab-diversity' && typeof Chart !== 'undefined') {
    var el7 = document.getElementById('chart-vocab-diversity');
    var vd = data.vocabDiversity || [];
    if (el7 && vd.length > 0) {
      var vdLabels = vd.map(function(d){ return d.display_name; });
      var vdRatio = vd.map(function(d){
        if (tvLang === 'en') return ((d.ratio_eng != null ? d.ratio_eng : d.ratio) * 100);
        if (tvLang === 'ru') return ((d.ratio_rus != null ? d.ratio_rus : d.ratio) * 100);
        return d.ratio * 100;
      });
      var vdBarLabel = tvLang === 'en' ? 'TTR English (%)' : (tvLang === 'ru' ? 'TTR Russian (%)' : 'Type-token ratio (%)');
      vizChartInstances[panelId] = new Chart(el7, { type: 'bar', data: { labels: vdLabels, datasets: [{ label: vdBarLabel, data: vdRatio, backgroundColor: '#0d9488', borderColor: '#0d9488', borderWidth: 1 }] }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { y: { beginAtZero: true } } } });
    }
  } else if (panelId === 'viz-trends' && typeof Chart !== 'undefined') {
    var el8 = document.getElementById('chart-trends');
    var tr = data.trends || {};
    if (el8 && tr.labels && tr.labels.length > 0 && catOrder.length > 0) {
      var trDs = catOrder.slice(0, 8).map(function(c){ return { label: c, data: (tr.catData && tr.catData[c]) || [], borderColor: catCols[c] || '#8b7355', backgroundColor: 'transparent', borderWidth: 2 }; });
      vizChartInstances[panelId] = new Chart(el8, { type: 'line', data: { labels: tr.labels, datasets: trDs }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true } }, scales: { x: { }, y: { beginAtZero: true } } } });
    }
  } else if (panelId === 'viz-segment-length' && typeof Chart !== 'undefined') {
    var el9 = document.getElementById('chart-segment-length');
    var sla = data.segmentLengthVsAccuracy || [];
    var statEl = document.getElementById('segment-length-best-stat');
    if (statEl && sla.length > 0) {
      var BIN_SIZE = 25;
      var MIN_RANGE_SEGMENTS = 15;
      var MIN_SINGLE_SEGMENTS = 5;
      var MIN_LENGTH = 50;
      var L = function(k){ return typeof t === 'function' ? t(k) : k; };
      function compute(matchFn) {
        var bins = {}, exact = {};
        sla.forEach(function(p){
          var segL = vizSegmentLenAxis(p, tvLang);
          if (segL < MIN_LENGTH) return;
          var bin = Math.floor(segL / BIN_SIZE) * BIN_SIZE;
          bins[bin] = bins[bin] || { match: 0, total: 0 };
          bins[bin].total++;
          if (matchFn(p)) bins[bin].match++;
          exact[segL] = exact[segL] || { match: 0, total: 0 };
          exact[segL].total++;
          if (matchFn(p)) exact[segL].match++;
        });
        var binsList = Object.keys(bins).map(Number).filter(function(b){ return bins[b].total >= MIN_RANGE_SEGMENTS; }).map(function(b){ return { lo: b, hi: b + BIN_SIZE - 1, acc: bins[b].match / bins[b].total, n: bins[b].total }; });
        binsList.sort(function(a,b){ return b.acc - a.acc; });
        var bestRange = binsList[0] || null;
        var rangeTies = bestRange ? binsList.filter(function(x){ return Math.abs(x.acc - bestRange.acc) < 0.001; }) : [];
        var exactList = Object.keys(exact).map(Number).filter(function(len){ return exact[len].total >= MIN_SINGLE_SEGMENTS; }).map(function(len){ return { len: len, acc: exact[len].match / exact[len].total, n: exact[len].total }; });
        exactList.sort(function(a,b){ return b.acc - a.acc; });
        var bestSingle = exactList[0] || null;
        return { range: bestRange, rangeTies: rangeTies, single: bestSingle };
      }
      var both = compute(function(p){ return p.both_match; });
      var cat = compute(function(p){ return p.category_match; });
      var fram = compute(function(p){ return p.framing_match; });
      function fmtRange(r){ return r.rangeTies.map(function(t){ return t.lo + '-' + t.hi + ' chars (' + Math.round(t.acc*100) + '%, ' + t.n + ' seg)'; }).join(', '); }
      function fmtSingle(s){ return s ? s.len + ' chars (' + Math.round(s.acc*100) + '%, ' + s.n + ' seg)' : L('viz_segment_insufficient'); }
      var html = '<strong>' + L('viz_segment_most_accurate') + ':</strong><br/>';
      html += '<span style="font-weight:500;">' + L('viz_segment_both') + '</span> - ' + L('viz_segment_range') + ': ' + (both.range ? fmtRange(both) : L('viz_segment_insufficient')) + '; ' + L('viz_segment_single') + ': ' + fmtSingle(both.single) + '<br/>';
      html += '<span style="font-weight:500;">' + L('viz_segment_category') + '</span> - ' + L('viz_segment_range') + ': ' + (cat.range ? fmtRange(cat) : L('viz_segment_insufficient')) + '; ' + L('viz_segment_single') + ': ' + fmtSingle(cat.single) + '<br/>';
      html += '<span style="font-weight:500;">' + L('viz_segment_framing') + '</span> - ' + L('viz_segment_range') + ': ' + (fram.range ? fmtRange(fram) : L('viz_segment_insufficient')) + '; ' + L('viz_segment_single') + ': ' + fmtSingle(fram.single);
      statEl.innerHTML = html;
    }
    if (el9 && sla.length > 0) {
      function jitter(base, r) { return base + (Math.random() - 0.5) * r; }
      var matchPts = sla.filter(function(p){ return p.both_match; }).map(function(p){ return { x: vizSegmentLenAxis(p, tvLang), y: jitter(1, 0.15) }; });
      var noMatchPts = sla.filter(function(p){ return !p.both_match; }).map(function(p){ return { x: vizSegmentLenAxis(p, tvLang), y: jitter(0, 0.15) }; });
      var slCfg = (cfg.config && cfg.config.segment_length) ? cfg.config.segment_length : { scale: 100, x_tick_step: 0 };
      var scale = Math.max(25, Math.min(500, parseInt(slCfg.scale, 10) || 100));
      var xTickStep = parseInt(slCfg.x_tick_step, 10) || 0;
      var dataMax = Math.max.apply(null, sla.map(function(p){ return vizSegmentLenAxis(p, tvLang); })) || 500;
      var xMax = dataMax * (100 / scale);
      var xTicks = xTickStep > 0 ? { stepSize: xTickStep } : { maxTicksLimit: 80 };
      var xAxisTitle = tvLang === 'en' ? 'Segment length, English (chars)' : (tvLang === 'ru' ? 'Segment length, Russian (chars)' : 'Segment length (max EN/RU chars)');
      var xScale = { title: { display: true, text: xAxisTitle }, min: 0, max: Math.max(xMax, 50), ticks: xTicks };
      vizChartInstances[panelId] = new Chart(el9, { type: 'scatter', data: { datasets: [{ label: 'Match', data: matchPts, backgroundColor: 'rgba(21,128,61,0.5)', pointRadius: 3 }, { label: 'Mismatch', data: noMatchPts, backgroundColor: 'rgba(220,38,38,0.5)', pointRadius: 3 }] }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true } }, scales: { x: xScale, y: { min: -0.2, max: 1.2, ticks: { callback: function(v){ return v>=0.9?'Match':v<=0.1?'Mismatch':''; } } } } } });
    }
  } else if (panelId === 'viz-places-map') {
    var labMapWrap = document.getElementById('places-map-embed-wrap');
    if (labMapWrap) {
      var labIframe = labMapWrap.querySelector('iframe.doc-places-map-iframe');
      if (labIframe && typeof ensureDocPlacesMapSrcdoc === 'function') ensureDocPlacesMapSrcdoc(labIframe);
    }
  } else if (panelId === 'viz-voyant') {
    /* Voyant Cirrus iframe; no runtime rendering */
  } else if (panelId === 'viz-voyant-links') {
    /* Voyant Links iframe; no runtime rendering */
  } else if (panelId === 'viz-voyant-bubblelines') {
    /* Voyant Bubblelines iframe; no runtime rendering */
  } else if (panelId === 'viz-voyant-constellations') {
    /* Voyant Constellations iframe; no runtime rendering */
  } else if (panelId === 'viz-mismatch-flow') {
    var mf = document.getElementById('mismatch-flow-container');
    var flow = data.mismatchFlow || [];
    var fo = data.framOrder || [];
    var shortNames = {};
    fo.forEach(function(f){ shortNames[f] = f.length > 20 ? f.replace('Ideological Framing (Discrediting)','Ideol. (Discr.)').replace('Ideological Phrasing (Normalizing)','Ideol. (Norm.)').replace('Generic / Neutral Language','Generic').replace('Institutional / Bureaucratic Lingo','Institutional').replace('Action-Focused Language','Action-Focused') : f; });
    if (mf && fo.length > 0) {
      var matrix = {};
      flow.forEach(function(x){ matrix[x.llm + '|' + x.human] = x.count; });
      var mismatches = [];
      fo.forEach(function(llm, ri){
        fo.forEach(function(human, ci){
          if (ri !== ci) { var c = matrix[llm + '|' + human] || 0; if (c > 0) mismatches.push({llm:llm,human:human,v:c}); }
        });
      });
      mismatches.sort(function(a,b){ return b.v - a.v; });
      var interp = function(llm, human) {
        if ((llm.indexOf('Generic') >= 0 || llm === 'Generic / Neutral Language') && (human.indexOf('Ideological') >= 0 || human.indexOf('Discrediting') >= 0)) return 'AI overgeneralizes';
        if ((llm.indexOf('Ideological') >= 0) && (human.indexOf('Generic') >= 0 || human === 'Generic / Neutral Language')) return 'AI over-specifies';
        if (llm.indexOf('Discrediting') >= 0 && human.indexOf('Normalizing') >= 0) return 'AI confuses discrediting vs normalizing';
        if (llm.indexOf('Normalizing') >= 0 && human.indexOf('Discrediting') >= 0) return 'AI confuses normalizing vs discrediting';
        return 'Mismatch';
      };
      var callout = mismatches.length > 0 ? '<div class="confusions-callout"><h4>Top confusions (AI said → Human said)</h4><ul>' + mismatches.slice(0,5).map(function(m){ return '<li><strong>' + (shortNames[m.llm]||m.llm) + ' → ' + (shortNames[m.human]||m.human) + ':</strong> ' + m.v + ' <span class="interpret">(' + interp(m.llm,m.human) + ')</span></li>'; }).join('') + '</ul></div>' : '';
      var header1 = '<tr><th class="axis-corner"></th><th colspan="' + fo.length + '" class="axis-human">Human said</th></tr>';
      var header2 = '<tr><th class="axis-llm">AI said</th>' + fo.map(function(f){ return '<th>' + (shortNames[f]||f) + '</th>'; }).join('') + '</tr>';
      var body = fo.map(function(llm, ri){
        var cells = fo.map(function(human, ci){
          var v = matrix[llm + '|' + human] || 0;
          var cls = ri === ci ? 'cell-match' : (v > 0 ? 'cell-mismatch' : 'cell-empty');
          return '<td class="' + cls + '">' + (v || '') + '</td>';
        });
        return '<tr><td class="row-label">' + (shortNames[llm]||llm) + '</td>' + cells.join('') + '</tr>';
      }).join('');
      mf.innerHTML = callout + '<table class="flow-matrix"><thead>' + header1 + header2 + '</thead><tbody>' + body + '</tbody></table>';
    }
  } else if (panelId === 'viz-doc-fingerprint') {
    var fp = document.getElementById('doc-fingerprint-container');
    var leg = document.getElementById('doc-fingerprint-legend');
    var docs = data.docFingerprint || [];
    var fo = data.framOrder || [];
    var framCols = data.framColours || {};
    if (fp && docs.length > 0 && fo.length > 0) {
      fp.innerHTML = docs.map(function(d){
        var total = d.mix.reduce(function(a,b){ return a+b; }, 0) || 1;
        var bars = d.mix.map(function(v, i){
          var pct = (v / total * 100);
          var col = framCols[fo[i]] || '#8b7355';
          return '<span style="flex:' + pct + '; background:' + col + ';" title="' + (fo[i]||'') + ': ' + v + '"></span>';
        }).join('');
        return '<div class="fingerprint-item"><span class="fingerprint-doc">' + (d.display_name || d.doc_id) + '</span><div class="fingerprint-bar">' + bars + '</div></div>';
      }).join('');
      if (leg) leg.innerHTML = fo.map(function(f){ var col = framCols[f] || '#8b7355'; return '<span><span class="swatch" style="background:' + col + '"></span>' + (f.length > 25 ? f.substring(0,22) + '...' : f) + '</span>'; }).join('');
    }
  } else if (panelId === 'viz-doc-similarity') {
    var simEl = document.getElementById('doc-similarity-matrix');
    var sim = data.docSimilarity || {};
    var docNames = {};
    (data.perDoc || []).forEach(function(d){ docNames[d.display_name] = d.display_name; });
    var ids = Object.keys(sim);
    if (simEl && ids.length > 0) {
      var header = '<thead><tr><th></th>' + ids.map(function(id){ var d = (data.perDoc || []).find(function(p){ return p.doc_id === id || (p.display_name && p.display_name === id); }); return '<th>' + (d ? d.display_name : id) + '</th>'; }).join('') + '</tr></thead>';
      var body = ids.map(function(id, i){
        var d = (data.perDoc || []).find(function(p){ return p.doc_id === id; });
        var name = d ? d.display_name : id;
        var cells = ids.map(function(jd, j){
          var v = sim[id] && sim[id][jd] !== undefined ? sim[id][jd] : (i === j ? '-' : '');
          var cls = i === j ? 'cell-diag' : (v >= 0.85 ? 'cell-high' : (v >= 0.7 ? 'cell-mid' : 'cell-low'));
          return '<td class="' + cls + '">' + (i === j ? '-' : (typeof v === 'number' ? v.toFixed(2) : v)) + '</td>';
        }).join('');
        return '<tr><th>' + name + '</th>' + cells + '</tr>';
      }).join('');
      simEl.innerHTML = header + '<tbody>' + body + '</tbody>';
    }
  } else if (panelId === 'viz-terms-by-framing') {
    var tbf = document.getElementById('terms-by-framing-container');
    var tbfData = vizSliceTermsTopN(vizPickTermsByFramingDetailed(data, tvLang), termsTopN);
    var fo = data.framOrder || [];
    var framCols = data.framColours || {};
    if (tbf && fo.length > 0) {
      tbf.innerHTML = fo.map(function(fram){
        var terms = tbfData[fram] || [];
        var col = framCols[fram] || '#8b7355';
        var maxV = terms[0] ? terms[0][1] : 1;
        var bars = terms.map(function(t){ var pct = maxV ? (t[1]/maxV*100) : 0; return '<div class="term-bar"><span class="label">' + (t[0].substring(0,50) + (t[0].length>50?'...':'')) + '</span><div class="bar-wrap"><div class="bar-fill" style="width:' + pct + '%; background:' + col + '"></div></div><span>' + t[1] + '</span></div>'; }).join('');
        return '<div class="framing-section"><h4 style="border-color:' + col + '">' + (fram.length > 30 ? fram.substring(0,27) + '...' : fram) + '</h4><div class="term-bars">' + bars + '</div></div>';
      }).join('');
    }
  } else if (panelId === 'viz-term-framing-heatmap') {
    var thEl = document.getElementById('term-framing-heatmap-table');
    var thData = vizSliceTermHeatmapRows(vizPickTermFramingHeatmap(data, tvLang), termsTopN);
    var fo = data.framOrder || [];
    var terms = Object.keys(thData);
    if (thEl) {
      if (terms.length > 0 && fo.length > 0) {
        var maxVal = 0;
        terms.forEach(function(t){ fo.forEach(function(f){ var v = (thData[t] || {})[f] || 0; if (v > maxVal) maxVal = v; }); });
        maxVal = maxVal || 1;
        function cls(v){ if (!v) return 'cell-none'; var r = v/maxVal; if (r >= 0.7) return 'cell-high'; if (r >= 0.35) return 'cell-mid'; return 'cell-low'; }
        var header = '<thead><tr><th class="term-col">Term</th>' + fo.map(function(f){ return '<th class="fram-col">' + f + '</th>'; }).join('') + '</tr></thead>';
        var body = terms.map(function(t){
          var row = thData[t] || {};
          var cells = fo.map(function(f){ var v = row[f] || 0; return '<td class="' + cls(v) + '">' + (v || '') + '</td>'; }).join('');
          return '<tr><td class="term-cell">' + (t.length > 40 ? t.substring(0,37) + '...' : t) + '</td>' + cells + '</tr>';
        }).join('');
        thEl.innerHTML = header + '<tbody>' + body + '</tbody>';
      } else {
        thEl.innerHTML = '<tbody><tr><td colspan="10" style="padding: 2rem; text-align: center; color: #6b7280;">' + (typeof t === 'function' ? t('viz_term_framing_no_data') : 'No term–framing data to show for the current selection.') + '</td></tr></tbody>';
      }
    }
  } else if (panelId === 'viz-radar' && typeof Chart !== 'undefined') {
    var el10 = document.getElementById('chart-radar');
    var perDoc = data.perDoc || [];
    var radLabels = catOrder.map(function(c){ return c; });
    var radarCfg = (cfg.config && cfg.config.radar) ? cfg.config.radar : { mode: 'single', compare_count: 3, selected_indices: [] };
    var mode = radarCfg.mode || 'single';
    var singleWrap = document.querySelector('.viz-radar-single-wrap');
    var compareWrap = document.querySelector('.viz-radar-compare-wrap');
    var sel = document.getElementById('radar-doc-select');
    var multiSel = document.getElementById('radar-doc-multiselect');
    if (singleWrap) singleWrap.style.display = (mode === 'single') ? '' : 'none';
    if (compareWrap) compareWrap.style.display = (mode === 'compare') ? '' : 'none';
    if (el10 && perDoc.length > 0 && catOrder.length > 0) {
      if (sel) { sel.innerHTML = perDoc.map(function(d,i){ return '<option value="'+i+'">'+d.display_name+'</option>'; }).join(''); sel.value = sel.options[0] ? sel.options[0].value : ''; }
      if (multiSel) {
        multiSel.innerHTML = perDoc.map(function(d,i){ return '<option value="'+i+'">'+d.display_name+'</option>'; }).join('');
        var selIdx = radarCfg.selected_indices || [];
        if (selIdx.length === 0 && perDoc.length > 0) { var maxC = Math.min(parseInt(radarCfg.compare_count, 10) || 3, perDoc.length); for (var k = 0; k < maxC; k++) selIdx.push(k); }
        for (var mi = 0; mi < multiSel.options.length; mi++) { multiSel.options[mi].selected = selIdx.indexOf(mi) >= 0; }
      }
      var radarPalette = [{ bg: 'rgba(13,148,136,0.35)', border: '#0d9488' }, { bg: 'rgba(139,0,0,0.35)', border: '#8b0000' }, { bg: 'rgba(37,99,235,0.35)', border: '#2563eb' }, { bg: 'rgba(202,138,4,0.35)', border: '#ca8a04' }, { bg: 'rgba(124,58,237,0.35)', border: '#7c3aed' }, { bg: 'rgba(220,38,38,0.35)', border: '#dc2626' }, { bg: 'rgba(21,128,61,0.35)', border: '#15803d' }, { bg: 'rgba(99,102,241,0.35)', border: '#6366f1' }];
      var datasets = [];
      if (mode === 'all') {
        var allData = radLabels.map(function(c){ return data.categories && data.categories[c] ? data.categories[c] : 0; });
        datasets = [{ label: 'All documents', data: allData, backgroundColor: 'rgba(13,148,136,0.4)', borderColor: '#0d9488', borderWidth: 2 }];
      } else if (mode === 'compare') {
        var selIndices = [];
        if (multiSel) { for (var si = 0; si < multiSel.options.length; si++) { if (multiSel.options[si].selected) selIndices.push(si); } }
        if (selIndices.length === 0 && perDoc.length > 0) selIndices = [0];
        var maxCompare = Math.min(parseInt(radarCfg.compare_count, 10) || 3, 8);
        selIndices = selIndices.slice(0, maxCompare);
        for (var di = 0; di < selIndices.length; di++) {
          var d = perDoc[selIndices[di]];
          if (d) {
            var rd = radLabels.map(function(c){ return (d.categories && d.categories[c]) || 0; });
            var pal = radarPalette[di % radarPalette.length];
            datasets.push({ label: d.display_name, data: rd, backgroundColor: pal.bg, borderColor: pal.border, borderWidth: 2 });
          }
        }
        if (datasets.length === 0 && perDoc[0]) {
          var d0 = perDoc[0];
          datasets = [{ label: d0.display_name, data: radLabels.map(function(c){ return (d0.categories && d0.categories[c]) || 0; }), backgroundColor: 'rgba(13,148,136,0.4)', borderColor: '#0d9488', borderWidth: 2 }];
        }
      } else {
        var idx = sel ? parseInt(sel.value, 10) : 0;
        if (isNaN(idx) || idx < 0) idx = 0;
        var doc = perDoc[idx] || perDoc[0];
        var radData = radLabels.map(function(c){ return (doc.categories && doc.categories[c]) || 0; });
        datasets = [{ label: doc.display_name, data: radData, backgroundColor: 'rgba(13,148,136,0.5)', borderColor: '#0d9488', borderWidth: 2 }];
      }
      vizChartInstances[panelId] = new Chart(el10, { type: 'radar', data: { labels: radLabels, datasets: datasets }, options: { responsive: true, maintainAspectRatio: false } });
      if (sel && mode === 'single') sel.onchange = function(){ var i = parseInt(sel.value,10)||0; var d = perDoc[i]; var ch = vizChartInstances[panelId]; if(d && ch){ ch.data.datasets[0].data = radLabels.map(function(c){ return (d.categories && d.categories[c]) || 0; }); ch.data.datasets[0].label = d.display_name; ch.update(); } };
      if (multiSel && mode === 'compare') multiSel.onchange = function(){ var indices = []; for (var si = 0; si < multiSel.options.length; si++) { if (multiSel.options[si].selected) indices.push(si); } var c2 = getVizConfig(); c2.config.radar = c2.config.radar || {}; c2.config.radar.selected_indices = indices; saveVizConfig(c2.selection, c2.config); renderVizPanel(panelId, data); };
    }
  } else if ((panelId === 'viz-agreement-cat' || panelId === 'viz-agreement-fram' || panelId === 'viz-mismatch') && typeof Chart !== 'undefined') {
    var agr = data.agreementStats || {};
    if (panelId === 'viz-agreement-cat') {
      var elA = document.getElementById('chart-agreement-cat');
      var abc = agr.agreement_by_cat || {};
      if (elA && Object.keys(abc).length > 0) {
        var abcLabels = Object.keys(abc);
        var abcPct = abcLabels.map(function(k){ var x=abc[k]; return x.total?Math.round(100*x.matched/x.total):0; });
        var abcCols = abcLabels.map(function(k){ return catCols[k] || '#8b7355'; });
        vizChartInstances[panelId] = new Chart(elA, { type: 'bar', data: { labels: abcLabels, datasets: [{ label: 'Agreement %', data: abcPct, backgroundColor: abcCols, borderColor: abcCols, borderWidth: 1 }] }, options: { indexAxis: 'y', responsive: true, maintainAspectRatio: false, scales: { x: { min: 0, max: 100 } } } });
      }
    } else if (panelId === 'viz-agreement-fram') {
      var elB = document.getElementById('chart-agreement-fram');
      var abf = agr.agreement_by_fram || {};
      if (elB && Object.keys(abf).length > 0) {
        var abfLabels = Object.keys(abf);
        var abfPct = abfLabels.map(function(k){ var x=abf[k]; return x.total?Math.round(100*x.matched/x.total):0; });
        var abfCols = abfLabels.map(function(k){ return framCols[k] || '#8b7355'; });
        vizChartInstances[panelId] = new Chart(elB, { type: 'bar', data: { labels: abfLabels, datasets: [{ label: 'Agreement %', data: abfPct, backgroundColor: abfCols, borderColor: abfCols, borderWidth: 1 }] }, options: { indexAxis: 'y', responsive: true, maintainAspectRatio: false, scales: { x: { min: 0, max: 100 } } } });
      }
    } else if (panelId === 'viz-mismatch') {
      var elM = document.getElementById('chart-mismatch');
      var mb = agr.mismatch_breakdown || {};
      if (elM && Object.keys(mb).length > 0) {
        var mbLabels = ['Both Match', 'Category only mismatch', 'Framing only mismatch', 'Both mismatch'];
        var mbKeys = ['both_match', 'cat_only_mismatch', 'fram_only_mismatch', 'both_mismatch'];
        var mbData = mbKeys.map(function(k){ return mb[k] || 0; });
        vizChartInstances[panelId] = new Chart(elM, { type: 'doughnut', data: { labels: mbLabels, datasets: [{ data: mbData, backgroundColor: ['#15803d','#ca8a04','#2563eb','#dc2626'], borderWidth: 1 }] }, options: { responsive: true, maintainAspectRatio: false } });
      }
    }
  } else if ((panelId === 'viz-confusion-cat' || panelId === 'viz-confusion-fram') && data.agreementStats) {
    var agr2 = data.agreementStats;
    var wrap = panelId === 'viz-confusion-cat' ? document.getElementById('confusion-cat-wrap') : document.getElementById('confusion-fram-wrap');
    var arr = panelId === 'viz-confusion-cat' ? (agr2.cat_confusion || []) : (agr2.fram_confusion || []);
    if (wrap && arr.length > 0) {
      var humanVals = {}, llmVals = {};
      arr.forEach(function(x){ humanVals[x.human]=1; llmVals[x.llm]=1; });
      var hList = Object.keys(humanVals).sort();
      var lList = Object.keys(llmVals).sort();
      var matrix = {};
      arr.forEach(function(x){ matrix[x.human+'\u2400'+x.llm] = x.count; });
      var html = '<table class="heatmap-table"><tr><th></th>'+lList.map(function(l){ return '<th>'+l+'</th>'; }).join('')+'</tr>';
      hList.forEach(function(h){ html += '<tr><th>'+h+'</th>'; lList.forEach(function(l){ var v = matrix[h+'\u2400'+l]||0; html += '<td>'+v+'</td>'; }); html += '</tr>'; });
      wrap.innerHTML = html + '</table>';
    }
  }
}
function docVizChartKey(suffix, vizKind) {
  return 'doc:' + suffix + ':' + vizKind;
}
function docVizDestroyChart(suffix, vizKind) {
  var k = docVizChartKey(suffix, vizKind);
  if (vizChartInstances[k]) {
    vizChartInstances[k].destroy();
    vizChartInstances[k] = null;
  }
}
function docVizChart(root, name) {
  return root.querySelector('.doc-viz-chart[data-doc-chart="' + name + '"]');
}
function docVizHost(root, name) {
  return root.querySelector('.doc-viz-html-host[data-doc-host="' + name + '"]');
}
function ensureDocPlacesMapSrcdoc(iframeEl) {
  if (!iframeEl || iframeEl.getAttribute('data-srcdoc-loaded') === '1') return;
  var tid = iframeEl.getAttribute('data-srcdoc-from');
  var ta = tid ? document.getElementById(tid) : null;
  if (!ta) return;
  try {
    iframeEl.srcdoc = ta.value;
    iframeEl.setAttribute('data-srcdoc-loaded', '1');
  } catch (e) {}
}
function renderDocVizPanel(root, vizKind, data) {
  if (!root || !data) return;
  var suffix = root.getAttribute('data-doc-viz-root') || '';
  var ck = docVizChartKey(suffix, vizKind);
  docVizDestroyChart(suffix, vizKind);
  var cfg = getVizConfig();
  data = mergeVizLabelSource(data, cfg);
  var termsTopN = Math.max(1, parseInt((cfg.config && cfg.config.terms_top_n != null) ? cfg.config.terms_top_n : 10, 10) || 10);
  var catOrder = data.catOrder || [];
  var framOrder = data.framOrder || [];
  var catCols = data.catColours || {};
  var framCols = data.framColours || {};
  var wcCfg = cfg.config.word_cloud || {};
  var tvLang = (cfg.config.chart_text && cfg.config.chart_text.language) ? cfg.config.chart_text.language : 'both';
  var maxWords = Math.min(parseInt(wcCfg.max_words, 10) || 80, 150);
  var weightFactor = parseFloat(wcCfg.weight_factor) || 15;
  var lang = wcCfg.language || 'both';
  var extraStop = (wcCfg.stopwords_extra || '').toLowerCase().split(new RegExp('[\\n\\r,;]+')).map(function(s){ return s.trim(); }).filter(Boolean);
  var wcPalette = ['#8b0000', '#2d5a27', '#4a5568', '#8b7355', '#2563eb', '#ca8a04', '#0d9488', '#7c3aed', '#dc2626', '#15803d'];
  function hashStr(s) { var h = 0; for (var i = 0; i < (s||'').length; i++) h = ((h << 5) - h) + s.charCodeAt(i) | 0; return Math.abs(h); }
  var wcColorFn = function(word) { return wcPalette[hashStr(word) % wcPalette.length]; };
  function wcFilteredPairs(list) {
    return (list || []).map(wcNormalizeWordCloudPair).filter(Boolean).filter(function(x) {
      return extraStop.indexOf(x[0].toLowerCase()) === -1;
    });
  }
  if (vizKind === 'wordcloud' && typeof WordCloud !== 'undefined') {
    var engWrap = root.querySelector('.doc-viz-wc-eng-wrap');
    var rusWrap = root.querySelector('.doc-viz-wc-rus-wrap');
    if (engWrap) engWrap.classList.toggle('hidden', lang === 'ru');
    if (rusWrap) rusWrap.classList.toggle('hidden', lang === 'en');
    var resolvedDocWC = resolveWordCloudLists(data, wcCfg);
    var engList = wcFilteredPairs(resolvedDocWC.eng).filter(function(e) { return wcEnglishCloudTokenOk(e[0]); }).slice(0, maxWords);
    var rusList = wcFilteredPairs(resolvedDocWC.rus).slice(0, maxWords);
    var wcEng = docVizChart(root, 'wordcloud-eng');
    if (wcEng && (lang === 'en' || lang === 'both') && engList.length > 0) {
      WordCloud(wcEng, { list: engList, gridSize: 8, weightFactor: weightFactor, fontFamily: 'Crimson Text, Georgia, serif', color: wcColorFn, rotateRatio: 0.25, backgroundColor: '#fff', shuffle: false });
    }
    var wcRus = docVizChart(root, 'wordcloud-rus');
    if (wcRus && (lang === 'ru' || lang === 'both') && rusList.length > 0) {
      WordCloud(wcRus, { list: rusList, gridSize: 8, weightFactor: weightFactor, fontFamily: 'Crimson Text, Georgia, serif', color: wcColorFn, rotateRatio: 0.25, backgroundColor: '#fff', shuffle: false });
    }
    return;
  }
  if (vizKind === 'heatmap') {
    var hmMountDoc = root.querySelector('.doc-viz-heatmap-mount');
    if (hmMountDoc && data._heatmapSlice) renderCategoryFramingHeatmap(hmMountDoc, data._heatmapSlice, catOrder, framOrder);
    return;
  }
  if (vizKind === 'places-map') {
    var mapWrap = root.querySelector('.doc-viz-places-embed-wrap');
    if (mapWrap) {
      var mapIframe = mapWrap.querySelector('iframe.doc-places-map-iframe');
      if (mapIframe && typeof ensureDocPlacesMapSrcdoc === 'function') ensureDocPlacesMapSrcdoc(mapIframe);
    }
    return;
  }
  if (typeof Chart === 'undefined') return;
  if (vizKind === 'per-doc-cat') {
    var el = docVizChart(root, 'per-doc-cat');
    if (el && data.perDoc && data.perDoc.length > 0 && catOrder.length > 0) {
      var labels = data.perDoc.map(function(d) { return d.display_name; });
      var ds = catOrder.map(function(c) { return { label: c, data: data.perDoc.map(function(d) { return (d.categories && d.categories[c]) || 0; }), backgroundColor: catCols[c] || '#8b7355', borderColor: catCols[c] || '#8b7355', borderWidth: 1 }; });
      vizChartInstances[ck] = new Chart(el, { type: 'bar', data: { labels: labels, datasets: ds }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true } }, scales: { x: { stacked: true }, y: { stacked: true, beginAtZero: true } } } });
    }
  } else if (vizKind === 'per-doc-fram') {
    var el2 = docVizChart(root, 'per-doc-fram');
    if (el2 && data.perDoc && data.perDoc.length > 0 && framOrder.length > 0) {
      var labels2 = data.perDoc.map(function(d) { return d.display_name; });
      var ds2 = framOrder.map(function(f) { return { label: f, data: data.perDoc.map(function(d) { return (d.framings && d.framings[f]) || 0; }), backgroundColor: framCols[f] || '#8b7355', borderColor: framCols[f] || '#8b7355', borderWidth: 1 }; });
      vizChartInstances[ck] = new Chart(el2, { type: 'bar', data: { labels: labels2, datasets: ds2 }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true } }, scales: { x: { stacked: true }, y: { stacked: true, beginAtZero: true } } } });
    }
  } else if (vizKind === 'pie-cat') {
    var el3 = docVizChart(root, 'pie-cat');
    if (el3 && data.categories && Object.keys(data.categories).length > 0) {
      var catData = catOrder.map(function(c) { return data.categories[c] || 0; });
      var catColors = catOrder.map(function(c) { return catCols[c] || '#8b7355'; });
      vizChartInstances[ck] = new Chart(el3, { type: 'pie', data: { labels: catOrder, datasets: [{ data: catData, backgroundColor: catColors, borderWidth: 1 }] }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true, position: 'right' } } } });
    }
  } else if (vizKind === 'pie-fram') {
    var el4 = docVizChart(root, 'pie-fram');
    if (el4 && data.framings && Object.keys(data.framings).length > 0) {
      var framData = framOrder.map(function(f) { return data.framings[f] || 0; });
      var framColors = framOrder.map(function(f) { return framCols[f] || '#8b7355'; });
      vizChartInstances[ck] = new Chart(el4, { type: 'pie', data: { labels: framOrder, datasets: [{ data: framData, backgroundColor: framColors, borderWidth: 1 }] }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true, position: 'right' } } } });
    }
  } else if (vizKind === 'terms-cat') {
    var el5 = docVizChart(root, 'terms-cat');
    var tb = vizPickTermsByCat(data, tvLang);
    if (el5 && Object.keys(tb).length > 0) {
      var tcLabels = Object.keys(tb).sort(function(a,b){ return tb[b]-tb[a]; });
      var tcData = tcLabels.map(function(k){ return tb[k]; });
      var tcCols = tcLabels.map(function(k){ return catCols[k] || '#8b7355'; });
      vizChartInstances[ck] = new Chart(el5, { type: 'bar', data: { labels: tcLabels, datasets: [{ label: 'Unique terms', data: tcData, backgroundColor: tcCols, borderColor: tcCols, borderWidth: 1 }] }, options: { indexAxis: 'y', responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { beginAtZero: true } } } });
    }
  } else if (vizKind === 'terms-fram') {
    var el6 = docVizChart(root, 'terms-fram');
    var tbf = vizPickTermsByFram(data, tvLang);
    if (el6 && Object.keys(tbf).length > 0) {
      var tfLabels = Object.keys(tbf).sort(function(a,b){ return tbf[b]-tbf[a]; });
      var tfData = tfLabels.map(function(k){ return tbf[k]; });
      var tfCols = tfLabels.map(function(k){ return framCols[k] || '#8b7355'; });
      vizChartInstances[ck] = new Chart(el6, { type: 'bar', data: { labels: tfLabels, datasets: [{ label: 'Unique terms', data: tfData, backgroundColor: tfCols, borderColor: tfCols, borderWidth: 1 }] }, options: { indexAxis: 'y', responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { beginAtZero: true } } } });
    }
  } else if (vizKind === 'vocab-diversity') {
    var el7 = docVizChart(root, 'vocab-diversity');
    var vd = data.vocabDiversity || [];
    if (el7 && vd.length > 0) {
      var vdLabels = vd.map(function(d){ return d.display_name; });
      var vdRatio = vd.map(function(d){
        if (tvLang === 'en') return ((d.ratio_eng != null ? d.ratio_eng : d.ratio) * 100);
        if (tvLang === 'ru') return ((d.ratio_rus != null ? d.ratio_rus : d.ratio) * 100);
        return d.ratio * 100;
      });
      var vdBarLabel = tvLang === 'en' ? 'TTR English (%)' : (tvLang === 'ru' ? 'TTR Russian (%)' : 'Type-token ratio (%)');
      vizChartInstances[ck] = new Chart(el7, { type: 'bar', data: { labels: vdLabels, datasets: [{ label: vdBarLabel, data: vdRatio, backgroundColor: '#0d9488', borderColor: '#0d9488', borderWidth: 1 }] }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { y: { beginAtZero: true } } } });
    }
  } else if (vizKind === 'segment-length') {
    var el9 = docVizChart(root, 'segment-length');
    var sla = data.segmentLengthVsAccuracy || [];
    var statEl = root.querySelector('.doc-viz-segment-length-stat');
    if (statEl && sla.length > 0) {
      var BIN_SIZE = 25;
      var MIN_RANGE_SEGMENTS = 15;
      var MIN_SINGLE_SEGMENTS = 5;
      var MIN_LENGTH = 50;
      var L = function(k){ return typeof t === 'function' ? t(k) : k; };
      function compute(matchFn) {
        var bins = {}, exact = {};
        sla.forEach(function(p){
          var segL = vizSegmentLenAxis(p, tvLang);
          if (segL < MIN_LENGTH) return;
          var bin = Math.floor(segL / BIN_SIZE) * BIN_SIZE;
          bins[bin] = bins[bin] || { match: 0, total: 0 };
          bins[bin].total++;
          if (matchFn(p)) bins[bin].match++;
          exact[segL] = exact[segL] || { match: 0, total: 0 };
          exact[segL].total++;
          if (matchFn(p)) exact[segL].match++;
        });
        var binsList = Object.keys(bins).map(Number).filter(function(b){ return bins[b].total >= MIN_RANGE_SEGMENTS; }).map(function(b){ return { lo: b, hi: b + BIN_SIZE - 1, acc: bins[b].match / bins[b].total, n: bins[b].total }; });
        binsList.sort(function(a,b){ return b.acc - a.acc; });
        var bestRange = binsList[0] || null;
        var rangeTies = bestRange ? binsList.filter(function(x){ return Math.abs(x.acc - bestRange.acc) < 0.001; }) : [];
        var exactList = Object.keys(exact).map(Number).filter(function(len){ return exact[len].total >= MIN_SINGLE_SEGMENTS; }).map(function(len){ return { len: len, acc: exact[len].match / exact[len].total, n: exact[len].total }; });
        exactList.sort(function(a,b){ return b.acc - a.acc; });
        var bestSingle = exactList[0] || null;
        return { range: bestRange, rangeTies: rangeTies, single: bestSingle };
      }
      var both = compute(function(p){ return p.both_match; });
      var cat = compute(function(p){ return p.category_match; });
      var fram = compute(function(p){ return p.framing_match; });
      function fmtRange(r){ return r.rangeTies.map(function(t){ return t.lo + '-' + t.hi + ' chars (' + Math.round(t.acc*100) + '%, ' + t.n + ' seg)'; }).join(', '); }
      function fmtSingle(s){ return s ? s.len + ' chars (' + Math.round(s.acc*100) + '%, ' + s.n + ' seg)' : L('viz_segment_insufficient'); }
      var html = '<strong>' + L('viz_segment_most_accurate') + ':</strong><br/>';
      html += '<span style="font-weight:500;">' + L('viz_segment_both') + '</span> - ' + L('viz_segment_range') + ': ' + (both.range ? fmtRange(both) : L('viz_segment_insufficient')) + '; ' + L('viz_segment_single') + ': ' + fmtSingle(both.single) + '<br/>';
      html += '<span style="font-weight:500;">' + L('viz_segment_category') + '</span> - ' + L('viz_segment_range') + ': ' + (cat.range ? fmtRange(cat) : L('viz_segment_insufficient')) + '; ' + L('viz_segment_single') + ': ' + fmtSingle(cat.single) + '<br/>';
      html += '<span style="font-weight:500;">' + L('viz_segment_framing') + '</span> - ' + L('viz_segment_range') + ': ' + (fram.range ? fmtRange(fram) : L('viz_segment_insufficient')) + '; ' + L('viz_segment_single') + ': ' + fmtSingle(fram.single);
      statEl.innerHTML = html;
    }
    if (el9 && sla.length > 0) {
      function jitter(base, r) { return base + (Math.random() - 0.5) * r; }
      var matchPts = sla.filter(function(p){ return p.both_match; }).map(function(p){ return { x: vizSegmentLenAxis(p, tvLang), y: jitter(1, 0.15) }; });
      var noMatchPts = sla.filter(function(p){ return !p.both_match; }).map(function(p){ return { x: vizSegmentLenAxis(p, tvLang), y: jitter(0, 0.15) }; });
      var slCfg = (cfg.config && cfg.config.segment_length) ? cfg.config.segment_length : { scale: 100, x_tick_step: 0 };
      var scale = Math.max(25, Math.min(500, parseInt(slCfg.scale, 10) || 100));
      var xTickStep = parseInt(slCfg.x_tick_step, 10) || 0;
      var dataMax = Math.max.apply(null, sla.map(function(p){ return vizSegmentLenAxis(p, tvLang); })) || 500;
      var xMax = dataMax * (100 / scale);
      var xTicks = xTickStep > 0 ? { stepSize: xTickStep } : { maxTicksLimit: 80 };
      var xAxisTitle = tvLang === 'en' ? 'Segment length, English (chars)' : (tvLang === 'ru' ? 'Segment length, Russian (chars)' : 'Segment length (max EN/RU chars)');
      var xScale = { title: { display: true, text: xAxisTitle }, min: 0, max: Math.max(xMax, 50), ticks: xTicks };
      vizChartInstances[ck] = new Chart(el9, { type: 'scatter', data: { datasets: [{ label: 'Match', data: matchPts, backgroundColor: 'rgba(21,128,61,0.5)', pointRadius: 3 }, { label: 'Mismatch', data: noMatchPts, backgroundColor: 'rgba(220,38,38,0.5)', pointRadius: 3 }] }, options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: true } }, scales: { x: xScale, y: { min: -0.2, max: 1.2, ticks: { callback: function(v){ return v>=0.9?'Match':v<=0.1?'Mismatch':''; } } } } } });
    }
  } else if (vizKind === 'radar') {
    var el10 = docVizChart(root, 'radar');
    var perDoc = data.perDoc || [];
    var radLabels = catOrder.map(function(c){ return c; });
    if (el10 && perDoc.length > 0 && catOrder.length > 0) {
      var doc = perDoc[0];
      var radData = radLabels.map(function(c){ return (doc.categories && doc.categories[c]) || 0; });
      vizChartInstances[ck] = new Chart(el10, { type: 'radar', data: { labels: radLabels, datasets: [{ label: doc.display_name, data: radData, backgroundColor: 'rgba(13,148,136,0.5)', borderColor: '#0d9488', borderWidth: 2 }] }, options: { responsive: true, maintainAspectRatio: false } });
    }
  } else if (vizKind === 'mismatch-flow') {
    var mf = docVizHost(root, 'mismatch-flow');
    var flow = data.mismatchFlow || [];
    var fo = data.framOrder || [];
    var shortNames = {};
    fo.forEach(function(f){ shortNames[f] = f.length > 20 ? f.replace('Ideological Framing (Discrediting)','Ideol. (Discr.)').replace('Ideological Phrasing (Normalizing)','Ideol. (Norm.)').replace('Generic / Neutral Language','Generic').replace('Institutional / Bureaucratic Lingo','Institutional').replace('Action-Focused Language','Action-Focused') : f; });
    if (mf && fo.length > 0) {
      var matrix = {};
      flow.forEach(function(x){ matrix[x.llm + '|' + x.human] = x.count; });
      var mismatches = [];
      fo.forEach(function(llm, ri){
        fo.forEach(function(human, ci){
          if (ri !== ci) { var c = matrix[llm + '|' + human] || 0; if (c > 0) mismatches.push({llm:llm,human:human,v:c}); }
        });
      });
      mismatches.sort(function(a,b){ return b.v - a.v; });
      var interp = function(llm, human) {
        if ((llm.indexOf('Generic') >= 0 || llm === 'Generic / Neutral Language') && (human.indexOf('Ideological') >= 0 || human.indexOf('Discrediting') >= 0)) return 'AI overgeneralizes';
        if ((llm.indexOf('Ideological') >= 0) && (human.indexOf('Generic') >= 0 || human === 'Generic / Neutral Language')) return 'AI over-specifies';
        if (llm.indexOf('Discrediting') >= 0 && human.indexOf('Normalizing') >= 0) return 'AI confuses discrediting vs normalizing';
        if (llm.indexOf('Normalizing') >= 0 && human.indexOf('Discrediting') >= 0) return 'AI confuses normalizing vs discrediting';
        return 'Mismatch';
      };
      var callout = mismatches.length > 0 ? '<div class="confusions-callout"><h4>Top confusions (AI said → Human said)</h4><ul>' + mismatches.slice(0,5).map(function(m){ return '<li><strong>' + (shortNames[m.llm]||m.llm) + ' → ' + (shortNames[m.human]||m.human) + ':</strong> ' + m.v + ' <span class="interpret">(' + interp(m.llm,m.human) + ')</span></li>'; }).join('') + '</ul></div>' : '';
      var header1 = '<tr><th class="axis-corner"></th><th colspan="' + fo.length + '" class="axis-human">Human said</th></tr>';
      var header2 = '<tr><th class="axis-llm">AI said</th>' + fo.map(function(f){ return '<th>' + (shortNames[f]||f) + '</th>'; }).join('') + '</tr>';
      var body = fo.map(function(llm, ri){
        var cells = fo.map(function(human, ci){
          var v = matrix[llm + '|' + human] || 0;
          var cls = ri === ci ? 'cell-match' : (v > 0 ? 'cell-mismatch' : 'cell-empty');
          return '<td class="' + cls + '">' + (v || '') + '</td>';
        });
        return '<tr><td class="row-label">' + (shortNames[llm]||llm) + '</td>' + cells.join('') + '</tr>';
      }).join('');
      mf.innerHTML = callout + '<table class="flow-matrix"><thead>' + header1 + header2 + '</thead><tbody>' + body + '</tbody></table>';
    }
  } else if (vizKind === 'doc-fingerprint') {
    var fp = docVizHost(root, 'doc-fingerprint');
    var leg = docVizHost(root, 'doc-fingerprint-legend');
    var docs = data.docFingerprint || [];
    var fo = data.framOrder || [];
    var framCols2 = data.framColours || {};
    if (fp && docs.length > 0 && fo.length > 0) {
      fp.innerHTML = docs.map(function(d){
        var total = d.mix.reduce(function(a,b){ return a+b; }, 0) || 1;
        var bars = d.mix.map(function(v, i){
          var pct = (v / total * 100);
          var col = framCols2[fo[i]] || '#8b7355';
          return '<span style="flex:' + pct + '; background:' + col + ';" title="' + (fo[i]||'') + ': ' + v + '"></span>';
        }).join('');
        return '<div class="fingerprint-item"><span class="fingerprint-doc">' + (d.display_name || d.doc_id) + '</span><div class="fingerprint-bar">' + bars + '</div></div>';
      }).join('');
      if (leg) leg.innerHTML = fo.map(function(f){ var col = framCols2[f] || '#8b7355'; return '<span><span class="swatch" style="background:' + col + '"></span>' + (f.length > 25 ? f.substring(0,22) + '...' : f) + '</span>'; }).join('');
    }
  } else if (vizKind === 'terms-by-framing') {
    var tbf = docVizHost(root, 'terms-by-framing');
    var tbfData = vizSliceTermsTopN(vizPickTermsByFramingDetailed(data, tvLang), termsTopN);
    var fo = data.framOrder || [];
    var framCols3 = data.framColours || {};
    if (tbf && fo.length > 0) {
      tbf.innerHTML = fo.map(function(fram){
        var terms = tbfData[fram] || [];
        var col = framCols3[fram] || '#8b7355';
        var maxV = terms[0] ? terms[0][1] : 1;
        var bars = terms.map(function(tx){ var pct = maxV ? (tx[1]/maxV*100) : 0; return '<div class="term-bar"><span class="label">' + (tx[0].substring(0,50) + (tx[0].length>50?'...':'')) + '</span><div class="bar-wrap"><div class="bar-fill" style="width:' + pct + '%; background:' + col + '"></div></div><span>' + tx[1] + '</span></div>'; }).join('');
        return '<div class="framing-section"><h4 style="border-color:' + col + '">' + (fram.length > 30 ? fram.substring(0,27) + '...' : fram) + '</h4><div class="term-bars">' + bars + '</div></div>';
      }).join('');
    }
  } else if (vizKind === 'term-framing-heatmap') {
    var thEl = docVizHost(root, 'term-framing-heatmap');
    var thData = vizSliceTermHeatmapRows(vizPickTermFramingHeatmap(data, tvLang), termsTopN);
    var fo = data.framOrder || [];
    var terms = Object.keys(thData);
    if (thEl) {
      if (terms.length > 0 && fo.length > 0) {
        var maxVal = 0;
        terms.forEach(function(tx){ fo.forEach(function(f){ var v = (thData[tx] || {})[f] || 0; if (v > maxVal) maxVal = v; }); });
        maxVal = maxVal || 1;
        function cls(v){ if (!v) return 'cell-none'; var r = v/maxVal; if (r >= 0.7) return 'cell-high'; if (r >= 0.35) return 'cell-mid'; return 'cell-low'; }
        var header = '<thead><tr><th class="term-col">Term</th>' + fo.map(function(f){ return '<th class="fram-col">' + f + '</th>'; }).join('') + '</tr></thead>';
        var body = terms.map(function(tx){
          var row = thData[tx] || {};
          var cells = fo.map(function(f){ var v = row[f] || 0; return '<td class="' + cls(v) + '">' + (v || '') + '</td>'; }).join('');
          return '<tr><td class="term-cell">' + (tx.length > 40 ? tx.substring(0,37) + '...' : tx) + '</td>' + cells + '</tr>';
        }).join('');
        thEl.innerHTML = header + '<tbody>' + body + '</tbody>';
      } else {
        thEl.innerHTML = '<tbody><tr><td colspan="10" style="padding: 2rem; text-align: center; color: #6b7280;">' + (typeof t === 'function' ? t('viz_term_framing_no_data') : 'No term–framing data to show for the current selection.') + '</td></tr></tbody>';
      }
    }
  }
}
function initDocViz(root) {
  if (!root || root.getAttribute('data-doc-viz-inited') === '1') return;
  var suffix = root.getAttribute('data-doc-viz-root');
  if (!suffix) return;
  var jsonEl = document.getElementById('viz-data-' + suffix);
  if (!jsonEl) return;
  var rawTop;
  try { rawTop = JSON.parse(jsonEl.textContent); } catch (e) { return; }
  var multiDoc = !!(rawTop.vizMultiMode && rawTop.vizExperiments && rawTop.vizExperiments.length > 1);
  var reportDocId = root.getAttribute('data-report-doc-id') || '';
  var idx = multiDoc ? getDocExperimentIndex(reportDocId) : 0;
  if (multiDoc) {
    if (idx < 0 || idx >= rawTop.vizExperiments.length) idx = 0;
    var ex0 = rawTop.vizExperiments[idx];
    if (ex0) {
      var hm0 = root.querySelector('.doc-viz-heatmap-mount');
      if (hm0 && ex0.heatmapHtml) hm0.innerHTML = ex0.heatmapHtml;
      var plw0 = root.querySelector('.doc-viz-places-embed-wrap');
      if (plw0 && ex0.placesEmbedHtml != null) plw0.innerHTML = ex0.placesEmbedHtml;
    }
  }
  var data = multiDoc ? (rawTop.vizExperiments[idx] && rawTop.vizExperiments[idx].payload) : rawTop;
  if (!data || typeof data !== 'object') return;
  root.setAttribute('data-doc-viz-inited', '1');
  var sel = document.getElementById('viz-select-' + suffix);
  var panels = root.querySelectorAll('.doc-viz-panel');
  var docCtx = { suffix: suffix, root: root };
  function showPanel(kind) {
    panels.forEach(function(p) {
      p.classList.toggle('active', p.getAttribute('data-doc-viz') === kind);
    });
    renderDocVizPanel(root, kind, data);
    if (typeof buildConfigPanel === 'function') buildConfigPanel('viz-' + kind, data, docCtx);
  }
  var cfgBody = document.getElementById('viz-config-body-' + suffix);
  if (cfgBody && !cfgBody.getAttribute('data-doc-cfg-bound')) {
    cfgBody.setAttribute('data-doc-cfg-bound', '1');
    cfgBody.addEventListener('change', function(e) {
      var tgt = e.target;
      if (!tgt || !tgt.id) return;
      var sufStr = '-' + suffix;
      if (tgt.id.slice(-sufStr.length) !== sufStr) return;
      var baseId = tgt.id.slice(0, -sufStr.length);
      var c = getVizConfig();
      c.config.word_cloud = c.config.word_cloud || {};
      c.config.radar = c.config.radar || {};
      c.config.segment_length = c.config.segment_length || {};
      c.config.chart_text = c.config.chart_text || {};
      if (baseId === 'viz-max-words') c.config.word_cloud.max_words = parseInt(tgt.value, 10) || 80;
      if (baseId === 'viz-weight-factor') c.config.word_cloud.weight_factor = parseFloat(tgt.value) || 15;
      if (baseId === 'viz-language') c.config.word_cloud.language = tgt.value || 'both';
      if (baseId === 'viz-stopwords-extra') c.config.word_cloud.stopwords_extra = tgt.value || '';
      if (baseId === 'viz-text-source') c.config.word_cloud.text_source = tgt.value || 'full_documents';
      if (baseId === 'viz-wc-category') c.config.word_cloud.filter_category = tgt.value || '';
      if (baseId === 'viz-wc-framing') c.config.word_cloud.filter_framing = tgt.value || '';
      if (baseId === 'viz-radar-mode') c.config.radar.mode = tgt.value || 'single';
      if (baseId === 'viz-radar-compare-count') c.config.radar.compare_count = parseInt(tgt.value, 10) || 3;
      if (baseId === 'viz-segment-scale') c.config.segment_length.scale = parseInt(tgt.value, 10) || 100;
      if (baseId === 'viz-segment-x-step') c.config.segment_length.x_tick_step = parseInt(tgt.value, 10);
      if (baseId === 'viz-chart-text-lang') c.config.chart_text.language = tgt.value || 'both';
      if (baseId === 'viz-label-source') c.config.label_source = tgt.value || 'llm';
      if (baseId === 'viz-terms-top-n') c.config.terms_top_n = parseInt(tgt.value, 10) || 10;
      if (baseId && (/^viz-(max-words|weight-factor|language|stopwords-extra|text-source|wc-category|wc-framing|chart-text-lang|label-source|terms-top-n)$/.test(baseId) || /^viz-radar-(mode|compare-count)$/.test(baseId) || /^viz-segment-(scale|x-step)$/.test(baseId))) {
        saveVizConfig(c.selection, c.config);
        var vk = sel ? sel.value : 'places-map';
        renderDocVizPanel(root, vk, data);
        if (typeof buildConfigPanel === 'function') buildConfigPanel('viz-' + vk, data, docCtx);
      }
    });
  }
  if (sel) {
    var docInitial = resolveInitialVizSelection(sel);
    sel.value = docInitial;
    sortVizSelectOptions(sel);
    sel.addEventListener('change', function() { showPanel(sel.value); });
    showPanel(docInitial);
  }
}
function setupDocVizTriggers() {
  document.querySelectorAll('details.doc-viz-details').forEach(function(det) {
    det.addEventListener('toggle', function() {
      if (!det.open) return;
      var sec = det.querySelector('[data-doc-viz-root]');
      if (sec && typeof initDocViz === 'function') initDocViz(sec);
    });
  });
}

function buildConfigPanel(panelId, data, docCtx) {
  docCtx = docCtx || null;
  var isDoc = !!(docCtx && docCtx.suffix);
  var suf = isDoc ? ('-' + docCtx.suffix) : '';
  var bodyId = isDoc ? ('viz-config-body-' + docCtx.suffix) : 'viz-config-body';
  var body = document.getElementById(bodyId);
  if (!body) return;
  body.innerHTML = '';
  function fid(base) { return base + suf; }
  function persistDocViz() {
    if (!isDoc || !docCtx.root) return;
    var selEl = document.getElementById('viz-select-' + docCtx.suffix);
    var vk = selEl ? selEl.value : 'places-map';
    renderDocVizPanel(docCtx.root, vk, data);
  }
  if (panelId === 'viz-wordcloud') {
    var cfg = getVizConfig();
    var wc = cfg.config.word_cloud || {};
    var cats = data.catOrder || [];
    var frams = data.framOrder || [];
    var rowSrc = document.createElement('div');
    rowSrc.className = 'viz-config-row viz-config-full';
    var srcLbl = document.createElement('label');
    srcLbl.textContent = (typeof t === 'function' ? t('viz_config_wc_text_source') : 'Text source:');
    srcLbl.htmlFor = fid('viz-text-source');
    var srcSel = document.createElement('select');
    srcSel.id = fid('viz-text-source');
    [['full_documents', typeof t === 'function' ? t('viz_text_source_full_documents') : 'Full documents'], ['aligned_segments', typeof t === 'function' ? t('viz_text_source_aligned_segments') : 'Aligned segments']].forEach(function(pair) {
      var o = document.createElement('option');
      o.value = pair[0];
      o.textContent = pair[1];
      srcSel.appendChild(o);
    });
    srcSel.value = wc.text_source || 'full_documents';
    rowSrc.appendChild(srcLbl);
    rowSrc.appendChild(srcSel);
    body.appendChild(rowSrc);
    var rowCat = document.createElement('div');
    rowCat.className = 'viz-config-row viz-config-full';
    var catLbl = document.createElement('label');
    catLbl.textContent = (typeof t === 'function' ? t('viz_wc_filter_category') : 'Category filter:');
    catLbl.htmlFor = fid('viz-wc-category');
    var catSel = document.createElement('select');
    catSel.id = fid('viz-wc-category');
    var catAll = document.createElement('option');
    catAll.value = '';
    catAll.textContent = typeof t === 'function' ? t('viz_wc_filter_all_option') : 'All';
    catSel.appendChild(catAll);
    cats.forEach(function(c) {
      var o = document.createElement('option');
      o.value = c;
      o.textContent = c;
      catSel.appendChild(o);
    });
    catSel.value = wc.filter_category || '';
    rowCat.appendChild(catLbl);
    rowCat.appendChild(catSel);
    body.appendChild(rowCat);
    var rowFram = document.createElement('div');
    rowFram.className = 'viz-config-row viz-config-full';
    var framLbl = document.createElement('label');
    framLbl.textContent = (typeof t === 'function' ? t('viz_wc_filter_framing') : 'Framing filter:');
    framLbl.htmlFor = fid('viz-wc-framing');
    var framSel = document.createElement('select');
    framSel.id = fid('viz-wc-framing');
    var framAll = document.createElement('option');
    framAll.value = '';
    framAll.textContent = typeof t === 'function' ? t('viz_wc_filter_all_option') : 'All';
    framSel.appendChild(framAll);
    frams.forEach(function(f) {
      var o = document.createElement('option');
      o.value = f;
      o.textContent = f;
      framSel.appendChild(o);
    });
    framSel.value = wc.filter_framing || '';
    rowFram.appendChild(framLbl);
    rowFram.appendChild(framSel);
    body.appendChild(rowFram);
    var row1 = document.createElement('div');
    row1.className = 'viz-config-row';
    var maxLbl = document.createElement('label');
    maxLbl.textContent = (typeof t === 'function' ? t('viz_config_max_words') : 'Max words:');
    maxLbl.htmlFor = fid('viz-max-words');
    var maxIn = document.createElement('input');
    maxIn.type = 'number';
    maxIn.id = fid('viz-max-words');
    maxIn.min = '10';
    maxIn.max = '200';
    maxIn.value = wc.max_words || 80;
    row1.appendChild(maxLbl);
    row1.appendChild(maxIn);
    body.appendChild(row1);
    var row2 = document.createElement('div');
    row2.className = 'viz-config-row';
    var wfLbl = document.createElement('label');
    wfLbl.textContent = (typeof t === 'function' ? t('viz_config_weight_factor') : 'Size factor:');
    var wfIn = document.createElement('input');
    wfIn.type = 'number';
    wfIn.id = fid('viz-weight-factor');
    wfIn.min = '1';
    wfIn.max = '40';
    wfIn.step = '0.5';
    wfIn.value = wc.weight_factor || 15;
    row2.appendChild(wfLbl);
    row2.appendChild(wfIn);
    body.appendChild(row2);
    var row3 = document.createElement('div');
    row3.className = 'viz-config-row viz-config-full';
    var langLbl = document.createElement('label');
    langLbl.textContent = (typeof t === 'function' ? t('viz_config_language') : 'Language:');
    var langSel = document.createElement('select');
    langSel.id = fid('viz-language');
    ['en', 'ru', 'both'].forEach(function(v) {
      var opt = document.createElement('option');
      opt.value = v;
      opt.textContent = v === 'en' ? (typeof t === 'function' ? t('english') : 'English') : (v === 'ru' ? (typeof t === 'function' ? t('russian_original') : 'Russian') : (typeof t === 'function' ? t('viz_both') : 'Both'));
      langSel.appendChild(opt);
    });
    langSel.value = wc.language || 'both';
    row3.appendChild(langLbl);
    row3.appendChild(langSel);
    body.appendChild(row3);
    var row4 = document.createElement('div');
    row4.className = 'viz-config-row viz-config-full';
    var swLbl = document.createElement('label');
    swLbl.textContent = (typeof t === 'function' ? t('viz_config_stopwords') : 'Additional stopwords (one per line):');
    swLbl.style.display = 'block';
    swLbl.style.marginBottom = '0.25rem';
    var swTa = document.createElement('textarea');
    swTa.id = fid('viz-stopwords-extra');
    swTa.rows = 3;
    swTa.placeholder = 'the, and, и, в, не...';
    swTa.value = wc.stopwords_extra || '';
    swTa.style.width = '100%';
    row4.appendChild(swLbl);
    row4.appendChild(swTa);
    var applyBtn = document.createElement('button');
    applyBtn.type = 'button';
    applyBtn.setAttribute('data-i18n', 'viz_config_apply');
    applyBtn.textContent = (typeof t === 'function' ? t('viz_config_apply') : 'Apply');
    applyBtn.className = 'viz-apply-btn';
    applyBtn.onclick = function() {
      var c = getVizConfig();
      c.config.word_cloud = c.config.word_cloud || {};
      var ta = document.getElementById(fid('viz-stopwords-extra'));
      if (ta) c.config.word_cloud.stopwords_extra = ta.value || '';
      saveVizConfig(c.selection, c.config);
      if (isDoc) persistDocViz();
      else renderVizPanel(panelId, data);
    };
    row4.appendChild(applyBtn);
    body.appendChild(row4);
  } else if (panelId === 'viz-radar') {
    if (isDoc) {
      var note = document.createElement('p');
      note.className = 'viz-config-doc-note';
      note.setAttribute('data-i18n', 'viz_config_doc_radar_note');
      note.textContent = (typeof t === 'function' ? t('viz_config_doc_radar_note') : 'This view shows one document profile only.');
      body.appendChild(note);
      return;
    }
    var cfgR = getVizConfig();
    var rc = cfgR.config.radar || {};
    var modeRow = document.createElement('div');
    modeRow.className = 'viz-config-row viz-config-full';
    var modeLbl = document.createElement('label');
    modeLbl.textContent = (typeof t === 'function' ? t('viz_radar_mode') : 'Mode:');
    var modeSel = document.createElement('select');
    modeSel.id = fid('viz-radar-mode');
    modeSel.innerHTML = '<option value="single">' + (typeof t === 'function' ? t('viz_radar_single') : 'Single document') + '</option><option value="compare">' + (typeof t === 'function' ? t('viz_radar_compare') : 'Compare documents') + '</option><option value="all">' + (typeof t === 'function' ? t('viz_radar_all') : 'All documents (aggregated)') + '</option>';
    modeSel.value = rc.mode || 'single';
    modeRow.appendChild(modeLbl);
    modeRow.appendChild(modeSel);
    body.appendChild(modeRow);
    var countRow = document.createElement('div');
    countRow.className = 'viz-config-row viz-config-full';
    var countLbl = document.createElement('label');
    countLbl.textContent = (typeof t === 'function' ? t('viz_radar_compare_count') : 'Documents to compare:');
    var countIn = document.createElement('input');
    countIn.type = 'number';
    countIn.id = fid('viz-radar-compare-count');
    countIn.min = '2';
    countIn.max = '10';
    countIn.value = rc.compare_count || 3;
    countRow.appendChild(countLbl);
    countRow.appendChild(countIn);
    body.appendChild(countRow);
  } else if (panelId === 'viz-segment-length') {
    var cfgS = getVizConfig();
    var sl = cfgS.config.segment_length || {};
    var scaleRow = document.createElement('div');
    scaleRow.className = 'viz-config-row viz-config-full';
    var scaleLbl = document.createElement('label');
    scaleLbl.textContent = (typeof t === 'function' ? t('viz_segment_scale') : 'Scale (zoom):');
    var scaleSel = document.createElement('select');
    scaleSel.id = fid('viz-segment-scale');
    [{v:50,t:'50% (zoom out)'},{v:75,t:'75%'},{v:100,t:'100% (full)'},{v:150,t:'150%'},{v:200,t:'200% (zoom in)'},{v:300,t:'300%'},{v:500,t:'500%'}].forEach(function(o){ var opt=document.createElement('option'); opt.value=o.v; opt.textContent=o.t; scaleSel.appendChild(opt); });
    scaleSel.value = sl.scale || 100;
    scaleRow.appendChild(scaleLbl);
    scaleRow.appendChild(scaleSel);
    body.appendChild(scaleRow);
    var stepRow = document.createElement('div');
    stepRow.className = 'viz-config-row viz-config-full';
    var stepLbl = document.createElement('label');
    stepLbl.textContent = (typeof t === 'function' ? t('viz_segment_x_step') : 'X-axis tick interval (chars):');
    var stepSel = document.createElement('select');
    stepSel.id = fid('viz-segment-x-step');
    [{v:0,t:'Auto (fine)'},{v:10,t:'10'},{v:25,t:'25'},{v:50,t:'50'},{v:100,t:'100'}].forEach(function(o){ var opt=document.createElement('option'); opt.value=o.v; opt.textContent=o.t; stepSel.appendChild(opt); });
    stepSel.value = String(sl.x_tick_step !== undefined ? sl.x_tick_step : 0);
    stepRow.appendChild(stepLbl);
    stepRow.appendChild(stepSel);
    body.appendChild(stepRow);
  }
  var chartTextPanels = { 'viz-terms-cat': 1, 'viz-terms-fram': 1, 'viz-vocab-diversity': 1, 'viz-segment-length': 1, 'viz-terms-by-framing': 1, 'viz-term-framing-heatmap': 1 };
  var labelSourcePanels = { 'viz-heatmap': 1, 'viz-per-doc-cat': 1, 'viz-per-doc-fram': 1, 'viz-pie-cat': 1, 'viz-pie-fram': 1, 'viz-terms-cat': 1, 'viz-terms-fram': 1, 'viz-trends': 1, 'viz-radar': 1, 'viz-doc-fingerprint': 1, 'viz-terms-by-framing': 1, 'viz-term-framing-heatmap': 1 };
  var termsTopNPanels = { 'viz-terms-by-framing': 1, 'viz-term-framing-heatmap': 1 };
  var externalNotePanels = { 'viz-voyant': 'viz_config_external_tool_note', 'viz-voyant-links': 'viz_config_external_tool_note', 'viz-voyant-bubblelines': 'viz_config_external_tool_note', 'viz-voyant-constellations': 'viz_config_external_tool_note' };
  if (labelSourcePanels[panelId]) {
    var cfgLS = getVizConfig();
    var lsVal = (cfgLS.config && cfgLS.config.label_source) ? cfgLS.config.label_source : 'llm';
    var rowLS = document.createElement('div');
    rowLS.className = 'viz-config-row viz-config-full';
    var lblLS = document.createElement('label');
    lblLS.setAttribute('data-i18n', 'viz_config_label_source');
    lblLS.textContent = (typeof t === 'function' ? t('viz_config_label_source') : 'Count labels from:');
    lblLS.htmlFor = fid('viz-label-source');
    var selLS = document.createElement('select');
    selLS.id = fid('viz-label-source');
    [['llm', typeof t === 'function' ? t('viz_config_label_source_llm') : 'AI labels'], ['human', typeof t === 'function' ? t('viz_config_label_source_human') : 'Human expert labels']].forEach(function(pair) {
      var opt = document.createElement('option');
      opt.value = pair[0];
      opt.textContent = pair[1];
      selLS.appendChild(opt);
    });
    selLS.value = lsVal;
    rowLS.appendChild(lblLS);
    rowLS.appendChild(selLS);
    body.appendChild(rowLS);
  }
  if (termsTopNPanels[panelId]) {
    var cfgTN = getVizConfig();
    var tnVal = (cfgTN.config && cfgTN.config.terms_top_n != null) ? cfgTN.config.terms_top_n : 10;
    var rowTN = document.createElement('div');
    rowTN.className = 'viz-config-row';
    var lblTN = document.createElement('label');
    lblTN.setAttribute('data-i18n', 'viz_config_terms_top_n');
    lblTN.textContent = (typeof t === 'function' ? t('viz_config_terms_top_n') : 'Top terms shown:');
    lblTN.htmlFor = fid('viz-terms-top-n');
    var inTN = document.createElement('input');
    inTN.type = 'number';
    inTN.id = fid('viz-terms-top-n');
    inTN.min = '3';
    inTN.max = '30';
    inTN.value = tnVal;
    rowTN.appendChild(lblTN);
    rowTN.appendChild(inTN);
    body.appendChild(rowTN);
  }
  if (externalNotePanels[panelId]) {
    var noteExt = document.createElement('p');
    noteExt.className = 'viz-config-external-note';
    noteExt.setAttribute('data-i18n', externalNotePanels[panelId]);
    noteExt.style.cssText = 'margin:0;font-size:0.85rem;color:#6b7280;line-height:1.45;';
    noteExt.textContent = (typeof t === 'function' ? t(externalNotePanels[panelId]) : '');
    body.appendChild(noteExt);
  }
  if (chartTextPanels[panelId]) {
    var cfgCT = getVizConfig();
    var ctLang = (cfgCT.config.chart_text && cfgCT.config.chart_text.language) ? cfgCT.config.chart_text.language : 'both';
    var rowCT = document.createElement('div');
    rowCT.className = 'viz-config-row viz-config-full';
    var lblCT = document.createElement('label');
    lblCT.setAttribute('data-i18n', 'viz_config_chart_text_lang');
    lblCT.textContent = (typeof t === 'function' ? t('viz_config_chart_text_lang') : 'Segment text language:');
    lblCT.htmlFor = fid('viz-chart-text-lang');
    var selCT = document.createElement('select');
    selCT.id = fid('viz-chart-text-lang');
    ['en', 'ru', 'both'].forEach(function(v) {
      var opt = document.createElement('option');
      opt.value = v;
      opt.textContent = v === 'en' ? (typeof t === 'function' ? t('english') : 'English') : (v === 'ru' ? (typeof t === 'function' ? t('russian_original') : 'Russian') : (typeof t === 'function' ? t('viz_both') : 'Both'));
      selCT.appendChild(opt);
    });
    selCT.value = ctLang;
    rowCT.appendChild(lblCT);
    rowCT.appendChild(selCT);
    body.appendChild(rowCT);
  }
  if (isDoc && docCtx && docCtx.suffix) {
    var detP = document.getElementById('viz-config-panel-' + docCtx.suffix);
    if (detP) detP.style.display = body.childNodes.length ? '' : 'none';
  }
}
function initViz() {
  var jsonEl = document.getElementById('viz-data');
  if (!jsonEl) return;
  var rawTop;
  try { rawTop = JSON.parse(jsonEl.textContent); } catch(e) { return; }
  var multi = !!(rawTop.vizMultiMode && rawTop.vizExperiments && rawTop.vizExperiments.length > 1);
  function payload() { return getActiveVizPayloadFromDom(); }
  var labDet = document.getElementById('lab-visualizations');
  function labVizSectionOpen() {
    return !labDet || labDet.tagName !== 'DETAILS' || labDet.open;
  }
  function syncPanelsAndRender(selection) {
    document.querySelectorAll('#lab-visualizations .viz-panel').forEach(function(p) { p.classList.remove('active'); });
    var panel = document.getElementById('viz-' + selection);
    var d = payload();
    if (panel) {
      panel.classList.add('active');
      if (labVizSectionOpen()) renderVizPanel('viz-' + selection, d);
    }
    buildConfigPanel('viz-' + selection, d);
  }
  function destroyAllVizCharts() {
    Object.keys(vizChartInstances).forEach(function(k) {
      var ch = vizChartInstances[k];
      if (ch && typeof ch.destroy === 'function') { try { ch.destroy(); } catch(e2) {} }
      vizChartInstances[k] = null;
    });
  }
  function applyExperimentIndex(idx) {
    if (!multi) return;
    if (idx < 0 || idx >= rawTop.vizExperiments.length) idx = 0;
    setVizExperimentIndex(idx);
    var ex = rawTop.vizExperiments[idx];
    var hm = document.getElementById('viz-heatmap-mount');
    if (hm && ex && ex.heatmapHtml) hm.innerHTML = ex.heatmapHtml;
    destroyAllVizCharts();
    var selEl = document.getElementById('viz-select');
    var activeSel = (selEl && selEl.value) ? selEl.value : resolveInitialVizSelection(selEl);
    syncPanelsAndRender(activeSel);
    var expSelLab = document.getElementById('viz-experiment-select');
    if (expSelLab) expSelLab.value = String(idx);
  }
  var cfg = getVizConfig();
  var select = document.getElementById('viz-select');
  var initialSelection = resolveInitialVizSelection(select);
  if (!vizSelectionFromHash()) {
    saveVizConfig(initialSelection, cfg.config);
    cfg.selection = initialSelection;
  }
  if (select) {
    select.value = initialSelection;
    sortVizSelectOptions(select);
    select.addEventListener('change', function() {
      var v = select.value;
      var cur = getVizConfig();
      saveVizConfig(v, cur.config);
      syncPanelsAndRender(v);
    });
  }
  var idx0 = 0;
  if (multi) {
    idx0 = getVizExperimentIndex();
    if (idx0 < 0 || idx0 >= rawTop.vizExperiments.length) idx0 = 0;
    var expSel = document.getElementById('viz-experiment-select');
    if (!expSel) {
      var vizControls = document.querySelector('#lab-visualizations .viz-controls');
      var firstLbl = vizControls && vizControls.querySelector('label[for="viz-select"]');
      if (vizControls && firstLbl) {
        var wrap = document.createElement('div');
        wrap.className = 'viz-experiment-switch lab-viz-experiment-row';
        wrap.style.cssText = 'margin-bottom:0.65rem;display:flex;flex-wrap:wrap;align-items:center;gap:0.5rem 1rem;width:100%;';
        var lab = document.createElement('label');
        lab.setAttribute('for', 'viz-experiment-select');
        lab.textContent = 'Visualization experiment: ';
        expSel = document.createElement('select');
        expSel.id = 'viz-experiment-select';
        expSel.className = 'lab-viz-experiment-select';
        rawTop.vizExperiments.forEach(function(ex, i) {
          var o = document.createElement('option');
          o.value = String(i);
          o.textContent = ex.label || ('Run ' + (i + 1));
          expSel.appendChild(o);
        });
        wrap.appendChild(lab);
        wrap.appendChild(expSel);
        vizControls.insertBefore(wrap, firstLbl);
      }
    }
    expSel = document.getElementById('viz-experiment-select');
    if (expSel && expSel.getAttribute('data-viz-exp-bound') !== '1') {
      expSel.setAttribute('data-viz-exp-bound', '1');
      expSel.addEventListener('change', function() {
        applyExperimentIndex(parseInt(expSel.value, 10) || 0);
      });
    }
    if (expSel) expSel.value = String(idx0);
    applyExperimentIndex(idx0);
  }
  if (!multi) syncPanelsAndRender(initialSelection);
  if (labDet && labDet.tagName === 'DETAILS') {
    labDet.addEventListener('toggle', function() {
      if (!labDet.open) return;
      var cur = getVizConfig();
      var sel = (select && select.value) ? select.value : cur.selection;
      renderVizPanel('viz-' + sel, payload());
      requestAnimationFrame(function() {
        Object.keys(vizChartInstances).forEach(function(k) {
          var ch = vizChartInstances[k];
          if (ch && typeof ch.resize === 'function') ch.resize();
        });
      });
    });
  }
  var configBody = document.getElementById('viz-config-body');
  if (configBody) {
    configBody.addEventListener('change', function(e) {
      var c = getVizConfig();
      c.config.word_cloud = c.config.word_cloud || {};
      c.config.radar = c.config.radar || {};
      c.config.segment_length = c.config.segment_length || {};
      c.config.chart_text = c.config.chart_text || {};
      if (e.target.id === 'viz-max-words') c.config.word_cloud.max_words = parseInt(e.target.value, 10) || 80;
      if (e.target.id === 'viz-weight-factor') c.config.word_cloud.weight_factor = parseFloat(e.target.value) || 15;
      if (e.target.id === 'viz-language') c.config.word_cloud.language = e.target.value || 'both';
      if (e.target.id === 'viz-stopwords-extra') c.config.word_cloud.stopwords_extra = e.target.value || '';
      if (e.target.id === 'viz-text-source') c.config.word_cloud.text_source = e.target.value || 'full_documents';
      if (e.target.id === 'viz-wc-category') c.config.word_cloud.filter_category = e.target.value || '';
      if (e.target.id === 'viz-wc-framing') c.config.word_cloud.filter_framing = e.target.value || '';
      if (e.target.id === 'viz-radar-mode') c.config.radar.mode = e.target.value || 'single';
      if (e.target.id === 'viz-radar-compare-count') c.config.radar.compare_count = parseInt(e.target.value, 10) || 3;
      if (e.target.id === 'viz-segment-scale') c.config.segment_length.scale = parseInt(e.target.value, 10) || 100;
      if (e.target.id === 'viz-segment-x-step') c.config.segment_length.x_tick_step = parseInt(e.target.value, 10);
      if (e.target.id === 'viz-chart-text-lang') c.config.chart_text.language = e.target.value || 'both';
      if (e.target.id === 'viz-label-source') c.config.label_source = e.target.value || 'llm';
      if (e.target.id === 'viz-terms-top-n') c.config.terms_top_n = parseInt(e.target.value, 10) || 10;
      if (e.target.id && (/^viz-(max-words|weight-factor|language|stopwords-extra|text-source|wc-category|wc-framing|chart-text-lang|label-source|terms-top-n)$/.test(e.target.id) || /^viz-radar-(mode|compare-count)$/.test(e.target.id) || /^viz-segment-(scale|x-step)$/.test(e.target.id))) {
        saveVizConfig(c.selection, c.config);
        renderVizPanel('viz-' + c.selection, payload());
      }
    });
  }
}
function ensurePdfIframeLoaded(detailsEl) {
  if (!detailsEl) return;
  var mount = detailsEl.querySelector('.pdf-view-mount[data-pdf-src]');
  if (!mount || mount.querySelector('iframe')) return;
  var url = mount.getAttribute('data-pdf-src');
  if (!url) return;
  var iframe = document.createElement('iframe');
  iframe.setAttribute('title', 'Document PDF');
  iframe.setAttribute('src', url);
  mount.appendChild(iframe);
}
function openDocumentSection(docId, section) {
  var map = { pdf: 'doc-section-pdf-', text: 'doc-section-text-', compare: 'doc-section-compare-' };
  var pref = map[section];
  if (!pref) return;
  var det = document.getElementById(pref + docId);
  if (!det && section === 'text') det = document.getElementById('doc-text-view-details-' + docId);
  if (det) {
    det.open = true;
    if (section === 'pdf') ensurePdfIframeLoaded(det);
    setTimeout(function() { det.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); }, 60);
  }
}
function applySavedReaderLayout() {
  try {
    var layout = localStorage.getItem('vozmezdie_reader_layout') || 'split';
    document.querySelectorAll('.document-text-view').forEach(function(vw) {
      var stacked = layout === 'stacked';
      vw.classList.toggle('layout-stacked', stacked);
      vw.classList.toggle('layout-split', !stacked);
    });
    document.querySelectorAll('.reader-layout-toggle').forEach(function(group) {
      var tid = group.getAttribute('data-tab');
      var vw = tid ? document.querySelector('.document-text-view[data-tab-id="' + tid + '"]') : null;
      var lay = (vw && vw.classList.contains('layout-stacked')) ? 'stacked' : 'split';
      group.querySelectorAll('.reader-layout-btn').forEach(function(b) {
        b.classList.toggle('active', b.getAttribute('data-layout') === lay);
      });
    });
  } catch (e) {}
}
document.addEventListener('DOMContentLoaded', function() {
  setLanguage(UI_LANG);
  bindIlluminatorVignetteToggles();
  syncLabelSuggestionsHiddenJson();
  (function initLabelSuggestionModal() {
    var modal = document.getElementById('label-suggestion-modal');
    if (!modal) return;
    var bd = modal.querySelector('.label-suggestion-modal-backdrop');
    var btnCancel = document.getElementById('label-suggestion-cancel-btn');
    var btnSave = document.getElementById('label-suggestion-save-btn');
    if (bd) bd.addEventListener('click', function() { closeLabelSuggestionModal(); });
    if (btnCancel) btnCancel.addEventListener('click', function() { closeLabelSuggestionModal(); });
    if (btnSave) btnSave.addEventListener('click', function() { saveLabelSuggestionFromModal(); });
  })();
  var btnDlDev = document.getElementById('dev-label-suggestion-download-btn');
  if (btnDlDev) btnDlDev.addEventListener('click', function() { downloadLabelSuggestionsJson(); });
  (function initDeclassifiedInvertEasterEgg() {
    var DECLASS_CLICKS = 5;
    var declassClicks = 0;
    var declassResetTimer = null;
    function registerDeclassifiedClick() {
      declassClicks += 1;
      if (declassResetTimer) clearTimeout(declassResetTimer);
      declassResetTimer = setTimeout(function() { declassClicks = 0; declassResetTimer = null; }, 4500);
      if (declassClicks < DECLASS_CLICKS) return;
      declassClicks = 0;
      if (declassResetTimer) { clearTimeout(declassResetTimer); declassResetTimer = null; }
      document.documentElement.classList.toggle('easter-invert-colors');
    }
    document.addEventListener('click', function(e) {
      var badge = e.target.closest && e.target.closest('.master-header-badge');
      if (!badge) return;
      registerDeclassifiedClick();
    });
  })();
  refreshAllCyrillicKeyboards();
  document.addEventListener('click', function(e) {
    var btn = e.target.closest && e.target.closest('[data-doc-nav]');
    if (!btn || btn.disabled) return;
    if (typeof navigateDocumentTab !== 'function') return;
    var d = btn.getAttribute('data-doc-nav');
    navigateDocumentTab(d === 'prev' ? -1 : 1);
  });
  if (typeof updateDocNavButtons === 'function') updateDocNavButtons();
  document.addEventListener('focusin', function(e) {
    var t = e.target;
    if (!t) return;
    if (t.id === 'glossary-search') {
      if (typeof openCyrillicKeyboardPopup === 'function') openCyrillicKeyboardPopup('glossary');
      return;
    }
    if (t.classList && t.classList.contains('document-search') && t.id && t.id.indexOf('doc-search-') === 0) {
      var tid = t.id.slice('doc-search-'.length);
      activeCyrillicInputByTab[tid] = t;
      if (typeof openCyrillicKeyboardPopup === 'function') openCyrillicKeyboardPopup(tid);
      return;
    }
    if (t.classList && t.classList.contains('comparison-table-search') && t.id && t.id.indexOf('table-search-') === 0) {
      var tidT = t.id.slice('table-search-'.length);
      activeCyrillicInputByTab[tidT] = t;
      if (typeof openCyrillicKeyboardPopup === 'function') openCyrillicKeyboardPopup(tidT);
      return;
    }
    if (t.closest && t.closest('.cyrillic-keyboard-popup-wrap')) return;
    if (typeof closeAllCyrillicKeyboardPopups === 'function') closeAllCyrillicKeyboardPopups();
  });
  document.addEventListener('pointerdown', function(e) {
    if (e.button !== undefined && e.button !== 0) return;
    var el = e.target;
    if (el.closest && el.closest('.cyrillic-keyboard-popup-wrap')) return;
    if (el.id === 'glossary-search') return;
    if (el.closest && el.closest('.document-search')) return;
    if (el.closest && el.closest('.comparison-table-search')) return;
    if (el.closest && el.closest('.table-comparison-run-select')) return;
    if (el.closest && el.closest('.doc-comparison-run-select')) return;
    if (typeof closeAllCyrillicKeyboardPopups === 'function') closeAllCyrillicKeyboardPopups();
  }, true);
  document.addEventListener('keydown', function(e) {
    if (e.key !== 'Escape') return;
    var lsModal = document.getElementById('label-suggestion-modal');
    if (lsModal && lsModal.classList.contains('is-open')) {
      closeLabelSuggestionModal();
      return;
    }
    if (typeof closeAllCyrillicKeyboardPopups === 'function') closeAllCyrillicKeyboardPopups();
  });
  document.body.addEventListener('click', function(e) {
    var btn = e.target && e.target.closest ? e.target.closest('.pdf-open-tab-btn') : null;
    if (!btn) return;
    var url = btn.getAttribute('data-pdf-src');
    if (url) window.open(url, '_blank', 'noopener,noreferrer');
  });
  document.querySelectorAll('details.pdf-view-section').forEach(function(det) {
    det.addEventListener('toggle', function() {
      if (det.open) ensurePdfIframeLoaded(det);
    });
  });
  if (typeof setupDocVizTriggers === 'function') setupDocVizTriggers();
  if (typeof STANDALONE_VIZ !== 'undefined' && STANDALONE_VIZ) {
    initViz();
    function applyStandaloneVizHash() {
      var h = window.location.hash || '';
      var m = h.match(/^#viz-(.+)$/);
      if (m) {
        var vizVal = m[1];
        var sel = document.getElementById('viz-select');
        if (sel && sel.querySelector('option[value="' + vizVal + '"]')) {
          sel.value = vizVal;
          sel.dispatchEvent(new Event('change', { bubbles: true }));
        }
      }
    }
    applyStandaloneVizHash();
    window.addEventListener('hashchange', applyStandaloneVizHash);
  } else {
  applySavedReaderLayout();
  initViz();
  if (typeof initPerDocumentExperimentUIs === 'function') initPerDocumentExperimentUIs();
  function applyHashNav() {
    var h = window.location.hash;
    var vizCompact = h && h.match(/^#viz-(.+)$/);
    if (vizCompact) {
      var vizVal = vizCompact[1];
      showTab('tab-home');
      var sel = document.getElementById('viz-select');
      if (sel && sel.querySelector('option[value="' + vizVal + '"]')) {
        sel.value = vizVal;
        sel.dispatchEvent(new Event('change', { bubbles: true }));
      }
      setTimeout(function() {
        var anchor = document.getElementById('lab-visualizations');
        if (anchor && anchor.tagName === 'DETAILS') anchor.open = true;
        if (anchor) anchor.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }, 100);
      return;
    }
    if (!h || h.indexOf('#tab-') !== 0) return;
    var rowMatch = h.match(/^#tab-(.+?)-row-(\\d+)$/);
    if (rowMatch) {
      var docId = rowMatch[1];
      var rowIndex = parseInt(rowMatch[2], 10);
      var tabIdRow = 'tab-' + docId;
      if (document.getElementById(tabIdRow)) {
        showTab(tabIdRow);
        setTimeout(function() {
          if (typeof onSectionClickToView === 'function') {
            var hashOpts = { preserveText: true, comparisonRun: 0 };
            if (typeof illuminatorUsesServerFullText === 'function' && illuminatorUsesServerFullText(docId)) {
              hashOpts.preserveText = true;
            }
            onSectionClickToView(docId, rowIndex, null, hashOpts);
          }
        }, 150);
      }
      return;
    }
    var vizHome = h.match(/^#tab-home-viz-(.+)$/);
    if (vizHome) {
      var vizVal = vizHome[1];
      showTab('tab-home');
      var sel = document.getElementById('viz-select');
      if (sel && sel.querySelector('option[value="' + vizVal + '"]')) {
        sel.value = vizVal;
        sel.dispatchEvent(new Event('change', { bubbles: true }));
      }
      setTimeout(function() {
        var anchor = document.getElementById('lab-visualizations');
        if (anchor && anchor.tagName === 'DETAILS') anchor.open = true;
        if (anchor) anchor.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }, 100);
      return;
    }
    var secMatch = h.match(/^#tab-(.+)-sec-(pdf|text|compare)$/);
    if (secMatch) {
      var sid = secMatch[1];
      var sec = secMatch[2];
      showTab('tab-' + sid);
      setTimeout(function() { openDocumentSection(sid, sec); }, 80);
      return;
    }
    var tabId = h.slice(1);
    if (tabId === 'tab-glossary' || tabId === 'lab-glossary') {
      showTab('tab-home');
      setTimeout(function() {
        var el = document.getElementById('lab-glossary');
        if (el && el.tagName === 'DETAILS') el.open = true;
        if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }, 80);
      return;
    }
    if (document.getElementById(tabId)) showTab(tabId);
  }
  applyHashNav();
  window.addEventListener('hashchange', applyHashNav);
  (function defaultLandingTab() {
    var h = window.location.hash || '';
    if (/^#viz-/.test(h)) return;
    if (/^#tab-/.test(h)) return;
    showTab('tab-intro');
  })();
  }
  var vizOpenBtn = document.getElementById('viz-open-new-tab');
  if (vizOpenBtn) {
    vizOpenBtn.addEventListener('click', function() {
      var sel = document.getElementById('viz-select');
      if (!sel) return;
      var v = sel.value || VIZ_DEFAULT_SELECTION;
      var lab = document.body.getAttribute('data-lab-viz');
      var base;
      if (lab && !(typeof STANDALONE_VIZ !== 'undefined' && STANDALONE_VIZ)) {
        try { base = new URL(lab, window.location.href).href; } catch (e) { base = window.location.href.split('#')[0]; }
      } else {
        base = window.location.href.split('#')[0];
      }
      var url = base.split('#')[0] + '#viz-' + v;
      window.open(url, '_blank', 'noopener,noreferrer');
    });
  }
  document.querySelectorAll('.lang-btn').forEach(function(btn) {
    btn.addEventListener('click', function() { setLanguage(btn.getAttribute('data-lang')); });
  });
  var active = document.querySelector('.tab-content.active');
  if (active && active.id && active.id !== 'tab-home' && active.id !== 'tab-intro') {
    var tid = active.id.replace('tab-', '');
    if (tid) onDocumentTabShown(tid);
  }
  var glossarySearch = document.getElementById('glossary-search');
  if (glossarySearch) {
    glossarySearch.addEventListener('input', applyGlossaryFilters);
    glossarySearch.addEventListener('search', applyGlossaryFilters);
  }
  var labGlossaryRoot = document.getElementById('lab-glossary');
  if (labGlossaryRoot) {
    labGlossaryRoot.addEventListener('toggle', function() {
      if (labGlossaryRoot.open && typeof applyGlossaryFilters === 'function') applyGlossaryFilters();
    });
  }
  var glossaryDocFilter = document.getElementById('glossary-doc-filter');
  if (glossaryDocFilter) {
    glossaryDocFilter.addEventListener('change', applyGlossaryFilters);
  }
  var glossaryLabelSrc = document.getElementById('glossary-label-source');
  if (glossaryLabelSrc) {
    glossaryLabelSrc.addEventListener('change', applyGlossaryLabelLayers);
    applyGlossaryLabelLayers();
  }
  var tabsContainer = document.getElementById('tabs-container');
  if (tabsContainer) tabsContainer.addEventListener('click', function(e) {
    var tid = e.target.getAttribute('data-tab');
    if (tid) applyDocumentSearchAndFilter(tid);
  }, false);
  document.body.addEventListener('input', function(e) {
    if (e.target && e.target.id === 'glossary-search') {
      if (typeof applyGlossaryFilters === 'function') applyGlossaryFilters();
      return;
    }
    var tid = e.target.getAttribute('data-tab');
    if (!tid && e.target.id && /^doc-(?:search|cat|fram|colour-by)-(.+)$/.test(e.target.id)) tid = e.target.id.replace(/^doc-(?:search|cat|fram|colour-by)-/, '');
    if (!tid && e.target.id && /^table-search-(.+)$/.test(e.target.id)) tid = e.target.id.replace(/^table-search-/, '');
    if (tid) {
      if (e.target.id && /^table-(?:search|cat|fram)-/.test(e.target.id)) applyComparisonTableFilters(tid);
      else applyDocumentSearchAndFilter(tid);
    }
  });
  document.body.addEventListener('change', function(e) {
    if (e.target.classList && e.target.classList.contains('doc-viz-experiment-select')) {
      var drid = e.target.getAttribute('data-report-doc-id');
      if (drid && typeof syncDocumentComparisonRun === 'function') syncDocumentComparisonRun(drid, parseInt(e.target.value, 10) || 0);
      return;
    }
    var tid = e.target.getAttribute('data-tab');
    if (!tid && e.target.id && /^doc-(?:search|cat|fram|colour-by)-(.+)$/.test(e.target.id)) tid = e.target.id.replace(/^doc-(?:search|cat|fram|colour-by)-/, '');
    if (!tid && e.target.id && /^table-(?:search|cat|fram)-(.+)$/.test(e.target.id)) tid = e.target.id.replace(/^table-(?:search|cat|fram)-/, '');
    if (tid) {
      if (e.target.id && /^table-(?:search|cat|fram)-/.test(e.target.id)) applyComparisonTableFilters(tid);
      else applyDocumentSearchAndFilter(tid);
    }
  });
  document.body.addEventListener('click', function(e) {
    var rb = e.target.closest && e.target.closest('.reader-layout-btn');
    if (rb) {
      var tid = rb.getAttribute('data-tab');
      var layout = rb.getAttribute('data-layout');
      var vw = tid ? document.querySelector('.document-text-view[data-tab-id="' + tid + '"]') : null;
      if (vw && layout) {
        var stacked = layout === 'stacked';
        vw.classList.toggle('layout-stacked', stacked);
        vw.classList.toggle('layout-split', !stacked);
        var group = rb.closest('.reader-layout-toggle');
        if (group) {
          group.querySelectorAll('.reader-layout-btn').forEach(function(b) { b.classList.toggle('active', b === rb); });
        }
        try { localStorage.setItem('vozmezdie_reader_layout', layout); } catch (err) {}
      }
      return;
    }
    var exportBtn = e.target.closest && e.target.closest('.comparison-export-json[data-doc-id]');
    if (exportBtn) {
      var docId = exportBtn.getAttribute('data-doc-id');
      var el = docId ? document.getElementById('comparison-export-' + docId) : null;
      if (!el || !el.textContent) return;
      try {
        var blob = new Blob([el.textContent], { type: 'application/json;charset=utf-8' });
        var a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'comparison-' + docId + '.json';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(a.href);
        var prevTitle = exportBtn.getAttribute('title') || '';
        exportBtn.setAttribute('title', (typeof t === 'function' ? t('export_comparison_json') : 'Export table as JSON') + ' — downloaded');
        setTimeout(function() { exportBtn.setAttribute('title', prevTitle); }, 2200);
      } catch (err) {}
      return;
    }
    if (e.target.closest && e.target.closest('.cyr-key-caps')) {
      var capB = e.target.closest('.cyr-key-caps');
      var tidCap = capB.getAttribute('data-tab');
      var kbdCap = capB.closest('.cyrillic-keyboard');
      if (tidCap && kbdCap) {
        var onCap = kbdCap.getAttribute('data-caps-on') === '1';
        kbdCap.setAttribute('data-caps-on', onCap ? '0' : '1');
        refreshCyrillicKeyboardLabels(kbdCap);
      }
      return;
    }
    if (e.target.closest && e.target.closest('.cyr-key-shift')) {
      var shB = e.target.closest('.cyr-key-shift');
      var tidSh = shB.getAttribute('data-tab');
      var kbdSh = shB.closest('.cyrillic-keyboard');
      if (tidSh && kbdSh) {
        kbdSh.setAttribute('data-shift-next', '1');
        refreshCyrillicKeyboardLabels(kbdSh);
      }
      return;
    }
    if (e.target.closest && e.target.closest('.cyr-key-backsp')) {
      var bsB = e.target.closest('.cyr-key-backsp');
      var tidBs = bsB.getAttribute('data-tab');
      if (!tidBs) return;
      var inpBs = getSearchInputForCyrillicTab(tidBs);
      if (!inpBs) return;
      var vBs = inpBs.value || '';
      var s0 = inpBs.selectionStart !== undefined ? inpBs.selectionStart : vBs.length;
      var s1 = inpBs.selectionEnd !== undefined ? inpBs.selectionEnd : s0;
      if (s0 !== s1) {
        inpBs.value = vBs.slice(0, s0) + vBs.slice(s1);
        if (inpBs.selectionStart !== undefined) inpBs.selectionStart = inpBs.selectionEnd = s0;
      } else if (s0 > 0) {
        inpBs.value = vBs.slice(0, s0 - 1) + vBs.slice(s1);
        if (inpBs.selectionStart !== undefined) inpBs.selectionStart = inpBs.selectionEnd = s0 - 1;
      }
      inpBs.focus();
      if (typeof notifyCyrillicSearchChanged === 'function') notifyCyrillicSearchChanged(tidBs);
      return;
    }
    var keyBtn = e.target.closest && e.target.closest('.cyr-key-ins');
    if (keyBtn) {
      var tidK = keyBtn.getAttribute('data-tab');
      var kbdK = keyBtn.closest('.cyrillic-keyboard');
      var base = keyBtn.getAttribute('data-base');
      if (base === null || base === '') base = keyBtn.textContent || '';
      if (!tidK || !kbdK) return;
      var chIns = effectiveCyrillicChar(kbdK, base);
      var inpK = getSearchInputForCyrillicTab(tidK);
      if (!inpK) return;
      var startK = inpK.selectionStart !== undefined ? inpK.selectionStart : (inpK.value || '').length;
      var endK = inpK.selectionEnd !== undefined ? inpK.selectionEnd : startK;
      var vK = inpK.value || '';
      inpK.value = vK.slice(0, startK) + chIns + vK.slice(endK);
      if (inpK.selectionStart !== undefined) { inpK.selectionStart = inpK.selectionEnd = startK + chIns.length; }
      inpK.focus();
      if (typeof notifyCyrillicSearchChanged === 'function') notifyCyrillicSearchChanged(tidK);
      return;
    }
    var suggestBtn = e.target.closest && e.target.closest('.suggest-label-btn');
    if (suggestBtn) {
      openLabelSuggestionModal(suggestBtn);
      return;
    }
    var sectBtn = e.target.closest && e.target.closest('.section-click-to-view');
    if (sectBtn) {
      var tid = sectBtn.getAttribute('data-tab');
      var rowIndex = sectBtn.getAttribute('data-row-index');
      var ri = (rowIndex !== null && rowIndex !== '') ? parseInt(rowIndex, 10) : -1;
      if (tid && typeof onSectionClickToView === 'function') onSectionClickToView(tid, isNaN(ri) ? -1 : ri, sectBtn);
      return;
    }
    var clearDocBtn = e.target.closest && e.target.closest('.document-clear-filters[data-tab]');
    if (clearDocBtn) {
      var tid = clearDocBtn.getAttribute('data-tab');
      if (!tid) return;
      var searchEl = document.getElementById('doc-search-' + tid);
      var catEl = document.getElementById('doc-cat-' + tid);
      var framEl = document.getElementById('doc-fram-' + tid);
      if (searchEl) searchEl.value = '';
      if (catEl) catEl.value = '';
      if (framEl) framEl.value = '';
      applyDocumentSearchAndFilter(tid);
      return;
    }
    var clearTableBtn = e.target.closest && e.target.closest('.comparison-table-clear[data-tab]');
    if (clearTableBtn) {
      var tid = clearTableBtn.getAttribute('data-tab');
      if (!tid) return;
      var searchEl = document.getElementById('table-search-' + tid);
      var catEl = document.getElementById('table-cat-' + tid);
      var framEl = document.getElementById('table-fram-' + tid);
      if (searchEl) searchEl.value = '';
      if (catEl) catEl.value = '';
      if (framEl) framEl.value = '';
      applyComparisonTableFilters(tid);
      return;
    }
    var legendBtn = e.target.closest && e.target.closest('.colour-legend-trigger, .comparison-taxonomy-trigger');
    if (legendBtn) {
      e.preventDefault();
      e.stopPropagation();
      var taxId = legendBtn.getAttribute('data-taxonomy-id') || '';
      if (taxId && typeof showTaxonomyDefinitionPopover === 'function') showTaxonomyDefinitionPopover(taxId, legendBtn);
      return;
    }
  });
});
</script>"""
