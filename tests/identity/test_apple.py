"""Apple identity-token checks, against a locally generated RSA key (no network)."""

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from identity.domain.apple import AppleClaims, SignInRefused, verify_identity_token

ISS = "https://appleid.apple.com"
AUD = "com.example.spending"
SUB = "001234.abcdef.5678"
NONCE = "a-nonce-from-the-app"
NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@dataclass
class _Key:
    key: Any


class FakeJwks:
    def __init__(self, key: Any = None, fail: bool = False) -> None:
        self._key = key if key is not None else _KEY.public_key()
        self._fail = fail

    def get_signing_key_from_jwt(self, token: str) -> _Key:
        if self._fail:
            raise jwt.PyJWKClientError("no such key")
        return _Key(self._key)


def _digest(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


def _token(key: Any = _KEY, **overrides: Any) -> str:
    claims: dict[str, Any] = {
        "iss": ISS,
        "aud": AUD,
        "sub": SUB,
        "iat": NOW - timedelta(minutes=1),
        "exp": NOW + timedelta(minutes=10),
        "nonce": _digest(NONCE),
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})


def _verify(
    token: str,
    nonce: str = NONCE,
    *,
    audiences: tuple[str, ...] = (AUD,),
    allowed: tuple[str, ...] = (SUB,),
    jwks: Any = None,
) -> AppleClaims:
    return verify_identity_token(
        token,
        nonce,
        audiences=audiences,
        allowed=allowed,
        jwks=jwks or FakeJwks(),
        now=NOW,
    )


def _code(token: str, **kwargs: Any) -> str:
    with pytest.raises(SignInRefused) as info:
        _verify(token, **kwargs)
    return info.value.code


def test_good_token_returns_sub() -> None:
    assert _verify(_token()) == AppleClaims(sub=SUB)


def test_not_configured_when_no_audiences() -> None:
    assert _code("not even looked at", audiences=()) == "not_configured"


@pytest.mark.parametrize("token", ["", "abc", "a.b.c", "\ud800", "t\u00e9.x.y"])
def test_malformed_token_is_bad_token(token: str) -> None:
    assert _code(token) == "bad_token"


def test_unknown_key_is_bad_signature() -> None:
    assert _code(_token(), jwks=FakeJwks(fail=True)) == "bad_signature"


def test_wrong_signing_key_is_bad_signature() -> None:
    assert _code(_token(_OTHER_KEY)) == "bad_signature"


def test_wrong_issuer_is_bad_issuer() -> None:
    assert _code(_token(iss="https://evil.example")) == "bad_issuer"


def test_wrong_audience_is_bad_audience() -> None:
    assert _code(_token(aud="com.other.app")) == "bad_audience"


def test_expired_token_is_expired() -> None:
    assert _code(_token(exp=NOW - timedelta(seconds=1))) == "expired"


def test_expiry_is_judged_by_the_now_argument() -> None:
    later = NOW + timedelta(minutes=11)
    with pytest.raises(SignInRefused) as info:
        verify_identity_token(
            _token(),
            NONCE,
            audiences=(AUD,),
            allowed=(SUB,),
            jwks=FakeJwks(),
            now=later,
        )
    assert info.value.code == "expired"


@pytest.mark.parametrize("nonce", ["\ud800", "n\u00e9"])
def test_unencodable_nonce_is_bad_nonce(nonce: str) -> None:
    assert _code(_token(), nonce=nonce) == "bad_nonce"


def test_wrong_nonce_is_bad_nonce() -> None:
    assert _code(_token(), nonce="some other nonce") == "bad_nonce"


def test_missing_nonce_claim_is_bad_nonce() -> None:
    assert _code(_token(nonce=None)) == "bad_nonce"


def test_nonce_compared_as_sha256_hex() -> None:
    # The raw nonce in the claim is not accepted, only its SHA-256 hex.
    assert _code(_token(nonce=NONCE)) == "bad_nonce"
    assert _verify(_token(nonce=_digest(NONCE))).sub == SUB


def test_sub_not_on_the_list_is_not_allowed() -> None:
    assert _code(_token(), allowed=("someone.else",)) == "not_allowed"
    assert _code(_token(), allowed=()) == "not_allowed"


def test_missing_required_claim_is_bad_token() -> None:
    assert _code(_token(sub=None)) == "bad_token"


def test_iat_far_in_the_future_is_bad_token() -> None:
    assert _code(_token(iat=NOW + timedelta(minutes=3))) == "bad_token"


def test_non_integer_exp_is_bad_token() -> None:
    assert _code(_token(exp="soon")) == "bad_token"


def test_absurd_exp_is_bad_token() -> None:
    assert _code(_token(exp=10**30)) == "bad_token"


def test_hs256_token_refused() -> None:
    # Algorithm confusion: HMAC-sign with the RSA public key PEM as the secret.
    pem = _KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )

    # PyJWT refuses to encode this, so build the token by hand, as an attacker would.
    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    head = b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "k1"}).encode())
    body = b64(
        json.dumps(
            {
                "iss": ISS,
                "aud": AUD,
                "sub": SUB,
                "iat": int(NOW.timestamp()),
                "exp": int((NOW + timedelta(minutes=10)).timestamp()),
                "nonce": _digest(NONCE),
            }
        ).encode()
    )
    sig = hmac.new(pem, f"{head}.{body}".encode(), hashlib.sha256).digest()
    forged = f"{head}.{body}.{b64(sig)}"
    assert _code(forged) == "bad_token"


def test_refusal_never_carries_the_token_or_sub() -> None:
    token = _token(aud="com.other.app")
    with pytest.raises(SignInRefused) as info:
        _verify(token)
    text = f"{info.value} {info.value!r}"
    assert token not in text
    assert SUB not in text


def test_adapter_uses_one_cached_client_and_settings(settings: Any) -> None:
    from identity import apple

    settings.APPLE_AUDIENCES = (AUD,)
    settings.APPLE_ALLOWED_SUBS = (SUB,)
    apple.jwk_client.cache_clear()
    fake = MagicMock()
    fake.get_signing_key_from_jwt.return_value = _Key(_KEY.public_key())
    with patch("jwt.PyJWKClient", return_value=fake) as ctor:
        token = _token(
            iat=datetime.now(UTC) - timedelta(minutes=1),
            exp=datetime.now(UTC) + timedelta(minutes=10),
        )
        assert apple.verify_apple_token(token, NONCE).sub == SUB
        assert apple.verify_apple_token(token, NONCE).sub == SUB
    ctor.assert_called_once_with("https://appleid.apple.com/auth/keys", timeout=5)
    apple.jwk_client.cache_clear()
