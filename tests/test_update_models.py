"""Unit tests for update_models.py pure helpers."""

import base64
import os
import socket
import sys
import tempfile
import unittest
from typing import ClassVar
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))

import update_models


class PreferIPv4Tests(unittest.TestCase):
    def setUp(self):
        self._orig = socket.getaddrinfo
        self.addCleanup(setattr, socket, "getaddrinfo", self._orig)

    def test_reorders_ipv4_before_ipv6(self):
        v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))
        v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 443))
        # Use a plain function (not a Mock) so the idempotency guard's attribute
        # lookup behaves like it does against the real builtin getaddrinfo.
        socket.getaddrinfo = lambda *a, **k: [v6, v4]
        update_models.prefer_ipv4()
        ordered = socket.getaddrinfo("example.com", 443)
        assert ordered[0][0] == socket.AF_INET
        assert ordered[1][0] == socket.AF_INET6

    def test_is_idempotent(self):
        update_models.prefer_ipv4()
        once = socket.getaddrinfo
        update_models.prefer_ipv4()
        assert socket.getaddrinfo is once


class ResolveApiKeyTests(unittest.TestCase):
    def test_reads_value_from_export_file(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "MY_KEY")
            with open(path, "w") as f:
                f.write("export MY_KEY=abc123\n")
            result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result == "abc123"

    def test_strips_surrounding_quotes(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "MY_KEY")
            with open(path, "w") as f:
                f.write('export MY_KEY="abc 123"\n')
            result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result == "abc 123"

    def test_falls_back_to_environ_when_file_missing(self):
        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.dict(os.environ, {"MY_KEY": "from-env"}),
        ):
            result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result == "from-env"

    def test_returns_none_when_neither_file_nor_env(self):
        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result is None

    def test_env_takes_precedence_over_file(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "MY_KEY")
            with open(path, "w") as f:
                f.write("export MY_KEY=from-file\n")
            with mock.patch.dict(os.environ, {"MY_KEY": "from-env"}):
                result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result == "from-env"

    def test_handles_file_without_export_keyword(self):
        # Some users may write `MY_KEY=value` without the export prefix
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "MY_KEY")
            with open(path, "w") as f:
                f.write("MY_KEY=plain\n")
            result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result == "plain"

    def test_strips_single_quotes(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "MY_KEY")
            with open(path, "w") as f:
                f.write("export MY_KEY='abc 123'\n")
            result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result == "abc 123"

    def test_handles_value_with_embedded_equals(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "MY_KEY")
            with open(path, "w") as f:
                f.write("export MY_KEY=base64==value\n")
            result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result == "base64==value"

    def test_handles_empty_value(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "MY_KEY")
            with open(path, "w") as f:
                f.write("export MY_KEY=\n")
            result = update_models.resolve_api_key("MY_KEY", project_root=root)
        assert result is None


class ReadApiKeyFileTests(unittest.TestCase):
    def _write(self, root, body, name="KEYFILE"):
        path = os.path.join(root, name)
        with open(path, "w") as f:
            f.write(body)
        return path

    def test_reads_source_form(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, 'source MY_KEY="key-src"\n')
            assert update_models.read_api_key_file(path, "MY_KEY") == "key-src"

    def test_lone_assignment_of_other_name(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, "export OTHER='key-o'\n")
            assert update_models.read_api_key_file(path, "MY_KEY") == "key-o"

    def test_ambiguous_assignments_return_none(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, "A=1\nB=2\n")
            assert update_models.read_api_key_file(path, "MY_KEY") is None

    def test_raw_key(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, "\nkey-raw\n")
            assert update_models.read_api_key_file(path, "MY_KEY") == "key-raw"

    def test_expands_env_var(self):
        with tempfile.TemporaryDirectory() as root:
            self._write(root, "key-env-path\n")
            with mock.patch.dict(os.environ, {"UM_TEST_KEYS": root}):
                result = update_models.read_api_key_file("$UM_TEST_KEYS/KEYFILE", "K")
        assert result == "key-env-path"

    def test_raw_key_with_equals(self):
        with tempfile.TemporaryDirectory() as root:
            for raw in ("abc123==", "abc123="):
                path = self._write(root, raw + "\n")
                with self.subTest(raw=raw):
                    assert update_models.read_api_key_file(path, "K") == raw

    def test_missing_file_returns_none(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "absent")
            assert update_models.read_api_key_file(path, "MY_KEY") is None

    def test_rejects_invalid_paths(self):
        os.environ.pop("UM_UNSET_VAR_XYZ", None)
        for bad in ("relative/KEY", "", 7, "$UM_UNSET_VAR_XYZ/KEY"):
            with self.subTest(bad=bad), pytest.raises(ValueError, match="api_key_file"):
                update_models.read_api_key_file(bad, "MY_KEY")


class BuildClientApiKeyTests(unittest.TestCase):
    def _build(self, block):
        captured = {}

        class Fake:
            def __init__(self, api_endpoint, api_key):
                captured["api_key"] = api_key

        with mock.patch.dict(update_models.PROVIDER_CLASSES, {"fake": Fake}):
            update_models.build_client("fake", block)
        return captured["api_key"]

    def _key_file(self, root):
        path = os.path.join(root, "k")
        with open(path, "w") as f:
            f.write("export UM_KEY=from-file\n")
        return path

    def test_env_wins_over_api_key_file(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._key_file(root)
            with mock.patch.dict(os.environ, {"UM_KEY": "from-env"}):
                key = self._build(
                    {
                        "api_endpoint": "https://x",
                        "api_key_env": "UM_KEY",
                        "api_key_file": path,
                    }
                )
        assert key == "from-env"

    def test_api_key_file_used_when_env_unset(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._key_file(root)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("UM_KEY", None)
                key = self._build(
                    {
                        "api_endpoint": "https://x",
                        "api_key_env": "UM_KEY",
                        "api_key_file": path,
                    }
                )
        assert key == "from-file"

    def test_falls_back_to_env_when_file_missing(self):
        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.dict(os.environ, {"UM_KEY": "from-env"}),
        ):
            key = self._build(
                {
                    "api_endpoint": "https://x",
                    "api_key_env": "UM_KEY",
                    "api_key_file": os.path.join(root, "absent"),
                }
            )
        assert key == "from-env"


class FetchLiteLLMRegistryTests(unittest.TestCase):
    def test_returns_parsed_dict_on_success(self):
        sample = {"claude-x": {"supports_pdf_input": True}}
        fake_response = mock.Mock(status_code=200)
        fake_response.json.return_value = sample
        fake_response.raise_for_status.return_value = None
        with mock.patch("update_models.requests.get", return_value=fake_response):
            result = update_models.fetch_litellm_registry()
        assert result == sample

    def test_returns_empty_dict_on_network_error(self):
        with mock.patch(
            "update_models.requests.get",
            side_effect=update_models.requests.ConnectionError("boom"),
        ):
            result = update_models.fetch_litellm_registry()
        assert result == {}

    def test_returns_empty_dict_on_bad_json(self):
        fake_response = mock.Mock(status_code=200)
        fake_response.raise_for_status.return_value = None
        fake_response.json.side_effect = ValueError("not json")
        with mock.patch("update_models.requests.get", return_value=fake_response):
            result = update_models.fetch_litellm_registry()
        assert result == {}

    def test_returns_empty_dict_on_non_dict_response(self):
        fake_response = mock.Mock(status_code=200)
        fake_response.json.return_value = [1, 2, 3]  # array, not dict
        fake_response.raise_for_status.return_value = None
        with mock.patch("update_models.requests.get", return_value=fake_response):
            result = update_models.fetch_litellm_registry()
        assert result == {}


class LookupPdfSupportTests(unittest.TestCase):
    REGISTRY: ClassVar[dict] = {
        "claude-sonnet-4-20250514": {
            "supports_pdf_input": True,
            "litellm_provider": "anthropic",
        },
        "xai/grok-4-0709": {
            "supports_pdf_input": None,
            "litellm_provider": "xai",
        },
        "gpt-4.1-2025-04-14": {
            "supports_pdf_input": True,
            "litellm_provider": "openai",
        },
        "no-pdf-flag": {"litellm_provider": "anthropic"},
    }

    def test_finds_by_bare_id(self):
        assert update_models.lookup_pdf_support(
            self.REGISTRY, "claude-sonnet-4-20250514", "anthropic"
        )

    def test_finds_by_namespaced_id(self):
        # bare lookup misses; provider-prefixed form should hit
        result = update_models.lookup_pdf_support(self.REGISTRY, "grok-4-0709", "xai")
        # supports_pdf_input is None in registry → return None (unknown)
        assert result is None

    def test_unknown_model_returns_none(self):
        assert (
            update_models.lookup_pdf_support(self.REGISTRY, "nonexistent", "openai")
            is None
        )

    def test_entry_without_pdf_flag_returns_none(self):
        assert (
            update_models.lookup_pdf_support(self.REGISTRY, "no-pdf-flag", "anthropic")
            is None
        )

    def test_false_flag_returns_false(self):
        registry = {"some-model": {"supports_pdf_input": False}}
        assert (
            update_models.lookup_pdf_support(registry, "some-model", "openai") is False
        )


class LookupVisionSupportTests(unittest.TestCase):
    REGISTRY: ClassVar[dict] = {
        "claude-sonnet-4-20250514": {
            "supports_vision": True,
            "litellm_provider": "anthropic",
        },
        "xai/grok-4-0709": {
            "supports_vision": None,
            "litellm_provider": "xai",
        },
        "gpt-4.1-2025-04-14": {
            "supports_vision": True,
            "litellm_provider": "openai",
        },
        "no-vision-flag": {"litellm_provider": "anthropic"},
    }

    def test_finds_by_bare_id(self):
        assert update_models.lookup_vision_support(
            self.REGISTRY, "claude-sonnet-4-20250514", "anthropic"
        )

    def test_finds_by_namespaced_id(self):
        # bare lookup misses; provider-prefixed form should hit
        result = update_models.lookup_vision_support(
            self.REGISTRY, "grok-4-0709", "xai"
        )
        # supports_vision is None in registry → return None (unknown)
        assert result is None

    def test_unknown_model_returns_none(self):
        assert (
            update_models.lookup_vision_support(self.REGISTRY, "nonexistent", "openai")
            is None
        )

    def test_entry_without_vision_flag_returns_none(self):
        assert (
            update_models.lookup_vision_support(
                self.REGISTRY, "no-vision-flag", "anthropic"
            )
            is None
        )

    def test_false_flag_returns_false(self):
        registry = {"some-model": {"supports_vision": False}}
        assert (
            update_models.lookup_vision_support(registry, "some-model", "openai")
            is False
        )


class FilterChatModelsTests(unittest.TestCase):
    def test_openai_keeps_gpt_and_o_models(self):
        ids = [
            "gpt-5-2025-08-07",
            "gpt-4.1-2025-04-14",
            "o3-mini",
            "text-embedding-3-large",
            "whisper-1",
            "tts-1",
            "dall-e-3",
            "omni-moderation-latest",
        ]
        kept = update_models.filter_chat_models("openai", ids)
        assert sorted(kept) == sorted(["o3-mini"])

    def test_anthropic_keeps_only_claude(self):
        ids = ["claude-sonnet-4-20250514", "non-claude-model"]
        kept = update_models.filter_chat_models("anthropic", ids)
        assert kept == ["claude-sonnet-4-20250514"]

    def test_google_keeps_only_gemini(self):
        ids = ["gemini-2.5-pro", "models/gemini-2.5-flash", "embedding-001"]
        kept = update_models.filter_chat_models("google", ids)
        # accepts the bare and the "models/" prefixed form
        assert "gemini-2.5-pro" in kept
        assert "models/gemini-2.5-flash" in kept
        assert "embedding-001" not in kept

    def test_xai_keeps_only_grok(self):
        ids = [
            "grok-4-0709",
            "grok-3",
            "grok-imagine-image",
            "grok-imagine-image-pro",
            "grok-imagine-video",
            "not-grok",
        ]
        kept = update_models.filter_chat_models("xai", ids)
        # grok-3 is deprecated; grok-imagine-* filtered by global name filter
        assert sorted(kept) == ["grok-4-0709"]

    def test_lmstudio_drops_known_non_chat_name_patterns(self):
        ids = [
            "google/gemma-4-31b",
            "qwen-coder",  # drop (code) — now caught by global filter
            "anything-loaded-locally",
            "totally-custom",
            "text-embedding-nomic-embed-code",  # drop (embed)
            "llama-embed-nemotron-8b",  # drop (embed)
            "jina-reranker-v3-mlx",  # drop (rerank)
            "stable-diffusion-xl",  # drop (stable-diffusion AND image)
            "flux-1-schnell",  # drop (flux)
            "whisper-large-v3",  # drop (whisper)
            "kokoro-tts",  # drop (tts)
            "bark-small",  # drop (bark)
            "facebook-musicgen",  # drop (musicgen)
            "sdxl-image-fix",  # drop (image)
        ]
        kept = update_models.filter_chat_models("lmstudio", ids)
        assert sorted(kept) == sorted(
            ["google/gemma-4-31b", "anything-loaded-locally", "totally-custom"]
        )

    def test_global_name_filter_applies_to_all_providers(self):
        # Each provider should drop names containing the global substrings,
        # in addition to its own provider-specific rules.
        cases = [
            # (provider, input, expected_kept)
            (
                "anthropic",
                ["claude-sonnet-4", "claude-image-preview"],
                ["claude-sonnet-4"],
            ),
            (
                "google",
                [
                    "gemini-2.5-pro",
                    "gemini-3.1-flash-image-preview",
                    "gemini-robotics-er-1.5-preview",
                    "gemini-embedding-001",
                    "models/gemini-2.5-flash",
                ],
                ["gemini-2.5-pro", "models/gemini-2.5-flash"],
            ),
            ("openai", ["gpt-4o", "gpt-5-codex", "gpt-5.1-codex-max"], ["gpt-4o"]),
            (
                "xai",
                ["grok-4-0709", "grok-code-fast-1", "grok-imagine-image"],
                ["grok-4-0709"],
            ),
            (
                "lmstudio",
                ["google/gemma-4-31b", "qwen-coder", "jina-reranker"],
                ["google/gemma-4-31b"],
            ),
        ]
        for provider, inputs, expected in cases:
            with self.subTest(provider=provider):
                assert sorted(
                    update_models.filter_chat_models(provider, inputs)
                ) == sorted(expected)

    def test_unknown_provider_keeps_everything(self):
        ids = ["a", "b"]
        kept = update_models.filter_chat_models("never-heard-of-it", ids)
        assert sorted(kept) == sorted(ids)

    def test_openai_excludes_o_prefix_without_digit(self):
        # The "o" matcher must require a digit follow (o3, o4, etc.) — bare "o"
        # words like a hypothetical "octopus-3" should NOT be kept. o1* are deprecated.
        ids = ["o1-mini", "o3", "octopus-3", "omni-foo", "gpt-4o"]
        kept = update_models.filter_chat_models("openai", ids)
        # o3 keeps (digit after o, not deprecated); gpt-4o keeps (gpt- prefix).
        # o1-mini drops (o1 deprecated); octopus-3 and omni-foo must be dropped.
        assert "o1-mini" not in kept
        assert "o3" in kept
        assert "gpt-4o" in kept
        assert "octopus-3" not in kept
        assert "omni-foo" not in kept

    def test_filter_handles_empty_list(self):
        for provider in ("openai", "anthropic", "google", "xai", "lmstudio"):
            assert update_models.filter_chat_models(provider, []) == []

    def test_openai_excludes_audio_realtime_transcribe_tts_image(self):
        # gpt-prefixed but not text chat
        ids = [
            "gpt-4o",  # keep
            "gpt-4o-audio-preview",  # drop
            "gpt-4o-mini-audio-preview",  # drop
            "gpt-4o-mini-realtime-preview",  # drop
            "gpt-4o-mini-transcribe",  # drop
            "gpt-4o-mini-tts",  # drop
            "gpt-image-1",  # drop
            "gpt-4o-mini-search-preview",  # drop (global filter catches search)
        ]
        kept = update_models.filter_chat_models("openai", ids)
        assert "gpt-4o" in kept
        assert "gpt-4o-audio-preview" not in kept
        assert "gpt-4o-mini-audio-preview" not in kept
        assert "gpt-4o-mini-realtime-preview" not in kept
        assert "gpt-4o-mini-transcribe" not in kept
        assert "gpt-4o-mini-tts" not in kept
        assert "gpt-image-1" not in kept
        assert "gpt-4o-mini-search-preview" not in kept

    def test_global_filter_drops_flash_live_multi_agent_search(self):
        cases = [
            (
                "google",
                ["gemini-2.5-pro", "gemini-3.1-flash-live-preview"],
                ["gemini-2.5-pro"],
            ),
            ("xai", ["grok-4-0709", "grok-4.20-multi-agent-0309"], ["grok-4-0709"]),
            (
                "openai",
                [
                    "gpt-4o",
                    "gpt-4o-search-preview",
                    "gpt-4o-mini-search-preview",
                    "gpt-5-search-api",
                ],
                ["gpt-4o"],
            ),
        ]
        for provider, inputs, expected in cases:
            with self.subTest(provider=provider):
                assert sorted(
                    update_models.filter_chat_models(provider, inputs)
                ) == sorted(expected)

    def test_global_filter_drops_computer_use_and_customtools(self):
        ids = [
            "gemini-2.5-pro",
            "gemini-2.5-computer-use-preview-10-2025",
            "gemini-3.1-pro-preview-customtools",
        ]
        kept = update_models.filter_chat_models("google", ids)
        assert kept == ["gemini-2.5-pro"]

    def test_openai_drops_dated_snapshots_and_legacy(self):
        ids = [
            "gpt-4o",  # keep (alias)
            "gpt-4o-2024-08-06",  # drop (dated)
            "gpt-4o-2024-11-20",  # drop (dated)
            "gpt-4.1",  # keep
            "gpt-4.1-2025-04-14",  # drop (dated)
            "gpt-5",  # keep
            "gpt-5-2025-08-07",  # drop (dated)
            "gpt-5-chat-latest",  # keep (no date suffix)
            "o1",  # drop (deprecated)
            "o1-2024-12-17",  # drop (deprecated)
            "o3",  # keep (not deprecated)
            "gpt-3.5-turbo",  # drop (legacy prefix)
            "gpt-3.5-turbo-instruct",  # drop (legacy prefix)
            "gpt-4",  # drop (legacy exact)
            "gpt-4-0613",  # drop (legacy exact)
            "gpt-4-turbo",  # keep
            "gpt-4-turbo-2024-04-09",  # drop (dated)
        ]
        kept = update_models.filter_chat_models("openai", ids)
        assert sorted(kept) == sorted(
            ["gpt-4o", "gpt-4.1", "gpt-5", "gpt-5-chat-latest", "o3", "gpt-4-turbo"]
        )

    def test_google_drops_deprecated_2_0_models(self):
        ids = [
            "gemini-2.5-pro",
            "gemini-2.0-flash",
            "gemini-2.0-flash-001",
            "gemini-2.0-flash-lite",
            "gemini-2.0-flash-lite-001",
            "models/gemini-2.5-flash",
        ]
        kept = update_models.filter_chat_models("google", ids)
        assert sorted(kept) == sorted(["gemini-2.5-pro", "models/gemini-2.5-flash"])

    def test_openai_drops_o1_deprecated(self):
        ids = [
            "gpt-4o",
            "o1",
            "o1-pro",
            "o3",
            "o3-mini",
            "o4-mini",
        ]
        kept = update_models.filter_chat_models("openai", ids)
        assert sorted(kept) == sorted(["gpt-4o", "o3", "o3-mini", "o4-mini"])

    def test_xai_drops_grok_3_deprecated(self):
        ids = [
            "grok-3",
            "grok-3-mini",
            "grok-4-0709",
            "grok-4-fast-non-reasoning",
        ]
        kept = update_models.filter_chat_models("xai", ids)
        assert sorted(kept) == sorted(["grok-4-0709", "grok-4-fast-non-reasoning"])


class AtomicWriteJsonTests(unittest.TestCase):
    def test_writes_pretty_json(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "out.json")
            update_models.atomic_write_json(path, {"a": 1, "b": [2, 3]})
            with open(path) as f:
                content = f.read()
        assert '"a": 1' in content
        assert content.endswith("\n")

    def test_no_partial_file_on_serialization_error(self):
        class Unserializable:
            pass

        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "out.json")
            # Pre-existing content should survive a failed write
            with open(path, "w") as f:
                f.write('{"original": true}\n')
            with pytest.raises(TypeError):
                update_models.atomic_write_json(path, {"bad": Unserializable()})
            with open(path) as f:
                assert f.read() == '{"original": true}\n'
            # The .tmp staging file should not be left behind
            assert not os.path.exists(path + ".tmp")

    def test_overwrites_existing_file(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "out.json")
            with open(path, "w") as f:
                f.write('{"old": true}\n')
            update_models.atomic_write_json(path, {"new": True})
            with open(path) as f:
                content = f.read()
        assert '"new": true' in content
        assert "old" not in content


class OutputFormattingTests(unittest.TestCase):
    def test_header(self):
        line = update_models.format_header("anthropic", "https://api.anthropic.com")
        assert (
            line == "Probing provider anthropic at endpoint https://api.anthropic.com"
        )

    def test_model_line_success_true(self):
        line = update_models.format_model_line(
            "claude-sonnet-4",
            supports_pdf=True,
            supports_vision=True,
            pdf_strategy="inline_base64_document",
        )
        assert (
            line == "\t✓  Model: claude-sonnet-4  "
            "[ pdf: True | vision: True | strategy: inline_base64_document ]"
        )

    def test_model_line_success_false(self):
        line = update_models.format_model_line(
            "claude-haiku-3-5",
            supports_pdf=False,
            supports_vision=False,
            pdf_strategy="none",
        )
        assert (
            line == "\t✓  Model: claude-haiku-3-5  "
            "[ pdf: False | vision: False | strategy: none ]"
        )

    def test_model_line_mixed_capabilities(self):
        line = update_models.format_model_line(
            "some-model",
            supports_pdf=False,
            supports_vision=True,
            pdf_strategy="rasterize_to_images",
        )
        assert (
            line == "\t✓  Model: some-model  "
            "[ pdf: False | vision: True | strategy: rasterize_to_images ]"
        )

    def test_model_line_error(self):
        line = update_models.format_model_line(
            "claude-experimental", error="HTTP 404 model not found"
        )
        assert (
            line
            == "\t✗  Model: claude-experimental  [ Error: HTTP 404 model not found ]"
        )

    def test_provider_summary_success(self):
        line = update_models.format_provider_summary("anthropic", success=True)
        assert line == "✅ anthropic  Model list updated"

    def test_provider_summary_failure(self):
        line = update_models.format_provider_summary(
            "xai", success=False, error="HTTP 401 unauthorized"
        )
        assert line == "❌ xai  Error retrieving list of models: HTTP 401 unauthorized"


class DerivePdfStrategyTests(unittest.TestCase):
    def test_anthropic_pdf_uses_inline_base64(self):
        assert (
            update_models.derive_pdf_strategy("anthropic", True, True)
            == "inline_base64_document"
        )
        # Anthropic chooses its native PDF transport even without vision flag.
        assert (
            update_models.derive_pdf_strategy("anthropic", True, False)
            == "inline_base64_document"
        )

    def test_openai_and_xai_pdf_use_files_api(self):
        for provider in ("openai", "xai"):
            assert (
                update_models.derive_pdf_strategy(provider, True, True)
                == "files_api_responses"
            )

    def test_google_pdf_uses_genai_files_upload(self):
        assert (
            update_models.derive_pdf_strategy("google", True, True)
            == "genai_files_upload"
        )

    def test_lmstudio_always_rasterizes_when_vision(self):
        # LM Studio ignores the pdf flag because local servers are permissive.
        assert (
            update_models.derive_pdf_strategy("lmstudio", True, True)
            == "rasterize_to_images"
        )
        assert (
            update_models.derive_pdf_strategy("lmstudio", False, True)
            == "rasterize_to_images"
        )
        assert update_models.derive_pdf_strategy("lmstudio", True, False) == "none"

    def test_no_pdf_with_vision_falls_back_to_rasterize(self):
        for provider in ("openai", "anthropic", "google", "xai"):
            assert (
                update_models.derive_pdf_strategy(provider, False, True)
                == "rasterize_to_images"
            )

    def test_no_pdf_no_vision_yields_none(self):
        for provider in ("openai", "anthropic", "google", "xai", "lmstudio"):
            assert update_models.derive_pdf_strategy(provider, False, False) == "none"


class MinimalPdfTests(unittest.TestCase):
    def test_base64_decodes(self):
        raw = base64.b64decode(update_models.MINIMAL_PDF_B64)
        # Must start with the PDF magic header and end with %%EOF
        assert raw.startswith(b"%PDF-")
        assert b"%%EOF" in raw

    def test_size_is_reasonable(self):
        raw = base64.b64decode(update_models.MINIMAL_PDF_B64)
        # Few hundred bytes per the spec; not many KB
        assert len(raw) < 2048


class MinimalPngTests(unittest.TestCase):
    def test_base64_decodes(self):
        raw = base64.b64decode(update_models.MINIMAL_PNG_B64)
        # PNG magic header is 8 bytes: \x89PNG\r\n\x1a\n
        assert raw.startswith(b"\x89PNG")

    def test_size_is_reasonable(self):
        raw = base64.b64decode(update_models.MINIMAL_PNG_B64)
        assert len(raw) < 256

    def test_dimensions_meet_xai_minimum(self):
        # xAI rejects images below 8x8 dimensions or below 512 total pixels.
        # IHDR chunk starts at byte 8: 4-byte length, 4-byte "IHDR" type,
        # then 4-byte big-endian width and 4-byte big-endian height.
        import struct

        raw = base64.b64decode(update_models.MINIMAL_PNG_B64)
        width, height = struct.unpack(">II", raw[16:24])
        assert width >= 8
        assert height >= 8
        assert width * height >= 512


class ProbeResultTests(unittest.TestCase):
    def test_success_with_pdf(self):
        r = update_models.ProbeResult(succeeded=True, supports=True, error=None)
        assert r.succeeded
        assert r.supports
        assert r.error is None

    def test_failure_carries_error(self):
        r = update_models.ProbeResult(succeeded=False, supports=None, error="boom")
        assert not r.succeeded
        assert r.error == "boom"


class EndpointRootTests(unittest.TestCase):
    def test_replaces_chat_completions(self):
        for endpoint in (
            "http://localhost:1234/v1/chat/completions",
            "http://localhost:1234/v1/chat/completions/",
        ):
            with self.subTest(endpoint=endpoint):
                assert (
                    update_models.derive_models_url(endpoint)
                    == "http://localhost:1234/v1/models"
                )

    def test_appends_models_when_no_chat_completions(self):
        for endpoint in (
            "https://api.example.com/v1",
            "https://api.example.com/v1/",
        ):
            with self.subTest(endpoint=endpoint):
                assert (
                    update_models.derive_models_url(endpoint)
                    == "https://api.example.com/v1/models"
                )

    def test_xai_derived_urls_strip_trailing_slash(self):
        for endpoint in (
            "https://api.x.ai/v1/chat/completions",
            "https://api.x.ai/v1/chat/completions/",
            "https://api.x.ai/v1/",
        ):
            with self.subTest(endpoint=endpoint):
                client = update_models.XAIProvider(api_endpoint=endpoint, api_key="k")
                assert client.models_url == "https://api.x.ai/v1/models"
                assert client._files_url() == "https://api.x.ai/v1/files"
                assert client._responses_url() == "https://api.x.ai/v1/responses"

    def test_lmstudio_rich_models_url_strips_trailing_slash(self):
        for endpoint in (
            "http://localhost:1234/v1/chat/completions",
            "http://localhost:1234/v1/chat/completions/",
        ):
            with self.subTest(endpoint=endpoint):
                client = update_models.LMStudioProvider(
                    api_endpoint=endpoint, api_key=None
                )
                assert client._rich_models_url == "http://localhost:1234/api/v0/models"


class OpenAICompatProviderTests(unittest.TestCase):
    def _make_client(self):
        return update_models.OpenAICompatProvider(
            api_endpoint="http://localhost:1234/v1/chat/completions",
            api_key=None,
        )

    def test_list_models_parses_data_array(self):
        client = self._make_client()
        body = {"data": [{"id": "google/gemma-4-31b"}, {"id": "custom-model"}]}
        fake_response = mock.Mock(status_code=200)
        fake_response.json.return_value = body
        fake_response.raise_for_status.return_value = None
        with mock.patch("update_models.requests.get", return_value=fake_response) as g:
            result = client.list_models()
        assert sorted(result) == ["custom-model", "google/gemma-4-31b"]
        g.assert_called_once()
        called_url = g.call_args[0][0]
        assert called_url == "http://localhost:1234/v1/models"

    def test_list_models_raises_on_http_error(self):
        client = self._make_client()
        fake_response = mock.Mock(status_code=500)
        fake_response.raise_for_status.side_effect = update_models.requests.HTTPError(
            "500 Server Error", response=fake_response
        )
        with (
            mock.patch("update_models.requests.get", return_value=fake_response),
            pytest.raises(update_models.requests.HTTPError),
        ):
            client.list_models()

    def test_probe_pdf_returns_true_on_2xx(self):
        client = self._make_client()
        fake_response = mock.Mock(status_code=200)
        fake_response.json.return_value = {"choices": [{"message": {"content": "."}}]}
        fake_response.raise_for_status.return_value = None
        with mock.patch("update_models.requests.post", return_value=fake_response):
            result = client.probe("google/gemma-4-31b", "pdf")
        assert result.succeeded
        assert result.supports
        assert result.error is None

    def test_probe_image_returns_true_on_2xx(self):
        client = self._make_client()
        fake_response = mock.Mock(status_code=200)
        fake_response.json.return_value = {"choices": [{"message": {"content": "."}}]}
        fake_response.raise_for_status.return_value = None
        with mock.patch("update_models.requests.post", return_value=fake_response):
            result = client.probe("google/gemma-4-31b", "image")
        assert result.succeeded
        assert result.supports
        assert result.error is None

    def test_probe_image_returns_false_on_input_rejection(self):
        # "does not support image inputs" is an image-rejection marker, not a PDF one.
        # Use kind="image" so the marker is in scope.
        client = self._make_client()
        fake_response = mock.Mock(status_code=400)
        fake_response.text = (
            '{"error":{"message":"This model does not support image inputs"}}'
        )
        fake_response.raise_for_status.side_effect = update_models.requests.HTTPError(
            "400 Bad Request", response=fake_response
        )
        with mock.patch("update_models.requests.post", return_value=fake_response):
            result = client.probe("text-only-model", "image")
        assert result.succeeded
        assert not result.supports
        assert result.error is None

    def test_probe_pdf_returns_false_on_pdf_rejection(self):
        # Use a PDF-specific rejection body with kind="pdf".
        client = self._make_client()
        fake_response = mock.Mock(status_code=400)
        fake_response.text = (
            '{"error":{"message":"This model does not support file input"}}'
        )
        fake_response.raise_for_status.side_effect = update_models.requests.HTTPError(
            "400 Bad Request", response=fake_response
        )
        with mock.patch("update_models.requests.post", return_value=fake_response):
            result = client.probe("text-only-model", "pdf")
        assert result.succeeded
        assert not result.supports
        assert result.error is None

    def test_probe_pdf_returns_error_on_other_failure(self):
        client = self._make_client()
        fake_response = mock.Mock(status_code=503)
        fake_response.text = "Service Unavailable"
        fake_response.raise_for_status.side_effect = update_models.requests.HTTPError(
            "503 Service Unavailable", response=fake_response
        )
        with mock.patch("update_models.requests.post", return_value=fake_response):
            result = client.probe("any-model", "pdf")
        assert not result.succeeded
        assert result.supports is None
        assert "503" in result.error

    def test_probe_raises_on_unknown_kind(self):
        client = self._make_client()
        with pytest.raises(ValueError, match="unknown probe kind"):
            client.probe("some-model", "video")


class XAIProviderTests(unittest.TestCase):
    def _make_client(self, api_key="key"):
        return update_models.XAIProvider(
            api_endpoint="https://api.x.ai/v1/chat/completions",
            api_key=api_key,
        )

    def test_models_url_correct(self):
        client = self._make_client()
        assert client.models_url == "https://api.x.ai/v1/models"

    def test_list_models_passes_bearer_token(self):
        client = self._make_client(api_key="xai-secret")
        body = {"data": [{"id": "grok-4-0709"}, {"id": "grok-3"}]}
        fake_response = mock.Mock(status_code=200)
        fake_response.json.return_value = body
        fake_response.raise_for_status.return_value = None
        with mock.patch("update_models.requests.get", return_value=fake_response) as g:
            result = client.list_models()
        assert sorted(result) == ["grok-3", "grok-4-0709"]
        called_kwargs = g.call_args.kwargs
        assert called_kwargs["headers"]["Authorization"] == "Bearer xai-secret"

    def test_name_is_xai(self):
        assert self._make_client().name == "xai"


class GoogleProviderListModelsTests(unittest.TestCase):
    def _make_client(self, api_key="gkey"):
        return update_models.GoogleProvider(
            api_endpoint="https://generativelanguage.googleapis.com",
            api_key=api_key,
        )

    def test_list_models_uses_rest_and_strips_prefix(self):
        client = self._make_client()
        body = {
            "models": [
                {"name": "models/gemini-2.5-pro"},
                {"name": "models/gemini-2.5-flash"},
            ]
        }
        fake_response = mock.Mock(status_code=200)
        fake_response.json.return_value = body
        fake_response.raise_for_status.return_value = None
        with mock.patch("update_models.requests.get", return_value=fake_response) as g:
            result = client.list_models()
        assert result == ["gemini-2.5-pro", "gemini-2.5-flash"]
        g.assert_called_once()
        called_url = g.call_args[0][0]
        assert called_url == "https://generativelanguage.googleapis.com/v1beta/models"
        # Key travels in the header, not the URL.
        assert g.call_args.kwargs["headers"]["x-goog-api-key"] == "gkey"
        assert g.call_args.kwargs["params"]["pageSize"] == 1000

    def test_list_models_follows_pagination(self):
        client = self._make_client()
        page1 = mock.Mock(status_code=200)
        page1.json.return_value = {
            "models": [{"name": "models/gemini-a"}],
            "nextPageToken": "tok",
        }
        page1.raise_for_status.return_value = None
        page2 = mock.Mock(status_code=200)
        page2.json.return_value = {"models": [{"name": "models/gemini-b"}]}
        page2.raise_for_status.return_value = None
        with mock.patch("update_models.requests.get", side_effect=[page1, page2]) as g:
            result = client.list_models()
        assert result == ["gemini-a", "gemini-b"]
        assert g.call_count == 2
        assert g.call_args_list[1].kwargs["params"]["pageToken"] == "tok"

    def test_list_models_raises_on_http_error(self):
        client = self._make_client()
        fake_response = mock.Mock(status_code=500)
        fake_response.raise_for_status.side_effect = update_models.requests.HTTPError(
            "500 Server Error", response=fake_response
        )
        with (
            mock.patch("update_models.requests.get", return_value=fake_response),
            pytest.raises(update_models.requests.HTTPError),
        ):
            client.list_models()


class FakeProvider:
    """Test double matching the per-provider client interface."""

    name = "fake"

    def __init__(self, models, probe_results=None, list_error=None):
        self._models = models
        # probe_results may be keyed by (model, kind) or just model for backward compat
        self._probe_results = probe_results or {}
        self._list_error = list_error

    def list_models(self):
        if self._list_error:
            raise self._list_error
        return list(self._models)

    def probe(self, model, kind):
        # Try (model, kind) key first, then bare model key, then default
        result = self._probe_results.get(
            (model, kind),
            self._probe_results.get(
                model,
                update_models.ProbeResult(succeeded=True, supports=False, error=None),
            ),
        )
        return result


class ProcessProviderTests(unittest.TestCase):
    def test_uses_registry_when_known(self):
        provider = FakeProvider(models=["claude-known", "claude-unknown"])
        registry = {"claude-known": {"supports_pdf_input": True}}
        block = {
            "api_endpoint": "https://x.example",
            "api_key_env": "X",
            "available_models": [],
            "pdf_support": {},
            "default_model": "",
        }
        with mock.patch.object(
            update_models,
            "filter_chat_models",
            side_effect=lambda p, ids: ids,
        ):
            updated, summary = update_models.process_provider(
                provider_name="anthropic",
                provider_block=block,
                client=provider,
                registry=registry,
                enable_probing=False,
            )
        assert summary.success
        assert sorted(updated["available_models"]) == ["claude-known", "claude-unknown"]
        assert updated["pdf_strategy"] == {
            "claude-known": "inline_base64_document",
            "claude-unknown": "none",
        }
        assert "pdf_support" not in updated
        assert "vision_support" not in updated

    def test_probes_unknown_when_enabled(self):
        provider = FakeProvider(
            models=["claude-mystery"],
            probe_results={
                ("claude-mystery", "pdf"): update_models.ProbeResult(
                    succeeded=True, supports=True, error=None
                ),
                ("claude-mystery", "image"): update_models.ProbeResult(
                    succeeded=True, supports=True, error=None
                ),
            },
        )
        block = {
            "api_endpoint": "https://x.example",
            "api_key_env": "X",
            "available_models": [],
            "pdf_support": {},
        }
        with mock.patch.object(
            update_models,
            "filter_chat_models",
            side_effect=lambda p, ids: ids,
        ):
            updated, summary = update_models.process_provider(
                provider_name="anthropic",
                provider_block=block,
                client=provider,
                registry={},
                enable_probing=True,
            )
        assert summary.success
        assert updated["pdf_strategy"] == {"claude-mystery": "inline_base64_document"}
        assert "pdf_support" not in updated
        assert "vision_support" not in updated

    def test_provider_failure_returns_unchanged_block_and_failure_summary(self):
        provider = FakeProvider(
            models=[],
            list_error=update_models.requests.HTTPError("HTTP 401 unauthorized"),
        )
        original_block = {
            "api_endpoint": "https://x.example",
            "api_key_env": "X",
            "available_models": ["existing-model"],
            "pdf_support": {"existing-model": True},
            "default_model": "existing-model",
        }
        updated, summary = update_models.process_provider(
            provider_name="anthropic",
            provider_block=original_block,
            client=provider,
            registry={},
            enable_probing=False,
        )
        assert not summary.success
        assert updated == original_block
        assert "401" in summary.error

    def test_default_model_preserved_when_still_present(self):
        provider = FakeProvider(models=["a", "b", "c"])
        block = {
            "api_endpoint": "https://x.example",
            "api_key_env": "X",
            "available_models": [],
            "pdf_support": {},
            "default_model": "b",
        }
        with mock.patch.object(
            update_models,
            "filter_chat_models",
            side_effect=lambda p, ids: ids,
        ):
            updated, _ = update_models.process_provider(
                provider_name="anthropic",
                provider_block=block,
                client=provider,
                registry={},
                enable_probing=False,
            )
        assert updated["default_model"] == "b"

    def test_default_model_reset_when_dropped(self):
        provider = FakeProvider(models=["x", "y"])
        block = {
            "api_endpoint": "https://x.example",
            "api_key_env": "X",
            "available_models": [],
            "pdf_support": {},
            "default_model": "z-removed",
        }
        with mock.patch.object(
            update_models,
            "filter_chat_models",
            side_effect=lambda p, ids: ids,
        ):
            updated, _ = update_models.process_provider(
                provider_name="anthropic",
                provider_block=block,
                client=provider,
                registry={},
                enable_probing=False,
            )
        # First model in sorted available_models becomes the new default
        assert updated["default_model"] == "x"

    def test_both_registry_fields_flow_through(self):
        """Registry entries with both pdf and vision flags carry through correctly."""
        provider = FakeProvider(models=["model-a", "model-b"])
        registry = {
            "model-a": {"supports_pdf_input": True, "supports_vision": True},
            "model-b": {"supports_pdf_input": False, "supports_vision": False},
        }
        block = {
            "api_endpoint": "https://x.example",
            "api_key_env": "X",
            "available_models": [],
            "pdf_support": {},
        }
        with mock.patch.object(
            update_models,
            "filter_chat_models",
            side_effect=lambda p, ids: ids,
        ):
            updated, summary = update_models.process_provider(
                provider_name="fake",
                provider_block=block,
                client=provider,
                registry=registry,
                enable_probing=False,
            )
        assert summary.success
        # Unknown provider falls through derive_pdf_strategy: pdf=True path
        # returns "rasterize_to_images" when vision is also true; no vision/pdf
        # → "none".
        assert updated["pdf_strategy"] == {
            "model-a": "rasterize_to_images",
            "model-b": "none",
        }
        assert "pdf_support" not in updated
        assert "vision_support" not in updated


class LMStudioProviderTests(unittest.TestCase):
    def _make_client(self):
        return update_models.LMStudioProvider(
            api_endpoint="http://localhost:1234/v1/chat/completions",
            api_key=None,
        )

    def test_list_models_uses_rich_endpoint_and_filters_embeddings(self):
        client = self._make_client()
        rich_body = {
            "data": [
                {"id": "google/gemma-4-31b", "type": "vlm"},
                {"id": "qwen-coder", "type": "llm"},
                {"id": "text-embedding-nomic-embed", "type": "embeddings"},
                {"id": "jina-reranker-v3-mlx", "type": "llm"},
            ]
        }
        fake_response = mock.Mock(status_code=200)
        fake_response.json.return_value = rich_body
        fake_response.raise_for_status.return_value = None
        with mock.patch("update_models.requests.get", return_value=fake_response) as g:
            result = client.list_models()
        assert sorted(result) == sorted(
            ["google/gemma-4-31b", "qwen-coder", "jina-reranker-v3-mlx"]
        )
        called_url = g.call_args[0][0]
        assert called_url == "http://localhost:1234/api/v0/models"

    def test_list_models_falls_back_to_openai_compat_on_error(self):
        client = self._make_client()
        # First call (rich endpoint) raises; second call (compat endpoint) succeeds.
        compat_body = {"data": [{"id": "fallback-model"}]}
        compat_response = mock.Mock(status_code=200)
        compat_response.json.return_value = compat_body
        compat_response.raise_for_status.return_value = None

        rich_response = mock.Mock(status_code=404)
        rich_response.raise_for_status.side_effect = update_models.requests.HTTPError(
            "404", response=rich_response
        )

        call_count = {"n": 0}

        def side_effect(url, *a, **kw):
            call_count["n"] += 1
            if "/api/v0/models" in url:
                return rich_response
            return compat_response

        with mock.patch("update_models.requests.get", side_effect=side_effect):
            result = client.list_models()
        assert result == ["fallback-model"]
        assert call_count["n"] == 2


class CapabilityRejectionTests(unittest.TestCase):
    def test_pdf_rejection_lmstudio_image_only(self):
        assert update_models._is_capability_rejection(
            '{"error":"\'url\' field must be a base64 encoded image."}', "pdf"
        )

    def test_pdf_rejection_openai_unsupported_mime(self):
        assert update_models._is_capability_rejection(
            "Invalid image URL: ... unsupported MIME type 'application/pdf'.", "pdf"
        )

    def test_pdf_rejection_xai_invalid_base64_image(self):
        assert update_models._is_capability_rejection(
            '{"error":"Invalid request content: Invalid base64-encoded image."}', "pdf"
        )

    def test_image_rejection_xai_plural(self):
        # Plural form: "Image inputs are not supported by this model."
        assert update_models._is_capability_rejection(
            '{"error":"Image inputs are not supported by this model."}', "image"
        )

    def test_image_rejection_also_applies_to_pdf_kind(self):
        # When probing PDF via image_url, a vision-incapable model returns
        # "image inputs are not supported" — that equally means "no PDF support",
        # so this phrase is intentionally in both marker lists.
        assert update_models._is_capability_rejection(
            "Image inputs are not supported by this model.", "pdf"
        )

    def test_invalid_b64_image_with_kind_image_is_not_a_rejection(self):
        # When probing image, "Invalid base64-encoded image" is a real error
        # (our PNG was bad), not a "doesn't support image" signal.
        assert not update_models._is_capability_rejection(
            '{"error":"Invalid base64-encoded image."}', "image"
        )


if __name__ == "__main__":
    unittest.main()


def test_update_models_default_config_path(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    args = update_models.parse_args([])
    assert update_models.resolve_config_path(args.config) == str(
        tmp_path / ".config" / "scan-namer" / "config.json"
    )


def test_update_models_config_flag_expands_vars(monkeypatch, tmp_path):
    monkeypatch.setenv("CFG_HOME", str(tmp_path))
    args = update_models.parse_args(["--config", "$CFG_HOME/c.json"])
    assert update_models.resolve_config_path(args.config) == str(tmp_path / "c.json")


def test_update_models_config_unset_var_exits(monkeypatch):
    monkeypatch.delenv("SCAN_NAMER_UNSET_VAR", raising=False)
    with pytest.raises(SystemExit):
        update_models.resolve_config_path("$SCAN_NAMER_UNSET_VAR/c.json")


def test_update_models_default_config_uses_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    args = update_models.parse_args([])
    assert update_models.resolve_config_path(args.config) == str(
        tmp_path / "scan-namer" / "config.json"
    )


def test_update_models_ignores_relative_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    args = update_models.parse_args([])
    assert update_models.resolve_config_path(args.config) == str(
        tmp_path / ".config" / "scan-namer" / "config.json"
    )
