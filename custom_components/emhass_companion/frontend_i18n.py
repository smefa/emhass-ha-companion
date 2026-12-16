"""Card translations: merge the per-language JSON files for the dashboard cards.

Layout: ``frontend/translations/<language>/<namespace>.json``, each a flat map
of key to text. A key is addressed from the cards as ``<namespace>.<key>``.
English is the reference; other languages may omit keys and fall back to it.
"""

from __future__ import annotations

import json
from pathlib import Path

TRANSLATIONS_MARKER = "/*__TRANSLATIONS__*/ {}"
TRANSLATIONS_DIR = Path(__file__).parent / "frontend" / "translations"


def load_card_translations(root: Path = TRANSLATIONS_DIR) -> dict[str, dict[str, str]]:
    """Return ``{language: {"namespace.key": text}}`` for every shipped language."""
    merged: dict[str, dict[str, str]] = {}
    if not root.is_dir():
        return merged
    for language_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        table: dict[str, str] = {}
        for path in sorted(language_dir.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            table.update({f"{path.stem}.{key}": value for key, value in data.items()})
        merged[language_dir.name.lower()] = table
    return merged
