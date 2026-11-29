"""Thin views: parse the query, call a selector, serialise."""

import datetime as dt
import re

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.exceptions import ParseError, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param
from rest_framework.views import APIView

from insights import selectors
from insights.api.serializers import (
    BudgetsSerializer,
    DebtSerializer,
    NetWorthSerializer,
    ReviewItemSerializer,
    ReviewPageSerializer,
    ReviewResolveSerializer,
    SpendingSerializer,
    SubscriptionSerializer,
    SummarySerializer,
    WidgetSerializer,
)
from insights.services.review import resolve
from ledger import selectors as ledger_selectors
from ledger.services.review import ReviewStale
from spending.api import KeysetPagination, validation_error

_MONTH = re.compile(r"(\d{4})-(\d{2})")


def parse_month(raw: str) -> dt.date:
    """Strict YYYY-MM to the first of that month."""
    match = _MONTH.fullmatch(raw)
    if match is None or not 1 <= int(match[2]) <= 12 or not 1900 <= int(match[1]) <= 2999:
        raise ParseError("month must look like 2026-11.")
    return dt.date(int(match[1]), int(match[2]), 1)


class SummaryView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("month", str, description="YYYY-MM. Defaults to the current month.")
        ],
        responses=SummarySerializer,
        operation_id="summary",
        summary="The month at a glance",
        description=(
            "Spend, income, money saved or invested, budget progress, top categories and "
            "spend to the same day last month, in the reporting currency. A budget limit "
            "keeps its own currency, and one in another currency is marked "
            "`currency_mismatch`. The counts say how many rows were left out (unconverted "
            "or pending) or need review."
        ),
    )
    def get(self, request: Request) -> Response:
        today = timezone.localdate()
        raw = request.query_params.get("month")
        month = parse_month(raw) if raw is not None else today.replace(day=1)
        return Response(SummarySerializer(selectors.summary_report(month, today=today)).data)


class WidgetView(APIView):
    @extend_schema(
        responses=WidgetSerializer,
        operation_id="widget",
        summary="Widget payload",
        description=(
            "A tiny payload for the home-screen widget: this month's spend so far, its "
            "share of the budget, and the top three categories."
        ),
    )
    def get(self, request: Request) -> Response:
        return Response(WidgetSerializer(selectors.widget(timezone.localdate())).data)


class BudgetsView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("month", str, description="YYYY-MM. Defaults to the current month.")
        ],
        responses=BudgetsSerializer,
        operation_id="budgets",
        summary="Budgets for a month",
        description=(
            "Each category's limit and what has been spent against it. Categories with "
            "spend but no limit come back as `unbudgeted`."
        ),
    )
    def get(self, request: Request) -> Response:
        today = timezone.localdate()
        raw = request.query_params.get("month")
        month = parse_month(raw) if raw is not None else today.replace(day=1)
        return Response(BudgetsSerializer(selectors.budget_report(month, today=today)).data)


class ReviewView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("limit", int, description="Items per page, 1 to 100. Default 50."),
            OpenApiParameter("cursor", str, description="From `next` on the previous page."),
        ],
        responses=ReviewPageSerializer,
        operation_id="review",
        summary="Review inbox",
        description=(
            "Things to confirm or correct: transactions flagged for review "
            "(`kind` says why), new subscriptions and subscription price rises. `count` is "
            "the whole inbox, for the badge."
        ),
    )
    def get(self, request: Request) -> Response:
        limit = KeysetPagination().get_limit(request)
        before = request.query_params.get("cursor")
        if before is not None:
            try:
                selectors.validate_cursor(before)
            except ValueError:
                raise ValidationError({"cursor": "Invalid cursor."}) from None
        page, next_cursor = selectors.review_page(limit=limit, before=before)
        next_url = None
        if next_cursor is not None:
            next_url = replace_query_param(request.build_absolute_uri(), "cursor", next_cursor)
        return Response(
            {
                "count": selectors.review_count(),
                "next": next_url,
                "results": ReviewItemSerializer(page, many=True).data,
            }
        )


class NetWorthView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("range", str, enum=list(selectors.RANGES), description="Default 1m.")
        ],
        responses=NetWorthSerializer,
        operation_id="net_worth",
        summary="Net worth over time",
        description=(
            "A series ending today, daily up to a year and weekly (Sundays plus today) "
            "beyond, plus the latest breakdown by account type and by country, in the "
            "reporting currency."
        ),
    )
    def get(self, request: Request) -> Response:
        range_key = request.query_params.get("range", "1m")
        if range_key not in selectors.RANGES:
            raise ValidationError({"range": f"Must be one of {', '.join(selectors.RANGES)}."})
        report = selectors.net_worth_report(range_key, timezone.localdate())
        return Response(NetWorthSerializer(report).data)


class DebtsView(APIView):
    @extend_schema(
        responses=DebtSerializer(many=True),
        operation_id="debts",
        summary="Debts",
        description=(
            "Each active card or loan with a balance: what is owed, its terms and promo end "
            "date, and a payoff "
            "projection. `promo_warning` is set when a promo rate ends within 60 days."
        ),
    )
    def get(self, request: Request) -> Response:
        return Response(DebtSerializer(selectors.debts(timezone.localdate()), many=True).data)


class SubscriptionsView(APIView):
    @extend_schema(
        responses=SubscriptionSerializer(many=True),
        operation_id="subscriptions",
        summary="Subscriptions",
        description=(
            "Detected recurring payments with their typical amount, interval, status and "
            "monthly equivalent."
        ),
    )
    def get(self, request: Request) -> Response:
        return Response(SubscriptionSerializer(selectors.subscriptions_list(), many=True).data)


class SpendingView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("month", str, description="YYYY-MM. Defaults to the current month."),
            OpenApiParameter(
                "by",
                str,
                enum=list(ledger_selectors.BREAKDOWNS),
                description="What to group spend by. Defaults to merchant.",
            ),
        ],
        responses=SpendingSerializer,
        operation_id="spending",
        summary="Spend by merchant or country",
        description=(
            "The month's spend grouped by merchant or by country, largest first. The groups "
            "add up to `total`."
        ),
    )
    def get(self, request: Request) -> Response:
        today = timezone.localdate()
        raw = request.query_params.get("month")
        month = parse_month(raw) if raw is not None else today.replace(day=1)
        by = request.query_params.get("by", "merchant")
        if by not in ledger_selectors.BREAKDOWNS:
            raise ParseError(f"by must be one of: {', '.join(ledger_selectors.BREAKDOWNS)}.")
        report = ledger_selectors.spend_breakdown(month, by=by, today=today)
        return Response(SpendingSerializer(report).data)


class ReviewResolveView(APIView):
    @extend_schema(
        request=ReviewResolveSerializer,
        responses={204: None, 409: None},
        operation_id="review_resolve",
        summary="Resolve an inbox item",
        description=(
            "Confirms or corrects one item from `GET /review`: set its category (optionally "
            "for similar rows too), pair a transfer with its other leg, or say what kind it "
            "is. Answers 409 when the item was already resolved."
        ),
    )
    def post(self, request: Request, item_id: str) -> Response:
        body = ReviewResolveSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        params = {k: v for k, v in dict(body.initial_data).items() if k != "action"}
        if "item_id" in params:
            # The id is in the URL. A body key of the same name would clash with the call.
            raise ValidationError({"item_id": "Not taken by this action."})
        try:
            resolve(item_id, body.validated_data["action"], **params)
        except DjangoValidationError as exc:
            raise validation_error(exc) from None
        except ReviewStale:
            return Response(
                {"detail": "This item is no longer waiting for review."},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)
