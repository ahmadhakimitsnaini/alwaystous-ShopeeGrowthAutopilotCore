"""Unit tests untuk primitif keamanan (HMAC-SHA256, Webhook Verification, TokenCipher)."""

from __future__ import annotations

import hashlib
import hmac
import logging

import httpx
import pytest
from cryptography.fernet import Fernet

from app.config import Settings
from app.core.security import (
    TokenCipher,
    redact_sensitive_text,
    redact_sensitive_url,
    sign_public_request,
    sign_shop_request,
    verify_admin_api_key,
    verify_webhook_signature,
)
from app.core.shopee_client import ShopeeAPIError, ShopeeClient


def test_sign_public_request_matches_shopee_spec() -> None:
    partner_id = 123456
    partner_key = "test_partner_secret"
    path = "/api/v2/auth/token/get"
    ts = 1700000000

    expected = hmac.new(
        partner_key.encode(),
        f"{partner_id}{path}{ts}".encode(),
        hashlib.sha256,
    ).hexdigest()
    assert sign_public_request(partner_id, partner_key, path, ts) == expected


def test_sign_shop_request_matches_shopee_spec() -> None:
    partner_id = 123456
    partner_key = "test_partner_secret"
    path = "/api/v2/product/boost_item"
    ts = 1700000100
    access_token = "tok_abc123"
    shop_id = 998877

    expected = hmac.new(
        partner_key.encode(),
        f"{partner_id}{path}{ts}{access_token}{shop_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    assert sign_shop_request(partner_id, partner_key, path, ts, access_token, shop_id) == expected


def test_webhook_signature_valid_and_tamper_rejected() -> None:
    url = "https://shop.alwaystous.id/webhooks/shopee"
    key = "webhook_secret_key"
    raw_body = b'{"code":3,"shop_id":998877,"data":{"ordersn":"240101ABC"}}'
    valid_sig = hmac.new(key.encode(), f"{url}|{raw_body.decode()}".encode(), hashlib.sha256).hexdigest()

    assert verify_webhook_signature(url, raw_body, valid_sig, key) is True
    # Tampered body harus ditolak
    tampered_body = b'{"code":3,"shop_id":998877,"data":{"ordersn":"240101XYZ"}}'
    assert verify_webhook_signature(url, tampered_body, valid_sig, key) is False
    # Wrong key atau header kosong harus ditolak
    assert verify_webhook_signature(url, raw_body, valid_sig, "wrong_key") is False
    assert verify_webhook_signature(url, raw_body, None, key) is False


def test_token_cipher_encrypt_decrypt_and_wrong_key() -> None:
    key1 = Fernet.generate_key().decode()
    key2 = Fernet.generate_key().decode()
    cipher1 = TokenCipher(key1)
    cipher2 = TokenCipher(key2)

    encrypted = cipher1.encrypt("my_secret_access_token")
    assert encrypted != "my_secret_access_token"
    assert cipher1.decrypt(encrypted) == "my_secret_access_token"

    with pytest.raises(ValueError):
        cipher2.decrypt(encrypted)


def test_redact_sensitive_url_and_text_masks_tokens_and_secrets() -> None:
    raw_url = (
        "https://openplatform.sandbox.test-stable.shopee.sg/api/v2/product/boost_item"
        "?partner_id=123456&timestamp=1700000000&access_token=tok_super_secret"
        "&shop_id=998877&sign=deadbeef1234"
    )
    sanitized = redact_sensitive_url(raw_url)
    assert "tok_super_secret" not in sanitized
    assert "deadbeef1234" not in sanitized
    assert "access_token=" not in sanitized
    assert "partner_id=123456" in sanitized
    assert "shop_id=998877" in sanitized

    raw_err = "Failed calling ?access_token=tok_abc&sign=sig_xyz with key=my_partner_secret"
    clean_err = redact_sensitive_text(raw_err, extra_secrets=["my_partner_secret", "tok_abc"])
    assert "tok_abc" not in clean_err
    assert "sig_xyz" not in clean_err
    assert "my_partner_secret" not in clean_err
    assert "access_token=" not in clean_err


def test_verify_admin_api_key_constant_time_and_fail_closed() -> None:
    assert verify_admin_api_key("my-admin-key", "my-admin-key") is True
    assert verify_admin_api_key("wrong-key", "my-admin-key") is False
    assert verify_admin_api_key(None, "my-admin-key") is False
    assert verify_admin_api_key("", "my-admin-key") is False
    # Fail-closed bila ADMIN_API_KEY belum dikonfigurasi
    assert verify_admin_api_key("anything", "") is False
    assert verify_admin_api_key("", "") is False


@pytest.mark.asyncio
async def test_shopee_client_logs_and_errors_do_not_leak_access_token_or_partner_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import app.main  # noqa: F401 - memastikan konfigurasi logger HTTP aktif

    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING

    settings = Settings(
        _env_file=None,
        shopee_host="https://openplatform.sandbox.test-stable.shopee.sg",
        shopee_partner_id=2000123,
        shopee_partner_key="ultra_secret_partner_key",
        shopee_shop_id=555001,
        token_encryption_key=Fernet.generate_key().decode(),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/product/get_boosted_list":
            return httpx.Response(200, json={"response": {"item_list": []}})
        # Simulasi error yang memantulkan query/secret di body respons
        return httpx.Response(
            403,
            json={
                "error": "error_auth",
                "message": "Invalid access_token=tok_secret_999 for key ultra_secret_partner_key",
                "request_id": "req-123",
            },
        )

    async_http = httpx.AsyncClient(
        base_url=settings.shopee_host,
        transport=httpx.MockTransport(handler),
    )
    client = ShopeeClient(settings, http_client=async_http)

    with caplog.at_level(logging.INFO):
        await client.get_boosted_list(access_token="tok_secret_999", shop_id=555001)

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "access_token=" not in joined_logs
    assert "tok_secret_999" not in joined_logs
    assert "ultra_secret_partner_key" not in joined_logs

    with pytest.raises(ShopeeAPIError) as exc_info:
        await client.boost_item(access_token="tok_secret_999", shop_id=555001, item_id_list=[101])

    err_str = str(exc_info.value)
    assert "tok_secret_999" not in err_str
    assert "ultra_secret_partner_key" not in err_str
    assert "access_token=" not in err_str
    await async_http.aclose()
