from typing import Any

from django.core.management.base import BaseCommand, CommandError

from ledger.services.transfers import clear_pair_links


class Command(BaseCommand):
    help = (
        "Drop the auto refund links left on transfer pairs' legs by pairings made before "
        "#299, across all history, and give the rows they joined their kinds again. Hand "
        "links, and locked or unbooked legs, are left alone and counted as skipped. Prints "
        "counts only. Safe to run again: a second run finds nothing to clear."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        done = clear_pair_links()
        if done is None:
            raise CommandError("a sync holds the sync lock; nothing was changed, try again later")
        self.stdout.write(
            f"pairs={done.pairs} links_removed={done.links_removed} skipped={done.skipped}"
        )
        if not done.links_removed:
            self.stdout.write("nothing to clear")
