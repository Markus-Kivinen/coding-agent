import os
from collections.abc import Awaitable, Callable
from importlib import import_module
from io import BytesIO
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import httpx
import pytest

from agent.agent import Agent
from agent.config import Settings


@pytest.mark.asyncio
async def test_project_settings_and_filtered_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_WORKSPACE", str(tmp_path))
    api = import_module("agent.api")
    transport = httpx.ASGITransport(app=api.app)
    headers = {"Authorization": f"Bearer {os.environ['AGENT_API_KEY']}"}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as client:
        projects = await client.get("/projects")
        assert projects.status_code == 200
        assert projects.json() == {"projects": [], "active_project": None}

        model_settings = await client.get("/settings")
        assert model_settings.status_code == 200
        assert set(model_settings.json()["models"]) == {"local", "basic", "medium", "advanced"}
        assert model_settings.json()["models"]["local"]["profile_id"] == "qwen-local"
        assert "available_models" in model_settings.json()
        assigned = await client.put(
            "/settings/models",
            json={
                "assignments": {
                    "local": "qwen-local",
                    "basic": "deepseek-flash",
                    "medium": "claude-opus",
                    "advanced": "claude-opus",
                }
            },
        )
        assert assigned.status_code == 200
        assert assigned.json()["models"]["basic"]["profile_id"] == "deepseek-flash"
        assert "api_key" not in assigned.text

        created = await client.post("/projects", json={"name": "website"})
        assert created.status_code == 201
        assert created.json() == {"active_project": "website"}

        project = tmp_path / Path("website")
        (project / Path("src")).mkdir()
        (project / Path("src") / Path("main.py")).write_text("print('ok')\n", encoding="utf-8")
        (project / Path(".env")).write_text("SECRET=value\n", encoding="utf-8")
        (project / Path(".env.example")).write_text("SETTING=\n", encoding="utf-8")
        (project / Path(".npmrc")).write_text(
            "//registry.npmjs.org/:_authToken=secret", encoding="utf-8"
        )
        (project / Path("credentials.json")).write_text("secret", encoding="utf-8")
        terminal_logs = project / Path(".agent") / Path("terminal-logs")
        terminal_logs.mkdir(parents=True)
        (terminal_logs / Path("command.log")).write_text(
            "possibly sensitive terminal output", encoding="utf-8"
        )
        (project / Path(".git")).mkdir()
        (project / Path(".git") / Path("config")).write_text("git data", encoding="utf-8")

        settings = await client.put("/settings", json={"routing_mode": "local"})
        assert settings.json() == {"routing_mode": "local"}

        downloaded = await client.get("/projects/website/download")
        assert downloaded.status_code == 200
        with ZipFile(BytesIO(downloaded.content)) as archive:
            names = set(archive.namelist())
        assert "website/src/main.py" in names
        assert "website/.env.example" in names
        assert "website/.env" not in names
        assert "website/.npmrc" not in names
        assert "website/credentials.json" not in names
        assert "website/.agent/terminal-logs/command.log" not in names
        assert "website/.git/config" not in names
        missing = await client.get("/projects/missing/download")

        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_stream_task_sends_progress_and_completion_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = import_module("agent.api")
    monkeypatch.setattr(api.project_manager, "active_path", lambda: tmp_path)

    class ProgressAgent:
        async def run_task(
            self,
            task: str,
            progress: Callable[[str], Awaitable[None]] | None = None,
        ) -> dict[str, object]:
            assert task == "Make a change"
            assert progress is not None
            await progress("Running tool: write_file.")
            return {
                "result": "Done.",
                "model": "test-model",
                "model_tier": "local",
                "tool_calls": 1,
            }

    def create_progress_agent(
        configuration: Settings,
        workspace: Path | None = None,
        routing_mode: str | None = None,
        model_assignments: dict[str, str] | None = None,
    ) -> Agent:
        del configuration, workspace, routing_mode, model_assignments
        return cast(Agent, ProgressAgent())

    monkeypatch.setattr(api, "create_agent", create_progress_agent)
    response = await api.stream_task(api.TaskRequest(task="Make a change"))
    chunks = [chunk async for chunk in response.body_iterator]
    body = b"".join(chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks)

    assert response.media_type == "text/event-stream"
    assert b'event: progress\ndata: "Task accepted."' in body
    assert b'event: progress\ndata: "Running tool: write_file."' in body
    assert b'event: complete\ndata: {"result": "Done."' in body


def test_openapi_describes_routes_and_response_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_WORKSPACE", str(tmp_path))
    api = import_module("agent.api")
    schema = api.app.openapi()

    assert schema["info"]["title"] == "Agent API"
    assert schema["paths"]["/tasks"]["post"]["summary"] == "Run a coding task"
    assert "requestBody" in schema["paths"]["/tasks"]["post"]
    assert (
        schema["paths"]["/tasks"]["post"]["responses"]["200"]["content"]["application/json"][
            "schema"
        ]["$ref"]
        == "#/components/schemas/TaskResponse"
    )
    assert schema["paths"]["/projects"]["get"]["tags"] == ["Projects"]
    assert "API keys" in schema["paths"]["/settings"]["get"]["description"]


@pytest.mark.asyncio
async def test_requests_need_the_api_key_except_health() -> None:
    api = import_module("agent.api")
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/health")).status_code == 200

        missing = await client.get("/projects")
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == "Bearer"

        wrong = await client.get("/projects", headers={"Authorization": "Bearer wrong-key"})
        assert wrong.status_code == 401

        key = os.environ["AGENT_API_KEY"]
        allowed = await client.get("/projects", headers={"Authorization": f"Bearer {key}"})
        assert allowed.status_code == 200
