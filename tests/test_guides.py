"""Every guide can be reached from the README, and no link in them is broken."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
README = ROOT / "README.md"


def published() -> set[Path]:
    """The Markdown files that are in the repository, or are about to be."""
    command = ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"]
    names = subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True).stdout.splitlines()
    return {ROOT / name for name in names if (ROOT / name).exists()}


def anchors(path: Path) -> set[str]:
    """The names GitHub gives to the headings of a file."""
    text = re.sub(r"^```.*?^```", "", path.read_text(), flags=re.M | re.S)
    headings = re.findall(r"^#+ (.+)$", text, re.M)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


def links(path: Path) -> list[tuple[Path, str]]:
    """The links of a file to other files here, with the heading they point at."""
    found = []
    for target in LINK.findall(path.read_text()):
        if "://" not in target:
            name, _, anchor = target.partition("#")
            found.append(((path.parent / name).resolve() if name else path, anchor))
    return found


def test_the_readme_links_to_every_guide():
    assert published() - {README} <= {target for target, _ in links(README)}


def test_every_guide_links_back_to_the_readme():
    for path in published() - {README}:
        assert README in {target for target, _ in links(path)}, path.name


def test_no_link_is_broken():
    for path in published():
        for target, anchor in links(path):
            assert target.exists(), f"{path.name} → {target}"
            assert not anchor or anchor in anchors(target), f"{path.name} → {target.name}#{anchor}"


def test_the_commands_of_the_server_are_written_down():
    for name in ("README.md", "deploy/README.md"):
        text = (ROOT / name).read_text()
        assert "deploy/password.sh\n" in text and "deploy/password.sh --otp-off\n" in text, name
        assert "sudo -u msgbridge-instance1 .venv/bin/python -m functions.funcs_backup\n" in text, name


def test_the_license_is_complete_and_linked():
    text = (ROOT / "LICENSE").read_text()
    assert text.startswith("Required Notice: Copyright") and "# PolyForm Noncommercial License 1.0.0" in text
    assert "## No Liability" in text and ROOT / "LICENSE" in {target for target, _ in links(README)}
