"""Guard the interface shared by the checked-in Skill and the CLI."""

import re
from pathlib import Path

import yaml

from mobdeck.cli.parser import parse

SKILL = Path(__file__).resolve().parents[1] / "skills/mobdeck"


def test_metadata_and_skill_invocations():
    text = (SKILL / "SKILL.md").read_text()
    metadata = yaml.safe_load(text.split("---", 2)[1])
    ui = yaml.safe_load((SKILL / "agents/openai.yaml").read_text())["interface"]
    assert metadata["name"] == SKILL.name and metadata["description"]
    assert "$mobdeck" in ui["default_prompt"]
    examples = re.findall(r"`mobdeck ([^`]+--json)`", text)
    assert len(examples) >= 5
    import shlex

    for example in examples:
        args = shlex.split(
            example.replace("$device", "ios:SAMPLE")
            .replace("$file", "example.ipa")
            .replace("$app_id", "org.example.test")
        )
        assert parse(args).json is True
