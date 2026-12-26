"""Run a QA script's ``sudo -n -- COMMAND`` reads as the test's own user.

The files these tests read belong to the user that runs them, so ``sudo`` adds
nothing but a program the test runner may not have. Any other use of ``sudo``
still fails.
"""

from __future__ import annotations

import subprocess
from typing import Any
from unittest.mock import patch

PREFIX = ["sudo", "-n", "--"]


def without_sudo() -> Any:
    real_run = subprocess.run

    def run(command: Any, *args: Any, **kwargs: Any) -> Any:
        command = list(command)
        if command[:1] == ["sudo"]:
            if command[: len(PREFIX)] != PREFIX:
                raise AssertionError(f"unexpected sudo command: {command[:4]}")
            command = command[len(PREFIX):]
        return real_run(command, *args, **kwargs)

    return patch.object(subprocess, "run", run)
