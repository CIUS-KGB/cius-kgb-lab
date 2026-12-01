#!/usr/bin/env python3
"""One-shot corpus fixes for dev English translations and Russian originals.

Appends a human-readable log to local/translation_transcription_changelog.md (gitignored).
Run from repo root: python scripts/apply_translation_transcription_fixes.py
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = ROOT / "local" / "translation_transcription_changelog.md"
EN_DIR = ROOT / "dev" / "english_translations"
RU_DIR = ROOT / "dev" / "russian_originals"


def log(section: str, lines: list[str]) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    header = f"\n## {section}\n"
    body = "\n".join(f"- {line}" for line in lines) + "\n"
    if not LOG_PATH.exists():
        LOG_PATH.write_text(
            "# Translation and transcription fix log (local only — not committed)\n\n"
            f"Started: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n",
            encoding="utf-8",
        )
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(header)
        f.write(body)


def patch_file(path: Path, transforms: list[tuple[str, str, str]]) -> list[str]:
    """Apply (label, old, new) replacements; returns changelog lines."""
    if not path.exists():
        return [f"SKIP missing: {path.relative_to(ROOT)}"]
    text = path.read_text(encoding="utf-8")
    original = text
    notes: list[str] = []
    for label, old, new in transforms:
        if old not in text:
            continue
        text = text.replace(old, new)
        notes.append(f"{path.name}: {label}")
    if text != original:
        path.write_text(text, encoding="utf-8")
    return notes


def patch_regex(path: Path, label: str, pattern: str, repl: str, flags: int = 0) -> str | None:
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    new_text, n = re.subn(pattern, repl, text, flags=flags)
    if n:
        path.write_text(new_text, encoding="utf-8")
        return f"{path.name}: {label} ({n}×)"
    return None


def global_en_fixes() -> list[str]:
    notes: list[str] = []
    replacements = [
        ("typo accomplices", "accomplicies", "accomplices"),
        ("typo duplicate and", "and and", "and"),
        ("typo U.S. spacing", "U.S.against", "U.S. against"),
        ("grammar foreign OUN", "foreign OUNs", "foreign OUN"),
        ("OUN slur (active)", "active OUN members", "active OUNites"),
        ("OUN slur (compromise)", "compromise OUN members", "compromise OUNites"),
        ("OUN slur (discredit)", "discredit OUN members", "discredit OUNites"),
        ("OUN slur (conducted by)", "conducted by OUN members", "conducted by OUNites"),
        ("OUN slur (forcing)", "forcing the OUN members", "forcing the OUNites"),
        ("OUN slur (established by)", "established by OUN members", "established by OUNites"),
        ("OUN slur (regarded by)", "regarded by OUN members", "regarded by OUNites"),
        ("OUN slur (the OUN members)", "the OUN members", "the OUNites"),
        ("OUN slur (Kleiner urged)", "Kleiner urged the OUN members", "Kleiner urged the OUNites"),
        ("OUN slur (rank-and-file)", "rank-and-file OUN members", "rank-and-file OUNites"),
        ("OUN slur (ties)", "ties of OUN members with", "ties of OUNites with"),
        ("OUN slur (cooperation)", "cooperation of the OUN members with", "cooperation of OUNites with"),
        ("OUN slur (criminal ties)", "criminal ties of OUN members", "criminal ties of OUNites"),
        ("OUN slur (perception)", "perception of OUN members among", "perception of OUNites among"),
        ("OUN slur (activity of)", "activity of the OUN members", "activity of the OUNites"),
        ("OUN slur (compromise and)", "compromise OUN members and", "compromise OUNites and"),
        ("OUN slur (discredit before)", "discredit OUN members before", "discredit OUNites before"),
        ("OUN slur (June 5)", "On June 5, OUN members plan", "On June 5, OUNites plan"),
        ("OUN slur (discrediting)", "aimed at discrediting OUN members as", "aimed at discrediting OUNites as"),
        ("OUN slur (showed)", "At the same time, the OUN members showed", "At the same time, the OUNites showed"),
        ("OUN slur (forcing to)", "forcing the OUN members to", "forcing the OUNites to"),
    ]
    for path in sorted(EN_DIR.glob("*.txt")):
        notes.extend(patch_file(path, replacements))
    return notes


def fix_manuscript_brackets_on_f16() -> list[str]:
    notes: list[str] = []
    pattern = re.compile(
        r"(24/2 - \d+)\n30\.08\.13 р\.\s*\[manuscript text\]\.?",
        re.MULTILINE,
    )
    for path in sorted(EN_DIR.glob("F.16-Op.01-Spr.* ENG.txt")):
        text = path.read_text(encoding="utf-8")
        new_text, n = pattern.subn(r"\1 [manuscript text]\n30.08.13 р.", text)
        if n:
            path.write_text(new_text, encoding="utf-8")
            notes.append(f"{path.name}: move [manuscript text] to registration line ({n}×)")
    return notes


def global_ru_fixes() -> list[str]:
    notes: list[str] = []
    for path in sorted(RU_DIR.rglob("*.txt")):
        transforms = [
            ("Latin 0 in КОМИТЕТ", "К0МИТЕТ", "КОМИТЕТ"),
            ("Latin 0 in ГОСБЕЗОПАСНОСТИ", "ГОСБЕЗОПАСН0СТИ", "ГОСБЕЗОПАСНОСТИ"),
            ("typo МИНИСТРОС", "МИНИСТРОС УКРАИНСКОЙ", "МИНИСТРОВ УКРАИНСКОЙ"),
        ]
        text = path.read_text(encoding="utf-8")
        if "опубликокована" in text:
            transforms.append(("typo опубликокована", "опубликокована", "опубликована"))
        notes.extend(patch_file(path, transforms))
    ru_1127 = RU_DIR / "F.16-Op.01-Spr.1127-59-64 RUS.txt"
    notes.extend(
        patch_file(
            ru_1127,
            [
                ("OCR Kyiv count", "2І8І", "2181"),
                ("OCR Zaporizhzhia count", "ЗІ7", "317"),
                ("OCR oblast count", "Запорожской - II,", "Запорожской - 11,"),
            ],
        )
    )
    ru_1206 = RU_DIR / "F.16-Op.01-Spr.1206-0150-154 RUS.txt"
    notes.extend(
        patch_file(ru_1206, [("OCR oblast count", "Ворошиловградской - II,", "Ворошиловградской - 11,")])
    )
    return notes


def fix_1127_en() -> list[str]:
    path = EN_DIR / "F.16-Op.01-Spr.1127-59-64 ENG.txt"
    old = (
        "48 [218 stricken out]\n          \n\n"
        "December 14, 1976          Kyiv                      No. 449/\n"
        "CENTRAL COMMITTEE OF THE COMMUNIST PARTY \n"
        "OF UKRAINE\n"
    )
    new = (
        "48 [218 stricken out]\n          \n\n"
        "COMMITTEE FOR STATE SECURITY\n"
        "OF THE UKRAINIAN SSR\n"
        "\n"
        "December 14, 1976          Kyiv                      No. 449/sv\n"
        "\n"
        "CENTRAL COMMITTEE OF THE COMMUNIST PARTY\n"
        "OF UKRAINE\n"
    )
    return patch_file(path, [("add KGB letterhead; No. 449/sv", old, new)])


def fix_1206_symposium_duplicate() -> list[str]:
    path = EN_DIR / "F.16-Op.01-Spr.1206-0150-154 ENG.txt"
    old = (
        'According to information received by the KGB of the Ukrainian SSR, a so-called “symposium” is planned to be held in Montreal on March 25–26 of this year, initiated by the “Canadian Institute of Ukrainian Studies” (Edmonton) and four universities in the province of Quebec are planning to hold on March 25–26 of this year in Montreal a so-called "symposium" involving faculty from universities in Canada, the USA, and France.'
    )
    new = (
        'According to information received by the KGB of the Ukrainian SSR, the “Canadian Institute of Ukrainian Studies” (Edmonton) and four universities in the province of Quebec are planning to hold on March 25–26 of this year in Montreal a so-called "symposium" involving faculty from universities in Canada, the USA, and France.'
    )
    return patch_file(path, [("remove duplicated symposium sentence", old, new)])


def fix_1249_80_83_en() -> list[str]:
    path = EN_DIR / "FineReader-F.16-Op.01-Spr.1249-ENG.txt"
    return patch_file(
        path,
        [
            ("date duplicate", "31 March 31 1987", "31 March 1987"),
            (
                "before ruling circles word order",
                "who settled in the West before ruling circles and public opinion",
                "who settled in the West, before ruling circles and public opinion",
            ),
        ],
    )


def write_1249_0046_0047_en() -> list[str]:
    path = EN_DIR / "F.16-Op.01-Spr.1249-0046-0047 ENG.txt"
    content = """chn-3              [Soviet emblem]          29 [71 stricken out]

COMMITTEE FOR STATE SECURITY
OF THE UKRAINIAN SSR
     COMMITTEE FOR STATE SECURITY
OF THE UKRAINIAN SSR

17 March 1987          Kyiv                      No. 65

Not Secret [manuscript text]
Sov. secret [crossed out]
Copy No. 1
24/2 - 3425 [manuscript text]
30.08.13



CENTRAL COMMITTEE OF THE COMMUNIST PARTY
OF UKRAINE

                                 To Comrade SHCHERBYTSKY V.V.



REPORT NOTE

On the Development of Measures
for Operation “Pharisees”

The Committee for State Security of the republic, in coordination with the KGB of the USSR, is carrying out special measures aimed at disrupting the anti-Soviet campaign concerning the notorious “artificial famine in Ukraine in 1932–1933,” unleashed by foreign OUN centers under the direction of the CIA of the USA (Operation “Pharisees”).
To this end, through operational channels in the mass media of the USA and Canada, well-argued materials were pushed out exposing falsifications about the “artificial nature of the famine,” compromising members of the U.S. Congressional commission “on the investigation of the famine in Ukraine,” and the false witnesses used in the film forgery “Harvest of Despair” created by OUNites (the former German consul in Kyiv, a British journalist connected with intelligence services, renegades I. Hryhorienko, L. Kopelev, and others).
These materials elicited a reaction favorable to us from the public. The American weekly New York Times Book Review published a review in which the author of the book Harvest of Sorrow, published in England, R. Conquest, is accused of tendentiousness, since his argument about the “artificial nature of the famine” is based on “evidence” imposed by Ukrainian nationalists. The Canadian newspaper The Globe and Mail published articles convincingly proving that the “chronicle episodes” in the film Harvest of Despair are fabricated. For example, the film forgery incorporates photographs taken in 1921 by the International Committee for Aid to Famine Victims in the Volga region and footage from Soviet newsreels about the blockade of Leningrad, while genuine photographs and film frames of “famine victims from 1932–1933” are absent.
According to operational data, exposure of these falsifications has substantially undermined public trust in the anti-Soviet campaign around the “artificial famine.” Evidence of confusion and disarray in the OUNite leadership was the fact that, under pressure of the evidence, the creators of the film forgery were forced to admit the tampering and are attempting to justify the fraud by citing the absence of photographic materials from that period.
To further develop Operation “Pharisees,” the Committee for State Security of the republic, in coordination with the KGB of the USSR, is assisting in the publication abroad of a documentary book exposing the political motives behind OUNite falsifications of the issue. It is then planned to promote it to members of the U.S. Congressional commission “on the investigation of the artificial famine in Ukraine in 1932–1933,” together with new materials on the deliberate distortion of the so-called “evidence” presented by OUN ringleaders. Sending warnings to senators and congressmen is envisaged, that support for the commission’s “conclusions,” which are based on lies, may damage their prestige.
Submitted for informational purposes.
CHAIRMAN OF THE COMMITTEE FOR STATE SECURITY
OF THE UKRAINIAN SSR
S. MUKHA
"""
    path.write_text(content, encoding="utf-8")
    return ["F.16-Op.01-Spr.1249-0046-0047 ENG.txt: replaced OCR-style dump with full translation aligned to RUS.txt"]


def sync_russian_originals() -> None:
    import sys

    sys.path.insert(0, str(ROOT))
    cfg_path = ROOT / "config" / "pipeline_config.example.json"
    if not cfg_path.exists():
        return
    with cfg_path.open(encoding="utf-8") as f:
        config = json.load(f)
    from ingest import sync_russian_originals as sync_fn

    sync_fn(config, ROOT)


def main() -> None:
    all_notes: list[str] = []
    all_notes.extend(global_en_fixes())
    all_notes.extend(fix_manuscript_brackets_on_f16())
    all_notes.extend(global_ru_fixes())
    all_notes.extend(fix_1127_en())
    all_notes.extend(fix_1206_symposium_duplicate())
    all_notes.extend(fix_1249_80_83_en())
    all_notes.extend(write_1249_0046_0047_en())
    log("Automated fixes applied", all_notes)
    sync_russian_originals()
    log("Sync", ["data/russian_originals/*.txt refreshed from dev/russian_originals via document_map"])
    print(f"Done. {len(all_notes)} change notes → {LOG_PATH}")


if __name__ == "__main__":
    main()