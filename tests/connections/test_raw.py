import hashlib
import json

from connections.domain.raw import content_hash, row_count


def test_content_hash_is_sha256_of_canonical_json() -> None:
    payload = {"b": [1, "2.50"], "a": {"y": 1, "x": None}}
    expected = hashlib.sha256(b'{"a":{"x":null,"y":1},"b":[1,"2.50"]}').hexdigest()
    assert content_hash(payload) == expected


def test_content_hash_ignores_key_order() -> None:
    assert content_hash({"a": 1, "b": 2}) == content_hash({"b": 2, "a": 1})


def test_content_hash_ignores_cache_age_and_its_own_field() -> None:
    base = {"pages": [[{"id": "t1"}]]}
    noisy = {**base, "cache": ["hit"], "age": [12], "content_hash": "stale"}
    assert content_hash(noisy) == content_hash(base)


def test_content_hash_only_strips_top_level_keys() -> None:
    assert content_hash({"pages": [{"age": 1}]}) != content_hash({"pages": [{}]})


def test_content_hash_changes_when_any_value_changes() -> None:
    assert content_hash({"amount": "10.00"}) != content_hash({"amount": "10.01"})


def test_content_hash_handles_non_ascii_stably() -> None:
    payload = {"name": "Café"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert content_hash(payload) == hashlib.sha256(canonical.encode()).hexdigest()


def test_row_count_sums_pages() -> None:
    assert row_count({"pages": [[{}, {}], [], [{}]]}) == 3


def test_row_count_without_pages_is_zero() -> None:
    assert row_count({}) == 0
    assert row_count({"pages": []}) == 0
