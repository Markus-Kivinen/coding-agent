# Architecture

The agent takes a coding task, works on one project with a small set of tools, and uses tool and test results
to fix its own errors. The TUI, the agent, and the model talk over the network, not through in-process calls.

```text
TUI (tui/)  --HTTP-->  Agent API (agent/, FastAPI)  -->  Agent loop  <--JSON tool calls-->  Model API
                                                             |                    (llama.cpp or cloud)
                                                             v
                                                    Tools -> project files and shell
```

## Modules

| Module | Role |
| --- | --- |
| `api.py` | Serves the task, spec, goal, project, settings, and download endpoints. |
| `config.py` | Reads `.env` and the model catalog. No other module reads the environment. |
| `agent.py` | Runs the agent loop and compacts the conversation when it outgrows the context budget. |
| `spec.py` | Works through a checklist, one fresh task per item, and checks each item with its test. |
| `goal.py` | Works toward an objective in plain words over several tasks, with notes in `.agent/goal.md`. |
| `llm_client.py` | Has one adapter per API type and converts every response to one tool-call format. |
| `tools.py` | Reads, searches, and edits files and runs shell commands. It also holds the tool schemas. |
| `project_manager.py` | Creates projects and saves the active project, the tier, and the model assignments. |
| `project_context.py` | Holds the built-in `AGENTS.md` and `TOOL.md` for projects that have none. |

The root `compose.yaml` runs the agent and, with the `local` profile, the llama.cpp server. The agent
container mounts `workspace/`, and the llama.cpp container reads the model from the `llama-models` volume.

## Task lifecycle

1. The TUI sends a task to `POST /tasks/stream` and shows the progress events.
2. The agent builds the context from the system prompt, the project's `AGENTS.md` and `TOOL.md`, the project
   memory in `.agent/memory.md`, a short project tree, and the task.
3. The agent sends the context and the tool schemas to the model of the selected tier.
4. For each tool call, the agent checks the arguments, runs the tool, and returns the result or the error.
5. The task ends when the model calls `finish_task`. Plain text doesn't end it, and the agent tells the model
   to continue. The task fails at the step limit or after too many failed steps in a row.

The conversation exists only during one task. Only the project memory stays between tasks. The active project
and the tier are shared by all clients.

## Security

- Each request needs the bearer key from `AGENT_API_KEY`. All clients share one key, and the API has no TLS.
- `run_project_command` runs any shell command with the permissions of the agent process. It isn't a sandbox,
  so run the agent in a container or a VM and use it only with trusted projects.
- File tools reject paths outside the project, including symbolic links that point outside it.
- The ZIP download filter isn't a secret scanner. Check an archive before you share it.

## Extension points

- To add a model, add a profile to `models.json`. Any OpenAI-compatible server works without code changes.
- To add a tool, add its method, its JSON schema, and its case in `WorkspaceTools.execute` in `tools.py`.
  Add tests for the project boundary and for invalid arguments.
