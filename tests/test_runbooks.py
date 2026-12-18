from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from incident_autopilot.runbooks import (
    Match,
    RunbookError,
    TemplateError,
    load_runbooks,
    matching,
    render,
)
from tests.conftest import runbook

REPO_RUNBOOKS = Path(__file__).resolve().parent.parent / "runbooks"

VALID = """
name: restart-web
match:
  labels: {alertname: WebDown}
steps:
  - name: restart
    action: kubernetes.rollout_restart
    params: {namespace: "{{ labels.namespace }}", deployment: web}
"""


def write(tmp_path: Path, name: str, body: str) -> None:
    (tmp_path / name).write_text(body, encoding="utf-8")


def test_repo_runbooks_are_valid():
    names = [rb.name for rb in load_runbooks(REPO_RUNBOOKS)]
    assert names == ["crashloop-restart", "flaky-app-high-error-rate", "latency-scale-out"]


def test_loads_yaml_and_yml(tmp_path):
    write(tmp_path, "a.yaml", VALID)
    write(tmp_path, "b.yml", VALID.replace("restart-web", "restart-web-2"))
    write(tmp_path, "notes.txt", "ignored")
    assert [rb.name for rb in load_runbooks(tmp_path)] == ["restart-web", "restart-web-2"]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("name: [unclosed", "a.yaml"),
        (VALID.replace("restart-web", "Restart Web"), "lowercase"),
        (VALID.replace("labels: {alertname: WebDown}", "labels: {}"), "at least one label"),
        (VALID + "extra_key: 1\n", "Extra inputs"),
        (VALID.replace("labels: {alertname: WebDown}", "labels_regex: {a: '('}"), "invalid regex"),
        (VALID.replace("  labels:", "  severities: [p1]\n  labels:"), "unknown severities"),
    ],
)
def test_invalid_runbooks_fail_loudly(tmp_path, body, message):
    write(tmp_path, "a.yaml", body)
    with pytest.raises(RunbookError, match=message):
        load_runbooks(tmp_path)


def test_duplicate_names_rejected(tmp_path):
    write(tmp_path, "a.yaml", VALID)
    write(tmp_path, "b.yaml", VALID)
    with pytest.raises(RunbookError, match="duplicate"):
        load_runbooks(tmp_path)


def test_missing_directory(tmp_path):
    with pytest.raises(RunbookError, match="does not exist"):
        load_runbooks(tmp_path / "nope")


def test_match_semantics():
    m = Match(
        labels={"alertname": "A"},
        labels_regex={"namespace": "prod-.*"},
        severities=["sev1"],
    )
    assert m.matches({"alertname": "A", "namespace": "prod-eu"}, "sev1")
    assert not m.matches({"alertname": "A", "namespace": "prod-eu"}, "sev2")
    assert not m.matches({"alertname": "A", "namespace": "xprod-eu"}, "sev1")  # fullmatch
    assert not m.matches({"alertname": "A"}, "sev1")
    assert not m.matches({"alertname": "B", "namespace": "prod-eu"}, "sev1")


def test_matching_helper():
    rbs = [
        runbook("a", [{"name": "s", "action": "x"}]),
        runbook("b", [{"name": "s", "action": "x"}], labels={"alertname": "Other"}),
    ]
    assert [r.name for r in matching(rbs, {"alertname": "HighErrorRate"}, "sev1")] == ["a"]


def test_render_templates_recursively():
    value = {
        "url": "http://{{ labels.service }}/x?q={{annotations.summary}}",
        "nested": ["{{ labels.service }}", 3, None],
        "n": 1,
    }
    out = render(value, {"service": "web"}, {"summary": "down"})
    assert out == {"url": "http://web/x?q=down", "nested": ["web", 3, None], "n": 1}


def test_render_only_supports_plain_lookups():
    # Anything that is not a plain lookup is left alone rather than evaluated.
    assert render("{{ labels.a.__class__ }}", {"a": "x"}, {}) == "{{ labels.a.__class__ }}"
    assert render("{{ 7*7 }}", {}, {}) == "{{ 7*7 }}"
    with pytest.raises(TemplateError):
        render("{{ labels.missing }}", {}, {})


def test_step_count_limits():
    with pytest.raises(ValidationError):
        runbook("a", [])
