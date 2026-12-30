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
MODEL_ASSETS = {
    "campus_tools/booking/captcha_models/assets/login/common_old.onnx": "b8f2ad9cbc1f2e3922a6cb9459e30824e7e2467f3fb4fd61420640e34ea0bf68",
    "campus_tools/booking/captcha_models/assets/login/charset_old.json": "342d871c34fd467420cd39b58a4624b505da53114e77a69b43b48b8a3ee1b24d",
    "campus_tools/booking/captcha_models/assets/login/ddddocr.LICENSE": "6517f9f8ea3088e78633d768cff8b3a6e1e977365d22a5854f8aadd52d6f2bb4",
    "campus_tools/booking/captcha_models/assets/single/baseline.npz": "dc8d03b0c10a0fcdf42d9d852ab37367c69e094d0d31aff5dad69fac14c4a1f2",
    "campus_tools/booking/captcha_models/assets/triple/click3.npz": "6ac24641e4dca4c38fa4d1b6914393e3a2f9620f5b00a838c5c12fb7abde9832",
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
    "CAMPUS_JW_ORIGIN": "http://jwstudent.lnu.edu.cn",
    "CAMPUS_JW_MD5_SALT": "{Urp602019}",
    "CAMPUS_JW_SM3_SALT": "{Urp602023}",
    "CAMPUS_SEAT_ORIGIN": "http://libseat.lnu.edu.cn",
    "CAMPUS_SEAT_HMAC_SECRET": "leos3cr3t",
    "CAMPUS_SEAT_AES_KEY": "server_date_time",
    "CAMPUS_SEAT_AES_IV": "client_date_time",
    "CAMPUS_EVALUATION_SUBMIT": "0",
    "CAMPUS_EVALUATION_AUTO": "0",
    "CAMPUS_SEAT_SUBMIT": "1",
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
        if name in MODEL_ASSETS:
            if hashlib.sha256(path.read_bytes()).hexdigest() != MODEL_ASSETS[name]:
                problems.append(f"model_asset_mismatch {name}")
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
                ".npz",
                ".pt",
                ".pth",
                ".safetensors",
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
    for name in MODEL_ASSETS:
        if not (root / name).is_file():
            problems.append(f"missing_model_asset {name}")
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
