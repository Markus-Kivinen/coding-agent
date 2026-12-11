# Agent TUI

This is a Textual terminal client for the HTTP API in [`../agent/`](../agent/). It uses only the Python
standard library, HTTPX and Textual. It does not import the agent package.

## Setup

You need Python 3.13 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
```

Then make a copy of `.env.example` with the name `.env`, and put the `AGENT_API_KEY` from `agent/.env` in it.

Start the agent API first. Then start the TUI from `tui/`:

```sh
uv run agent-tui
```

At startup the TUI reads `.env` from the current folder. Variables that are already set in the environment
have priority. `AGENT_API_URL` selects the agent server. The default is `http://127.0.0.1:8000`, which is
also correct when the agent runs in Docker Compose on the same computer. `AGENT_API_KEY` must be the same key
as in `agent/.env`. The TUI uses the project, settings, task, spec, and goal endpoints that
[`../agent/API.md`](../agent/API.md) describes.

## Use

Type a task and select **Send task**. Type `/goal <objective>` to start goal mode, and `/goal` alone to
continue the goal. Type `/spec [file]` to start spec mode on a checklist (default `SPEC.md`). `/stop` stops
either mode. **Settings** has the project list, the model assignments for each tier and
the ZIP download of the active project.

During a task the console shows the progress updates of the agent and its tool calls. A failure shows a
short reason. The tool arguments hide fields that look like credentials and do not show file contents.
**Follow new output** is on by default. Turn it off to keep your scroll position while the agent continues.
F6 and F7 make the console larger and smaller.

## Console log

The TUI adds a timestamp to each console line and saves the lines as JSON Lines in the active project, at
`workspace/<project>/.agent/tui-console.jsonl`. When you switch projects, the log switches too. This way two
TUIs that use two agents keep separate logs.

The TUI finds the projects in the `workspace/` folder of this project. Set `AGENT_WORKSPACE` if the
projects are in a different folder. Until the TUI knows the active project, it uses
`~/.agent-tui/console.jsonl`. Set `AGENT_TUI_LOG` to always use one fixed path.

The TUI loads the saved log at startup. **Clear console and log** removes the visible lines and the saved
log. The TUI saves the selected Textual theme in `~/.agent-tui/settings.json`.

## Development

```sh
uv run pytest
uv run ruff check .
uv run basedpyright
```
