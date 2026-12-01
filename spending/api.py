"""Glue shared by every app's API: how money looks on the wire and how lists page.
No domain logic lives here."""

import base64
import binascii
import datetime as dt
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q, QuerySet
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.pagination import BasePagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param
from rest_framework.views import APIView

from spending.money import MONEY_EXPONENT_MAX, minor_exponent

_INT64 = 2**63


def page_link(request: Request, cursor_param: str, cursor: str) -> str:
    """The absolute URL of the next page: this request's path and query with a new cursor.

    It starts with API_BASE_URL, so a Host the request named (with a port, say) never
    reaches it. Only local dev, with no base URL, takes the host from the request.
    """
    base = settings.API_BASE_URL
    url = base + request.get_full_path() if base else request.build_absolute_uri()
    return replace_query_param(url, cursor_param, cursor)


class Money(serializers.Serializer[Any]):
    """Money on the wire: integer minor units and an ISO 4217 currency, never a float."""

    amount = serializers.IntegerField(min_value=-_INT64, max_value=_INT64 - 1)
    currency = serializers.CharField(min_length=3, max_length=3)
    exponent = serializers.IntegerField(
        min_value=0,
        max_value=MONEY_EXPONENT_MAX,
        help_text="ISO 4217 decimal places of the currency: 31240 GBP is 312.40, 1500 JPY is 1500.",
    )


@extend_schema_field(Money(allow_null=True))
class MoneyField(serializers.Field[Any, Any, Any, Any]):
    """Read-only. Reads two attributes off the object and writes them, with the currency's
    exponent, as one Money value, or null when the amount is unknown. As the child of a
    DictField or ListField, pass `source=None`: the parent hands each value straight in."""

    def __init__(self, amount_attr: str, currency_attr: str, **kwargs: Any) -> None:
        self.amount_attr = amount_attr
        self.currency_attr = currency_attr
        kwargs.setdefault("source", "*")
        kwargs["read_only"] = True
        super().__init__(**kwargs)

    def to_representation(self, value: Any) -> dict[str, Any] | None:
        amount = getattr(value, self.amount_attr)
        if amount is None:
            return None
        # Not int(amount): that would quietly truncate a Decimal or a float.
        if type(amount) is not int:
            raise TypeError(
                f"{self.amount_attr} must be int minor units, not {type(amount).__name__}"
            )
        currency = getattr(value, self.currency_attr)
        return {"amount": amount, "currency": currency, "exponent": minor_exponent(currency)}


@extend_schema_field(
    {"type": "object", "additionalProperties": {"$ref": "#/components/schemas/Money"}}
)
class MoneyMapField(serializers.DictField):
    """Read-only. A mapping of names to Money, where every value is known. Each value must
    have `amount` and `currency` attributes."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs["child"] = MoneyField("amount", "currency", source=None)
        kwargs["read_only"] = True
        super().__init__(**kwargs)


class KeysetPagination(BasePagination):
    """Pages newest first by (booked_on, id), as the spec says. The cursor is the last row's
    pair, so rows that share a date never repeat or drop out between pages.

    The paginator owns the order, so the queryset must arrive without an `order_by`; one
    that has one is refused rather than silently reordered. A malformed cursor is a 404,
    while a bad `limit` or filter is a 400."""

    page_size = 50
    max_page_size = 100
    limit_query_param = "limit"
    cursor_query_param = "cursor"

    def __init__(self) -> None:
        self.next_cursor: str | None = None
        self.request: Request | None = None

    def get_limit(self, request: Request) -> int:
        raw = request.query_params.get(self.limit_query_param)
        if raw is None:
            return self.page_size
        try:
            limit = int(raw)
        except ValueError:
            raise ValidationError({self.limit_query_param: "Must be a whole number."}) from None
        if limit < 1:
            raise ValidationError({self.limit_query_param: "Must be at least 1."})
        return min(limit, self.max_page_size)

    @staticmethod
    def encode(booked_on: dt.date, pk: int) -> str:
        return base64.urlsafe_b64encode(f"{booked_on.isoformat()}|{pk}".encode()).decode()

    @staticmethod
    def decode(cursor: str) -> tuple[dt.date, int]:
        try:
            day, pk = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
            parsed = int(pk)
            if not 0 < parsed < _INT64:
                raise ValueError(pk)
            return dt.date.fromisoformat(day), parsed
        except (ValueError, UnicodeError, binascii.Error):
            raise NotFound("Invalid cursor.") from None

    def paginate_queryset(  # type: ignore[override]
        self, queryset: QuerySet[Any], request: Request, view: APIView | None = None
    ) -> list[Any]:
        if queryset.query.order_by:
            raise ValueError("KeysetPagination orders by (booked_on, id); pass it unordered.")
        self.request = request
        limit = self.get_limit(request)
        cursor = request.query_params.get(self.cursor_query_param)
        if cursor:
            day, pk = self.decode(cursor)
            queryset = queryset.filter(Q(booked_on__lt=day) | Q(booked_on=day, id__lt=pk))
        rows = list(queryset.order_by("-booked_on", "-id")[: limit + 1])
        page = rows[:limit]
        last = page[-1] if len(rows) > limit else None
        self.next_cursor = self.encode(last.booked_on, last.pk) if last else None
        return page

    def get_paginated_response(self, data: Any) -> Response:
        assert self.request is not None
        next_url = None
        if self.next_cursor is not None:
            next_url = page_link(self.request, self.cursor_query_param, self.next_cursor)
        return Response({"next": next_url, "previous": None, "results": data})

    def get_paginated_response_schema(self, schema: dict[str, Any]) -> dict[str, Any]:
        url = {"type": "string", "nullable": True, "format": "uri"}
        return {
            "type": "object",
            "required": ["results"],
            "properties": {"next": url, "previous": url, "results": schema},
        }

    def get_schema_operation_parameters(self, view: APIView) -> list[dict[str, Any]]:
        return [
            {
                "name": self.limit_query_param,
                "required": False,
                "in": "query",
                "description": f"Rows per page, at most {self.max_page_size}.",
                "schema": {"type": "integer", "minimum": 1, "maximum": self.max_page_size},
            },
            {
                "name": self.cursor_query_param,
                "required": False,
                "in": "query",
                "description": (
                    "Opaque cursor from the previous page's `next` link. A malformed one "
                    "answers 404."
                ),
                "schema": {"type": "string"},
            },
        ]


def validation_error(exc: DjangoValidationError) -> ValidationError:
    """A service's Django ValidationError as the 400 DRF sends."""
    if hasattr(exc, "error_dict"):
        return ValidationError(
            {k: [m for e in v for m in e.messages] for k, v in exc.error_dict.items()}
        )
    return ValidationError(exc.messages)
