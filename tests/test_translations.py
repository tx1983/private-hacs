"""Keep the translation files in step with strings.json."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent / "custom_components" / "private_hacs"
FORMS_WITH_TOKEN_LINK = [
    ("config", "user"),
    ("config", "reauth_confirm"),
    ("options", "update_token"),
]


def flatten(node, prefix: str = "") -> dict[str, str]:
    if isinstance(node, str):
        return {prefix: node}
    result: dict[str, str] = {}
    for key, value in node.items():
        result |= flatten(value, f"{prefix}.{key}")
    return result


def load(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def placeholders(text: str) -> list[str]:
    return sorted(set(re.findall(r"{\w+}", text)))


def test_english_matches_strings() -> None:
    assert load("translations/en.json") == load("strings.json")


def test_russian_is_complete() -> None:
    strings = flatten(load("strings.json"))
    russian = flatten(load("translations/ru.json"))
    assert russian.keys() == strings.keys()
    for key, text in strings.items():
        assert placeholders(russian[key]) == placeholders(text), key


@pytest.mark.parametrize("name", ["strings.json", "translations/ru.json"])
@pytest.mark.parametrize(("section", "step"), FORMS_WITH_TOKEN_LINK)
def test_forms_link_to_token_page(name: str, section: str, step: str) -> None:
    assert "]({token_url})" in load(name)[section]["step"][step]["description"]
