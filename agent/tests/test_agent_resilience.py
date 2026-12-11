import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import agent.agent as agent_module
from agent.agent import LLM_MAX_RETRIES, Agent, AgentError
from agent.config import ModelAPIType, ModelConfig
from agent.tools import WorkspaceTools


class ScriptedLLM:
    """Returns scripted messages or raises scripted exceptions, and records each request."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.requests: list[list[dict[str, Any]]] = []

    async def chat(self, model: Any, messages: list[dict[str, Any]], tools: Any) -> dict[str, Any]:
        self.requests.append(copy.deepcopy(messages))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _tool_message(name: str, arguments: str, call_id: str = "call-1") -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        ],
    }


def _finish_message() -> dict[str, Any]:
    return _tool_message("finish_task", json.dumps({"result": "done"}), "finish-1")


def _server_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://llama:8080/v1/chat/completions")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("Server error", request=request, response=response)


def _agent(tmp_path: Path, llm: ScriptedLLM) -> Agent:
    models = {
        "local": ModelConfig(
            api_type=ModelAPIType.OPENAI_COMPATIBLE,
            base_url="http://localhost/v1",
            api_key=None,
            model="test",
            max_tokens=128,
        )
    }
    return Agent(
        tools=WorkspaceTools(tmp_path),
        llm=llm,  # type: ignore[arg-type]
        models=models,
        max_steps=10,
    )


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_module, "LLM_RETRY_DELAY_SECONDS", 0.0)


async def test_malformed_tool_arguments_are_not_replayed_to_the_model(tmp_path: Path) -> None:
    truncated = '{"content":"abc'
    llm = ScriptedLLM([_tool_message("write_file", truncated), _finish_message()])

    result = await _agent(tmp_path, llm).run_task("task")

    assert result["result"] == "done"
    replayed = llm.requests[1]
    assistant = next(m for m in replayed if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["function"]["arguments"] == "{}"
    tool_result = json.loads(next(m for m in replayed if m["role"] == "tool")["content"])
    assert tool_result["ok"] is False
    assert "not valid JSON" in tool_result["error"]


async def test_transient_server_error_is_retried_within_the_attempt(tmp_path: Path) -> None:
    llm = ScriptedLLM([_server_error(500), _finish_message()])
    progress_messages: list[str] = []

    async def progress(message: str) -> None:
        progress_messages.append(message)

    result = await _agent(tmp_path, llm).run_task("task", progress)

    assert result["result"] == "done"
    assert result["steps"] == 1
    assert len(llm.requests) == 2
    assert any("retrying 1 of" in message for message in progress_messages)


async def test_transient_errors_stop_after_the_retry_limit(tmp_path: Path) -> None:
    llm = ScriptedLLM([_server_error(500)] * (LLM_MAX_RETRIES + 1))

    with pytest.raises(AgentError, match="HTTPStatusError"):
        await _agent(tmp_path, llm).run_task("task")

    assert len(llm.requests) == LLM_MAX_RETRIES + 1


async def test_client_errors_are_not_retried(tmp_path: Path) -> None:
    llm = ScriptedLLM([_server_error(400)])

    with pytest.raises(AgentError):
        await _agent(tmp_path, llm).run_task("task")

    assert len(llm.requests) == 1


def _tool_results(requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [json.loads(m["content"]) for m in requests if m["role"] == "tool"]


async def test_oversize_write_error_explains_one_shot_file_limit(
    tmp_path: Path,
) -> None:
    too_long = json.dumps({"path": "big.js", "content": "x" * 20_001})
    llm = ScriptedLLM(
        [
            _tool_message("write_file", too_long, "w1"),
            _finish_message(),
        ]
    )

    result = await _agent(tmp_path, llm).run_task("task")

    assert result["result"] == "done"
    first_error = _tool_results(llm.requests[1])[0]
    assert first_error["ok"] is False
    assert "logically complete files" in first_error["error"]
    assert "nothing was written" in first_error["error"]
    assert not (tmp_path / "big.js").exists()
