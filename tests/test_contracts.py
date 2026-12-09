"""Contract tests across providers, config template, CLI, and prompts."""

import itertools
import json
from pathlib import Path

import scan_namer
import update_models

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_example_config() -> dict:
    return json.loads((REPO_ROOT / "config.json.example").read_text())


def test_provider_registries_and_example_config_match():
    example = _load_example_config()
    example_providers = set(example["llm"]["providers"])
    scan_providers = set(scan_namer.LLMClientFactory.PROVIDER_CLIENT_NAMES)
    update_providers = set(update_models.PROVIDER_CLASSES)

    assert scan_providers == update_providers
    assert example_providers == scan_providers


def test_example_config_default_provider_and_models_are_valid():
    example = _load_example_config()
    llm = example["llm"]
    providers = llm["providers"]

    assert llm["provider"] in providers
    default_provider_models = providers[llm["provider"]]["available_models"]
    assert llm["model"] in default_provider_models

    for name, block in providers.items():
        models = block["available_models"]
        assert models, f"{name} has empty available_models in config.json.example"
        assert block["default_model"] in models, (
            f"{name}.default_model {block['default_model']!r} not in available_models"
        )
        strategies = block["pdf_strategy"]
        assert set(strategies) == set(models), (
            f"{name}.pdf_strategy keys do not match available_models"
        )
        for model, strat in strategies.items():
            assert strat in scan_namer.BaseLLMClient.PDF_STRATEGIES, (
                f"{name}.{model} has unknown pdf_strategy {strat!r}"
            )


def test_update_models_pdf_strategies_are_known_to_scan_namer():
    providers = (*update_models.PROVIDER_CLASSES, "unknown")
    for provider, pdf, vision in itertools.product(
        providers, (False, True), (False, True)
    ):
        strat = update_models.derive_pdf_strategy(provider, pdf, vision)
        assert strat in scan_namer.BaseLLMClient.PDF_STRATEGIES


def test_registered_provider_clients_implement_analyze_document():
    for provider, cls_name in scan_namer.LLMClientFactory.PROVIDER_CLIENT_NAMES.items():
        cls = getattr(scan_namer, cls_name)
        assert issubclass(cls, scan_namer.BaseLLMClient), provider
        assert cls.analyze_document is not scan_namer.BaseLLMClient.analyze_document


def test_cli_provider_help_lists_all_registered_providers():
    help_text = scan_namer.build_arg_parser().format_help()
    for provider in scan_namer.LLMClientFactory.PROVIDER_CLIENT_NAMES:
        assert provider in help_text


def test_prompts_json_has_document_naming_template():
    pm = scan_namer.PromptManager()
    prompt = pm.get_prompt("document_naming")
    assert isinstance(prompt.get("system_prompt"), str)
    assert prompt["system_prompt"].strip()
    assert isinstance(prompt.get("user_prompt"), str)
    assert prompt["user_prompt"].strip()
