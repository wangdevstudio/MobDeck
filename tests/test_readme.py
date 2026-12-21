"""Keep the public quick start usable from the files in a fresh checkout."""

import re
import shlex
from pathlib import Path

from mobdeck.cli.parser import parse

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def test_cli_examples_match_parser():
    commands = set()
    for block in re.findall(r"```bash\n(.*?)```", README, flags=re.S):
        for line in block.replace("\\\n", " ").splitlines():
            args = shlex.split(line, comments=True)
            if args and args[0] == "mobdeck" and args[1:] != ["--version"]:
                commands.add(parse(args[1:]).command)
    assert {"doctor", "devices", "install", "ipa", "apk", "hap"} <= commands


def test_local_links_resolve():
    headings = re.findall(r"^##+ (.+)$", README, flags=re.M)
    anchors = {"#" + title.lower().replace(" ", "-") for title in headings}
    for link in re.findall(r"\]\((?!https?://)([^)]+)\)", README):
        assert link in anchors or (ROOT / link).exists(), link
