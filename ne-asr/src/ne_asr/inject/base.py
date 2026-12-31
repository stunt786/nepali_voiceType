"""Injector interface and the single subprocess wrapper used by all backends.

Every call to xdotool/xclip/xsel/wl-copy/wl-paste/ydotool/wtype goes through
:func:`run_command` (or, for the launcher fallback, a module alias of it) so
tests can mock the subprocess layer instead of executing real desktop tools.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from abc import ABC, abstractmethod
from typing import Mapping, Sequence

DEFAULT_COMMAND_TIMEOUT = 5.0


class InjectorUnavailable(RuntimeError):
    """No usable injection backend exists for the current session."""


class Injector(ABC):
    """Interface implemented by all platform injectors."""

    name: str = "base"

    @abstractmethod
    def inject(self, text: str) -> bool:
        """Insert ``text`` into the currently focused window.

        Returns ``True`` on success and ``False`` on failure (never raises for
        ordinary tool failures; actionable details are logged).
        """

    def is_available(self) -> tuple[bool, str]:
        """Preflight check: ``(available, reason_if_not)``."""
        return True, ""


def run_command(
    argv: Sequence[str],
    *,
    input_text: str | None = None,
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
    env: Mapping[str, str] | None = None,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Thin, timeout-enforced wrapper around ``subprocess.run``.

    ``check=False`` so callers can inspect return codes and choose fallbacks.

    ``capture=False`` writes stderr to a temporary regular file instead of a
    pipe and discards stdout. This is required for ``wl-copy``: it forks a
    background clipboard owner that inherits stdout/stderr, so a pipe would
    never see EOF and every call would hit the timeout even though the copy
    succeeded. The temporary file still preserves stderr text for diagnostics.
    """
    if capture:
        return subprocess.run(
            list(argv),
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )

    with tempfile.TemporaryFile(mode="w+b") as err_file:
        result = subprocess.run(
            list(argv),
            input=input_text.encode("utf-8") if input_text is not None else None,
            stdout=subprocess.DEVNULL,
            stderr=err_file,
            timeout=timeout,
            env=env,
            check=False,
        )
        err_file.seek(0)
        stderr = err_file.read().decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(result.args, result.returncode, "", stderr)


def tool_available(name: str) -> bool:
    """Return True if ``name`` is executable on PATH."""
    return shutil.which(name) is not None
