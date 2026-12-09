import json
from pathlib import Path

import pypdf
import pytest
from conftest import MINIMAL_CONFIG

import scan_namer


def test_env_override_wins_for_string(config, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "xai")
    assert config.get("llm.provider") == "xai"


def test_env_override_string_model(config, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "some-model")
    assert config.get("llm.model") == "some-model"


def test_int_conversion(config, monkeypatch):
    monkeypatch.setenv("LLM_MAX_TOKENS", "2500")
    value = config.get("llm.max_tokens")
    assert value == 2500
    assert isinstance(value, int)


def test_temperature_setting_is_ignored_with_warning(config_factory, caplog):
    cfg = json.loads(json.dumps(MINIMAL_CONFIG))
    cfg["llm"]["temperature"] = 0.3
    config_factory(cfg)
    assert "llm.temperature / LLM_TEMPERATURE is no longer used" in caplog.text


def test_temperature_env_is_ignored_with_warning(config_factory, monkeypatch, caplog):
    monkeypatch.setenv("LLM_TEMPERATURE", "0.7")
    config_factory(json.loads(json.dumps(MINIMAL_CONFIG)))
    assert "llm.temperature / LLM_TEMPERATURE is no longer used" in caplog.text


def test_no_temperature_setting_no_warning(config_factory, caplog):
    config_factory(json.loads(json.dumps(MINIMAL_CONFIG)))
    assert "LLM_TEMPERATURE" not in caplog.text


def test_invalid_int_falls_back_to_file_value(config, monkeypatch):
    monkeypatch.setenv("LLM_MAX_TOKENS", "not-a-number")
    # Conversion fails -> override returns None -> file value (1000) is used.
    assert config.get("llm.max_tokens") == 1000


def test_no_override_returns_file_value(config):
    assert config.get("llm.provider") == "openai"


@pytest.mark.parametrize("raw", ["true", "TRUE", "yes", "1", "on"])
def test_convert_bool_true_values(config, monkeypatch, raw):
    monkeypatch.setenv("OCR_ENABLE_EMBEDDING", raw)
    assert config.get("ocr.enable_embedding") is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off"])
def test_convert_bool_false_value(config, monkeypatch, raw):
    monkeypatch.setenv("OCR_ENABLE_EMBEDDING", raw)
    assert config.get("ocr.enable_embedding") is False


def test_env_override_types_match_config_example(monkeypatch):
    example_path = Path(__file__).resolve().parent.parent / "config.json.example"
    example = json.loads(example_path.read_text())
    cm = scan_namer.ConfigManager(str(example_path))

    sample_values = {int: "123", bool: "false", str: "custom-value"}
    for key_path, (
        env_var,
        declared_type,
    ) in scan_namer.ConfigManager.ENV_OVERRIDES.items():
        node = example
        for part in key_path.split("."):
            node = node[part]
        assert declared_type is type(node), (
            f"{key_path} declared as {declared_type.__name__}, "
            f"but config.json.example has {type(node).__name__}"
        )
        monkeypatch.setenv(env_var, sample_values[declared_type])
        got = cm.get(key_path)
        assert type(got) is type(node), (
            f"{key_path} ({env_var}) returned {got!r} ({type(got).__name__}), "
            f"expected {type(node).__name__}"
        )


def test_ocr_min_text_per_page_env_override_works_in_pdf_detection(
    config, monkeypatch, tmp_path
):
    monkeypatch.setenv("OCR_MIN_TEXT_PER_PAGE", "50")
    pdf_path = tmp_path / "blank.pdf"
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with open(pdf_path, "wb") as f:
        writer.write(f)

    proc = scan_namer.PDFProcessor(config)
    assert proc.detect_image_only_pdf(str(pdf_path)) is True
