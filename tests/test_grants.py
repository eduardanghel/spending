import logging
import os
from collections.abc import Iterator

import pytest
from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from psycopg import sql

ROLE = f"m1_test_app_role_{os.getpid()}"
QUOTED_ROLE = f"jobs-runtime@p{os.getpid()}.iam"


def _role_exists(role: str) -> bool:
    with connection.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role])
        return cur.fetchone() is not None


def _run(template: str, role: str) -> None:
    stmt = sql.SQL(template).format(sql.Identifier(role))
    with connection.cursor() as cur:
        cur.execute(stmt.as_string(connection.connection))


def _make_role(role: str) -> None:
    _run("CREATE ROLE {} NOLOGIN", role)


def _remove_role(role: str) -> None:
    if _role_exists(role):
        _run("DROP OWNED BY {}", role)
        _run("DROP ROLE {}", role)


@pytest.fixture
def app_role(db: None) -> Iterator[str]:
    _remove_role(ROLE)
    _make_role(ROLE)
    yield ROLE
    _remove_role(ROLE)


@pytest.fixture
def quoted_role(db: None) -> Iterator[str]:
    _remove_role(QUOTED_ROLE)
    _make_role(QUOTED_ROLE)
    yield QUOTED_ROLE
    _remove_role(QUOTED_ROLE)


def _has(fn: str, role: str, obj: str, priv: str) -> bool:
    with connection.cursor() as cur:
        cur.execute(f"SELECT {fn}(%s, %s, %s)", [role, obj, priv])
        row = cur.fetchone()
    assert row is not None
    return bool(row[0])


def test_grants_dml_but_not_ddl(app_role: str) -> None:
    with override_settings(DB_APP_ROLE=app_role):
        call_command("grant_db_access")
    assert _has("has_table_privilege", app_role, "ledger_transaction", "INSERT")
    assert _has("has_table_privilege", app_role, "ledger_transaction", "SELECT")
    for priv in ("TRUNCATE", "REFERENCES", "TRIGGER"):
        assert not _has("has_table_privilege", app_role, "ledger_transaction", priv)
    seq = "ledger_transaction_id_seq"
    assert _has("has_sequence_privilege", app_role, seq, "USAGE")
    assert _has("has_sequence_privilege", app_role, seq, "SELECT")
    assert not _has("has_sequence_privilege", app_role, seq, "UPDATE")
    assert not _has("has_schema_privilege", app_role, "public", "CREATE")
    assert _has("has_schema_privilege", app_role, "public", "USAGE")


def test_grant_is_idempotent(app_role: str) -> None:
    with override_settings(DB_APP_ROLE=app_role):
        call_command("grant_db_access")
        call_command("grant_db_access")
    assert _has("has_table_privilege", app_role, "ledger_transaction", "UPDATE")


def test_noop_without_role(db: None, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO), override_settings(DB_APP_ROLE=""):
        call_command("grant_db_access")
    assert "DB_APP_ROLE unset" in caplog.text


def test_role_name_is_quoted(quoted_role: str) -> None:
    with override_settings(DB_APP_ROLE=quoted_role):
        call_command("grant_db_access")
    assert _has("has_table_privilege", quoted_role, "ledger_transaction", "DELETE")


def test_deploy_migrate_migrates_then_grants(app_role: str) -> None:
    with override_settings(DB_APP_ROLE=app_role):
        call_command("deploy_migrate")
    assert _has("has_table_privilege", app_role, "ledger_transaction", "INSERT")


def test_default_privileges_cover_later_tables(app_role: str) -> None:
    with override_settings(DB_APP_ROLE=app_role):
        call_command("grant_db_access")
    # Created after the grant, by the same identity that ran it.
    with connection.cursor() as cur:
        cur.execute("CREATE TABLE ops_later_table (id bigint GENERATED ALWAYS AS IDENTITY, v int)")
    assert _has("has_table_privilege", app_role, "ops_later_table", "INSERT")
    assert not _has("has_table_privilege", app_role, "ops_later_table", "TRUNCATE")
    assert _has("has_sequence_privilege", app_role, "ops_later_table_id_seq", "USAGE")
