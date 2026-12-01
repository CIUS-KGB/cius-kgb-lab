#!/usr/bin/env python3
"""Second-pass fixes for all FineReader / Fine Reader transcript pairs."""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = ROOT / "local" / "translation_transcription_changelog.md"
RU_DIR = ROOT / "dev" / "russian_originals"
EN_DIR = ROOT / "dev" / "english_translations"

KGB_HEAD_EN = (
    "COMMITTEE FOR STATE SECURITY\n"
    "OF THE UKRAINIAN SSR\n"
    "\tCOMMITTEE FOR STATE SECURITY\n"
    "OF THE UKRAINIAN SSR\n"
    "\n"
)


def log_section(title: str, lines: list[str]) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not LOG_PATH.exists():
        LOG_PATH.write_text(
            "# Translation and transcription fix log (local only — not committed)\n\n",
            encoding="utf-8",
        )
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"\n## {title} ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})\n")
        for line in lines:
            f.write(f"- {line}\n")


def patch(path: Path, label: str, old: str, new: str) -> str | None:
    if not path.exists() or old not in path.read_text(encoding="utf-8"):
        return None
    text = path.read_text(encoding="utf-8").replace(old, new)
    path.write_text(text, encoding="utf-8")
    return f"{path.name}: {label}"


def patch_all_glob(glob: str, label: str, old: str, new: str) -> list[str]:
    notes: list[str] = []
    for path in sorted(RU_DIR.glob(glob)) + sorted(EN_DIR.glob(glob)):
        n = patch(path, label, old, new)
        if n:
            notes.append(n)
    return notes


def ru_common() -> list[str]:
    notes: list[str] = []
    for path in sorted(RU_DIR.glob("Fine*")):
        for label, old, new in [
            ("bracket typo", "чернилом}", "чернилом]"),
            ("triple И in КП", "КОМПАРТИИИ", "КОМПАРТИИ"),
            ("Latin 0", "К0МИТЕТ", "КОМИТЕТ"),
            ("Latin 0", "ГОСБЕЗОПАСН0СТИ", "ГОСБЕЗОПАСНОСТИ"),
        ]:
            n = patch(path, label, old, new)
            if n:
                notes.append(n)
    return notes


def en_common() -> list[str]:
    return patch_all_glob("Fine*", "fixed → crossed out (secrecy stamp)", "Secret [fixed]", "Secret [crossed out]") + patch_all_glob(
        "Fine*", "Sov. secret crossed out", "Sov. secret [fixed]", "Sov. secret [crossed out]"
    )


def fix_1230() -> list[str]:
    ru = RU_DIR / "FineReader-016-0001-1230-Original_Rus.docx.txt"
    en = EN_DIR / "FineReader-016-0001-1230-ENG.txt"
    notes: list[str] = []
    old_hdr = """g.ia.-3                  [Soviet emblem]   160 [184 crossed out]          
          



October 18, 1985 g.             Kyiv                     No. 239
                                                                                     
Not Secret [manuscript text]. 
Sov. secret [fixed] 
24/2 - 3363 02.09.13 р. [manuscript text]
Ex. No. 1

[stamped in red ink]."""
    new_hdr = f"""g.ia.-3                  [Soviet emblem]   160 [184 crossed out]

{KGB_HEAD_EN}October 18, 1985          Kyiv                     No. 239

Not Secret [manuscript text]
Sov. secret [crossed out]
24/2 - 3363 02.09.13 р. [manuscript text]
Ex. No. 1

[stamped in red ink]."""
    n = patch(en, "header + KGB letterhead", old_hdr, new_hdr)
    if n:
        notes.append(n)
    for label, old, new in [
        ("foreign OUN", "against foreign OUN[s]", "against foreign OUN"),
        ("OUNite accomplices", "Nazi OUN-accomplices", "Nazi OUNite accomplices"),
        ("stripped of citizenship", "stripped off American citizenship", "stripped of American citizenship"),
        ("comma spacing", "the KGB of the Ukrainian SSR,through", "the KGB of the Ukrainian SSR, through"),
    ]:
        n = patch(en, label, old, new)
        if n:
            notes.append(n)
    return notes


def fix_1245() -> list[str]:
    en = EN_DIR / "FineReader-016-0001-1245-ENG.txt"
    notes: list[str] = []
    old = """mv.-3                [Soviet emblem]       365 [56 crossed out]
          

December 29, 1986 g.         Kyiv                      No. 310                                                                    

Not Secret [manuscript text]. 
Secret [crossed out] 
24/2 - 3424 
Copy No. 1
02.09.13 р. [manuscript text]"""
    new = f"""mv.-3                [Soviet emblem]       365 [56 crossed out]

{KGB_HEAD_EN}December 29, 1986         Kyiv                      No. 310

Not Secret [manuscript text]
Secret [crossed out]
24/2 - 3424 [manuscript text]
30.08.13
Copy No. 1"""
    n = patch(en, "header dates/brackets", old, new)
    if n:
        notes.append(n)
    for label, old, new in [
        ("stamp note", "[stamped with blackened chornil].", "[stamped in red ink]."),
        ("page note", "[next page - 366; 57 - fixed]", "[next page - 366; 57 - crossed out]"),
        ("page note", "[next page - 368; 59 - fixed]", "[next page - 368; 59 - crossed out]"),
        ("page note", "[next page - 369; 60 - fixed]", "[next page - 369; 60 - crossed out]"),
        ("cooperation OUNites", "cooperation of the OUNites with", "cooperation of OUNites with"),
    ]:
        n = patch(en, label, old, new)
        if n:
            notes.append(n)
    return notes


def fix_1247() -> list[str]:
    en = EN_DIR / "FineReader-016-0001-1247-ENG.txt"
    old = """vb-2                  [Soviet emblem]   150 [56 crossed out]          
          


6 March 1987 g.             Kyiv                     No. 53/sv"""
    new = f"""vb-2                  [Soviet emblem]   150 [56 crossed out]

{KGB_HEAD_EN}6 March 1987              Kyiv                     No. 53/sv"""
    n = patch(en, "KGB letterhead", old, new)
    return [n] if n else []


def fix_1249_80_83() -> list[str]:
    en = EN_DIR / "FineReader-F.16-Op.01-Spr.1249-ENG.txt"
    old = """ZB-2 [Soviet emblem] 365 [56 crossed out]
31 March 1987               Kyiv                    No. 82/sv
Not classified [handwritten text]
 Secret [crossed out]
 Copy No. 1
 24/2 – 3425 [handwritten text]
 30.08.13
CENTRAL COMMITTEE OF THE COMMUNIST PARTY
 OF UKRAINE"""
    new = f"""ZB-2 [Soviet emblem] 365 [56 crossed out]

{KGB_HEAD_EN}31 March 1987               Kyiv                    No. 82/sv

Not Secret [manuscript text]
Secret [crossed out]
Copy No. 1
24/2 - 3425 [manuscript text]
30.08.13

CENTRAL COMMITTEE OF THE COMMUNIST PARTY
OF UKRAINE"""
    n = patch(en, "header alignment", old, new)
    return [n] if n else []


def fix_1256() -> list[str]:
    en = EN_DIR / "Fine Reader - 016-0001-1256-Eng.txt"
    old = """                                                                                                                        128 [198 fixed]

Sept. 10, 87                                                                                                                                        №230
                                                                                                     Netaemno [manuscript text]
                                                                             24/2 - 3423 30.08.2013 r. [manuscript text]
                                                                                                                            Secret [fixed]
                                                                                                                               Copy. No. 2


 
                                                                                To the Head of the Propaganda and Agitation    
                                    Department of the Central Committee of the Communist Party of Ukraine

                                                                                                            [to] Comrade Kravchuk L.M."""
    new = """128 [198 crossed out]

10 September 1987                       No. 230

Not Secret [manuscript text]
24/2 - 3423 30.08.2013 р. [manuscript text]
Secret [crossed out]
Copy No. 2

To the Head of the Propaganda and Agitation Department
of the Central Committee of the Communist Party of Ukraine

[to] Comrade Kravchuk L.M."""
    n = patch(en, "de-OCR header layout", old, new)
    notes = [n] if n else []
    n2 = patch(
        en,
        "transliteration",
        "emissaries of foreign centers of the OUN Ia.Dobosh, A.Klimchuk, I.Zelenaia",
        "emissaries of foreign OUN centers Ya. Dobosh, A. Klimchuk, I. Zelenaia",
    )
    if n2:
        notes.append(n2)
    return notes


def fix_1262_149() -> list[str]:
    en = EN_DIR / "FineReader-016-0001-1262-149-50-Eng.txt"
    notes: list[str] = []
    old = """                        [Soviet emblem]    149 [130 crossed out]
          

28 April 1988 g.         Kyiv                      No. 62/sv                                                                    

Not Secret [manuscript text]. 
Secret [crossed out] 
24/2 - 3425 
02.09.13 р. [manuscript text]



CENTRAL COMMITTEE OF THE COMMUNIST PARTY OF UKRAINE

Information Report"""
    new = f"""                        [Soviet emblem]    149 [130 crossed out]

{KGB_HEAD_EN}28 April 1988              Kyiv                      No. 62/sv

Not Secret [manuscript text]
Secret [crossed out]
24/2 - 3425 [manuscript text]
30.08.13

CENTRAL COMMITTEE OF THE COMMUNIST PARTY OF UKRAINE

INFORMATION REPORT"""
    n = patch(en, "header", old, new)
    if n:
        notes.append(n)
    n2 = patch(
        en,
        "section heading OCR",
        """O conducted foreign
 OUN actions
  The Banderite "Mikhnovsky Ukrainian Student Youth Society" attempted""",
        """On Actions Conducted by Foreign OUN

The Banderite "Ukrainian Student Youth Society named after Mikhnovsky" attempted""",
    )
    if n2:
        notes.append(n2)
    return notes


def fix_1262_198() -> list[str]:
    en = EN_DIR / "FineReader-016-0001-1262-198-200-Eng.txt"
    old = """               [Soviet emblem]              198 [173 crossed out]
          

22 May 1988         Kyiv                      No. 79                                                                    

Not Secret [manuscript text]. 
Secret [crossed out] 
24/2 - 3426 
2013 [manuscript text]



CENTRAL COMMITTEE OF THE COMMUNIST PARTY 
OF UKRAINE"""
    new = f"""               [Soviet emblem]              198 [173 crossed out]

{KGB_HEAD_EN}22 May 1988              Kyiv                      No. 79

Not Secret [manuscript text]
Secret [crossed out]
24/2 - 3426 [manuscript text]
2013 р.

CENTRAL COMMITTEE OF THE COMMUNIST PARTY
OF UKRAINE"""
    n = patch(en, "header", old, new)
    return [n] if n else []


def sync_ru() -> None:
    sys.path.insert(0, str(ROOT))
    with open(ROOT / "config" / "pipeline_config.example.json", encoding="utf-8") as f:
        config = json.load(f)
    from ingest import sync_russian_originals

    sync_russian_originals(config, ROOT)


def main() -> None:
    notes: list[str] = []
    notes.extend(ru_common())
    notes.extend(en_common())
    notes.extend(fix_1230())
    notes.extend(fix_1245())
    notes.extend(fix_1247())
    notes.extend(fix_1249_80_83())
    notes.extend(fix_1256())
    notes.extend(fix_1262_149())
    notes.extend(fix_1262_198())
    # Remaining global EN phrases in FineReader set
    for path in sorted(EN_DIR.glob("Fine*")):
        n = patch(path, "handwritten → manuscript", "handwritten text", "manuscript text")
        if n:
            notes.append(n)
        n = patch(path, "Not classified", "Not classified", "Not Secret")
        if n:
            notes.append(n)
    log_section("FineReader pass", notes)
    sync_ru()
    log_section("FineReader sync", ["data/russian_originals updated"])
    print(f"FineReader fixes: {len(notes)} items → {LOG_PATH}")


if __name__ == "__main__":
    main()