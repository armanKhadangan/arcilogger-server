"""The test-database support itself: skip/fail rules, unique names, a busy template, isolation,
cleanup."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from arcilogger_db import testing
from arcilogger_db.testing import TestDatabaseError, TestServer

PLUGIN_TEST = """
def test_needs_db(db_session):
    assert db_session is not None
"""
#: What PostgreSQL answers while another session is in the template, and when the role may not
#: end a session (an autovacuum worker's, for a role that is not a superuser).
BUSY = 'source database "arci_tpl_ornek" is being accessed by other users'
DENIED = "permission denied to terminate process"
#: The sessions in the stand-in template: an autovacuum worker and one the test role may end.
AUTOVACUUM, OWN = 4101, 4102


class DriverError(Exception):
    """The driver's error, as the helper reads it: its text and SQLSTATE (psycopg stays behind
    arcilogger_db, ADR-0005). SQLAlchemy wraps psycopg's ``ObjectInUse`` (55006) and
    ``QueryCanceled`` (57014) in an ``OperationalError``, ``InsufficientPrivilege`` (42501) in a
    ``ProgrammingError``."""

    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class Rows(list[int]):
    """A result's ``scalars()`` (only ``all()`` is used)."""

    def all(self) -> list[int]:
        return list(self)


class BusyTemplateAdmin:
    """Stands in for :class:`TestServer`'s admin engine. ``CREATE DATABASE`` finds the template
    busy for its first ``busy`` attempts; in it are an autovacuum worker, whose end is refused
    (or fails with ``refusal``), and a session the role may end."""

    def __init__(self, busy: int, refusal: DBAPIError | None = None) -> None:
        self.busy = busy
        self.refusal = refusal
        self.statements: list[str] = []

    @contextlib.contextmanager
    def connect(self) -> Iterator[BusyTemplateAdmin]:
        yield self

    def scalars(self, statement: Any, parameters: Any = None) -> Rows:
        self.statements.append(f"sessions {parameters['name']}")
        return Rows([AUTOVACUUM, OWN])

    def execute(self, statement: Any, parameters: Any = None) -> None:
        sql = str(statement)
        if "pg_terminate_backend" in sql:
            # one session (_terminate), or every session in one statement, as wave-6's _terminate
            # sent it: PostgreSQL aborts that at the first session it may not end
            for pid in [parameters["pid"]] if "pid" in parameters else [AUTOVACUUM, OWN]:
                self.statements.append(f"terminate {pid}")
                if pid == AUTOVACUUM:
                    raise self.refusal or ProgrammingError(
                        sql, parameters, DriverError(DENIED, "42501")
                    )
            return
        self.statements.append("create")
        if self.busy:
            self.busy -= 1
            raise OperationalError(sql, parameters, DriverError(BUSY, "55006"))


def test_environment_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(testing.ENV_DSN, raising=False)
    assert testing.admin_dsn_from_env() is None
    monkeypatch.setenv(testing.ENV_DSN, "  ")
    assert testing.admin_dsn_from_env() is None
    monkeypatch.setenv(testing.ENV_DSN, "postgresql://u:p@h/postgres")
    assert testing.admin_dsn_from_env() == "postgresql://u:p@h/postgres"
    for value, expected in (("1", True), ("true", True), ("", False), ("0", False)):
        monkeypatch.setenv(testing.ENV_REQUIRE, value)
        assert testing.database_required() is expected
    monkeypatch.setenv(testing.ENV_TIMESCALE, "off")
    assert testing.timescale_mode_from_env() == "off"
    monkeypatch.setenv(testing.ENV_TIMESCALE, "maybe")
    with pytest.raises(TestDatabaseError):
        testing.timescale_mode_from_env()


def test_database_tests_skip_without_dsn(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(testing.ENV_DSN, raising=False)
    monkeypatch.delenv(testing.ENV_REQUIRE, raising=False)
    pytester.makepyfile(test_db=PLUGIN_TEST)
    result = pytester.runpytest("-p", "arcilogger_db.pytest_plugin", "-rs")
    result.assert_outcomes(skipped=1)
    result.stdout.fnmatch_lines(["*ARCILOGGER_TEST_PG*"])


def test_database_tests_fail_without_dsn_when_required(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(testing.ENV_DSN, raising=False)
    monkeypatch.setenv(testing.ENV_REQUIRE, "1")
    pytester.makepyfile(test_db=PLUGIN_TEST)
    result = pytester.runpytest("-p", "arcilogger_db.pytest_plugin")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*ARCILOGGER_REQUIRE_DB=1 but ARCILOGGER_TEST_PG is not set*"])


def test_unreachable_server_fails_loudly(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(testing.ENV_DSN, "postgresql://nobody:x@127.0.0.1:1/postgres")
    monkeypatch.delenv(testing.ENV_REQUIRE, raising=False)
    pytester.makepyfile(test_db=PLUGIN_TEST)
    result = pytester.runpytest("-p", "arcilogger_db.pytest_plugin")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*server is not usable*"])


def test_names_are_unique_and_recognisable() -> None:
    names = {TestServer.new_name("t") for _ in range(50)}
    assert len(names) == 50
    assert all(testing._NAME.match(name) for name in names)
    assert all(len(name) <= 63 for name in names)


def test_a_session_the_test_role_may_not_end_is_left_in_the_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``create_template`` ends the sessions in a template it has migrated. A session the test
    role may not end, such as an autovacuum worker, no longer fails the session's template
    (#361): it is left, and every other session is still ended. Only that refusal is tolerated."""
    server = TestServer("postgresql://arci_test:arci_test@127.0.0.1:1/postgres")
    admin = BusyTemplateAdmin(busy=0)
    monkeypatch.setattr(server, "_admin", admin)
    server._terminate("arci_tpl_ornek")  # the last step of create_template
    ending = ["sessions arci_tpl_ornek", f"terminate {AUTOVACUUM}", f"terminate {OWN}"]
    assert admin.statements == ending

    # every other error still raises, also a ProgrammingError of another SQLSTATE
    statement = "SELECT pg_terminate_backend(pid) …"
    timeout = DriverError("canceling statement due to statement timeout", "57014")
    missing = DriverError('relation "pg_stat_activity" does not exist', "42P01")
    for error in (
        OperationalError(statement, None, timeout),
        ProgrammingError(statement, None, missing),
    ):
        monkeypatch.setattr(server, "_admin", BusyTemplateAdmin(busy=0, refusal=error))
        with pytest.raises(type(error)) as raised:
            server._terminate("arci_tpl_ornek")
        assert raised.value is error


def test_a_busy_template_is_copied_once_its_sessions_are_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``CREATE DATABASE … TEMPLATE`` fails while another session is in the template; the copy
    ends the template's sessions and tries again, with a growing pause. A session it may not end
    is waited for like any other (#361); a template still busy at the last attempt fails."""
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    server = TestServer("postgresql://arci_test:arci_test@127.0.0.1:1/postgres")
    ending = ["sessions arci_tpl_ornek", f"terminate {AUTOVACUUM}", f"terminate {OWN}"]
    admin = BusyTemplateAdmin(busy=2)
    monkeypatch.setattr(server, "_admin", admin)
    server.create_database("arci_t_ornek", template="arci_tpl_ornek")
    assert admin.statements == ["create", *ending, "create", *ending, "create"]
    assert slept == pytest.approx([0.1, 0.2])

    slept.clear()
    admin = BusyTemplateAdmin(busy=8)
    monkeypatch.setattr(server, "_admin", admin)
    with pytest.raises(OperationalError, match="being accessed by other users"):
        server.create_database("arci_t_ornek", template="arci_tpl_ornek")
    assert admin.statements == ["create", *ending] * 7 + ["create"]
    assert slept == pytest.approx([0.1 * attempt for attempt in range(1, 8)])


def test_each_test_gets_its_own_database(db_engine: Engine, pg_template: str) -> None:
    with db_engine.begin() as connection:
        name = connection.execute(text("SELECT current_database()")).scalar_one()
        connection.execute(text("INSERT INTO departments (name) VALUES ('Sadece bu test')"))
    assert name != pg_template
    assert name.startswith("arci_t_")


def test_previous_test_left_nothing_behind(db_engine: Engine) -> None:
    with db_engine.connect() as connection:
        count = connection.execute(
            text("SELECT count(*) FROM departments WHERE name = 'Sadece bu test'")
        ).scalar_one()
    assert count == 0


@pytest.mark.skipif(sys.platform == "win32", reason="stale detection is POSIX-only")
def test_stale_databases_of_dead_processes_are_dropped(pg_server: TestServer) -> None:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    stale = f"arci_t_{testing._HOST_TAG}_{dead.pid}_1_abcdef"
    alive = pg_server.new_name("t")
    pg_server.create_database(stale)
    pg_server.create_database(alive)
    try:
        dropped = pg_server.drop_stale()
        assert stale in dropped
        assert alive not in dropped
    finally:
        pg_server.drop_database(stale)
        pg_server.drop_database(alive)


def test_a_test_database_has_its_compression_policies_paused(db_engine: Engine) -> None:
    """A copy of the template keeps its compression policies defined but not scheduled: run
    against today's date they compressed the past days a test writes, under the test's inserts
    (DeadlockDetected in test_activity.py, hung CI runs). On the Linux CI job
    (``ARCILOGGER_EXPECT_TIMESCALE=1``) it fails instead of skipping."""
    with db_engine.connect() as connection:
        status = connection.execute(
            text("SELECT value FROM settings WHERE key = 'db.timescale'")
        ).scalar_one()
        if status["storage"] != "hypertables":
            if os.environ.get("ARCILOGGER_EXPECT_TIMESCALE") == "1":
                pytest.fail(f"TimescaleDB expected but the template has {status['storage']}")
            pytest.skip("TimescaleDB is not installed (the Linux CI job runs this)")
        scheduled = connection.execute(
            text(
                "SELECT hypertable_name, scheduled FROM timescaledb_information.jobs "
                "WHERE proc_name = 'policy_compression'"
            )
        ).all()
    assert [name for name, on in scheduled if on] == []
    if status.get("compression"):
        assert scheduled, "the policies stay defined"
