# Agent API

This package runs the coding agent service. It holds the model configuration, manages the projects and runs
the agent tools. The terminal UI is a separate package in [`../tui/`](../tui/). It talks to this service over
HTTP.

## Setup

You need Python 3.13 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
```

Then make the settings files in this folder:

1. Make a copy of `.env.example` with the name `.env`.
2. Make a copy of `models.example.json` with the name `models.json`.
3. Make an API key with this command and put it in `AGENT_API_KEY` in `.env`. The TUI needs the same key.

   ```sh
   uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

`AGENT_WORKSPACE` in `.env` is the folder for the projects. The sample uses `../workspace`, which is the
`workspace/` folder of the repository. The TUI and Docker Compose use the same folder. Add your API keys to
`.env`. The model catalog refers to them by name, so do not put keys in `models.json`. For the local llama.cpp
server, see [`../llama/README.md`](../llama/README.md).

Start the API:

```sh
uv run --env-file .env agent-server
```

The sample settings listen on `127.0.0.1:8000`. [API.md](API.md) describes the endpoints and the SSE events.
[ARCHITECTURE.md](ARCHITECTURE.md) describes the parts of the agent.

## Docker

The root [`compose.yaml`](../compose.yaml) builds this package as the `agent` image. With the `local` profile
it also runs the llama.cpp server. The root [README](../README.md) has the start commands. In Docker the agent
reads its catalog from `models.example.json`, and the projects are in the root `workspace/` folder. The image
contains Node.js, npm, git, curl and a headless Chromium for Playwright tests.

## How a task runs

You select the model tier in the TUI. Each tier (`local`, `basic`, `medium` or `advanced`) uses the model
profile that is assigned to it in Settings.

A task ends only when the model calls the `finish_task` tool with its result. If the model answers with plain
text or with nothing, the agent tells it to continue. The task fails when it reaches `AGENT_MAX_STEPS`, or
after `AGENT_MAX_CONSECUTIVE_ERRORS` failed steps in a row. A successful tool call resets the error count.

The model gets these tools:

- `read_file` returns a whole UTF-8 file of up to 40,000 characters. For a larger file it returns an outline
  of the declarations with their line numbers.
- `read_file_lines` returns a range of lines. `count_file_lines` returns the number of lines.
- `grep` searches the project files with a regular expression and returns the paths and line numbers.
- `project_tree` and `get_working_directory` show the project structure.
- `replace_in_file` replaces one exact piece of text that occurs only once. This is the usual way to edit a
  file.
- `write_file` writes a complete file of up to 20,000 characters in one call.
- `insert_file_lines`, `remove_file_lines` and `delete_file` change lines or remove a file.
- `run_project_command` runs a shell command in the project folder.
- `update_project_memory` replaces `.agent/memory.md`.
- `report_progress` sends a short status line to the client. `finish_task` ends the task.

The agent keeps the whole conversation while it fits in the context budget. The budget comes from the
`context_tokens` value of the model profile in `models.json`. Each profile must set it. It can be smaller than
the real window of the model. The sample sets 200,000 for the models with a 1M window to keep the cost down.
The local Qwen profile uses `LLAMA_CONTEXT_LENGTH`, which Docker Compose gives to both containers. While the
conversation only grows, the model server can reuse its prompt cache.

When the conversation is larger than the budget, the agent compacts it. It keeps the task, short notes about
the earlier work and the newest `AGENT_RECENT_TURNS` turns. It also keeps the newest full file reads, up to
half of the budget, until the file changes. If the model reads a file again that is unchanged in the
conversation, it gets a short notice and not the content.

## Projects

A new project gets only `.agent/memory.md`. The agent adds its built-in `AGENTS.md` and `TOOL.md` guidance to
the model context and does not write them into the project. If the project has its own `AGENTS.md` or
`TOOL.md`, the agent uses that file and never overwrites it.

`run_project_command` accepts any shell command that is installed where the agent runs. The output and exit
status of each command are saved in `.agent/terminal-logs/` in the project. The model gets only the last
`AGENT_COMMAND_OUTPUT_TAIL_BYTES` bytes of the output.

**Security.** The commands have full access to the machine or container. The tools are not a sandbox. Each
API request needs the key from `AGENT_API_KEY`, but the API has no TLS. Use the agent only with trusted
projects on a trusted network.

## Configuration

The settings are in two places:

- `.env` holds the service address, the workspace, the model routing, the context sizes, the step and error
  limits and the command limits. `.env.example` has a comment for each setting. All variables in it must be
  set, but the API keys can be empty. Only `config.py` reads the environment.
- `models.json` is the model catalog. Each profile has its endpoint, `max_tokens`, and `context_tokens`. The
  agent replaces values such as `${LLAMA_CONTEXT_LENGTH}` with the environment variable. JSON can't hold
  comments, so the [model catalog reference](API.md#model-catalog) describes the fields.

The prompts are in `agent.py` and `project_context.py`. The internal limits, such as the 20,000-character
`write_file` limit, are in the "Internal limits" block in `config.py`. They are tuned together with the
prompts, so they are not in `.env`.

## Development

```sh
uv run pytest
uv run ruff check .
uv run basedpyright
```
