import yaml

from chaos import catalog
from stackctl.core import STACK_DIR


def alert_rule_names() -> set[str]:
    rules = yaml.safe_load((STACK_DIR / "config" / "alerts.yml").read_text(encoding="utf-8"))
    return {rule["alert"] for group in rules["groups"] for rule in group["rules"]}


def test_every_scenario_loads_with_a_unique_id():
    scenarios = catalog.load_all()
    assert len(scenarios) >= 5
    assert len({s.id for s in scenarios}) == len(scenarios)


def test_catalog_knows_exactly_the_alert_rules():
    assert set(catalog.ALERT_NAMES) == alert_rule_names()


def test_expected_alerts_exist_in_the_alert_rules():
    names = alert_rule_names()
    for scenario in catalog.load_all():
        assert set(scenario.expected_alerts) <= names, scenario.id


def test_every_inject_is_reverted_on_the_same_services():
    for scenario in catalog.load_all():
        # Traffic leaves nothing behind to revert.
        injected = {next(iter(step.values()))["service"] for step in scenario.inject if "traffic" not in step}
        reverted = {next(iter(step.values()))["service"] for step in scenario.revert}
        assert injected == reverted, scenario.id


def test_validation_explains_what_is_wrong(tmp_path):
    data = {
        "id": "other-name",
        "title": "t",
        "description": "d",
        "inject": [{"explode": {"service": "orders"}}],
        "revert": [],
        "expect": {"alerts": ["NoSuchAlert"], "within_seconds": "soon"},
        "ground_truth": {"root_cause": {"service": "orders", "summary": "x", "category": "gremlins"}},
    }
    problems = " | ".join(catalog.problems_in(data, tmp_path / "broken.yaml"))
    for expected in [
        "must match the file name",
        "unknown action 'explode'",
        "revert needs at least one step",
        "expect.alerts",
        "within_seconds",
        "category must be one of",
        "remediation.correct",
    ]:
        assert expected in problems
