from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def required_agent_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    values = {
        "AGENT_HOST": "0.0.0.0",
        "AGENT_PORT": "8000",
        "AGENT_API_KEY": "test-key-0123456789abcdefghijklmnopqrstuvwxyz",
        "AGENT_WORKSPACE": str(tmp_path / "workspace"),
        "MODEL_ROUTING_MODE": "local",
        "MODEL_CATALOG_PATH": str(project_root / "models.example.json"),
        "LOCAL_MODEL_BASE_URL": "http://127.0.0.1:8080/v1",
        "LLAMA_MODEL_NAME": "Qwen3.6-35B-A3B",
        "LLAMA_CONTEXT_LENGTH": "65536",
        "OPENAI_API_KEY": "",
        "ANTHROPIC_API_KEY": "",
        "DEEPSEEK_API_KEY": "",
        "MOONSHOT_API_KEY": "",
        "AGENT_RECENT_TURNS": "2",
        "AGENT_MAX_STEPS": "64",
        "AGENT_MAX_CONSECUTIVE_ERRORS": "3",
        "AGENT_COMMAND_TIMEOUT_SECONDS": "60",
        "AGENT_COMMAND_OUTPUT_TAIL_BYTES": "4000",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
