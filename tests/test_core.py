import pytest

from stackctl import core


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Point stackctl at a temporary state folder and record compose calls instead of running them."""
    monkeypatch.setattr(core, "STATE_DIR", tmp_path)
    monkeypatch.setattr(core, "DEPLOY_ENV", tmp_path / "deploy.env")
    monkeypatch.setattr(core, "CHANGES", tmp_path / "changes.jsonl")
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(core, "compose", lambda *args, **kwargs: calls.append(args))
    return calls


def test_env_files_round_trip(tmp_path):
    path = tmp_path / "x.env"
    core.write_env(path, {"B": "2", "A": "1"})
    path.write_text(path.read_text() + "\n# a comment\n\n", encoding="utf-8")
    assert core.read_env(path) == {"A": "1", "B": "2"}


def test_ensure_state_fills_in_default_versions(state):
    core.write_env(core.DEPLOY_ENV, {"ORDERS_VERSION": "1.1.0"})
    core.ensure_state()
    versions = core.read_env(core.DEPLOY_ENV)
    assert versions["ORDERS_VERSION"] == "1.1.0"
    assert versions["GATEWAY_VERSION"] == core.DEFAULT_VERSION


def test_deploy_records_the_change_and_skips_no_ops(state):
    assert core.deploy("orders", "1.0.0", actor="t") is None
    assert state == []
    entry = core.deploy("orders", "1.1.0", actor="release-bot", note="promo codes")
    assert (entry["kind"], entry["before"], entry["after"], entry["actor"]) == ("deploy", "1.0.0", "1.1.0", "release-bot")
    assert core.current_version("orders") == "1.1.0"
    assert state == [("up", "-d", "--no-deps", "orders")]
    assert core.read_changes() == [entry]


def test_a_failed_deploy_keeps_the_old_version(state, monkeypatch):
    def broken(*args, **kwargs):
        raise core.StackError("compose failed")

    monkeypatch.setattr(core, "compose", broken)
    with pytest.raises(core.StackError):
        core.deploy("orders", "1.1.0", actor="t")
    assert core.current_version("orders") == "1.0.0"
    assert core.read_changes() == []


def test_config_is_set_then_removed(state):
    first = core.set_config("payments", "PAYMENT_PROVIDER_TIMEOUT_MS", "50", actor="config-pipeline")
    assert core.current_config("payments") == {"PAYMENT_PROVIDER_TIMEOUT_MS": "50"}
    assert (first["before"], first["after"]) == (None, "50")
    assert core.set_config("payments", "PAYMENT_PROVIDER_TIMEOUT_MS", "50", actor="x") is None
    second = core.set_config("payments", "PAYMENT_PROVIDER_TIMEOUT_MS", None, actor="config-pipeline")
    assert core.current_config("payments") == {}
    assert (second["before"], second["after"]) == ("50", None)
    assert state == [("up", "-d", "--no-deps", "--force-recreate", "payments")] * 2


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (lambda: core.set_config("payments", "lower_case", "1", actor="t"), "UPPER_SNAKE_CASE"),
        (lambda: core.deploy("redis", "1.1.0", actor="t"), "unknown service"),
        (lambda: core.deploy("orders", "9.9.9", actor="t"), "unknown release"),
    ],
)
def test_bad_requests_are_refused(state, call, message):
    with pytest.raises(core.StackError, match=message):
        call()
