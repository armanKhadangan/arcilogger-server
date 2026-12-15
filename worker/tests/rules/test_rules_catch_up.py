"""The rule engine catching up several slices in one run (#365).

A run that is behind evaluates its slices in a few transactions, each slice in a savepoint, and
must leave exactly what one transaction per slice (the engine before #365, kept here as
:func:`_reference_run_rules`) leaves: the same alerts with the same keys, times, severities,
titles and details, the same evidence and alert events, the same ``rule_state`` and the same
counts in the job's details, also when a slice fails midway. The round-trip test pins what a
catch-up costs per slice beyond the rule's own statements.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, delete, event, func, insert, select, text
from sqlalchemy.orm import Session, sessionmaker

from arcilogger_db.engine import session_factory
from arcilogger_db.models import Alert, AlertEvent, AlertEvidence, FgTraffic, RuleState
from arcilogger_db.partitions import ensure_partitions
from arcilogger_db.settings import set_setting
from arcilogger_worker.alerts.store import open_alert, resolve
from arcilogger_worker.rules import engine as rule_engine
from arcilogger_worker.rules.engine import (
    EngineReport,
    RuleRun,
    _error_name,
    _record_failure,
    _resolve_cleared,
    _state,
    evaluate_slice,
    newest_input,
    run_rules,
    slices,
    step,
)
from arcilogger_worker.rules.model import EvidenceRef, Hit, Param, RuleContext, RuleDef
from arcilogger_worker.rules.settings import (
    EngineSettings,
    effective,
    engine_settings,
    runs,
    stored_overrides,
)

NOW = datetime(2026, 11, 12, 9, 45, tzinfo=UTC)
#: The horizon at NOW with the default ``rules.lag_seconds`` (120).
HORIZON = NOW - timedelta(seconds=120)
#: 40 minutes later: eight slices of 300 s behind.
LATER = NOW + timedelta(minutes=40)
TABLE = FgTraffic.__table__
#: External addresses (RFC 5737).
SCANNER, OTHER, THIRD = "198.51.100.7", "203.0.113.9", "198.51.100.23"


def _denied(session: Session, context: RuleContext) -> Iterable[Hit]:
    """Per ``srcip``, the rows with ``action`` in ``deny_actions`` received in the window, when
    at least ``threshold`` and at least one in the slice (as in ``test_rules_engine.py``)."""
    params = context.settings.params
    actions = list(params["deny_actions"])  # type: ignore[call-overload]
    match = (
        (TABLE.c.time >= context.time_low)
        & (TABLE.c.time <= context.time_high)
        & (TABLE.c.time_received > context.window_start)
        & (TABLE.c.time_received <= context.end)
        & TABLE.c.action.in_(actions)
    )
    groups = session.execute(
        select(TABLE.c.srcip, func.count(), func.max(TABLE.c.time_received))
        .where(match)
        .group_by(TABLE.c.srcip)
        .having(func.count() >= params["threshold"])
        .having(func.max(TABLE.c.time_received) > context.start)
        .order_by(TABLE.c.srcip)
    ).all()
    hits = []
    for srcip, count, newest in groups:
        rows = session.execute(
            select(
                TABLE.c.id,
                TABLE.c.time,
                TABLE.c.time_received,
                TABLE.c.source,
                TABLE.c.raw_day,
                TABLE.c.raw_line,
                TABLE.c.raw_offset,
            )
            .where(match & (TABLE.c.srcip == srcip))
            .order_by(TABLE.c.time_received, TABLE.c.id)
            .limit(20)
        ).all()
        evidence = [EvidenceRef("fg_traffic", *row) for row in rows]
        values = {"reason_tr": "eşik aşıldı", "reason_en": "over the threshold"}
        hits.append(Hit(key=str(srcip), time=newest, count=count, values=values, evidence=evidence))
    return hits


PARAMS = (
    Param("threshold", "int", 3, 1, 10_000, "Eşik", "Threshold"),
    Param("deny_actions", "strings", ("deny",), 1, 20, "Eylemler", "Actions"),
)
RULE = RuleDef(
    id="R02",
    kind="event",
    severity="medium",
    window_seconds=300,
    cooldown_seconds=3600,
    params=PARAMS,
    inputs=("fg_traffic",),
    evaluate=_denied,
)
CONDITION = RuleDef(
    id="R17",
    kind="condition",
    severity="high",
    window_seconds=300,
    cooldown_seconds=0,
    params=PARAMS,
    inputs=("fg_traffic",),
    evaluate=_denied,
    clear_seconds=600,
)


@pytest.fixture
def sessions(db_engine: Engine) -> sessionmaker[Session]:
    with db_engine.begin() as connection:
        ensure_partitions(connection, today=date(2026, 11, 12))
    return session_factory(db_engine)


# -- the engine before #365: one transaction per slice ------------------------------------------


def _reference_run_rule(
    sessions: sessionmaker[Session],
    rule: RuleDef,
    settings: Any,
    engine: EngineSettings,
    *,
    now: datetime,
    inputs: dict[str, datetime | None],
) -> RuleRun:
    """``engine.run_rule`` as of wave-6 bccc4eff (every slice in its own transaction)."""
    run = RuleRun(rule.id)
    horizon = now - engine.lag
    if not runs(rule, settings):
        with sessions() as session:
            state = _state(session, rule.id)
            state.watermark = None
            state.updated_at = now
            session.commit()
        return run
    with sessions() as session:
        state = _state(session, rule.id)
        if state.watermark is None:
            state.watermark = horizon
            state.updated_at = now
            run.started = True
        elif horizon - state.watermark > engine.max_catch_up:
            state.watermark = horizon - engine.max_catch_up
            state.skipped_until = state.watermark
            run.skipped_until = state.watermark
        watermark = state.watermark
        session.commit()
    for bounds in slices(watermark, horizon, step(engine, settings)):
        try:
            evaluate_slice(sessions, rule, settings, engine, bounds, now, run)
        except Exception as exc:
            _record_failure(sessions, rule, engine, _error_name(exc), now)
            run.failed = True
            break
    with sessions() as session:
        state = _state(session, rule.id)
        state.last_run_at = now
        newest = newest_input(
            session, rule.inputs, now - engine.no_data - engine.max_device_skew, inputs
        )
        if newest is not None and (state.last_input_at is None or newest > state.last_input_at):
            state.last_input_at = newest
        if rule.kind == "condition" and not run.failed and state.watermark == horizon:
            run.resolved += _resolve_cleared(session, rule, horizon, now)
        session.commit()
    return run


def _reference_run_rules(
    sessions: sessionmaker[Session], *, now: datetime, rules: Sequence[RuleDef]
) -> EngineReport:
    selected = tuple(rules)
    with sessions() as session:
        engine = engine_settings(session)
        stored = stored_overrides(session, selected)
    report = EngineReport()
    inputs: dict[str, datetime | None] = {}
    for rule in selected:
        settings = effective(rule, stored[rule.id])
        report.rules.append(
            _reference_run_rule(sessions, rule, settings, engine, now=now, inputs=inputs)
        )
    return report


# -- the scenario ---------------------------------------------------------------------------------


def _rows(
    sessions: sessionmaker[Session], received: datetime, count: int, *, srcip: str = SCANNER
) -> None:
    with sessions() as session:
        session.execute(
            insert(FgTraffic),
            [
                {
                    "time": received - timedelta(seconds=1),
                    "time_received": received + timedelta(milliseconds=n),
                    "source": "fw1",
                    "sender": "172.20.0.1",
                    "raw_day": date(2026, 11, 12),
                    "raw_line": 100 + n,
                    "raw_offset": 1000 * n,
                    "action": "deny",
                    "srcip": srcip,
                    "dstip": "172.20.41.17",
                    "dstport": 1000 + n,
                }
                for n in range(count)
            ],
        )
        session.commit()


def _setting(sessions: sessionmaker[Session], key: str, value: Any) -> None:
    with sessions() as session:
        set_setting(session, key, value, updated_by=":system")
        session.commit()


def _data(sessions: sessionmaker[Session]) -> None:
    """The logs of the backlog (written once; the derived tables are reset between the arms)."""
    _rows(sessions, HORIZON + timedelta(seconds=20), 5)  # slice 1: SCANNER opens
    _rows(sessions, HORIZON + timedelta(minutes=7), 4)  # slice 2: SCANNER updated
    _rows(sessions, HORIZON + timedelta(minutes=15, seconds=30), 3, srcip=OTHER)  # cooled
    _rows(sessions, HORIZON + timedelta(minutes=38), 3, srcip=THIRD)  # the last slice


def _start(sessions: sessionmaker[Session], rules: Sequence[RuleDef]) -> None:
    """The state before the backlog: the rules started at NOW, a closed alert of OTHER whose
    cooldown is still running, and R02 failing twice in a row with ``R20-rules:R02`` open."""
    with sessions() as session:
        for rule in rules:
            state = _state(session, rule.id)
            state.watermark = HORIZON
            state.updated_at = NOW
        closed = open_alert(
            session,
            rule="R02",
            severity="medium",
            title="kapalı",
            details={"title_en": "closed", "count": 3, "last_time": HORIZON.isoformat()},
            key=f"R02:{OTHER}",
            time=HORIZON - timedelta(minutes=10),
            now=HORIZON - timedelta(minutes=10),
        ).alert
        session.flush()
        resolve(closed, reason="test", now=HORIZON - timedelta(minutes=5))
        session.commit()
    with sessions() as session:
        engine = engine_settings(session)
    for _ in range(3):
        _record_failure(sessions, RULE, engine, "RuntimeError", NOW)


def _reset(sessions: sessionmaker[Session]) -> None:
    with sessions() as session:
        for model in (AlertEvent, AlertEvidence, Alert, RuleState):
            session.execute(delete(model))
        session.commit()


#: Columns left out of :func:`_snapshot`: the generated ids, and the database clock's moment of
#: an alert's last write (``alerts.updated_at``; ``rule_state.updated_at`` is the run's ``now``).
UNCOMPARED = {"alerts": frozenset({"id", "updated_at"})}


def _snapshot(sessions: sessionmaker[Session]) -> dict[str, list[dict[str, Any]]]:
    """Everything the engine writes, without the generated ids (an alert by its key and time)
    and without ``alerts.updated_at``, the database clock's moment of the last write."""
    with sessions() as session:
        names = {
            row.id: (row.dedup_key, row.time.isoformat())
            for row in session.execute(select(Alert.id, Alert.dedup_key, Alert.time))
        }

        def rows(table: Any) -> list[dict[str, Any]]:
            found = []
            for row in session.execute(select(table)).mappings():
                skip = UNCOMPARED.get(table.name, frozenset({"id"}))
                item = {key: value for key, value in row.items() if key not in skip}
                if "alert_id" in item:
                    item["alert_id"] = names[item["alert_id"]]
                found.append(item)
            return sorted(found, key=repr)

        return {
            "alerts": rows(Alert.__table__),
            "evidence": rows(AlertEvidence.__table__),
            "events": rows(AlertEvent.__table__),
            "rule_state": rows(RuleState.__table__),
        }


@dataclass
class Arms:
    """What the batched engine and the reference left after the same runs."""

    engine: list[Any]
    reference: list[Any]


def _both(
    sessions: sessionmaker[Session],
    rules: Sequence[RuleDef],
    runs_at: Sequence[tuple[datetime, Sequence[RuleDef]]],
) -> Arms:
    """Run ``runs_at`` with the engine and with the reference from the same start state; the
    details and the snapshot after each run."""
    found: dict[str, list[Any]] = {"engine": [], "reference": []}
    for arm in ("engine", "reference"):
        _reset(sessions)
        _start(sessions, rules)
        for at, selected in runs_at:
            runner = run_rules if arm == "engine" else _reference_run_rules
            details = runner(sessions, now=at, rules=selected).details()
            found[arm].append((details, _snapshot(sessions)))
    return Arms(found["engine"], found["reference"])


def _differences(engine: Any, reference: Any, path: str = "") -> list[str]:
    """Where the engine's result differs from the reference's (a path per difference)."""
    if isinstance(engine, dict) and isinstance(reference, dict):
        found = []
        for key in sorted(set(engine) | set(reference), key=str):
            found += _differences(
                engine.get(key, "<missing>"), reference.get(key, "<missing>"), f"{path}.{key}"
            )
        return found
    if isinstance(engine, list | tuple) and isinstance(reference, list | tuple):
        if len(engine) != len(reference):
            return [f"{path}: {len(engine)} items, the reference {len(reference)}"]
        found = []
        for index, (mine, theirs) in enumerate(zip(engine, reference, strict=True)):
            found += _differences(mine, theirs, f"{path}[{index}]")
        return found
    return [] if engine == reference else [f"{path}: {engine!r}, the reference {reference!r}"]


def _failing_at(start: datetime) -> RuleDef:
    """R02 that fails with a database error in the slice starting at ``start``."""

    def evaluate(session: Session, context: RuleContext) -> Iterable[Hit]:
        hits = list(_denied(session, context))
        if context.start == start:
            session.execute(text("SELECT 1 / 0"))  # aborts the transaction (DataError)
        return hits

    return RuleDef(**{**RULE.__dict__, "evaluate": evaluate})


# -- equivalence ----------------------------------------------------------------------------------

#: ``None``: the engine's own batch size; ``3``: the eight slices in three transactions.
BATCHES = (None, 3)


@pytest.mark.parametrize("batch", BATCHES)
def test_a_catch_up_leaves_what_one_transaction_per_slice_leaves(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, batch: int | None
) -> None:
    if batch is not None:
        monkeypatch.setattr(rule_engine, "BATCH_SLICES", batch, raising=False)
    _setting(sessions, "rules.evidence_max", 7)
    _data(sessions)
    rules = (RULE, CONDITION)
    arms = _both(sessions, rules, [(LATER, rules), (LATER + timedelta(minutes=1), rules)])
    (details, snapshot), _ = arms.engine
    # The scenario reaches what it should: an opened, an updated and a cooled hit, the evidence
    # cap, the failing rule's alert resolved, the condition's alerts cleared.
    assert details["slices"] == 16
    assert (details["opened"], details["updated"], details["cooled"]) == (5, 2, 1)
    alerts = {row["dedup_key"]: row for row in snapshot["alerts"]}
    assert alerts[f"R02:{SCANNER}"]["details"]["count"] == 5
    assert alerts[f"R02:{OTHER}"]["details"]["after_close"]["count"] == 3
    assert alerts["R20-rules:R02"]["state"] == "resolved"
    assert alerts[f"R17:{SCANNER}"]["state"] == "resolved"
    assert alerts[f"R17:{THIRD}"]["state"] == "open"
    assert len([row for row in snapshot["evidence"] if row["alert_id"][0] == f"R02:{SCANNER}"]) == 7
    assert _differences(arms.engine, arms.reference) == []


@pytest.mark.parametrize("batch", BATCHES)
@pytest.mark.parametrize("failing", [0, 4])
def test_a_slice_that_fails_midway_leaves_what_it_left_before(
    sessions: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    batch: int | None,
    failing: int,
) -> None:
    """The slices before the failing one are kept, the failing one is rolled back and counted
    (``R20-rules`` after ``rules.failures_alert`` in a row), and the next run evaluates it
    again. Batches of 3 put the failing slice 4 in the middle of the second transaction."""
    if batch is not None:
        monkeypatch.setattr(rule_engine, "BATCH_SLICES", batch, raising=False)
    _data(sessions)
    broken = _failing_at(HORIZON + timedelta(minutes=5 * failing))
    rules = (RULE, CONDITION)
    arms = _both(
        sessions,
        rules,
        [
            (LATER, (broken, CONDITION)),
            (LATER, (broken, CONDITION)),
            (LATER + timedelta(minutes=1), rules),
        ],
    )
    (details, snapshot), _, _ = arms.engine
    assert details["failed"] == ["R02"]
    state = {row["rule"]: row for row in snapshot["rule_state"]}["R02"]
    assert state["watermark"] == HORIZON + timedelta(minutes=5 * failing)
    assert state["last_error"] == "DataError: DivisionByZero"
    assert state["failures"] == (4 if failing == 0 else 1)
    assert _differences(arms.engine, arms.reference) == []


def test_a_switched_off_and_a_skipped_rule_leave_what_they_left_before(
    sessions: sessionmaker[Session],
) -> None:
    _data(sessions)
    _setting(sessions, "rules.max_catch_up_hours", 1)
    _setting(sessions, "rules.R17", {"enabled": False})
    rules = (RULE, CONDITION)
    arms = _both(sessions, rules, [(NOW + timedelta(hours=2), rules)])
    ((details, snapshot),) = arms.engine
    assert details["skipped_backlog"] == ["R02"]
    assert {row["rule"]: row["watermark"] for row in snapshot["rule_state"]}["R17"] is None
    assert _differences(arms.engine, arms.reference) == []


@pytest.mark.parametrize("batch", BATCHES)
def test_a_lost_connection_loses_its_transaction_and_the_next_run_repeats_it(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, batch: int | None
) -> None:
    """The one difference to one transaction per slice (deviation W6-A-8): when the transaction
    itself fails, its good slices go with it. The failure is recorded, the job goes on with the
    next rule, nothing of the lost slices remains, and the next run evaluates them again."""
    if batch is not None:
        monkeypatch.setattr(rule_engine, "BATCH_SLICES", batch, raising=False)
    _data(sessions)
    _reset(sessions)
    _start(sessions, (RULE, CONDITION))
    cut = HORIZON + timedelta(minutes=20)

    def evaluate(session: Session, context: RuleContext) -> Iterable[Hit]:
        hits = list(_denied(session, context))
        if context.start == cut:
            session.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
        return hits

    broken = RuleDef(**{**RULE.__dict__, "evaluate": evaluate})
    details = run_rules(sessions, now=LATER, rules=(broken, CONDITION)).details()
    assert details["failed"] == ["R02"]
    snapshot = _snapshot(sessions)
    states = {row["rule"]: row for row in snapshot["rule_state"]}
    kept = HORIZON if batch is None else HORIZON + timedelta(minutes=15)  # batches of 3 slices
    assert states["R02"]["watermark"] == kept
    # Batches of 3: the first one committed (and set the failures back to 0) before the loss.
    failures = 4 if batch is None else 1
    # The slice's failure, as one transaction per slice recorded it.
    error = "OperationalError: AdminShutdown"
    assert (states["R02"]["failures"], states["R02"]["last_error"]) == (failures, error)
    assert states["R17"]["watermark"] == LATER - timedelta(seconds=120)  # the next rule ran
    keys = {row["dedup_key"] for row in snapshot["alerts"]}
    assert (f"R02:{SCANNER}" in keys) == (batch is not None)  # only committed slices remain
    assert f"R02:{THIRD}" not in keys
    details = run_rules(sessions, now=LATER, rules=(RULE, CONDITION)).details()
    assert details["failed"] == []
    alerts = {row["dedup_key"]: row for row in _snapshot(sessions)["alerts"]}
    assert alerts[f"R02:{SCANNER}"]["details"]["count"] == 5
    assert alerts[f"R02:{OTHER}"]["details"]["after_close"]["count"] == 3
    assert alerts[f"R02:{THIRD}"]["state"] == "open"
    assert alerts["R20-rules:R02"]["state"] == "resolved"


def test_a_state_lock_that_times_out_between_transactions_is_a_failure_of_the_rule(
    sessions: sessionmaker[Session], db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next transaction of a catch-up locks the rule's state under the statement timeout,
    as a slice of its own did: a lock held elsewhere past the timeout is the rule's failure
    (recorded, the job goes on with the next rule), not the job's."""
    monkeypatch.setattr(rule_engine, "BATCH_SLICES", 3, raising=False)
    _setting(sessions, "rules.statement_timeout_seconds", 1)
    _data(sessions)
    _reset(sessions)
    _start(sessions, (RULE, CONDITION))
    holder: list[threading.Thread] = []

    def hold() -> None:  # waits for the batch's commit, then keeps the state locked for 3 s
        with db_engine.connect() as connection:
            connection.execute(text("SELECT 1 FROM rule_state WHERE rule = 'R02' FOR UPDATE"))
            connection.execute(text("SELECT pg_sleep(3)"))
            connection.rollback()

    def evaluate(session: Session, context: RuleContext) -> Iterable[Hit]:
        hits = list(_denied(session, context))
        if context.end == HORIZON + timedelta(minutes=15) and not holder:  # the batch's last
            holder.append(threading.Thread(target=hold))
            holder[0].start()
            for _ in range(100):  # until the other connection waits for the lock
                waiting = session.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
                    )
                )
                if waiting:
                    break
                time.sleep(0.05)
        return hits

    slow = RuleDef(**{**RULE.__dict__, "evaluate": evaluate})
    details = run_rules(sessions, now=LATER, rules=(slow, CONDITION)).details()
    holder[0].join(timeout=30)
    assert details["failed"] == ["R02"]
    states = {row["rule"]: row for row in _snapshot(sessions)["rule_state"]}
    assert states["R02"]["watermark"] == HORIZON + timedelta(minutes=15)  # the first batch
    assert states["R02"]["last_error"] == "OperationalError: QueryCanceled"
    assert states["R17"]["watermark"] == LATER - timedelta(seconds=120)  # the next rule ran


# -- round trips ----------------------------------------------------------------------------------


@dataclass
class Trips:
    """Database round trips seen by the engine: statements, BEGIN, COMMIT, ROLLBACK and the
    connection checks of the pool (``pool_pre_ping``), apart for the rule's own statements."""

    engine: int = 0
    rule: int = 0
    inside: bool = False

    def count(self) -> None:
        if self.inside:
            self.rule += 1
        else:
            self.engine += 1


@contextmanager
def _counted(db_engine: Engine, trips: Trips) -> Iterator[None]:
    def statement(*args: Any) -> None:
        trips.count()

    def other(*args: Any) -> None:
        trips.count()

    listeners = [
        (db_engine, "before_cursor_execute", statement),
        (db_engine, "begin", other),
        (db_engine, "commit", other),
        (db_engine, "rollback", other),
        (db_engine.pool, "checkout", other),
    ]
    for target, name, function in listeners:
        event.listen(target, name, function)
    try:
        yield
    finally:
        for target, name, function in listeners:
            event.remove(target, name, function)


def _counting(trips: Trips) -> RuleDef:
    def evaluate(session: Session, context: RuleContext) -> Iterable[Hit]:
        trips.inside = True
        try:
            return list(_denied(session, context))
        finally:
            trips.inside = False

    return RuleDef(**{**RULE.__dict__, "evaluate": evaluate})


def _catch_up(
    sessions: sessionmaker[Session], db_engine: Engine, rule: RuleDef, trips: Trips, at: datetime
) -> tuple[int, int]:
    before = (trips.engine, trips.rule)
    with _counted(db_engine, trips):
        details = run_rules(sessions, now=at, rules=(rule,)).details()
    assert details["failed"] == []
    return trips.engine - before[0], details["slices"]


def test_a_catch_up_costs_two_round_trips_per_slice_beyond_the_rule(
    sessions: sessionmaker[Session], db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Behind by two slices and by ten: each slice more costs the engine its savepoint and
    its release, nothing else (it used to cost a transaction of its own: the pool's connection
    check, BEGIN, the statement timeout, the state, the failing-rule alert, the watermark and
    COMMIT, seven round trips). The rule's own statements are not counted here."""
    monkeypatch.setattr(rule_engine, "BATCH_SECONDS", 3600.0, raising=False)
    trips = Trips()
    rule = _counting(trips)
    run_rules(sessions, now=NOW, rules=(rule,))  # started
    _rows(sessions, HORIZON + timedelta(seconds=20), 1)  # one row: no hit, newest input found
    two, two_slices = _catch_up(sessions, db_engine, rule, trips, NOW + timedelta(minutes=10))
    ten, ten_slices = _catch_up(sessions, db_engine, rule, trips, NOW + timedelta(hours=1))
    assert (two_slices, ten_slices) == (2, 10)
    per_slice = (ten - two) / (ten_slices - two_slices)
    assert per_slice <= 2, (two, ten)
    # The rest of a run, 17 round trips: the settings (the connection check, BEGIN, two
    # statements, ROLLBACK); the transaction of the slices (the connection check, BEGIN, the
    # state, the statement timeout, the failing-rule alert, the state written back, COMMIT);
    # the end of the run (the connection check, BEGIN, the state, the newest input, the state
    # written back, COMMIT).
    assert two - 2 * two_slices <= 17, two
