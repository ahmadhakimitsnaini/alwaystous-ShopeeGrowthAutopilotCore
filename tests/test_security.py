"""Unit tests untuk primitif keamanan (HMAC-SHA256, Webhook Verification, TokenCipher)."""

from __future__ import annotations

import hashlib
import hmac

import pytest
from cryptography.fernet import Fernet

from app.core.security import (
    TokenCipher,
    sign_public_request,
    sign_shop_request,
    verify_webhook_signature,
)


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
