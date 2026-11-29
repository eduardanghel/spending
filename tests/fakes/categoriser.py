"""An in-memory Categoriser for tests of the categorise stage."""

from collections.abc import Mapping, Sequence
from decimal import Decimal

from ledger.domain.categorise import (
    CategoriserError,
    CategoryAnswer,
    CategoryOption,
    CategoryQuery,
)


class FakeCategoriser:
    """Answers from `answers`, keyed by the query's merchant exactly as given.

    A merchant not in `answers` gets no answer. With `fail` set, every call raises
    `CategoriserError(fail)`. `calls` records each batch, failed ones included.
    """

    def __init__(self, answers: Mapping[str, tuple[int, Decimal]], fail: str | None = None) -> None:
        self.answers = dict(answers)
        self.fail = fail
        self.calls: list[list[CategoryQuery]] = []

    def categorise(
        self, items: Sequence[CategoryQuery], options: Sequence[CategoryOption]
    ) -> list[CategoryAnswer]:
        self.calls.append(list(items))
        if self.fail is not None:
            raise CategoriserError(self.fail)
        return [
            CategoryAnswer(q.ref, *self.answers[q.merchant])
            for q in items
            if q.merchant in self.answers
        ]
