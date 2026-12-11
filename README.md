# Agent and TUI

This project is a coding agent that runs on a local model or on cloud models. It has two Python 3.13+ packages
that use [uv](https://docs.astral.sh/uv/):

- [`agent/`](./agent/) is the HTTP API with the agent loop, the model adapters, and the tools. The
  [API reference](./agent/API.md) and the [architecture notes](./agent/ARCHITECTURE.md) describe it.
- [`tui/`](./tui/) is a Textual client that talks to the agent over HTTP.

![alt text](tui.png)

## Quick start

You need [Docker](https://docs.docker.com/get-started/get-docker/) and [uv](https://docs.astral.sh/uv/). On
Windows and macOS, Docker comes with Docker Desktop. On Windows, use its WSL 2 backend.

1. Copy `agent/.env.example` to `agent/.env` and `tui/.env.example` to `tui/.env`.
2. Create an API key and put it in `AGENT_API_KEY` in both `.env` files:

   ```sh
   uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

3. If you use cloud models, add their API keys to `agent/.env`.
4. Add the local model, Qwen4-35B-A3B, as the [model setup guide](./llama/README.md) describes. To use only
   cloud models, skip this step.
5. Start the agent and the model server with the command for your computer. The first start can take a few
   minutes.

   - With an NVIDIA GPU on Windows or Linux:

     ```sh
     docker compose --profile local up --build
     ```

   - Without an NVIDIA GPU on Windows or Linux, the model runs on the CPU and is 3 to 4 times slower:

     ```sh
     docker compose -f compose.yaml -f compose.cpu.yaml --profile local up --build
     ```

   - On macOS, or with cloud models only:

     ```sh
     docker compose up --build
     ```

     On macOS, start the model server outside Docker first, as the
     [model setup guide](./llama/README.md#run-the-model-on-macos) describes.

6. In a second terminal, start the TUI from `tui/`:

   ```sh
   uv sync
   uv run agent-tui
   ```

To stop the stack, run `docker compose down`.

## Settings

- Compose reads its own settings, such as `LLAMA_CONTEXT_LENGTH` and `AGENT_BIND_ADDRESS`, from an optional
  `.env` file in the root folder.
- The model profiles are in `agent/models.example.json`, and the agent reads this file in Docker. Without
  Docker, it reads `agent/models.json`, which you make as a copy. In the TUI **Settings**, you assign a
  profile to each tier: `local`, `basic`, `medium`, and `advanced`.
- The agent works on the projects in `workspace/`.

Compose publishes the agent and the model server only on `127.0.0.1`. To use the agent from your LAN, set
`AGENT_BIND_ADDRESS=0.0.0.0` in the root `.env`. The API has no TLS, so use an SSH tunnel or a VPN for access
from other networks.

To run the agent without Docker, run `uv sync` and `uv run --env-file .env agent-server` in `agent/`.

## Goal mode

Goal mode works toward an objective that you write in plain words. To start it, type `/goal` and the
objective in the TUI, for example `/goal Add a dark theme and keep the tests passing`.

The agent works in several tasks. Each task does the next part of the work and writes what it did and what
is left in `.agent/goal.md`. The run ends when the agent decides that the whole objective is met, after 10
tasks, or after two failed tasks in a row. No test checks the result, so check the work yourself. Type `/stop`
to stop, and `/goal` without an objective to continue.

## Spec mode

Spec mode works through a checklist in the project, one task per item. To start it, type `/spec` in the TUI.
The default checklist is `SPEC.md`, with items like `- [ ] M1.2 <what to build> | test: <command>`.

An item stays done only if its test passes and the tests of the earlier items still pass. After two failed
tries, the item is marked `[!]`. Type `/stop` to stop and `/spec` to continue.

`workspace/Mindmap` is an example project with 75 items. To try it, start the stack, install its packages in
the agent container, and then select `Mindmap` in the TUI **Settings** and type `/spec`:

```sh
docker compose exec -w /workspace/Mindmap agent npm ci
```

## Tests

To run the tests and checks, run these commands in `agent/` or `tui/`:

```sh
uv run pytest
uv run ruff check .
uv run basedpyright
```
