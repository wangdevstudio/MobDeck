"""Keep a single Xcode invocation alive across USB CLI calls, then remove its private files."""

from __future__ import annotations

import json
import plistlib
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def invocation(plan: Path, udid: str, environment: dict, bundle: Path):
    # Xcode resolves __TESTROOT__ relative to this file. Never mutate the shared template.
    spec = plistlib.loads(plan.read_bytes())
    spec["MobDeckUITests"].setdefault("EnvironmentVariables", {}).update(environment)
    with tempfile.NamedTemporaryFile(dir=plan.parent, suffix=".xctestrun") as fp:
        plistlib.dump(spec, fp)
        fp.flush()
        yield [
            "test-without-building",
            "-xctestrun",
            fp.name,
            "-destination",
            f"platform=iOS,id={udid}",
            "-parallel-testing-enabled",
            "NO",
            "-collect-test-diagnostics",
            "never",
            "-resultBundlePath",
            str(bundle),
            "-quiet",
        ]


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    # Config is piped by the CLI. Keep the random token out of argv and the installed project.
    config = json.load(sys.stdin)
    signal.signal(signal.SIGTERM, _terminate)
    try:
        with tempfile.TemporaryDirectory(prefix="mobdeck-session-") as temp:
            with invocation(
                Path(config["plan"]),
                config["udid"],
                config["environment"],
                Path(temp) / "session.xcresult",
            ) as args:
                return subprocess.run([config["executable"], *args], stdin=subprocess.DEVNULL).returncode
    finally:
        # The next CLI may already have replaced this session after a close.
        path = Path(config["state"])
        try:
            if json.loads(path.read_bytes()).get("token") == config["environment"]["MOBDECK_TOKEN"]:
                path.unlink(missing_ok=True)
        except (FileNotFoundError, ValueError):
            pass


if __name__ == "__main__":
    sys.exit(main())
