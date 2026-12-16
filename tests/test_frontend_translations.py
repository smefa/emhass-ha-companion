"""The card translation files: shape, completeness, and use from the cards."""

import json
from pathlib import Path
import re

import pytest

from custom_components.emhass_companion.frontend_i18n import (
    TRANSLATIONS_DIR,
    load_card_translations,
)

FRONTEND = Path(__file__).parents[1] / "custom_components/emhass_companion/frontend"
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _placeholders(text):
    return set(PLACEHOLDER.findall(text))


def test_english_is_the_reference_language():
    assert "en" in load_card_translations()


def test_every_language_directory_matches_english_files():
    """A language may be incomplete, but must not carry keys English lacks."""
    english = load_card_translations()["en"]
    for language, table in load_card_translations().items():
        extra = set(table) - set(english)
        assert not extra, f"{language} has keys missing from en: {sorted(extra)}"


def test_placeholders_match_english():
    english = load_card_translations()["en"]
    for language, table in load_card_translations().items():
        for key, text in table.items():
            assert _placeholders(text) == _placeholders(english[key]), f"{language}:{key}"


@pytest.mark.parametrize("language", ["fr", "nl", "sv"])
def test_shipped_languages_are_complete(language):
    tables = load_card_translations()
    missing = set(tables["en"]) - set(tables[language])
    assert not missing, f"{language} lacks {sorted(missing)}"


def test_every_key_used_by_a_card_exists():
    english = load_card_translations()["en"]
    used = set()
    for script in FRONTEND.glob("*.js"):
        used |= set(
            re.findall(
                r"""\bt\(\s*[\w.]+\s*,\s*["']([a-z_]+\.[\w.]+)["']""", script.read_text("utf-8")
            )
        )
    assert used, "no card calls t()"
    assert not used - set(english), sorted(used - set(english))


def test_json_files_are_flat_string_maps():
    for path in TRANSLATIONS_DIR.glob("*/*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()), path
