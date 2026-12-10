"""Cross-module parity tests for secret and api_key_file resolution.

scan_namer.py and update_models.py both resolve provider API keys (the latter
stands alone as a PEP 723 script). This suite locks both implementations—and
the update-models shell wrapper—to the same resolution and validation contract.
"""

import json
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from conftest import MINIMAL_CONFIG

import scan_namer
import update_models

REPO_ROOT = Path(__file__).resolve().parent.parent


def _scan_namer_parse(path: str, env_name: str, any_name: bool) -> str | None:
    client = object.__new__(scan_namer.BaseLLMClient)
    return client._parse_secret_file(path, env_name, any_name=any_name)


def _scan_namer_get_key(config_factory, monkeypatch, tmp_path, provider_block):
    monkeypatch.setattr(scan_namer, "APP_DIR", str(tmp_path))
    cfg = json.loads(json.dumps(MINIMAL_CONFIG))
    cfg["llm"]["providers"]["anthropic"].update(provider_block)
    cm = config_factory(cfg)
    client = object.__new__(scan_namer.BaseLLMClient)
    client.config = cm
    client.provider = "anthropic"
    return client._get_api_key()


def _update_models_get_key(monkeypatch, tmp_path, provider_block):
    monkeypatch.setattr(update_models, "PROJECT_ROOT", str(tmp_path))
    captured = {}

    class Fake:
        def __init__(self, api_endpoint, api_key):
            captured["api_key"] = api_key

    block = {
        "api_endpoint": "https://api.anthropic.com/v1",
        "api_key_env": "ANTHROPIC_API_KEY",
        **provider_block,
    }
    with mock.patch.dict(update_models.PROVIDER_CLASSES, {"anthropic": Fake}):
        update_models.build_client("anthropic", block)
    return captured["api_key"]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('export MY_KEY="val-double"\n', "val-double"),
        ("export MY_KEY='val-single'\n", "val-single"),
        ('source MY_KEY="val-source"\n', "val-source"),
        ("MY_KEY=val-bare\n", "val-bare"),
        ("MY_KEY=base64==value\n", "base64==value"),
        ("export MY_KEY=\n", None),
        ('export MY_KEY=""\n', None),
        ("\n  \nraw-key-value\nsecond-line\n", "raw-key-value"),
        ("abc123==\n", "abc123=="),
        ("abc123=\n", "abc123="),
        ("   \n\n", None),
    ],
)
def test_app_dir_file_parsing_parity(tmp_path, monkeypatch, content, expected):
    monkeypatch.delenv("MY_KEY", raising=False)
    monkeypatch.setattr(scan_namer, "APP_DIR", str(tmp_path))
    (tmp_path / "MY_KEY").write_text(content)

    client = object.__new__(scan_namer.BaseLLMClient)
    sn_val = client._resolve_secret("MY_KEY")
    um_val = update_models.resolve_api_key("MY_KEY", project_root=str(tmp_path))

    assert sn_val == expected
    assert um_val == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('export MY_KEY="val-match"\n', "val-match"),
        ("export OTHER='val-other'\n", "val-other"),
        ("export OTHER=one\nexport MY_KEY=two\n", "two"),
        ("A=one\nB=two\n", None),
        ("abc123==\n", "abc123=="),
        ("abc123=\n", "abc123="),
        ("raw-secret\n", "raw-secret"),
        ("export MY_KEY=\n", None),
    ],
)
def test_api_key_file_parsing_parity(tmp_path, content, expected):
    key_file = tmp_path / "keyfile"
    key_file.write_text(content)

    sn_val = _scan_namer_parse(str(key_file), "MY_KEY", any_name=True)
    um_val = update_models.read_api_key_file(str(key_file), "MY_KEY")

    assert sn_val == expected
    assert um_val == expected


def test_precedence_env_beats_api_key_file_and_app_dir(
    config_factory, monkeypatch, tmp_path
):
    key_file = tmp_path / "ext_key"
    key_file.write_text("export ANTHROPIC_API_KEY=from-keyfile\n")
    (tmp_path / "ANTHROPIC_API_KEY").write_text("from-appdir\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")

    block = {"api_key_file": str(key_file)}
    assert (
        _scan_namer_get_key(config_factory, monkeypatch, tmp_path, block) == "from-env"
    )
    assert _update_models_get_key(monkeypatch, tmp_path, block) == "from-env"
    assert (
        update_models.resolve_api_key("ANTHROPIC_API_KEY", project_root=str(tmp_path))
        == "from-env"
    )


def test_precedence_api_key_file_beats_app_dir(config_factory, monkeypatch, tmp_path):
    key_file = tmp_path / "ext_key"
    key_file.write_text("from-keyfile\n")
    (tmp_path / "ANTHROPIC_API_KEY").write_text("from-appdir\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.delenv("ANTHROPIC_API_KEY")

    block = {"api_key_file": str(key_file)}
    assert _update_models_get_key(monkeypatch, tmp_path, block) == "from-keyfile"
    assert (
        _scan_namer_get_key(config_factory, monkeypatch, tmp_path, block)
        == "from-keyfile"
    )


def test_app_dir_raw_key_works_in_both(config_factory, monkeypatch, tmp_path):
    (tmp_path / "ANTHROPIC_API_KEY").write_text("raw-appdir-key\n")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    assert _scan_namer_get_key(config_factory, monkeypatch, tmp_path, {}) == (
        "raw-appdir-key"
    )
    assert _update_models_get_key(monkeypatch, tmp_path, {}) == "raw-appdir-key"


@pytest.mark.parametrize("bad", ["relative/KEY", "", "$UNSET_PARITY_VAR_XYZ/KEY"])
def test_invalid_api_key_file_rejected_even_when_env_set(
    config_factory, monkeypatch, tmp_path, bad
):
    monkeypatch.delenv("UNSET_PARITY_VAR_XYZ", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")

    with pytest.raises(SystemExit):
        _scan_namer_get_key(
            config_factory, monkeypatch, tmp_path, {"api_key_file": bad}
        )
    with pytest.raises(ValueError, match="api_key_file"):
        _update_models_get_key(monkeypatch, tmp_path, {"api_key_file": bad})


def test_update_models_wrapper_does_not_source_key_files(tmp_path):
    """The bash wrapper must not shell-source app-dir key files: raw keys are
    not valid shell syntax, and sourcing would overwrite env vars."""
    wrapper_copy = tmp_path / "update-models"
    wrapper_copy.write_text((REPO_ROOT / "update-models").read_text())
    wrapper_copy.chmod(0o755)

    # A raw key file (valid per README) would fail under `set -e` if sourced.
    (tmp_path / "ANTHROPIC_API_KEY").write_text("sk-ant-raw-key-not-shell\n")
    # Stub uv so the wrapper runs without invoking Python.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    fake_uv.write_text('#!/bin/sh\nprintf "%s" "$ANTHROPIC_API_KEY"\n')
    fake_uv.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "ANTHROPIC_API_KEY": "from-env",
    }
    res = subprocess.run(  # noqa: S603 - executes repo wrapper copy in tmp_path
        [str(wrapper_copy), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == "from-env"
