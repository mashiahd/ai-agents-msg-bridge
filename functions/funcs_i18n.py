"""UI languages, themes and translations."""

import json
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path

LOCALES = Path(__file__).resolve().parents[1] / "locales"


class Language(StrEnum):
    EN = "en"
    HE = "he"

    @property
    def direction(self) -> str:
        """Writing direction for the HTML dir attribute."""
        return "rtl" if self is Language.HE else "ltr"


class Theme(StrEnum):
    SYSTEM = "system"
    LIGHT = "light"
    DARK = "dark"



def read_texts(language: Language) -> dict[str, str]:
    """Read the shared texts and those of single screens: locales/en.json and locales/en/*.json."""
    texts: dict[str, str] = {}
    for path in (LOCALES / f"{language}.json", *sorted((LOCALES / language.value).glob("*.json"))):
        new = json.loads(path.read_text(encoding="utf-8"))
        if twice := texts.keys() & new.keys():
            raise ValueError(f"{path.name} repeats {min(twice)}")
        texts |= new
    return texts


_TEXTS = {language: read_texts(language) for language in Language}


def translator(language: Language) -> Callable[[str], str]:
    """Return t("dotted.key") for one language. A missing key raises KeyError."""
    return _TEXTS[language].__getitem__
