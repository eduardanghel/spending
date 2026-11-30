import uuid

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


def test_a_provider_the_code_never_heard_of_is_just_data(
    db_connection: BaseDatabaseWrapper,
) -> None:
    """Providers are data (issue #91): any name and country can be stored and used."""
    from connections.models import Account, Connection, Institution

    name = f"Acceptance Provider {uuid.uuid4().hex[:12]}"
    institution = Institution.objects.create(name=name, country="ZZ", connector_type="manual")
    try:
        connection = Connection.objects.create(institution=institution, status="active")
        Account.objects.create(
            connection=connection,
            external_id="acceptance-1",
            name="Synthetic",
            type="current",
            currency="GBP",
        )
        found = Account.objects.get(connection__institution__name=name)
        assert found.connection.institution.country == "ZZ"
    finally:
        Account.objects.filter(connection__institution=institution).delete()
        Connection.objects.filter(institution=institution).delete()
        institution.delete()


def test_api_role_has_dml_not_ddl(db_connection: BaseDatabaseWrapper) -> None:
    role = require_env("DB_APP_ROLE")

    def has(fn: str, obj: str, priv: str) -> bool:
        return bool(_scalar(db_connection, f"SELECT {fn}(%s, %s, %s)", [role, obj, priv]))

    assert has("has_table_privilege", "ledger_transaction", "INSERT"), f"{role} cannot INSERT"
    assert not has("has_table_privilege", "ledger_transaction", "TRUNCATE"), f"{role} can TRUNCATE"
    assert not has("has_schema_privilege", "public", "CREATE"), f"{role} can CREATE in public"


def test_a_third_level_category_is_refused_by_the_database(
    db_connection: BaseDatabaseWrapper,
) -> None:
    """Issue #203: the two-level tree holds even for writes that skip `Category.clean()`."""
    from django.db import IntegrityError, transaction

    from ledger.models import Category
    from tests.acceptance.insights_data import synthetic_category

    grandchild = f"Acceptance Grandchild {uuid.uuid4().hex[:12]}"
    with (
        synthetic_category("Acceptance Top") as top,
        synthetic_category("Acceptance Child", parent=top) as child,
    ):
        try:
            with transaction.atomic():
                Category.objects.create(name=grandchild, parent=child)
        except IntegrityError as exc:
            assert "two levels" in str(exc), exc
        else:
            Category.objects.filter(name=grandchild).delete()
            raise AssertionError("the database accepted a third-level category")
        assert not Category.objects.filter(name=grandchild).exists()


def test_a_half_flipped_branch_is_refused_but_the_admin_flip_works(
    db_connection: BaseDatabaseWrapper,
) -> None:
    """Issue #246: a child's is_spend must match its parent's, even for raw updates."""
    from django.db import IntegrityError, transaction

    from ledger.models import Category
    from tests.acceptance.admin_pages import admin_client
    from tests.acceptance.insights_data import synthetic_category

    with (
        synthetic_category("Acceptance Branch") as top,
        synthetic_category("Acceptance Leaf", parent=top) as child,
    ):
        try:
            with transaction.atomic():
                Category.objects.filter(pk=child.pk).update(is_spend=False)
        except IntegrityError as exc:
            assert "same is_spend" in str(exc), exc
        else:
            raise AssertionError("the database accepted a child that disagrees with its parent")
        assert Category.objects.get(pk=child.pk).is_spend is True

        with admin_client() as client:
            response = client.post(
                "/admin/ledger/category/",
                {"action": "mark_branch_not_spend", "_selected_action": [child.pk]},
            )
        assert response.status_code == 302, response.status_code
        flipped = Category.objects.filter(pk__in=[top.pk, child.pk])
        assert set(flipped.values_list("is_spend", flat=True)) == {False}


def test_the_category_tree_check_finds_nothing(db_connection: BaseDatabaseWrapper) -> None:
    """Issue #246: no third-level category or half-flipped branch survives from before."""
    from io import StringIO

    from django.core.management import call_command

    out = StringIO()
    call_command("category_check", stdout=out)
    assert out.getvalue().strip() == "third_level=0 is_spend_mismatch=0"
