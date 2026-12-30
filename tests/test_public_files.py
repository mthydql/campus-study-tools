"""The release checks use fabricated, in-memory examples only."""

from pathlib import Path

import pytest

from tools.audit_public_export import MODEL_ASSETS, PROJECT, inspect_history, inspect_sources, inspect_text


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("email", "example" + chr(64) + "example.invalid"),
        ("personal_number", "7" * 11),
        ("private_key", "-----BEGIN " + "PRIVATE KEY-----"),
        ("access_token", "bearer " + "x" * 24),
        ("hidden_text", "example" + chr(8203)),
        ("local_directory", "Z" + ":/example/source"),
    ],
)
def test_indicators_are_reported_without_recording_the_value(label, value):
    assert inspect_text("sample", "safe\n" + value) == [f"{label} sample:2"]


def test_environment_example_has_no_credentials():
    assert inspect_text(".env.example", "CAMPUS_ACCESS_PASSWORD=") == []
    assert inspect_text(".env.example", "CAMPUS_ACCESS_PASSWORD=demo") == ["unexpected_config .env.example:1"]


def test_committer_and_author_are_both_checked(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    fields = [PROJECT, "", PROJECT, "", "Release", ""]

    def log_output(*args, **options):
        return "\0".join(fields).encode()

    monkeypatch.setattr("subprocess.check_output", log_output)
    assert inspect_history(tmp_path) == []
    for index in range(4):
        original = fields[index]
        fields[index] = "unapproved"
        assert inspect_history(tmp_path) == ["unexpected_identity"]
        fields[index] = original


def test_source_archives_do_not_need_git_metadata(tmp_path: Path):
    assert inspect_history(tmp_path) == ["missing_repository"]


def test_modified_approved_model_is_rejected(tmp_path):
    name = next(name for name in MODEL_ASSETS if name.endswith(".npz"))
    target = tmp_path / name
    target.parent.mkdir(parents=True)
    target.write_bytes(b"modified model")
    assert f"model_asset_mismatch {name}" in inspect_sources(tmp_path)


@pytest.mark.parametrize("suffix", [".onnx", ".npz", ".pt", ".pth", ".safetensors", ".json"])
def test_extra_model_assets_are_rejected(tmp_path, suffix):
    name = "unapproved" + suffix
    (tmp_path / name).write_bytes(b"unapproved")
    assert f"private_file {name}" in inspect_sources(tmp_path)


def test_missing_bundled_assets_are_reported(tmp_path):
    issues = inspect_sources(tmp_path)
    assert all(f"missing_model_asset {name}" in issues for name in MODEL_ASSETS)
