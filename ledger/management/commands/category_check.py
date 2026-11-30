from typing import Any

from django.core.management.base import BaseCommand, CommandError

from ledger.services.categories import check_category_tree


class Command(BaseCommand):
    help = (
        "Report categories that break the tree rules spend totals rely on: third-level "
        "categories, and children whose is_spend differs from their parent's. Prints counts "
        "only, changes nothing, and exits non-zero if it finds any."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        found = check_category_tree()
        self.stdout.write(
            f"third_level={found.third_level} is_spend_mismatch={found.is_spend_mismatch}"
        )
        if found.any:
            raise CommandError(
                f"{found.third_level} third-level, {found.is_spend_mismatch} is_spend mismatch; "
                "fix them in the admin"
            )
