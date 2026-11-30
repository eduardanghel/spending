import yaml
from django.db.backends.base.base import BaseDatabaseWrapper

from tests.acceptance.conftest import Fetch

EXPECTED_CONSTRAINTS = {
    # None of these names a currency: the reporting currency is a setting (#101).
    "txn_reporting_currency_iso4217",
    "txn_reporting_set_together",
    "txn_same_currency_not_converted",
    "txn_fx_source_none_is_same_currency",
    "txn_unconverted_has_no_rate",
    "txn_converted_has_rate",
    "txn_reporting_sign_matches",
    "txn_country_iso3166",
    "balancesnapshot_reporting_currency_iso4217",
    "balancesnapshot_reporting_set_together",
    "balancesnapshot_same_currency_matches",
    "fxrate_one_per_pair_per_day",
    "fxrate_two_currencies",
    "fxrate_quote_currency_iso4217",
    "budget_currency_iso4217",
    "institution_country_iso3166",
}


RETIRED_CONSTRAINTS = {
    "txn_gbp_amount_matches",
    "txn_fx_source_none_is_gbp",
    "txn_gbp_sign_matches",
    "balancesnapshot_gbp_amount_matches",
    "fxrate_one_per_day",
}


def test_no_constraint_hardcodes_gbp_any_more(db_connection: BaseDatabaseWrapper) -> None:
    with db_connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint WHERE conname = ANY(%s)",
            [sorted(RETIRED_CONSTRAINTS)],
        )
        left = sorted(row[0] for row in cursor.fetchall())
    assert not left, f"constraints that name GBP are still in the database: {left}"


def test_new_constraints_exist_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    with db_connection.cursor() as cursor:
        cursor.execute("SELECT conname FROM pg_constraint")
        present = {row[0] for row in cursor.fetchall()}
    missing = sorted(EXPECTED_CONSTRAINTS - present)
    assert not missing, f"constraints missing from the database: {missing}"


def test_openapi_tells_the_client_about_cursors_and_net_worth_range(
    fetch: Fetch, api_token: str
) -> None:
    # The schema the staging API serves, which the Swift client is generated from.
    resp = fetch("/api/v1/schema", headers={"Authorization": f"Bearer {api_token}"})
    assert resp.status == 200, f"/api/v1/schema got {resp.status}"
    doc = resp.body if isinstance(resp.body, dict) else yaml.safe_load(resp.body)
    ops = {op["operationId"]: op for item in doc["paths"].values() for op in item.values()}
    transactions = ops["transactions"]["description"]
    assert "malformed `cursor` answers 404" in transactions, transactions
    assert "bad `limit` or filter answers 400" in transactions, transactions
    review = ops["review"]["description"]
    assert "malformed `cursor` or `limit` answers 400" in review, review
    net_worth = ops["net_worth"]["description"]
    assert "first Sunday on or after the first snapshot" in net_worth, net_worth


# The reporting-currency fields each insight schema must list (#224).
REPORTING_FIELDS = {
    "ReviewItem": {"amount_reporting"},
    "ReviewPage": {"unconverted"},
    "Subscription": {"typical_reporting", "monthly_equivalent_reporting", "unconverted"},
    "Debt": {"owed_reporting", "monthly_payment_reporting", "unconverted"},
    "DebtTerms": {"min_payment_reporting"},
    "DebtProjection": {"balance_at_promo_end_reporting", "total_interest_reporting"},
}


def test_api_schema_lists_reporting_amounts(fetch: Fetch, api_token: str) -> None:
    resp = fetch("/api/v1/schema", headers={"Authorization": f"Bearer {api_token}"})
    assert resp.status == 200, f"/api/v1/schema got {resp.status}"
    assert isinstance(resp.body, dict), "the schema didn't come back as JSON"
    schemas = resp.body["components"]["schemas"]
    missing = {
        name: sorted(fields - set(schemas.get(name, {}).get("properties", {})))
        for name, fields in REPORTING_FIELDS.items()
    }
    missing = {name: fields for name, fields in missing.items() if fields}
    assert not missing, f"the staging schema lacks these fields: {missing}"


# The resolve body and the refusals each edit declares, so the Swift client can type them (#233).
RESOLVE_BODY = {"action", "category_id", "apply_to_similar", "other_id", "kind"}
DECLARED_ANSWERS = {
    "review_resolve": {"204", "400", "409"},
    "create_valuation": {"201", "400"},
    "set_budgets": {"200", "400"},
    "edit_subscription": {"200", "400", "404"},
}


def test_api_schema_lists_resolve_parameters_and_error_answers(
    fetch: Fetch, api_token: str
) -> None:
    resp = fetch("/api/v1/schema", headers={"Authorization": f"Bearer {api_token}"})
    assert resp.status == 200, f"/api/v1/schema got {resp.status}"
    assert isinstance(resp.body, dict), "the schema didn't come back as JSON"
    body = resp.body["components"]["schemas"]["ReviewResolve"]["properties"]
    assert set(body) == RESOLVE_BODY, f"the staging resolve body lists {sorted(body)}"
    ops = {op["operationId"]: op for item in resp.body["paths"].values() for op in item.values()}
    answers = {name: set(ops[name]["responses"]) for name in DECLARED_ANSWERS}
    assert answers == DECLARED_ANSWERS
    assert "malformed or unknown id" in ops["review_resolve"]["description"]


def test_api_schema_names_the_settable_kind_enum(fetch: Fetch, api_token: str) -> None:
    # The Swift client takes its type names from the schema, so no generic KindEnum (#262).
    resp = fetch("/api/v1/schema", headers={"Authorization": f"Bearer {api_token}"})
    assert resp.status == 200, f"/api/v1/schema got {resp.status}"
    assert isinstance(resp.body, dict), "the schema didn't come back as JSON"
    schemas = resp.body["components"]["schemas"]
    assert "KindEnum" not in schemas, "the staging schema still has KindEnum"
    assert "SettableFlowKindEnum" in schemas, "the staging schema lacks SettableFlowKindEnum"
    assert "transfer" not in schemas["SettableFlowKindEnum"]["enum"]
    kind = schemas["ReviewResolve"]["properties"]["kind"]
    assert "#/components/schemas/SettableFlowKindEnum" in str(kind), kind
