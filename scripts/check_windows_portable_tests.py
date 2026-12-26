#!/usr/bin/env python3
"""Run the test modules `dev_check.py` runs on Windows with `fcntl` blocked.

CI has no Windows runner. What breaks the Windows run most often is a listed
module, or one test in it, that reaches a module needing the POSIX-only
`fcntl` or the open flags `O_DIRECTORY` and `O_NOFOLLOW`. This runs every listed
module on Linux, each in its own interpreter, where these are missing as they
are on Windows. Child processes a test starts are not blocked, and nothing else
about Windows is imitated.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.dev_check import WINDOWS_PORTABLE_TEST_MODULES  # noqa: E402

BOOTSTRAP = """
import os, sys, unittest
sys.modules["fcntl"] = None
for name in ("O_DIRECTORY", "O_NOFOLLOW"):
    vars(os).pop(name, None)  # Windows itself has neither.
unittest.main(module=None, argv=["unittest", "-v", sys.argv[1]])
"""
RAN = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)


def run_module(module: str, root: Path = ROOT) -> tuple[int, str]:
    """Return (tests run, problem); an empty problem means the module passed."""

    try:
        result = subprocess.run(
            [sys.executable, "-c", BOOTSTRAP, module],
            cwd=root, capture_output=True, text=True, errors="replace", timeout=600, check=False,
        )
    except subprocess.TimeoutExpired:
        return 0, "did not finish within 600 seconds"
    ran = RAN.search(result.stderr)
    count = int(ran.group(1)) if ran else 0
    if result.returncode:
        return count, result.stderr[-6000:]
    return count, "" if count else "ran no test"


def check(modules: tuple[str, ...], *, jobs: int, root: Path = ROOT) -> int:
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = list(pool.map(lambda module: run_module(module, root), modules))
    failed = 0
    for module, (count, problem) in zip(modules, results):
        if problem:
            failed += 1
            print(f"FAIL {module} without fcntl:\n{problem}\n", file=sys.stderr)
        else:
            print(f"ok   {module}: {count} tests")
    if failed:
        print(
            f"{failed} of {len(modules)} modules on WINDOWS_PORTABLE_TEST_MODULES (scripts/dev_check.py) do not "
            "run without fcntl. Import what needs it inside the test and skip there without it, or move the "
            "test to a module that is not on the list.",
            file=sys.stderr,
        )
        return 1
    print(f"{sum(count for count, _ in results)} tests in {len(modules)} modules ran without fcntl")
    return 0 if modules else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Windows portable test list with fcntl blocked.")
    parser.add_argument("modules", nargs="*", help="test modules (default: the whole Windows portable list)")
    parser.add_argument("--jobs", type=int, default=max(1, min(4, os.cpu_count() or 1)), help="modules run at once")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    return check(tuple(args.modules) or WINDOWS_PORTABLE_TEST_MODULES, jobs=args.jobs)


if __name__ == "__main__":
    sys.exit(main())
