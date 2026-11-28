from django.db.backends.base.base import BaseDatabaseWrapper

EXPECTED_CONSTRAINTS = {
    "txn_gbp_amount_matches",
    "txn_fx_source_none_is_gbp",
    "txn_converted_has_rate",
    "txn_gbp_sign_matches",
    "txn_country_iso3166",
    "balancesnapshot_gbp_amount_matches",
    "institution_country_iso3166",
}


def test_new_constraints_exist_on_staging(db_connection: BaseDatabaseWrapper) -> None:
    with db_connection.cursor() as cursor:
        cursor.execute("SELECT conname FROM pg_constraint")
        present = {row[0] for row in cursor.fetchall()}
    missing = sorted(EXPECTED_CONSTRAINTS - present)
    assert not missing, f"constraints missing from the database: {missing}"
