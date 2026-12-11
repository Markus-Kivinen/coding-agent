import json
from typing import Any, cast

import httpx
import pytest

from agent.config import ModelAPIType, ModelConfig
from agent.llm_client import LLMClient
from agent.tools import TOOL_DEFINITIONS


@pytest.mark.asyncio
async def test_anthropic_request_converts_tool_history_and_response() -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://anthropic.test/v1/messages")
        assert request.headers["x-api-key"] == "test-key"
        assert request.headers["anthropic-version"] == "2023-06-01"
        payload: Any = json.loads(request.content)
        assert payload["model"] == "provider-specific-model"
        assert payload["max_tokens"] == 2048
        assert payload["system"] == [
            {
                "type": "text",
                "text": "Coding agent instructions",
                "cache_control": {"type": "ephemeral"},
            }
        ]
        assert payload["cache_control"] == {"type": "ephemeral"}
        assert payload["thinking"] == {
            "type": "adaptive",
            "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        }
        assert request.headers["anthropic-beta"] == "thinking-binding-controls-2026-08-01"
        assert "output_config" not in payload
        assert payload["messages"] == [
            {"role": "user", "content": "Read a file."},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool-1",
                        "name": "read_file",
                        "input": {"path": "README.md"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool-1",
                        "content": '{"ok":true,"output":"hello"}',
                    }
                ],
            },
        ]
        assert payload["tools"] == [
            {
                "name": tool["function"]["name"],
                "description": tool["function"]["description"],
                "input_schema": tool["function"]["parameters"],
            }
            for tool in TOOL_DEFINITIONS
        ]
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": "I found the file."},
                    {
                        "type": "tool_use",
                        "id": "tool-2",
                        "name": "write_file",
                        "input": {"path": "out.txt", "content": "updated"},
                    },
                ]
            },
        )

    messages = [
        {"role": "system", "content": "Coding agent instructions"},
        {"role": "user", "content": "Read a file."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "tool-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"README.md"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "tool-1",
            "content": '{"ok":true,"output":"hello"}',
        },
    ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        llm = LLMClient(http_client=client)
        message = await llm.chat(
            ModelConfig(
                api_type=ModelAPIType.ANTHROPIC,
                base_url="https://anthropic.test/v1",
                api_key="test-key",
                model="provider-specific-model",
                max_tokens=2048,
            ),
            messages,
            TOOL_DEFINITIONS,
        )

    assert message == {
        "role": "assistant",
        "content": "I found the file.",
        "tool_calls": [
            {
                "id": "tool-2",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": '{"path": "out.txt", "content": "updated"}',
                },
            }
        ],
        "anthropic_content": [
            {"type": "text", "text": "I found the file."},
            {
                "type": "tool_use",
                "id": "tool-2",
                "name": "write_file",
                "input": {"path": "out.txt", "content": "updated"},
            },
        ],
    }


@pytest.mark.asyncio
async def test_anthropic_thinking_blocks_round_trip_with_effort_and_cache_usage() -> None:
    thinking = {"type": "thinking", "thinking": "", "signature": "sig-1"}
    tool_use = {"type": "tool_use", "id": "tool-1", "name": "read_file", "input": {"path": "a"}}
    payloads: list[Any] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "content": [thinking, tool_use],
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 900,
                    "cache_creation_input_tokens": 90,
                },
            },
        )

    config = ModelConfig(
        api_type=ModelAPIType.ANTHROPIC,
        base_url="https://anthropic.test/v1",
        api_key="test-key",
        model="claude-opus-5-5",
        max_tokens=2048,
        reasoning_effort="high",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        llm = LLMClient(http_client=client)
        first = await llm.chat(config, [{"role": "user", "content": "Go."}], TOOL_DEFINITIONS)
        history = [
            {"role": "user", "content": "Go."},
            first,
            {"role": "tool", "tool_call_id": "tool-1", "content": "ok"},
        ]
        await llm.chat(config, history, TOOL_DEFINITIONS)

    assert first["usage"] == {"input": 1000, "output": 5, "cached": 900}
    assert payloads[0]["output_config"] == {"effort": "high"}
    assert payloads[1]["messages"][1] == {"role": "assistant", "content": [thinking, tool_use]}


@pytest.mark.asyncio
async def test_openai_compatible_api_uses_configured_url_key_and_model() -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://models.test/v1/chat/completions")
        assert request.headers["authorization"] == "Bearer compatible-key"
        payload: Any = json.loads(request.content)
        assert payload["model"] == "claude-named-compatible-model"
        assert payload["max_tokens"] == 1000
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Compatible response"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        llm = LLMClient(http_client=client)
        message = await llm.chat(
            ModelConfig(
                api_type=ModelAPIType.OPENAI_COMPATIBLE,
                base_url="https://models.test/v1",
                api_key="compatible-key",
                model="claude-named-compatible-model",
                max_tokens=1000,
            ),
            [{"role": "user", "content": "Hi"}],
            TOOL_DEFINITIONS,
        )

    assert message == {
        "role": "assistant",
        "content": "Compatible response",
        "finish_reason": "stop",
    }


@pytest.mark.asyncio
async def test_openai_responses_api_converts_tool_history_and_normalizes_calls() -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://api.openai.test/v1/responses")
        payload: Any = json.loads(request.content)
        assert payload["model"] == "gpt-test"
        assert payload["max_output_tokens"] == 2048
        assert payload["tool_choice"] == "auto"
        assert payload["instructions"] == "Follow the project instructions."
        assert payload["input"] == [
            {"role": "user", "content": "Read a file."},
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "read_file",
                "arguments": '{"path":"README.md"}',
            },
            {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": "File contents",
            },
        ]
        assert payload["tools"] == [
            {
                "type": "function",
                "name": tool["function"]["name"],
                "description": tool["function"]["description"],
                "parameters": tool["function"]["parameters"],
                "strict": False,
            }
            for tool in TOOL_DEFINITIONS
        ]
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "I found it."}],
                    },
                    {
                        "type": "function_call",
                        "call_id": "call-2",
                        "name": "finish_task",
                        "arguments": '{"result":"Done."}',
                    },
                ]
            },
        )

    messages = [
        {"role": "system", "content": "Follow the project instructions."},
        {"role": "user", "content": "Read a file."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"README.md"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": "File contents",
        },
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        message = await LLMClient(http_client=client).chat(
            ModelConfig(
                api_type=ModelAPIType.OPENAI_RESPONSES,
                base_url="https://api.openai.test/v1",
                api_key="test-key",
                model="gpt-test",
                max_tokens=2048,
            ),
            messages,
            TOOL_DEFINITIONS,
        )

    assert message["role"] == "assistant"
    assert message["content"] == "I found it."
    assert message["finish_reason"] == "tool_calls"
    assert message["tool_calls"] == [
        {
            "id": "call-2",
            "type": "function",
            "function": {"name": "finish_task", "arguments": '{"result":"Done."}'},
        }
    ]


@pytest.mark.asyncio
async def test_openai_responses_sends_configured_reasoning_effort() -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        payload: Any = json.loads(request.content)
        assert payload["reasoning"] == {"effort": "high"}
        return httpx.Response(
            200,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "Answer"}],
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await LLMClient(http_client=client).chat(
            ModelConfig(
                api_type=ModelAPIType.OPENAI_RESPONSES,
                base_url="https://api.openai.test/v1",
                api_key="test-key",
                model="o3",
                max_tokens=2048,
                reasoning_effort="high",
            ),
            [{"role": "user", "content": "Think carefully."}],
            TOOL_DEFINITIONS,
        )


@pytest.mark.asyncio
async def test_llama_cpp_compatible_api_normalizes_tool_calls() -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("http://llama.test/v1/chat/completions")
        payload: Any = json.loads(request.content)
        assert payload["model"] == "Qwen3.6-35B-A3B"
        assert payload["tool_choice"] == "auto"
        assert payload["max_tokens"] == 2048
        assert payload["messages"] == [
            {"role": "user", "content": "Read a file."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tool-1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path":"README.md"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "tool-1",
                "content": '{"ok":true,"output":"hello"}',
            },
        ]
        assert payload["tools"] == TOOL_DEFINITIONS
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-2",
                                    "type": "function",
                                    "function": {
                                        "name": "write_file",
                                        "arguments": ('{"path":"out.txt","content":"updated"}'),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        )

    messages = [
        {"role": "user", "content": "Read a file."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "tool-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"README.md"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "tool-1",
            "content": '{"ok":true,"output":"hello"}',
        },
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        message = await LLMClient(http_client=client).chat(
            ModelConfig(
                api_type=ModelAPIType.OPENAI_COMPATIBLE,
                base_url="http://llama.test/v1",
                api_key=None,
                model="Qwen3.6-35B-A3B",
                max_tokens=2048,
            ),
            messages,
            TOOL_DEFINITIONS,
        )

    assert message["role"] == "assistant"
    assert message["content"] is None
    assert message["finish_reason"] == "tool_calls"
    tool_calls = cast(list[dict[str, Any]], message["tool_calls"])
    assert tool_calls[0]["id"] == "call-2"
    assert tool_calls[0]["function"]["name"] == "write_file"
    arguments = tool_calls[0]["function"]["arguments"]
    assert isinstance(arguments, str)
    assert json.loads(arguments) == {"path": "out.txt", "content": "updated"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_type", "base_url", "api_key", "response_body"),
    [
        (
            ModelAPIType.OPENAI_COMPATIBLE,
            "http://model.test/v1",
            None,
            {"choices": [{"message": {"role": "assistant", "content": "Done."}}]},
        ),
        (
            ModelAPIType.ANTHROPIC,
            "https://anthropic.test/v1",
            "test-key",
            {"content": [{"type": "text", "text": "Done."}]},
        ),
    ],
)
async def test_model_requests_have_no_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
    api_type: ModelAPIType,
    base_url: str,
    api_key: str | None,
    response_body: dict[str, Any],
) -> None:
    original_client = httpx.AsyncClient
    timeouts: list[httpx.Timeout] = []

    def make_client(*, timeout: httpx.Timeout) -> httpx.AsyncClient:
        timeouts.append(timeout)
        return original_client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response_body)),
            timeout=timeout,
        )

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    await LLMClient().chat(
        ModelConfig(
            api_type=api_type,
            base_url=base_url,
            api_key=api_key,
            model="test-model",
            max_tokens=32,
        ),
        [{"role": "user", "content": "Hi"}],
        TOOL_DEFINITIONS,
    )

    assert len(timeouts) == 1
    assert timeouts[0].read is None
    assert timeouts[0].connect == 30
    assert timeouts[0].write == 30
    assert timeouts[0].pool == 30


@pytest.mark.asyncio
async def test_anthropic_request_omits_an_empty_assistant_message() -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        payload: Any = json.loads(request.content)
        assert payload["messages"] == [
            {"role": "user", "content": "Do the task."},
            {"role": "user", "content": "Continue."},
        ]
        return httpx.Response(200, json={"content": [{"type": "text", "text": "Done."}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await LLMClient(http_client=client).chat(
            ModelConfig(
                api_type=ModelAPIType.ANTHROPIC,
                base_url="https://anthropic.test/v1",
                api_key="test-key",
                model="claude-test",
                max_tokens=2048,
            ),
            [
                {"role": "user", "content": "Do the task."},
                {"role": "assistant", "content": None, "tool_calls": []},
                {"role": "user", "content": "Continue."},
            ],
            TOOL_DEFINITIONS,
        )


@pytest.mark.asyncio
async def test_openai_compatible_rejects_a_response_that_is_not_an_object() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    ) as client:
        with pytest.raises(ValueError, match="non-empty choices array"):
            await LLMClient(http_client=client).chat(
                ModelConfig(
                    api_type=ModelAPIType.OPENAI_COMPATIBLE,
                    base_url="http://llama.test/v1",
                    api_key=None,
                    model="local",
                    max_tokens=32,
                ),
                [{"role": "user", "content": "Hi"}],
                TOOL_DEFINITIONS,
            )
