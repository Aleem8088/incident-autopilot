"""Runbook execution with guardrails.

Order of checks for every runbook step:

1. Unknown action type, template errors and action-level validation (host/namespace
   allowlists, replica bounds) -> ``blocked``.
2. Action type not in ``AUTOPILOT_ACTION_ALLOWLIST`` -> ``blocked``.
3. Step or action type needs a human -> ``pending_approval`` (the runbook pauses).
4. Under a database lock: per-target cooldown, per-target rate limit, per-incident
   blast radius (distinct targets) and a global action budget -> ``blocked``.
5. Dry run (global default, or forced by the step) -> ``dry_run``; otherwise the
   action runs outside the transaction and ends ``succeeded`` or ``failed``.

Every outcome is written to the incident timeline and counted in metrics. Steps run
in order and the runbook stops at the first step that is not ``succeeded``/``dry_run``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import Any, TypeVar

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from incident_autopilot import incidents as lifecycle
from incident_autopilot.actions import ActionRegistry, ActionResult, ActionValidationError
from incident_autopilot.config import Settings
from incident_autopilot.db import transaction, utcnow
from incident_autopilot.metrics import Metrics
from incident_autopilot.models import (
    BUDGETED_ACTION_STATUSES,
    ActionExecution,
    ActionStatus,
    ActionTarget,
    Alert,
    Incident,
    IncidentStatus,
)
from incident_autopilot.runbooks import Runbook, Step, TemplateError, matching, render

log = logging.getLogger(__name__)

GLOBAL_LOCK_KEY = "__global__"
T = TypeVar("T")

Notify = Callable[[int, str], None]


class ActionNotFoundError(LookupError):
    pass


class ActionStateError(ValueError):
    pass


class RemediationEngine:
    def __init__(
        self,
        factory: sessionmaker[Session],
        settings: Settings,
        registry: ActionRegistry,
        runbooks: list[Runbook],
        metrics: Metrics,
        notify: Notify | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.factory = factory
        self.settings = settings
        self.registry = registry
        self.runbooks = runbooks
        self.metrics = metrics
        self.notify_hook = notify
        self.clock = clock

    # ----------------------------------------------------------------- helpers

    def _retrying(self, fn: Callable[[Session], T], attempts: int = 5) -> T:
        last: IntegrityError | None = None
        for _ in range(attempts):
            try:
                with transaction(self.factory) as session:
                    return fn(session)
            except IntegrityError as exc:
                last = exc
        raise RuntimeError("transaction kept conflicting") from last

    def _runbook(self, name: str) -> Runbook | None:
        return next((rb for rb in self.runbooks if rb.name == name), None)

    def _event(
        self, session: Session, exe: ActionExecution, kind: str, message: str, actor: str
    ) -> None:
        incident = session.get(Incident, exe.incident_id)
        assert incident is not None
        lifecycle.add_event(
            session,
            incident,
            kind,
            message,
            actor=actor,
            data={
                "action_id": exe.id,
                "runbook": exe.runbook,
                "step": exe.step_index,
                "action": exe.action_type,
                "target": exe.target_key,
                "status": exe.status,
            },
        )

    def _count(self, exe: ActionExecution) -> None:
        if exe.status == ActionStatus.RUNNING:
            return  # counted once it finishes
        self.metrics.remediation_actions.labels(exe.action_type, exe.status).inc()

    def _notify_safe(self, incident_id: int, kind: str) -> None:
        if self.notify_hook is None:
            return
        try:
            self.notify_hook(incident_id, kind)
        except Exception:
            log.exception("notification hook failed")

    # ------------------------------------------------------------- entry points

    def on_new_alert(self, alert_id: int) -> list[int]:
        """Run every runbook matching a newly stored alert. Returns action ids touched."""
        with self.factory() as session:
            alert = session.get(Alert, alert_id)
            if alert is None:
                return []
            incident = session.get(Incident, alert.incident_id)
            if incident is None or incident.status == IncidentStatus.RESOLVED:
                return []
            incident_id = incident.id
            trigger = {"labels": dict(alert.labels), "annotations": dict(alert.annotations)}
            matched = matching(self.runbooks, alert.labels, alert.severity)

        touched: list[int] = []
        for runbook in matched:
            touched += self._run_from(incident_id, runbook, 0, trigger)
        return touched

    def approve(self, action_id: int, by: str) -> ActionExecution:
        def _tx(session: Session) -> ActionExecution:
            exe = self._lock_pending(session, action_id)
            exe.decided_by = by
            exe.decided_at = self.clock()
            self._event(session, exe, "action_approved", f"Approved by {by}", by)
            incident = session.get(Incident, exe.incident_id)
            if incident is None or incident.status == IncidentStatus.RESOLVED:
                self._block(session, exe, "incident already resolved")
            elif exe.action_type not in self.settings.action_allowlist:
                # The allowlist may have changed while the request waited.
                self._block(session, exe, "action type is not in the allowlist")
            else:
                self._apply_budgets(session, exe)
            return exe

        exe = self._retrying(_tx)
        self._count(exe)
        exe = self._finish(exe)
        if exe.status in (ActionStatus.SUCCEEDED, ActionStatus.DRY_RUN):
            runbook = self._runbook(exe.runbook)
            if runbook is not None:
                self._run_from(exe.incident_id, runbook, exe.step_index + 1, exe.trigger)
        return exe

    def reject(self, action_id: int, by: str, note: str | None = None) -> ActionExecution:
        def _tx(session: Session) -> ActionExecution:
            exe = self._lock_pending(session, action_id)
            exe.status = ActionStatus.REJECTED
            exe.decided_by = by
            exe.decided_at = self.clock()
            exe.reason = note or f"rejected by {by}"
            exe.finished_at = exe.decided_at
            self._event(session, exe, "action_rejected", exe.reason, by)
            return exe

        exe = self._retrying(_tx)
        self._count(exe)
        return exe

    def _lock_pending(self, session: Session, action_id: int) -> ActionExecution:
        exe = session.execute(
            select(ActionExecution)
            .where(ActionExecution.id == action_id)
            .with_for_update(key_share=True)
        ).scalar_one_or_none()
        if exe is None:
            raise ActionNotFoundError(action_id)
        if exe.status != ActionStatus.PENDING_APPROVAL:
            raise ActionStateError(f"action {action_id} is {exe.status}, not pending approval")
        return exe

    # ---------------------------------------------------------------- the loop

    def _run_from(
        self, incident_id: int, runbook: Runbook, start: int, trigger: dict[str, Any]
    ) -> list[int]:
        touched: list[int] = []
        for index in range(start, len(runbook.steps)):
            step = runbook.steps[index]
            plan = partial(
                self._plan,
                incident_id=incident_id,
                runbook=runbook,
                index=index,
                step=step,
                trigger=trigger,
            )
            exe = self._retrying(plan)
            if exe is None:
                # Already planned by an earlier alert of this incident, or incident closed.
                return touched
            touched.append(exe.id)
            self._count(exe)
            exe = self._finish(exe)
            if exe.status == ActionStatus.PENDING_APPROVAL:
                self._notify_safe(incident_id, "approval_needed")
                return touched
            if exe.status not in (ActionStatus.SUCCEEDED, ActionStatus.DRY_RUN):
                self._halt(exe, runbook, index)
                return touched
        return touched

    def _halt(self, exe: ActionExecution, runbook: Runbook, index: int) -> None:
        remaining = len(runbook.steps) - index - 1
        if remaining <= 0:
            return

        def _tx(session: Session) -> None:
            fresh = session.get(ActionExecution, exe.id)
            assert fresh is not None
            self._event(
                session,
                fresh,
                "runbook_halted",
                f"Runbook {runbook.name} stopped after step {index + 1} ({fresh.status}); "
                f"{remaining} later step(s) skipped",
                "autopilot",
            )

        self._retrying(_tx)

    def _plan(
        self,
        session: Session,
        incident_id: int,
        runbook: Runbook,
        index: int,
        step: Step,
        trigger: dict[str, Any],
    ) -> ActionExecution | None:
        incident = session.execute(
            select(Incident).where(Incident.id == incident_id).with_for_update(key_share=True)
        ).scalar_one_or_none()
        if incident is None or incident.status == IncidentStatus.RESOLVED:
            return None
        already = session.execute(
            select(ActionExecution.id).where(
                ActionExecution.incident_id == incident_id,
                ActionExecution.runbook == runbook.name,
                ActionExecution.step_index == index,
            )
        ).first()
        if already is not None:
            return None

        if index == 0:
            lifecycle.add_event(
                session,
                incident,
                "runbook_matched",
                f"Runbook {runbook.name} matched ({len(runbook.steps)} step(s))",
                data={"runbook": runbook.name},
            )

        needs_approval = (
            step.requires_approval or step.action in self.settings.approval_required_actions
        )
        exe = ActionExecution(
            incident_id=incident_id,
            runbook=runbook.name,
            step_index=index,
            action_type=step.action,
            target_key="(unresolved)",
            params=step.params,
            status=ActionStatus.BLOCKED,
            requires_approval=needs_approval,
            force_dry_run=step.dry_run,
            trigger=trigger,
            requested_at=self.clock(),
        )
        session.add(exe)

        action = self.registry.get(step.action)
        problem: str | None = None
        if action is None:
            problem = f"unknown action type {step.action!r}"
        else:
            try:
                params = action.validate(
                    render(step.params, trigger["labels"], trigger["annotations"]), self.settings
                )
            except (TemplateError, ActionValidationError) as exc:
                problem = f"invalid parameters: {exc}"
            else:
                exe.params = params
                exe.target_key = action.target_key(params)
                if step.action not in self.settings.action_allowlist:
                    problem = "action type is not in the allowlist"

        session.flush()
        if problem is not None:
            self._block(session, exe, problem)
        elif needs_approval:
            exe.status = ActionStatus.PENDING_APPROVAL
            exe.reason = "waiting for human approval"
            assert action is not None
            self._event(
                session,
                exe,
                "action_pending_approval",
                f"{step.name}: {action.describe(exe.params)} needs approval "
                f"(POST /api/v1/actions/{exe.id}/approve)",
                "autopilot",
            )
        else:
            self._apply_budgets(session, exe)
        return exe

    def _block(self, session: Session, exe: ActionExecution, reason: str) -> None:
        exe.status = ActionStatus.BLOCKED
        exe.reason = reason
        exe.finished_at = self.clock()
        self._event(
            session, exe, "action_blocked", f"{exe.action_type} blocked: {reason}", "guardrails"
        )

    def _lock_row(self, session: Session, key: str) -> ActionTarget:
        row = session.execute(
            select(ActionTarget)
            .where(ActionTarget.target_key == key)
            .with_for_update(key_share=True)
        ).scalar_one_or_none()
        if row is None:
            # A concurrent insert of the same key raises IntegrityError and the whole
            # transaction is retried by _retrying, after which the row exists.
            row = ActionTarget(target_key=key)
            session.add(row)
            session.flush()
        return row

    def _apply_budgets(self, session: Session, exe: ActionExecution) -> None:
        """Cooldown, rate limit and blast radius, checked under a global lock.

        Holding one lock row for every decision serialises decisions across all
        replicas. Decisions are a few indexed queries, so this is cheap, and it makes
        the global budget exact rather than best-effort.
        """
        s = self.settings
        self._lock_row(session, GLOBAL_LOCK_KEY)
        target = self._lock_row(session, exe.target_key)
        now = self.clock()
        window_start = now - timedelta(seconds=s.rate_limit_window_seconds)
        budgeted = [status.value for status in BUDGETED_ACTION_STATUSES]

        if target.last_action_at is not None and s.cooldown_seconds > 0:
            elapsed = (now - target.last_action_at).total_seconds()
            if elapsed < s.cooldown_seconds:
                self._block(
                    session,
                    exe,
                    f"cooldown: {exe.target_key} was acted on {int(elapsed)}s ago "
                    f"(cooldown {s.cooldown_seconds}s)",
                )
                return

        recent_on_target = session.scalar(
            select(func.count())
            .select_from(ActionExecution)
            .where(
                ActionExecution.target_key == exe.target_key,
                ActionExecution.status.in_(budgeted),
                ActionExecution.started_at >= window_start,
            )
        )
        if (recent_on_target or 0) >= s.rate_limit_max_actions:
            self._block(
                session,
                exe,
                f"rate limit: {recent_on_target} actions on {exe.target_key} in the last "
                f"{s.rate_limit_window_seconds}s (max {s.rate_limit_max_actions})",
            )
            return

        other_targets = session.scalar(
            select(func.count(func.distinct(ActionExecution.target_key))).where(
                ActionExecution.incident_id == exe.incident_id,
                ActionExecution.status.in_(budgeted),
                ActionExecution.target_key != exe.target_key,
            )
        )
        if (other_targets or 0) + 1 > s.max_targets_per_incident:
            self._block(
                session,
                exe,
                f"blast radius: incident already touched {other_targets} target(s) "
                f"(max {s.max_targets_per_incident})",
            )
            return

        recent_global = session.scalar(
            select(func.count())
            .select_from(ActionExecution)
            .where(
                ActionExecution.status.in_(budgeted),
                ActionExecution.started_at >= window_start,
            )
        )
        if (recent_global or 0) >= s.global_max_actions_per_window:
            self._block(
                session,
                exe,
                f"blast radius: {recent_global} actions across all targets in the last "
                f"{s.rate_limit_window_seconds}s (max {s.global_max_actions_per_window})",
            )
            return

        target.last_action_at = now
        exe.started_at = now
        action = self.registry.get(exe.action_type)
        assert action is not None
        description = action.describe(exe.params)
        if s.dry_run or exe.force_dry_run:
            exe.status = ActionStatus.DRY_RUN
            exe.finished_at = now
            why = "global dry-run" if s.dry_run else "step forces dry-run"
            exe.reason = f"dry run ({why}); would have run: {description}"
            exe.result = {"would_run": description}
            self._event(session, exe, "action_dry_run", exe.reason, "autopilot")
        else:
            exe.status = ActionStatus.RUNNING
            exe.reason = None
            self._event(session, exe, "action_started", f"Running: {description}", "autopilot")

    def _finish(self, exe: ActionExecution) -> ActionExecution:
        """Execute a ``running`` action outside any transaction and record the result."""
        if exe.status != ActionStatus.RUNNING:
            return exe
        action = self.registry.get(exe.action_type)
        assert action is not None
        try:
            result = action.execute(exe.params, self.settings)
        except Exception as exc:
            log.exception("action %s raised", exe.action_type)
            result = ActionResult(False, f"unexpected error: {type(exc).__name__}: {exc}")

        def _tx(session: Session) -> ActionExecution:
            fresh = session.get(ActionExecution, exe.id)
            assert fresh is not None
            fresh.status = ActionStatus.SUCCEEDED if result.ok else ActionStatus.FAILED
            fresh.finished_at = self.clock()
            fresh.result = {"detail": result.detail, **result.data}
            fresh.reason = result.detail
            kind = "action_succeeded" if result.ok else "action_failed"
            self._event(session, fresh, kind, f"{exe.action_type}: {result.detail}", "autopilot")
            return fresh

        done = self._retrying(_tx)
        self._count(done)
        if done.status == ActionStatus.FAILED:
            self._notify_safe(done.incident_id, "action_failed")
        return done
