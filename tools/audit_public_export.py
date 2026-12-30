"""Check the public tree without printing any matched values."""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "Campus Study Tools Contributors"
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".ruff_cache", ".venv", "venv"}
VENDOR = {
    "campus_tools/static/vendor/vue.global.prod.js": "b50eeefe35d41636bb96c92b40f1df0b4fb7914e07b3c625b1ec15e9748767b9",
    "campus_tools/static/vendor/vue.LICENSE": "1bb85cc9b13b81ef41c81c51866172fc345e0503c86726a6755b796590b70175",
}
CHECKS = {
    "email": re.compile(r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}\b"),
    "private_key": re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    "nonlocal_address": re.compile(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b"),
    "personal_number": re.compile(r"(?<![\w.])\d{8,18}[Xx]?(?![\w.])"),
    "access_token": re.compile(r"(?i)\b(?:bearer\s+|gh[pousr]_|github_pat_|sk-)[A-Za-z0-9_-]{18,}"),
    "local_directory": re.compile(r"(?i)(?:\b[a-z]:[\\/](?![\\/])|/(?:home|Users)/[^/]+/)"),
    "hidden_text": re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"),
}
EXAMPLE_DEFAULTS = {
    "CAMPUS_DATA_DIR": "./data",
    "CAMPUS_EVALUATION_SUBMIT": "0",
    "CAMPUS_EVALUATION_AUTO": "0",
}


def inspect_text(path: str, source: str) -> list[str]:
    problems = []
    for number, line in enumerate(source.splitlines(), 1):
        for label, rule in CHECKS.items():
            if rule.search(line):
                problems.append(f"{label} {path}:{number}")
        if path == ".env.example" and line.strip() and not line.lstrip().startswith("#"):
            key, eq, value = line.partition("=")
            if not eq or not re.fullmatch(r"CAMPUS_[A-Z0-9_]+", key) or value != EXAMPLE_DEFAULTS.get(key, ""):
                problems.append(f"unexpected_config {path}:{number}")
    return problems


def inspect_sources(root: Path = ROOT) -> list[str]:
    problems = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        name = rel.as_posix()
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            problems.append(f"linked_path {name}")
            continue
        if path.is_dir():
            continue
        if (
            name != ".env.example"
            and path.name.lower().startswith(".env")
            or path.suffix.lower()
            in {
                ".db",
                ".sqlite",
                ".sqlite3",
                ".key",
                ".pem",
                ".p12",
                ".log",
                ".pyc",
                ".zip",
                ".json",
                ".csv",
                ".bak",
                ".bin",
                ".ckpt",
                ".onnx",
            }
            or any(part in {"data", "logs", "backups"} for part in rel.parts)
        ):
            problems.append(f"private_file {name}")
            continue
        data = path.read_bytes()
        if name in VENDOR:
            if hashlib.sha256(data).hexdigest() != VENDOR[name]:
                problems.append(f"vendor_mismatch {name}")
            continue
        try:
            text = data.decode("utf-8")
            if "\0" in text:
                problems.append(f"binary_file {name}")
                continue
        except UnicodeDecodeError:
            problems.append(f"binary_file {name}")
            continue
        problems.extend(inspect_text(name, text))
    for name in VENDOR:
        if not (root / name).is_file():
            problems.append(f"missing_vendor {name}")
    return problems


def inspect_history(root: Path = ROOT) -> list[str]:
    """Validate identities on every local reference, including unreachable reflog commits."""
    if not (root / ".git").exists():
        return ["missing_repository"]
    try:
        history = subprocess.check_output(
            [
                "git",
                "--no-replace-objects",
                "log",
                "--all",
                "--reflog",
                "-z",
                "--format=%an%x00%ae%x00%cn%x00%ce%x00%B",
            ],
            cwd=root,
            stderr=subprocess.DEVNULL,
        ).decode("utf-8")
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return ["history_unavailable"]
    fields = history.split("\0")
    if not history or len(fields) % 5 != 1 or fields[-1]:
        return ["unexpected_history"]
    problems = []
    for offset in range(0, len(fields) - 1, 5):
        author, mail, committer, contact, message = fields[offset : offset + 5]
        if author != PROJECT or committer != PROJECT or mail or contact:
            problems.append("unexpected_identity")
        problems.extend(inspect_text("commit", message))
    return problems


def run_checks() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", action="store_true", help="also verify the project-only Git identities")
    args = parser.parse_args()
    issues = inspect_sources()
    if args.history:
        issues.extend(inspect_history())
    for issue in issues:
        print(issue)
    print(f"Privacy checks completed with {len(issues)} findings.")
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(run_checks())
