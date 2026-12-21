.PHONY: setup check dist
setup:
	uv sync --locked --no-editable --reinstall-package mobdeck

check:
	.venv/bin/ruff check src tests
	.venv/bin/ruff format --check src tests
	.venv/bin/python -m pytest -q
	PYTHONPATH=src .venv/bin/python -m mobdeck --version

dist:
	uv build
	.venv/bin/python scripts/bundle_skill.py
