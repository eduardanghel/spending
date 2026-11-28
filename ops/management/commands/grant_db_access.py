import logging
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from psycopg import sql

logger = logging.getLogger(__name__)

# Default privileges only cover tables created by the role running this command, which is
# why deploy_migrate runs it as the same identity that migrates.
# {r} is the API's IAM role. It gets data access only: no DDL, no TRUNCATE.
STATEMENTS = [
    "GRANT USAGE ON SCHEMA public TO {r}",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {r}",
    "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {r}",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA public"
    " GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {r}",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {r}",
]


class Command(BaseCommand):
    help = "Give the API's database role DML on the public schema, and nothing more."

    def handle(self, *args: Any, **options: Any) -> None:
        role: str = settings.DB_APP_ROLE
        if not role:
            logger.info("DB_APP_ROLE unset; skipping grants")
            return
        ident = sql.Identifier(role)
        with transaction.atomic(), connection.cursor() as cur:
            for statement in STATEMENTS:
                # Identifier quoting matters: IAM role names contain "@", "-" and ".".
                rendered = sql.SQL(statement).format(r=ident).as_string(connection.connection)
                cur.execute(rendered)
        logger.info("Granted DML on public to role %s", role)
