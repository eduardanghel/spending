"""Thin views: validate the query, call a selector, serialise."""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from ledger import selectors
from ledger.api.serializers import (
    TransactionEdit,
    TransactionFilter,
    TransactionSerializer,
    TripEdit,
    TripSerializer,
)
from ledger.models import Transaction, Trip
from ledger.services import review
from ledger.services.trips import rename_trip
from spending.api import KeysetPagination, validation_error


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
            "Filter by category, account or trip. A trip also lists refunds of its "
            "purchases that aren't on a trip themselves, since they net its spend. "
            "`q` searches the merchant and the "
            "description, though the description itself is never sent. Each row has the "
            "amount in its account's currency, in the reporting currency, and as "
            "originally charged. A malformed `cursor` answers 404 and a bad `limit` or filter "
            "answers 400; either way, start the list again without a cursor."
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


class TripView(APIView):
    @extend_schema(
        request=TripEdit,
        responses=TripSerializer,
        operation_id="edit_trip",
        summary="Rename a trip",
        description="Renames a trip. The new name survives later syncs.",
    )
    def patch(self, request: Request, pk: int) -> Response:
        body = TripEdit(data=request.data)
        body.is_valid(raise_exception=True)
        get_object_or_404(Trip, id=pk)
        try:
            rename_trip(pk, body.validated_data["name"])
        except DjangoValidationError as exc:
            raise validation_error(exc) from None
        line = next(t for t in selectors.trips() if t.id == pk)
        return Response(TripSerializer(line).data)


class TransactionView(APIView):
    @extend_schema(
        request=TransactionEdit,
        responses={200: TransactionSerializer, 409: None},
        operation_id="edit_transaction",
        summary="Edit a transaction",
        description=(
            "Recategorise, put on or take off a trip, or mark as a transfer or not. Only the "
            "fields sent are applied. With `apply_to_similar`, a new category also becomes a "
            "rule for similar rows. Answers 409 when the row changed under you."
        ),
    )
    def patch(self, request: Request, pk: int) -> Response:
        edit = TransactionEdit(data=request.data)
        edit.is_valid(raise_exception=True)
        v = edit.validated_data
        get_object_or_404(Transaction, id=pk)
        try:
            with transaction.atomic():
                if "category" in v:
                    review.set_category(
                        pk,
                        v["category"],
                        apply_to_similar=v.get("apply_to_similar", False),
                        require_pending=False,
                    )
                if "trip" in v:
                    review.set_trip(pk, v["trip"])
                if "pair_with" in v:
                    review.pair_with(pk, v["pair_with"], require_pending=False)
                elif "kind" in v:
                    review.set_kind(pk, v["kind"], require_pending=False)
        except DjangoValidationError as exc:
            raise validation_error(exc) from None
        except review.ReviewStale:
            return Response(
                {"detail": "This transaction changed or is gone."}, status=status.HTTP_409_CONFLICT
            )
        row = selectors.transactions(category=None, account=None, trip=None, q="").get(id=pk)
        return Response(TransactionSerializer(row).data)
