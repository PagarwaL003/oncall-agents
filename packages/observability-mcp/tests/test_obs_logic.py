"""Pure logic of the oncall_observability package: settings, formatting, log patterns,
metric comparisons and trace analysis.

No MCP and no HTTP here: every function is called directly with hand-built inputs, so every
expected value below follows from those inputs. Times are anchored at NOW (14:00:00Z) and every
renderer gets NOW explicitly, so nothing depends on the wall clock.
"""

from __future__ import annotations

import json
import re
from dataclasses import fields, replace
from datetime import UTC, datetime

import pytest

from oncall_observability import backends, config, fmt, logs, metrics, traces
from oncall_observability.backends import LogLine
from oncall_observability.config import Settings

NOW = datetime(2025, 12, 11, 14, 0, tzinfo=UTC).timestamp()  # 14:00:00Z
NOW_NS = int(NOW) * 10**9

# OTLP span kinds.
INTERNAL, SERVER, CLIENT = 1, 2, 3


# config.Settings.from_env


def test_every_setting_has_an_environment_variable():
    assert set(config.ENV) == {f.name for f in fields(Settings)}
    assert all(var.startswith("OBS_") for var in config.ENV.values())


def test_defaults_when_nothing_is_set():
    s = Settings.from_env({})
    assert s == Settings()
    assert (s.prometheus_url, s.loki_url, s.jaeger_url) == (
        "http://127.0.0.1:9090",
        "http://127.0.0.1:3100",
        "http://127.0.0.1:16686",
    )
    assert (s.service_label, s.requests_metric, s.status_label, s.route_label) == (
        "service",
        "http_requests_total",
        "status",
        "route",
    )
    assert (s.duration_metric, s.build_info_metric, s.version_label) == (
        "http_request_duration_seconds",
        "app_build_info",
        "version",
    )
    assert s.loki_service_label == "service_name"
    assert (s.error_ratio_threshold, s.latency_threshold_s, s.timeout_s) == (0.05, 1.0, 10.0)
    assert s.ignored_services == frozenset({"jaeger"})


def test_blank_and_unrelated_variables_keep_the_defaults():
    environ = {
        "OBS_PROMETHEUS_URL": "   ",
        "OBS_IGNORED_SERVICES": "",
        "OBS_ERROR_RATIO_THRESHOLD": " \t",
        "OBS_SERVICE_LABEL": "",
        "OBS_SOMETHING_ELSE": "x",
        "PATH": "/usr/bin",
    }
    assert Settings.from_env(environ) == Settings()


OVERRIDES = [
    # URLs lose their trailing slashes (paths are joined onto them) and surrounding blanks.
    ("OBS_PROMETHEUS_URL", "http://prometheus:9090/", "prometheus_url", "http://prometheus:9090"),
    ("OBS_LOKI_URL", "  http://loki:3100//  ", "loki_url", "http://loki:3100"),
    ("OBS_JAEGER_URL", "https://tracing.example.com/jaeger/", "jaeger_url", "https://tracing.example.com/jaeger"),
    # Plain metric and label names.
    ("OBS_SERVICE_LABEL", "job", "service_label", "job"),
    ("OBS_REQUESTS_METRIC", "shop_requests_total", "requests_metric", "shop_requests_total"),
    ("OBS_STATUS_LABEL", "code", "status_label", "code"),
    ("OBS_ROUTE_LABEL", "handler", "route_label", "handler"),
    ("OBS_DURATION_METRIC", "shop:request_latency_seconds", "duration_metric", "shop:request_latency_seconds"),
    ("OBS_BUILD_INFO_METRIC", "build_info", "build_info_metric", "build_info"),
    ("OBS_VERSION_LABEL", "git_sha", "version_label", "git_sha"),
    ("OBS_LOKI_SERVICE_LABEL", "app", "loki_service_label", "app"),
    # Numbers.
    ("OBS_ERROR_RATIO_THRESHOLD", "0.1", "error_ratio_threshold", 0.1),
    ("OBS_LATENCY_THRESHOLD_S", "2", "latency_threshold_s", 2.0),
    ("OBS_HTTP_TIMEOUT_S", " 2.5 ", "timeout_s", 2.5),
    # A comma list, blanks and empty items dropped.
    (
        "OBS_IGNORED_SERVICES",
        "jaeger, loadgen,,otel-collector ,",
        "ignored_services",
        frozenset({"jaeger", "loadgen", "otel-collector"}),
    ),
]


@pytest.mark.parametrize(("var", "raw", "field", "expected"), OVERRIDES, ids=[case[0] for case in OVERRIDES])
def test_each_variable_overrides_only_its_own_setting(var, raw, field, expected):
    s = Settings.from_env({var: raw})
    value = getattr(s, field)
    assert value == expected
    assert type(value) is type(expected)
    assert replace(s, **{field: getattr(Settings(), field)}) == Settings()


def test_the_override_cases_cover_every_variable():
    assert {case[0] for case in OVERRIDES} == set(config.ENV.values())


def test_the_ignored_services_list_replaces_the_default():
    assert Settings.from_env({"OBS_IGNORED_SERVICES": "loadgen"}).ignored_services == frozenset({"loadgen"})


def test_from_env_reads_the_process_environment_by_default(monkeypatch):
    for var in config.ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OBS_LOKI_URL", "http://loki.internal:3100/")
    monkeypatch.setenv("OBS_LATENCY_THRESHOLD_S", "0.5")
    s = Settings.from_env()
    assert s == replace(Settings(), loki_url="http://loki.internal:3100", latency_threshold_s=0.5)


@pytest.mark.parametrize(
    ("var", "raw"),
    [
        ("OBS_ERROR_RATIO_THRESHOLD", "five percent"),
        ("OBS_LATENCY_THRESHOLD_S", "1,5"),
        ("OBS_HTTP_TIMEOUT_S", "10s"),
    ],
)
def test_a_number_setting_that_is_not_a_number_is_rejected_by_name(var, raw):
    with pytest.raises(ValueError) as caught:
        Settings.from_env({var: raw})
    message = str(caught.value)
    assert var in message
    assert repr(raw) in message
    assert "not a number" in message


@pytest.mark.parametrize(
    ("var", "raw"),
    [
        ("OBS_SERVICE_LABEL", 'service"} or vector(1) #'),  # would close the selector and inject PromQL
        ("OBS_SERVICE_LABEL", "service{x}"),
        ("OBS_REQUESTS_METRIC", "http_requests_total or up"),
        ("OBS_STATUS_LABEL", 'status="5'),
        ("OBS_ROUTE_LABEL", "route\nx"),
        ("OBS_DURATION_METRIC", "latency{le}"),
        ("OBS_BUILD_INFO_METRIC", "build-info"),
        ("OBS_VERSION_LABEL", "1version"),
        ("OBS_LOKI_SERVICE_LABEL", "service.name"),  # an OTLP attribute, not a Loki label
    ],
)
def test_a_name_that_is_not_a_plain_metric_or_label_name_is_rejected_by_name(var, raw):
    with pytest.raises(ValueError) as caught:
        Settings.from_env({var: raw})
    message = str(caught.value)
    assert message.startswith(f"{var}=")
    assert "not a valid metric or label name" in message


@pytest.mark.parametrize("var", ["OBS_ERROR_RATIO_THRESHOLD", "OBS_LATENCY_THRESHOLD_S"])
def test_a_nan_threshold_is_rejected(var):
    with pytest.raises(ValueError, match=var):
        Settings.from_env({var: "nan"})


# fmt


def test_clock_is_the_utc_time_of_day():
    assert fmt.clock(NOW) == "14:00:00Z"
    assert fmt.clock(NOW + 3 * 3600 + 2 * 60 + 15.999) == "17:02:15Z"  # fractions are cut, not rounded


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "0s"),
        (45, "45s"),
        (59.4, "59s"),
        (59.6, "1m00s"),
        (60, "1m00s"),
        (192, "3m12s"),
        (3599, "59m59s"),
        (3600, "1h00m"),
        (3659, "1h00m"),
        (7500, "2h05m"),
        (90000, "25h00m"),
        (-5, "0s"),  # a timestamp slightly in the future
    ],
)
def test_age(seconds, text):
    assert fmt.age(seconds) == text


def test_when_is_the_clock_time_and_the_age():
    assert fmt.when(NOW - 192, NOW) == "13:56:48Z (3m12s ago)"
    assert fmt.when(NOW - 7500, NOW) == "11:55:00Z (2h05m ago)"


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, "n/a"),
        (0, "0 ms"),
        (0.0004, "0 ms"),
        (0.12, "120 ms"),
        (0.999, "999 ms"),
        (1, "1.00 s"),
        (2.05, "2.05 s"),
        (61.5, "61.50 s"),
    ],
)
def test_secs(value, text):
    assert fmt.secs(value) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [(0, "0.0 ms"), (0.4, "0.4 ms"), (9.94, "9.9 ms"), (10, "10 ms"), (12.6, "13 ms"), (2001, "2001 ms")],
)
def test_millis(value, text):
    assert fmt.millis(value) == text


@pytest.mark.parametrize(
    ("ratio", "text"), [(None, "n/a"), (0, "0.0%"), (0.05, "5.0%"), (0.123, "12.3%"), (1, "100.0%")]
)
def test_pct(ratio, text):
    assert fmt.pct(ratio) == text


@pytest.mark.parametrize(("value", "text"), [(None, "n/a"), (0, "0.00/s"), (0.25, "0.25/s"), (3, "3.00/s")])
def test_rate(value, text):
    assert fmt.rate(value) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, "n/a"),
        (3.0, "3"),
        (-2.0, "-2"),
        (0.5, "0.5"),
        (12.5, "12.5"),
        (0.12345, "0.123"),
        (123.456, "123"),
        (999.4, "999"),
        # From 1000 on, num() prints whole numbers so that no value comes out in scientific notation.
        (999.95, "1000"),
        (1234.7, "1235"),
        (123456.789, "123457"),
    ],
)
def test_num(value, text):
    assert fmt.num(value) == text


@pytest.mark.parametrize(
    ("value", "text"), [(None, "n/a"), (0, "0 MiB"), (512 * 2**20, "512 MiB"), (100 * 2**20 + 1, "100 MiB")]
)
def test_mib(value, text):
    assert fmt.mib(value) == text


def test_series_sorts_the_labels_and_leaves_out_the_dropped_ones():
    metric = {"__name__": "http_requests_total", "status": "502", "service": "orders", "instance": "orders:8000"}
    assert fmt.series(metric) == 'http_requests_total{instance="orders:8000",service="orders",status="502"}'
    assert fmt.series(metric, drop=("instance",)) == 'http_requests_total{service="orders",status="502"}'
    assert fmt.series({"__name__": "up", "instance": "x"}, drop=("instance",)) == "up"
    assert fmt.series({"__name__": "up"}) == "up"
    assert fmt.series({"service": "orders"}) == '{service="orders"}'
    assert fmt.series({}) == "{}"


def test_result_carries_the_text_and_the_same_facts_as_structured_content():
    summary = metrics.ServiceSummary(service="orders", status="ok", request_rate=1.5)
    res = fmt.result("orders: OK", summary)
    assert [c.text for c in res.content] == ["orders: OK"]
    assert res.structured_content == summary.model_dump(mode="json")
    assert res.structured_content["request_rate"] == 1.5
    assert res.structured_content["error_ratio"] is None
    assert not res.is_error


# backends: parse_number and rfc3339


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ("1.5", 1.5),
        ("0", 0.0),
        ("-2", -2.0),
        ("1e3", 1000.0),
        ("NaN", None),
        ("+Inf", None),
        ("-Inf", None),
    ],
)
def test_parse_number(raw, value):
    assert backends.parse_number(raw) == value


def test_parse_number_rejects_text_that_is_no_number():
    with pytest.raises(ValueError):
        backends.parse_number("n/a")


def test_rfc3339():
    assert backends.rfc3339(0) == "1970-01-01T00:00:00.000000Z"
    assert backends.rfc3339(NOW + 135.25) == "2025-12-11T14:02:15.250000Z"


# logs: patterns and LogQL


@pytest.mark.parametrize(
    ("message", "pattern"),
    [
        ("timed out after 50 ms (order 5f3a2b1c-1234-4abc-8def-0123456789ab)", "timed out after <n> ms (order <id>)"),
        ("trace 4bf92f3577b34da6a3ce929d0e0e4736 span 00f067aa0ba902b7", "trace <id> span <id>"),
        ("cache key deadbeefcafe", "cache key deadbeefcafe"),  # hex letters without a digit: a word
        ("connect to 10.0.3.7:5432 refused", "connect to <ip>:<n> refused"),
        ("user 'alice' not found in \"eu-west\"", "user '<s>' not found in \"<s>\""),
        ("retry 3 of 5 in 0.25 s", "retry <n> of <n> in <n> s"),
        ("POST /checkout 502 90ms", "POST /checkout 502 <n>ms"),  # the status code stays
        ("upstream answered 503", "upstream answered 503"),
        ("took 1500 ms", "took <n> ms"),
        ("v2 http2 abc123 order-42", "v2 http2 abc123 order-<n>"),  # numbers glued to a word stay
        ('boom 42\nTraceback (most recent call last):\n  File "app.py", line 12', "boom <n>"),
    ],
)
def test_normalize(message, pattern):
    assert logs.normalize(message) == pattern


def test_lines_that_differ_only_in_values_share_a_pattern():
    a = logs.normalize("payment 7d3c2b1a-0000-4000-8000-00000000abcd failed after 31 ms from 10.0.0.7")
    b = logs.normalize("payment 0a1b2c3d-1111-4111-9111-111111111111 failed after 2048 ms from 172.18.0.4")
    assert a == b == "payment <id> failed after <n> ms from <ip>"


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("one line", "one line"),
        ("first\nsecond", "first ..."),
        ("ends with a newline\n", "ends with a newline"),
        ("x" * 300, "x" * 300),
        ("x" * 301, "x" * 300 + " ..."),
    ],
)
def test_first_line(text, shown):
    assert logs.first_line(text) == shown


def test_a_loki_line_becomes_an_entry():
    labels = {"service_name": "orders", "severity_text": "WARN", "exception_type": "", "trace_id": "4bf92f35"}
    entry = logs._entry(LogLine(ts=NOW, line="retrying payment\nattempt 2", labels=labels), "service_name")
    assert entry == logs.LogEntry(ts=NOW, service="orders", level="warn", message="retrying payment ...",
                                  exception_type=None, trace_id="4bf92f35")
    bare = logs._entry(LogLine(ts=NOW, line="boom", labels={"detected_level": "error"}), "service_name")
    assert (bare.service, bare.level, bare.exception_type, bare.trace_id) == ("?", "error", None, None)


@pytest.mark.parametrize(
    ("template", "fragment"),
    [
        ("timed out after <n> ms (order <id>)", "timed out after"),
        ("user '<s>' not found", "not found"),
        ("connect to <ip>:<n> refused", "connect to"),
        ("abcdefgh <n>", "abcdefgh"),  # 8 characters are enough
        ("abcdefg <n>", None),  # 7 are not
        ("retry <n> of <n>", None),
        ("<n> <n>", None),
        ("", None),
    ],
)
def test_literal_fragment(template, fragment):
    assert logs.literal_fragment(template) == fragment


@pytest.mark.parametrize(
    ("value", "quoted"),
    [
        ("orders", '"orders"'),
        ('say "hi"', '"say \\"hi\\""'),
        ("C:\\temp", '"C:\\\\temp"'),
        ('\\"', '"\\\\\\""'),
    ],
)
def test_logql_string_escapes_backslashes_and_quotes(value, quoted):
    assert logs.logql_string(value) == quoted
    assert json.loads(quoted) == value  # LogQL reads these escapes back like JSON does


def test_selector_picks_one_service_or_all():
    assert logs.selector("service_name", "orders") == '{service_name="orders"}'
    assert logs.selector("service_name", "") == '{service_name=~".+"}'
    assert logs.selector("app", 'or"ders') == '{app="or\\"ders"}'


def test_selector_over_all_services_leaves_out_the_ignored_ones():
    assert logs.selector("service_name", "", frozenset({"loadgen", "jaeger"})) == (
        '{service_name=~".+",service_name!~"jaeger|loadgen"}'
    )
    # names are regex-escaped, so "a.b" excludes only a.b, not aXb
    assert logs.selector("app", "", frozenset({"a.b"})) == '{app=~".+",app!~"a\\\\.b"}'
    # one service is asked for by name, ignored or not
    assert logs.selector("app", "jaeger", frozenset({"jaeger"})) == '{app="jaeger"}'


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        ("", ""),
        ("error", ' | detected_level=~"critical|fatal|error"'),
        ("warn", ' | detected_level=~"critical|fatal|error|warn"'),
        ("info", ' | detected_level=~"critical|fatal|error|warn|info"'),
    ],
)
def test_level_filter_keeps_the_level_and_worse(level, expected):
    assert logs.level_filter(level) == expected


def logql_regex(line_filter: str) -> str:
    """The regular expression inside a LogQL ' |~ "..."' filter, unquoted."""
    assert line_filter.startswith(" |~ ")
    return json.loads(line_filter.removeprefix(" |~ "))


def test_text_filter():
    assert logs.text_filter("") == ""
    assert logs.text_filter("timeout") == ' |~ "(?i)timeout"'


@pytest.mark.parametrize(
    "text", ["a.b(c)", "1+1=2?", "[x]{y}", "^start$", "a|b", "what?*", "C:\\path\\file", 'say "hi"']
)
def test_text_filter_finds_the_text_literally_in_any_case(text):
    regex = logql_regex(logs.text_filter(text))
    assert re.search(regex, f"before {text.swapcase()} after")
    assert re.fullmatch(regex, text.upper())


@pytest.mark.parametrize(
    ("text", "near_miss"),
    [
        ("a.b(c)", "axbc"),  # what the text would match as a regex
        ("1+1=2?", "11=2"),
        ("[x]{y}", "x{y}"),
        ("^start$", "start"),
        ("a|b", "b"),
    ],
)
def test_text_filter_escapes_regex_metacharacters(text, near_miss):
    assert re.search(logql_regex(logs.text_filter(text)), near_miss) is None


# logs: grouping lines into patterns


def log(ago: float, text: str, service: str = "payments", **labels: str) -> LogLine:
    return LogLine(ts=NOW - ago, line=text, labels={"service_name": service, **labels})


def test_group_counts_lines_by_service_and_pattern():
    lines = [
        log(20, "provider call timed out after 80 ms (order 0b1c2d3e-0000-4000-8000-000000000002)",
            detected_level="error", exception_type="httpx.ReadTimeout", trace_id="trace-older"),
        log(10, "provider call timed out after 50 ms (order 0b1c2d3e-0000-4000-8000-000000000001)\n"
                "Traceback (most recent call last):",
            detected_level="error", exception_type="httpx.ReadTimeout", trace_id="trace-newest"),
        log(30, "provider call timed out after 75 ms (order 0b1c2d3e-0000-4000-8000-000000000003)",
            severity_text="ERROR", exception_type="TimeoutError"),
        log(15, "provider call timed out after 60 ms (order 0b1c2d3e-0000-4000-8000-000000000004)",
            service="orders", detected_level="warn"),
        log(40, "cache miss for key 'cart:1'", detected_level="warn"),
        log(50, "cache miss for key 'cart:2'", severity_text="WARN"),
        LogLine(ts=NOW - 5, line="shutting down", labels={}),
    ]
    patterns = logs.group(lines, "service_name")
    assert [(p.service, p.pattern, p.count, p.level) for p in patterns] == [
        ("payments", "provider call timed out after <n> ms (order <id>)", 3, "error"),
        ("payments", "cache miss for key '<s>'", 2, "warn"),
        ("?", "shutting down", 1, "?"),
        ("orders", "provider call timed out after <n> ms (order <id>)", 1, "warn"),
    ]

    timeouts, cache_misses = patterns[0], patterns[1]
    assert timeouts.exception_types == ["httpx.ReadTimeout", "TimeoutError"]
    assert (timeouts.first_seen, timeouts.last_seen) == (NOW - 30, NOW - 10)
    # The example is the newest line (first line only), with its trace id.
    assert timeouts.example == "provider call timed out after 50 ms (order 0b1c2d3e-0000-4000-8000-000000000001) ..."
    assert timeouts.example_trace_id == "trace-newest"
    assert timeouts.first_seen_in_lookback is None

    assert cache_misses.exception_types == []
    assert (cache_misses.first_seen, cache_misses.last_seen) == (NOW - 50, NOW - 40)
    assert cache_misses.example == "cache miss for key 'cart:1'"
    assert cache_misses.example_trace_id is None


def test_group_reports_the_most_common_level():
    lines = [
        log(1, "retrying", detected_level="warn"),  # the newest line
        log(2, "retrying", detected_level="error"),
        log(3, "retrying", detected_level="error"),
    ]
    [pattern] = logs.group(lines, "service_name")
    assert (pattern.count, pattern.level) == (3, "error")


def test_group_keeps_the_three_most_common_exception_types():
    kinds = ["A"] * 4 + ["B"] * 3 + ["C"] * 2 + ["D"]
    lines = [log(i, "boom", detected_level="error", exception_type=kind) for i, kind in enumerate(kinds)]
    [pattern] = logs.group(lines, "service_name")
    assert pattern.count == 10
    assert pattern.exception_types == ["A", "B", "C"]


def test_group_of_nothing_is_empty():
    assert logs.group([], "service_name") == []


# logs: rendering


def test_render_search_lists_the_entries():
    found = logs.LogSearch(
        query='{service_name="payments"} | detected_level=~"critical|fatal|error" |~ "(?i)timed out"',
        window_minutes=15,
        total_matches=7,
        entries=[
            logs.LogEntry(ts=NOW - 30, service="payments", level="error", message="provider call failed",
                          exception_type="httpx.ReadTimeout", trace_id="4bf92f35"),
            logs.LogEntry(ts=NOW - 90, service="payments", level="error", message="httpx.ReadTimeout: timed out",
                          exception_type="httpx.ReadTimeout"),
        ],
    )
    assert logs.render_search(found, "payments", "timed out", "error").splitlines() == [
        'Logs from payments, level error or worse, containing "timed out", last 15m: '
        "2 of 7 matching lines, newest first:",
        "13:59:30Z payments ERROR provider call failed [httpx.ReadTimeout] (trace 4bf92f35)",
        "13:58:30Z payments ERROR httpx.ReadTimeout: timed out",  # the type is already in the message
    ]


def test_render_search_without_matches():
    found = logs.LogSearch(query='{service_name=~".+"}', window_minutes=5, total_matches=0, entries=[])
    assert logs.render_search(found, "", "", "") == "Logs from all services, last 5m: no matching lines."


def error_patterns(*patterns: logs.ErrorPattern, totals=None, sampled_lines=20) -> logs.ErrorPatterns:
    return logs.ErrorPatterns(
        window_minutes=15,
        lookback_minutes=60,
        totals=totals if totals is not None else {"payments": {"error": 12, "warn": 3}, "orders": {"error": 5}},
        sampled_lines=sampled_lines,
        patterns=list(patterns),
    )


def test_render_patterns():
    report = error_patterns(
        logs.ErrorPattern(service="payments", level="error", pattern="provider call timed out after <n> ms", count=12,
                          exception_types=["httpx.ReadTimeout"], first_seen=NOW - 600, last_seen=NOW - 5,
                          first_seen_in_lookback=NOW - 610, example="provider call timed out after 50 ms",
                          example_trace_id="4bf92f35"),
        logs.ErrorPattern(service="orders", level="error", pattern="payment failed: <n>", count=5,
                          first_seen=NOW - 300, last_seen=NOW - 60, first_seen_in_lookback=NOW - 3600,
                          example="payment failed: 42"),
        logs.ErrorPattern(service="payments", level="warn", pattern="retrying <n>", count=3,
                          first_seen=NOW - 200, last_seen=NOW - 100, example="retrying 1"),
    )
    assert logs.render_patterns(report, NOW).splitlines() == [
        "Error and warning logs in the last 15m: orders 5 error; payments 12 error / 3 warn.",
        "Patterns in all 20 lines (ids and numbers replaced), most frequent first:",
        "1. payments ERROR x12 [httpx.ReadTimeout], first seen 13:49:50Z (10m10s ago), last seen 13:59:55Z (5s ago)",
        "   pattern: provider call timed out after <n> ms",
        "   example: provider call timed out after 50 ms (trace 4bf92f35)",
        "2. orders ERROR x5, already present 60m ago, last seen 13:59:00Z (1m00s ago)",
        "   pattern: payment failed: <n>",
        "   example: payment failed: 42",
        # No lookback search result: the first time in the sample stands in.
        "3. payments WARN x3, first seen 13:56:40Z (3m20s ago), last seen 13:58:20Z (1m40s ago)",
        "   pattern: retrying <n>",
        "   example: retrying 1",
    ]


@pytest.mark.parametrize(
    ("after_lookback_start", "phrase"),
    [
        (0, "already present 60m ago"),
        (60, "already present 60m ago"),
        (61, "first seen 13:01:01Z (58m59s ago)"),
    ],
)
def test_render_patterns_says_already_present_for_the_first_minute_of_the_lookback(after_lookback_start, phrase):
    first = NOW - 3600 + after_lookback_start
    report = error_patterns(
        logs.ErrorPattern(service="orders", level="error", pattern="boom", count=1, first_seen=NOW - 60,
                          last_seen=NOW - 60, first_seen_in_lookback=first, example="boom"),
    )
    assert f"1. orders ERROR x1, {phrase}, last seen 13:59:00Z (1m00s ago)" in logs.render_patterns(report, NOW)


def test_render_patterns_says_when_only_the_newest_lines_were_grouped():
    report = error_patterns(
        logs.ErrorPattern(service="orders", level="error", pattern="boom", count=1000, first_seen=NOW - 60,
                          last_seen=NOW, example="boom"),
        totals={"orders": {"error": 4000}},
        sampled_lines=1000,
    )
    lines = logs.render_patterns(report, NOW).splitlines()
    assert lines[1] == "Patterns in the newest 1000 of 4000 lines (ids and numbers replaced), most frequent first:"


def test_render_patterns_without_errors():
    report = error_patterns(totals={}, sampled_lines=0)
    assert logs.render_patterns(report, NOW) == "No error or warning logs in the last 15m."


# metrics: PromQL building blocks


@pytest.mark.parametrize(
    ("value", "escaped"), [("orders", "orders"), ('a"b', 'a\\"b'), ("a\\b", "a\\\\b"), ('\\"', '\\\\\\"')]
)
def test_esc(value, escaped):
    assert metrics.esc(value) == escaped


def test_windows_are_now_and_the_30_minutes_before():
    assert metrics.windows(15) == ("[15m]", "[30m] offset 15m")
    assert metrics.windows(5) == ("[5m]", "[30m] offset 5m")


def test_queries_select_one_service_or_every_service():
    s = Settings()
    assert metrics.Queries(s, "orders").sel() == '{service="orders"}'
    assert metrics.Queries(s, "orders").sel('route="/checkout"') == '{service="orders",route="/checkout"}'
    assert metrics.Queries(s).sel() == '{service!=""}'
    assert metrics.Queries(s, "orders").sel_5xx() == '{service="orders",status=~"5.."}'
    assert metrics.Queries(s).sel_5xx() == '{service!="",status=~"5.."}'
    assert metrics.Queries(s, 'or"ders\\').sel() == '{service="or\\"ders\\\\"}'


def test_queries_use_the_configured_labels():
    s = Settings(service_label="job", status_label="code")
    assert metrics.Queries(s, "orders").sel_5xx() == '{job="orders",code=~"5.."}'


def test_signal_queries_per_kind():
    q = metrics.Queries(Settings(), "payments")
    assert metrics.signal_query("counter", "payments_failed_total", q, "[15m]") == (
        'sum without (instance, job, service) (rate(payments_failed_total{service="payments"}[15m]))'
    )
    assert metrics.signal_query("histogram p95", "provider_seconds", q, "[30m] offset 15m") == (
        "histogram_quantile(0.95, sum without (instance, job, service) "
        '(rate(provider_seconds_bucket{service="payments"}[30m] offset 15m)))'
    )
    assert metrics.signal_query("gauge", "db_pool_in_use", q, "[15m]") == (
        'max without (instance, job, service) (avg_over_time(db_pool_in_use{service="payments"}[15m]))'
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Prometheus writes nanoseconds, which datetime does not take: they are cut to microseconds.
        ("2025-12-11T14:02:15.123456789Z", datetime(2025, 12, 11, 14, 2, 15, 123456, tzinfo=UTC).timestamp()),
        ("2025-12-11T14:02:15Z", NOW + 135),
        ("2025-12-11T15:02:15.5+01:00", NOW + 135.5),
        (None, None),
        ("", None),
        ("yesterday", None),
    ],
)
def test_parse_time(raw, expected):
    assert metrics._parse_time(raw) == expected


# metrics: onsets and versions


def points(*values: float, start: float = NOW - 3600, step: float = 15) -> list[tuple[float, float]]:
    return [(start + i * step, value) for i, value in enumerate(values)]


@pytest.mark.parametrize(
    ("values", "since_index"),
    [
        ([0.0, 0.01, 0.02, 0.0], None),  # never above
        ([0.0, 0.0, 0.1, 0.2, 0.3], 2),  # above since index 2
        ([0.0, 0.05, 0.05], 1),  # at the threshold counts as above
        ([0.1, 0.1, 0.0, 0.0, 0.1, 0.1], 0),  # two dips in a row do not end a stretch
        ([0.1, 0.1, 0.0, 0.0, 0.0, 0.1, 0.1], 5),  # three do
        ([0.1, 0.1, 0.1, 0.0, 0.0], 0),  # two dips at the very end: still above
        ([0.1, 0.1, 0.1, 0.0, 0.0, 0.0], None),  # above earlier, but not now
        ([], None),
    ],
)
def test_onset(values, since_index):
    pts = points(*values)
    expected = None if since_index is None else pts[since_index][0]
    assert metrics.onset(pts, 0.05) == expected


def test_onset_with_no_tolerance_any_dip_ends_a_stretch():
    pts = points(0.1, 0.0, 0.1)
    assert metrics.onset(pts, 0.05, tolerance=0) == pts[2][0]


def test_versions_seen_are_ordered_by_their_first_sample():
    def every_step(start: int, end: int) -> list[tuple[float, float]]:
        return [(NOW - ago, 1.0) for ago in range(start, end - 1, -metrics.STEP_S)]

    matrix = [
        ({"version": "1.1.0"}, every_step(600, 0)),
        ({"version": "1.0.0"}, every_step(3600, 615)),
        ({"version": "0.9.0"}, []),  # no samples: left out
        ({}, [(NOW - 300, 1.0)]),  # no version label
    ]
    assert metrics.versions_seen(matrix, "version") == [
        metrics.VersionSeen(version="1.0.0", first_seen=NOW - 3600, last_seen=NOW - 615),
        metrics.VersionSeen(version="1.1.0", first_seen=NOW - 600, last_seen=NOW),
        metrics.VersionSeen(version="?", first_seen=NOW - 300, last_seen=NOW - 300),
    ]


# metrics: which other metrics moved


def test_signal_metrics_picks_the_metrics_worth_comparing():
    names = [
        "http_requests_total",  # the request metric: the RED numbers cover it already
        "http_requests_created",
        "http_request_duration_seconds_bucket",  # the request-duration histogram, likewise
        "http_request_duration_seconds_sum",
        "http_request_duration_seconds_count",
        "app_build_info",
        "up",
        # Runtime, exporter and Prometheus series, and alerts that carry the service label.
        "python_gc_objects_collected_total",
        "process_resident_memory_bytes",
        "scrape_duration_seconds",
        "go_goroutines",
        "promhttp_metric_handler_requests_total",
        "prometheus_target_interval_length_seconds",
        "ALERTS",
        "ALERTS_FOR_STATE",
        "provider_call_seconds_bucket",  # another histogram: compared by its p95
        "provider_call_seconds_sum",
        "provider_call_seconds_count",
        "provider_call_seconds_created",
        "payments_failed_total",
        "payments_failed_created",
        "db_pool_in_use",
        "db_pool_in_use",  # one per series in the input; counted once
    ]
    assert metrics.signal_metrics(names, Settings()) == [
        ("gauge", "db_pool_in_use"),
        ("counter", "payments_failed_total"),
        ("histogram p95", "provider_call_seconds"),
    ]


def test_signal_metrics_follow_the_configured_request_metrics():
    s = Settings(requests_metric="shop_requests_total", duration_metric="shop_latency_seconds",
                 build_info_metric="shop_build_info")
    names = [
        "shop_requests_total",
        "shop_latency_seconds_bucket",
        "shop_latency_seconds_sum",
        "shop_latency_seconds_count",
        "shop_build_info",
        # With other settings these are ordinary metrics.
        "http_requests_total",
        "http_request_duration_seconds_bucket",
        "app_build_info",
    ]
    assert metrics.signal_metrics(names, s) == [
        ("gauge", "app_build_info"),
        ("histogram p95", "http_request_duration_seconds"),
        ("counter", "http_requests_total"),
    ]


def test_signal_metrics_are_capped():
    names = [f"gauge_{i:02d}" for i in range(metrics.MAX_SIGNAL_METRICS + 6)]
    assert metrics.signal_metrics(names, Settings()) == [
        ("gauge", name) for name in sorted(names)[: metrics.MAX_SIGNAL_METRICS]
    ]


@pytest.mark.parametrize(
    ("kind", "now", "baseline", "moved"),
    [
        # Counters, as rates per second (floor 0.05/s). A missing series counts as zero.
        ("counter", 0.3, None, True),  # a new failure mode: no baseline series at all
        ("counter", None, 0.3, True),  # the series is gone: back to zero
        ("counter", 0.04, None, False),  # new, but below the floor
        ("counter", 0.05, None, True),  # new, by exactly the floor
        ("counter", None, None, False),
        ("counter", 1.5, 1.0, True),  # +50%
        ("counter", 0.5, 1.0, True),  # -50%
        ("counter", 1.25, 1.0, False),  # +25%
        ("counter", 0.09, 0.06, False),  # +50%, but only 0.03/s
        # Gauges (floor 0.5). A missing value never moves.
        ("gauge", 3.0, 2.0, True),
        ("gauge", 1.0, 0.25, True),
        ("gauge", 0.5, 0.25, False),  # doubled, but by less than the floor
        ("gauge", 1.0, 0.5, True),  # doubled, by exactly the floor
        ("gauge", 0.5, 0.0, True),  # up from a real zero, which is not a missing value
        ("gauge", 5.0, 4.0, False),  # +25%
        ("gauge", 100.0, None, False),
        ("gauge", None, 100.0, False),
        # Histogram p95 in seconds (floor 50 ms). A missing value never moves.
        ("histogram p95", 0.2, 0.1, True),
        ("histogram p95", 1.2, 1.0, False),  # +20%
        ("histogram p95", 0.06, 0.03, False),  # doubled, but only by 30 ms
        ("histogram p95", 2.0, None, False),
        ("histogram p95", None, 0.1, False),
    ],
)
def test_has_moved(kind, now, baseline, moved):
    assert metrics.has_moved(kind, now, baseline) is moved


def test_compare_pairs_series_by_their_labels():
    now = [
        ({"__name__": "payments_failed_total", "reason": "timeout"}, 0.4),
        ({"__name__": "payments_failed_total", "reason": "declined"}, 0.1),
    ]
    baseline = [
        ({"__name__": "payments_failed_total", "reason": "declined"}, 0.1),
        ({"__name__": "payments_failed_total", "reason": "fraud"}, 0.2),
    ]
    signals = metrics.compare("counter", "payments_failed_total", now, baseline)
    assert all(g.kind == "counter" for g in signals)
    assert [(g.metric, g.now, g.baseline, g.moved) for g in signals] == [
        ('payments_failed_total{reason="declined"}', 0.1, 0.1, False),
        ('payments_failed_total{reason="fraud"}', None, 0.2, True),  # gone: back to zero
        ('payments_failed_total{reason="timeout"}', 0.4, None, True),  # new
    ]


def test_compare_ignores_the_metric_name_and_le_and_sorts_label_names():
    gauges = metrics.compare(
        "gauge",
        "db_pool_in_use",
        [({"pool": "main", "db": "shop"}, 8.0)],
        [({"__name__": "db_pool_in_use", "db": "shop", "pool": "main"}, 2.0)],
    )
    assert gauges == [
        metrics.Signal(metric='db_pool_in_use{db="shop",pool="main"}', kind="gauge", now=8.0, baseline=2.0, moved=True)
    ]
    p95s = metrics.compare("histogram p95", "provider_call_seconds", [({"le": "+Inf"}, 1.5)], [({}, 0.2)])
    assert p95s == [
        metrics.Signal(metric="provider_call_seconds", kind="histogram p95", now=1.5, baseline=0.2, moved=True)
    ]


# metrics: routes and status


def test_route_health():
    now_status = [
        ({"route": "/checkout", "status": "200"}, 1.5),
        ({"route": "/checkout", "status": "502"}, 0.5),
        ({"route": "/checkout", "status": "404"}, 1 / 256),  # too rare to list, still counted
        ({"route": "/products", "status": "200"}, 3.0),
        ({"route": "/health", "status": "200"}, 0.0),
    ]
    base_status = [
        ({"route": "/checkout", "status": "200"}, 2.0),
        ({"route": "/health", "status": "200"}, 0.0),  # no traffic now or before: left out
        ({"route": "/legacy", "status": "200"}, 0.2),  # traffic stopped: kept
    ]
    now_p95 = [({"route": "/checkout"}, 0.12), ({"route": "/products"}, 0.03)]
    base_p95 = [({"route": "/checkout"}, 0.095)]

    routes = metrics.route_health(now_status, base_status, now_p95, base_p95, Settings())

    assert [r.route for r in routes] == ["/products", "/checkout", "/legacy"]  # busiest first
    products, checkout, legacy = routes
    assert products == metrics.RouteHealth(route="/products", request_rate=3.0, error_ratio=0.0, p95_s=0.03,
                                           status_rates={"200": 3.0})
    assert checkout.request_rate == pytest.approx(2 + 1 / 256)
    assert checkout.error_ratio == pytest.approx(0.5 / (2 + 1 / 256))
    assert (checkout.p95_s, checkout.baseline_error_ratio, checkout.baseline_p95_s) == (0.12, 0.0, 0.095)
    assert checkout.status_rates == {"200": 1.5, "502": 0.5}
    assert legacy == metrics.RouteHealth(route="/legacy", request_rate=0.0, baseline_error_ratio=0.0, status_rates={})


def test_route_health_uses_the_configured_labels():
    s = Settings(route_label="handler", status_label="code")
    [route] = metrics.route_health([({"handler": "/pay", "code": "503"}, 1.0)], [], [], [], s)
    assert (route.route, route.request_rate, route.error_ratio, route.status_rates) == ("/pay", 1.0, 1.0, {"503": 1.0})


@pytest.mark.parametrize(
    ("up", "rate", "error_ratio", "p95", "status"),
    [
        (False, 5.0, 0.0, 0.1, "down"),
        (False, None, None, None, "down"),
        (True, None, None, None, "no traffic"),
        (None, 0.0, None, None, "no traffic"),
        (True, 2.0, None, None, "ok"),
        (None, 2.0, 0.01, 0.2, "ok"),
        (True, 2.0, 0.049, 0.99, "ok"),
        (True, 2.0, 0.05, 0.2, "degraded"),  # at the error threshold
        (True, 2.0, 0.01, 1.0, "degraded"),  # at the latency threshold
    ],
)
def test_status(up, rate, error_ratio, p95, status):
    assert metrics._status(Settings(), up, rate, error_ratio, p95) == status


def test_status_follows_the_configured_thresholds():
    s = Settings(error_ratio_threshold=0.2, latency_threshold_s=3.0)
    assert metrics._status(s, True, 2.0, 0.1, 2.0) == "ok"
    assert metrics._status(s, True, 2.0, 0.2, 2.0) == "degraded"
    assert metrics._status(s, True, 2.0, 0.1, 3.0) == "degraded"


# metrics: rendering


def test_render_alerts():
    report = metrics.AlertList(
        alerts=[
            metrics.Alert(name="HighErrorRate", state="firing", service="orders", severity="page",
                          active_since=NOW - 300, value=0.1234, summary="orders answers 12% of requests with 5xx",
                          runbook="runbooks/high-error-rate.md", labels={"service": "orders", "severity": "page"}),
            metrics.Alert(name="SlowCheckout", state="pending", active_since=NOW - 45),
        ]
    )
    assert metrics.render_alerts(report, NOW).splitlines() == [
        "2 alerts (1 firing, 1 pending):",
        "FIRING HighErrorRate service=orders severity=page, active since 13:55:00Z (5m00s ago), value 0.123",
        "  summary: orders answers 12% of requests with 5xx",
        "  runbook: runbooks/high-error-rate.md",
        "PENDING SlowCheckout, active since 13:59:15Z (45s ago)",
    ]


def test_render_alerts_without_alerts():
    assert metrics.render_alerts(metrics.AlertList(alerts=[]), NOW) == "No alerts are firing or pending."


def test_render_overview():
    report = metrics.Overview(
        window_minutes=15,
        services=[
            metrics.ServiceSummary(service="orders", status="degraded", up=True, version="1.1.0", started_at=NOW - 7500,
                                   restarts_last_hour=1, request_rate=3.0, error_ratio=0.12, p95_s=0.12,
                                   baseline_request_rate=2.5, baseline_error_ratio=0.005, baseline_p95_s=0.095),
            metrics.ServiceSummary(service="payments", status="down", up=False, started_at=NOW - 60),
            metrics.ServiceSummary(service="catalog", status="no traffic", up=True, version="1.0.0, 1.0.1",
                                   started_at=NOW - 45, restarts_last_hour=2),
            metrics.ServiceSummary(service="search", status="ok", request_rate=0.5, error_ratio=0.0, p95_s=0.25),
        ],
        unscraped_services=["provider"],
    )
    assert metrics.render_overview(report, NOW).splitlines() == [
        "Services over the last 15m, with the baseline (the 30m before) in brackets:",
        "orders: DEGRADED, version 1.1.0, up 2h05m (1 restart in the last hour), "
        "traffic 3.00/s (2.50/s), 5xx 12.0% (0.5%), p95 120 ms (95 ms)",
        "payments: DOWN, version n/a, DOWN (scrape failing), traffic n/a (n/a), 5xx n/a (n/a), p95 n/a (n/a)",
        "catalog: NO TRAFFIC, version 1.0.0, 1.0.1, up 45s (2 restarts in the last hour), "
        "traffic n/a (n/a), 5xx n/a (n/a), p95 n/a (n/a)",
        "search: OK, version n/a, uptime n/a, traffic 0.50/s (n/a), 5xx 0.0% (n/a), p95 250 ms (n/a)",
        "Seen in logs or traces but not in metrics: provider",
    ]


def test_render_overview_without_services_points_at_the_settings():
    assert metrics.render_overview(metrics.Overview(window_minutes=5, services=[]), NOW).splitlines() == [
        "Services over the last 5m, with the baseline (the 30m before) in brackets:",
        "No services found in Prometheus. Check OBS_SERVICE_LABEL and OBS_REQUESTS_METRIC.",
    ]


def health(summary: metrics.ServiceSummary, window_minutes: int = 15, **fields_) -> metrics.ServiceHealth:
    return metrics.ServiceHealth(window_minutes=window_minutes, lookback_start=NOW - 3600, summary=summary, **fields_)


def test_render_health_of_a_degraded_service():
    h = health(
        metrics.ServiceSummary(service="payments", status="degraded", up=True, version="1.3.0", started_at=NOW - 600,
                               restarts_last_hour=1, request_rate=2.0, error_ratio=0.25, p95_s=1.5,
                               baseline_request_rate=2.1, baseline_error_ratio=0.0, baseline_p95_s=0.2),
        errors_elevated_since=NOW - 240,
        latency_elevated_since=NOW - 3600 + 10,  # within a step of the lookback start: the whole hour
        versions_last_hour=[
            metrics.VersionSeen(version="1.2.0", first_seen=NOW - 3600, last_seen=NOW - 615),
            metrics.VersionSeen(version="1.3.0", first_seen=NOW - 600, last_seen=NOW),
        ],
        memory_bytes=120 * 2**20,
        baseline_memory_bytes=80 * 2**20,
        routes=[
            metrics.RouteHealth(route="/charge", request_rate=2.0, error_ratio=0.25, p95_s=1.5,
                                baseline_error_ratio=0.0, baseline_p95_s=0.2, status_rates={"200": 1.5, "502": 0.5}),
        ],
        signals=[
            metrics.Signal(metric='payment_provider_errors_total{reason="timeout"}', kind="counter", now=0.5,
                           baseline=None, moved=True),
            metrics.Signal(metric="payment_provider_seconds", kind="histogram p95", now=1.45, baseline=0.18,
                           moved=True),
            metrics.Signal(metric="db_pool_in_use", kind="gauge", now=3.0, baseline=3.0),
        ],
    )
    assert metrics.render_health(h, NOW, Settings()).splitlines() == [
        "payments: DEGRADED over the last 15m (baseline: the 30m before, in brackets)",
        "  version 1.3.0, process started 13:50:00Z (10m00s ago), 1 restart in the last hour",
        "  versions in the last hour: 1.2.0 (until 13:49:45Z), 1.3.0 (since 13:50:00Z (10m00s ago))",
        "  traffic 2.00/s (2.10/s), 5xx 25.0% (0.0%), p95 1.50 s (200 ms), memory 120 MiB (80 MiB)",
        "  5xx above 5.0% since 13:56:00Z (4m00s ago); p95 above 1.00 s since before 13:00:00Z (the whole last hour)",
        "routes:",
        "  /charge: 2.00/s, 5xx 25.0% (0.0%), p95 1.50 s (200 ms); status codes 200 1.50/s, 502 0.50/s",
        "other metrics that moved (baseline -> now; gauges now = last minute):",
        '  payment_provider_errors_total{reason="timeout"}: 0.00/s -> 0.50/s',
        "  payment_provider_seconds p95: 180 ms -> 1.45 s",
        "steady: db_pool_in_use 3",
    ]


def test_render_health_of_a_calm_service():
    steady = [
        metrics.Signal(metric="cache_hits_total", kind="counter"),
        metrics.Signal(metric="cache_size_bytes", kind="gauge", now=64 * 2**20),
        metrics.Signal(metric="refresh_seconds", kind="gauge", now=0.25),
        metrics.Signal(metric="lookup_seconds", kind="histogram p95", now=0.012),
        metrics.Signal(metric="worker_threads", kind="gauge"),
        metrics.Signal(metric="queue_depth", kind="gauge", now=2.5),
        metrics.Signal(metric="extra_one", kind="gauge", now=1.0),
        metrics.Signal(metric="extra_two", kind="gauge", now=1.0),
    ]
    h = health(
        metrics.ServiceSummary(service="catalog", status="ok", up=True, version="2.0.0", request_rate=4.0,
                               error_ratio=0.0, p95_s=0.05, baseline_request_rate=4.2, baseline_error_ratio=0.0,
                               baseline_p95_s=0.04),
        window_minutes=5,
        versions_last_hour=[metrics.VersionSeen(version="2.0.0", first_seen=NOW - 3600, last_seen=NOW)],
        signals=steady,
    )
    assert metrics.render_health(h, NOW, Settings()).splitlines() == [
        "catalog: OK over the last 5m (baseline: the 30m before, in brackets)",
        "  version 2.0.0",
        "  traffic 4.00/s (4.20/s), 5xx 0.0% (0.0%), p95 50 ms (40 ms), memory n/a (n/a)",
        "  5xx below 5.0% and p95 below 1.00 s in the last minute",
        "no other metric of this service moved compared with the baseline",
        "steady: cache_hits_total 0.00/s, cache_size_bytes 64 MiB, refresh_seconds 250 ms, lookup_seconds p95 12 ms, "
        "worker_threads n/a, queue_depth 2.5 (and 2 more)",
    ]
    custom = Settings(error_ratio_threshold=0.1, latency_threshold_s=0.5)
    lines = metrics.render_health(h, NOW, custom).splitlines()
    assert "  5xx below 10.0% and p95 below 500 ms in the last minute" in lines


def test_render_health_of_a_service_that_is_down():
    h = health(metrics.ServiceSummary(service="payments", status="down", up=False, version="1.3.0",
                                      started_at=NOW - 600, restarts_last_hour=3))
    lines = metrics.render_health(h, NOW, Settings()).splitlines()
    assert lines[:2] == [
        "payments: DOWN over the last 15m (baseline: the 30m before, in brackets)",
        "  version 1.3.0, DOWN (scrape failing), 3 restarts in the last hour",
    ]
    assert lines[-1] == "no other metric of this service moved compared with the baseline"


def test_render_health_lists_every_version_of_the_last_hour():
    h = health(
        metrics.ServiceSummary(service="orders", status="ok", up=True, version="1.2.0", request_rate=1.0),
        versions_last_hour=[
            metrics.VersionSeen(version="1.0.0", first_seen=NOW - 3000, last_seen=NOW - 2400),
            metrics.VersionSeen(version="1.1.0", first_seen=NOW - 2385, last_seen=NOW - 1200),
            metrics.VersionSeen(version="1.2.0", first_seen=NOW - 1185, last_seen=NOW),
        ],
    )
    assert (
        "  versions in the last hour: 1.0.0 (13:10:00Z to 13:20:00Z), 1.1.0 (13:20:15Z to 13:40:00Z), "
        "1.2.0 (since 13:40:15Z (19m45s ago))"
    ) in metrics.render_health(h, NOW, Settings()).splitlines()


def test_render_health_after_a_rollback_does_not_call_the_bad_deploy_current():
    def samples(*stretches: tuple[int, int]) -> list[tuple[float, float]]:
        """One sample per step from `since` to `until` seconds before NOW, for each stretch."""
        return [(NOW - ago, 1.0) for since, until in stretches for ago in range(since, until - 1, -metrics.STEP_S)]

    # max by (version) (app_build_info) over the last hour: 1.2.0 ran until 13:45 and again from
    # 13:55 (the rollback), 1.3.0 only from 13:45 to 13:55.
    matrix = [
        ({"version": "1.2.0"}, samples((3600, 915), (285, 0))),
        ({"version": "1.3.0"}, samples((900, 300))),
    ]
    h = health(
        metrics.ServiceSummary(service="payments", status="ok", up=True, version="1.2.0", request_rate=2.0),
        versions_last_hour=metrics.versions_seen(matrix, "version"),
    )
    [line] = [x for x in metrics.render_health(h, NOW, Settings()).splitlines() if "versions in the last hour" in x]
    assert "1.3.0 (since" not in line
    assert fmt.clock(NOW - 300) in line  # when 1.3.0 stopped running


def test_render_health_shows_at_most_ten_routes_and_eight_moved_metrics():
    h = health(
        metrics.ServiceSummary(service="orders", status="ok", up=True, request_rate=78.0),
        routes=[metrics.RouteHealth(route=f"/r{i:02d}", request_rate=12.0 - i) for i in range(12)],
        signals=[metrics.Signal(metric=f"failures_{i}_total", kind="counter", now=1.0, moved=True) for i in range(9)],
    )
    lines = metrics.render_health(h, NOW, Settings()).splitlines()
    assert lines[lines.index("routes:"):] == [
        "routes:",
        *(f"  /r{i:02d}: {12 - i}.00/s, 5xx n/a (n/a), p95 n/a (n/a)" for i in range(10)),
        "other metrics that moved (baseline -> now; gauges now = last minute):",
        *(f"  failures_{i}_total: 0.00/s -> 1.00/s" for i in range(8)),
    ]


def test_render_promql_vector():
    result = metrics.PromResult(
        query="up",
        result_type="vector",
        range_minutes=0,
        series_total=2,
        series=[
            metrics.PromSeries(series='up{service="orders"}', value=1.0),
            metrics.PromSeries(series='up{service="payments"}', value=0.0),
        ],
    )
    assert metrics.render_promql(result).splitlines() == [
        "2 series:",
        'up{service="orders"} 1',
        'up{service="payments"} 0',
    ]


def test_render_promql_matrix_over_a_range():
    result = metrics.PromResult(
        query="rate(x[1m])",
        result_type="matrix",
        range_minutes=10,
        series_total=30,
        series=[metrics.PromSeries(series="x", min=0.5, max=2.25, last=1.0), metrics.PromSeries(series="y")],
    )
    assert metrics.render_promql(result).splitlines() == [
        "30 series over the last 10m (min / max / last), showing the 2 largest:",
        "x 0.5 / 2.25 / 1",
        "y n/a",
    ]


def test_render_promql_matrix_from_an_instant_query():
    result = metrics.PromResult(query="x[5m]", result_type="matrix", range_minutes=0, series_total=1,
                                series=[metrics.PromSeries(series="x", min=1.0, max=3.0, last=2.0)])
    assert metrics.render_promql(result).splitlines() == ["1 series over the range (min / max / last):", "x 1 / 3 / 2"]


def test_render_promql_scalar_and_no_data():
    scalar = metrics.PromResult(query="scalar(up)", result_type="scalar", range_minutes=0, series_total=1,
                                series=[metrics.PromSeries(series="scalar", value=1.0)])
    assert metrics.render_promql(scalar).splitlines() == ["1 series:", "scalar 1"]
    empty = metrics.PromResult(query="up == 2", result_type="vector", range_minutes=0, series_total=0, series=[])
    assert metrics.render_promql(empty) == "No data for: up == 2"


# traces: OTLP JSON as Jaeger API v3 returns it


def otlp_value(value) -> dict:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}  # OTLP JSON writes 64-bit integers as strings
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, list):
        return {"arrayValue": {"values": [otlp_value(v) for v in value]}}
    return {"stringValue": value}


def otlp_attributes(attributes: dict | None) -> list[dict]:
    return [{"key": key, "value": otlp_value(value)} for key, value in (attributes or {}).items()]


def otlp_span(trace_id: str, span_id: str, start_ms: float, end_ms: float, name: str, *, parent: str = "",
              kind: int = SERVER, attributes: dict | None = None, error: str | None = None,
              exception: tuple[str, str] | None = None) -> dict:
    """One span. Times are milliseconds after NOW; `error` is the status message of a failed span
    and `exception` the (type, message) of an exception event."""
    events = []
    if exception is not None:
        recorded = {"exception.type": exception[0], "exception.message": exception[1]}
        events.append({"name": "exception", "attributes": otlp_attributes(recorded)})
    return {
        "traceId": trace_id,
        "spanId": span_id,
        "parentSpanId": parent,
        "name": name,
        "kind": kind,
        "startTimeUnixNano": str(NOW_NS + round(start_ms * 1_000_000)),
        "endTimeUnixNano": str(NOW_NS + round(end_ms * 1_000_000)),
        "attributes": otlp_attributes(attributes),
        "events": events,
        "status": {} if error is None else {"code": 2, "message": error},
    }


def otlp(*services: tuple[str, list[dict]]) -> dict:
    """A search or trace result: one resourceSpans entry per (service name, spans)."""
    return {
        "resourceSpans": [
            {"resource": {"attributes": otlp_attributes({"service.name": name})}, "scopeSpans": [{"spans": spans}]}
            for name, spans in services
        ]
    }


def checkout_result(trace_id: str = "t1") -> dict:
    """A failing checkout: gateway -> orders (-> postgresql) -> payments -> provider. The provider sends
    no telemetry; the payments call to it times out after 60 ms and every caller answers 502."""
    bad_gateway = {"http.status_code": 502}

    def call(url: str, status: int | None = 502) -> dict:
        attributes = {"http.url": url, "http.method": "POST"}
        return attributes if status is None else {**attributes, "http.status_code": status}

    return otlp(
        ("gateway", [
            otlp_span(trace_id, "g1", 0, 120, "POST /checkout", attributes=bad_gateway, error=""),
            otlp_span(trace_id, "g2", 5, 115, "POST", parent="g1", kind=CLIENT, error="",
                      attributes=call("http://orders:8000/checkout")),
        ]),
        ("orders", [
            otlp_span(trace_id, "o1", 10, 110, "POST /checkout", parent="g2", attributes=bad_gateway, error=""),
            otlp_span(trace_id, "o2", 12, 20, "SELECT shop", parent="o1", kind=CLIENT,
                      attributes={"db.system": "postgresql", "net.peer.name": "db",
                                  "db.statement": "SELECT *\n   FROM products WHERE id = %s"}),
            otlp_span(trace_id, "o3", 25, 105, "POST", parent="o1", kind=CLIENT, error="",
                      attributes=call("http://payments:8000/charge")),
        ]),
        ("payments", [
            otlp_span(trace_id, "p1", 30, 100, "POST /charge", parent="o3", attributes=bad_gateway, error=""),
            otlp_span(trace_id, "p2", 35, 95, "POST", parent="p1", kind=CLIENT, error="timed out",
                      attributes=call("http://provider:8000/v1/authorize?card=4242", status=None),
                      exception=("httpx.ReadTimeout", "timed out\nTraceback (most recent call last): ...")),
            otlp_span(trace_id, "p3", 96, 97, "POST /charge http send", parent="p1", kind=INTERNAL,
                      attributes={"asgi.event.type": "http.response.start"}),
        ]),
    )


def provider_trace(trace_id: str, at_s: float, call_ms: float, failure: tuple[str, str] | None = None) -> dict:
    """payments serves POST /charge and calls the payment provider, which sends no telemetry."""
    t = at_s * 1000
    error = "" if failure else None
    return otlp(("payments", [
        otlp_span(trace_id, "p1", t, t + call_ms + 10, "POST /charge",
                  attributes={"http.status_code": 502 if failure else 200}, error=error),
        otlp_span(trace_id, "p2", t + 5, t + 5 + call_ms, "POST", parent="p1", kind=CLIENT, error=error,
                  attributes={"http.url": "http://provider:8000/v1/authorize", "http.method": "POST"},
                  exception=failure),
    ]))


def db_failure_trace(trace_id: str, at_s: float) -> dict:
    """orders fails POST /checkout because its query fails: a status message, no exception event."""
    t = at_s * 1000
    return otlp(("orders", [
        otlp_span(trace_id, "o1", t, t + 50, "POST /checkout", attributes={"http.status_code": 500}, error=""),
        otlp_span(trace_id, "d1", t + 5, t + 45, "SELECT shop", parent="o1", kind=CLIENT, error="connection refused",
                  attributes={"db.system": "postgresql", "db.statement": "SELECT 1", "net.peer.name": "db"}),
    ]))


def parsed(*results: dict) -> dict[str, list[traces.Span]]:
    out: dict[str, list[traces.Span]] = {}
    for result in results:
        out.update(traces.parse(result))
    return out


def checkout_spans() -> list[traces.Span]:
    return traces.parse(checkout_result("t1"))["t1"]


def make_span(name: str = "op", kind: int = SERVER, attrs: dict | None = None, *, span_id: str = "s1",
              parent: str = "", service: str = "orders", start_ms: float = 0, end_ms: float = 10,
              error: bool = False, message: str = "", events: list | None = None) -> traces.Span:
    """A parsed span, for the functions that look at one span or a few. Times are ms after NOW."""
    return traces.Span(
        trace_id="t1", span_id=span_id, parent_id=parent, service=service, name=name, kind=kind,
        start_ns=NOW_NS + round(start_ms * 1_000_000), end_ns=NOW_NS + round(end_ms * 1_000_000),
        attrs=dict(attrs or {}), events=list(events or []), error=error, status_message=message,
    )


def exception_event(kind: str | None = None, message: str | None = None) -> tuple[str, dict]:
    attrs = {}
    if kind is not None:
        attrs["exception.type"] = kind
    if message is not None:
        attrs["exception.message"] = message
    return ("exception", attrs)


# traces: parse


def test_parse_groups_spans_by_trace_and_drops_asgi_spans():
    by_trace = traces.parse(checkout_result("t1"))
    assert list(by_trace) == ["t1"]
    spans = by_trace["t1"]
    assert [(s.span_id, s.service, s.parent_id, s.kind) for s in spans] == [
        ("g1", "gateway", "", SERVER),
        ("g2", "gateway", "g1", CLIENT),
        ("o1", "orders", "g2", SERVER),
        ("o2", "orders", "o1", CLIENT),
        ("o3", "orders", "o1", CLIENT),
        ("p1", "payments", "o3", SERVER),
        ("p2", "payments", "p1", CLIENT),  # p3, an ASGI send span, is left out
    ]
    assert [s.span_id for s in spans if s.error] == ["g1", "g2", "o1", "o3", "p1", "p2"]
    assert spans[0].attrs == {"http.status_code": 502}
    p2 = spans[-1]
    assert (p2.start_ns, p2.end_ns, p2.ms) == (NOW_NS + 35_000_000, NOW_NS + 95_000_000, 60.0)
    assert p2.attrs == {"http.url": "http://provider:8000/v1/authorize?card=4242", "http.method": "POST"}
    exception = {
        "exception.type": "httpx.ReadTimeout",
        "exception.message": "timed out\nTraceback (most recent call last): ...",
    }
    assert p2.events == [("exception", exception)]
    assert p2.status_message == "timed out"


def test_parse_reads_every_attribute_value_type():
    raw = otlp_span("t1", "s1", 0, 5, "GET /x")
    raw["attributes"] = [
        {"key": "s", "value": {"stringValue": "text"}},
        {"key": "i", "value": {"intValue": "502"}},
        {"key": "d", "value": {"doubleValue": 0.25}},
        {"key": "b", "value": {"boolValue": True}},
        {"key": "a", "value": {"arrayValue": {"values": [{"stringValue": "x"}, {"intValue": "2"}]}}},
        {"key": "bytes", "value": {"bytesValue": "AAE="}},
        {"key": "empty", "value": {}},
        {"key": "missing"},
    ]
    [span] = traces.parse(otlp(("orders", [raw])))["t1"]
    assert span.attrs == {
        "s": "text",
        "i": 502,
        "d": 0.25,
        "b": True,
        "a": ["x", 2],
        "bytes": None,  # a type the parser does not read
        "empty": None,
        "missing": None,
    }


@pytest.mark.parametrize(
    ("status", "error"),
    [
        ({"code": 2, "message": "boom"}, True),
        ({"code": "STATUS_CODE_ERROR"}, True),
        ({"code": 1}, False),  # OK
        ({}, False),  # unset
        (None, False),
    ],
)
def test_parse_marks_spans_with_an_error_status(status, error):
    raw = otlp_span("t1", "s1", 0, 5, "GET /x")
    raw["status"] = status
    [span] = traces.parse(otlp(("orders", [raw])))["t1"]
    assert span.error is error


def test_parse_fills_in_what_a_span_leaves_out():
    raw = {"traceId": "t9", "spanId": "s1", "startTimeUnixNano": "1000000", "endTimeUnixNano": "3000000"}
    [span] = traces.parse({"resourceSpans": [{"resource": {}, "scopeSpans": [{"spans": [raw]}]}]})["t9"]
    assert (span.service, span.parent_id, span.name, span.kind) == ("unknown", "", "", 0)
    assert (span.attrs, span.events, span.error, span.status_message, span.ms) == ({}, [], False, "", 2.0)
    assert traces.parse({}) == {}


def test_parse_splits_the_spans_of_several_traces():
    result = otlp(
        ("orders", [otlp_span("t1", "a", 0, 5, "GET /a"), otlp_span("t2", "b", 0, 5, "GET /b")]),
        ("payments", [otlp_span("t1", "c", 1, 4, "charge", parent="a")]),
    )
    assert {tid: [(s.span_id, s.service) for s in spans] for tid, spans in traces.parse(result).items()} == {
        "t1": [("a", "orders"), ("c", "payments")],
        "t2": [("b", "orders")],
    }


# traces: one span


@pytest.mark.parametrize(
    ("attrs", "status"),
    [
        ({"http.status_code": 502}, 502),
        ({"http.response.status_code": "503"}, 503),  # newer semantic conventions
        ({}, None),
        ({"http.status_code": "unknown"}, None),
        ({"http.status_code": None}, None),
    ],
)
def test_http_status(attrs, status):
    assert traces.http_status(make_span(attrs=attrs)) == status


@pytest.mark.parametrize(
    ("span", "text"),
    [
        pytest.param(
            make_span("SELECT shop", CLIENT, {
                "db.system": "postgresql",
                "db.statement": "UPDATE products\n   SET stock = stock - 1\n WHERE id = %s",
            }),
            "postgresql UPDATE products SET stock = stock - 1 WHERE id = %s",
            id="database statement, whitespace collapsed",
        ),
        pytest.param(make_span("SELECT shop", CLIENT, {"db.system": "postgresql", "db.query.text": "SELECT 1"}),
                     "postgresql SELECT 1", id="database query text"),
        pytest.param(make_span("SELECT shop", CLIENT, {"db.system": "postgresql"}), "postgresql SELECT shop",
                     id="database span name"),
        pytest.param(
            make_span("POST", CLIENT, {"http.url": "http://provider:8000/v1/authorize?card=4242",
                                       "http.method": "POST"}),
            "POST http://provider:8000/v1/authorize",
            id="http client, query left out",
        ),
        pytest.param(
            make_span("GET", CLIENT, {"url.full": "https://catalog:8443/products?page=2",
                                      "http.request.method": "GET"}),
            "GET https://catalog:8443/products",
            id="http client, newer conventions",
        ),
        pytest.param(make_span("PUT /stock", CLIENT, {"http.url": "http://inventory:8000/stock/7"}),
                     "PUT http://inventory:8000/stock/7", id="http client, method from the name"),
        pytest.param(
            make_span("POST /checkout", SERVER, {"http.url": "http://gateway:8000/checkout", "http.method": "POST"}),
            "POST /checkout",
            id="http server",
        ),
        pytest.param(make_span("render", INTERNAL), "render", id="internal"),
    ],
)
def test_label(span, text):
    assert traces.label(span) == text


def test_label_cuts_long_statements_to_80_characters():
    statement = "SELECT " + ", ".join(f"column_{i}" for i in range(20)) + " FROM products"
    span = make_span("q", CLIENT, {"db.system": "postgresql", "db.statement": statement})
    assert traces.label(span) == "postgresql " + statement[:80]


@pytest.mark.parametrize(
    ("attrs", "name", "who"),
    [
        ({"db.system": "postgresql", "net.peer.name": "db"}, "SELECT shop", "postgresql at db"),
        ({"db.system": "redis", "server.address": "cache"}, "GET", "redis at cache"),
        ({"db.system": "sqlite"}, "SELECT", "sqlite"),
        ({"http.url": "http://provider:8000/v1/authorize"}, "POST", "provider:8000"),
        ({"url.full": "https://api.payments.example/v1/charges"}, "POST", "api.payments.example"),
        ({"http.url": "/relative/path"}, "POST", "/relative/path"),
        ({"server.address": "smtp"}, "send", "smtp"),
        ({}, "publish orders", "publish orders"),
    ],
)
def test_peer(attrs, name, who):
    assert traces.peer(make_span(name, CLIENT, attrs)) == who


@pytest.mark.parametrize(
    ("events", "message", "detail"),
    [
        ([exception_event("httpx.ReadTimeout", "timed out\nTraceback (most recent call last): ...")], "ignored",
         "httpx.ReadTimeout: timed out"),
        ([exception_event("KeyError")], "", "KeyError"),
        ([exception_event(message="boom")], "", "exception: boom"),
        ([("retry", {"attempt": 2}), exception_event("ValueError", "bad card")], "", "ValueError: bad card"),
        ([("retry", {"attempt": 2})], "upstream answered 502\nbody: ...", "upstream answered 502"),
        ([], "", ""),
    ],
)
def test_error_detail(events, message, detail):
    assert traces.error_detail(make_span(events=events, message=message, error=True)) == detail


def test_error_detail_is_cut_to_200_characters():
    assert traces.error_detail(make_span(message="x" * 500, error=True)) == "x" * 200
    assert traces.error_detail(make_span(events=[exception_event("E", "y" * 500)], error=True)) == "E: " + "y" * 200


@pytest.mark.parametrize(
    ("span", "kind"),
    [
        pytest.param(make_span(events=[exception_event("httpx.ReadTimeout", "timed out")], message="timed out",
                               attrs={"http.status_code": 504}), "httpx.ReadTimeout", id="exception type"),
        pytest.param(make_span(events=[exception_event(message="no type")], message="connection refused\ndetails"),
                     "connection refused", id="status message"),
        pytest.param(make_span(message="x" * 100), "x" * 60, id="status message cut"),
        pytest.param(make_span(attrs={"http.status_code": 503}), "HTTP 503", id="http status"),
        pytest.param(make_span(), "error", id="nothing else"),
    ],
)
def test_error_kind(span, kind):
    assert traces.error_kind(span) == kind


# traces: the span tree


def test_tree_links_children_to_parents():
    spans = checkout_spans()
    tree = traces.Tree(spans)
    assert [s.span_id for s in tree.roots] == ["g1"]
    assert [c.span_id for c in tree.children["o1"]] == ["o2", "o3"]
    assert {s.span_id: tree.depth(s) for s in spans} == {"g1": 0, "g2": 1, "o1": 2, "o2": 3, "o3": 3, "p1": 4, "p2": 5}


def test_tree_roots_include_spans_whose_parent_is_missing():
    spans = [
        make_span(span_id="late", start_ms=5),
        make_span(span_id="orphan", parent="never-exported", start_ms=1),
        make_span(span_id="child", parent="late", start_ms=6),
    ]
    tree = traces.Tree(spans)
    assert [s.span_id for s in tree.roots] == ["orphan", "late"]  # in start order
    assert (tree.depth(tree.by_id["orphan"]), tree.depth(tree.by_id["child"])) == (0, 1)


def test_tree_depth_ends_on_a_parent_cycle():
    spans = [make_span(span_id="a", parent="b"), make_span(span_id="b", parent="a")]
    tree = traces.Tree(spans)
    assert tree.roots == []
    # The walk up stops at the first span it meets again: at most one step per span.
    assert all(1 <= tree.depth(s) <= len(spans) for s in spans)


def test_self_time_merges_overlapping_children_and_clips_them_to_the_parent():
    spans = [
        make_span("handler", span_id="p", start_ms=0, end_ms=100),
        make_span("a", span_id="a", parent="p", start_ms=10, end_ms=40),
        make_span("b", span_id="b", parent="p", start_ms=30, end_ms=60),  # overlaps a: 10-60 counts once
        make_span("c", span_id="c", parent="p", start_ms=80, end_ms=120),  # runs past the parent: 80-100 counts
        make_span("d", span_id="d", parent="p", start_ms=150, end_ms=160),  # outside the parent
        make_span("g", span_id="g", parent="a", start_ms=60, end_ms=90),  # a grandchild, outside its own parent
    ]
    tree = traces.Tree(spans)
    assert tree.self_ms(tree.by_id["p"]) == 30.0
    assert tree.self_ms(tree.by_id["a"]) == 30.0
    assert tree.self_ms(tree.by_id["g"]) == 30.0


def test_self_time_with_nested_and_early_children():
    spans = [
        make_span("handler", span_id="p", start_ms=0, end_ms=100),
        make_span("early", span_id="e", parent="p", start_ms=-10, end_ms=5),  # clock skew: 0-5 counts
        make_span("outer", span_id="o", parent="p", start_ms=10, end_ms=90),
        make_span("inner", span_id="i", parent="p", start_ms=20, end_ms=30),  # inside outer
    ]
    tree = traces.Tree(spans)
    assert tree.self_ms(tree.by_id["p"]) == 15.0


def test_self_times_of_the_checkout():
    tree = traces.Tree(checkout_spans())
    assert {s.span_id: tree.self_ms(s) for s in tree.spans} == {
        "g1": 10.0, "g2": 10.0, "o1": 12.0, "o2": 8.0, "o3": 10.0, "p1": 10.0, "p2": 60.0,
    }


def test_error_origin_is_the_deepest_failing_span():
    assert traces.Tree(checkout_spans()).error_origin().span_id == "p2"


def test_error_origin_stops_where_the_children_succeed():
    spans = [
        make_span("gateway", span_id="g", error=True, start_ms=0, end_ms=50),
        make_span("orders", span_id="o", parent="g", error=True, start_ms=1, end_ms=40),
        make_span("db", span_id="d", parent="o", start_ms=2, end_ms=10),
    ]
    assert traces.Tree(spans).error_origin().span_id == "o"


def test_error_origin_prefers_the_deeper_branch_then_the_earlier_span():
    spans = [
        make_span("root", span_id="r", error=True, start_ms=0, end_ms=100),
        make_span("a", span_id="a", parent="r", error=True, start_ms=10, end_ms=20),  # failing leaf at depth 1
        make_span("b", span_id="b", parent="r", start_ms=30, end_ms=90),
        make_span("b1", span_id="b1", parent="b", error=True, start_ms=40, end_ms=50),  # failing leaves at depth 2
        make_span("b2", span_id="b2", parent="b", error=True, start_ms=35, end_ms=45),
    ]
    assert traces.Tree(spans).error_origin().span_id == "b2"


def test_no_error_origin_without_errors_and_nothing_at_all_without_spans():
    assert traces.Tree([make_span()]).error_origin() is None
    empty = traces.Tree([])
    assert (empty.error_origin(), empty.time_sink()) == (None, None)


def test_time_sink_is_the_span_with_the_most_time_of_its_own():
    tree = traces.Tree(checkout_spans())
    sink = tree.time_sink()
    assert (sink.span_id, tree.self_ms(sink)) == ("p2", 60.0)


# traces: summaries, searches and single traces


def test_summarize_a_failing_checkout():
    assert traces.summarize("t1", checkout_spans()) == traces.TraceSummary(
        trace_id="t1",
        start=NOW,
        duration_ms=120.0,
        root="gateway: POST /checkout",
        root_http_status=502,
        services=["gateway", "orders", "payments"],
        span_count=7,
        error_origin="payments: POST http://provider:8000/v1/authorize -> httpx.ReadTimeout: timed out",
        time_sink="payments: POST http://provider:8000/v1/authorize",
        time_sink_ms=60.0,
    )


def test_summarize_a_healthy_trace():
    spans = [
        make_span("GET /products", SERVER, {"http.status_code": 200}, span_id="r", start_ms=0, end_ms=30),
        make_span("SELECT shop", CLIENT, {"db.system": "postgresql", "db.statement": "SELECT * FROM products"},
                  span_id="d", parent="r", start_ms=5, end_ms=25),
    ]
    summary = traces.summarize("ok", spans)
    assert summary.error_origin is None
    assert (summary.root, summary.root_http_status, summary.span_count, summary.duration_ms) == (
        "orders: GET /products", 200, 2, 30.0
    )
    assert (summary.time_sink, summary.time_sink_ms) == ("orders: postgresql SELECT * FROM products", 20.0)


def test_summarize_names_the_error_kind_when_there_is_no_detail():
    spans = [make_span("GET /stock", SERVER, {"http.status_code": 503}, span_id="r", error=True)]
    assert traces.summarize("t2", spans).error_origin == "orders: GET /stock -> HTTP 503"


def search_sample() -> dict[str, list[traces.Span]]:
    """Four traces, oldest first: a good payment, a database failure and two provider timeouts."""
    return parsed(
        provider_trace("t-ok", 0, 40),
        db_failure_trace("t-db", 10),
        provider_trace("t-mid", 20, 80, ("httpx.ReadTimeout", "read timed out after 80 ms")),
        provider_trace("t-new", 30, 60, ("httpx.ReadTimeout", "timed out")),
    )


def test_analyze_groups_error_origins_and_time_sinks_across_traces():
    report = traces.analyze("payments", 15, False, 0, search_sample(), limit=10)
    assert (report.service, report.window_minutes, report.errors_only, report.min_duration_ms) == (
        "payments", 15, False, 0
    )
    assert [t.trace_id for t in report.traces] == ["t-new", "t-mid", "t-db", "t-ok"]  # newest first
    assert report.error_origins == [
        traces.Finding(where="payments: POST http://provider:8000/v1/authorize -> httpx.ReadTimeout", traces=2,
                       example="httpx.ReadTimeout: timed out"),  # from the newest trace
        traces.Finding(where="orders: postgresql SELECT 1 -> connection refused", traces=1,
                       example="connection refused"),
    ]
    assert report.time_sinks == [
        traces.Finding(where="payments: POST http://provider:8000/v1/authorize", traces=3, avg_ms=60.0),
        traces.Finding(where="orders: postgresql SELECT 1", traces=1, avg_ms=40.0),
    ]


def test_analyze_keeps_only_the_newest_traces():
    report = traces.analyze("payments", 15, False, 0, search_sample(), limit=2)
    assert [t.trace_id for t in report.traces] == ["t-new", "t-mid"]
    assert [(f.where, f.traces) for f in report.error_origins] == [
        ("payments: POST http://provider:8000/v1/authorize -> httpx.ReadTimeout", 2)
    ]
    assert [(f.traces, f.avg_ms) for f in report.time_sinks] == [(2, 70.0)]


def test_analyze_without_traces():
    report = traces.analyze("payments", 15, True, 500, {"empty": []}, limit=10)
    assert (report.traces, report.error_origins, report.time_sinks) == ([], [], [])


def test_render_trace_search():
    report = traces.analyze("payments", 15, False, 0, search_sample(), limit=10)
    assert traces.render_search(report).splitlines() == [
        "4 traces through payments in the last 15m (newest first):",
        "where errors start (deepest failing span):",
        "  2x payments: POST http://provider:8000/v1/authorize -> httpx.ReadTimeout "
        'e.g. "httpx.ReadTimeout: timed out"',
        "  1x orders: postgresql SELECT 1 -> connection refused",
        "where the time goes (span with the most time of its own):",
        "  3x payments: POST http://provider:8000/v1/authorize (avg 60 ms)",
        "  1x orders: postgresql SELECT 1 (avg 40 ms)",
        "traces:",
        "  14:00:30Z 70 ms payments: POST /charge HTTP 502, 2 spans, error starts in payments: POST "
        "http://provider:8000/v1/authorize -> httpx.ReadTimeout: timed out (trace t-new)",
        "  14:00:20Z 90 ms payments: POST /charge HTTP 502, 2 spans, error starts in payments: POST "
        "http://provider:8000/v1/authorize -> httpx.ReadTimeout: read timed out after 80 ms (trace t-mid)",
        "  14:00:10Z 50 ms orders: POST /checkout HTTP 500, 2 spans, error starts in orders: postgresql SELECT 1 "
        "-> connection refused (trace t-db)",
        "  14:00:00Z 50 ms payments: POST /charge HTTP 200, 2 spans (trace t-ok)",
    ]


def test_render_trace_search_without_traces():
    report = traces.analyze("payments", 15, True, 500, {}, limit=10)
    assert traces.render_search(report) == "No traces with errors slower than 500 ms through payments in the last 15m."


def test_view_indents_children_under_their_parents():
    view = traces.view("t1", checkout_spans())
    assert view.tree == [
        "gateway: POST /checkout [server] 120 ms HTTP 502 ERROR",
        "  gateway: POST http://orders:8000/checkout [client] 110 ms HTTP 502 ERROR",
        "    orders: POST /checkout [server] 100 ms HTTP 502 ERROR",
        "      orders: postgresql SELECT * FROM products WHERE id = %s [client] 8.0 ms",
        "      orders: POST http://payments:8000/charge [client] 80 ms HTTP 502 ERROR",
        "        payments: POST /charge [server] 70 ms HTTP 502 ERROR",
        "          payments: POST http://provider:8000/v1/authorize [client] 60 ms ERROR httpx.ReadTimeout: timed out",
    ]
    assert (view.trace_id, view.duration_ms, view.services, view.span_count) == (
        "t1", 120.0, ["gateway", "orders", "payments"], 7
    )
    assert view.error_origin == "payments: POST http://provider:8000/v1/authorize -> httpx.ReadTimeout: timed out"
    assert traces.render_view(view).splitlines()[:3] == [
        "Trace t1: 120 ms, 7 spans, services gateway, orders, payments",
        "error starts in payments: POST http://provider:8000/v1/authorize -> httpx.ReadTimeout: timed out",
        "gateway: POST /checkout [server] 120 ms HTTP 502 ERROR",
    ]


def fan_out(children: int) -> list[traces.Span]:
    root = make_span("GET /fanout", span_id="root", start_ms=0, end_ms=500)
    return [root] + [
        make_span(f"call {i}", CLIENT, span_id=f"c{i}", parent="root", start_ms=i + 1, end_ms=i + 2)
        for i in range(children)
    ]


def test_view_shows_at_most_max_tree_lines_spans_and_says_how_many_are_left_out():
    spans = fan_out(traces.MAX_TREE_LINES - 1 + 5)
    view = traces.view("big", spans)
    assert len(view.tree) == traces.MAX_TREE_LINES + 1
    assert view.tree[:2] == ["orders: GET /fanout [server] 500 ms", "  orders: call 0 [client] 1.0 ms"]
    assert view.tree[-2] == f"  orders: call {traces.MAX_TREE_LINES - 2} [client] 1.0 ms"
    assert view.tree[-1] == "... 5 more spans not shown"
    assert view.span_count == len(spans)


def test_view_has_no_note_when_every_span_fits():
    view = traces.view("full", fan_out(traces.MAX_TREE_LINES - 1))
    assert len(view.tree) == traces.MAX_TREE_LINES
    assert view.tree[-1] == f"  orders: call {traces.MAX_TREE_LINES - 2} [client] 1.0 ms"


def test_view_draws_every_root_when_parent_spans_were_never_exported():
    spans = [
        make_span("POST /charge", service="payments", span_id="p1", parent="lost-2", start_ms=30, end_ms=90),
        make_span("POST /checkout", span_id="o1", parent="lost-1", start_ms=0, end_ms=100),
        make_span("SELECT shop", CLIENT, {"db.system": "postgresql", "db.statement": "SELECT 1"}, span_id="d1",
                  parent="o1", start_ms=5, end_ms=15),
    ]
    view = traces.view("t1", spans)
    assert view.tree == [  # each root at the left margin, in start order, with its own children
        "orders: POST /checkout [server] 100 ms",
        "  orders: postgresql SELECT 1 [client] 10 ms",
        "payments: POST /charge [server] 60 ms",
    ]
    assert traces.summarize("t1", spans).root == "orders: POST /checkout"  # the earliest root


# traces: who calls whom


def edge_facts(edges: list[traces.Edge]) -> list[tuple]:
    return [(e.caller, e.callee, e.callee_sends_telemetry, e.calls, e.errors, e.p95_ms) for e in edges]


def test_edges_tell_instrumented_callees_from_peers_without_telemetry():
    assert edge_facts(traces.edges(traces.parse(checkout_result()))) == [
        ("gateway", "orders", True, 1, 1, 110.0),
        ("orders", "payments", True, 1, 1, 80.0),
        ("orders", "postgresql at db", False, 1, 0, 8.0),
        ("payments", "provider:8000", False, 1, 1, 60.0),
    ]


def test_edges_count_calls_and_errors_across_traces():
    timeout = ("httpx.ReadTimeout", "timed out")
    sample = parsed(*(
        provider_trace(f"t{i}", i, call_ms=i + 1, failure=timeout if i % 4 == 0 else None) for i in range(20)
    ))
    # 20 calls taking 1 to 20 ms, 5 of them failing: the 95th percentile is the 19th value.
    assert edge_facts(traces.edges(sample)) == [("payments", "provider:8000", False, 20, 5, 19.0)]


def test_render_map():
    edges = traces.edges(traces.parse(checkout_result()))
    dependency_map = traces.DependencyMap(window_minutes=15, traces=1, edges=edges)
    assert traces.render_map(dependency_map).splitlines() == [
        "Calls seen in 1 sampled traces from the last 15m "
        "(sampling often keeps failing and slow traces first, so error counts run high):",
        "  gateway -> orders: 1 calls, 1 errors, p95 110 ms",
        "  orders -> payments: 1 calls, 1 errors, p95 80 ms",
        "  orders -> postgresql at db (sends no telemetry): 1 calls, 0 errors, p95 8.0 ms",
        "  payments -> provider:8000 (sends no telemetry): 1 calls, 1 errors, p95 60 ms",
    ]
    empty = traces.DependencyMap(window_minutes=5, traces=0, edges=[])
    assert traces.render_map(empty) == "No calls between services found in traces from the last 5m."


def test_merge_keeps_a_trace_found_twice_once():
    merged = traces.merge([checkout_result("t1"), provider_trace("t2", 1, 50), checkout_result("t1")])
    assert sorted(merged) == ["t1", "t2"]
    assert [s.span_id for s in merged["t1"]] == ["g1", "g2", "o1", "o2", "o3", "p1", "p2"]
    assert [s.span_id for s in merged["t2"]] == ["p1", "p2"]
    assert edge_facts(traces.edges(merged))[0] == ("gateway", "orders", True, 1, 1, 110.0)  # one call, not two


def test_merge_of_nothing_is_empty():
    assert traces.merge([]) == {}
    assert traces.merge([{}, {"resourceSpans": []}]) == {}
