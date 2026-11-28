from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.executor import MigrationExecutor

from tests.acceptance.conftest import Fetch, require_env


def _scalar(conn: BaseDatabaseWrapper, query: str, params: list[str] | None = None) -> object:
    with conn.cursor() as cur:
        cur.execute(query, params)
        row = cur.fetchone()
    assert row is not None
    return row[0]


def test_ready_reports_db_ok(fetch: Fetch) -> None:
    resp = fetch("/ready")
    assert resp.status == 200
    assert resp.body == {"status": "ok", "db": "ok"}


def test_connected_as_jobs_iam_user(db_connection: BaseDatabaseWrapper) -> None:
    user = str(_scalar(db_connection, "SELECT current_user"))
    assert user.startswith("jobs-runtime@") and user.endswith(".iam"), (
        f"connected as {user!r}, expected jobs-runtime@<project>.iam"
    )


def test_postgres_16(db_connection: BaseDatabaseWrapper) -> None:
    version = int(str(_scalar(db_connection, "SELECT current_setting('server_version_num')")))
    assert version // 10000 == 16, f"server_version_num is {version}"


def test_no_unapplied_migrations(db_connection: BaseDatabaseWrapper) -> None:
    executor = MigrationExecutor(db_connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    pending = [f"{m.app_label}.{m.name}" for m, _backwards in plan]
    assert not pending, f"unapplied migrations: {pending}"


def test_institutions_seeded(db_connection: BaseDatabaseWrapper) -> None:
    count = _scalar(db_connection, "SELECT count(*) FROM connections_institution")
    assert count == 19, f"expected 19 seeded institutions, found {count}"


def test_api_role_has_dml_not_ddl(db_connection: BaseDatabaseWrapper) -> None:
    role = require_env("DB_APP_ROLE")

    def has(fn: str, obj: str, priv: str) -> bool:
        return bool(_scalar(db_connection, f"SELECT {fn}(%s, %s, %s)", [role, obj, priv]))

    assert has("has_table_privilege", "ledger_transaction", "INSERT"), f"{role} cannot INSERT"
    assert not has("has_table_privilege", "ledger_transaction", "TRUNCATE"), f"{role} can TRUNCATE"
    assert not has("has_schema_privilege", "public", "CREATE"), f"{role} can CREATE in public"
