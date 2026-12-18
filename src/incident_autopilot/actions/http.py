"""Generic HTTP call, e.g. hitting an internal "flush cache" or "failover" endpoint."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from incident_autopilot.actions.base import Action, ActionResult, ActionValidationError
from incident_autopilot.config import Settings

_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
_ALLOWED_KEYS = {"method", "url", "headers", "json", "expect_status"}


class HttpRequestAction(Action):
    type = "http.request"

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def validate(self, params: dict[str, Any], settings: Settings) -> dict[str, Any]:
        unknown = set(params) - _ALLOWED_KEYS
        if unknown:
            raise ActionValidationError(f"unknown params: {sorted(unknown)}")
        method = str(params.get("method", "POST")).upper()
        if method not in _METHODS:
            raise ActionValidationError(f"method must be one of {sorted(_METHODS)}")
        url = params.get("url")
        if not isinstance(url, str):
            raise ActionValidationError("url is required")
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ActionValidationError("url must be an absolute http(s) URL")
        # SSRF guard: remediation can only call hosts an operator listed explicitly.
        if parts.hostname not in settings.http_action_allowed_hosts:
            raise ActionValidationError(f"host {parts.hostname!r} is not in the HTTP allowlist")
        headers = params.get("headers", {})
        if not isinstance(headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
        ):
            raise ActionValidationError("headers must be a string map")
        expect = params.get("expect_status", [])
        if not isinstance(expect, list) or not all(isinstance(s, int) for s in expect):
            raise ActionValidationError("expect_status must be a list of integers")
        out: dict[str, Any] = {"method": method, "url": url, "headers": headers}
        if "json" in params:
            out["json"] = params["json"]
        if expect:
            out["expect_status"] = expect
        return out

    def target_key(self, params: dict[str, Any]) -> str:
        parts = urlsplit(params["url"])
        return f"http:{params['method']} {parts.hostname}{parts.path or '/'}"

    def describe(self, params: dict[str, Any]) -> str:
        return f"{params['method']} {params['url']}"

    def execute(self, params: dict[str, Any], settings: Settings) -> ActionResult:
        try:
            with httpx.Client(
                timeout=settings.action_timeout_seconds,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                response = client.request(
                    params["method"],
                    params["url"],
                    headers=params.get("headers") or None,
                    json=params.get("json"),
                )
        except httpx.HTTPError as exc:
            return ActionResult(False, f"request failed: {type(exc).__name__}: {exc}")
        expected = params.get("expect_status")
        ok = response.status_code in expected if expected else response.is_success
        return ActionResult(
            ok,
            f"HTTP {response.status_code}",
            {"status_code": response.status_code, "body": response.text[:500]},
        )
