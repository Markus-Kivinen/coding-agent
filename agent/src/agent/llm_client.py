"""Adapters for Anthropic and OpenAI-compatible model APIs, including llama.cpp."""

import json
from typing import Any, cast

import httpx

from agent.config import ModelAPIType, ModelConfig

LLM_REQUEST_TIMEOUT = httpx.Timeout(connect=30, read=None, write=30, pool=30)
# The ephemeral prompt cache lasts 5 minutes. This is enough because agent steps follow each
# other within seconds.
ANTHROPIC_CACHE_CONTROL = {"type": "ephemeral"}
# This beta lets the API drop thinking blocks that history compaction made invalid. Without
# it, the request fails.
ANTHROPIC_THINKING_BETA = "thinking-binding-controls-2026-08-01"
# The assistant message key that holds the raw content blocks of an Anthropic response,
# thinking blocks included. The next request sends these blocks back unchanged.
ANTHROPIC_CONTENT_KEY = "anthropic_content"


class LLMClient:
    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.http_client = http_client

    async def chat(
        self,
        model: ModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if model.api_type == ModelAPIType.ANTHROPIC:
            return await self._anthropic_chat(model, messages, tools)
        if model.api_type == ModelAPIType.OPENAI_RESPONSES:
            return await self._openai_responses(model, messages, tools)
        return await self._openai_compatible_chat(model, messages, tools)

    async def _post(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> Any:
        """Sends a POST request and returns the decoded JSON body.

        Raises httpx.HTTPStatusError for an error status.
        """
        if self.http_client is not None:
            response = await self.http_client.post(url, json=payload, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=LLM_REQUEST_TIMEOUT) as client:
                response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        return response.json()

    async def _openai_responses(
        self,
        model_config: ModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        instructions, input_items = _to_responses_input(messages)
        payload: dict[str, Any] = {
            "model": model_config.model,
            "input": input_items,
            "tools": [_to_responses_tool(tool) for tool in tools],
            "tool_choice": "auto",
            "max_output_tokens": model_config.max_tokens,
        }
        if instructions:
            payload["instructions"] = instructions
        if model_config.reasoning_effort:
            payload["reasoning"] = {"effort": model_config.reasoning_effort}
        data = await self._post(
            f"{model_config.base_url}/responses", payload, _bearer_headers(model_config)
        )
        if not isinstance(data, dict) or not isinstance(data.get("output"), list):
            raise ValueError("OpenAI Responses response must include an output array")
        response_data = cast(dict[str, Any], data)

        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for raw_item in cast(list[object], response_data["output"]):
            if not isinstance(raw_item, dict):
                raise ValueError("OpenAI Responses output contains a malformed item")
            item = cast(dict[str, object], raw_item)
            item_type = item.get("type")
            if item_type == "message":
                content = item.get("content")
                if not isinstance(content, list):
                    raise ValueError("OpenAI Responses message must contain a content array")
                for raw_content in cast(list[object], content):
                    if not isinstance(raw_content, dict):
                        raise ValueError("OpenAI Responses message contains malformed content")
                    content_item = cast(dict[str, object], raw_content)
                    if content_item.get("type") == "output_text":
                        text = content_item.get("text")
                        if not isinstance(text, str):
                            raise ValueError("OpenAI Responses output_text must contain text")
                        text_parts.append(text)
            elif item_type == "function_call":
                call_id = item.get("call_id")
                name = item.get("name")
                arguments = item.get("arguments")
                if (
                    not isinstance(call_id, str)
                    or not isinstance(name, str)
                    or not isinstance(arguments, str)
                ):
                    raise ValueError("OpenAI Responses contains a malformed function call")
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": arguments},
                    }
                )

        message = {
            "role": "assistant",
            "content": "\n".join(text_parts) or None,
            "tool_calls": tool_calls,
            "finish_reason": "tool_calls" if tool_calls else "stop",
        }
        _add_usage(message, response_data, "input_tokens", "output_tokens")
        return message

    async def _openai_compatible_chat(
        self,
        model_config: ModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model_config.model,
            "messages": [
                {key: value for key, value in message.items() if key != ANTHROPIC_CONTENT_KEY}
                for message in messages
            ],
            "tools": tools,
            "tool_choice": "auto",
            "max_tokens": model_config.max_tokens,
        }
        data = await self._post(
            f"{model_config.base_url}/chat/completions", payload, _bearer_headers(model_config)
        )
        choices: Any = cast(dict[str, Any], data).get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("LLM response must include a non-empty choices array")
        choice = cast(dict[str, Any], choices[0])
        message: Any = choice.get("message")
        if not isinstance(message, dict):
            raise ValueError("LLM response choice must include a message object")
        normalized_message = cast(dict[str, Any], message).copy()
        finish_reason = choice.get("finish_reason")
        if isinstance(finish_reason, str):
            normalized_message["finish_reason"] = finish_reason
        _add_usage(normalized_message, data, "prompt_tokens", "completion_tokens")
        return normalized_message

    async def _anthropic_chat(
        self,
        model_config: ModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not model_config.api_key:
            raise ValueError(f"API key is required for the {model_config.api_type.value} model API")
        system, claude_messages = _to_anthropic_messages(messages)
        payload: dict[str, Any] = {
            "model": model_config.model,
            "max_tokens": model_config.max_tokens,
            "messages": claude_messages,
            "tools": [_to_anthropic_tool(tool) for tool in tools],
            # With automatic caching, the cache breakpoint moves with the end of the conversation.
            "cache_control": ANTHROPIC_CACHE_CONTROL,
        }
        headers = {
            "x-api-key": model_config.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        if system:
            # Put a cache breakpoint after the static prefix, which is the tools and the system
            # prompt.
            payload["system"] = [
                {"type": "text", "text": system, "cache_control": ANTHROPIC_CACHE_CONTROL}
            ]
        payload["thinking"] = {
            "type": "adaptive",
            "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        }
        headers["anthropic-beta"] = ANTHROPIC_THINKING_BETA
        if model_config.reasoning_effort:
            payload["output_config"] = {"effort": model_config.reasoning_effort}
        data = await self._post(f"{model_config.base_url}/messages", payload, headers)
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise ValueError("Anthropic response must include a content array")
        response_data = cast(dict[str, Any], data)

        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for raw_block in cast(list[object], response_data["content"]):
            if not isinstance(raw_block, dict):
                raise ValueError("Anthropic response contains a malformed content block")
            block = cast(dict[str, object], raw_block)
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                text_parts.append(cast(str, block["text"]))
            elif block.get("type") == "tool_use":
                tool_id = block.get("id")
                name = block.get("name")
                arguments = block.get("input")
                if (
                    not isinstance(tool_id, str)
                    or not isinstance(name, str)
                    or not isinstance(arguments, dict)
                ):
                    raise ValueError("Anthropic response contains a malformed tool call")
                tool_calls.append(
                    {
                        "id": tool_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(
                                cast(dict[str, Any], arguments), ensure_ascii=False
                            ),
                        },
                    }
                )
        message: dict[str, Any] = {
            "role": "assistant",
            "content": "\n".join(text_parts) or None,
            "tool_calls": tool_calls,
        }
        if text_parts or tool_calls:
            message[ANTHROPIC_CONTENT_KEY] = response_data["content"]
        stop_reason = response_data.get("stop_reason")
        if isinstance(stop_reason, str):
            message["finish_reason"] = stop_reason
        _add_usage(message, response_data, "input_tokens", "output_tokens")
        _add_anthropic_cache_usage(message, response_data)
        return message


def _bearer_headers(model_config: ModelConfig) -> dict[str, str]:
    """Returns the bearer authorization header, or no headers when the model has no key."""
    return {"Authorization": f"Bearer {model_config.api_key}"} if model_config.api_key else {}


def _add_usage(message: dict[str, Any], data: Any, input_key: str, output_key: str) -> None:
    """Copies the provider's token counts to message["usage"] as {"input", "output"}."""
    usage: Any = cast(dict[str, Any], data).get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return
    counts = cast(dict[str, Any], usage)
    input_tokens, output_tokens = counts.get(input_key), counts.get(output_key)
    if isinstance(input_tokens, int) and isinstance(output_tokens, int):
        message["usage"] = {"input": input_tokens, "output": output_tokens}


def _add_anthropic_cache_usage(message: dict[str, Any], data: dict[str, Any]) -> None:
    """Counts cached prompt tokens as input and records cache reads separately.

    Anthropic's input_tokens does not include cache reads and cache writes. Adding them makes
    "input" equal to the full prompt size, which is how the other providers report it.
    """
    usage: Any = message.get("usage")
    raw: Any = data.get("usage")
    if not isinstance(usage, dict) or not isinstance(raw, dict):
        return
    counts = cast(dict[str, Any], raw)
    read = counts.get("cache_read_input_tokens")
    write = counts.get("cache_creation_input_tokens")
    read = read if isinstance(read, int) else 0
    write = write if isinstance(write, int) else 0
    totals = cast(dict[str, int], usage)
    totals["input"] += read + write
    totals["cached"] = read


def _to_responses_input(
    messages: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    instructions: list[str] = []
    input_items: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role in {"system", "developer"}:
            if isinstance(content, str):
                instructions.append(content)
            continue
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str):
                raise ValueError("Tool result is missing its tool call ID")
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": content if isinstance(content, str) else "",
                }
            )
            continue
        if role not in {"user", "assistant"}:
            raise ValueError(f"Unsupported message role for OpenAI Responses: {role}")
        if isinstance(content, str) and content:
            input_items.append({"role": role, "content": content})
        if role == "assistant" and isinstance(message.get("tool_calls"), list):
            for raw_call in cast(list[object], message["tool_calls"]):
                call_id, name, arguments = _assistant_tool_call(raw_call)
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": name,
                        "arguments": arguments,
                    }
                )
    return "\n\n".join(instructions), input_items


def _assistant_tool_call(raw_call: object) -> tuple[str, str, str]:
    """Returns the ID, name and JSON argument text of a tool call in an assistant message."""
    if not isinstance(raw_call, dict):
        raise ValueError("Assistant message contains a malformed tool call")
    call = cast(dict[str, object], raw_call)
    raw_function = call.get("function")
    if not isinstance(raw_function, dict):
        raise ValueError("Assistant message contains a malformed tool call")
    function = cast(dict[str, object], raw_function)
    call_id = call.get("id")
    name = function.get("name")
    arguments = function.get("arguments", "{}")
    if not isinstance(call_id, str) or not isinstance(name, str):
        raise ValueError("Assistant tool call is missing its ID or name")
    if not isinstance(arguments, str):
        raise ValueError("Assistant tool-call arguments must be JSON text")
    return call_id, name, arguments


def _function_definition(tool: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Returns the name, description and parameter schema of an OpenAI function tool."""
    raw_function: object = tool.get("function")
    if not isinstance(raw_function, dict):
        raise ValueError("Tool definition must use the OpenAI function format")
    function = cast(dict[str, object], raw_function)
    name = function.get("name")
    description = function.get("description")
    parameters = function.get("parameters")
    if not isinstance(name, str) or not isinstance(parameters, dict):
        raise ValueError("Tool definition is missing its name or input schema")
    return (
        name,
        description if isinstance(description, str) else "",
        cast(dict[str, Any], parameters),
    )


def _to_responses_tool(tool: dict[str, Any]) -> dict[str, Any]:
    name, description, parameters = _function_definition(tool)
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": parameters,
        "strict": False,
    }


def _to_anthropic_tool(tool: dict[str, Any]) -> dict[str, Any]:
    name, description, parameters = _function_definition(tool)
    return {"name": name, "description": description, "input_schema": parameters}


def _to_anthropic_messages(
    messages: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []
    pending_tool_results: list[dict[str, Any]] = []

    def flush_tool_results() -> None:
        if pending_tool_results:
            converted.append({"role": "user", "content": pending_tool_results.copy()})
            pending_tool_results.clear()

    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            if isinstance(content, str):
                system_parts.append(content)
            continue
        if role == "tool":
            tool_id = message.get("tool_call_id")
            if not isinstance(tool_id, str):
                raise ValueError("Tool result is missing its tool call ID")
            pending_tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": content if isinstance(content, str) else "",
                }
            )
            continue

        flush_tool_results()
        raw_content = message.get(ANTHROPIC_CONTENT_KEY)
        if role == "assistant" and isinstance(raw_content, list) and raw_content:
            # Send the response blocks unchanged so that the thinking blocks stay valid.
            converted.append({"role": "assistant", "content": raw_content})
        elif role == "assistant" and isinstance(message.get("tool_calls"), list):
            blocks: list[dict[str, Any]] = []
            if isinstance(content, str) and content:
                blocks.append({"type": "text", "text": content})
            for raw_call in cast(list[object], message["tool_calls"]):
                tool_id, name, raw_arguments = _assistant_tool_call(raw_call)
                try:
                    arguments: Any = json.loads(raw_arguments)
                except json.JSONDecodeError as exc:
                    raise ValueError("Assistant tool-call arguments are malformed JSON") from exc
                if not isinstance(arguments, dict):
                    raise ValueError("Assistant tool-call arguments must be a JSON object")
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tool_id,
                        "name": name,
                        "input": cast(dict[str, Any], arguments),
                    }
                )
            # The API rejects an assistant message without content. An empty model response
            # gives such a message, so the request leaves it out.
            if blocks:
                converted.append({"role": "assistant", "content": blocks})
        elif role in {"user", "assistant"}:
            converted.append(
                {
                    "role": role,
                    "content": content if isinstance(content, str) else "",
                }
            )
        else:
            raise ValueError(f"Unsupported message role for Claude: {role}")

    flush_tool_results()
    return "\n\n".join(system_parts), converted
