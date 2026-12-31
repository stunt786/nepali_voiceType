"""Global shortcut bindings for dictation operations.

A shortcut is one key (for example ``right_alt`` or ``f9``) or a chord of
modifiers plus one main key (for example ``ctrl+alt+space``). Bindings are
serialized as canonical lower-case strings and parsed into
:class:`Shortcut` objects used by both the evdev (Wayland) and pynput (X11)
listeners.

The supported operations are:

``push_to_talk``
    Hold the shortcut while speaking; release to transcribe and inject.
``toggle_listening``
    Press once to start listening, press again to stop and transcribe.
``start_listening``
    Press to start listening without holding the key.
``stop_listening``
    Press to stop an active recording and transcribe.

The default bindings are Right Alt (push-to-talk), Ctrl+Alt+Space (toggle),
F9 (start) and F10 (stop). Bindings can be changed in the desktop UI or in
``~/.config/ne-asr/settings.json``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from ne_asr.config import ConfigError

ACTION_PUSH_TO_TALK = "push_to_talk"
ACTION_TOGGLE_LISTENING = "toggle_listening"
ACTION_START_LISTENING = "start_listening"
ACTION_STOP_LISTENING = "stop_listening"

SHORTCUT_ACTIONS: tuple[str, ...] = (
    ACTION_PUSH_TO_TALK,
    ACTION_TOGGLE_LISTENING,
    ACTION_START_LISTENING,
    ACTION_STOP_LISTENING,
)

ACTION_LABELS: dict[str, str] = {
    ACTION_PUSH_TO_TALK: "Push-to-talk (hold)",
    ACTION_TOGGLE_LISTENING: "Toggle listening",
    ACTION_START_LISTENING: "Start listening",
    ACTION_STOP_LISTENING: "Stop listening",
}

ACTION_DESCRIPTIONS: dict[str, str] = {
    ACTION_PUSH_TO_TALK: "Hold while speaking; release to transcribe and insert.",
    ACTION_TOGGLE_LISTENING: "Press once to start listening; press again to stop.",
    ACTION_START_LISTENING: "Start listening without holding the shortcut.",
    ACTION_STOP_LISTENING: "Stop an active recording and transcribe.",
}

DEFAULT_SHORTCUT_TEXTS: dict[str, str] = {
    ACTION_PUSH_TO_TALK: "right_alt",
    ACTION_TOGGLE_LISTENING: "ctrl+alt+space",
    ACTION_START_LISTENING: "f9",
    ACTION_STOP_LISTENING: "f10",
}


class ShortcutError(ConfigError):
    """Invalid shortcut syntax or conflicting shortcut assignments."""


@dataclass(frozen=True)
class KeyDef:
    """One physical key with canonical, evdev and pynput identities."""

    name: str
    label: str
    evdev_name: str
    evdev_code: int
    pynput_key: str | None = None
    pynput_char: str | None = None
    modifier: bool = False
    order: int = 200


def _char_key_def(char: str, evdev_code: int) -> KeyDef:
    return KeyDef(
        name=char,
        label=char.upper(),
        evdev_name=f"KEY_{char.upper()}",
        evdev_code=evdev_code,
        pynput_char=char,
        order=100 + ord(char),
    )


def _build_key_defs() -> dict[str, KeyDef]:
    defs: list[KeyDef] = [
        # Modifiers. Generic ctrl/alt/shift/super mean the left-hand key,
        # matching what desktop shortcut editors usually capture.
        KeyDef("ctrl", "Ctrl", "KEY_LEFTCTRL", 29, pynput_key="ctrl", modifier=True, order=10),
        KeyDef("right_ctrl", "Right Ctrl", "KEY_RIGHTCTRL", 97, pynput_key="ctrl_r", modifier=True, order=11),
        KeyDef("alt", "Alt", "KEY_LEFTALT", 56, pynput_key="alt", modifier=True, order=20),
        KeyDef("right_alt", "Right Alt", "KEY_RIGHTALT", 100, pynput_key="alt_r", modifier=True, order=21),
        KeyDef("shift", "Shift", "KEY_LEFTSHIFT", 42, pynput_key="shift", modifier=True, order=30),
        KeyDef("right_shift", "Right Shift", "KEY_RIGHTSHIFT", 54, pynput_key="shift_r", modifier=True, order=31),
        KeyDef("super", "Super", "KEY_LEFTMETA", 125, pynput_key="cmd", modifier=True, order=40),
        KeyDef("right_super", "Right Super", "KEY_RIGHTMETA", 126, pynput_key="cmd_r", modifier=True, order=41),
        # Named main keys.
        KeyDef("escape", "Esc", "KEY_ESC", 1, pynput_key="esc", order=150),
        KeyDef("backspace", "Backspace", "KEY_BACKSPACE", 14, pynput_key="backspace", order=151),
        KeyDef("tab", "Tab", "KEY_TAB", 15, pynput_key="tab", order=152),
        KeyDef("enter", "Enter", "KEY_ENTER", 28, pynput_key="enter", order=153),
        KeyDef("space", "Space", "KEY_SPACE", 57, pynput_key="space", order=154),
        KeyDef("insert", "Insert", "KEY_INSERT", 110, pynput_key="insert", order=155),
        KeyDef("delete", "Delete", "KEY_DELETE", 111, pynput_key="delete", order=156),
        KeyDef("home", "Home", "KEY_HOME", 102, pynput_key="home", order=157),
        KeyDef("end", "End", "KEY_END", 107, pynput_key="end", order=158),
        KeyDef("pageup", "Page Up", "KEY_PAGEUP", 104, pynput_key="page_up", order=159),
        KeyDef("pagedown", "Page Down", "KEY_PAGEDOWN", 109, pynput_key="page_down", order=160),
        KeyDef("up", "Up", "KEY_UP", 103, pynput_key="up", order=161),
        KeyDef("down", "Down", "KEY_DOWN", 108, pynput_key="down", order=162),
        KeyDef("left", "Left", "KEY_LEFT", 105, pynput_key="left", order=163),
        KeyDef("right", "Right", "KEY_RIGHT", 106, pynput_key="right", order=164),
        # Punctuation.
        KeyDef("minus", "-", "KEY_MINUS", 12, pynput_char="-", order=130),
        KeyDef("equal", "=", "KEY_EQUAL", 13, pynput_char="=", order=131),
        KeyDef("leftbrace", "[", "KEY_LEFTBRACE", 26, pynput_char="[", order=132),
        KeyDef("rightbrace", "]", "KEY_RIGHTBRACE", 27, pynput_char="]", order=133),
        KeyDef("semicolon", ";", "KEY_SEMICOLON", 39, pynput_char=";", order=134),
        KeyDef("apostrophe", "'", "KEY_APOSTROPHE", 40, pynput_char="'", order=135),
        KeyDef("grave", "`", "KEY_GRAVE", 41, pynput_char="`", order=136),
        KeyDef("backslash", "\\", "KEY_BACKSLASH", 43, pynput_char="\\", order=137),
        KeyDef("comma", ",", "KEY_COMMA", 51, pynput_char=",", order=138),
        KeyDef("period", ".", "KEY_DOT", 52, pynput_char=".", order=139),
        KeyDef("slash", "/", "KEY_SLASH", 53, pynput_char="/", order=140),
    ]
    # Function keys F1..F12.
    f_codes = [59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88]
    for index, code in enumerate(f_codes, start=1):
        defs.append(
            KeyDef(
                f"f{index}",
                f"F{index}",
                f"KEY_F{index}",
                code,
                pynput_key=f"f{index}",
                order=170 + index,
            )
        )
    # Letters and digits use their Linux evdev codes (KEY_A=30 .. KEY_Z=44,
    # KEY_1=2 .. KEY_0=11).
    letter_codes = {
        "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22,
        "i": 23, "o": 24, "p": 25, "a": 30, "s": 31, "d": 32, "f": 33,
        "g": 34, "h": 35, "j": 36, "k": 37, "l": 38, "z": 44, "x": 45,
        "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    }
    digit_codes = {
        "1": 2, "2": 3, "3": 4, "4": 5, "5": 6,
        "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    }
    for char, code in {**letter_codes, **digit_codes}.items():
        defs.append(_char_key_def(char, code))
    # Preserve deterministic insertion order by order then name for display
    # formatting; lookups only care about name.
    return {key.name: key for key in sorted(defs, key=lambda k: (k.order, k.name))}


KEY_DEFS: dict[str, KeyDef] = _build_key_defs()
_MODIFIER_ORDER: tuple[str, ...] = (
    "ctrl", "right_ctrl", "alt", "right_alt",
    "shift", "right_shift", "super", "right_super",
)
_MODIFIER_RANK = {name: index for index, name in enumerate(_MODIFIER_ORDER)}

#: Modifiers that are safe to use on their own as a global shortcut. Left-hand
#: Ctrl/Alt/Shift/Super are part of almost every desktop chord, so binding one
#: alone would fire on unrelated shortcuts; only the right-hand keys (such as
#: the default Right Alt push-to-talk key) may be used standalone.
SAFE_SINGLE_MODIFIERS: frozenset[str] = frozenset(
    {"right_ctrl", "right_alt", "right_shift", "right_super"}
)

#: Non-modifier keys that are safe to use on their own as a global shortcut.
#: Printable keys (letters, digits, punctuation, Space) and editing keys
#: (Tab, Enter, Backspace, Escape) would fire while typing in other apps, so
#: they must be combined with a modifier.
SAFE_SINGLE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "insert", "delete", "home", "end",
        "pageup", "pagedown", "up", "down", "left", "right",
        *(f"f{index}" for index in range(1, 13)),
    }
)

_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "left_ctrl": "ctrl",
    "left_control": "ctrl",
    # X11 keysym spellings (Control_L, Alt_L, ...) and pynput enum names.
    "control_l": "ctrl",
    "control_r": "right_ctrl",
    "ctrl_l": "ctrl",
    "ctrl_r": "right_ctrl",
    "alt_l": "alt",
    "alt_r": "right_alt",
    "altgr": "right_alt",
    "alt_gr": "right_alt",
    "left_alt": "alt",
    "shift_l": "shift",
    "shift_r": "right_shift",
    "left_shift": "shift",
    "super_l": "super",
    "super_r": "right_super",
    "meta": "super",
    "meta_l": "super",
    "meta_r": "right_super",
    "win": "super",
    "windows": "super",
    "left_super": "super",
    "cmd": "super",
    "cmd_l": "super",
    "cmd_r": "right_super",
    "right_meta": "right_super",
    "return": "enter",
    "esc": "escape",
    "del": "delete",
    "ins": "insert",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "page_up": "pageup",
    "page_down": "pagedown",
    "bracketleft": "leftbrace",
    "bracketright": "rightbrace",
    "dot": "period",
    "comma": "comma",
}

#: Reverse pynput ``Key`` attribute names -> canonical names. Includes the
#: modifier aliases that pynput emits on some layouts.
PYNPUT_KEY_TO_CANONICAL: dict[str, str] = {
    key.pynput_key: key.name
    for key in KEY_DEFS.values()
    if key.pynput_key is not None
}
PYNPUT_KEY_TO_CANONICAL.update(
    {
        "alt_gr": "right_alt",
        "cmd": "super",
        "ctrl": "ctrl",
        "alt": "alt",
        "shift": "shift",
    }
)
PYNPUT_CHAR_TO_CANONICAL: dict[str, str] = {
    key.pynput_char: key.name
    for key in KEY_DEFS.values()
    if key.pynput_char is not None
}


def is_modifier(name: str) -> bool:
    return KEY_DEFS[name].modifier


def _canonical_key_name(raw: str) -> str:
    token = raw.strip().lower().replace(" ", "_")
    if token in KEY_DEFS:
        return token
    alias = _ALIASES.get(token)
    if alias is not None:
        return alias
    # Friendly symbols accepted in hand-edited settings files.
    symbol_map = {
        "-": "minus", "=": "equal", "[": "leftbrace", "]": "rightbrace",
        ";": "semicolon", "'": "apostrophe", "`": "grave",
        "\\": "backslash", ",": "comma", ".": "period", "/": "slash",
    }
    if raw.strip() in symbol_map:
        return symbol_map[raw.strip()]
    supported = ", ".join(sorted(KEY_DEFS))
    raise ShortcutError(
        f"Unknown shortcut key {raw.strip()!r}. Supported key names include: {supported}."
    )


def _ordered_keys(names: Iterable[str]) -> tuple[str, ...]:
    unique = list(dict.fromkeys(names))
    modifiers = sorted(
        (name for name in unique if is_modifier(name)),
        key=lambda name: _MODIFIER_RANK.get(name, 99),
    )
    mains = [name for name in unique if not is_modifier(name)]
    return tuple([*modifiers, *mains])


@dataclass(frozen=True)
class Shortcut:
    """A parsed shortcut: one key or modifiers plus one main key."""

    keys: tuple[str, ...]

    @property
    def text(self) -> str:
        return "+".join(self.keys)

    @property
    def label(self) -> str:
        return " + ".join(KEY_DEFS[name].label for name in self.keys)

    @property
    def evdev_codes(self) -> tuple[int, ...]:
        return tuple(KEY_DEFS[name].evdev_code for name in self.keys)

    @property
    def evdev_names(self) -> tuple[str, ...]:
        return tuple(KEY_DEFS[name].evdev_name for name in self.keys)

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.text


def parse_shortcut(value: str) -> Shortcut:
    """Parse and canonicalize a shortcut string.

    Accepts ``right_alt``, ``f9``, ``ctrl+alt+space`` and similar. Raises
    :class:`ShortcutError` with an actionable message on invalid input.
    """
    if not isinstance(value, str):
        raise ShortcutError(
            f"Shortcut must be a string, got {type(value).__name__}."
        )
    if not value.strip():
        raise ShortcutError("A shortcut cannot be empty.")
    raw_parts = value.split("+")
    if any(not part.strip() for part in raw_parts):
        raise ShortcutError(
            f"Invalid shortcut {value!r}: empty key around '+'. "
            "Use names like 'right_alt', 'f9' or 'ctrl+alt+space'."
        )
    names = [_canonical_key_name(part) for part in raw_parts]
    unique = list(dict.fromkeys(names))
    mains = [name for name in unique if not is_modifier(name)]
    modifiers = [name for name in unique if is_modifier(name)]
    if len(mains) > 1:
        shown = ", ".join(KEY_DEFS[name].label for name in mains)
        raise ShortcutError(
            f"Invalid shortcut {value!r}: a shortcut can contain only one "
            f"non-modifier key (got {shown}). Use modifiers plus one key, "
            "for example 'ctrl+alt+space'."
        )
    if not mains and len(modifiers) > 1:
        shown = " + ".join(KEY_DEFS[name].label for name in modifiers)
        raise ShortcutError(
            f"Invalid shortcut {value!r}: {shown} has no main key. "
            "Combine modifiers with a key, such as 'ctrl+alt+space', or "
            "assign a single key such as 'right_alt'."
        )
    if len(unique) == 1:
        only = unique[0]
        if is_modifier(only):
            if only not in SAFE_SINGLE_MODIFIERS:
                raise ShortcutError(
                    f"Invalid shortcut {value!r}: {KEY_DEFS[only].label!r} cannot "
                    "be used alone because it is part of common desktop "
                    "shortcuts. Use a right-side modifier such as 'right_alt', "
                    "or combine it with a key (for example 'ctrl+alt+space')."
                )
        elif only not in SAFE_SINGLE_KEY_NAMES:
            raise ShortcutError(
                f"Invalid shortcut {value!r}: {KEY_DEFS[only].label!r} cannot be "
                "used alone because it would trigger while typing in other "
                "apps. Add a modifier (for example 'ctrl+space'), or choose a "
                "right-side modifier, F1–F12, or a navigation key such as 'f9' "
                "or 'home'."
            )
    return Shortcut(_ordered_keys(unique))


def default_shortcut_bindings() -> dict[str, Shortcut]:
    """Return fresh default bindings for every operation."""
    return {
        action: parse_shortcut(DEFAULT_SHORTCUT_TEXTS[action])
        for action in SHORTCUT_ACTIONS
    }


ShortcutValue = Shortcut | str | None


def normalize_shortcut_value(value: ShortcutValue) -> Shortcut | None:
    """Return a parsed Shortcut, or None for an unassigned (empty) value."""
    if value is None:
        return None
    if isinstance(value, Shortcut):
        return value
    if not isinstance(value, str):
        raise ShortcutError(
            f"Shortcut must be a string, got {type(value).__name__}."
        )
    if not value.strip():
        return None
    return parse_shortcut(value)


def validate_shortcut_map(
    bindings: Mapping[str, ShortcutValue],
    *,
    fill_defaults: bool = False,
) -> dict[str, Shortcut | None]:
    """Validate a complete/near-complete shortcut map.

    Returns an ordered dictionary keyed by every action in
    :data:`SHORTCUT_ACTIONS`. ``None`` means the action is unassigned. Raises
    :class:`ShortcutError` for unknown actions, invalid values, duplicate
    bindings, or a binding whose keys are a strict subset of another binding
    (which would fire while typing the longer chord).
    """
    unknown = sorted(set(bindings) - set(SHORTCUT_ACTIONS))
    if unknown:
        raise ShortcutError(
            f"Unknown shortcut action(s): {', '.join(unknown)}. "
            f"Supported actions: {', '.join(SHORTCUT_ACTIONS)}."
        )
    result: dict[str, Shortcut | None] = {}
    defaults = default_shortcut_bindings() if fill_defaults else {}
    for action in SHORTCUT_ACTIONS:
        if action in bindings:
            result[action] = normalize_shortcut_value(bindings[action])
        elif fill_defaults:
            result[action] = defaults[action]
        else:
            result[action] = None

    by_keys: dict[frozenset[str], str] = {}
    for action in SHORTCUT_ACTIONS:
        shortcut = result[action]
        if shortcut is None:
            continue
        key_set = frozenset(shortcut.keys)
        if key_set in by_keys:
            other = by_keys[key_set]
            raise ShortcutError(
                f"Shortcut {shortcut.label!r} ({shortcut.text}) is assigned to "
                f"both {ACTION_LABELS[other]} and {ACTION_LABELS[action]}. "
                "Choose a different key combination."
            )
        by_keys[key_set] = action

    # A binding that is a strict subset of another would trigger while the
    # user is pressing the longer chord (e.g. F9 and Ctrl+F9, or Alt and
    # Ctrl+Alt+Space).
    assigned = [
        (action, frozenset(result[action].keys))  # type: ignore[union-attr]
        for action in SHORTCUT_ACTIONS
        if result[action] is not None
    ]
    for action, keys in assigned:
        for other_action, other_keys in assigned:
            if action == other_action or keys == other_keys:
                continue
            if keys < other_keys:
                short = result[action]
                long = result[other_action]
                assert short is not None and long is not None
                raise ShortcutError(
                    f"Shortcut {short.label!r} ({short.text}) for "
                    f"{ACTION_LABELS[action]} overlaps with {long.label!r} "
                    f"({long.text}) for {ACTION_LABELS[other_action]}: the "
                    "shorter shortcut would fire while pressing the longer "
                    "one. Choose non-overlapping shortcuts."
                )
    return result


def shortcut_map_to_texts(
    shortcuts: Mapping[str, Shortcut | None]
) -> dict[str, str]:
    """Serialize validated bindings to settings strings ('' = unassigned)."""
    return {
        action: (shortcuts[action].text if shortcuts.get(action) is not None else "")
        for action in SHORTCUT_ACTIONS
    }


def display_shortcut(value: Shortcut | str | None) -> str:
    shortcut = normalize_shortcut_value(value)
    return shortcut.label if shortcut is not None else "Unassigned"


def summarize_shortcuts(shortcuts: Mapping[str, Shortcut | None]) -> str:
    return ", ".join(
        f"{action}={shortcuts[action].text if shortcuts.get(action) else 'unassigned'}"
        for action in SHORTCUT_ACTIONS
    )


__all__ = [
    "ACTION_DESCRIPTIONS",
    "ACTION_LABELS",
    "ACTION_PUSH_TO_TALK",
    "ACTION_START_LISTENING",
    "ACTION_STOP_LISTENING",
    "ACTION_TOGGLE_LISTENING",
    "DEFAULT_SHORTCUT_TEXTS",
    "KEY_DEFS",
    "PYNPUT_CHAR_TO_CANONICAL",
    "PYNPUT_KEY_TO_CANONICAL",
    "SAFE_SINGLE_KEY_NAMES",
    "SAFE_SINGLE_MODIFIERS",
    "SHORTCUT_ACTIONS",
    "Shortcut",
    "ShortcutError",
    "ShortcutValue",
    "default_shortcut_bindings",
    "display_shortcut",
    "is_modifier",
    "normalize_shortcut_value",
    "parse_shortcut",
    "shortcut_map_to_texts",
    "summarize_shortcuts",
    "validate_shortcut_map",
]
