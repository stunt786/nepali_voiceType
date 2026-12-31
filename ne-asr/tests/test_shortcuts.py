"""Unit tests for shortcut parsing, canonicalization, and conflict rules."""

from __future__ import annotations

import pytest

from ne_asr.shortcuts import (
    ACTION_PUSH_TO_TALK,
    ACTION_START_LISTENING,
    ACTION_STOP_LISTENING,
    ACTION_TOGGLE_LISTENING,
    DEFAULT_SHORTCUT_TEXTS,
    KEY_DEFS,
    Shortcut,
    ShortcutError,
    default_shortcut_bindings,
    display_shortcut,
    parse_shortcut,
    shortcut_map_to_texts,
    summarize_shortcuts,
    validate_shortcut_map,
)


def test_default_shortcuts_cover_all_actions() -> None:
    defaults = default_shortcut_bindings()
    assert set(defaults) == {
        ACTION_PUSH_TO_TALK,
        ACTION_TOGGLE_LISTENING,
        ACTION_START_LISTENING,
        ACTION_STOP_LISTENING,
    }
    assert {action: shortcut.text for action, shortcut in defaults.items()} == {
        "push_to_talk": "right_alt",
        "toggle_listening": "ctrl+alt+space",
        "start_listening": "f9",
        "stop_listening": "f10",
    }
    assert defaults[ACTION_TOGGLE_LISTENING].label == "Ctrl + Alt + Space"
    assert {
        action: shortcut.text for action, shortcut in defaults.items()
    } == DEFAULT_SHORTCUT_TEXTS


def test_default_bindings_are_fresh_objects() -> None:
    first = default_shortcut_bindings()
    first[ACTION_PUSH_TO_TALK] = parse_shortcut("f8")
    second = default_shortcut_bindings()
    assert second[ACTION_PUSH_TO_TALK].text == "right_alt"


@pytest.mark.parametrize(
    ("raw", "text", "label"),
    [
        ("right_alt", "right_alt", "Right Alt"),
        (" Right Alt ", "right_alt", "Right Alt"),
        ("alt_gr", "right_alt", "Right Alt"),
        ("alt_r", "right_alt", "Right Alt"),
        ("f9", "f9", "F9"),
        ("F12", "f12", "F12"),
        ("space+alt+ctrl", "ctrl+alt+space", "Ctrl + Alt + Space"),
        ("Control_L + Alt_L + SPACE", "ctrl+alt+space", "Ctrl + Alt + Space"),
        ("shift+control+A", "ctrl+shift+a", "Ctrl + Shift + A"),
        ("ctrl+shift+v", "ctrl+shift+v", "Ctrl + Shift + V"),
        ("super+return", "super+enter", "Super + Enter"),
        ("win+dot", "super+period", "Super + ."),
        ("ctrl+ctrl+a", "ctrl+a", "Ctrl + A"),
        ("right_ctrl+a", "right_ctrl+a", "Right Ctrl + A"),
    ],
)
def test_parse_shortcut_canonicalizes(raw: str, text: str, label: str) -> None:
    shortcut = parse_shortcut(raw)
    assert shortcut.text == text
    assert shortcut.label == label
    assert str(shortcut) == text


@pytest.mark.parametrize(
    "raw", ["right_alt", "right_ctrl", "right_shift", "right_super", "f1", "f9",
            "f12", "home", "end", "insert", "delete", "pageup", "pagedown", "up",
            "down", "left", "right"]
)
def test_safe_single_keys_are_allowed(raw: str) -> None:
    assert parse_shortcut(raw).text == raw


@pytest.mark.parametrize(
    "raw", ["a", "z", "1", "0", "space", "enter", "tab", "backspace", "escape",
            "minus", ".", "/"]
)
def test_single_printable_or_editing_key_is_rejected(raw: str) -> None:
    with pytest.raises(ShortcutError) as excinfo:
        parse_shortcut(raw)
    message = str(excinfo.value)
    assert "cannot be used alone" in message
    assert "ctrl+space" in message


@pytest.mark.parametrize("raw", ["ctrl", "alt", "shift", "super"])
def test_single_left_modifier_is_rejected(raw: str) -> None:
    with pytest.raises(ShortcutError) as excinfo:
        parse_shortcut(raw)
    message = str(excinfo.value)
    assert "cannot be used alone" in message
    assert "right_alt" in message
    assert "common desktop shortcuts" in message


def test_left_modifier_is_allowed_in_a_chord() -> None:
    assert parse_shortcut("ctrl+alt+space").text == "ctrl+alt+space"
    assert parse_shortcut("super+a").text == "super+a"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", "cannot be empty"),
        ("   ", "cannot be empty"),
        ("ctrl+", "empty key"),
        ("+a", "empty key"),
        ("ctrl++a", "empty key"),
        ("ctrl+alt", "has no main key"),
        ("shift+super", "has no main key"),
        ("a+b", "only one non-modifier key"),
        ("ctrl+a+b", "only one non-modifier key"),
        ("caps_lock", "Unknown shortcut key"),
        ("ctrl+banana", "Unknown shortcut key"),
    ],
)
def test_invalid_shortcut_syntax_has_actionable_errors(
    raw: str, expected: str
) -> None:
    with pytest.raises(ShortcutError) as excinfo:
        parse_shortcut(raw)
    assert expected in str(excinfo.value)


def test_parse_shortcut_requires_string() -> None:
    with pytest.raises(ShortcutError, match="must be a string"):
        parse_shortcut(123)  # type: ignore[arg-type]


def test_shortcut_evdev_identities() -> None:
    right_alt = parse_shortcut("right_alt")
    assert right_alt.evdev_codes == (100,)
    assert right_alt.evdev_names == ("KEY_RIGHTALT",)

    toggle = parse_shortcut("ctrl+alt+space")
    assert toggle.evdev_codes == (29, 56, 57)
    assert toggle.evdev_names == ("KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_SPACE")

    assert parse_shortcut("f9").evdev_codes == (67,)
    assert parse_shortcut("f10").evdev_codes == (68,)
    assert parse_shortcut("ctrl+shift+v").evdev_codes == (29, 42, 47)
    assert parse_shortcut("super+a").evdev_codes == (125, 30)
    # Every catalog key has a unique evdev code so two names cannot alias one
    # physical key in the evdev listener.
    codes = [key.evdev_code for key in KEY_DEFS.values()]
    assert len(codes) == len(set(codes))


def test_validate_shortcut_map_fills_defaults_and_keeps_unassigned() -> None:
    validated = validate_shortcut_map(
        {ACTION_START_LISTENING: "f8", ACTION_STOP_LISTENING: ""},
        fill_defaults=True,
    )
    assert set(validated) == {
        ACTION_PUSH_TO_TALK,
        ACTION_TOGGLE_LISTENING,
        ACTION_START_LISTENING,
        ACTION_STOP_LISTENING,
    }
    assert validated[ACTION_PUSH_TO_TALK] == parse_shortcut("right_alt")
    assert validated[ACTION_TOGGLE_LISTENING] == parse_shortcut("ctrl+alt+space")
    assert validated[ACTION_START_LISTENING] == parse_shortcut("f8")
    assert validated[ACTION_STOP_LISTENING] is None

    without_defaults = validate_shortcut_map(
        {ACTION_PUSH_TO_TALK: "right_alt", ACTION_STOP_LISTENING: None}
    )
    assert without_defaults[ACTION_PUSH_TO_TALK] == parse_shortcut("right_alt")
    assert without_defaults[ACTION_STOP_LISTENING] is None
    assert without_defaults[ACTION_START_LISTENING] is None


def test_validate_shortcut_map_accepts_shortcut_objects() -> None:
    validated = validate_shortcut_map(
        {
            ACTION_PUSH_TO_TALK: parse_shortcut("right_alt"),
            ACTION_TOGGLE_LISTENING: "ctrl+alt+space",
            ACTION_START_LISTENING: None,
            ACTION_STOP_LISTENING: "f10",
        }
    )
    assert validated[ACTION_START_LISTENING] is None
    assert validated[ACTION_STOP_LISTENING].text == "f10"


def test_validate_shortcut_map_rejects_unknown_actions() -> None:
    with pytest.raises(ShortcutError) as excinfo:
        validate_shortcut_map({"quit": "f12"}, fill_defaults=True)
    message = str(excinfo.value)
    assert "Unknown shortcut action" in message
    assert "quit" in message
    assert "push_to_talk" in message


def test_validate_shortcut_map_rejects_duplicate_bindings() -> None:
    with pytest.raises(ShortcutError) as excinfo:
        validate_shortcut_map(
            {
                ACTION_START_LISTENING: "f9",
                ACTION_STOP_LISTENING: "F9",
            }
        )
    message = str(excinfo.value)
    assert "assigned to both" in message
    assert "F9" in message


@pytest.mark.parametrize(
    ("short_value", "long_value"),
    [
        ("f9", "ctrl+f9"),
        ("right_alt", "ctrl+right_alt+f9"),
        ("right_ctrl", "ctrl+right_ctrl+a"),
        ("right_shift", "shift+right_shift+f10"),
    ],
)
def test_validate_shortcut_map_rejects_overlapping_subset(
    short_value: str, long_value: str
) -> None:
    with pytest.raises(ShortcutError) as excinfo:
        validate_shortcut_map(
            {
                ACTION_START_LISTENING: short_value,
                ACTION_STOP_LISTENING: long_value,
            }
        )
    message = str(excinfo.value)
    assert "overlaps" in message
    assert "shorter shortcut would fire" in message


def test_validate_shortcut_map_allows_disjoint_chords_sharing_a_modifier() -> None:
    validated = validate_shortcut_map(
        {
            ACTION_PUSH_TO_TALK: "right_alt",
            ACTION_TOGGLE_LISTENING: "ctrl+alt+space",
            ACTION_START_LISTENING: "ctrl+alt+f9",
            ACTION_STOP_LISTENING: "ctrl+shift+f10",
        }
    )
    assert validated[ACTION_START_LISTENING].text == "ctrl+alt+f9"
    assert validated[ACTION_STOP_LISTENING].text == "ctrl+shift+f10"


def test_serialize_display_and_summarize_shortcuts() -> None:
    shortcuts = {
        ACTION_PUSH_TO_TALK: parse_shortcut("alt_gr"),
        ACTION_TOGGLE_LISTENING: parse_shortcut("ctrl+alt+space"),
        ACTION_START_LISTENING: None,
        ACTION_STOP_LISTENING: parse_shortcut("f10"),
    }
    texts = shortcut_map_to_texts(shortcuts)
    assert texts == {
        "push_to_talk": "right_alt",
        "toggle_listening": "ctrl+alt+space",
        "start_listening": "",
        "stop_listening": "f10",
    }
    assert display_shortcut("alt_gr") == "Right Alt"
    assert display_shortcut(None) == "Unassigned"
    assert display_shortcut("") == "Unassigned"
    assert summarize_shortcuts(shortcuts) == (
        "push_to_talk=right_alt, toggle_listening=ctrl+alt+space, "
        "start_listening=unassigned, stop_listening=f10"
    )
    assert Shortcut is type(shortcuts[ACTION_PUSH_TO_TALK])
