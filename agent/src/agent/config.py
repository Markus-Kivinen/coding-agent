"""Environment-backed configuration for the agent service and model tiers."""

import json
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, cast


class ModelAPIType(StrEnum):
    OPENAI_COMPATIBLE = "openai-compatible"
    OPENAI_RESPONSES = "openai-responses"
    ANTHROPIC = "anthropic"


@dataclass(frozen=True)
class ModelConfig:
    api_type: ModelAPIType
    base_url: str
    api_key: str | None
    model: str
    max_tokens: int
    reasoning_effort: str | None = None
    # The context window in tokens. Every catalog profile sets it. The default is only for
    # configs that are built in code.
    context_tokens: int = 32_768


@dataclass(frozen=True)
class ModelOption:
    id: str
    name: str
    config: ModelConfig


MODEL_ROLES = ("local", "basic", "medium", "advanced")

# --- Defaults for agents and tools that are built without Settings -------------------------
DEFAULT_COMMAND_TIMEOUT_SECONDS = 300
MIN_CONTEXT_TOKENS = 4096
# Shortest AGENT_API_KEY that the agent accepts.
API_KEY_MIN_LENGTH = 32
# The model gets this many bytes from the end of a command's output. The log keeps all of it.
COMMAND_OUTPUT_TAIL_BYTES = 4_000
# The number of newest conversation turns that history compaction always keeps.
RECENT_CONVERSATION_TURNS = 2
# The number of failed steps in a row before the agent stops a task. A failed step is a tool
# error or an empty response. A successful tool call resets the count, so a mistake that the
# model can correct does not end the task.
MAX_CONSECUTIVE_ERRORS = 3
# In spec mode, the runner gives one checklist item this many tasks before it marks the item
# blocked. The test timeout is the time limit for the item's test command.
DEFAULT_SPEC_ITEM_ATTEMPTS = 2
DEFAULT_SPEC_TEST_TIMEOUT_SECONDS = 180
# In goal mode, one run gives the goal at most this many tasks.
DEFAULT_GOAL_MAX_TASKS = 10

# --- Internal limits. They match the prompts and tool schemas, so .env does not set them. --
# The largest content that write_file accepts in one call. The prompt and the tool schema
# also state this limit.
WRITE_FILE_MAX_CHARS = 20_000
# The largest file that read_file returns whole. It is also the most text that
# read_file_lines returns in one call. For a larger file, read_file returns an outline, so one
# large file cannot fill a small local context. The prompt and the tool schemas also state
# this limit.
READ_FILE_MAX_CHARS = 40_000
READ_OUTLINE_MAX_CHARS = 8_000
PROJECT_TREE_MAX_CHARS = 6_000
GREP_DEFAULT_MAX_RESULTS = 50
GREP_MAX_RESULTS = 100
GREP_LINE_LIMIT = 300
# The longest status that report_progress accepts. The tool schema also states this limit.
REPORT_PROGRESS_MAX_CHARS = 500
# The agent cuts AGENTS.md, TOOL.md and .agent/memory.md to this many characters.
PROJECT_INSTRUCTION_MAX_CHARS = 20_000
PROJECT_MEMORY_MAX_CHARS = 20_000
# Excerpt sizes for the task notes in the conversation summary.
HISTORY_OUTPUT_LIMIT = 500
HISTORY_ARGUMENT_LIMIT = 1_000
HISTORY_ENTRY_LIMIT = 400
HISTORY_ENTRY_COUNT = 14
# The most characters that compaction keeps from a message that is not a file read. The
# PROGRESS_* limits apply to the progress text that clients get.
RECENT_MESSAGE_CONTENT_LIMIT = 1_000
PROGRESS_ARGUMENT_LIMIT = 1_200
PROGRESS_ERROR_LIMIT = 800
PROGRESS_STRING_LIMIT = 200
# The characters of full file reads that compact_messages keeps unchanged when it gets no
# budget.
PERSISTENT_READ_BUDGET_CHARS = 30_000
# Context budgeting. CONTEXT_RESERVED_TOKENS stays free for the tool schemas. CHARS_PER_TOKEN
# is a rough ratio of characters to tokens.
CONTEXT_RESERVED_TOKENS = 3_000
CHARS_PER_TOKEN = 3
# The number of extra tries for a model request that fails with a server or connection error.
LLM_MAX_RETRIES = 2
LLM_RETRY_DELAY_SECONDS = 2.0


def _required_env(name: str) -> str:
    try:
        return os.environ[name]
    except KeyError as exc:
        raise ValueError(f"Required environment variable {name} is not set") from exc


def _required_text_env(name: str) -> str:
    value = _required_env(name).strip()
    if not value:
        raise ValueError(f"Required environment variable {name} cannot be empty")
    return value


def _api_key_env(name: str) -> str:
    value = _required_text_env(name)
    if len(value) < API_KEY_MIN_LENGTH:
        raise ValueError(
            f"{name} must have at least {API_KEY_MIN_LENGTH} characters. Make one with: "
            'uv run python -c "import secrets; print(secrets.token_urlsafe(32))"'
        )
    return value


def _int_env(name: str, minimum: int = 1) -> int:
    raw = _required_env(name)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _optional_int_env(name: str, default: int, minimum: int = 1) -> int:
    if not os.getenv(name, "").strip():
        return default
    return _int_env(name, minimum)


def _expand_model_value(value: str) -> str:
    def replace_environment_value(match: re.Match[str]) -> str:
        return _required_env(match.group(1))

    return re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
        replace_environment_value,
        value,
    )


def _parse_context_tokens(model_id: str, value: Any) -> int:
    """Returns the context size from an integer or from text such as "${LLAMA_CONTEXT_LENGTH}"."""
    if value is None:
        raise ValueError(f"Model entry {model_id} requires context_tokens")
    if isinstance(value, str):
        expanded = _expand_model_value(value).strip()
        if not expanded:
            raise ValueError(f"Model entry {model_id} context_tokens must be a non-empty integer")
        try:
            value = int(expanded)
        except ValueError as exc:
            raise ValueError(f"Model entry {model_id} context_tokens must be an integer") from exc
    if not isinstance(value, int) or isinstance(value, bool) or value < MIN_CONTEXT_TOKENS:
        raise ValueError(
            f"Model entry {model_id} context_tokens must be an integer of at least "
            f"{MIN_CONTEXT_TOKENS}"
        )
    return value


def _read_model_catalog() -> tuple[dict[str, ModelOption], dict[str, str]]:
    """Returns the model profiles and the tier assignments."""
    source_path = Path(_required_text_env("MODEL_CATALOG_PATH")).expanduser()
    try:
        raw: Any = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not load model catalog {source_path}: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("models"), list):
        raise ValueError("Model catalog must contain a 'models' array")

    options: dict[str, ModelOption] = {}
    for item in cast(list[Any], raw["models"]):
        option = _parse_model_entry(item)
        if option.id in options:
            raise ValueError(f"Duplicate model id in catalog: {option.id}")
        options[option.id] = option
    if not options:
        raise ValueError("Model catalog must contain at least one model")
    return options, _read_model_assignments(cast(dict[str, Any], raw), options)


def _parse_model_entry(item: Any) -> ModelOption:
    """Returns the model option that one model catalog entry describes."""
    if not isinstance(item, dict):
        raise ValueError("Every model catalog entry must be an object")
    entry = cast(dict[str, Any], item)
    text_fields: list[str] = []
    for key in ("id", "name", "api_type", "base_url", "model"):
        value = entry.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                "Model entries require non-empty id, name, api_type, base_url, and model"
            )
        text_fields.append(value)
    model_id, name, api_value, base_url, model_name = text_fields
    api_key, max_tokens = entry.get("api_key", ""), entry.get("max_tokens", 8192)
    reasoning_effort = entry.get("reasoning_effort")
    if not isinstance(api_key, str) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise ValueError(f"Model entry {model_id} has invalid api_key or max_tokens")
    if reasoning_effort is not None and (
        not isinstance(reasoning_effort, str)
        or reasoning_effort not in {"low", "medium", "high", "xhigh", "max"}
    ):
        raise ValueError(f"Model entry {model_id} has invalid reasoning_effort")
    context_tokens = _parse_context_tokens(model_id, entry.get("context_tokens"))
    try:
        api_type = ModelAPIType(api_value.strip().lower())
    except ValueError as exc:
        raise ValueError(
            f"Model {model_id} api_type must be 'openai-compatible', "
            "'openai-responses', or 'anthropic'"
        ) from exc
    if reasoning_effort is not None and api_type not in {
        ModelAPIType.OPENAI_RESPONSES,
        ModelAPIType.ANTHROPIC,
    }:
        raise ValueError(
            f"Model entry {model_id} reasoning_effort requires api_type "
            "'openai-responses' or 'anthropic'"
        )
    resolved_base_url = _expand_model_value(base_url).strip().rstrip("/")
    resolved_model = _expand_model_value(model_name).strip()
    if not resolved_base_url or not resolved_model:
        raise ValueError(f"Model entry {model_id} has an empty resolved URL or model name")
    return ModelOption(
        id=model_id,
        name=name,
        config=ModelConfig(
            api_type=api_type,
            base_url=resolved_base_url,
            api_key=_expand_model_value(api_key) or None,
            model=resolved_model,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            context_tokens=context_tokens,
        ),
    )


def _read_model_assignments(
    raw_catalog: dict[str, Any], options: dict[str, ModelOption]
) -> dict[str, str]:
    """Returns the model id for each role.

    A <ROLE>_MODEL_ID environment variable overrides the assignment in the catalog.
    """
    raw_assignments = raw_catalog.get("assignments", {})
    if not isinstance(raw_assignments, dict):
        raise ValueError("Model catalog assignments must be an object")
    assignment_defaults = cast(dict[str, Any], raw_assignments)
    assignments: dict[str, str] = {}
    for role in MODEL_ROLES:
        default_model_id = assignment_defaults.get(role, "")
        if not isinstance(default_model_id, str):
            raise ValueError(f"Model catalog assignment for {role} must be a string")
        assignments[role] = os.getenv(f"{role.upper()}_MODEL_ID", default_model_id)
    for role, model_id in assignments.items():
        if model_id not in options:
            raise ValueError(f"Model catalog assignment for {role} must reference a model id")
    return assignments


@dataclass(frozen=True)
class Settings:
    agent_host: str
    agent_port: int
    api_key: str
    workspace: Path
    models: dict[str, ModelConfig]
    model_catalog: dict[str, ModelOption]
    model_assignments: dict[str, str]
    routing_mode: str
    max_steps: int
    command_timeout_seconds: int
    command_output_tail_bytes: int
    recent_turns: int
    max_consecutive_errors: int
    spec_item_attempts: int = DEFAULT_SPEC_ITEM_ATTEMPTS
    spec_test_timeout_seconds: int = DEFAULT_SPEC_TEST_TIMEOUT_SECONDS
    goal_max_tasks: int = DEFAULT_GOAL_MAX_TASKS

    @classmethod
    def from_environment(cls) -> "Settings":
        max_steps = _int_env("AGENT_MAX_STEPS")
        command_timeout_seconds = _int_env("AGENT_COMMAND_TIMEOUT_SECONDS")
        command_output_tail_bytes = _int_env("AGENT_COMMAND_OUTPUT_TAIL_BYTES")
        recent_turns = _int_env("AGENT_RECENT_TURNS")
        max_consecutive_errors = _int_env("AGENT_MAX_CONSECUTIVE_ERRORS")

        workspace = Path(_required_text_env("AGENT_WORKSPACE")).expanduser().resolve()
        model_catalog, model_assignments = _read_model_catalog()
        models = {
            role: model_catalog[model_id].config for role, model_id in model_assignments.items()
        }
        routing_mode = _required_text_env("MODEL_ROUTING_MODE").lower()
        if routing_mode not in MODEL_ROLES:
            raise ValueError("MODEL_ROUTING_MODE must be local, basic, medium, or advanced")
        return cls(
            agent_host=_required_text_env("AGENT_HOST"),
            agent_port=_int_env("AGENT_PORT"),
            api_key=_api_key_env("AGENT_API_KEY"),
            workspace=workspace,
            models=models,
            model_catalog=model_catalog,
            model_assignments=model_assignments,
            routing_mode=routing_mode,
            max_steps=max_steps,
            command_timeout_seconds=command_timeout_seconds,
            command_output_tail_bytes=command_output_tail_bytes,
            recent_turns=recent_turns,
            max_consecutive_errors=max_consecutive_errors,
            spec_item_attempts=_optional_int_env("SPEC_ITEM_ATTEMPTS", DEFAULT_SPEC_ITEM_ATTEMPTS),
            spec_test_timeout_seconds=_optional_int_env(
                "SPEC_TEST_TIMEOUT_SECONDS", DEFAULT_SPEC_TEST_TIMEOUT_SECONDS
            ),
            goal_max_tasks=_optional_int_env("GOAL_MAX_TASKS", DEFAULT_GOAL_MAX_TASKS),
        )
