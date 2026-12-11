import json
from pathlib import Path

import pytest

from agent.config import Settings


def write_catalog(path: Path, models: list[dict[str, object]]) -> None:
    path.write_text(
        json.dumps(
            {
                "assignments": {
                    "local": "local-model",
                    "basic": "remote-model",
                    "medium": "remote-model",
                    "advanced": "remote-model",
                },
                "models": models,
            }
        ),
        encoding="utf-8",
    )


def model(
    model_id: str,
    *,
    base_url: str = "http://localhost/v1",
    api_key: str = "",
    api_type: str = "openai-compatible",
    model_name: str = "test-model",
) -> dict[str, object]:
    return {
        "id": model_id,
        "name": model_id.title(),
        "api_type": api_type,
        "base_url": base_url,
        "api_key": api_key,
        "model": model_name,
        "max_tokens": 2048,
        "context_tokens": 32_768,
    }


def test_agent_max_steps_is_configurable_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_MAX_STEPS", "24")

    assert Settings.from_environment().max_steps == 24


def test_required_environment_values_cannot_be_missing_or_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_MAX_STEPS")
    with pytest.raises(ValueError, match="Required environment variable AGENT_MAX_STEPS"):
        Settings.from_environment()

    monkeypatch.setenv("AGENT_MAX_STEPS", "")
    with pytest.raises(ValueError, match="AGENT_MAX_STEPS must be an integer"):
        Settings.from_environment()


def test_model_catalog_path_does_not_fall_back_to_the_example_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODEL_CATALOG_PATH", str(tmp_path / "missing.json"))

    with pytest.raises(ValueError, match="Could not load model catalog"):
        Settings.from_environment()


def test_missing_model_environment_substitution_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path = tmp_path / "models.json"
    write_catalog(
        catalog_path,
        [
            model("local-model", base_url="${MISSING_MODEL_URL}"),
            model("remote-model"),
        ],
    )
    monkeypatch.setenv("MODEL_CATALOG_PATH", str(catalog_path))

    with pytest.raises(ValueError, match="Required environment variable MISSING_MODEL_URL"):
        Settings.from_environment()


def test_automatic_model_routing_is_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_ROUTING_MODE", "automatic")

    with pytest.raises(ValueError, match="MODEL_ROUTING_MODE"):
        Settings.from_environment()


def test_model_profiles_are_loaded_from_json_and_expand_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path = tmp_path / "models.json"
    write_catalog(
        catalog_path,
        [
            model(
                "local-model",
                base_url="${LOCAL_URL}",
                model_name="on-device",
            ),
            model(
                "remote-model",
                base_url="https://provider.test/v1",
                api_key="${PROVIDER_KEY}",
                api_type="anthropic",
                model_name="hosted-model",
            ),
        ],
    )
    monkeypatch.setenv("MODEL_CATALOG_PATH", str(catalog_path))
    monkeypatch.setenv("LOCAL_URL", "http://llama-host:8080/v1/")
    monkeypatch.setenv("PROVIDER_KEY", "test-secret")

    settings = Settings.from_environment()

    assert settings.models["local"].base_url == "http://llama-host:8080/v1"
    assert settings.models["local"].model == "on-device"
    assert settings.models["advanced"].api_key == "test-secret"
    assert settings.models["advanced"].api_type.value == "anthropic"
    assert settings.model_assignments == {
        "local": "local-model",
        "basic": "remote-model",
        "medium": "remote-model",
        "advanced": "remote-model",
    }


def test_openai_responses_model_api_type_is_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path = tmp_path / "models.json"
    write_catalog(
        catalog_path,
        [
            model("local-model"),
            model("remote-model", api_type="openai-responses"),
        ],
    )
    monkeypatch.setenv("MODEL_CATALOG_PATH", str(catalog_path))

    settings = Settings.from_environment()

    assert settings.models["advanced"].api_type.value == "openai-responses"


def test_model_catalog_loads_provider_reasoning_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path = tmp_path / "models.json"
    local = model("local-model")
    openai_reasoning = model(
        "remote-model",
        api_type="openai-responses",
    )
    openai_reasoning["reasoning_effort"] = "high"
    write_catalog(catalog_path, [local, openai_reasoning])
    monkeypatch.setenv("MODEL_CATALOG_PATH", str(catalog_path))

    settings = Settings.from_environment()

    assert settings.model_catalog["remote-model"].config.reasoning_effort == "high"


def test_selected_model_tier_is_configurable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MODEL_ROUTING_MODE", "medium")

    settings = Settings.from_environment()

    assert settings.routing_mode == "medium"


def test_rejects_unknown_model_api_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog_path = tmp_path / "models.json"
    write_catalog(
        catalog_path,
        [
            model("local-model", api_type="unknown"),
            model("remote-model"),
        ],
    )
    monkeypatch.setenv("MODEL_CATALOG_PATH", str(catalog_path))

    with pytest.raises(ValueError, match="api_type"):
        Settings.from_environment()


def test_context_tokens_come_from_catalog_environment_and_are_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path = tmp_path / "models.json"
    write_catalog(
        catalog_path,
        [
            {**model("local-model"), "context_tokens": "${LOCAL_CONTEXT}"},
            {**model("remote-model"), "context_tokens": 200_000},
        ],
    )
    monkeypatch.setenv("MODEL_CATALOG_PATH", str(catalog_path))
    monkeypatch.setenv("LOCAL_CONTEXT", "65536")

    settings = Settings.from_environment()
    assert settings.models["local"].context_tokens == 65_536
    assert settings.models["advanced"].context_tokens == 200_000

    monkeypatch.setenv("LOCAL_CONTEXT", "")
    with pytest.raises(ValueError, match="context_tokens must be a non-empty integer"):
        Settings.from_environment()

    monkeypatch.setenv("LOCAL_CONTEXT", "lots")
    with pytest.raises(ValueError, match="context_tokens must be an integer"):
        Settings.from_environment()

    write_catalog(
        catalog_path, [{**model("local-model"), "context_tokens": 100}, model("remote-model")]
    )
    with pytest.raises(ValueError, match="at least 4096"):
        Settings.from_environment()

    missing = model("local-model")
    del missing["context_tokens"]
    write_catalog(catalog_path, [missing, model("remote-model")])
    with pytest.raises(ValueError, match="requires context_tokens"):
        Settings.from_environment()


def test_runtime_limits_are_loaded_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings.from_environment()
    assert settings.max_steps == 64
    assert settings.command_timeout_seconds == 60
    assert settings.command_output_tail_bytes == 4_000
    assert settings.recent_turns == 2
    assert settings.max_consecutive_errors == 3

    monkeypatch.setenv("AGENT_COMMAND_OUTPUT_TAIL_BYTES", "1500")
    monkeypatch.setenv("AGENT_RECENT_TURNS", "4")
    monkeypatch.setenv("AGENT_MAX_CONSECUTIVE_ERRORS", "5")
    settings = Settings.from_environment()
    assert settings.command_output_tail_bytes == 1_500
    assert settings.recent_turns == 4
    assert settings.max_consecutive_errors == 5
    assert settings.max_steps == 64

    monkeypatch.setenv("AGENT_RECENT_TURNS", "0")
    with pytest.raises(ValueError, match="AGENT_RECENT_TURNS must be at least 1"):
        Settings.from_environment()
    monkeypatch.setenv("AGENT_RECENT_TURNS", "many")
    with pytest.raises(ValueError, match="must be an integer"):
        Settings.from_environment()


def test_api_key_is_required_and_must_be_long(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_API_KEY", "")
    with pytest.raises(ValueError, match="AGENT_API_KEY cannot be empty"):
        Settings.from_environment()

    monkeypatch.setenv("AGENT_API_KEY", "short-key")
    with pytest.raises(ValueError, match="at least 32 characters"):
        Settings.from_environment()

    monkeypatch.setenv("AGENT_API_KEY", "k" * 32)
    assert Settings.from_environment().api_key == "k" * 32
