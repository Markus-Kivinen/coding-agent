# Agent API

The agent serves JSON over HTTP, by default at `http://127.0.0.1:8000`. To accept connections from your LAN,
set `AGENT_HOST=0.0.0.0`. In Docker, Compose publishes the port only on `127.0.0.1`.

Each request except `GET /health` must send `Authorization: Bearer <key>` with the key from `AGENT_API_KEY`.
The key has at least 32 characters. A missing or wrong key returns HTTP 401. The API has no TLS, so don't send
the key over a network that you don't trust.

The active project, the model tier, and the model assignments are shared by all clients. The agent saves them
in `AGENT_WORKSPACE/.agent/state.json`.

## Tasks

### `GET /health`

Returns `{"status":"ok"}`.

### `POST /tasks`

Runs a task in the active project and returns when the task ends.

```json
{"task":"Add a health-check route to the application"}
```

```json
{"result":"Implemented the route and verified it.","model":"claude-sonnet-5-5","model_tier":"basic",
 "steps":4,"tool_calls":3,"tokens_in":18250,"tokens_out":910,"tokens_cached":12000}
```

`steps` is the number of model responses. The token counts are `null` when the model API doesn't report
them, and only Anthropic reports `tokens_cached`.

The `task` text has 1 to 20,000 characters. Invalid input returns HTTP 422, and no active project returns
HTTP 400. A failed task returns HTTP 502 with a `detail` string. Don't treat it as a successful task.

### `POST /tasks/stream`

Takes the same request as `POST /tasks` and streams Server-Sent Events. Each event has a JSON `data` value.

- `progress` is a short status string, such as `"Tool completed: read_file."`. Tool arguments in it have
  credentials redacted and long strings cut. A `report_progress` call from the model arrives as
  `"Agent update: ..."`.
- `complete` ends a successful task. Its data is the `POST /tasks` response.
- `error` ends a failed or stopped task. Its data is the reason.

If the stream ends without `complete` or `error`, treat the task as incomplete. If the client closes the
connection, the task stops.

A task ends only when the model calls `finish_task` with a non-empty `result`. The task fails at
`AGENT_MAX_STEPS` steps or after `AGENT_MAX_CONSECUTIVE_ERRORS` failed steps in a row.

## Goal mode

### `POST /goal/stream`

Works toward an objective in plain words in the active project, in fresh tasks.

```json
{"objective":"Add a dark theme and keep the tests passing"}
```

A new objective replaces the goal in `.agent/goal.md`. An empty or missing `objective` continues the goal in
that file. If there is no goal to continue, or the goal is done, the request returns HTTP 400. Only one spec
or goal run works at a time, and a second request returns HTTP 409.

Each task gets the objective and reads `.agent/goal.md`. It does the next part of the work and updates the
**Progress** section of the file. When the agent decides that the whole objective is met, it changes the line
`Status: working` to `Status: done`. No test checks this decision. The run ends when the status is `done`,
after `GOAL_MAX_TASKS` tasks (default 10), or after two failed tasks in a row. A task after a failed task gets
the error of the failed task.

The stream sends these events:

- `progress` is the same as for tasks. After each task, it also has the summary from `finish_task`.
- `goal` has `{"task","max_tasks","status"}`. `status` is `running`, `working`, `done`, or `failed`.
- `goal_complete` has `{"status","tasks"}`. `status` is `done`, `limit`, or `failed`.
- `error` comes when the run fails or stops.

### `POST /goal/stop`

Stops the running goal and its current task. Returns `{"stopped":true}`, or `{"stopped":false}` when no goal
was running. Closing the stream also stops the goal.

## Spec mode

### `POST /spec/stream`

Works through a checklist file in the active project, one fresh task per item.

```json
{"file":"SPEC.md"}
```

`file` is optional and defaults to `SPEC.md`. A file outside the project returns HTTP 400. Only one spec or
goal run works at a time, and a second request returns HTTP 409.

An item is a line such as `- [ ] M3.2 Item text | test: <shell command>`. `[x]` marks a done item and `[!]` a
blocked item. The runner takes the `[ ]` items from top to bottom:

1. It starts a task with the item line. A retry also gets the reason why the previous try failed.
2. If the agent marked the item `[x]`, the runner runs the item's test and then the tests of all earlier done
   items. The time limit is `SPEC_TEST_TIMEOUT_SECONDS` (default 180). If a test fails, the item goes back to
   `[ ]`.
3. After `SPEC_ITEM_ATTEMPTS` (default 2) failed tries, the runner marks the item `[!]` with a `BLOCKED:`
   reason. If only earlier tests failed on the last try, the item gets one more try.

The runner commits the project to a local git repository after each try, without `.agent/`. When an item is
blocked, the runner tags its last try as `blocked/<item>` and resets the project to the commit before the
item. The runner saves its state in `.agent/spec-state.json` and continues from there on the next start. It
logs each try to `.agent/spec-log.csv`.

The stream sends these events:

- `progress` is the same as for tasks.
- `spec` has `{"item","iteration","status","done","blocked","total"}`. `status` is `running`, `done`,
  `blocked`, or `retry`.
- `spec_complete` has `{"done","blocked","total"}` and comes when no `[ ]` item is left.
- `error` comes when the run fails or stops.

### `POST /spec/stop`

Stops the running spec run and its current task. Returns `{"stopped":true}`, or `{"stopped":false}`
when no spec run was active. Closing the stream also stops the run.

## Settings

### `GET /settings`

Returns `routing_mode`, the assigned profile of each tier in `models`, and all profiles in
`available_models`. The response never contains API keys.

### `PUT /settings`

Selects the tier for tasks: `local`, `basic`, `medium`, or `advanced`. An invalid value returns HTTP 422.

```json
{"routing_mode":"medium"}
```

### `PUT /settings/models`

Assigns a profile to each of the four tiers. A missing tier or an unknown profile returns HTTP 422.

```json
{"assignments":{"local":"qwen-local","basic":"claude-sonnet","medium":"claude-opus",
                "advanced":"claude-fable"}}
```

## Projects

`AGENT_WORKSPACE` is the parent folder of the projects, and each project is a folder directly below it.

| Endpoint | Body | Result |
| --- | --- | --- |
| `GET /projects` | | `{"projects":["website"],"active_project":"website"}` |
| `POST /projects` | `{"name":"website"}` | Creates and selects the project. HTTP 201, or 400 if invalid. |
| `PUT /projects/active` | `{"name":"website"}` | Selects the project. HTTP 404 if it doesn't exist. |
| `GET /projects/{name}/download` | | A ZIP archive of the project. HTTP 404 if it doesn't exist. |

A project name has 1 to 64 letters, digits, spaces, dots, underscores, or hyphens, and starts with a letter or
a digit.

The ZIP archive leaves out dependency and cache folders, `.git`, `.agent/terminal-logs`, `.env` files except
`.env.example`, credential files such as `.npmrc` and `*.pem`, files with `secret` or `credential` in the
name, and symbolic links. It isn't a secret scanner, so check an archive before you share it.

## Model catalog

The agent reads the model profiles and the tier assignments from the JSON file in `MODEL_CATALOG_PATH`. To
start, copy `models.example.json` to `models.json`.

| Field | Meaning |
| --- | --- |
| `id`, `name` | Identify the profile. |
| `api_type` | `openai-responses`, `openai-compatible`, or `anthropic`. |
| `base_url`, `model` | Select the endpoint and the model. |
| `api_key` | Optional. Use a reference such as `"${OPENAI_API_KEY}"`. |
| `max_tokens` | The output limit. The default is 8192. |
| `context_tokens` | Required. The context window, or a reference such as `"${LLAMA_CONTEXT_LENGTH}"`. |
| `reasoning_effort` | Optional. `low`, `medium`, `high`, `xhigh`, or `max`. Not for `openai-compatible`. |

The `assignments` object maps each tier to a profile `id`. The variables `LOCAL_MODEL_ID`, `BASIC_MODEL_ID`,
`MEDIUM_MODEL_ID`, and `ADVANCED_MODEL_ID` override it. `MODEL_ROUTING_MODE` sets the first tier.

The provider must support tool calls. A model request has no read time limit, because a slow local model can
take minutes. The agent tries a request up to 2 more times after a server error, HTTP 429, or a connection
error.
