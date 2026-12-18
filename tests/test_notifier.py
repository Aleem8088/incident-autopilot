from __future__ import annotations

import random

import httpx
import pytest

from incident_autopilot.notifier import SlackNotifier, slack_escape


def notifier(responses, **kwargs):
    sleeps: list[float] = []
    calls: list[httpx.Request] = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    n = SlackNotifier(
        "http://slack.test/hook",
        transport=httpx.MockTransport(handler),
        sleep=sleeps.append,
        rng=random.Random(1),
        **kwargs,
    )
    return n, calls, sleeps


def test_success_first_try():
    n, calls, sleeps = notifier([httpx.Response(200)])
    result = n.send("hello")
    assert result.ok and result.attempts == 1
    assert calls[0].read() == b'{"text":"hello"}'
    assert sleeps == []


def test_retries_5xx_then_succeeds_with_bounded_backoff():
    n, _calls, sleeps = notifier(
        [httpx.Response(503), httpx.Response(502), httpx.Response(200)],
        backoff_base=1.0,
        backoff_max=8.0,
    )
    result = n.send("x")
    assert result.ok and result.attempts == 3
    assert len(sleeps) == 2
    assert 0 <= sleeps[0] <= 1.0 and 0 <= sleeps[1] <= 2.0


def test_honours_retry_after_but_caps_it():
    n, _, sleeps = notifier(
        [
            httpx.Response(429, headers={"Retry-After": "3"}),
            httpx.Response(429, headers={"Retry-After": "120"}),
            httpx.Response(429, headers={"Retry-After": "soon"}),
            httpx.Response(200),
        ],
        backoff_base=0.0,
        backoff_max=10.0,
    )
    assert n.send("x").ok
    assert sleeps == [3.0, 10.0, 0.0]


def test_client_errors_are_not_retried():
    n, calls, sleeps = notifier([httpx.Response(404)])
    result = n.send("x")
    assert not result.ok and result.attempts == 1 and result.detail == "HTTP 404"
    assert len(calls) == 1 and sleeps == []


def test_network_errors_retry_and_give_up():
    request = httpx.Request("POST", "http://slack.test/hook")
    errors = [httpx.ConnectError("down", request=request) for _ in range(3)]
    n, _calls, sleeps = notifier(errors, max_attempts=3)
    result = n.send("x")
    assert not result.ok and result.attempts == 3
    assert result.detail == "gave up: ConnectError"
    assert len(sleeps) == 2


def test_disabled_without_url():
    n = SlackNotifier(None)
    assert not n.enabled
    assert n.send("x").detail == "no webhook URL configured"


@pytest.mark.parametrize(("raw", "escaped"), [("a<b>&c", "a&lt;b&gt;&amp;c"), ("plain", "plain")])
def test_slack_escape(raw, escaped):
    assert slack_escape(raw) == escaped
