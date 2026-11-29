"""Build the model categoriser's request and check its reply. Pure Python: no Django imports.

The request carries only merchant, amount, currency, country and MCC, keyed by an opaque
ref, never a row id (spec S4.3). The reply is untrusted: a broken body raises
`CategoriserError`, and each answer that doesn't fit what was offered is dropped.
"""

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from ledger.domain.rules import fold
from spending.errors import SafeError

_CONFIDENCE_STEP = Decimal("0.001")
_ZERO, _ONE = Decimal(0), Decimal(1)

SYSTEM_INSTRUCTION = (
    "You categorise personal bank transactions. Each item has a ref, the merchant, a signed "
    "amount in minor units (negative is money out), an ISO 4217 currency, a country and a "
    "card merchant category code (MCC); country and MCC may be blank. For every item, answer "
    "with its ref, the id of exactly one of the offered categories, and your confidence from "
    "0 to 1 that the category is right. Use only the offered category ids."
)


class CategoriserError(SafeError):
    """The categoriser call failed. The message is the code only, never the response body."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class CategoryQuery:
    ref: str  # "q0", "q1"... per batch, never a row id
    merchant: str
    amount: int  # signed minor units
    currency: str
    country: str  # "" when blank
    mcc: str  # "" when blank


@dataclass(frozen=True, slots=True)
class CategoryOption:
    id: int
    label: str  # "Groceries / Supermarket"


@dataclass(frozen=True, slots=True)
class CategoryAnswer:
    ref: str
    category_id: int
    confidence: Decimal  # clamped to [0, 1], quantised to 0.001


@dataclass(frozen=True, slots=True)
class QueryRow:
    id: int
    merchant: str
    amount: int
    currency: str
    country: str
    mcc: str


def group_queries(rows: Sequence[QueryRow]) -> tuple[list[CategoryQuery], dict[str, list[int]]]:
    """One query per identical (folded merchant, amount, currency, country, MCC), first seen first.

    Returns the queries and each ref's row ids. Rows with a blank merchant are left out.
    """
    queries: list[CategoryQuery] = []
    ref_rows: dict[str, list[int]] = {}
    refs: dict[tuple[str, int, str, str, str], str] = {}
    for row in rows:
        merchant = row.merchant.strip()
        if not merchant:
            continue
        key = (fold(merchant), row.amount, row.currency, row.country, row.mcc)
        ref = refs.get(key)
        if ref is None:
            ref = refs[key] = f"q{len(queries)}"
            queries.append(
                CategoryQuery(ref, merchant, row.amount, row.currency, row.country, row.mcc)
            )
            ref_rows[ref] = []
        ref_rows[ref].append(row.id)
    return queries, ref_rows


def build_request(
    items: Sequence[CategoryQuery], options: Sequence[CategoryOption]
) -> dict[str, object]:
    """A Vertex AI generateContent body asking for one offered category per item."""
    payload = {
        "categories": [{"id": o.id, "label": o.label} for o in options],
        "items": [
            {
                "ref": q.ref,
                "merchant": q.merchant,
                "amount": q.amount,
                "currency": q.currency,
                "country": q.country,
                "mcc": q.mcc,
            }
            for q in items
        ],
    }
    schema = {
        "type": "object",
        "properties": {
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ref": {"type": "string"},
                        "category_id": {"type": "integer", "enum": [o.id for o in options]},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["ref", "category_id", "confidence"],
                },
            }
        },
        "required": ["results"],
    }
    return {
        "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "contents": [
            {"role": "user", "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}
        ],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseJsonSchema": schema,
            "thinkingConfig": {"thinkingLevel": "MINIMAL"},
        },
    }


def parse_response(
    body: Mapping[str, object], refs: Collection[str], option_ids: Collection[int]
) -> list[CategoryAnswer]:
    """The valid answers in a generateContent reply.

    Raises `CategoriserError("bad_response")` when the reply as a whole is unusable. An
    answer for an unknown ref or an id that wasn't offered, a repeated ref, or a confidence
    that isn't a number is dropped; callers count those as offered refs with no answer.
    """
    data = _load(_reply_text(body))
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise CategoriserError("bad_response")
    answers: list[CategoryAnswer] = []
    seen: set[str] = set()
    for entry in data["results"]:
        if not isinstance(entry, dict):
            continue
        ref, category_id = entry.get("ref"), entry.get("category_id")
        if not isinstance(ref, str) or ref not in refs or ref in seen:
            continue
        if type(category_id) is not int or category_id not in option_ids:
            continue
        confidence = _confidence(entry.get("confidence"))
        if confidence is None:
            continue
        # A ref is taken only once it has a usable answer, so a broken first entry doesn't
        # throw away a good one for the same ref; between two good ones the first wins.
        seen.add(ref)
        answers.append(CategoryAnswer(ref, category_id, confidence))
    return answers


def _reply_text(body: Mapping[str, object]) -> str:
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise CategoriserError("bad_response")
    candidate = candidates[0]
    if candidate.get("finishReason") != "STOP":
        raise CategoriserError("bad_response")
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        raise CategoriserError("bad_response")
    texts = [
        p["text"]
        for p in parts
        if isinstance(p, dict) and p.get("thought") is not True and isinstance(p.get("text"), str)
    ]
    if not texts:
        raise CategoriserError("bad_response")
    return "".join(texts)


def _load(text: str) -> object:
    try:
        # Floats and the NaN/Infinity constants become Decimal, so no float is ever made.
        return json.loads(text, parse_float=Decimal, parse_int=int, parse_constant=Decimal)
    except (ValueError, RecursionError):  # deep nesting overflows the decoder's stack
        raise CategoriserError("bad_response") from None


def _confidence(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | Decimal | str):
        return None
    try:
        confidence = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not confidence.is_finite():
        return None
    return min(max(confidence, _ZERO), _ONE).quantize(_CONFIDENCE_STEP)
