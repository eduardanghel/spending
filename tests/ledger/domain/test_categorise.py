import json
from decimal import Decimal
from typing import Any

import pytest

from ledger.domain.categorise import (
    CategoriserError,
    CategoryAnswer,
    CategoryOption,
    CategoryQuery,
    QueryRow,
    build_request,
    group_queries,
    parse_response,
)
from spending.errors import SafeError

OPTIONS = [
    CategoryOption(id=17, label="Groceries / Supermarket"),
    CategoryOption(22, "Transport / Rail"),
]


def query(ref: str = "q0", merchant: str = "Fresh Grocer", amount: int = -1234) -> CategoryQuery:
    return CategoryQuery(
        ref=ref, merchant=merchant, amount=amount, currency="GBP", country="GB", mcc="5411"
    )


def row(id: int, merchant: str = "Fresh Grocer", amount: int = -1234, **kw: str) -> QueryRow:
    base: dict[str, object] = {
        "id": id,
        "merchant": merchant,
        "amount": amount,
        "currency": "GBP",
        "country": "GB",
        "mcc": "5411",
    }
    base.update(kw)
    return QueryRow(**base)  # type: ignore[arg-type]


def body_with(text: str, finish: str = "STOP") -> dict[str, object]:
    return {
        "candidates": [
            {"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": finish}
        ]
    }


def results(*entries: object) -> dict[str, object]:
    return body_with(json.dumps({"results": list(entries)}))


def user_payload(request: dict[str, object]) -> dict[str, object]:
    contents = request["contents"]
    assert isinstance(contents, list) and len(contents) == 1
    assert contents[0]["role"] == "user"
    parts = contents[0]["parts"]
    assert len(parts) == 1
    payload = json.loads(parts[0]["text"])
    assert isinstance(payload, dict)
    return payload


def test_request_contains_only_allowed_fields() -> None:
    ledger_row: dict[str, Any] = {
        "id": 98765,
        "merchant": "Fresh Grocer",
        "amount": -1234,
        "currency": "GBP",
        "country": "GB",
        "mcc": "5411",
        "iban": "GB00TEST00000000000001",
        "description": "CARD PAYMENT SYNTHETIC-DESC-7781",
        "account_name": "Synthetic Current Account",
        "account_id": 55501,
        "booked_at": "2026-11-02",
    }
    rows = [
        QueryRow(
            **{k: ledger_row[k] for k in ("id", "merchant", "amount", "currency", "country", "mcc")}
        )
    ]
    queries, _ = group_queries(rows)
    request = build_request(queries, OPTIONS)
    serialised = json.dumps(request)

    for key in ("iban", "description", "account_name", "account_id", "booked_at", "id"):
        assert str(ledger_row[key]) not in serialised, key
    items = user_payload(request)["items"]
    assert isinstance(items, list) and len(items) == 1
    assert set(items[0]) == {"ref", "merchant", "amount", "currency", "country", "mcc"}
    assert items[0] == {
        "ref": "q0",
        "merchant": "Fresh Grocer",
        "amount": -1234,
        "currency": "GBP",
        "country": "GB",
        "mcc": "5411",
    }


def test_request_offers_categories_and_instructs() -> None:
    request = build_request([query()], OPTIONS)
    assert user_payload(request)["categories"] == [
        {"id": 17, "label": "Groceries / Supermarket"},
        {"id": 22, "label": "Transport / Rail"},
    ]
    system = request["systemInstruction"]
    assert isinstance(system, dict)
    text = system["parts"][0]["text"]
    assert "confidence" in text and "categor" in text


def test_request_schema_enumerates_offered_ids() -> None:
    request = build_request([query()], OPTIONS)
    config = request["generationConfig"]
    assert isinstance(config, dict)
    assert config["temperature"] == 0
    assert config["responseMimeType"] == "application/json"
    assert config["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}
    schema = config["responseJsonSchema"]
    entry = schema["properties"]["results"]["items"]
    assert entry["properties"]["category_id"] == {"type": "integer", "enum": [17, 22]}
    assert entry["properties"]["ref"]["type"] == "string"
    assert entry["properties"]["confidence"]["type"] == "number"
    assert set(entry["required"]) == {"ref", "category_id", "confidence"}


def test_request_holds_no_floats() -> None:
    def walk(value: object) -> None:
        assert not isinstance(value, float), value
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    walk(build_request([query()], OPTIONS))


def test_group_queries_merges_identical_rows() -> None:
    rows = [
        row(1, "Fresh Grocer"),
        row(2, "  FRESH   grocer "),
        row(3, "Fresh Grocer", amount=-999),
        row(4, "Rail Co", amount=-500, mcc="4111"),
        row(5, "Fresh Grocer", currency="EUR"),
        row(6, "Fresh Grocer", country="FR"),
        row(7, "Fresh Grocer", mcc=""),
        row(8, "   "),
        row(9, ""),
        row(10, "fresh grocer"),
    ]
    queries, ref_rows = group_queries(rows)

    assert [q.ref for q in queries] == ["q0", "q1", "q2", "q3", "q4", "q5"]
    assert queries[0] == query("q0", "Fresh Grocer", -1234)
    assert queries[1].amount == -999
    assert queries[2].merchant == "Rail Co" and queries[2].mcc == "4111"
    assert queries[3].currency == "EUR"
    assert queries[4].country == "FR"
    assert queries[5].mcc == ""
    assert ref_rows == {"q0": [1, 2, 10], "q1": [3], "q2": [4], "q3": [5], "q4": [6], "q5": [7]}


def test_group_queries_strips_first_merchant_and_skips_blank() -> None:
    queries, ref_rows = group_queries([row(1, "  "), row(2, "  Rail Co  ")])
    assert [q.merchant for q in queries] == ["Rail Co"]
    assert ref_rows == {"q0": [2]}
    assert group_queries([]) == ([], {})


def test_parse_response_takes_text_part_after_thought() -> None:
    text = json.dumps({"results": [{"ref": "q0", "category_id": 17, "confidence": 0.98}]})
    body = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": "x"},
                        {"text": text, "thoughtSignature": "c2ln"},
                    ],
                },
                "finishReason": "STOP",
            }
        ]
    }
    assert parse_response(body, {"q0"}, {17, 22}) == [CategoryAnswer("q0", 17, Decimal("0.980"))]


def test_parse_response_adversarial() -> None:
    body = results(
        {"ref": "q0", "category_id": 17, "confidence": "0.9"},
        {"ref": "q0", "category_id": 22, "confidence": 1},
        {"ref": "q99", "category_id": 17, "confidence": 1},
        {"ref": "q1", "category_id": 99, "confidence": 1},
        {"ref": "q2", "category_id": 22, "confidence": 1.7},
        {"ref": "q3", "category_id": 17, "confidence": -0.2},
        {"ref": "q4", "category_id": True, "confidence": 1},
        {"ref": "q5", "category_id": 17, "confidence": True},
        {"ref": "q6", "category_id": 17, "confidence": "high"},
        {"ref": "q7", "category_id": 17.0, "confidence": 1},
        {"ref": "q8", "category_id": 17},
        "not an object",
        {"ref": 10, "category_id": 17, "confidence": 1},
        {"ref": "q10", "category_id": "17", "confidence": 1},
        {"ref": "q11", "category_id": 17, "confidence": "NaN"},
        {"ref": "q12", "category_id": 22, "confidence": 0.12345},
    )
    refs = {f"q{i}" for i in range(13)}
    answers = parse_response(body, refs, {17, 22})
    assert answers == [
        CategoryAnswer("q0", 17, Decimal("0.9")),
        CategoryAnswer("q2", 22, Decimal("1")),
        CategoryAnswer("q3", 17, Decimal("0")),
        CategoryAnswer("q12", 22, Decimal("0.123")),
    ]


def test_parse_response_duplicate_refs_keep_first_valid() -> None:
    body = results(
        {"ref": "q0", "category_id": 99, "confidence": 1},
        {"ref": "q0", "category_id": 17, "confidence": "0.7"},
        {"ref": "q1", "category_id": 17, "confidence": "0.6"},
        {"ref": "q1", "category_id": 22, "confidence": 1},
    )
    assert parse_response(body, {"q0", "q1"}, {17, 22}) == [
        CategoryAnswer("q0", 17, Decimal("0.7")),
        CategoryAnswer("q1", 17, Decimal("0.6")),
    ]


def test_parse_response_deep_nesting_is_bad_response() -> None:
    text = '{"results": ' + "[" * 100_000 + "]" * 100_000 + "}"
    with pytest.raises(CategoriserError) as info:
        parse_response(body_with(text), {"q0"}, {17})
    assert info.value.code == "bad_response"


def test_parse_response_rejects_infinite_confidence() -> None:
    text = '{"results": [{"ref": "q0", "category_id": 17, "confidence": Infinity}]}'
    assert parse_response(body_with(text), {"q0"}, {17}) == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"candidates": []},
        {"candidates": "nope"},
        {"candidates": [{}]},
        {"candidates": [{"content": {"parts": []}, "finishReason": "STOP"}]},
        {
            "candidates": [
                {"content": {"parts": [{"thought": True, "text": "{}"}]}, "finishReason": "STOP"}
            ]
        },
        {
            "candidates": [
                {"content": {"parts": [{"thoughtSignature": "c2ln"}]}, "finishReason": "STOP"}
            ]
        },
        body_with("not json at all"),
        body_with(
            '{"results": [{"ref": "q0", "category_id": 17, "confidence": 1}]}', finish="SAFETY"
        ),
        body_with(
            '{"results": [{"ref": "q0", "category_id": 17, "confidence": 1}', finish="MAX_TOKENS"
        ),
        {"candidates": [{"content": {"parts": [{"text": '{"results": []}'}]}}]},
        body_with("[]"),
        body_with('{"answers": []}'),
        body_with('{"results": {"ref": "q0"}}'),
        body_with('"results"'),
    ],
)
def test_parse_response_bad_body_raises(body: dict[str, object]) -> None:
    with pytest.raises(CategoriserError) as info:
        parse_response(body, {"q0"}, {17})
    assert info.value.code == "bad_response"
    assert str(info.value) == "bad_response"


def test_categoriser_error_is_safe() -> None:
    err = CategoriserError("http_503")
    assert isinstance(err, SafeError)
    assert err.code == "http_503" and str(err) == "http_503"


def test_parse_response_joins_split_text_parts() -> None:
    body = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": '{"results": [{"ref": "q0", '},
                        {"text": '"category_id": 17, "confidence": 1}]}'},
                    ]
                },
                "finishReason": "STOP",
            }
        ]
    }
    assert parse_response(body, {"q0"}, {17}) == [CategoryAnswer("q0", 17, Decimal("1"))]


def test_no_float_reaches_answers() -> None:
    body = results(
        {"ref": "q0", "category_id": 17, "confidence": 0.85},
        {"ref": "q1", "category_id": 17, "confidence": 1},
        {"ref": "q2", "category_id": 17, "confidence": "0.5"},
    )
    answers = parse_response(body, {"q0", "q1", "q2"}, {17})
    assert len(answers) == 3
    for answer in answers:
        assert type(answer.confidence) is Decimal
        assert type(answer.category_id) is int
    assert answers[0].confidence == Decimal("0.85")
