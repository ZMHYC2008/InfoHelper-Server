"""地址文件加密。

外层是明文 JSON 信封，内层才是地址：

```json
{
  "v": 1,
  "kdf": "pbkdf2-sha256",
  "iter": 300000,
  "salt": "base64...",
  "nonce": "base64...",
  "ct": "base64..."
}
```

为什么用 AES-256-GCM：
- 标准、跨平台，安卓的 JCE 也直接支持；
- 自带完整性校验，文件被别人改过会解密失败。

注意：这是“防扫”，不是“防破解”。口令在客户端里，拿到客户端的人可以解出来。
真正的门禁是 API key。
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ENVELOPE_VERSION = 1
KDF_NAME = "pbkdf2-sha256"
DEFAULT_ITERATIONS = 300_000

SALT_BYTES = 16
NONCE_BYTES = 12
KEY_BYTES = 32
MIN_ITERATIONS = 10_000
MAX_ITERATIONS = 10_000_000


class SealError(Exception):
    """加密文件格式不对、口令不对，或内容被改过。"""


def _b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64d(envelope: dict[str, Any], field: str) -> bytes:
    value = envelope.get(field)
    if not isinstance(value, str) or not value:
        raise SealError(f"缺少字段 {field}")
    try:
        return base64.b64decode(value, validate=True)
    except Exception as exc:
        raise SealError(f"字段 {field} 不是合法的 base64") from exc


def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    if not passphrase:
        raise SealError("口令不能为空")
    if not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS:
        raise SealError(f"PBKDF2 迭代次数不合理：{iterations}")

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def seal(
    payload: dict[str, Any],
    passphrase: str,
    iterations: int = DEFAULT_ITERATIONS,
) -> dict[str, Any]:
    """把 dict 加密成信封。每次调用都会用新的随机 salt 和 nonce。"""

    plaintext = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")

    salt = os.urandom(SALT_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    key = _derive_key(passphrase, salt, iterations)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, None)

    return {
        "v": ENVELOPE_VERSION,
        "kdf": KDF_NAME,
        "iter": iterations,
        "salt": _b64e(salt),
        "nonce": _b64e(nonce),
        "ct": _b64e(ciphertext),
    }


def unseal(envelope: dict[str, Any], passphrase: str) -> dict[str, Any]:
    """解密信封，返回里面的 dict。失败一律抛 SealError。"""

    if not isinstance(envelope, dict):
        raise SealError("加密文件必须是 JSON 对象")
    if envelope.get("v") != ENVELOPE_VERSION:
        raise SealError(f"不支持的加密版本：{envelope.get('v')}")
    if envelope.get("kdf") != KDF_NAME:
        raise SealError(f"不支持的密钥派生方式：{envelope.get('kdf')}")

    iterations = envelope.get("iter")
    if isinstance(iterations, bool) or not isinstance(iterations, int):
        raise SealError("字段 iter 必须是整数")

    salt = _b64d(envelope, "salt")
    nonce = _b64d(envelope, "nonce")
    ciphertext = _b64d(envelope, "ct")

    if len(salt) != SALT_BYTES:
        raise SealError("salt 长度不对")
    if len(nonce) != NONCE_BYTES:
        raise SealError("nonce 长度不对")

    key = _derive_key(passphrase, salt, iterations)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, None)
    except InvalidTag as exc:
        raise SealError("解密失败：口令不对，或文件被改过") from exc

    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SealError("解密后的内容不是合法 JSON") from exc

    if not isinstance(payload, dict):
        raise SealError("解密后的内容必须是 JSON 对象")
    return payload
