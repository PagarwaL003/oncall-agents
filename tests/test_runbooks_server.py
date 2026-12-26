"""Tests for the runbooks MCP server (mcp_servers.runbooks) and the runbook content it serves.

Every test starts with RUNBOOKS_DIR and POSTMORTEMS_DIR pointing at folders under tmp_path that do
not exist (an autouse fixture); most tests then build a small runbook library there. The tests at
the end read the project's real runbooks folder, with saving switched off; nothing here writes to it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml
from mcp import Client, MCPError
from mcp.types import INVALID_PARAMS

from mcp_servers.runbooks import library
from mcp_servers.runbooks.search import Index, snippet, stem, tokens
from mcp_servers.runbooks.server import mcp as server
from stackctl.core import APP_SERVICES

PROJECT = Path(__file__).resolve().parents[1]
REAL_RUNBOOKS = PROJECT / "runbooks"
ALERT_RULES = PROJECT / "stack" / "config" / "alerts.yml"
SCENARIOS = PROJECT / "chaos" / "scenarios"

READ_ONLY_TOOLS = ("search_runbooks", "get_runbook", "list_incidents", "get_postmortem")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def empty_library(tmp_path, monkeypatch):
    """Without this, a test that forgets the lib fixture would read the developer's RUNBOOKS_DIR,
    and a save would land in the project's runbooks/postmortems (the default folder)."""
    monkeypatch.setenv("RUNBOOKS_DIR", str(tmp_path / "no-runbooks"))
    monkeypatch.setenv("POSTMORTEMS_DIR", str(tmp_path / "no-postmortems"))


# ------------------------------------------------------------------ a small library under tmp_path

HIGH_ERROR_RATE = """\
# HighErrorRate

Fires when more than 5% of a service's requests fail for 30 seconds.

## First five minutes

Follow failing requests with find_traces to the deepest failing service.

## Remediation

Roll back a bad deploy with rollback_service.
"""

REDIS = """\
# redis

The idempotency store of orders.

## Health

Clients log connection errors naming redis:6379.

## Safe actions

Start it again with start_service.
"""

# Lives in the postmortems folder inside RUNBOOKS_DIR while POSTMORTEMS_DIR points elsewhere.
STALE = """\
# Stale notes

## Summary

An old copy that must be neither a runbook nor a postmortem.
"""

STAMPEDE_BODY = """\
# Catalogue cache stampede

## Summary

Product pages were slow for 12 minutes. Someone flushed the whole cache.

## Root cause

Every catalogue entry expired at once.
"""

STAMPEDE = (
    "---\n"
    "id: 2026-09-14-cache-stampede\n"
    "date: 2026-09-14\n"
    "title: Catalogue cache stampede\n"
    "services: gateway, inventory, redis\n"
    "severity: minor\n"
    "---\n\n" + STAMPEDE_BODY
)

DISK_FULL_BODY = """\
# Postgres ran out of disk

## Summary

Every checkout failed
for 25 minutes. The Postgres volume was full.

## Lessons

Alert on disk usage of the Postgres volume.
"""

DISK_FULL = (
    "---\n"
    "id: 2026-10-03-disk-full\n"
    "date: 2026-10-03\n"
    "title: Postgres ran out of disk\n"
    "services: orders, postgres\n"
    "severity: major\n"
    "---\n\n" + DISK_FULL_BODY
)

STAMPEDE_META = {
    "id": "2026-09-14-cache-stampede",
    "date": "2026-09-14",
    "title": "Catalogue cache stampede",
    "services": "gateway, inventory, redis",
    "severity": "minor",
}
DISK_FULL_META = {
    "id": "2026-10-03-disk-full",
    "date": "2026-10-03",
    "title": "Postgres ran out of disk",
    "services": "orders, postgres",
    "severity": "major",
}

AVAILABLE_RUNBOOKS = "Available: high-error-rate, redis."
AVAILABLE_POSTMORTEMS = "Available: 2026-09-14-cache-stampede, 2026-10-03-disk-full."


@dataclass
class Library:
    books: Path  # RUNBOOKS_DIR
    posts: Path  # POSTMORTEMS_DIR


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def files(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


@pytest.fixture
def lib(tmp_path, monkeypatch) -> Library:
    books, posts = tmp_path / "books", tmp_path / "posts"
    write(books / "alerts" / "high-error-rate.md", HIGH_ERROR_RATE)
    write(books / "services" / "redis.md", REDIS)
    write(books / "postmortems" / "stale.md", STALE)
    write(posts / "2026-09-14-cache-stampede.md", STAMPEDE)
    write(posts / "2026-10-03-disk-full.md", DISK_FULL)
    monkeypatch.setenv("RUNBOOKS_DIR", str(books))
    monkeypatch.setenv("POSTMORTEMS_DIR", str(posts))
    return Library(books, posts)


def refuse_to_save(*args, **kwargs):
    raise AssertionError("the project's runbooks folder is read-only in these tests")


@pytest.fixture
def real_runbooks(monkeypatch) -> Path:
    """Read the project's own runbooks. Saving is switched off: with POSTMORTEMS_DIR unset, a saved
    postmortem would land in the project's runbooks/postmortems."""
    monkeypatch.setenv("RUNBOOKS_DIR", str(REAL_RUNBOOKS))
    monkeypatch.delenv("POSTMORTEMS_DIR", raising=False)
    monkeypatch.setattr(library, "save_postmortem", refuse_to_save)
    return REAL_RUNBOOKS


# The frozen instant is not today (so a save that reads the real clock gets another date) and is
# late in the UTC day: east of Greenwich it is already the 6th, so dating by local time shows too.
FROZEN_NOW = datetime(2026, 11, 5, 23, 45, tzinfo=UTC)
FROZEN_DAY = "2026-11-05"


class FrozenDatetime(datetime):
    """datetime with its clock stopped at FROZEN_NOW, whichever way the time is asked for."""

    @classmethod
    def now(cls, tz=None):
        # Without tz, now() is the local wall-clock time, as the real one is.
        return FROZEN_NOW.astimezone(tz) if tz is not None else FROZEN_NOW.astimezone().replace(tzinfo=None)

    @classmethod
    def today(cls):
        return cls.now()

    @classmethod
    def utcnow(cls):
        return FROZEN_NOW.replace(tzinfo=None)


@pytest.fixture
def frozen_clock(monkeypatch) -> datetime:
    """save_postmortem dates a postmortem with today's UTC date: pin the clock."""
    monkeypatch.setattr(library, "datetime", FrozenDatetime)
    return FROZEN_NOW


# ------------------------------------------------------------------ library: where the files are


@pytest.mark.parametrize("setting", [None, ""], ids=["unset", "empty"])
def test_without_settings_the_library_is_the_projects_runbooks_folder(monkeypatch, setting):
    monkeypatch.delenv("POSTMORTEMS_DIR", raising=False)
    if setting is None:
        monkeypatch.delenv("RUNBOOKS_DIR", raising=False)
    else:
        monkeypatch.setenv("RUNBOOKS_DIR", setting)
    assert library.runbooks_dir() == REAL_RUNBOOKS.resolve()
    assert library.postmortems_dir() == (REAL_RUNBOOKS / "postmortems").resolve()


def test_the_library_reads_the_environment_on_every_call(tmp_path, monkeypatch):
    write(tmp_path / "one" / "alerts" / "first.md", "# First\n")
    write(tmp_path / "two" / "alerts" / "second.md", "# Second\n")
    monkeypatch.delenv("POSTMORTEMS_DIR", raising=False)
    monkeypatch.setenv("RUNBOOKS_DIR", str(tmp_path / "one"))
    assert [d.name for d in library.load()] == ["first"]
    monkeypatch.setenv("RUNBOOKS_DIR", str(tmp_path / "two"))
    assert [d.name for d in library.load()] == ["second"]
    assert library.postmortems_dir() == (tmp_path / "two" / "postmortems").resolve()


# ------------------------------------------------------------------ library: front matter


@pytest.mark.parametrize(
    ("raw", "meta", "body"),
    [
        pytest.param(
            "---\nid: 2026-10-03-disk-full\ndate: 2026-10-03\nservices: orders, postgres\nretries: 3\n---\n\n# Disk full\n",
            {"id": "2026-10-03-disk-full", "date": "2026-10-03", "services": "orders, postgres", "retries": "3"},
            "\n\n# Disk full\n",
            id="mapping-values-become-strings",
        ),
        pytest.param(
            "# Disk full\n\nNo front matter here.\n",
            {},
            "# Disk full\n\nNo front matter here.\n",
            id="no-front-matter",
        ),
        pytest.param("---\n- orders\n- postgres\n---\n# Disk full\n", {}, "\n# Disk full\n", id="a-list-is-not-a-mapping"),
        pytest.param("---\njust a sentence\n---\n# Disk full\n", {}, "\n# Disk full\n", id="a-scalar-is-not-a-mapping"),
        pytest.param("---\n---\n# Disk full\n", {}, "\n# Disk full\n", id="empty-front-matter"),
        pytest.param(
            "---\nid: never closed\n# Disk full\n",
            {},
            "---\nid: never closed\n# Disk full\n",
            id="unclosed-front-matter-is-text",
        ),
    ],
)
def test_split_front_matter(raw, meta, body):
    assert library.split_front_matter(raw) == (meta, body)


# ------------------------------------------------------------------ library: load


def test_load_reads_runbooks_by_folder_and_postmortems_from_postmortems_dir(lib):
    write(lib.books / "conventions.md", "How we write runbooks.\n")
    write(lib.books / "services" / "notes.txt", "Not markdown, never loaded.\n")
    write(
        lib.posts / "2026-11-20-untitled.md",
        "---\ntitle: Payments timed out\ndate: 2026-11-20\n---\n\n## Summary\n\nThis one has no # heading.\n",
    )
    docs = library.load()
    assert [(d.kind, d.category, d.name, d.title) for d in docs] == [
        ("runbook", "alerts", "high-error-rate", "HighErrorRate"),
        ("runbook", "general", "conventions", "conventions"),  # no heading, no front matter: the file name
        ("runbook", "services", "redis", "redis"),
        ("postmortem", "postmortems", "2026-09-14-cache-stampede", "Catalogue cache stampede"),
        ("postmortem", "postmortems", "2026-10-03-disk-full", "Postgres ran out of disk"),
        ("postmortem", "postmortems", "2026-11-20-untitled", "Payments timed out"),  # title from front matter
    ]
    by_name = {d.name: d for d in docs}
    assert (by_name["redis"].text, by_name["redis"].meta) == (REDIS.strip(), {})
    assert by_name["2026-09-14-cache-stampede"].text == STAMPEDE_BODY.strip()
    assert by_name["2026-09-14-cache-stampede"].meta == STAMPEDE_META


def test_the_postmortems_folder_inside_the_runbooks_never_holds_runbooks(lib):
    """Regression: with POSTMORTEMS_DIR pointing elsewhere, runbooks/postmortems/*.md must not turn
    into runbooks (an evaluation run reads its postmortems from a copy of that folder)."""
    docs = library.load()
    assert "stale" not in {d.name for d in docs}
    assert [(d.kind, d.name) for d in docs] == [
        ("runbook", "high-error-rate"),
        ("runbook", "redis"),
        ("postmortem", "2026-09-14-cache-stampede"),
        ("postmortem", "2026-10-03-disk-full"),
    ]


def test_without_postmortems_dir_the_postmortems_folder_inside_the_runbooks_is_used(lib, monkeypatch):
    monkeypatch.delenv("POSTMORTEMS_DIR")
    assert [(d.kind, d.category, d.name) for d in library.load()] == [
        ("runbook", "alerts", "high-error-rate"),
        ("runbook", "services", "redis"),
        ("postmortem", "postmortems", "stale"),
    ]


def test_a_postmortems_dir_inside_the_runbooks_holds_only_postmortems(lib, monkeypatch):
    write(lib.books / "incidents" / "2026-11-02-queue-backlog.md", "# Queue backlog\n\n## Summary\n\nOrders queued up.\n")
    monkeypatch.setenv("POSTMORTEMS_DIR", str(lib.books / "incidents"))
    assert [(d.kind, d.category, d.name) for d in library.load()] == [
        ("runbook", "alerts", "high-error-rate"),
        ("runbook", "services", "redis"),
        ("postmortem", "postmortems", "2026-11-02-queue-backlog"),
    ]


def test_load_without_any_folders_finds_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNBOOKS_DIR", str(tmp_path / "missing"))
    monkeypatch.setenv("POSTMORTEMS_DIR", str(tmp_path / "also-missing"))
    assert library.load() == []


# ------------------------------------------------------------------ library: sections, names


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "# Example\n\nIntro line one.\nIntro line two.\n\n## First\n\nBody one.\n\n## Empty\n\n"
            "## Second  \n\nBody two.\n### Detail\n\nMore detail.",
            [
                ("overview", "Intro line one.\nIntro line two."),
                ("First", "Body one."),
                ("Second", "Body two.\n### Detail\n\nMore detail."),
            ],
            id="overview-then-sections-empty-dropped",
        ),
        pytest.param("# Example\n\n## Only\n\nText.", [("Only", "Text.")], id="nothing-before-the-first-heading"),
        pytest.param(
            "Lead paragraph.\n\n## Next\n\nMore.", [("overview", "Lead paragraph."), ("Next", "More.")], id="no-title-line"
        ),
        pytest.param("# Example\n\nJust one paragraph.", [("overview", "Just one paragraph.")], id="no-sections"),
        pytest.param("# Example", [], id="title-only"),
    ],
)
def test_sections(text, expected):
    doc = library.Doc(name="example", kind="runbook", category="alerts", title="Example", text=text)
    found = library.sections(doc)
    assert [(s.heading, s.text) for s in found] == expected
    assert all(s.doc is doc for s in found)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("HighErrorRate", "high-error-rate"),
        ("high-error-rate", "high-error-rate"),
        ("alerts/high-error-rate.md", "high-error-rate"),
        ("alerts\\high-error-rate.md", "high-error-rate"),
        ("C:\\oncall\\runbooks\\alerts\\high-error-rate.md", "high-error-rate"),
        ("  ServiceDown  ", "service-down"),
        ("HighLatency", "high-latency"),
        ("payment_provider", "payment-provider"),
        ("Payment Provider", "payment-provider"),
        ("2026-10-03-orders-disk-full", "2026-10-03-orders-disk-full"),
    ],
)
def test_canonical(name, expected):
    assert library.canonical(name) == expected


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("Checkouts failed: Redis down!", 60, "checkouts-failed-redis-down"),
        ("  p95 latency > 3 s  ", 60, "p95-latency-3-s"),
        ("!!! ???", 60, "incident"),
        ("", 60, "incident"),
        ("a" * 70, 60, "a" * 60),
        ("abcd " * 10, 10, "abcd-abcd"),  # cut at a dash: no trailing dash
    ],
)
def test_slug(text, limit, expected):
    assert library.slug(text, limit) == expected


# ------------------------------------------------------------------ library: save_postmortem

# Library-level saves pass this as today=; it is neither the real date nor the frozen clock's.
SAVE_DAY = datetime(2026, 10, 20, 23, 59, tzinfo=UTC)
SAVE_DATE = "2026-10-20"
SAVED_BASE = f"{SAVE_DATE}-checkouts-failed-redis-was-down"


def save(**overrides) -> Path:
    args = {
        "title": "Checkouts failed: Redis was down",
        "services": ["orders", "redis"],
        "severity": "major",
        "summary": "Every checkout failed for 4 minutes. Redis had stopped.",
        "timeline": "10:02 Redis stops\n10:06 Redis is started again",
        "root_cause": "The Redis container stopped.",
        "remediation": "Started Redis again.",
        "lessons": "Alert when Redis stops.",
        "today": SAVE_DAY,
    }
    args.update(overrides)
    return library.save_postmortem(**args)


def test_save_postmortem_round_trips_through_load(tmp_path, monkeypatch):
    posts = tmp_path / "not" / "there" / "yet"
    monkeypatch.setenv("RUNBOOKS_DIR", str(tmp_path / "books"))
    monkeypatch.setenv("POSTMORTEMS_DIR", str(posts))
    path = save(summary="  Every checkout failed for 4 minutes. Redis had stopped.\n")
    assert path == posts.resolve() / f"{SAVED_BASE}.md"
    [doc] = library.load()
    assert (doc.kind, doc.category, doc.name, doc.title) == (
        "postmortem",
        "postmortems",
        SAVED_BASE,
        "Checkouts failed: Redis was down",
    )
    assert doc.meta == {
        "id": SAVED_BASE,
        "date": SAVE_DATE,
        "title": "Checkouts failed: Redis was down",
        "services": "orders, redis",
        "severity": "major",
    }
    assert [(s.heading, s.text) for s in library.sections(doc)] == [
        ("Summary", "Every checkout failed for 4 minutes. Redis had stopped."),
        ("Timeline (UTC)", "10:02 Redis stops\n10:06 Redis is started again"),
        ("Root cause", "The Redis container stopped."),
        ("What we did", "Started Redis again."),
        ("Lessons", "Alert when Redis stops."),
    ]


def test_save_postmortem_writes_every_section_even_when_empty(lib):
    path = save(timeline="", remediation="   ", lessons="")
    text = path.read_text(encoding="utf-8")
    assert re.findall(r"^## (.+)$", text, flags=re.M) == ["Summary", "Timeline (UTC)", "Root cause", "What we did", "Lessons"]
    [doc] = [d for d in library.load() if d.name == path.stem]
    assert [s.heading for s in library.sections(doc)] == ["Summary", "Root cause"]


def test_save_postmortem_never_overwrites(lib):
    first = save(summary="The first incident of the day.")
    first_text = first.read_text(encoding="utf-8")
    second = save(summary="The second incident of the day.")
    third = save(summary="The third incident of the day.")
    ids = [SAVED_BASE, f"{SAVED_BASE}-2", f"{SAVED_BASE}-3"]
    assert [p.name for p in (first, second, third)] == [f"{i}.md" for i in ids]
    assert first.read_text(encoding="utf-8") == first_text
    docs = {d.name: d for d in library.load() if d.kind == "postmortem"}
    assert [docs[i].meta["id"] for i in ids] == ids
    assert [library.sections(docs[i])[0].text for i in ids] == [
        "The first incident of the day.",
        "The second incident of the day.",
        "The third incident of the day.",
    ]


def test_save_postmortem_keeps_a_hand_written_file_with_the_same_name(lib):
    existing = write(lib.posts / f"{SAVED_BASE}.md", "# Written by hand\n")
    path = save()
    assert path.name == f"{SAVED_BASE}-2.md"
    assert existing.read_text(encoding="utf-8") == "# Written by hand\n"


def test_save_postmortem_is_dated_today_in_utc_by_default(lib, frozen_clock):
    path = save(today=None)
    assert path.name == f"{FROZEN_DAY}-checkouts-failed-redis-was-down.md"
    [doc] = [d for d in library.load() if d.name == path.stem]
    assert (doc.meta["id"], doc.meta["date"]) == (path.stem, FROZEN_DAY)


# ------------------------------------------------------------------ search: words


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("timeouts", "timeout"),
        ("restarting", "restart"),
        ("failed", "fail"),
        ("pages", "page"),
        ("redis", "redis"),  # -is
        ("status", "status"),  # -us
        ("class", "class"),  # -ss
        ("string", "string"),  # too short once -ing is gone
        ("red", "red"),
    ],
)
def test_stem(word, expected):
    assert stem(word) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "The payments service is restarting after failed deploys",
            ["payment", "service", "restart", "after", "fail", "deploy"],
        ),
        ("what is the status of the redis cache", ["status", "redis", "cache"]),  # stopwords dropped
        ("Raise DB_POOL_SIZE", ["raise", "db_pool_size", "db", "pool", "size"]),  # whole and split
        ("db_pool_connections_in_use", ["db_pool_connections_in_use", "db", "pool", "connection", "use"]),
        ("a b c 502 p95", ["502", "p95"]),  # single characters dropped
        ("high-error-rate", ["high", "error", "rate"]),
    ],
)
def test_tokens(text, expected):
    assert tokens(text) == expected


# ------------------------------------------------------------------ search: ranking


def runbook(name: str, title: str, body: str) -> library.Doc:
    return library.Doc(name=name, kind="runbook", category="services", title=title, text=f"# {title}\n\n{body}".strip())


def test_index_ranks_the_document_about_a_term_first():
    docs = [
        runbook(
            "gateway",
            "gateway",
            "The public entry point.\n\n## Dependencies\n\nThe catalogue cache lives in redis; without it pages read from inventory.",
        ),
        runbook("high-error-rate", "HighErrorRate", "## Common causes\n\nA dependency such as redis or postgres is down."),
        runbook("redis", "redis", "The idempotency store of orders.\n\n## Health\n\nClients log connection errors naming redis:6379."),
    ]
    hits = Index(docs).search("redis", 10)
    assert [s.doc.name for _, s in hits[:2]] == ["redis", "redis"]
    assert sorted(s.doc.name for _, s in hits[2:]) == ["gateway", "high-error-rate"]
    scores = [score for score, _ in hits]
    assert all(score > 0 for score in scores)
    assert scores == sorted(scores, reverse=True)


def test_index_boosts_documents_whose_title_has_the_term():
    same_body = "## Notes\n\nThe cache emptied at once."
    docs = [runbook("doc-b", "Disk full", same_body), runbook("doc-a", "Cache stampede", same_body)]
    hits = Index(docs).search("cache", 10)
    assert [(s.doc.name, s.heading) for _, s in hits] == [("doc-a", "Notes"), ("doc-b", "Notes")]
    assert hits[0][0] > hits[1][0]


def test_index_returns_at_most_two_sections_per_document_and_respects_the_limit():
    pool = runbook(
        "pool",
        "Connection pools",
        "## One\n\npool pool\n\n## Two\n\npool pool\n\n## Three\n\npool pool\n\n## Four\n\npool pool",
    )
    other = runbook("other", "Other", "## Notes\n\nOne pool here.")
    index = Index([pool, other])
    assert [s.doc.name for _, s in index.search("pool", 10)] == ["pool", "pool", "other"]
    assert [s.doc.name for _, s in index.search("pool", 2)] == ["pool", "pool"]
    assert [s.doc.name for _, s in index.search("pool", 1)] == ["pool"]


def test_a_snake_case_identifier_in_a_query_finds_the_section_that_names_it():
    docs = [
        runbook("high-latency", "HighLatency", "## Common causes\n\nA slow payment provider makes every timeout fire."),
        runbook("settings-reference", "Settings reference", "## Settings\n\nPAYMENT_PROVIDER_TIMEOUT_MS sets how long to wait."),
    ]
    hits = Index(docs).search("PAYMENT_PROVIDER_TIMEOUT_MS", 5)
    assert [(s.doc.name, s.heading) for _, s in hits] == [("settings-reference", "Settings"), ("high-latency", "Common causes")]


def test_index_finds_nothing_for_unknown_words_or_only_stopwords():
    index = Index([runbook("redis", "redis", "## Health\n\nClients log connection errors.")])
    assert index.search("kubernetes", 5) == []
    assert index.search("what is the", 5) == []
    assert Index([]).search("redis", 5) == []


# ------------------------------------------------------------------ search: snippets


def test_snippet_is_a_window_around_the_first_hit_with_ellipses():
    text = " ".join(["alpha"] * 60 + ["needle"] + ["omega"] * 60)
    hit = text.index("needle")
    out = snippet(text, "needle")
    assert out == "..." + text[hit - 70 : hit - 70 + 280] + "..."  # a quarter of the 280 characters before the hit
    assert "needle" in out


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("needle", "...dddd NEEDLE eeee fff..."),  # 5 characters (a quarter of 20) before the hit
        ("iiii dddd", "...cccc dddd NEEDLE eee..."),  # the earliest of the query's words
        ("bbbb", "aaaa bbbb cccc dddd ..."),  # a hit near the start: no leading ellipsis
        ("zzzz", "aaaa bbbb cccc dddd ..."),  # no hit: the start of the text
        ("hhhh", "...gggg hhhh iiii"),  # the window reaches the end: no trailing ellipsis
    ],
)
def test_snippet_window_edges(query, expected):
    assert snippet("aaaa bbbb cccc dddd NEEDLE eeee ffff gggg hhhh iiii", query, width=20) == expected


def test_snippet_of_a_short_text_is_the_whole_text():
    assert snippet("Clients log connection errors\nnaming redis:6379.", "connection") == (
        "Clients log connection errors naming redis:6379."
    )


@pytest.mark.parametrize(
    ("text", "query", "expected"),
    [
        ("| Setting | Default |\n|---|---|\n| `DB_POOL_SIZE` | 5 |", "pool", "Setting Default `DB_POOL_SIZE` 5"),
        ("| a | b |\n| :--- | ---: |\n| x | y |\n\nAfter the table.", "after", "a b x y After the table."),
        ("before --- after", "after", "before --- after"),  # only separator rows go, not dashes in text
    ],
)
def test_snippet_flattens_markdown_tables(text, query, expected):
    assert snippet(text, query) == expected


# ------------------------------------------------------------------ the server: what it offers


@pytest.mark.anyio
async def test_the_server_offers_five_tools_with_output_schemas_and_honest_annotations():
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {*READ_ONLY_TOOLS, "save_postmortem"}
    document = ("Document", {"name", "kind", "title", "text", "meta"})
    assert {name: (t.output_schema["title"], set(t.output_schema["properties"])) for name, t in tools.items()} == {
        "search_runbooks": ("SearchResults", {"query", "hits"}),
        "get_runbook": document,
        "list_incidents": ("IncidentList", {"incidents"}),
        "get_postmortem": document,
        "save_postmortem": ("SavedPostmortem", {"id"}),
    }
    for name in READ_ONLY_TOOLS:
        hints = tools[name].annotations
        assert (hints.read_only_hint, hints.idempotent_hint, hints.open_world_hint) == (True, True, False), name
    hints = tools["save_postmortem"].annotations
    assert (hints.read_only_hint, hints.destructive_hint, hints.idempotent_hint, hints.open_world_hint) == (
        False,
        False,
        False,
        False,
    )
    assert all(t.title and t.description for t in tools.values())


@pytest.mark.anyio
async def test_the_server_lists_its_resources_templates_and_prompts():
    async with Client(server) as client:
        resources = (await client.list_resources()).resources
        templates = (await client.list_resource_templates()).resource_templates
        prompts = (await client.list_prompts()).prompts
    assert [(str(r.uri), r.mime_type) for r in resources] == [("runbooks://index", "text/markdown")]
    assert {t.uri_template: t.mime_type for t in templates} == {
        "runbook://{name}": "text/markdown",
        "postmortem://{incident_id}": "text/markdown",
    }
    assert {p.name: [(a.name, bool(a.required)) for a in p.arguments or []] for p in prompts} == {
        "triage": [("alert", True), ("service", False)],
        "write_postmortem": [("incident", True)],
    }


# ------------------------------------------------------------------ the server: search_runbooks


@pytest.mark.anyio
@pytest.mark.parametrize("query", ["", "   "], ids=["empty", "blank"])
async def test_search_runbooks_needs_words_to_search_for(lib, query):
    async with Client(server) as client:
        r = await client.call_tool("search_runbooks", {"query": query})
    assert r.is_error
    assert r.content[0].text == (
        "Error executing tool search_runbooks: Give some words to search for, for example: pool timeout inventory"
    )


@pytest.mark.anyio
async def test_search_runbooks_returns_the_matching_section_with_a_snippet(lib):
    async with Client(server) as client:
        r = await client.call_tool("search_runbooks", {"query": "connection"})
    assert not r.is_error
    hits = r.structured_content["hits"]
    assert r.structured_content["query"] == "connection"
    assert [{k: v for k, v in h.items() if k != "score"} for h in hits] == [
        {
            "name": "redis",
            "kind": "runbook",
            "title": "redis",
            "section": "Health",
            "snippet": "Clients log connection errors naming redis:6379.",
        }
    ]
    assert hits[0]["score"] > 0
    assert r.content[0].text == (
        "Best matches for 'connection':\n"
        f"- runbook 'redis', section 'Health' (score {hits[0]['score']}; read it with get_runbook)\n"
        "  Clients log connection errors naming redis:6379."
    )


@pytest.mark.anyio
async def test_search_runbooks_sends_postmortem_hits_to_get_postmortem(lib):
    async with Client(server) as client:
        r = await client.call_tool("search_runbooks", {"query": "who flushed the cache"})
    assert not r.is_error
    hits = r.structured_content["hits"]
    assert [(h["kind"], h["name"], h["section"], h["snippet"]) for h in hits] == [
        (
            "postmortem",
            "2026-09-14-cache-stampede",
            "Summary",
            "Product pages were slow for 12 minutes. Someone flushed the whole cache.",
        ),
        ("postmortem", "2026-09-14-cache-stampede", "Root cause", "Every catalogue entry expired at once."),
    ]
    assert hits[0]["score"] > hits[1]["score"] > 0
    assert r.content[0].text == (
        "Best matches for 'who flushed the cache':\n"
        f"- postmortem '2026-09-14-cache-stampede', section 'Summary' (score {hits[0]['score']}; read it with get_postmortem)\n"
        "  Product pages were slow for 12 minutes. Someone flushed the whole cache.\n"
        f"- postmortem '2026-09-14-cache-stampede', section 'Root cause' (score {hits[1]['score']}; read it with get_postmortem)\n"
        "  Every catalogue entry expired at once."
    )


@pytest.mark.anyio
async def test_search_runbooks_without_matches_is_not_an_error(lib):
    async with Client(server) as client:
        r = await client.call_tool("search_runbooks", {"query": "kubernetes"})
    assert not r.is_error
    assert r.content[0].text == "Nothing in the runbooks or postmortems matches 'kubernetes'."
    assert r.structured_content == {"query": "kubernetes", "hits": []}


@pytest.mark.anyio
async def test_search_runbooks_returns_at_most_limit_hits(lib):
    async with Client(server) as client:
        one = await client.call_tool("search_runbooks", {"query": "redis", "limit": 1})
        default = await client.call_tool("search_runbooks", {"query": "redis"})
    assert [h["name"] for h in one.structured_content["hits"]] == ["redis"]
    assert [h["name"] for h in default.structured_content["hits"]] == ["redis", "redis"]  # two sections per document


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        ("search_runbooks", {"query": "redis", "limit": 0}, "greater than or equal to 1"),
        ("search_runbooks", {"query": "redis", "limit": 11}, "less than or equal to 10"),
        ("list_incidents", {"limit": 0}, "greater than or equal to 1"),
        ("list_incidents", {"limit": 51}, "less than or equal to 50"),
    ],
)
async def test_limits_are_validated(lib, tool, args, message):
    async with Client(server) as client:
        r = await client.call_tool(tool, args)
    assert r.is_error
    assert r.content[0].text.startswith(f"Error executing tool {tool}: ")
    assert message in r.content[0].text


# ------------------------------------------------------------------ the server: get_runbook


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name", ["HighErrorRate", "high-error-rate", "alerts/high-error-rate.md", "alerts\\high-error-rate.md", " HighErrorRate "]
)
async def test_get_runbook_by_alert_name_or_file_name(lib, name):
    async with Client(server) as client:
        r = await client.call_tool("get_runbook", {"name": name})
    assert not r.is_error
    assert r.content[0].text == HIGH_ERROR_RATE.strip()
    assert r.structured_content == {
        "name": "high-error-rate",
        "kind": "runbook",
        "title": "HighErrorRate",
        "text": HIGH_ERROR_RATE.strip(),
        "meta": {},
    }


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["DiskFull", "stale", "2026-10-03-disk-full"], ids=["unknown", "stale-copy", "a-postmortem"])
async def test_get_runbook_of_an_unknown_name_lists_the_available_runbooks(lib, name):
    async with Client(server) as client:
        r = await client.call_tool("get_runbook", {"name": name})
    assert r.is_error
    assert r.content[0].text == f"Error executing tool get_runbook: No runbook named '{name}'. {AVAILABLE_RUNBOOKS}"


# ------------------------------------------------------------------ the server: incidents and postmortems


@pytest.mark.anyio
async def test_list_incidents_newest_first_with_the_first_sentence_of_each_summary(lib):
    async with Client(server) as client:
        r = await client.call_tool("list_incidents", {})
        newest = await client.call_tool("list_incidents", {"limit": 1})
    assert not r.is_error
    assert r.structured_content == {
        "incidents": [
            {
                "id": "2026-10-03-disk-full",
                "date": "2026-10-03",
                "title": "Postgres ran out of disk",
                "services": ["orders", "postgres"],
                "severity": "major",
                "summary": "Every checkout failed for 25 minutes.",
            },
            {
                "id": "2026-09-14-cache-stampede",
                "date": "2026-09-14",
                "title": "Catalogue cache stampede",
                "services": ["gateway", "inventory", "redis"],
                "severity": "minor",
                "summary": "Product pages were slow for 12 minutes.",
            },
        ]
    }
    assert r.content[0].text == (
        "2 past incidents, newest first:\n"
        "- 2026-10-03 2026-10-03-disk-full (major; orders, postgres): Postgres ran out of disk. "
        "Every checkout failed for 25 minutes.\n"
        "- 2026-09-14 2026-09-14-cache-stampede (minor; gateway, inventory, redis): Catalogue cache stampede. "
        "Product pages were slow for 12 minutes."
    )
    assert [i["id"] for i in newest.structured_content["incidents"]] == ["2026-10-03-disk-full"]


@pytest.mark.anyio
async def test_list_incidents_orders_by_the_date_in_the_front_matter(lib):
    write(
        lib.posts / "2026-01-01-misfiled.md",
        "---\ndate: 2026-11-20\nservices: payments\nseverity: minor\n---\n\n# Misfiled\n\n## Summary\n\n"
        + "word " * 60,
    )
    async with Client(server) as client:
        r = await client.call_tool("list_incidents", {})
    incidents = r.structured_content["incidents"]
    assert [i["id"] for i in incidents] == ["2026-01-01-misfiled", "2026-10-03-disk-full", "2026-09-14-cache-stampede"]
    assert incidents[0]["summary"] == ("word " * 60).strip()[:200]  # no sentence end: cut at 200 characters


@pytest.mark.anyio
async def test_list_incidents_shows_a_postmortem_without_front_matter(lib):
    write(
        lib.posts / "2026-11-11-queue-backlog.md",
        "# Queue backlog\n\n## SUMMARY\n\nOrders queued up for 3 minutes. Then they drained.\n",
    )
    async with Client(server) as client:
        r = await client.call_tool("list_incidents", {})
    assert not r.is_error
    [entry] = [i for i in r.structured_content["incidents"] if i["id"] == "2026-11-11-queue-backlog"]
    assert entry == {
        "id": "2026-11-11-queue-backlog",
        "date": "?",
        "title": "Queue backlog",
        "services": [],
        "severity": "?",
        "summary": "Orders queued up for 3 minutes.",  # the Summary heading is found in any case
    }


@pytest.mark.anyio
async def test_list_incidents_and_search_runbooks_have_default_limits(lib):
    for day in range(1, 13):
        write(
            lib.posts / f"2026-08-{day:02d}-blip.md",
            f"---\ndate: 2026-08-{day:02d}\n---\n\n# Blip {day}\n\n## Summary\n\nA short blip.\n",
        )
    async with Client(server) as client:
        incidents = await client.call_tool("list_incidents", {})
        search = await client.call_tool("search_runbooks", {"query": "blip"})
    assert [i["id"] for i in incidents.structured_content["incidents"]] == [  # 10 of the 14
        "2026-10-03-disk-full",
        "2026-09-14-cache-stampede",
        *(f"2026-08-{day:02d}-blip" for day in range(12, 4, -1)),
    ]
    hits = search.structured_content["hits"]
    assert len(hits) == 5  # 12 postmortems match
    assert len({h["name"] for h in hits}) == 5
    assert all(h["name"].endswith("-blip") and h["section"] == "Summary" for h in hits)


@pytest.mark.anyio
async def test_list_incidents_without_postmortems(lib, tmp_path, monkeypatch):
    monkeypatch.setenv("POSTMORTEMS_DIR", str(tmp_path / "empty"))
    async with Client(server) as client:
        r = await client.call_tool("list_incidents", {})
    assert not r.is_error
    assert r.content[0].text == "No postmortems yet."
    assert r.structured_content == {"incidents": []}


@pytest.mark.anyio
async def test_get_postmortem_returns_the_whole_postmortem(lib):
    async with Client(server) as client:
        r = await client.call_tool("get_postmortem", {"incident_id": "2026-10-03-disk-full"})
    assert not r.is_error
    assert r.content[0].text == DISK_FULL_BODY.strip()
    assert r.structured_content == {
        "name": "2026-10-03-disk-full",
        "kind": "postmortem",
        "title": "Postgres ran out of disk",
        "text": DISK_FULL_BODY.strip(),
        "meta": DISK_FULL_META,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("incident_id", ["2026-12-01-nope", "stale", "high-error-rate"])
async def test_get_postmortem_of_an_unknown_id_lists_the_available_postmortems(lib, incident_id):
    async with Client(server) as client:
        r = await client.call_tool("get_postmortem", {"incident_id": incident_id})
    assert r.is_error
    assert r.content[0].text == (
        f"Error executing tool get_postmortem: No postmortem named '{incident_id}'. {AVAILABLE_POSTMORTEMS}"
    )


# ------------------------------------------------------------------ the server: save_postmortem

POSTMORTEM_ARGS = {
    "title": "Checkouts failed while Redis was down",
    "services": ["orders", "redis"],
    "severity": "major",
    "summary": "Every checkout failed for 4 minutes. Redis had stopped.",
    "timeline": "10:02 Redis stops\n10:06 Redis is started again",
    "root_cause": "The Redis container stopped; orders needs Redis for its idempotency keys.",
    "remediation": "Started Redis again with start_service.",
    "lessons": "Alert when Redis stops answering.",
}
NEW_ID = f"{FROZEN_DAY}-checkouts-failed-while-redis-was-down"
NEW_TEXT = (
    "# Checkouts failed while Redis was down\n\n"
    "## Summary\n\nEvery checkout failed for 4 minutes. Redis had stopped.\n\n"
    "## Timeline (UTC)\n\n10:02 Redis stops\n10:06 Redis is started again\n\n"
    "## Root cause\n\nThe Redis container stopped; orders needs Redis for its idempotency keys.\n\n"
    "## What we did\n\nStarted Redis again with start_service.\n\n"
    "## Lessons\n\nAlert when Redis stops answering."
)


@pytest.mark.anyio
async def test_save_postmortem_then_list_incidents_and_get_postmortem_show_it(lib, frozen_clock):
    args = {**POSTMORTEM_ARGS, "title": "  Checkouts failed while Redis was down  ", "services": [" orders ", "redis", "  "]}
    async with Client(server) as client:
        saved = await client.call_tool("save_postmortem", args)
        incidents = await client.call_tool("list_incidents", {})
        doc = await client.call_tool("get_postmortem", {"incident_id": NEW_ID})
        resource = await client.read_resource(f"postmortem://{NEW_ID}")
    assert not saved.is_error
    assert saved.structured_content == {"id": NEW_ID}
    assert saved.content[0].text == f"Saved postmortem {NEW_ID}. Read it with get_postmortem."
    assert files(lib.posts) == ["2026-09-14-cache-stampede.md", "2026-10-03-disk-full.md", f"{NEW_ID}.md"]
    assert files(lib.books / "postmortems") == ["stale.md"]  # the runbooks' own folder is left alone
    assert [i["id"] for i in incidents.structured_content["incidents"]] == [
        NEW_ID,
        "2026-10-03-disk-full",
        "2026-09-14-cache-stampede",
    ]
    assert incidents.structured_content["incidents"][0] == {
        "id": NEW_ID,
        "date": FROZEN_DAY,
        "title": "Checkouts failed while Redis was down",
        "services": ["orders", "redis"],
        "severity": "major",
        "summary": "Every checkout failed for 4 minutes.",
    }
    assert not doc.is_error
    assert doc.structured_content == {
        "name": NEW_ID,
        "kind": "postmortem",
        "title": "Checkouts failed while Redis was down",
        "text": NEW_TEXT,
        "meta": {
            "id": NEW_ID,
            "date": FROZEN_DAY,
            "title": "Checkouts failed while Redis was down",
            "services": "orders, redis",
            "severity": "major",
        },
    }
    assert [(c.mime_type, c.text) for c in resource.contents] == [("text/markdown", NEW_TEXT)]


@pytest.mark.anyio
async def test_save_postmortem_never_overwrites_an_earlier_postmortem(lib, frozen_clock):
    async with Client(server) as client:
        first = await client.call_tool("save_postmortem", POSTMORTEM_ARGS)
        first_text = (lib.posts / f"{NEW_ID}.md").read_text(encoding="utf-8")
        second = await client.call_tool(
            "save_postmortem", {**POSTMORTEM_ARGS, "summary": "Redis stopped again later that day, for 2 minutes."}
        )
    assert [first.structured_content["id"], second.structured_content["id"]] == [NEW_ID, f"{NEW_ID}-2"]
    assert (lib.posts / f"{NEW_ID}.md").read_text(encoding="utf-8") == first_text


@pytest.mark.anyio
async def test_save_postmortem_keeps_a_title_that_hand_written_yaml_would_misread(lib, frozen_clock):
    """': ', quotes and ' #' break a plain YAML value (the malformed-front-matter case below). The
    front matter save_postmortem writes must keep such a title whole, non-ASCII text included."""
    title = 'Payments: "provider" timeouts — 2% of charges failed #2'
    incident_id = f"{FROZEN_DAY}-payments-provider-timeouts-2-of-charges-failed-2"
    async with Client(server) as client:
        saved = await client.call_tool(
            "save_postmortem", {**POSTMORTEM_ARGS, "title": title, "services": ["payments"], "severity": "minor"}
        )
        incidents = await client.call_tool("list_incidents", {"limit": 1})
        doc = await client.call_tool("get_postmortem", {"incident_id": incident_id})
    assert not saved.is_error, saved.content[0].text
    assert saved.structured_content == {"id": incident_id}
    assert not doc.is_error, doc.content[0].text
    assert doc.structured_content["meta"] == {
        "id": incident_id,
        "date": FROZEN_DAY,
        "title": title,
        "services": "payments",
        "severity": "minor",
    }
    assert doc.structured_content["title"] == title
    assert doc.structured_content["text"].startswith(f"# {title}\n\n## Summary\n\n")
    assert [(i["id"], i["title"]) for i in incidents.structured_content["incidents"]] == [(incident_id, title)]


@pytest.mark.anyio
async def test_without_postmortems_dir_a_saved_postmortem_goes_next_to_the_runbooks(lib, monkeypatch, frozen_clock):
    """The default setup: the postmortem lands in RUNBOOKS_DIR/postmortems and is served as a
    postmortem, never as a runbook."""
    monkeypatch.delenv("POSTMORTEMS_DIR")
    async with Client(server) as client:
        saved = await client.call_tool("save_postmortem", POSTMORTEM_ARGS)
        as_runbook = await client.call_tool("get_runbook", {"name": NEW_ID})
        as_postmortem = await client.call_tool("get_postmortem", {"incident_id": NEW_ID})
        incidents = await client.call_tool("list_incidents", {})
    assert saved.structured_content == {"id": NEW_ID}
    assert files(lib.books / "postmortems") == [f"{NEW_ID}.md", "stale.md"]
    assert files(lib.posts) == ["2026-09-14-cache-stampede.md", "2026-10-03-disk-full.md"]  # no longer configured
    assert as_runbook.is_error
    assert as_runbook.content[0].text == f"Error executing tool get_runbook: No runbook named '{NEW_ID}'. {AVAILABLE_RUNBOOKS}"
    assert not as_postmortem.is_error
    assert as_postmortem.structured_content["text"] == NEW_TEXT
    assert {i["id"] for i in incidents.structured_content["incidents"]} == {NEW_ID, "stale"}


MISSING = object()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("severity", "catastrophic", "Input should be 'minor', 'major' or 'critical'"),
        ("summary", "Too short.", "String should have at least 20 characters"),
        ("services", [], "List should have at least 1 item"),
        ("services", ["  ", ""], "Name at least one service."),
        ("title", "Oops", "String should have at least 5 characters"),
        ("root_cause", MISSING, "Field required"),
    ],
    ids=["bad-severity", "short-summary", "no-services", "blank-services", "short-title", "no-root-cause"],
)
async def test_save_postmortem_rejects_bad_arguments_and_writes_nothing(lib, frozen_clock, field, value, message):
    args = dict(POSTMORTEM_ARGS)
    if value is MISSING:
        del args[field]
    else:
        args[field] = value
    before = files(lib.posts)
    async with Client(server) as client:
        r = await client.call_tool("save_postmortem", args)
    assert r.is_error
    assert r.content[0].text.startswith("Error executing tool save_postmortem: ")
    assert message in r.content[0].text
    assert files(lib.posts) == before


@pytest.mark.anyio
@pytest.mark.parametrize(("field", "value"), [("title", " " * 8), ("summary", " " * 25), ("root_cause", " " * 12)])
async def test_save_postmortem_rejects_text_that_is_only_whitespace(lib, frozen_clock, field, value):
    before = files(lib.posts)
    async with Client(server) as client:
        r = await client.call_tool("save_postmortem", {**POSTMORTEM_ARGS, field: value})
    assert r.is_error, r.content[0].text
    assert files(lib.posts) == before


# ------------------------------------------------------------------ the server: resources and prompts


@pytest.mark.anyio
async def test_documents_are_readable_as_resources(lib):
    async with Client(server) as client:
        by_name = await client.read_resource("runbook://high-error-rate")
        by_alert = await client.read_resource("runbook://HighErrorRate")
        postmortem = await client.read_resource("postmortem://2026-10-03-disk-full")
        index = await client.read_resource("runbooks://index")
    for result, text in [
        (by_name, HIGH_ERROR_RATE.strip()),
        (by_alert, HIGH_ERROR_RATE.strip()),
        (postmortem, DISK_FULL_BODY.strip()),
    ]:
        assert [(c.mime_type, c.text) for c in result.contents] == [("text/markdown", text)]
    assert [(c.mime_type, c.text) for c in index.contents] == [
        (
            "text/markdown",
            "# Runbooks and postmortems\n\n"
            "- HighErrorRate: runbook://high-error-rate (alerts)\n"
            "- redis: runbook://redis (services)\n"
            "- Catalogue cache stampede: postmortem://2026-09-14-cache-stampede (postmortems)\n"
            "- Postgres ran out of disk: postmortem://2026-10-03-disk-full (postmortems)",
        )
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("uri", "message"),
    [
        ("runbook://nope", f"No runbook named 'nope'. {AVAILABLE_RUNBOOKS}"),
        ("runbook://stale", f"No runbook named 'stale'. {AVAILABLE_RUNBOOKS}"),
        ("postmortem://nope", f"No postmortem named 'nope'. {AVAILABLE_POSTMORTEMS}"),
    ],
)
async def test_reading_an_unknown_document_fails(lib, uri, message):
    async with Client(server) as client:
        with pytest.raises(MCPError) as error:
            await client.read_resource(uri)
    assert error.value.message == message
    assert error.value.code == INVALID_PARAMS  # the caller named no document, the server did not crash


@pytest.mark.anyio
async def test_prompts_include_their_arguments():
    notes = "Redis stopped at 10:02; checkouts failed for 4 minutes until it was started again."
    async with Client(server) as client:
        with_service = await client.get_prompt("triage", {"alert": "HighErrorRate", "service": "orders"})
        without_service = await client.get_prompt("triage", {"alert": "HighLatency"})
        postmortem = await client.get_prompt("write_postmortem", {"incident": notes})
    assert [m.role for m in (*with_service.messages, *without_service.messages, *postmortem.messages)] == ["user"] * 3
    triage = with_service.messages[0].content.text
    assert triage.startswith("The alert HighErrorRate on orders is firing.")
    assert "get_runbook" in triage
    assert without_service.messages[0].content.text.startswith("The alert HighLatency is firing.")
    written = postmortem.messages[0].content.text
    assert f"\n\n{notes}\n\n" in written
    assert "save_postmortem" in written


@pytest.mark.anyio
async def test_one_malformed_front_matter_does_not_break_the_other_documents(lib):
    write(
        lib.posts / "2026-11-01-written-by-hand.md",
        "---\nid: 2026-11-01-written-by-hand\ndate: 2026-11-01\ntitle: Payments: provider timeouts\n"
        "services: payments\nseverity: minor\n---\n\n# Payments: provider timeouts\n\n## Summary\n\nCharges timed out.\n",
    )
    async with Client(server) as client:
        runbook_result = await client.call_tool("get_runbook", {"name": "redis"})
        incidents = await client.call_tool("list_incidents", {})
    assert not runbook_result.is_error, runbook_result.content[0].text
    assert runbook_result.structured_content["name"] == "redis"
    assert not incidents.is_error, incidents.content[0].text
    assert {"2026-09-14-cache-stampede", "2026-10-03-disk-full"} <= {i["id"] for i in incidents.structured_content["incidents"]}


# ------------------------------------------------------------------ the real runbooks (read-only)


def alert_rules() -> list[dict]:
    data = yaml.safe_load(ALERT_RULES.read_text(encoding="utf-8"))
    return [rule for group in data["groups"] for rule in group["rules"]]


def test_every_alert_rule_names_a_runbook_that_exists(real_runbooks):
    runbooks = {d.name for d in library.load() if d.kind == "runbook"}
    rules = alert_rules()
    assert rules
    for rule in rules:
        annotation = rule.get("annotations", {}).get("runbook")
        assert annotation, f"{rule['alert']} has no runbook annotation"
        assert library.canonical(annotation) in runbooks, f"{rule['alert']}: no runbook '{annotation}'"


@pytest.mark.anyio
async def test_get_runbook_serves_the_runbook_of_every_alert_rule(real_runbooks):
    rules = alert_rules()
    assert rules
    async with Client(server) as client:
        for rule in rules:
            name = rule["annotations"]["runbook"]
            r = await client.call_tool("get_runbook", {"name": name})
            assert not r.is_error, r.content[0].text
            assert (r.structured_content["kind"], r.structured_content["name"]) == ("runbook", library.canonical(name))


def test_every_service_has_a_service_runbook(real_runbooks):
    services = {d.name for d in library.load() if d.kind == "runbook" and d.category == "services"}
    expected = {*APP_SERVICES, "postgres", "redis", "payment-provider"}
    assert expected <= services, f"no service runbook for {sorted(expected - services)}"


def test_every_postmortem_has_complete_front_matter(real_runbooks):
    paths = sorted((REAL_RUNBOOKS / "postmortems").glob("*.md"))
    assert paths
    docs = {d.name: d for d in library.load() if d.kind == "postmortem"}
    assert set(docs) == {p.stem for p in paths}
    for path in paths:
        meta, _ = library.split_front_matter(path.read_text(encoding="utf-8"))
        missing = {"id", "date", "title", "services", "severity"} - meta.keys()
        assert not missing, f"{path.name} has no {sorted(missing)}"
        assert meta["id"] == path.stem, path.name
        assert all(meta[key].strip() for key in ("title", "services")), path.name
        assert date.fromisoformat(meta["date"]), path.name
        assert meta["severity"] in {"minor", "major", "critical"}, path.name
        assert docs[path.stem].title == meta["title"], path.name


def test_no_runbook_or_postmortem_gives_away_a_chaos_scenario(real_runbooks):
    """Evaluation integrity: the agents must find faults from evidence, not from the runbooks."""
    scenario_ids = sorted(p.stem.lower() for p in SCENARIOS.iterdir() if p.suffix in (".yaml", ".yml"))
    assert scenario_ids
    paths = sorted(REAL_RUNBOOKS.rglob("*.md"))
    assert paths
    for path in paths:
        text = f"{path.relative_to(REAL_RUNBOOKS).as_posix()}\n{path.read_text(encoding='utf-8')}".lower()
        assert "chaos" not in text, path
        leaked = [scenario for scenario in scenario_ids if scenario in text]
        assert not leaked, f"{path} names chaos scenarios {leaked}"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("QueuePool timeout inventory", "inventory"),
        # The error inventory really logs, pasted without naming the service.
        ("QueuePool limit of size 5 overflow 0 reached, connection timed out", "inventory"),
        ("payment provider timed out", "payments"),
        ("p95 latency high", "high-latency"),
        ("No space left on device", "2026-10-03-orders-disk-full"),  # an error message from a past incident
        ("product pages slow after cache flush", "2026-09-14-catalogue-cache-stampede"),
        ("redis connection refused", "redis"),
        # The errors orders really logs when Redis is down (seen in the live evidence eval).
        ("idempotency store unavailable Timeout connecting to server", "redis"),
        ("Error 111 connecting to redis:6379", "redis"),
    ],
)
async def test_realistic_queries_find_the_expected_document_first(real_runbooks, query, expected):
    async with Client(server) as client:
        r = await client.call_tool("search_runbooks", {"query": query})
    assert not r.is_error
    hits = r.structured_content["hits"]
    assert hits, f"nothing found for {query!r}"
    assert hits[0]["name"] == expected, [(h["name"], h["section"], h["score"]) for h in hits]
