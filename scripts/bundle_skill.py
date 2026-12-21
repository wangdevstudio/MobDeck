"""Package the canonical project Skill alongside Python release artifacts."""

import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parents[1]
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
bundle = root / "dist" / f"mobdeck-skill-{version}.zip"
bundle.parent.mkdir(exist_ok=True)
with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as archive:
    archive.write(root / "LICENSE", "mobdeck/LICENSE")
    for item in ("SKILL.md", "agents/openai.yaml"):
        archive.write(root / "skills/mobdeck" / item, f"mobdeck/{item}")
print(bundle.name)
