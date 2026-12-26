"""Tests of the infra MCP server (mcp_servers.infra), without Docker.

The sandbox fixture comes first and applies to every test: stackctl's state lives in tmp_path,
core.compose and core.run are recording fakes, stack.containers and stack.console_lines serve what
the test sets, and starting any real process is refused and fails the test. Tools are called through a real
in-process MCP client. For the four tools that change the stack, a scripted human answers the
approval question (MCP elicitation) and keeps the questions it was asked.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, MCPError
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ElicitResult

from mcp_servers.infra import server, stack
from stackctl import core

# ------------------------------------------------------------------ sandbox: no Docker, no real state

NOW = datetime(2026, 12, 11, 14, 0, 0, tzinfo=UTC).timestamp()  # the server's wall clock, frozen
NOW_ISO = "2026-12-11T14:00:00+00:00"  # the time stackctl stamps on every change it records

# Kept before the sandbox replaces them: the tests of stack.py call the real functions.
REAL_CONTAINERS = stack.containers
REAL_CONSOLE_LINES = stack.console_lines
DEFAULT_READY_TIMEOUT_S = server.READY_TIMEOUT_S
# If something had already replaced them, the "real" tests below would test a fake.
assert (REAL_CONTAINERS.__module__, REAL_CONTAINERS.__qualname__) == ("mcp_servers.infra.stack", "containers")
assert (REAL_CONSOLE_LINES.__module__, REAL_CONSOLE_LINES.__qualname__) == ("mcp_servers.infra.stack", "console_lines")


class FakeClock:
    """Replaces the `time` module inside server.py. The wall clock reads NOW; the monotonic clock
    moves `step` seconds at each reading (0 unless a test sets it), so waits come out exact."""

    def __init__(self) -> None:
        self.step = 0.0
        self.reading = 0.0

    def time(self) -> float:
        return NOW

    def monotonic(self) -> float:
        self.reading += self.step
        return self.reading


class Sandbox:
    """What the fakes serve, and what they were asked to do."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.clock = FakeClock()
        self.containers: list[stack.Container] = []  # what stack.containers() returns...
        self.script: list[list[stack.Container]] = []  # ...after it has served these, one per look
        self.console: list[tuple[float | None, str]] = []  # what stack.console_lines() returns
        self.compose_stdout = ""  # stdout of every core.compose() call
        self.inspect_stdout = ""  # stdout of every core.run() call
        self.compose_error: str | None = None  # if set, core.compose() raises StackError(compose_error)
        self.on_compose: Callable[[tuple[str, ...]], None] | None = None  # what Docker would do next
        self.compose_calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self.run_calls: list[tuple[list[str], dict[str, Any]]] = []
        self.console_calls: list[tuple[str, int]] = []
        self.refused: list[Any] = []  # commands something tried to start for real

    def refuse(self, *args: Any, **kwargs: Any) -> Any:
        # Recorded as well as raised: inside a tool, the MCP server turns the exception into a plain
        # error result, which a test expecting an error could mistake for the refusal it wanted.
        self.refused.append(args)
        raise AssertionError(f"a test tried to run a real command: {args}")

    def compose(self, *args: str, **options: Any) -> subprocess.CompletedProcess[str]:
        self.compose_calls.append((args, options))
        if self.compose_error is not None:
            raise core.StackError(self.compose_error)
        if self.on_compose is not None:
            self.on_compose(args)
        return subprocess.CompletedProcess(["docker", "compose", *args], 0, self.compose_stdout, "")

    def run(self, cmd: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        self.run_calls.append((cmd, options))
        return subprocess.CompletedProcess(cmd, 0, self.inspect_stdout, "")

    def list_containers(self) -> list[stack.Container]:
        if self.script:
            self.containers = self.script.pop(0)
        return list(self.containers)

    def console_lines(self, container: stack.Container, lines: int) -> list[tuple[float | None, str]]:
        self.console_calls.append((container.service, lines))
        return list(self.console)

    def changed(self, service: str, **changes: Any) -> list[stack.Container]:
        """The containers as they are now, with one of them changed."""
        return [dataclasses.replace(c, **changes) if c.service == service else c for c in self.containers]

    def update(self, service: str, **changes: Any) -> None:
        self.containers = self.changed(service, **changes)


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Sandbox]:
    """Every test runs here: nothing reaches Docker, and nothing is written outside tmp_path."""
    box = Sandbox(tmp_path)
    # (a) stackctl's state lives in tmp_path, and the changes it records carry a fixed time.
    monkeypatch.setattr(core, "STATE_DIR", tmp_path)
    monkeypatch.setattr(core, "DEPLOY_ENV", tmp_path / "deploy.env")
    monkeypatch.setattr(core, "CHANGES", tmp_path / "changes.jsonl")
    monkeypatch.setattr(core, "now_iso", lambda: NOW_ISO)
    # (b) docker compose and docker commands are recorded, never run. As a last line of defence,
    # starting any process refuses (Popen covers run, check_output, call and os.popen), and the
    # test fails at teardown if anything tried, even when the server swallowed the refusal.
    monkeypatch.setattr(core, "compose", box.compose)
    monkeypatch.setattr(core, "run", box.run)
    monkeypatch.setattr(subprocess, "run", box.refuse)
    monkeypatch.setattr(subprocess, "Popen", box.refuse)
    monkeypatch.setattr(os, "system", box.refuse)
    # (c) the containers and their console output are whatever the test sets.
    monkeypatch.setattr(stack, "containers", box.list_containers)
    monkeypatch.setattr(stack, "console_lines", box.console_lines)
    # A frozen clock, and no waiting: after an action, _wait_ready looks at the container once.
    monkeypatch.setattr(server, "time", box.clock)
    monkeypatch.setattr(server, "READY_TIMEOUT_S", 0.0)
    monkeypatch.setattr(server, "POLL_S", 0.0)
    # ACTOR comes from INFRA_ACTOR when server.py is imported; pin the default so a developer's
    # environment cannot change what the tests expect.
    monkeypatch.setattr(server, "ACTOR", "oncall-agent")
    yield box
    assert box.refused == [], f"a test tried to start real processes: {box.refused}"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ------------------------------------------------------------------ helpers


def iso(seconds_ago: float) -> str:
    """The time `seconds_ago` before NOW, written the way stackctl writes it."""
    return datetime.fromtimestamp(NOW - seconds_ago, UTC).isoformat()


def container(
    service: str,
    *,
    role: str = "app",
    state: str = "running",
    health: str = "healthy",
    image: str = "oncall-shop:1.0.0",
    exit_code: int | None = None,
    started_at: float | None = NOW - 3600,
    finished_at: float | None = None,
    restarts: int = 0,
) -> stack.Container:
    return stack.Container(
        service=service,
        name=f"stack-{service}-1",
        role=role,
        state=state,
        health=health,
        image=image,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        restarts=restarts,
    )


def run_versions(**versions: str) -> None:
    """Write deploy.env: the release each app service runs."""
    core.write_env(core.DEPLOY_ENV, {core.version_key(service): version for service, version in versions.items()})


def write_changes(*entries: dict[str, Any]) -> None:
    core.CHANGES.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")


def deploy(
    before: str | None,
    after: str,
    *,
    service: str = "orders",
    actor: str = "release-bot",
    note: str | None = None,
    ago: float = 600,
) -> dict[str, Any]:
    """A deploy entry of the change log."""
    return {"ts": iso(ago), "kind": "deploy", "service": service, "actor": actor, "before": before, "after": after, "note": note}


def state_files(box: Sandbox) -> dict[str, str]:
    """Every file in the state folder, with its content."""
    return {path.name: path.read_text(encoding="utf-8") for path in sorted(box.state_dir.iterdir())}


class Human:
    """The person behind the client's approval prompt: answers every question the same way, and
    keeps the questions. approve=None accepts the form without filling it in. `meanwhile` runs
    while the human thinks: what someone else does to the stack before the answer arrives."""

    def __init__(
        self, action: str = "accept", approve: bool | None = True, meanwhile: Callable[[], None] | None = None
    ) -> None:
        self.action = action
        self.approve = approve
        self.meanwhile = meanwhile
        self.questions: list[str] = []

    async def __call__(self, context: Any, params: Any) -> ElicitResult:
        self.questions.append(params.message)
        if self.meanwhile is not None:
            self.meanwhile()
        if self.action == "accept":
            return ElicitResult(action="accept", content={} if self.approve is None else {"approve": self.approve})
        return ElicitResult(action=self.action)


async def call(tool: str, arguments: dict[str, Any] | None = None, human: Human | None = None, **options: Any) -> CallToolResult:
    """Call one tool through an in-process MCP client. Without a human, nobody can approve."""
    async with Client(server.mcp, elicitation_callback=human) as client:
        return await client.call_tool(tool, arguments or {}, **options)


def text(result: CallToolResult) -> str:
    return result.content[0].text


def error(tool: str, message: str) -> str:
    return f"Error executing tool {tool}: {message}"


READ_ONLY_TOOLS = ("list_containers", "recent_changes", "get_config", "container_logs")
GATED_TOOLS = ("restart_service", "start_service", "rollback_service", "update_config")
APP_SERVICES = "App services: gateway, orders, payments, inventory."
SECRET_URL = "postgresql://shop:s3cr3t@postgres:5432/shop"
STAGED_DEPLOY = deploy("1.0.0", "1.1.0", note="promo codes")


def stage_shop(box: Sandbox) -> None:
    """A shop where each gated tool has something valid to do: orders runs 1.1.0 after an upgrade,
    payments has a connection string set outside the catalog, and redis has stopped."""
    box.containers = [
        container("orders", image="oncall-shop:1.1.0"),
        container("payments"),
        container("postgres", role="data", image="postgres:16"),
        container("redis", role="data", state="exited", health="", image="redis:7", exit_code=137, finished_at=NOW - 300),
    ]
    run_versions(orders="1.1.0")
    write_changes(STAGED_DEPLOY)
    core.write_env(core.service_env_path("payments"), {"DATABASE_URL": SECRET_URL})


# A valid request to each gated tool in the staged shop, and the question its human is asked.
GATED_CALLS = {
    "restart_service": {"service": "orders", "reason": "connection pool exhausted"},
    "start_service": {"service": "redis", "reason": "redis is down"},
    "rollback_service": {"service": "orders", "reason": "checkout errors since the 1.1.0 deploy"},
    "update_config": {
        "service": "payments",
        "key": "PAYMENT_PROVIDER_TIMEOUT_MS",
        "value": "5000",
        "reason": "the provider is slow",
    },
}
QUESTIONS = {
    "restart_service": "Restart orders (now running (healthy))? The on-call agent's reason: connection pool exhausted",
    "start_service": "Start redis (now exited (exit code 137))? The on-call agent's reason: redis is down",
    "rollback_service": (
        "Roll back orders from 1.1.0 to 1.0.0? The on-call agent's reason: checkout errors since the 1.1.0 deploy"
    ),
    "update_config": (
        "Change PAYMENT_PROVIDER_TIMEOUT_MS on payments from the default 2000 to 5000? This recreates the payments "
        "container. The on-call agent's reason: the provider is slow"
    ),
}


# ------------------------------------------------------------------ stack.py: containers through Docker

INSPECT_FORMAT = "{{.Name}}|{{.State.StartedAt}}|{{.State.FinishedAt}}|{{.RestartCount}}"
ZERO_TIME = "0001-01-01T00:00:00Z"


def ps_row(
    service: str, role: str | None, *, state: str = "running", health: str = "", exit_code: int = 0, image: str = "img"
) -> dict[str, Any]:
    """One container as `docker compose ps --format json` describes it."""
    labels = [
        "com.docker.compose.depends_on=postgres:service_healthy:false,redis:service_healthy:false",
        "com.docker.compose.project=stack",
        f"com.docker.compose.service={service}",
    ]
    if role is not None:
        labels.append(f"oncall.role={role}")
    return {
        "Name": f"stack-{service}-1",
        "Service": service,
        "State": state,
        "Health": health,
        "ExitCode": exit_code,
        "Image": image,
        "Labels": ",".join(labels),
    }


def compose_ps(rows: list[dict[str, Any]], *, as_array: bool = False) -> str:
    """Newer Compose releases print one JSON object per line; older ones print a JSON array."""
    return json.dumps(rows) if as_array else "".join(json.dumps(row) + "\n" for row in rows)


@pytest.mark.parametrize("as_array", [False, True], ids=["json-lines", "json-array"])
def test_containers_shows_app_and_data_containers_with_times_from_docker_inspect(sandbox, as_array):
    sandbox.compose_stdout = compose_ps(
        [
            ps_row("redis", "data", state="exited", exit_code=137, image="redis:7"),
            ps_row("provider", "external"),
            ps_row("orders", "app", health="healthy", image="oncall-shop:1.1.0"),
            ps_row("loadgen", "traffic"),
            ps_row("payments", "app", state="created", image="oncall-shop:1.0.0"),
            ps_row("prometheus", "observability"),
            ps_row("migrate", None, state="exited"),  # no oncall.role label at all
        ],
        as_array=as_array,
    )
    sandbox.inspect_stdout = (
        "/stack-redis-1|2026-12-11T12:00:00Z|2026-12-11T13:58:00.5Z|0\n"
        # Running: the FinishedAt of its previous run and the ExitCode 0 from ps both mean nothing.
        "/stack-orders-1|2026-12-11T13:00:00.250000000Z|2026-12-11T12:59:58.000000000Z|2\n"
        f"/stack-payments-1|{ZERO_TIME}|{ZERO_TIME}|0\n"  # created, never started
    )

    assert REAL_CONTAINERS() == [
        stack.Container(
            service="orders",
            name="stack-orders-1",
            role="app",
            state="running",
            health="healthy",
            image="oncall-shop:1.1.0",
            exit_code=None,
            started_at=NOW - 3599.75,
            finished_at=None,
            restarts=2,
        ),
        stack.Container(
            service="payments",
            name="stack-payments-1",
            role="app",
            state="created",
            health="",
            image="oncall-shop:1.0.0",
            exit_code=0,
            started_at=None,
            finished_at=None,
            restarts=0,
        ),
        stack.Container(
            service="redis",
            name="stack-redis-1",
            role="data",
            state="exited",
            health="",
            image="redis:7",
            exit_code=137,
            started_at=NOW - 7200,
            finished_at=NOW - 119.5,
            restarts=0,
        ),
    ]
    assert sandbox.compose_calls == [(("ps", "--all", "--format", "json"), {"capture": True})]
    # Only the visible containers are inspected, in the order compose listed them.
    assert sandbox.run_calls == [
        (
            ["docker", "inspect", "--format", INSPECT_FORMAT, "stack-redis-1", "stack-orders-1", "stack-payments-1"],
            {"capture": True, "check": False},
        )
    ]


def test_containers_are_sorted_by_role_then_service(sandbox):
    services = [("redis", "data"), ("payments", "app"), ("postgres", "data"), ("gateway", "app"), ("orders", "app")]
    sandbox.compose_stdout = compose_ps([ps_row(service, role) for service, role in services])
    found = REAL_CONTAINERS()
    assert [(c.role, c.service) for c in found] == [
        ("app", "gateway"),
        ("app", "orders"),
        ("app", "payments"),
        ("data", "postgres"),
        ("data", "redis"),
    ]
    # docker inspect printed nothing for them (gone in between, say): no times, no restarts.
    assert {(c.started_at, c.finished_at, c.restarts) for c in found} == {(None, None, 0)}


@pytest.mark.parametrize(
    "stdout",
    [
        pytest.param("", id="stack-down"),
        pytest.param(
            compose_ps([ps_row("provider", "external"), ps_row("loadgen", "traffic"), ps_row("grafana", "observability")]),
            id="only-hidden-roles",
        ),
    ],
)
def test_containers_is_empty_without_app_or_data_containers(sandbox, stdout):
    sandbox.compose_stdout = stdout
    assert REAL_CONTAINERS() == []
    assert sandbox.run_calls == []  # nothing to inspect


def test_containers_says_when_docker_does_not_answer(sandbox):
    sandbox.compose_error = "command failed (1): docker compose ps"
    with pytest.raises(ToolError) as refused:
        REAL_CONTAINERS()
    assert str(refused.value) == "Docker did not answer: command failed (1): docker compose ps"


@pytest.mark.parametrize(
    ("state", "health", "ready"),
    [
        ("running", "healthy", True),
        ("running", "", True),  # no health check
        ("running", "starting", False),
        ("running", "unhealthy", False),
        ("restarting", "", False),
        ("exited", "", False),
    ],
)
def test_a_container_is_ready_when_running_and_healthy_or_without_a_health_check(state, health, ready):
    assert container("orders", state=state, health=health).ready is ready


def test_find_returns_a_visible_container_and_names_the_visible_ones_otherwise(sandbox, monkeypatch):
    monkeypatch.setattr(stack, "containers", REAL_CONTAINERS)
    sandbox.compose_stdout = compose_ps([ps_row("redis", "data"), ps_row("provider", "external"), ps_row("orders", "app")])
    assert stack.find("orders").name == "stack-orders-1"
    for name in ("provider", "shipping"):  # hidden, unknown
        with pytest.raises(ToolError) as refused:
            stack.find(name)
        assert str(refused.value) == f"Unknown service '{name}'. Services you can see: orders, redis."


def test_find_with_no_visible_containers_says_none(sandbox, monkeypatch):
    monkeypatch.setattr(stack, "containers", REAL_CONTAINERS)
    with pytest.raises(ToolError) as refused:
        stack.find("orders")
    assert str(refused.value) == "Unknown service 'orders'. Services you can see: none."


def fake_docker_logs(monkeypatch, *, stdout: str = "", stderr: str = "", returncode: int = 0) -> list:
    """Make `docker logs` (run by stack.console_lines through subprocess.run) answer this; returns its calls."""
    calls = []

    def run(cmd, **options):
        calls.append((cmd, options))
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    monkeypatch.setattr(stack.subprocess, "run", run)
    return calls


def test_console_lines_merges_both_streams_by_time_and_keeps_the_last_n(monkeypatch):
    calls = fake_docker_logs(
        monkeypatch,
        stdout=(
            "2026-12-11T13:59:01.000000001Z Ready to accept connections tcp\n"
            "2026-12-11T13:59:03.500000000Z Background saving started by pid 21\n"
        ),
        stderr=(
            "2026-12-11T13:59:00.000000000Z WARNING Memory overcommit must be enabled!\n"
            "2026-12-11T13:59:02.000000000Z 1 changes in 60 seconds. Saving...\n"
            "2026-12-11T13:59:04.000000000Z Background saving terminated with success\n"
        ),
    )
    assert REAL_CONSOLE_LINES(container("redis", role="data"), 3) == [
        (NOW - 58, "1 changes in 60 seconds. Saving..."),
        (NOW - 56.5, "Background saving started by pid 21"),
        (NOW - 56, "Background saving terminated with success"),
    ]
    assert calls == [
        (
            ["docker", "logs", "--tail", "3", "--timestamps", "stack-redis-1"],
            {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace"},
        )
    ]


def test_console_lines_reports_a_docker_logs_failure(monkeypatch):
    fake_docker_logs(monkeypatch, returncode=1, stderr="Error response from daemon: No such container: stack-redis-1\n")
    with pytest.raises(ToolError) as refused:
        REAL_CONSOLE_LINES(container("redis", role="data"), 40)
    assert str(refused.value) == "docker logs failed for redis: Error response from daemon: No such container: stack-redis-1"


# ------------------------------------------------------------------ the tool list


@pytest.mark.anyio
async def test_annotations_tell_clients_which_tools_change_the_stack():
    async with Client(server.mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert sorted(tools) == sorted(READ_ONLY_TOOLS + GATED_TOOLS)
    for name in READ_ONLY_TOOLS:
        assert tools[name].annotations.read_only_hint is True, name
    for name in GATED_TOOLS:
        assert tools[name].annotations.read_only_hint is False, name
    assert {name: tools[name].annotations.destructive_hint for name in GATED_TOOLS} == {
        "restart_service": True,
        "start_service": False,
        "rollback_service": True,
        "update_config": True,
    }


@pytest.mark.anyio
async def test_the_approval_is_never_an_argument_the_model_fills_in():
    async with Client(server.mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert {name: sorted(tools[name].input_schema["properties"]) for name in GATED_TOOLS} == {
        "restart_service": ["reason", "service"],
        "start_service": ["reason", "service"],
        "rollback_service": ["reason", "service"],
        "update_config": ["key", "reason", "service", "value"],
    }


# ------------------------------------------------------------------ list_containers


@pytest.mark.anyio
async def test_list_containers_shows_state_times_image_and_restarts(sandbox):
    sandbox.containers = [
        container("orders", image="oncall-shop:1.1.0", started_at=NOW - 3600, restarts=2),
        container("postgres", role="data", health="", image="postgres:16", started_at=None),
        container(
            "redis",
            role="data",
            state="exited",
            health="",
            image="redis:7",
            exit_code=1,
            started_at=NOW - 7200,
            finished_at=NOW - 120,
        ),
    ]
    r = await call("list_containers")
    assert not r.is_error
    assert text(r) == (
        "Containers (app services and data stores):\n"
        "  orders (app): running (healthy), up since 13:00:00Z (1h00m ago), image oncall-shop:1.1.0, 2 restarts\n"
        "  postgres (data): running, image postgres:16, 0 restarts\n"
        "  redis (data): EXITED (EXIT CODE 1) at 13:58:00Z (2m00s ago), image redis:7, 0 restarts"
    )
    assert r.structured_content == {
        "containers": [
            {
                "service": "orders",
                "role": "app",
                "state": "running",
                "health": "healthy",
                "image": "oncall-shop:1.1.0",
                "exit_code": None,
                "started_at": NOW - 3600,
                "finished_at": None,
                "restarts": 2,
            },
            {
                "service": "postgres",
                "role": "data",
                "state": "running",
                "health": "",
                "image": "postgres:16",
                "exit_code": None,
                "started_at": None,
                "finished_at": None,
                "restarts": 0,
            },
            {
                "service": "redis",
                "role": "data",
                "state": "exited",
                "health": "",
                "image": "redis:7",
                "exit_code": 1,
                "started_at": NOW - 7200,
                "finished_at": NOW - 120,
                "restarts": 0,
            },
        ]
    }


@pytest.mark.anyio
async def test_list_containers_with_none_asks_whether_the_stack_is_up(sandbox):
    r = await call("list_containers")
    assert (r.is_error, text(r)) == (False, "Containers (app services and data stores):\n  none found. Is the stack up?")
    assert r.structured_content == {"containers": []}


@pytest.mark.anyio
async def test_list_containers_through_docker_never_shows_hidden_containers(sandbox, monkeypatch):
    """Through the real stack.containers(): what compose and docker inspect report reaches the tool,
    and the provider, the load generator and the monitoring stack never do."""
    monkeypatch.setattr(stack, "containers", REAL_CONTAINERS)
    sandbox.compose_stdout = compose_ps(
        [
            ps_row("provider", "external"),
            ps_row("redis", "data", state="exited", exit_code=137, image="redis:7"),
            ps_row("loadgen", "traffic"),
            ps_row("orders", "app", health="healthy", image="oncall-shop:1.1.0"),
            ps_row("grafana", "observability"),
        ]
    )
    sandbox.inspect_stdout = (
        "/stack-redis-1|2026-12-11T12:00:00Z|2026-12-11T13:58:00Z|0\n/stack-orders-1|2026-12-11T13:00:00Z|{}|3\n".format(
            ZERO_TIME
        )
    )
    r = await call("list_containers")
    assert (r.is_error, text(r)) == (
        False,
        "Containers (app services and data stores):\n"
        "  orders (app): running (healthy), up since 13:00:00Z (1h00m ago), image oncall-shop:1.1.0, 3 restarts\n"
        "  redis (data): EXITED (EXIT CODE 137) at 13:58:00Z (2m00s ago), image redis:7, 0 restarts",
    )
    assert [c["service"] for c in r.structured_content["containers"]] == ["orders", "redis"]


# ------------------------------------------------------------------ recent_changes

# Not in time order, to show that the tool sorts.
CHANGE_LOG = [
    deploy("1.0.0", "1.1.0", note="promo codes", ago=600),
    deploy("1.0.0", "1.1.0", service="inventory", ago=10800),
    {"ts": iso(120), "kind": "restart", "service": "orders", "actor": "oncall-agent", "note": "connection pool exhausted"},
    {
        "ts": iso(1800),
        "kind": "config",
        "service": "payments",
        "actor": "config-pipeline",
        "key": "PAYMENT_PROVIDER_TIMEOUT_MS",
        "before": None,
        "after": "50",
        "note": "tighter timeouts",
    },
    {"ts": "around noon", "kind": "restart", "service": "orders", "actor": "someone"},  # no usable time: skipped
    {"ts": iso(60), "kind": "start", "service": "redis"},  # no actor
]
START_LINE = "  13:59:00Z (1m00s ago) start redis, by unknown"
RESTART_LINE = '  13:58:00Z (2m00s ago) restart orders, by oncall-agent: "connection pool exhausted"'
DEPLOY_LINE = '  13:50:00Z (10m00s ago) deploy orders 1.0.0 -> 1.1.0, by release-bot: "promo codes"'
CONFIG_LINE = (
    "  13:30:00Z (30m00s ago) config payments PAYMENT_PROVIDER_TIMEOUT_MS: (default) -> 50, "
    'by config-pipeline: "tighter timeouts"'
)
OLD_DEPLOY_LINE = "  11:00:00Z (3h00m ago) deploy inventory 1.0.0 -> 1.1.0, by release-bot"


@pytest.mark.anyio
async def test_recent_changes_lists_the_last_two_hours_newest_first(sandbox):
    write_changes(*CHANGE_LOG)
    r = await call("recent_changes")
    assert not r.is_error
    assert text(r) == "\n".join(
        ["Changes in the last 120m, newest first:", START_LINE, RESTART_LINE, DEPLOY_LINE, CONFIG_LINE]
    )
    nothing = {"actor": None, "key": None, "before": None, "after": None, "note": None}
    assert r.structured_content == {
        "window_minutes": 120,
        "changes": [
            {**nothing, "ts": NOW - 60, "kind": "start", "service": "redis"},
            {
                **nothing,
                "ts": NOW - 120,
                "kind": "restart",
                "service": "orders",
                "actor": "oncall-agent",
                "note": "connection pool exhausted",
            },
            {
                **nothing,
                "ts": NOW - 600,
                "kind": "deploy",
                "service": "orders",
                "actor": "release-bot",
                "before": "1.0.0",
                "after": "1.1.0",
                "note": "promo codes",
            },
            {
                "ts": NOW - 1800,
                "kind": "config",
                "service": "payments",
                "actor": "config-pipeline",
                "key": "PAYMENT_PROVIDER_TIMEOUT_MS",
                "before": None,
                "after": "50",
                "note": "tighter timeouts",
            },
        ],
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("minutes", "lines"),
    [
        (5, [START_LINE, RESTART_LINE]),
        (29, [START_LINE, RESTART_LINE, DEPLOY_LINE]),
        (30, [START_LINE, RESTART_LINE, DEPLOY_LINE, CONFIG_LINE]),  # the config change is exactly 30m old
        (1440, [START_LINE, RESTART_LINE, DEPLOY_LINE, CONFIG_LINE, OLD_DEPLOY_LINE]),
    ],
)
async def test_recent_changes_looks_back_the_given_minutes(sandbox, minutes, lines):
    write_changes(*CHANGE_LOG)
    r = await call("recent_changes", {"minutes": minutes})
    assert text(r) == "\n".join([f"Changes in the last {minutes}m, newest first:", *lines])
    assert r.structured_content["window_minutes"] == minutes
    assert len(r.structured_content["changes"]) == len(lines)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("service", "lines"), [("orders", [RESTART_LINE, DEPLOY_LINE]), (" payments ", [CONFIG_LINE])]
)
async def test_recent_changes_can_keep_to_one_service(sandbox, service, lines):
    write_changes(*CHANGE_LOG)
    r = await call("recent_changes", {"service": service})
    assert text(r) == "\n".join([f"Changes to {service.strip()} in the last 120m, newest first:", *lines])
    assert {change["service"] for change in r.structured_content["changes"]} == {service.strip()}


@pytest.mark.anyio
async def test_recent_changes_says_so_when_nothing_changed(sandbox):
    r = await call("recent_changes")  # no change log at all
    assert (r.is_error, text(r)) == (False, "No deploys, config changes or on-call actions in the last 120m.")
    assert r.structured_content == {"window_minutes": 120, "changes": []}

    write_changes(*CHANGE_LOG)
    r = await call("recent_changes", {"minutes": 5, "service": "payments"})
    assert (r.is_error, text(r)) == (False, "No deploys, config changes or on-call actions to payments in the last 5m.")
    assert r.structured_content == {"window_minutes": 5, "changes": []}


@pytest.mark.anyio
async def test_recent_changes_shows_a_reset_to_the_default(sandbox):
    write_changes(
        {
            "ts": iso(300),
            "kind": "config",
            "service": "payments",
            "actor": "oncall-agent",
            "key": "PAYMENT_PROVIDER_TIMEOUT_MS",
            "before": "50",
            "after": None,
            "note": "back to normal",
        }
    )
    r = await call("recent_changes")
    assert text(r) == (
        "Changes in the last 120m, newest first:\n"
        '  13:55:00Z (5m00s ago) config payments PAYMENT_PROVIDER_TIMEOUT_MS: 50 -> (default), by oncall-agent: "back to normal"'
    )


@pytest.mark.anyio
@pytest.mark.parametrize(("minutes", "complaint"), [(0, "greater than or equal to 1"), (1441, "less than or equal to 1440")])
async def test_recent_changes_refuses_a_window_out_of_range(sandbox, minutes, complaint):
    r = await call("recent_changes", {"minutes": minutes})
    assert r.is_error
    assert text(r).startswith("Error executing tool recent_changes: 1 validation error")
    assert complaint in text(r)


# ------------------------------------------------------------------ get_config


@pytest.mark.anyio
async def test_get_config_shows_version_releases_and_settings_and_hides_other_overrides(sandbox):
    run_versions(orders="1.1.0")
    core.write_env(core.service_env_path("orders"), {"DB_POOL_SIZE": "20", "DATABASE_URL": SECRET_URL})
    r = await call("get_config", {"service": "orders"})
    assert not r.is_error
    assert text(r) == (
        "orders runs version 1.1.0 (releases available: 1.0.0, 1.1.0).\n"
        "Settings you can change:\n"
        "  DB_POOL_SIZE = 20 (changed from the default 5): Postgres connections each process keeps in its pool.\n"
        "  DB_POOL_TIMEOUT_S = 2 (the default): Seconds a request waits for a free pool connection before it fails.\n"
        "Other overrides, values hidden: DATABASE_URL"
    )
    assert r.structured_content == {
        "service": "orders",
        "version": "1.1.0",
        "releases": ["1.0.0", "1.1.0"],
        "settings": [
            {
                "key": "DB_POOL_SIZE",
                "value": "20",
                "default": "5",
                "overridden": True,
                "description": "Postgres connections each process keeps in its pool.",
            },
            {
                "key": "DB_POOL_TIMEOUT_S",
                "value": "2",
                "default": "2",
                "overridden": False,
                "description": "Seconds a request waits for a free pool connection before it fails.",
            },
        ],
        "other_overrides": ["DATABASE_URL"],
    }
    assert "s3cr3t" not in text(r) + json.dumps(r.structured_content)


@pytest.mark.anyio
async def test_get_config_of_a_service_without_settings_at_the_default_version(sandbox):
    r = await call("get_config", {"service": "gateway"})
    assert text(r) == (
        "gateway runs version 1.0.0 (releases available: 1.0.0, 1.1.0).\ngateway has no settings you can change."
    )
    assert r.structured_content == {
        "service": "gateway",
        "version": "1.0.0",
        "releases": ["1.0.0", "1.1.0"],
        "settings": [],
        "other_overrides": [],
    }


@pytest.mark.anyio
async def test_get_config_refuses_a_data_store(sandbox):
    r = await call("get_config", {"service": "redis"})
    assert (r.is_error, text(r)) == (True, error("get_config", f"'redis' is not an app service. {APP_SERVICES}"))


# ------------------------------------------------------------------ container_logs


@pytest.mark.anyio
async def test_container_logs_shows_the_last_lines_with_their_times(sandbox):
    sandbox.containers = [container("orders"), container("redis", role="data", image="redis:7")]
    sandbox.console = [(None, "a line without a time"), (NOW - 5, "Ready to accept connections tcp"), (NOW - 1, "x" * 400)]
    r = await call("container_logs", {"service": "redis", "lines": 3})
    lines = ["? a line without a time", "13:59:55Z Ready to accept connections tcp", "13:59:59Z " + "x" * 300]
    assert (r.is_error, text(r)) == (False, "\n".join(["Last 3 console lines of redis (running (healthy)):", *lines]))
    assert r.structured_content == {"service": "redis", "state": "running (healthy)", "lines": lines}
    assert sandbox.console_calls == [("redis", 3)]


@pytest.mark.anyio
async def test_container_logs_of_a_silent_stopped_container(sandbox):
    sandbox.containers = [container("redis", role="data", state="exited", health="", exit_code=1)]
    r = await call("container_logs", {"service": "redis"})
    assert (r.is_error, text(r)) == (False, "redis (exited (exit code 1)) wrote nothing yet.")
    assert r.structured_content == {"service": "redis", "state": "exited (exit code 1)", "lines": []}
    assert sandbox.console_calls == [("redis", 40)]  # the default


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arguments", "complaint"),
    [
        ({"service": "provider"}, "Unknown service 'provider'. Services you can see: orders, redis."),
        ({"service": "redis", "lines": 0}, "greater than or equal to 1"),
        ({"service": "redis", "lines": 201}, "less than or equal to 200"),
    ],
)
async def test_container_logs_refuses_bad_requests(sandbox, arguments, complaint):
    sandbox.containers = [container("orders"), container("redis", role="data")]
    r = await call("container_logs", arguments)
    assert r.is_error
    assert text(r).startswith("Error executing tool container_logs: ")
    assert complaint in text(r)
    assert sandbox.console_calls == []


# ------------------------------------------------------------------ approval gates

UNRESOLVED = "Resolver for parameter 'approval' could not resolve: elicitation was "
RESOLVERS = {
    "restart_service": "confirm_restart",
    "start_service": "confirm_start",
    "rollback_service": "confirm_rollback",
    "update_config": "confirm_config",
}
NOT_APPROVED = {  # what each tool says it did not do when the human answers "no"
    "restart_service": "restart orders",
    "start_service": "start redis",
    "rollback_service": "roll back orders",
    "update_config": "change PAYMENT_PROVIDER_TIMEOUT_MS on payments",
}


@pytest.mark.anyio
@pytest.mark.parametrize("tool", GATED_TOOLS)
@pytest.mark.parametrize(
    ("action", "approve", "refusal"),
    [
        pytest.param("decline", True, UNRESOLVED + "decline", id="declined"),
        pytest.param("cancel", True, UNRESOLVED + "cancel", id="cancelled"),
        pytest.param("accept", False, "Not done: the human did not approve ({}).", id="approve-false"),
        # A client that accepts the form without ticking "approve" has not approved anything.
        pytest.param(
            "accept",
            None,
            "Resolver 'mcp_servers.infra.server:{resolver}' received an accepted elicitation whose content does "
            "not match the requested schema",
            id="empty-form",
        ),
    ],
)
async def test_without_approval_a_gated_tool_changes_nothing(sandbox, tool, action, approve, refusal):
    stage_shop(sandbox)
    before = state_files(sandbox)
    human = Human(action, approve)
    r = await call(tool, GATED_CALLS[tool], human)
    assert r.is_error
    assert text(r) == error(tool, refusal.format(NOT_APPROVED[tool], resolver=RESOLVERS[tool]))
    assert human.questions == [QUESTIONS[tool]]
    assert sandbox.compose_calls == []
    assert state_files(sandbox) == before  # deploy.env, the change log and payments.env untouched


@pytest.mark.anyio
async def test_an_approval_in_the_arguments_does_not_skip_the_human(sandbox):
    stage_shop(sandbox)
    before = state_files(sandbox)
    human = Human("decline")
    r = await call("restart_service", {**GATED_CALLS["restart_service"], "approval": {"approve": True}}, human)
    assert (r.is_error, text(r)) == (True, error("restart_service", UNRESOLVED + "decline"))
    assert human.questions == [QUESTIONS["restart_service"]]
    assert sandbox.compose_calls == []
    assert state_files(sandbox) == before


@pytest.mark.anyio
@pytest.mark.parametrize("tool", GATED_TOOLS)
async def test_a_client_that_cannot_ask_a_human_changes_nothing(sandbox, tool):
    stage_shop(sandbox)
    before = state_files(sandbox)
    async with Client(server.mcp) as client:  # no elicitation callback
        with pytest.raises(MCPError, match="elicitation capability"):
            await client.call_tool(tool, GATED_CALLS[tool])
    assert sandbox.compose_calls == []
    assert state_files(sandbox) == before


@pytest.mark.anyio
@pytest.mark.parametrize(("service", "reason"), [("orders", "connection pool exhausted"), ("postgres", "too many connections")])
async def test_an_approved_restart_restarts_the_container_and_records_it(sandbox, service, reason):
    stage_shop(sandbox)
    human = Human()
    r = await call("restart_service", {"service": service, "reason": reason}, human)
    summary = f"Restarted {service}. {service} is running (healthy) after 0s. Recorded in the change log by oncall-agent."
    assert (r.is_error, text(r)) == (False, summary)
    assert r.structured_content == {
        "action": "restart",
        "service": service,
        "summary": summary,
        "state": "running (healthy)",
        "ready": True,
        "waited_s": 0.0,
    }
    assert human.questions == [f"Restart {service} (now running (healthy))? The on-call agent's reason: {reason}"]
    assert sandbox.compose_calls == [(("restart", service), {})]
    assert core.read_changes() == [
        STAGED_DEPLOY,
        {"ts": NOW_ISO, "kind": "restart", "service": service, "actor": "oncall-agent", "note": reason},
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["restart_service", "start_service"])
async def test_restart_and_start_refuse_a_service_they_cannot_see_without_asking(sandbox, tool):
    stage_shop(sandbox)
    human = Human()
    r = await call(tool, {"service": "provider", "reason": "the provider is slow"}, human)
    assert (r.is_error, text(r)) == (
        True,
        error(tool, "Unknown service 'provider'. Services you can see: orders, payments, postgres, redis."),
    )
    assert human.questions == []
    assert sandbox.compose_calls == []


@pytest.mark.anyio
async def test_a_container_of_another_role_cannot_be_restarted(sandbox, monkeypatch):
    """Through the real stack.containers(): the payment provider runs in compose, but is hidden."""
    monkeypatch.setattr(stack, "containers", REAL_CONTAINERS)
    sandbox.compose_stdout = compose_ps(
        [ps_row("orders", "app", health="healthy"), ps_row("provider", "external"), ps_row("grafana", "observability")]
    )
    human = Human()
    r = await call("restart_service", {"service": "provider", "reason": "the provider is slow"}, human)
    assert (r.is_error, text(r)) == (
        True,
        error("restart_service", "Unknown service 'provider'. Services you can see: orders."),
    )
    assert human.questions == []
    assert sandbox.compose_calls == [(("ps", "--all", "--format", "json"), {"capture": True})]  # looked, nothing more


@pytest.mark.anyio
@pytest.mark.parametrize("health", ["healthy", "unhealthy"])
async def test_starting_a_running_container_is_refused_without_asking(sandbox, health):
    stage_shop(sandbox)
    sandbox.update("orders", health=health)
    before = state_files(sandbox)
    human = Human()
    r = await call("start_service", {"service": "orders", "reason": "make sure it runs"}, human)
    assert (r.is_error, text(r)) == (
        True,
        error("start_service", f"orders is already running (running ({health})); nothing to start."),
    )
    assert human.questions == []
    assert sandbox.compose_calls == []
    assert state_files(sandbox) == before


@pytest.mark.anyio
async def test_an_approved_start_starts_a_stopped_container_and_records_it(sandbox):
    stage_shop(sandbox)
    sandbox.on_compose = lambda args: sandbox.update("redis", state="running", health="healthy", exit_code=None, finished_at=None)
    human = Human()
    r = await call("start_service", GATED_CALLS["start_service"], human)
    summary = "Started redis. redis is running (healthy) after 0s. Recorded in the change log by oncall-agent."
    assert (r.is_error, text(r)) == (False, summary)
    assert r.structured_content == {
        "action": "start",
        "service": "redis",
        "summary": summary,
        "state": "running (healthy)",
        "ready": True,
        "waited_s": 0.0,
    }
    assert human.questions == [QUESTIONS["start_service"]]
    assert sandbox.compose_calls == [(("start", "redis"), {})]
    assert core.read_changes() == [
        STAGED_DEPLOY,
        {"ts": NOW_ISO, "kind": "start", "service": "redis", "actor": "oncall-agent", "note": "redis is down"},
    ]


# ------------------------------------------------------------------ rollback rules

NO_DEPLOY_TO_UNDO = "orders runs {} and the change log has no deploy of it to undo; nothing to roll back."
NOT_AN_UPGRADE = (
    "orders runs {0}, and its latest deploy ({1} -> {0}) was not an upgrade, so there is nothing to roll back."
)


@pytest.mark.parametrize(
    ("version", "changes", "message"),
    [
        pytest.param("1.0.0", [], NO_DEPLOY_TO_UNDO.format("1.0.0"), id="empty-log"),
        pytest.param(
            "1.0.0", [deploy("1.0.0", "1.1.0", service="payments")], NO_DEPLOY_TO_UNDO.format("1.0.0"), id="other-service"
        ),
        pytest.param("1.0.0", [deploy("1.0.0", "1.1.0")], NO_DEPLOY_TO_UNDO.format("1.0.0"), id="deploy-env-disagrees"),
        pytest.param("1.1.0", [deploy(None, "1.1.0")], NO_DEPLOY_TO_UNDO.format("1.1.0"), id="no-before"),
        pytest.param(
            "1.0.0",
            [deploy("1.0.0", "1.1.0", ago=1200), deploy("1.1.0", "1.0.0", actor="oncall-agent", note="rollback: errors")],
            NOT_AN_UPGRADE.format("1.0.0", "1.1.0"),
            id="latest-deploy-was-a-rollback",
        ),
        pytest.param("1.1.0", [deploy("1.1.0", "1.1.0")], NOT_AN_UPGRADE.format("1.1.0", "1.1.0"), id="redeploy"),
    ],
)
def test_rollback_target_refuses_when_there_is_no_upgrade_to_undo(version, changes, message):
    run_versions(orders=version)
    write_changes(*changes)
    with pytest.raises(ToolError) as refused:
        server.rollback_target("orders")
    assert str(refused.value) == message


@pytest.mark.parametrize(
    ("version", "changes", "target"),
    [
        pytest.param("1.1.0", [deploy("1.0.0", "1.1.0")], ("1.1.0", "1.0.0"), id="after-an-upgrade"),
        pytest.param(
            "1.1.0",
            [
                deploy("1.0.0", "1.1.0", ago=900),
                {
                    "ts": iso(600),
                    "kind": "config",
                    "service": "orders",
                    "actor": "config-pipeline",
                    "key": "DB_POOL_SIZE",
                    "before": None,
                    "after": "9",
                },
                {"ts": iso(300), "kind": "restart", "service": "orders", "actor": "oncall-agent"},
                deploy("1.1.0", "1.0.0", service="payments", ago=100),
            ],
            ("1.1.0", "1.0.0"),
            id="only-its-own-deploys-count",
        ),
        pytest.param(
            "1.1.0",
            [deploy("1.0.0", "1.1.0", ago=1800), deploy("1.1.0", "1.0.0", ago=1200), deploy("1.0.0", "1.1.0", ago=600)],
            ("1.1.0", "1.0.0"),
            id="upgraded-again-after-a-rollback",
        ),
        pytest.param("1.10.0", [deploy("1.9.0", "1.10.0")], ("1.10.0", "1.9.0"), id="releases-compare-as-numbers"),
    ],
)
def test_rollback_target_undoes_the_latest_upgrade(version, changes, target):
    run_versions(orders=version)
    write_changes(*changes)
    assert server.rollback_target("orders") == target


@pytest.mark.anyio
async def test_a_rollback_after_a_rollback_is_refused_without_asking(sandbox):
    """The regression test for the accidental roll-forward: orders was upgraded to 1.1.0 and rolled
    back to 1.0.0. Undoing that rollback would bring 1.1.0 back, so even a client that approves
    everything must be refused, and the human never asked."""
    sandbox.containers = [container("orders")]
    run_versions(orders="1.0.0")
    write_changes(
        deploy("1.0.0", "1.1.0", note="promo codes", ago=1200),
        deploy("1.1.0", "1.0.0", actor="oncall-agent", note="rollback: checkout errors", ago=600),
    )
    before = state_files(sandbox)
    human = Human()
    r = await call("rollback_service", {"service": "orders", "reason": "checkout still failing"}, human)
    assert (r.is_error, text(r)) == (True, error("rollback_service", NOT_AN_UPGRADE.format("1.0.0", "1.1.0")))
    assert human.questions == []
    assert sandbox.compose_calls == []
    assert state_files(sandbox) == before
    assert core.current_version("orders") == "1.0.0"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("service", "message"),
    [
        pytest.param("orders", NO_DEPLOY_TO_UNDO.format("1.0.0"), id="no-deploy"),
        pytest.param("redis", f"'redis' is not an app service. {APP_SERVICES}", id="data-store"),
    ],
)
async def test_rollback_is_refused_without_asking(sandbox, service, message):
    sandbox.containers = [container("orders"), container("redis", role="data")]
    human = Human()
    r = await call("rollback_service", {"service": service, "reason": "errors"}, human)
    assert (r.is_error, text(r)) == (True, error("rollback_service", message))
    assert human.questions == []
    assert sandbox.compose_calls == []
    assert state_files(sandbox) == {}  # nothing written


@pytest.mark.anyio
async def test_an_approved_rollback_deploys_the_previous_release_and_records_it(sandbox):
    stage_shop(sandbox)
    human = Human()
    r = await call("rollback_service", GATED_CALLS["rollback_service"], human)
    summary = (
        "Rolled back orders from 1.1.0 to 1.0.0. orders is running (healthy) after 0s. "
        "Recorded in the change log by oncall-agent."
    )
    assert (r.is_error, text(r)) == (False, summary)
    assert r.structured_content == {
        "action": "rollback",
        "service": "orders",
        "summary": summary,
        "state": "running (healthy)",
        "ready": True,
        "waited_s": 0.0,
    }
    assert human.questions == [QUESTIONS["rollback_service"]]
    assert core.read_env(core.DEPLOY_ENV) == {"ORDERS_VERSION": "1.0.0"}
    assert sandbox.compose_calls == [(("up", "-d", "--no-deps", "orders"), {})]
    assert core.read_changes() == [
        STAGED_DEPLOY,
        {
            "ts": NOW_ISO,
            "kind": "deploy",
            "service": "orders",
            "actor": "oncall-agent",
            "before": "1.1.0",
            "after": "1.0.0",
            "note": "rollback: checkout errors since the 1.1.0 deploy",
        },
    ]


@pytest.mark.anyio
async def test_a_client_that_approves_everything_cannot_roll_forward(sandbox):
    stage_shop(sandbox)
    human = Human()
    async with Client(server.mcp, elicitation_callback=human) as client:
        first = await client.call_tool("rollback_service", GATED_CALLS["rollback_service"])
        second = await client.call_tool("rollback_service", GATED_CALLS["rollback_service"])
    assert not first.is_error
    assert (second.is_error, text(second)) == (True, error("rollback_service", NOT_AN_UPGRADE.format("1.0.0", "1.1.0")))
    assert human.questions == [QUESTIONS["rollback_service"]]  # asked once, for the first
    assert core.current_version("orders") == "1.0.0"
    assert sandbox.compose_calls == [(("up", "-d", "--no-deps", "orders"), {})]


@pytest.mark.anyio
async def test_a_rollback_done_elsewhere_while_the_human_decides_is_not_undone(sandbox):
    """The human approves "1.1.0 to 1.0.0", but before the answer arrives someone else has already
    rolled orders back. Carrying out the approval now would roll orders forward to 1.1.0."""
    stage_shop(sandbox)

    def someone_rolls_back() -> None:
        core.deploy("orders", "1.0.0", actor="release-bot", note="manual rollback")

    human = Human(meanwhile=someone_rolls_back)
    r = await call("rollback_service", GATED_CALLS["rollback_service"], human)
    assert (r.is_error, text(r)) == (True, error("rollback_service", NOT_AN_UPGRADE.format("1.0.0", "1.1.0")))
    assert human.questions == [QUESTIONS["rollback_service"]]
    assert core.current_version("orders") == "1.0.0"
    assert sandbox.compose_calls == [(("up", "-d", "--no-deps", "orders"), {})]  # only the other rollback
    assert [(e["actor"], e["before"], e["after"]) for e in core.read_changes()] == [
        ("release-bot", "1.0.0", "1.1.0"),
        ("release-bot", "1.1.0", "1.0.0"),
    ]


@pytest.mark.anyio
async def test_an_approval_covers_one_call_only(sandbox):
    """In one session, a second restart is asked about again; approving the first approves nothing else."""
    stage_shop(sandbox)
    answers = iter([True, False])
    questions = []

    async def human(context: Any, params: Any) -> ElicitResult:
        questions.append(params.message)
        return ElicitResult(action="accept", content={"approve": next(answers)})

    async with Client(server.mcp, elicitation_callback=human) as client:
        first = await client.call_tool("restart_service", GATED_CALLS["restart_service"])
        second = await client.call_tool("restart_service", GATED_CALLS["restart_service"])
    assert not first.is_error
    assert (second.is_error, text(second)) == (
        True,
        error("restart_service", "Not done: the human did not approve (restart orders)."),
    )
    assert questions == [QUESTIONS["restart_service"]] * 2
    assert sandbox.compose_calls == [(("restart", "orders"), {})]
    assert [e["kind"] for e in core.read_changes()] == ["deploy", "restart"]


@pytest.mark.anyio
async def test_a_service_name_with_spaces_is_acted_on_by_its_real_name(sandbox):
    stage_shop(sandbox)
    human = Human()
    r = await call("restart_service", {"service": "  orders ", "reason": "connection pool exhausted"}, human)
    assert not r.is_error
    assert human.questions == [QUESTIONS["restart_service"]]
    assert sandbox.compose_calls == [(("restart", "orders"), {})]
    assert core.read_changes()[-1]["service"] == "orders"


# ------------------------------------------------------------------ update_config

ORDERS_SETTINGS = "Settings you can change on orders: DB_POOL_SIZE, DB_POOL_TIMEOUT_S."
PAYMENTS_SETTINGS = "Settings you can change on payments: PAYMENT_PROVIDER_TIMEOUT_MS."


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("service", "key", "value", "message"),
    [
        ("orders", "MAX_THREADS", "4", f"orders has no setting 'MAX_THREADS'. {ORDERS_SETTINGS}"),
        ("orders", "DATABASE_URL", "postgresql://elsewhere", f"orders has no setting 'DATABASE_URL'. {ORDERS_SETTINGS}"),
        ("payments", "DB_POOL_SIZE", "10", f"payments has no setting 'DB_POOL_SIZE'. {PAYMENTS_SETTINGS}"),
        ("gateway", "DB_POOL_SIZE", "10", "gateway has no setting 'DB_POOL_SIZE'. Settings you can change on gateway: none."),
        ("redis", "MAXMEMORY", "1gb", f"'redis' is not an app service. {APP_SERVICES}"),
        ("orders", "DB_POOL_SIZE", "lots", "DB_POOL_SIZE expected a whole number, got 'lots'"),
        ("orders", "DB_POOL_SIZE", "2.5", "DB_POOL_SIZE expected a whole number, got '2.5'"),
        ("orders", "DB_POOL_TIMEOUT_S", "soon", "DB_POOL_TIMEOUT_S expected a number, got 'soon'"),
        ("orders", "DB_POOL_SIZE", "0", "DB_POOL_SIZE must be between 1 and 50, got '0'"),
        ("orders", "DB_POOL_SIZE", "51", "DB_POOL_SIZE must be between 1 and 50, got '51'"),
        ("orders", "DB_POOL_TIMEOUT_S", "0.05", "DB_POOL_TIMEOUT_S must be between 0.1 and 30, got '0.05'"),
        ("orders", "DB_POOL_TIMEOUT_S", "nan", "DB_POOL_TIMEOUT_S must be between 0.1 and 30, got 'nan'"),
        ("payments", "PAYMENT_PROVIDER_TIMEOUT_MS", "5", "PAYMENT_PROVIDER_TIMEOUT_MS must be between 10 and 30000, got '5'"),
    ],
)
async def test_update_config_refuses_a_bad_request_without_asking(sandbox, service, key, value, message):
    stage_shop(sandbox)
    before = state_files(sandbox)
    human = Human()
    r = await call("update_config", {"service": service, "key": key, "value": value, "reason": "tuning"}, human)
    assert (r.is_error, text(r)) == (True, error("update_config", message))
    assert human.questions == []
    assert sandbox.compose_calls == []
    assert state_files(sandbox) == before


ALREADY_10 = "DB_POOL_SIZE on orders is already 10; nothing to change."
ALREADY_DEFAULT = "DB_POOL_SIZE on orders is already at its default (5); nothing to change."


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("overrides", "value", "message"),
    [
        pytest.param({"DB_POOL_SIZE": "10"}, "10", ALREADY_10, id="same-value"),
        pytest.param({"DB_POOL_SIZE": "10"}, " 010 ", ALREADY_10, id="same-value-written-differently"),
        pytest.param({}, "", ALREADY_DEFAULT, id="empty-at-default"),
        pytest.param({}, "default", ALREADY_DEFAULT, id="default-at-default"),
    ],
)
async def test_update_config_refuses_a_no_op_without_asking(sandbox, overrides, value, message):
    stage_shop(sandbox)
    core.write_env(core.service_env_path("orders"), overrides)
    before = state_files(sandbox)
    human = Human()
    arguments = {"service": "orders", "key": "DB_POOL_SIZE", "value": value, "reason": "tuning"}
    r = await call("update_config", arguments, human)
    assert (r.is_error, text(r)) == (True, error("update_config", message))
    assert human.questions == []
    assert sandbox.compose_calls == []
    assert state_files(sandbox) == before


@pytest.mark.anyio
async def test_an_approved_setting_change_writes_the_override_and_records_it(sandbox):
    stage_shop(sandbox)
    human = Human()
    r = await call("update_config", GATED_CALLS["update_config"], human)
    summary = (
        "Set PAYMENT_PROVIDER_TIMEOUT_MS on payments from the default 2000 to 5000. payments is running (healthy) "
        "after 0s. Recorded in the change log by oncall-agent."
    )
    assert (r.is_error, text(r)) == (False, summary)
    assert r.structured_content == {
        "action": "config",
        "service": "payments",
        "summary": summary,
        "state": "running (healthy)",
        "ready": True,
        "waited_s": 0.0,
    }
    assert human.questions == [QUESTIONS["update_config"]]
    assert core.current_config("payments") == {"DATABASE_URL": SECRET_URL, "PAYMENT_PROVIDER_TIMEOUT_MS": "5000"}
    assert sandbox.compose_calls == [(("up", "-d", "--no-deps", "--force-recreate", "payments"), {})]
    assert core.read_changes() == [
        STAGED_DEPLOY,
        {
            "ts": NOW_ISO,
            "kind": "config",
            "service": "payments",
            "actor": "oncall-agent",
            "key": "PAYMENT_PROVIDER_TIMEOUT_MS",
            "before": None,
            "after": "5000",
            "note": "the provider is slow",
        },
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["", "default"])
async def test_an_empty_value_or_default_resets_a_setting(sandbox, value):
    stage_shop(sandbox)
    core.write_env(core.service_env_path("payments"), {"DATABASE_URL": SECRET_URL, "PAYMENT_PROVIDER_TIMEOUT_MS": "50"})
    human = Human()
    arguments = {"service": "payments", "key": "payment_provider_timeout_ms", "value": value, "reason": "back to normal"}
    r = await call("update_config", arguments, human)
    summary = (
        "Set PAYMENT_PROVIDER_TIMEOUT_MS on payments from 50 to the default 2000. payments is running (healthy) "
        "after 0s. Recorded in the change log by oncall-agent."
    )
    assert (r.is_error, text(r)) == (False, summary)
    assert human.questions == [
        "Change PAYMENT_PROVIDER_TIMEOUT_MS on payments from 50 to the default 2000? This recreates the payments "
        "container. The on-call agent's reason: back to normal"
    ]
    assert core.current_config("payments") == {"DATABASE_URL": SECRET_URL}
    assert sandbox.compose_calls == [(("up", "-d", "--no-deps", "--force-recreate", "payments"), {})]
    assert core.read_changes()[-1] == {
        "ts": NOW_ISO,
        "kind": "config",
        "service": "payments",
        "actor": "oncall-agent",
        "key": "PAYMENT_PROVIDER_TIMEOUT_MS",
        "before": "50",
        "after": None,
        "note": "back to normal",
    }


@pytest.mark.anyio
@pytest.mark.parametrize(("key", "value"), [("DB_POOL_SIZE", "5"), ("DB_POOL_TIMEOUT_S", "2")])
async def test_setting_a_value_it_already_has_by_default_is_a_no_op(sandbox, key, value):
    stage_shop(sandbox)  # orders has no overrides: DB_POOL_SIZE is 5, DB_POOL_TIMEOUT_S is 2
    human = Human()
    r = await call("update_config", {"service": "orders", "key": key, "value": value, "reason": "make sure"}, human)
    assert human.questions == []
    assert sandbox.compose_calls == []
    assert core.current_config("orders") == {}
    assert r.is_error


# ------------------------------------------------------------------ after the action: waiting, failing


@pytest.mark.anyio
async def test_the_summary_says_when_the_container_is_not_ready_after_the_action(sandbox, monkeypatch):
    # The sandbox already sets both to 0; set here too because this test depends on it.
    monkeypatch.setattr(server, "READY_TIMEOUT_S", 0.0)
    monkeypatch.setattr(server, "POLL_S", 0.0)
    stage_shop(sandbox)
    sandbox.on_compose = lambda args: sandbox.update("orders", health="starting")
    r = await call("restart_service", GATED_CALLS["restart_service"], Human())
    summary = (
        "Restarted orders. orders is running (starting) after 0s. It is not ready yet: check list_containers and "
        "container_logs. Recorded in the change log by oncall-agent."
    )
    assert (r.is_error, text(r)) == (False, summary)
    assert r.structured_content == {
        "action": "restart",
        "service": "orders",
        "summary": summary,
        "state": "running (starting)",
        "ready": False,
        "waited_s": 0.0,
    }
    assert core.read_changes()[-1]["kind"] == "restart"  # done, and recorded


@pytest.mark.anyio
async def test_an_action_waits_for_the_container_to_become_ready_and_reports_progress(sandbox, monkeypatch):
    monkeypatch.setattr(server, "READY_TIMEOUT_S", DEFAULT_READY_TIMEOUT_S)
    sandbox.clock.step = 1.0  # each reading of the monotonic clock is a second later; POLL_S stays 0
    stage_shop(sandbox)
    sandbox.on_compose = lambda args: sandbox.script.extend(
        [sandbox.changed("orders", health="starting"), sandbox.changed("orders", health="healthy")]
    )
    progress = []

    async def on_progress(value, total, message):
        progress.append((value, total, message))

    r = await call("restart_service", GATED_CALLS["restart_service"], Human(), progress_callback=on_progress)
    summary = "Restarted orders. orders is running (healthy) after 2s. Recorded in the change log by oncall-agent."
    assert (r.is_error, text(r)) == (False, summary)
    assert (r.structured_content["ready"], r.structured_content["waited_s"]) == (True, 2.0)
    assert progress == [(1.0, DEFAULT_READY_TIMEOUT_S, "waiting for orders: running (starting)")]


@pytest.mark.anyio
async def test_waiting_for_a_container_that_never_gets_ready_stops_at_the_timeout(sandbox, monkeypatch):
    monkeypatch.setattr(server, "READY_TIMEOUT_S", 3.0)
    sandbox.clock.step = 1.0
    stage_shop(sandbox)
    sandbox.on_compose = lambda args: sandbox.update("orders", health="unhealthy")
    progress = []

    async def on_progress(value, total, message):
        progress.append((value, total, message))

    r = await call("restart_service", GATED_CALLS["restart_service"], Human(), progress_callback=on_progress)
    summary = (
        "Restarted orders. orders is running (unhealthy) after 3s. It is not ready yet: check list_containers and "
        "container_logs. Recorded in the change log by oncall-agent."
    )
    assert (r.is_error, text(r)) == (False, summary)
    assert (r.structured_content["ready"], r.structured_content["waited_s"]) == (False, 3.0)
    assert progress == [(float(n), 3.0, "waiting for orders: running (unhealthy)") for n in (1, 2)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "failure", "attempt"),
    [
        ("restart_service", "restart of orders failed", ("restart", "orders")),
        ("start_service", "start of redis failed", ("start", "redis")),
        ("rollback_service", "rollback of orders failed", ("up", "-d", "--no-deps", "orders")),
        ("update_config", "config of payments failed", ("up", "-d", "--no-deps", "--force-recreate", "payments")),
    ],
)
async def test_a_failed_action_is_reported_and_leaves_the_state_as_it_was(sandbox, tool, failure, attempt):
    stage_shop(sandbox)
    before = state_files(sandbox)
    sandbox.compose_error = "command failed (1): docker compose"
    r = await call(tool, GATED_CALLS[tool], Human())
    assert (r.is_error, text(r)) == (True, error(tool, f"{failure}: command failed (1): docker compose"))
    assert sandbox.compose_calls == [(attempt, {})]
    assert state_files(sandbox) == before  # no change recorded; deploy.env and payments.env restored
