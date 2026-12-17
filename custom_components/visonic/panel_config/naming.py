"""Naming helpers for the panel configuration entities.

Standard library only: no Home Assistant, no pyvisonic and no imports from this package, so the
rules can be unit tested anywhere (``tests/panel_config/test_entities_static.py``).

* ``clean_label``    tidy a settings map option or setting label for display
* ``option_map``     display label -> raw value for a select, lossless and in menu order
* ``slug_from_key``  unique_id suffix from a settings map base key
* ``is_slug``        the rule every unique_id suffix must meet

Why a slug may only hold lowercase letters and underscores: the integration prunes the
entities of a removed zone by matching ``visonic_z13[_a-z]*`` against the unique_id. A digit
in the suffix would let the entity escape that pruning, so digits are spelled out.
"""

from __future__ import annotations

from collections.abc import Container, Mapping
import re

__all__ = ["clean_label", "is_slug", "option_map", "slug_from_key"]

# "1. Exit/Entry 1", "10.Emergency", "8. 24h silent" carry menu numbering; "1.5 seconds" does not.
_NUMBERING = re.compile(r"^\d{1,2}\.(?:\s+|(?=[^\d\s]))")
_WORD_START = re.compile(r"(^|[\s\-/(])([a-z])")
_SLUG = re.compile(r"[a-z]+(?:_[a-z]+)*")
_UNDERSCORES = re.compile(r"_+")
_DIGIT_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")


def clean_label(label: object) -> str:
    """Return a label fit for display.

    Strips, collapses runs of whitespace, drops a leading menu number ("1. ", "10."), title-cases
    a label that is entirely lower case and capitalises the first letter of any other label.
    """
    text = " ".join(str(label if label is not None else "").split())
    text = _NUMBERING.sub("", text, count=1).strip()
    if not text:
        return ""
    if text == text.lower() and any(ch.isalpha() for ch in text):
        return _WORD_START.sub(lambda m: m.group(1) + m.group(2).upper(), text)
    if text[0].islower():
        return text[0].upper() + text[1:]
    return text


def option_map(
    options: Mapping[object, object] | None, hidden: Container[int] = ()
) -> dict[str, int]:
    """Return ``{display label: raw value}`` for a select, in the order of ``options``.

    ``options`` maps raw value (int, or a string holding an int) to the label in the settings map.
    Raw values in ``hidden`` are left out. The result is lossless: two options whose cleaned
    labels collide get the raw value appended, and an option with an empty label is shown as
    its raw value, so every label maps back to exactly one raw value.
    """
    result: dict[str, int] = {}
    for key, label in (options or {}).items():
        try:
            raw = int(key)  # type: ignore[call-overload]
        except (TypeError, ValueError):
            continue
        if raw in hidden:
            continue
        text = clean_label(label) or str(raw)
        if text in result:
            text = f"{text} ({raw})"
        while text in result:
            text += "'"
        result[text] = raw
    return result


def slug_from_key(key: object) -> str:
    """Return a unique_id suffix for a settings map key: lowercase letters and underscores only.

    The ``EE_`` prefix is dropped and digits are spelled out, for example
    ``EE_DET_CONT_REED_SWITCH_N1`` -> ``det_cont_reed_switch_n_one``.
    """
    text = str(key).strip().lower()
    if text.startswith("ee_"):
        text = text[3:]
    parts: list[str] = []
    for ch in text:
        if "a" <= ch <= "z":
            parts.append(ch)
        elif "0" <= ch <= "9":
            parts.append(f"_{_DIGIT_WORDS[int(ch)]}_")
        else:
            parts.append("_")
    return _UNDERSCORES.sub("_", "".join(parts)).strip("_")


def is_slug(slug: object) -> bool:
    """Return True for a non-empty slug of lowercase letters and single underscores."""
    return isinstance(slug, str) and _SLUG.fullmatch(slug) is not None
