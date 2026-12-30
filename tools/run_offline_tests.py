"""Run the offline Python and JavaScript tests with no local service configuration."""

import os
import subprocess
import sys
from pathlib import Path


def run_offline_suite() -> int:
    root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("CAMPUS_")}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    static = root / "campus_tools" / "static"
    steps = [
        [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", *sys.argv[1:]],
        *[["node", "--check", str(path)] for path in sorted(static.glob("*.js"))],
        ["node", "--test", "tests/workspace.test.cjs"],
        [sys.executable, "-B", "tools/audit_public_export.py"],
    ]
    for cmd in steps:
        try:
            result = subprocess.run(cmd, cwd=root, env=env, check=False)
        except FileNotFoundError:
            print(f"Required program missing: {cmd[0]}", file=sys.stderr)
            return 1
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(run_offline_suite())
