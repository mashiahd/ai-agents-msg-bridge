"""Wait for the checks of a commit on GitHub and say the result in a few lines. Needs no login: the repository is public.

    python tools/ci_status.py [commit]      exit code 0: all green · 1: something failed · 2: no answer in time
"""

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = "https://api.github.com"
PAUSE_SECONDS, LONGEST_WAIT_SECONDS = 20, 15 * 60  # 60 questions an hour are free
GOOD = {"success", "skipped", "neutral"}


def git(*words: str) -> str:
    """Ask git."""
    return subprocess.run(["git", *words], capture_output=True, text=True, check=True).stdout.strip()


def ask(path: str) -> dict | list:
    """Read one answer of the public API."""
    request = urllib.request.Request(f"{API}{path}", headers={"User-Agent": "ci-status", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=20) as answer:
        return json.load(answer)


def report(repository: str, checks: list[dict]) -> int:
    """Print one line for each check: how many tests ran, or why it failed."""
    for check in checks:
        is_good = check["conclusion"] in GOOD
        notes = ask(f"/repos/{repository}/check-runs/{check['id']}/annotations") if check["output"]["annotations_count"] else []
        counts = "".join(f": {note['message']}" for note in notes if note["title"] == "test" and note["annotation_level"] == "notice")
        print(f"{'ok  ' if is_good else 'FAIL'} {check['name']}{counts}")
        if not is_good:
            for note in notes:
                if note["annotation_level"] == "failure":
                    print(f"     {note['message'][:300]}")
            print(f"     {check['html_url']}")
    return 0 if all(check["conclusion"] in GOOD for check in checks) else 1


def main() -> int:
    """Ask until every check is done."""
    commit = git("rev-parse", sys.argv[1] if len(sys.argv) > 1 else "HEAD")
    repository = re.sub(r"^.*github\.com[:/]|\.git$", "", git("remote", "get-url", "origin"))
    end, seen = time.monotonic() + LONGEST_WAIT_SECONDS, 0
    while time.monotonic() < end:
        try:
            checks = ask(f"/repos/{repository}/commits/{commit}/check-runs?filter=latest")["check_runs"]
        except urllib.error.URLError as error:
            print(f"GitHub: {error}")
            checks = []
        if checks and len(checks) == seen and all(check["status"] == "completed" for check in checks):
            return report(repository, sorted(checks, key=lambda check: check["name"]))
        seen = len(checks)  # asked once more at the end: a check can join late
        time.sleep(PAUSE_SECONDS)
    print("no result in time")
    return 2


if __name__ == "__main__":
    sys.exit(main())
