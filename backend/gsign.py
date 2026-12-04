"""
Подписи Google без внешних библиотек (2.41.0): RS256 ключом сервисного аккаунта.

Зачем своё: в окружении TaleEngine нет ни `cryptography`, ни `google-auth`, а
ставить зависимости ради двух операций — значит ломать обновление «git pull»
на сервере. RSASSA-PKCS1-v1_5 + SHA-256 — это одна модульная степень, а ключ
сервисного аккаунта — обычный PKCS#8 PEM; разбираем его DER-парсером ниже.

Что умеет:
  * sa_token(info)        — токен доступа сервисного аккаунта (JWT → OAuth);
  * signed_url(info, …)   — подписанная ссылка GCS V4 (GET на время), чтобы
    модель ЛЮБОГО аккаунта могла прочитать файл Vault по https.
Если установлен `cryptography`, подпись делает он (быстрее), иначе — pow().
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
import urllib.parse
from datetime import datetime, timezone

TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = "https://www.googleapis.com/auth/cloud-platform https://www.googleapis.com/auth/devstorage.read_write"
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")   # DigestInfo SHA-256
_tokens: dict[str, tuple[str, float]] = {}


class SignError(Exception):
    pass


# ================================ DER / PEM ================================

def _der_read(buf: bytes, pos: int) -> tuple[int, bytes, int]:
    """(тег, содержимое, позиция после элемента)."""
    tag = buf[pos]
    pos += 1
    ln = buf[pos]
    pos += 1
    if ln & 0x80:
        n = ln & 0x7F
        ln = int.from_bytes(buf[pos:pos + n], "big")
        pos += n
    return tag, buf[pos:pos + ln], pos + ln


def _der_seq(body: bytes) -> list[tuple[int, bytes]]:
    out, pos = [], 0
    while pos < len(body):
        tag, val, pos = _der_read(body, pos)
        out.append((tag, val))
    return out


def parse_private_key(pem: str) -> tuple[int, int, int]:
    """PKCS#8 или PKCS#1 PEM → (n, e, d)."""
    lines = [ln.strip() for ln in (pem or "").strip().splitlines() if ln.strip() and not ln.startswith("-----")]
    if not lines:
        raise SignError("Пустой ключ сервисного аккаунта")
    der = base64.b64decode("".join(lines))
    tag, body, _ = _der_read(der, 0)
    if tag != 0x30:
        raise SignError("Ключ — не DER SEQUENCE")
    items = _der_seq(body)
    # PKCS#8: version, AlgorithmIdentifier, OCTET STRING(RSAPrivateKey)
    if len(items) >= 3 and items[1][0] == 0x30 and items[2][0] == 0x04:
        _, inner, _ = _der_read(items[2][1], 0)
        items = _der_seq(inner)
    ints = [int.from_bytes(v, "big") for t, v in items if t == 0x02]
    if len(ints) < 4:
        raise SignError("Не похоже на ключ RSA")
    return ints[1], ints[2], ints[3]   # version, n, e, d, …


def rs256(pem: str, data: bytes) -> bytes:
    """Подпись RSASSA-PKCS1-v1_5 / SHA-256."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization  # type: ignore
        from cryptography.hazmat.primitives.asymmetric import padding  # type: ignore

        key = serialization.load_pem_private_key(pem.encode(), password=None)
        return key.sign(data, padding.PKCS1v15(), hashes.SHA256())
    except ImportError:
        pass
    n, _e, d = parse_private_key(pem)
    k = (n.bit_length() + 7) // 8
    t = _SHA256_PREFIX + hashlib.sha256(data).digest()
    if k < len(t) + 11:
        raise SignError("Ключ слишком короткий")
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def verify_rs256(pem: str, data: bytes, sig: bytes) -> bool:
    """Проверка своей же подписи (для тестов): sig^e mod n == EM."""
    n, e, _d = parse_private_key(pem)
    k = (n.bit_length() + 7) // 8
    t = _SHA256_PREFIX + hashlib.sha256(data).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big") == em


# ================================ токен сервисного аккаунта ================================

def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt_assertion(info: dict, now: int | None = None, scopes: str = SCOPES) -> str:
    now = int(now or time.time())
    head = _b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": info.get("private_key_id", "")}).encode())
    claims = _b64u(json.dumps({"iss": info["client_email"], "scope": scopes, "aud": info.get("token_uri") or TOKEN_URL,
                               "iat": now, "exp": now + 3600}).encode())
    signing = f"{head}.{claims}".encode()
    return f"{head}.{claims}.{_b64u(rs256(info['private_key'], signing))}"


async def sa_token(info: dict) -> str:
    """Токен доступа сервисного аккаунта (кэш ~55 минут)."""
    import httpx

    email = info.get("client_email") or ""
    if not email or not info.get("private_key"):
        raise SignError("В ключе нет client_email / private_key")
    hit = _tokens.get(email)
    if hit and hit[1] > time.time() + 120:
        return hit[0]
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(info.get("token_uri") or TOKEN_URL, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": jwt_assertion(info)})
    if r.status_code >= 300:
        raise SignError(f"Google не выдал токен сервисному аккаунту ({r.status_code}): {r.text[:200]}")
    body = r.json()
    _tokens[email] = (body["access_token"], time.time() + int(body.get("expires_in") or 3600))
    return body["access_token"]


# ================================ подписанная ссылка GCS V4 ================================

def signed_url(info: dict, bucket: str, obj: str, expires: int = 3600, now: datetime | None = None) -> str:
    """GET-ссылка на объект бакета, действующая `expires` секунд (V4, GOOG4-RSA-SHA256)."""
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    scope = f"{day}/auto/storage/goog4_request"
    host = "storage.googleapis.com"
    path = "/" + bucket + "/" + urllib.parse.quote(obj, safe="/~")
    query = {
        "X-Goog-Algorithm": "GOOG4-RSA-SHA256",
        "X-Goog-Credential": f"{info['client_email']}/{scope}",
        "X-Goog-Date": stamp,
        "X-Goog-Expires": str(max(1, min(int(expires), 604800))),
        "X-Goog-SignedHeaders": "host",
    }
    canon_q = "&".join(f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
                       for k, v in sorted(query.items()))
    canonical = "\n".join(["GET", path, canon_q, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["GOOG4-RSA-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    sig = rs256(info["private_key"], to_sign.encode()).hex()
    return f"https://{host}{path}?{canon_q}&X-Goog-Signature={sig}"
