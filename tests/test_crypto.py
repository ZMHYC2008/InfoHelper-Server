"""加密模块测试：往返、错口令、篡改、版本/字段校验。"""

from __future__ import annotations

import base64
import json

import pytest

from app.crypto import ENVELOPE_VERSION, KDF_NAME, SealError, seal, unseal

PASSPHRASE = "correct horse battery staple"
PAYLOAD = {
    "schema": 1,
    "api_base": "http://example.natappfree.cc",
    "service_id": "abc-123",
    "note": "中文也要能往返",
}


def test_roundtrip() -> None:
    envelope = seal(PAYLOAD, PASSPHRASE, iterations=20_000)

    assert envelope["v"] == ENVELOPE_VERSION
    assert envelope["kdf"] == KDF_NAME
    assert envelope["iter"] == 20_000
    assert set(envelope) == {"v", "kdf", "iter", "salt", "nonce", "ct"}

    # 密文里不能出现明文
    assert "example.natappfree.cc" not in json.dumps(envelope)
    assert "中文也要能往返" not in json.dumps(envelope)

    assert unseal(envelope, PASSPHRASE) == PAYLOAD


def test_salt_and_nonce_are_random() -> None:
    first = seal(PAYLOAD, PASSPHRASE, iterations=20_000)
    second = seal(PAYLOAD, PASSPHRASE, iterations=20_000)

    assert first["salt"] != second["salt"]
    assert first["nonce"] != second["nonce"]
    assert first["ct"] != second["ct"]


def test_wrong_passphrase() -> None:
    envelope = seal(PAYLOAD, PASSPHRASE, iterations=20_000)

    with pytest.raises(SealError, match="口令不对"):
        unseal(envelope, "wrong passphrase")


def test_tampered_ciphertext() -> None:
    envelope = seal(PAYLOAD, PASSPHRASE, iterations=20_000)
    raw = bytearray(base64.b64decode(envelope["ct"]))
    raw[0] ^= 1
    envelope["ct"] = base64.b64encode(bytes(raw)).decode("ascii")

    with pytest.raises(SealError):
        unseal(envelope, PASSPHRASE)


def test_unsupported_version() -> None:
    envelope = seal(PAYLOAD, PASSPHRASE, iterations=20_000)
    envelope["v"] = 999

    with pytest.raises(SealError, match="版本"):
        unseal(envelope, PASSPHRASE)


def test_unsupported_kdf() -> None:
    envelope = seal(PAYLOAD, PASSPHRASE, iterations=20_000)
    envelope["kdf"] = "md5"

    with pytest.raises(SealError, match="密钥派生"):
        unseal(envelope, PASSPHRASE)


def test_missing_field() -> None:
    envelope = seal(PAYLOAD, PASSPHRASE, iterations=20_000)
    del envelope["salt"]

    with pytest.raises(SealError, match="salt"):
        unseal(envelope, PASSPHRASE)


def test_iterations_too_small() -> None:
    with pytest.raises(SealError, match="迭代次数"):
        seal(PAYLOAD, PASSPHRASE, iterations=1)


def test_empty_passphrase() -> None:
    with pytest.raises(SealError, match="口令"):
        seal(PAYLOAD, "", iterations=20_000)
