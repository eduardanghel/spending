"""Thin views: validate the query, call a selector, serialise."""

from drf_spectacular.utils import extend_schema
from rest_framework.generics import ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from ledger import selectors
from ledger.api.serializers import TransactionFilter, TransactionSerializer, TripSerializer
from ledger.models import Transaction
from spending.api import KeysetPagination


class TransactionsView(ListAPIView[Transaction]):
    serializer_class = TransactionSerializer
    pagination_class = KeysetPagination

    def get_queryset(self):  # type: ignore[no-untyped-def]
        request: Request = self.request
        params = TransactionFilter(data=request.query_params)
        params.is_valid(raise_exception=True)
        v = params.validated_data
        return selectors.transactions(
            category=v.get("category"),
            account=v.get("account"),
            trip=v.get("trip"),
            q=v.get("q", ""),
        )

    @extend_schema(
        parameters=[TransactionFilter],
        operation_id="transactions",
        summary="List transactions",
        description=(
            "Newest first, 50 a page by default (`limit` up to 100), paged with `cursor`. "
            "Filter by category, account or trip. `q` searches the merchant and the "
            "description, though the description itself is never sent. Each row has the "
            "amount in its account's currency, in the reporting currency, and as "
            "originally charged."
        ),
    )
    def get(self, request: Request, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        return super().get(request, *args, **kwargs)


class TripsView(APIView):
    @extend_schema(
        responses=TripSerializer(many=True),
        operation_id="trips",
        summary="List trips",
        description="Every trip, newest first, with its spend in the reporting currency.",
    )
    def get(self, request: Request) -> Response:
        return Response(TripSerializer(selectors.trips(), many=True).data)
