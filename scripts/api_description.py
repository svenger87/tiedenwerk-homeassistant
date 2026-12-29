#!/usr/bin/env python3
"""The description of Tiedenwerk's Integration API that the tests check against.

    scripts/api_description.py            fetch the pinned version
    scripts/api_description.py --latest   fetch the newest one, pin unchanged
    scripts/api_description.py --update   pin the newest version and fetch it
    scripts/api_description.py --check    say whether the pinned one is out of date

The pin is a commit of svenger87/tiedenwerk in tests/api_description.commit.
The file itself is fetched to .api/ and not committed: it belongs to Tiedenwerk
and is under its licence, the AGPL, while this repository is MIT.
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIN = ROOT / "tests" / "api_description.commit"
COPY = ROOT / ".api" / "integration-v1.yaml"
FILE = "webapp/openapi/integration-v1.yaml"
REPOSITORY = "svenger87/tiedenwerk"


def _get(url: str, accept: str) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "api-description"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def _description(commit: str) -> bytes:
    return _get(f"https://raw.githubusercontent.com/{REPOSITORY}/{commit}/{FILE}", "*/*")


def _newest_commit() -> str:
    url = f"https://api.github.com/repos/{REPOSITORY}/commits/main"
    return _get(url, "application/vnd.github.sha").decode().strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--latest", action="store_true")
    what.add_argument("--update", action="store_true")
    what.add_argument("--check", action="store_true")
    args = parser.parse_args()

    pinned = PIN.read_text().strip()
    if args.check:
        if _description(pinned) == _description(_newest_commit()):
            print("The pinned API description is up to date.")
        else:
            # A workflow command: GitHub shows it on the run's page.
            print(
                "::warning::Tiedenwerk's API description has changed since "
                f"{pinned[:8]}. Run scripts/api_description.py --update and the tests."
            )
        return 0

    commit = _newest_commit() if args.latest or args.update else pinned
    COPY.parent.mkdir(exist_ok=True)
    COPY.write_bytes(_description(commit))
    if args.update:
        PIN.write_text(f"{commit}\n")
    print(f"Fetched the API description at {commit[:8]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
