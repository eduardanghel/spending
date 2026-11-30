"""Thin views: parse the query, call a selector, serialise."""

import datetime as dt
import re

from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, ParseError, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param
from rest_framework.views import APIView

from insights import selectors
from insights.api.serializers import (
    BudgetsEdit,
    BudgetsSerializer,
    DebtSerializer,
    NetWorthSerializer,
    ReviewItemSerializer,
    ReviewPageSerializer,
    ReviewResolveSerializer,
    SpendingSerializer,
    SubscriptionEdit,
    SubscriptionSerializer,
    SummarySerializer,
    ValuationCreate,
    ValuationSerializer,
    WidgetSerializer,
)
from insights.services import subscriptions as subscription_service
from insights.services.budgets import set_budgets
from insights.services.review import resolve
from insights.services.valuations import add_valuation
from ledger import selectors as ledger_selectors
from ledger.services.review import ReviewStale
from spending.api import KeysetPagination, validation_error

# What a refusal carries: a 400 maps each bad field (or "non_field_errors") to its
# messages, and a 404 or 409 has a single `detail`.
_Detail = inline_serializer("ErrorDetail", {"detail": serializers.CharField()})


def _bad_request(when: str) -> OpenApiResponse:
    return OpenApiResponse(OpenApiTypes.OBJECT, description=f"Bad request: {when}.")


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
            "Each category's limit and what has been spent against it. A top-level "
            "category with spend but no limit comes back as `unbudgeted`, holding only the "
            "spend that no budgeted child already shows."
        ),
    )
    def get(self, request: Request) -> Response:
        today = timezone.localdate()
        raw = request.query_params.get("month")
        month = parse_month(raw) if raw is not None else today.replace(day=1)
        return Response(BudgetsSerializer(selectors.budget_report(month, today=today)).data)

    @extend_schema(
        parameters=[
            OpenApiParameter("month", str, description="YYYY-MM. Defaults to the current month.")
        ],
        request=BudgetsEdit,
        responses={
            200: BudgetsSerializer,
            400: _bad_request("a malformed month, an unknown category or a negative limit"),
        },
        operation_id="set_budgets",
        summary="Set budget limits for a month",
        description=(
            "Sets each category's limit, in minor units of the reporting currency, or removes "
            "it with null. Categories not sent keep their limits, including any the month "
            "carried over from the month before. Answers like `GET /budgets`, or 400 for an "
            "unknown category or a negative limit, and then nothing is changed."
        ),
    )
    def put(self, request: Request) -> Response:
        today = timezone.localdate()
        raw = request.query_params.get("month")
        month = parse_month(raw) if raw is not None else today.replace(day=1)
        body = BudgetsEdit(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            set_budgets(month, body.validated_data["limits"])
        except DjangoValidationError as exc:
            raise validation_error(exc) from None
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
            "the whole inbox, for the badge. Each item's `amount_reporting` is null when it "
            "has no rate yet, and `unconverted` counts those across the whole inbox. A "
            "malformed `cursor` or `limit` answers 400; start the list again without a cursor."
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
        today = timezone.localdate()
        page, next_cursor = selectors.review_page(limit=limit, before=before, today=today)
        next_url = None
        if next_cursor is not None:
            next_url = replace_query_param(request.build_absolute_uri(), "cursor", next_cursor)
        return Response(
            {
                "count": selectors.review_count(),
                "unconverted": selectors.review_unconverted(today=today),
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
            "reporting currency. Only `range=all` can run past a year, and then its series "
            "starts on the first Sunday on or after the first snapshot."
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
            "projection. `promo_warning` is set when a promo rate ends within 60 days. Each "
            "amount also comes in the reporting currency at the current rate (null when "
            "there is no rate, which `unconverted` counts)."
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
            "monthly equivalent, each also in the reporting currency at the current rate "
            "(null when there is no rate, which `unconverted` counts)."
        ),
    )
    def get(self, request: Request) -> Response:
        return Response(SubscriptionSerializer(selectors.subscriptions_list(), many=True).data)


class SubscriptionView(APIView):
    @extend_schema(
        request=SubscriptionEdit,
        responses={
            200: SubscriptionSerializer,
            400: _bad_request("a status other than dismissed or active"),
            404: OpenApiResponse(_Detail, description="No subscription has this id."),
        },
        operation_id="edit_subscription",
        summary="Dismiss or restore a subscription",
        description="Dismisses a detected subscription, or makes a dismissed one active again.",
    )
    def patch(self, request: Request, pk: int) -> Response:
        body = SubscriptionEdit(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            subscription_service.set_status(pk, body.validated_data["status"])
        except ObjectDoesNotExist:
            raise NotFound from None
        except DjangoValidationError as exc:
            raise validation_error(exc) from None
        line = next(s for s in selectors.subscriptions_list() if s.id == pk)
        return Response(SubscriptionSerializer(line).data)


class ValuationsView(APIView):
    @extend_schema(
        request=ValuationCreate,
        responses={
            201: ValuationSerializer,
            400: _bad_request(
                "an unknown account, one with a feed, or a second valuation on the same day"
            ),
        },
        operation_id="create_valuation",
        summary="Enter a balance for a manual account",
        description=(
            "Records a balance, in the account's currency, for an account with no feed (the "
            "pension today), and adds it to net worth. Answers 400 for an unknown account, "
            "one with a feed, or a second valuation on the same day."
        ),
    )
    def post(self, request: Request) -> Response:
        body = ValuationCreate(data=request.data)
        body.is_valid(raise_exception=True)
        v = body.validated_data
        try:
            valuation = add_valuation(account_id=v["account"], as_of=v["as_of"], amount=v["amount"])
        except DjangoValidationError as exc:
            raise validation_error(exc) from None
        return Response(ValuationSerializer(valuation).data, status=status.HTTP_201_CREATED)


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
        responses={
            204: None,
            400: _bad_request(
                "a parameter the action needs is missing or bad, or the "
                "action doesn't take one that was sent"
            ),
            409: OpenApiResponse(
                _Detail,
                description="The item isn't waiting for this: a malformed or unknown id, an "
                "action that doesn't fit the item, or an item already resolved.",
            ),
        },
        operation_id="review_resolve",
        summary="Resolve an inbox item",
        description=(
            "Confirms or corrects one item from `GET /review`: set its category (optionally "
            "for similar rows too), pair a transfer with its other leg, or say what kind it "
            "is. The body's other keys depend on the action. Answers 400 for a missing or "
            "bad parameter, and 409 for a malformed or unknown id, an action that doesn't "
            "fit the item, or an item already resolved."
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
