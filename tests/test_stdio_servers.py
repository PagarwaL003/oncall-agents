"""The three MCP servers started the way an MCP host starts them: as subprocesses that speak
JSON-RPC over stdin and stdout.

Two kinds of conversation:

- through the SDK's Client and StdioServerParameters (which negotiate the 2026-07-28 protocol),
  to list and call tools;
- by hand, one JSON line at a time, with the 2025-11-25 initialize handshake most hosts still
  use. Every byte a server writes to stdout must be a protocol message, and the server must exit
  by itself, with status 0, once its stdin closes.

Nothing reaches the live stack or the network. The runbooks server reads its postmortems from a
temporary folder. The observability server's backend URLs, and DOCKER_HOST for the infra server,
point at a local port that refuses connections. The only infra tool called is get_config for
'redis', which validation refuses before anything runs.

Every process spends seconds importing the MCP SDK, so all of them start together when the
module begins, and the tests then use what was started.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import anyio
import pytest

if TYPE_CHECKING:
    from mcp import Client
    from mcp.client import IncomingMessage

ROOT = Path(__file__).resolve().parents[1]
RUNBOOKS_DIR = ROOT / "runbooks"
# The console script sits next to the interpreter in the virtual environment.
CONSOLE_SCRIPT = Path(sys.executable).with_name("oncall-observability-mcp" + (".exe" if os.name == "nt" else ""))

# Only a failing run waits this long; a passing one takes seconds per process.
READ_TIMEOUT_S = 60.0  # one request, the first included: a cold start under load can take 20 s
START_TIMEOUT_S = 120.0  # all Client sessions connected, or one background run finished
EXIT_TIMEOUT_S = 30.0  # a server's exit once its stdin closes (it takes well under a second)


class Spec(NamedTuple):
    module: str
    name: str
    tools: tuple[str, ...]
    read_only: frozenset[str]


OBSERVABILITY_TOOLS = (
    "get_alerts",
    "service_overview",
    "service_health",
    "search_logs",
    "top_error_patterns",
    "find_traces",
    "get_trace",
    "dependency_map",
    "query_promql",
)
SERVERS = {
    "runbooks": Spec(
        module="mcp_servers.runbooks",
        name="oncall-runbooks",
        tools=("search_runbooks", "get_runbook", "list_incidents", "get_postmortem", "save_postmortem"),
        read_only=frozenset({"search_runbooks", "get_runbook", "list_incidents", "get_postmortem"}),
    ),
    "infra": Spec(
        module="mcp_servers.infra",
        name="oncall-infra",
        tools=(
            "list_containers",
            "recent_changes",
            "get_config",
            "container_logs",
            "restart_service",
            "start_service",
            "rollback_service",
            "update_config",
        ),
        read_only=frozenset({"list_containers", "recent_changes", "get_config", "container_logs"}),
    ),
    "observability": Spec(
        module="oncall_observability",
        name="oncall-observability",
        tools=OBSERVABILITY_TOOLS,
        read_only=frozenset(OBSERVABILITY_TOOLS),
    ),
}


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    # Module scope, so that the Client sessions opened by `sessions` live across the module's tests.
    return "asyncio"


@pytest.fixture(scope="module")
def refused_port() -> Iterator[int]:
    """A local port that refuses connections: bound here and never listening."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


# Variables a developer's shell may carry that configure these servers or route their HTTP.
SHELL_SETTINGS = re.compile(
    r"OBS_\w+|\w+_PROXY|RUNBOOKS_DIR|POSTMORTEMS_DIR|INFRA_ACTOR|DOCKER_HOST|DOCKER_CONTEXT", re.IGNORECASE
)


def server_env(**overrides: str) -> dict[str, str]:
    """A copy of this environment (StdioServerParameters alone would pass only a few variables)
    without SHELL_SETTINGS, plus the overrides.

    PYTHONUNBUFFERED=1 sends a stray print to stdout the moment it runs, as under hosts that start
    Python unbuffered, instead of leaving it in a buffer flushed at exit. NO_PROXY=* keeps httpx
    from sending anything to a proxy (on Windows it would also read the system's proxy).
    """
    env = {key: value for key, value in os.environ.items() if not SHELL_SETTINGS.fullmatch(key)}
    env.update(PYTHONUNBUFFERED="1", NO_PROXY="*", **overrides)
    return env


def runbooks_env(postmortems: Path) -> dict[str, str]:
    """The project's runbooks; postmortems, where save_postmortem would write, in a temporary folder."""
    return server_env(POSTMORTEMS_DIR=str(postmortems))


def infra_env(port: int) -> dict[str, str]:
    """Should a docker command run after all, it fails to connect instead of reaching the live stack."""
    return server_env(DOCKER_HOST=f"tcp://127.0.0.1:{port}")


def observability_env(port: int) -> dict[str, str]:
    url = f"http://127.0.0.1:{port}"
    return server_env(OBS_PROMETHEUS_URL=url, OBS_LOKI_URL=url, OBS_JAEGER_URL=url, OBS_HTTP_TIMEOUT_S="3")


FAKE_POSTMORTEM_ID = "2026-11-30-zebra-feed-stalled-checkouts"
FAKE_POSTMORTEM = """\
---
id: 2026-11-30-zebra-feed-stalled-checkouts
date: '2026-11-30'
title: The zebra feed stalled checkouts
services: orders, payments
severity: minor
---

# The zebra feed stalled checkouts

## Summary

Checkouts waited on the zebra feed for ten minutes. Nothing else broke.
"""


@pytest.fixture(scope="module")
def postmortems(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The runbooks servers' POSTMORTEMS_DIR: a temporary folder holding one planted postmortem."""
    folder = tmp_path_factory.mktemp("postmortems")
    (folder / f"{FAKE_POSTMORTEM_ID}.md").write_text(FAKE_POSTMORTEM, encoding="utf-8")
    return folder


# Runs that need no conversation with a test: each server talked to by hand, and the console script.

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "stdio-tests", "version": "0"},
    },
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST_TOOLS = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}


@dataclass(frozen=True)
class Transcript:
    stdout: bytes  # every byte the server wrote to stdout
    returncode: int | None  # None: it was still running after its stdin closed, so it was killed
    stderr: str


def converse(
    argv: list[str], env: dict[str, str], log: Path, started: list[subprocess.Popen[bytes]]
) -> Transcript:
    """Start a server and talk to it one JSON line at a time: initialize, initialized, tools/list,
    each request after the previous reply. Then close its stdin, which is how a host stops a stdio
    server, and wait for it to exit."""
    with log.open("wb") as stderr:
        proc = subprocess.Popen(
            argv, cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr
        )
    started.append(proc)
    stdout = bytearray()

    def send(message: dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        proc.stdin.flush()

    def await_reply(request_id: int) -> None:
        # Every byte is kept for the test; reading stops at the reply or at the end of output.
        while line := proc.stdout.readline():
            stdout.extend(line)
            with contextlib.suppress(ValueError):
                message = json.loads(line)
                if isinstance(message, dict) and message.get("id") == request_id:
                    return

    with contextlib.suppress(OSError):  # a server that died early: the test shows its status and stderr
        send(INITIALIZE)
        await_reply(1)
        send(INITIALIZED)
        send(LIST_TOOLS)
        await_reply(2)
    with contextlib.suppress(OSError):
        proc.stdin.close()
    try:
        returncode: int | None = proc.wait(timeout=EXIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        returncode = None
    stdout.extend(proc.stdout.read())
    return Transcript(bytes(stdout), returncode, log.read_text(encoding="utf-8", errors="replace"))


HELP = ("--help",)
UNKNOWN_TRANSPORT = ("--transport", "websocket")
BAD_PORT = ("--transport", "streamable-http", "--port", "eighty")


def run_console_script(args: tuple[str, ...], port: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(CONSOLE_SCRIPT), *args],
        cwd=ROOT,
        # The backends point at the refused port too, should a server start after all.
        env=observability_env(port) | {"COLUMNS": "80"},  # argparse wraps its help to the terminal width
        stdin=subprocess.DEVNULL,  # a server started by mistake would read end of input and stop
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=START_TIMEOUT_S,
    )


@dataclass(frozen=True)
class Background:
    wire: dict[str, Future[Transcript]]
    console: dict[tuple[str, ...], Future[subprocess.CompletedProcess[str]]]


@pytest.fixture(scope="module")
def background(
    tmp_path_factory: pytest.TempPathFactory, postmortems: Path, refused_port: int
) -> Iterator[Background]:
    """Start the runs that need no conversation with a test, side by side, in worker threads."""
    logs = tmp_path_factory.mktemp("stderr")
    runs = {
        "runbooks": ([sys.executable, "-m", SERVERS["runbooks"].module], runbooks_env(postmortems)),
        "infra": ([sys.executable, "-m", SERVERS["infra"].module], infra_env(refused_port)),
        # A host configured with the console script starts the observability server this way.
        "observability": ([str(CONSOLE_SCRIPT)], observability_env(refused_port)),
    }
    started: list[subprocess.Popen[bytes]] = []
    pool = ThreadPoolExecutor(max_workers=len(runs) + 2)
    try:
        yield Background(
            wire={
                name: pool.submit(converse, argv, env, logs / f"{name}.stderr", started)
                for name, (argv, env) in runs.items()
            },
            console={
                args: pool.submit(run_console_script, args, refused_port)
                for args in (HELP, UNKNOWN_TRANSPORT, BAD_PORT)
            },
        )
    finally:
        for proc in started:  # only a run that hung is still alive here
            if proc.poll() is None:
                proc.kill()
        pool.shutdown(wait=True)


# Client sessions over stdio, one per server, open for the whole module.


@dataclass(frozen=True)
class Session:
    client: Client
    faults: list[Exception]  # what the transport read on stdout that was not a protocol message


@pytest.fixture(scope="module")
async def sessions(
    background: Background, postmortems: Path, refused_port: int
) -> AsyncIterator[dict[str, Session | Exception]]:
    """A Client on `python -m <module>` for each server, connected side by side, or the reason it
    could not connect. Leaving the module closes them, which is how a host stops its servers.

    `background` is requested so that its runs start first. The SDK is imported here rather than
    at the top of the module, so that this process's own import overlaps theirs.
    """
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    envs = {
        "runbooks": runbooks_env(postmortems),
        "infra": infra_env(refused_port),
        "observability": observability_env(refused_port),
    }
    opened: dict[str, Session | Exception] = {}
    ready = {name: anyio.Event() for name in envs}
    finished = anyio.Event()

    async def hold(name: str) -> None:
        faults: list[Exception] = []

        async def keep_faults(message: IncomingMessage) -> None:
            if isinstance(message, Exception):
                faults.append(message)

        params = StdioServerParameters(
            command=sys.executable, args=["-m", SERVERS[name].module], cwd=ROOT, env=envs[name]
        )
        try:
            async with Client(params, read_timeout_seconds=READ_TIMEOUT_S, message_handler=keep_faults) as client:
                opened[name] = Session(client, faults)
                ready[name].set()
                await finished.wait()
        except Exception as exc:
            if ready[name].is_set():
                raise  # the session did not close cleanly: an error at the module's teardown
            opened[name] = exc  # it did not connect: only this server's test fails
            ready[name].set()

    async with anyio.create_task_group() as tg:
        for name in envs:
            tg.start_soon(hold, name)
        with anyio.fail_after(START_TIMEOUT_S):
            for event in ready.values():
                await event.wait()
        yield opened
        finished.set()


def connected(sessions: dict[str, Session | Exception], server: str) -> Session:
    session = sessions[server]
    if isinstance(session, Exception):
        raise session
    return session


def files(folder: Path) -> dict[str, tuple[int, int]]:
    """Every file under a folder: relative path -> (size, modification time)."""
    return {
        path.relative_to(folder).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in folder.rglob("*")
        if path.is_file()
    }


@pytest.mark.anyio
async def test_runbooks_server_over_stdio_searches_the_real_runbooks(
    sessions: dict[str, Session | Exception], postmortems: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Imported here for the reason `sessions` gives; by now the SDK is loaded.
    from mcp import Client

    from mcp_servers.runbooks.server import mcp as runbooks_in_process

    spec, session = SERVERS["runbooks"], connected(sessions, "runbooks")
    runbooks_before, postmortems_before = files(RUNBOOKS_DIR), files(postmortems)
    searches = [{"query": "redis", "limit": 3}, {"query": "zebra"}]

    assert session.client.server_info is not None and session.client.server_info.name == spec.name
    tools = (await session.client.list_tools()).tools
    found = [await session.client.call_tool("search_runbooks", args) for args in searches]
    blank = await session.client.call_tool("search_runbooks", {"query": "   "})
    assert session.faults == []

    assert sorted(tool.name for tool in tools) == sorted(spec.tools)
    assert {tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint} == spec.read_only

    assert [result.is_error for result in found] == [False, False]
    redis, zebra = (result.structured_content for result in found)
    # Hits from the project's runbooks, the redis service runbook first.
    real_runbooks = {path.stem for path in RUNBOOKS_DIR.rglob("*.md") if path.parent.name != "postmortems"}
    assert len(redis["hits"]) == 3
    assert redis["hits"][0]["name"] == "redis"
    assert all(hit["kind"] == "runbook" and hit["name"] in real_runbooks for hit in redis["hits"]), redis["hits"]
    # Postmortems come from POSTMORTEMS_DIR as given in the env, so a saved one would land there too.
    assert [(hit["name"], hit["kind"], hit["section"], hit["snippet"]) for hit in zebra["hits"]] == [
        (
            FAKE_POSTMORTEM_ID,
            "postmortem",
            "Summary",
            "Checkouts waited on the zebra feed for ten minutes. Nothing else broke.",
        )
    ]
    # A refused request comes back as a result; the session goes on.
    assert blank.is_error
    assert blank.content[0].text == (
        "Error executing tool search_runbooks: Give some words to search for, for example: pool timeout inventory"
    )

    # Over the wire, the same text and structured content as in-process, where no JSON is involved.
    monkeypatch.setenv("POSTMORTEMS_DIR", str(postmortems))
    monkeypatch.delenv("RUNBOOKS_DIR", raising=False)
    async with Client(runbooks_in_process) as local:
        expected = [await local.call_tool("search_runbooks", args) for args in searches]
    assert [(r.content[0].text, r.structured_content) for r in found] == [
        (r.content[0].text, r.structured_content) for r in expected
    ]

    # Searching wrote nothing, in the project or in the postmortems folder.
    assert files(RUNBOOKS_DIR) == runbooks_before
    assert files(postmortems) == postmortems_before


@pytest.mark.anyio
async def test_infra_server_over_stdio_lists_its_tools_and_refuses_a_data_store(
    sessions: dict[str, Session | Exception],
) -> None:
    """Only the tool list, and a get_config that validation refuses before anything runs: every
    other infra tool would run docker against the live stack."""
    spec, session = SERVERS["infra"], connected(sessions, "infra")
    assert session.client.server_info is not None and session.client.server_info.name == spec.name
    tools = (await session.client.list_tools()).tools
    refused = await session.client.call_tool("get_config", {"service": "redis"})
    assert session.faults == []

    assert sorted(tool.name for tool in tools) == sorted(spec.tools)
    hints = {tool.name: tool.annotations for tool in tools}
    assert {name for name, hint in hints.items() if hint and hint.read_only_hint} == spec.read_only
    assert {name for name, hint in hints.items() if hint and hint.destructive_hint} == {
        "restart_service",
        "rollback_service",
        "update_config",
    }
    # The tools that change the stack get their approval from a human (elicitation), never as an argument.
    assert [tool.name for tool in tools if "approval" in tool.input_schema.get("properties", {})] == []

    assert refused.is_error
    assert refused.content[0].text == (
        "Error executing tool get_config: 'redis' is not an app service. "
        "App services: gateway, orders, payments, inventory."
    )
    assert refused.structured_content is None


@pytest.mark.anyio
async def test_observability_server_over_stdio_survives_an_unreachable_prometheus(
    sessions: dict[str, Session | Exception], refused_port: int
) -> None:
    spec, session = SERVERS["observability"], connected(sessions, "observability")
    assert session.client.server_info is not None and session.client.server_info.name == spec.name
    tools = (await session.client.list_tools()).tools
    first = await session.client.call_tool("get_alerts", {})
    second = await session.client.call_tool("get_alerts", {})  # the server is still there, and answers again
    assert session.faults == []

    assert sorted(tool.name for tool in tools) == sorted(spec.tools)
    assert {tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint} == spec.read_only
    # Windows takes about 2 s to report a refused connection, close to the 3 s timeout: either
    # message may come.
    message = re.compile(
        rf"Error executing tool get_alerts: Prometheus at {re.escape(f'http://127.0.0.1:{refused_port}')} "
        r"(is unreachable \(ConnectError\)|did not answer within 3 s)"
    )
    for answer in (first, second):
        assert answer.is_error
        assert message.fullmatch(answer.content[0].text), answer.content[0].text
        assert answer.structured_content is None


def protocol_messages(stdout: bytes) -> list[dict[str, Any]]:
    """The JSON-RPC messages on a server's stdout, one per line; fails on anything else."""
    *lines, rest = stdout.split(b"\n")
    assert rest == b"", f"stdout ends inside a line: {rest[:200]!r}"
    messages = []
    for line in lines:
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        if not (isinstance(message, dict) and message.get("jsonrpc") == "2.0"):
            pytest.fail(f"stdout carries something other than MCP messages: {line[:200]!r}")
        messages.append(message)
    return messages


@pytest.mark.parametrize("server", list(SERVERS))
def test_server_speaks_only_mcp_on_stdout_and_exits_when_stdin_closes(server: str, background: Background) -> None:
    spec = SERVERS[server]
    run = background.wire[server].result(timeout=START_TIMEOUT_S)

    messages = protocol_messages(run.stdout)
    # The two replies and nothing else: a stray line would break the host's parser.
    assert [message.get("id") for message in messages] == [1, 2], run.stderr
    assert all("result" in message for message in messages), messages
    hello, listing = (message["result"] for message in messages)
    assert hello["serverInfo"] == {"name": spec.name, "version": "0.1.0"}
    assert hello["protocolVersion"] == "2025-11-25"
    assert sorted(tool["name"] for tool in listing["tools"]) == sorted(spec.tools)

    assert run.returncode == 0, f"exit status {run.returncode} (None: killed); stderr:\n{run.stderr}"
    assert "Traceback" not in run.stderr, run.stderr


def test_console_script_explains_its_options(background: Background) -> None:
    assert CONSOLE_SCRIPT.is_file(), f"the console script is not installed at {CONSOLE_SCRIPT}"
    done = background.console[HELP].result(timeout=START_TIMEOUT_S)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.startswith("usage: oncall-observability-mcp ")
    assert "\nMCP server with incident evidence from Prometheus, Loki and Jaeger.\n" in done.stdout
    assert "\n  --transport {stdio,streamable-http}\n" in done.stdout
    assert "\n  --port PORT           port for streamable-http (default 8765)\n" in done.stdout


def test_console_script_refuses_an_unknown_transport(background: Background) -> None:
    done = background.console[UNKNOWN_TRANSPORT].result(timeout=START_TIMEOUT_S)
    # argparse refuses it with status 2, before any server starts.
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.startswith("usage: oncall-observability-mcp ")
    assert "\noncall-observability-mcp: error: argument --transport: invalid choice: 'websocket'" in done.stderr


def test_console_script_refuses_a_port_that_is_not_a_number(background: Background) -> None:
    done = background.console[BAD_PORT].result(timeout=START_TIMEOUT_S)
    # argparse refuses it with status 2, before any server starts or binds a port.
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.startswith("usage: oncall-observability-mcp ")
    assert "\noncall-observability-mcp: error: argument --port: invalid int value: 'eighty'" in done.stderr


@pytest.mark.anyio
@pytest.mark.parametrize("server", list(SERVERS))
async def test_every_tool_over_stdio_describes_its_input_and_its_structured_output(
    server: str, sessions: dict[str, Session | Exception]
) -> None:
    """Each tool returns compact text plus structured content, so over the wire each one declares
    an output schema next to its input schema, a title and a description."""
    session = connected(sessions, server)
    tools = (await session.client.list_tools()).tools
    assert session.faults == []
    assert sorted(tool.name for tool in tools) == sorted(SERVERS[server].tools)
    for tool in tools:
        assert tool.title and tool.description, tool.name
        assert tool.input_schema.get("type") == "object", tool.name
        assert tool.output_schema is not None and tool.output_schema.get("type") == "object", tool.name
        assert tool.output_schema.get("properties"), tool.name
        # None of these servers reaches beyond the shop's own stack.
        assert tool.annotations is not None and tool.annotations.open_world_hint is False, tool.name


@pytest.mark.anyio
async def test_runbooks_server_over_stdio_takes_postmortems_only_from_its_environment(
    sessions: dict[str, Session | Exception], postmortems: Path
) -> None:
    """POSTMORTEMS_DIR replaces the project's postmortems: only the planted one is listed or
    served, while runbooks still come from the project."""
    session = connected(sessions, "runbooks")
    runbooks_before, postmortems_before = files(RUNBOOKS_DIR), files(postmortems)

    incidents = await session.client.call_tool("list_incidents", {})
    planted = await session.client.read_resource(f"postmortem://{FAKE_POSTMORTEM_ID}")
    redis = await session.client.read_resource("runbook://redis")
    assert session.faults == []

    assert not incidents.is_error
    assert incidents.structured_content == {
        "incidents": [
            {
                "id": FAKE_POSTMORTEM_ID,
                "date": "2026-11-30",
                "title": "The zebra feed stalled checkouts",
                "services": ["orders", "payments"],
                "severity": "minor",
                "summary": "Checkouts waited on the zebra feed for ten minutes.",
            }
        ]
    }
    first, *rest = incidents.content[0].text.splitlines()
    assert first.startswith("1 past incident")
    assert rest == [
        f"- 2026-11-30 {FAKE_POSTMORTEM_ID} (minor; orders, payments): The zebra feed stalled checkouts. "
        "Checkouts waited on the zebra feed for ten minutes."
    ]

    assert planted.contents[0].mime_type == "text/markdown"
    assert planted.contents[0].text == (
        "# The zebra feed stalled checkouts\n\n## Summary\n\n"
        "Checkouts waited on the zebra feed for ten minutes. Nothing else broke."
    )
    assert redis.contents[0].mime_type == "text/markdown"
    assert redis.contents[0].text == (RUNBOOKS_DIR / "services" / "redis.md").read_text(encoding="utf-8").strip()

    assert files(RUNBOOKS_DIR) == runbooks_before
    assert files(postmortems) == postmortems_before


@pytest.mark.anyio
async def test_observability_server_over_stdio_reads_every_backend_url_from_its_environment(
    sessions: dict[str, Session | Exception], refused_port: int
) -> None:
    """Loki and Jaeger are asked at the URLs from the environment too (never the defaults, where
    the live stack listens), and requests that fail validation are refused before any backend."""
    session = connected(sessions, "observability")
    logs = await session.client.call_tool("search_logs", {})
    deps = await session.client.call_tool("dependency_map", {})
    bad_trace = await session.client.call_tool("get_trace", {"trace_id": "not-a-trace"})
    blank_query = await session.client.call_tool("query_promql", {"query": "   "})
    out_of_range = await session.client.call_tool("service_overview", {"minutes": 0})
    assert session.faults == []

    base = re.escape(f"http://127.0.0.1:{refused_port}")
    failure = r"(is unreachable \(ConnectError\)|did not answer within 3 s)"
    for answer, tool, backend in ((logs, "search_logs", "Loki"), (deps, "dependency_map", "Jaeger")):
        assert answer.is_error
        assert re.fullmatch(
            rf"Error executing tool {tool}: {backend} at {base} {failure}", answer.content[0].text
        ), answer.content[0].text
        assert answer.structured_content is None

    assert bad_trace.is_error
    assert bad_trace.content[0].text == (
        "Error executing tool get_trace: A trace id is 32 hex characters, for example 4bf92f3577b34da6a3ce929d0e0e4736."
    )
    assert blank_query.is_error
    assert blank_query.content[0].text == (
        "Error executing tool query_promql: Give a PromQL expression, for example: "
        "sum by (service) (rate(http_requests_total[5m]))"
    )
    assert out_of_range.is_error
    text = out_of_range.content[0].text
    assert text.startswith("Error executing tool service_overview: "), text
    assert "minutes" in text and "greater than or equal to 1" in text, text
