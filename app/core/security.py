"""Primitif keamanan untuk Shopee Open Platform API v2.

Mencakup:
1. Generator tanda tangan HMAC-SHA256 untuk Public/Auth API dan Shop/Merchant API.
2. Verifikator signature Webhook (url|raw_body) dengan constant-time comparison.
3. Enkripsi & dekripsi token at-rest menggunakan Fernet (AES-128-CBC + HMAC-SHA256).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
from collections.abc import Iterable
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, Header, HTTPException

from app.config import Settings, get_settings

SENSITIVE_QUERY_KEYS = frozenset(
    {"access_token", "refresh_token", "sign", "partner_key", "code"}
)
_SENSITIVE_KV_PATTERN = re.compile(
    r"(?i)\b(access_token|refresh_token|sign|partner_key)=([^&\s'\"<>]+)"
)


def configure_http_logging() -> None:
    """Atur logger httpx & httpcore ke WARNING agar query string token tidak tercetak di INFO."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def redact_sensitive_url(url: str) -> str:
    """Hapus nilai parameter sensitif (access_token, sign, dll.) dari URL sebelum dicatat di log."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    filtered_params = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in SENSITIVE_QUERY_KEYS
    ]
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(filtered_params), parts.fragment)
    )


def redact_sensitive_text(
    text: str,
    *,
    extra_secrets: Optional[Iterable[str]] = None,
) -> str:
    """Redaksi query sensitif dan nilai rahasia literal dari pesan error/log."""
    sanitized = _SENSITIVE_KV_PATTERN.sub("[REDACTED]", text)
    if extra_secrets:
        for secret in extra_secrets:
            if secret:
                sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


def verify_admin_api_key(provided_key: Optional[str], expected_key: str) -> bool:
    """Verifikasi header X-API-Key secara constant-time (fail-closed jika belum dikonfigurasi)."""
    expected = expected_key.strip()
    if not expected or expected.lower().startswith("replace_with") or not provided_key:
        return False
    return hmac.compare_digest(provided_key.strip().encode(), expected.encode())


async def require_admin_api_key(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    settings: Settings = Depends(get_settings),
) -> None:
    """FastAPI dependency untuk memproteksi endpoint administratif dengan X-API-Key."""
    if not verify_admin_api_key(x_api_key, settings.admin_api_key):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


def build_public_base_string(partner_id: int, path: str, timestamp: int) -> str:
    """Base string untuk endpoint publik & OAuth (tanpa access_token)."""
    return f"{partner_id}{path}{timestamp}"


def build_shop_base_string(
    partner_id: int,
    path: str,
    timestamp: int,
    access_token: str,
    shop_id: int,
) -> str:
    """Base string untuk endpoint level toko (shop_id)."""
    return f"{partner_id}{path}{timestamp}{access_token}{shop_id}"


def compute_hmac_sha256_hex(secret_key: str, message: str) -> str:
    """Hitung digest HMAC-SHA256 dalam format hex lowercase."""
    return hmac.new(
        secret_key.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def sign_public_request(
    partner_id: int,
    partner_key: str,
    path: str,
    timestamp: int,
) -> str:
    base_string = build_public_base_string(partner_id, path, timestamp)
    return compute_hmac_sha256_hex(partner_key, base_string)


def sign_shop_request(
    partner_id: int,
    partner_key: str,
    path: str,
    timestamp: int,
    access_token: str,
    shop_id: int,
) -> str:
    base_string = build_shop_base_string(
        partner_id=partner_id,
        path=path,
        timestamp=timestamp,
        access_token=access_token,
        shop_id=shop_id,
    )
    return compute_hmac_sha256_hex(partner_key, base_string)


def verify_webhook_signature(
    callback_url: str,
    raw_body: bytes,
    received_authorization: Optional[str],
    partner_key: str,
) -> bool:
    """Verifikasi header Authorization pada Shopee Push Webhook.

    Formula resmi Shopee:
        base_string = callback_url + "|" + raw_request_body
        expected    = HMAC-SHA256(partner_key, base_string).hexdigest()

    Menggunakan hmac.compare_digest untuk mencegah timing attack.
    """
    if not received_authorization or not partner_key:
        return False

    try:
        body_text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return False

    base_string = f"{callback_url}|{body_text}"
    expected_signature = compute_hmac_sha256_hex(partner_key, base_string)
    return hmac.compare_digest(
        received_authorization.strip().lower(),
        expected_signature.lower(),
    )


class TokenCipher:
    """Enkripsi at-rest untuk access_token dan refresh_token sebelum disimpan di DB."""

    def __init__(self, key: str) -> None:
        if not key or key.startswith("replace_with"):
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY belum diatur dengan kunci Fernet yang valid."
            )
        self._fernet = Fernet(self._normalize_key(key))

    @staticmethod
    def _normalize_key(key: str) -> bytes:
        raw = key.strip().encode("utf-8")
        try:
            Fernet(raw)
            return raw
        except Exception:
            # Jika user memberi passphrase biasa, turunkan ke 32-byte URL-safe base64 secara deterministik
            digest = hashlib.sha256(raw).digest()
            return base64.urlsafe_b64encode(digest)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Gagal mendekripsi token: kunci enkripsi tidak cocok atau data rusak.") from exc
