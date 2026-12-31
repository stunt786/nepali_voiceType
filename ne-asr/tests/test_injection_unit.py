"""Unit tests for injection backends: exact argv, fallbacks, and detection.

All subprocess calls go through ``run_command``, which is replaced here with a
recording fake. No real xdotool/xclip/wl-copy/ydotool binary is executed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

import pytest

from ne_asr.inject import (
    InjectorUnavailable,
    create_injector,
    detect_session,
    warn_if_wayland_tools_missing,
)
from ne_asr.inject import linux_detect, linux_wayland, linux_x11
from ne_asr.inject.linux_wayland import LinuxWaylandInjector
from ne_asr.inject.linux_x11 import LinuxX11Injector, is_terminal_class


@dataclass
class FakeProc:
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


class RecordingRunner:
    def __init__(self, responder: Callable[[list[str], dict[str, Any]], FakeProc]):
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self._responder = responder

    def __call__(self, argv, **kwargs):
        argv_list = list(argv)
        self.calls.append((argv_list, dict(kwargs)))
        return self._responder(argv_list, kwargs)

    @property
    def argvs(self) -> list[list[str]]:
        return [argv for argv, _kwargs in self.calls]


# ---------------------------------------------------------------------------
# X11
# ---------------------------------------------------------------------------


def make_x11(
    monkeypatch: pytest.MonkeyPatch,
    *,
    saved_clipboard: str = "previous clipboard",
    window_class: str = "Firefox",
    overrides: dict[tuple[str, ...], FakeProc] | None = None,
    clipboard_tool: str = "xclip",
    env: dict[str, str] | None = None,
):
    overrides = overrides or {}

    def responder(argv: list[str], kwargs: dict[str, Any]) -> FakeProc:
        key = tuple(argv)
        if key in overrides:
            return overrides[key]
        if argv in (
            ["xclip", "-selection", "clipboard", "-o"],
            ["xsel", "--clipboard", "--output"],
        ):
            return FakeProc(stdout=saved_clipboard)
        if argv == ["xdotool", "getactivewindow", "getwindowclassname"]:
            return FakeProc(stdout=window_class)
        return FakeProc()

    runner = RecordingRunner(responder)
    sleeps: list[float] = []
    monkeypatch.setattr(linux_x11, "run_command", runner)
    injector = LinuxX11Injector(
        env=env or {},
        clipboard_tool=clipboard_tool,
        sleep=sleeps.append,
    )
    return injector, runner, sleeps


def test_x11_paste_argv_clipboard_restore_and_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injector, runner, sleeps = make_x11(monkeypatch)
    transcript = "नमस्ते hello world"

    assert injector.inject(transcript) is True

    assert runner.argvs == [
        ["xclip", "-selection", "clipboard", "-o"],
        ["xclip", "-selection", "clipboard", "-i"],
        ["xdotool", "getactivewindow", "getwindowclassname"],
        ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
        ["xclip", "-selection", "clipboard", "-i"],
    ]
    kwargs = [kw for _argv, kw in runner.calls]
    assert kwargs[1]["input_text"] == transcript
    assert kwargs[4]["input_text"] == "previous clipboard"
    assert kwargs[0]["timeout"] == 3.0
    assert kwargs[3]["timeout"] == 5.0
    assert sleeps == [0.25]


@pytest.mark.parametrize(
    "window_class", ["Gnome-terminal", "gnome-terminal-server", "konsole", "Alacritty", "kitty", "xterm"]
)
def test_x11_terminal_uses_ctrl_shift_v(
    monkeypatch: pytest.MonkeyPatch, window_class: str
) -> None:
    injector, runner, sleeps = make_x11(monkeypatch, window_class=window_class)
    assert injector.inject("नमस्ते hello") is True
    assert ["xdotool", "key", "--clearmodifiers", "ctrl+shift+v"] in runner.argvs
    assert ["xdotool", "key", "--clearmodifiers", "ctrl+v"] not in runner.argvs
    assert sleeps == [0.25]


def test_is_terminal_class() -> None:
    for name in ("gnome-terminal", "Gnome-Terminal", "konsole", "alacritty", "kitty", "xterm"):
        assert is_terminal_class(name)
    for name in ("Firefox", "code", "Slack", "discord", "", None):
        assert not is_terminal_class(name)


def test_x11_paste_failure_falls_back_to_xdotool_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcript = "नमस्ते hello world"
    injector, runner, sleeps = make_x11(
        monkeypatch,
        overrides={
            ("xdotool", "key", "--clearmodifiers", "ctrl+v"): FakeProc(
                returncode=1, stderr="XGetInputFocus failed"
            )
        },
    )

    assert injector.inject(transcript) is True
    assert runner.argvs == [
        ["xclip", "-selection", "clipboard", "-o"],
        ["xclip", "-selection", "clipboard", "-i"],
        ["xdotool", "getactivewindow", "getwindowclassname"],
        ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
        ["xdotool", "type", "--clearmodifiers", "--delay", "12", "--", transcript],
        ["xclip", "-selection", "clipboard", "-i"],
    ]
    assert runner.calls[-1][1]["input_text"] == "previous clipboard"
    assert sleeps == [0.25]


def test_x11_force_type_skips_clipboard(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, runner, sleeps = make_x11(
        monkeypatch, env={"NE_ASR_X11_FORCE_TYPE": "1"}
    )
    assert injector.inject("hello") is True
    assert runner.argvs == [
        ["xdotool", "type", "--clearmodifiers", "--delay", "12", "--", "hello"]
    ]
    assert sleeps == []


def test_x11_xsel_clipboard_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, runner, _sleeps = make_x11(
        monkeypatch, clipboard_tool="xsel", saved_clipboard="old"
    )
    assert injector.inject("new") is True
    assert runner.argvs == [
        ["xsel", "--clipboard", "--output"],
        ["xsel", "--clipboard", "--input"],
        ["xdotool", "getactivewindow", "getwindowclassname"],
        ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
        ["xsel", "--clipboard", "--input"],
    ]
    assert runner.calls[1][1]["input_text"] == "new"
    assert runner.calls[4][1]["input_text"] == "old"


def test_x11_clipboard_set_failure_falls_back_to_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injector, runner, sleeps = make_x11(
        monkeypatch,
        overrides={
            ("xclip", "-selection", "clipboard", "-i"): FakeProc(
                returncode=1, stderr="Error: Can't open display"
            )
        },
    )
    assert injector.inject("hello") is True
    assert runner.argvs == [
        ["xclip", "-selection", "clipboard", "-o"],
        ["xclip", "-selection", "clipboard", "-i"],
        ["xdotool", "type", "--clearmodifiers", "--delay", "12", "--", "hello"],
    ]
    assert sleeps == []


def test_x11_missing_binaries_return_false_with_actionable_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def missing(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(linux_x11, "run_command", missing)
    injector = LinuxX11Injector(env={}, clipboard_tool="xclip", sleep=lambda _s: None)
    with caplog.at_level(logging.ERROR, logger="ne_asr.inject.x11"):
        assert injector.inject("hello") is False
    assert any("sudo apt install -y xdotool" in rec.message for rec in caplog.records)


def test_x11_empty_text_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, runner, sleeps = make_x11(monkeypatch)
    assert injector.inject("") is True
    assert runner.calls == []
    assert sleeps == []


def test_x11_is_available_reports_missing_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(linux_x11, "tool_available", lambda name: False)
    injector = LinuxX11Injector(env={}, clipboard_tool="xclip")
    available, reason = injector.is_available()
    assert available is False
    assert "sudo apt install -y xdotool xclip xsel" in reason

    monkeypatch.setattr(linux_x11, "tool_available", lambda name: True)
    available, reason = LinuxX11Injector(env={}, clipboard_tool="xclip").is_available()
    assert available is True
    assert reason == ""


# ---------------------------------------------------------------------------
# Wayland
# ---------------------------------------------------------------------------


def make_wayland(
    monkeypatch: pytest.MonkeyPatch,
    *,
    saved_clipboard: str = "old clip",
    overrides: dict[tuple[str, ...], FakeProc] | None = None,
    env: dict[str, str] | None = None,
    keystroke_tool: str = "ydotool",
    fallback_tool: str | None = None,
):
    overrides = overrides or {}

    def responder(argv: list[str], kwargs: dict[str, Any]) -> FakeProc:
        key = tuple(argv)
        if key in overrides:
            return overrides[key]
        if argv == ["wl-paste", "--no-newline"]:
            return FakeProc(stdout=saved_clipboard)
        return FakeProc()

    runner = RecordingRunner(responder)
    sleeps: list[float] = []
    monkeypatch.setattr(linux_wayland, "run_command", runner)
    injector = LinuxWaylandInjector(
        env=env or {},
        sleep=sleeps.append,
        keystroke_tool=keystroke_tool,
        fallback_tool=fallback_tool,
    )
    return injector, runner, sleeps


def test_wayland_paste_argv_and_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, runner, sleeps = make_wayland(monkeypatch)
    transcript = "नमस्ते hello world"

    assert injector.inject(transcript) is True

    assert runner.argvs == [
        ["wl-paste", "--no-newline"],
        ["wl-copy"],
        ["ydotool", "key", "29:1", "47:1", "47:0", "29:0"],
        ["wl-copy"],
    ]
    kwargs = [kw for _argv, kw in runner.calls]
    assert kwargs[1]["input_text"] == transcript
    assert kwargs[3]["input_text"] == "old clip"
    assert kwargs[1]["timeout"] == 3.0
    assert kwargs[1]["capture"] is False  # wl-copy forks; pipes would hang
    assert kwargs[3]["capture"] is False
    assert kwargs[2]["timeout"] == 5.0
    assert sleeps == [0.25]


def test_run_command_capture_false_ignores_inherited_stdio_pipe() -> None:
    """A forked child holding stderr must not hang capture=False (wl-copy)."""
    import subprocess
    import time

    from ne_asr.inject.base import run_command

    script = "sleep 1 & echo child-holds-pipe >&2; exit 0"
    started = time.monotonic()
    result = run_command(
        ["sh", "-c", script],
        timeout=0.5,
        capture=False,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 0
    assert "child-holds-pipe" in result.stderr
    assert elapsed < 0.5

    with pytest.raises(subprocess.TimeoutExpired):
        run_command(
            ["sh", "-c", script],
            timeout=0.2,
            capture=True,
        )


def test_wayland_terminal_combo_override(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, runner, _sleeps = make_wayland(
        monkeypatch, env={"NE_ASR_WAYLAND_PASTE_COMBO": "ctrl+shift+v"}
    )
    assert injector.inject("hello") is True
    assert runner.argvs == [
        ["wl-paste", "--no-newline"],
        ["wl-copy"],
        ["ydotool", "key", "29:1", "42:1", "47:1", "47:0", "42:0", "29:0"],
        ["wl-copy"],
    ]


def test_wayland_unknown_combo_falls_back_to_ctrl_v(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injector, runner, _sleeps = make_wayland(
        monkeypatch, env={"NE_ASR_WAYLAND_PASTE_COMBO": "meta+q"}
    )
    assert injector.inject("hello") is True
    assert ["ydotool", "key", "29:1", "47:1", "47:0", "29:0"] in runner.argvs


def test_wayland_wtype_mode_types_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, runner, sleeps = make_wayland(
        monkeypatch, keystroke_tool="wtype", fallback_tool=None
    )
    transcript = "नमस्ते hello"
    assert injector.inject(transcript) is True
    assert runner.argvs == [["wtype", "--", transcript]]
    assert sleeps == []


def test_wayland_paste_failure_falls_back_to_wtype(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcript = "नमस्ते hello"
    injector, runner, sleeps = make_wayland(
        monkeypatch,
        keystroke_tool="ydotool",
        fallback_tool="wtype",
        overrides={
            ("ydotool", "key", "29:1", "47:1", "47:0", "29:0"): FakeProc(
                returncode=2, stderr="failed to connect socket"
            )
        },
    )
    assert injector.inject(transcript) is True
    assert runner.argvs == [
        ["wl-paste", "--no-newline"],
        ["wl-copy"],
        ["ydotool", "key", "29:1", "47:1", "47:0", "29:0"],
        ["wtype", "--", transcript],
        ["wl-copy"],
    ]
    assert runner.calls[-1][1]["input_text"] == "old clip"
    assert sleeps == [0.25]


def test_wayland_wl_copy_failure_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    injector, runner, sleeps = make_wayland(
        monkeypatch,
        fallback_tool=None,
        overrides={
            ("wl-copy",): FakeProc(returncode=1, stderr="Failed to connect to a Wayland display")
        },
    )
    assert injector.inject("hello") is False
    assert runner.argvs == [["wl-paste", "--no-newline"], ["wl-copy"]]
    assert sleeps == []


def test_wayland_wl_copy_failure_with_wtype_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injector, runner, sleeps = make_wayland(
        monkeypatch,
        keystroke_tool="ydotool",
        fallback_tool="wtype",
        overrides={
            ("wl-copy",): FakeProc(returncode=1, stderr="no display"),
            ("wtype", "--", "hello"): FakeProc(returncode=0),
        },
    )
    assert injector.inject("hello") is True
    assert runner.argvs == [
        ["wl-paste", "--no-newline"],
        ["wl-copy"],
        ["wtype", "--", "hello"],
    ]
    assert sleeps == []


def test_wayland_is_available_checks_socket(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(linux_wayland, "tool_available", lambda name: True)
    env = {"XDG_RUNTIME_DIR": str(tmp_path)}
    injector = LinuxWaylandInjector(
        env=env, keystroke_tool="ydotool", fallback_tool=None
    )
    available, reason = injector.is_available()
    assert available is False
    assert "ydotoold socket not found" in reason
    assert "systemctl --user enable --now ydotool.service" in reason

    (tmp_path / ".ydotool_socket").write_text("")
    available, reason = injector.is_available()
    assert available is True
    assert reason == ""


def test_wayland_is_available_reports_missing_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(linux_wayland, "tool_available", lambda name: False)
    injector = LinuxWaylandInjector(
        env={}, keystroke_tool="ydotool", fallback_tool=None
    )
    available, reason = injector.is_available()
    assert available is False
    assert "sudo apt install -y wl-clipboard ydotool" in reason


def test_wayland_socket_path_honors_ydotool_socket_env() -> None:
    assert linux_wayland.ydotool_socket_path(
        {"YDOTOOL_SOCKET": "/run/user/1000/custom.sock"}
    ) == linux_wayland.Path("/run/user/1000/custom.sock")
    assert linux_wayland.ydotool_socket_path(
        {"XDG_RUNTIME_DIR": "/run/user/1000"}
    ) == linux_wayland.Path("/run/user/1000/.ydotool_socket")


# ---------------------------------------------------------------------------
# Session detection / backend selection
# ---------------------------------------------------------------------------


def test_detect_session_variants() -> None:
    assert detect_session({"XDG_SESSION_TYPE": "x11"}).session_type == "x11"
    assert detect_session({"XDG_SESSION_TYPE": "Wayland"}).session_type == "wayland"
    assert detect_session({"WAYLAND_DISPLAY": "wayland-0"}).session_type == "wayland"
    assert detect_session({"DISPLAY": ":0"}).session_type == "x11"
    assert detect_session({}).session_type == "unknown"
    info = detect_session(
        {
            "XDG_SESSION_TYPE": "wayland",
            "WAYLAND_DISPLAY": "wayland-0",
            "DISPLAY": ":0",
            "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
        }
    )
    assert info.wayland_display == "wayland-0"
    assert info.display == ":0"
    assert info.desktop == "ubuntu:GNOME"


def test_warn_if_wayland_tools_missing_logs_apt_commands(caplog) -> None:
    class FakeLogger:
        def __init__(self):
            self.warnings: list[str] = []

        def warning(self, message):
            self.warnings.append(message)

    import ne_asr.inject.linux_detect as detect_mod

    original = detect_mod.tool_available
    detect_mod.tool_available = lambda name: False
    try:
        logger = FakeLogger()
        warnings = warn_if_wayland_tools_missing(env={}, logger=logger)  # type: ignore[arg-type]
    finally:
        detect_mod.tool_available = original
    assert len(warnings) == 2
    assert logger.warnings == warnings
    assert "sudo apt install -y wl-clipboard" in warnings[0]
    assert "sudo apt install -y ydotool" in warnings[1]
    assert "wtype" in warnings[1]


def test_create_injector_selects_backend_and_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[tuple[str, dict]] = []

    class FakeX11:
        def __init__(self, env=None):
            created.append(("x11", dict(env or {})))

    class FakeWayland:
        def __init__(self, env=None):
            created.append(("wayland", dict(env or {})))

    import ne_asr.inject as inject_pkg

    monkeypatch.setattr(inject_pkg, "LinuxX11Injector", FakeX11)
    monkeypatch.setattr(inject_pkg, "LinuxWaylandInjector", FakeWayland)
    warn_calls: list[dict] = []
    monkeypatch.setattr(
        inject_pkg,
        "warn_if_wayland_tools_missing",
        lambda env=None, logger=None: warn_calls.append(dict(env or {})),
    )

    assert isinstance(
        create_injector(env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}), FakeX11
    )
    assert warn_calls == []
    assert isinstance(
        create_injector(
            env={"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}
        ),
        FakeWayland,
    )
    assert len(warn_calls) == 1
    assert [name for name, _env in created] == ["x11", "wayland"]

    with pytest.raises(InjectorUnavailable) as excinfo:
        create_injector(env={})
    assert "XDG_SESSION_TYPE" in str(excinfo.value)
