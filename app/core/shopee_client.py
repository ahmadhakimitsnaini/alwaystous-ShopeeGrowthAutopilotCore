"""Async HTTP client untuk Shopee Open Platform API v2."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from app.config import Settings
from app.core.security import (
    configure_http_logging,
    redact_sensitive_text,
    redact_sensitive_url,
    sign_public_request,
    sign_shop_request,
)

logger = logging.getLogger(__name__)
configure_http_logging()


class ShopeeAPIError(RuntimeError):
    """Error yang dikembalikan oleh Shopee Open Platform API v2."""

    def __init__(
        self,
        error: str,
        message: str,
        request_id: str = "",
        status_code: int = 200,
        payload: Optional[dict[str, Any]] = None,
        secrets_to_redact: Optional[Iterable[str]] = None,
    ) -> None:
        self.error = error
        self.message = redact_sensitive_text(message, extra_secrets=secrets_to_redact)
        self.request_id = request_id
        self.status_code = status_code
        self.payload = payload or {}
        super().__init__(
            f"ShopeeAPIError[{error}] ({status_code}): {self.message} (request_id={request_id})"
        )


class ShopeeClient:
    """Wrapper terstandarisasi untuk panggilan Public/Auth dan Shop API v2."""

    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.settings = settings
        self._base_url = settings.shopee_host.rstrip("/")
        self._external_client = http_client is not None
        self._client = http_client or httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(15.0, connect=5.0),
        )

    async def aclose(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    def build_auth_partner_url(self, redirect_url: Optional[str] = None) -> str:
        """Bangun URL otorisasi toko Shopee (OAuth step 1)."""
        path = "/api/v2/shop/auth_partner"
        ts = int(time.time())
        sign = sign_public_request(
            partner_id=self.settings.shopee_partner_id,
            partner_key=self.settings.shopee_partner_key,
            path=path,
            timestamp=ts,
        )
        query = urlencode(
            {
                "partner_id": self.settings.shopee_partner_id,
                "timestamp": ts,
                "sign": sign,
                "redirect": redirect_url or self.settings.shopee_redirect_url,
            }
        )
        return f"{self._base_url}{path}?{query}"

    async def call_public(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        ts = int(time.time())
        sign = sign_public_request(
            partner_id=self.settings.shopee_partner_id,
            partner_key=self.settings.shopee_partner_key,
            path=path,
            timestamp=ts,
        )
        query = {
            "partner_id": self.settings.shopee_partner_id,
            "timestamp": ts,
            "sign": sign,
            **(params or {}),
        }
        return await self._send(method, path, params=query, json_body=json_body)

    async def call_shop(
        self,
        method: str,
        path: str,
        *,
        access_token: str,
        shop_id: int,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        ts = int(time.time())
        sign = sign_shop_request(
            partner_id=self.settings.shopee_partner_id,
            partner_key=self.settings.shopee_partner_key,
            path=path,
            timestamp=ts,
            access_token=access_token,
            shop_id=shop_id,
        )
        query = {
            "partner_id": self.settings.shopee_partner_id,
            "timestamp": ts,
            "access_token": access_token,
            "shop_id": shop_id,
            "sign": sign,
            **(params or {}),
        }
        return await self._send(method, path, params=query, json_body=json_body)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any],
        json_body: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        data_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        secrets = [
            self.settings.shopee_partner_key,
            str(params.get("access_token") or ""),
            str(params.get("sign") or ""),
        ]
        if logger.isEnabledFor(logging.DEBUG):
            safe_url = redact_sensitive_url(f"{self._base_url}{path}?{urlencode(params)}")
            logger.debug("Shopee API %s %s", method.upper(), safe_url)

        request_kwargs: dict[str, Any] = {
            "method": method.upper(),
            "url": path,
            "params": params,
        }
        if files is not None:
            request_kwargs["files"] = files
            if data_body is not None:
                request_kwargs["data"] = data_body
        elif json_body is not None:
            request_kwargs["json"] = json_body

        try:
            response = await self._client.request(**request_kwargs)
        except httpx.RequestError as exc:
            raise ShopeeAPIError(
                error="transport_unavailable", message="Koneksi ke Shopee terputus atau melebihi batas waktu.",
                status_code=503,
            ) from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise ShopeeAPIError(
                error="invalid_json",
                message=response.text[:300],
                status_code=response.status_code,
                secrets_to_redact=secrets,
            ) from exc

        error_code = data.get("error") or ""
        if response.status_code >= 400 or error_code:
            raise ShopeeAPIError(
                error=str(error_code or f"http_{response.status_code}"),
                message=str(data.get("message") or response.reason_phrase),
                request_id=str(data.get("request_id") or ""),
                status_code=response.status_code,
                payload=data,
                secrets_to_redact=secrets,
            )
        return data

    # --- OAuth Endpoints ---
    async def get_access_token_by_code(self, code: str, shop_id: int) -> dict[str, Any]:
        return await self.call_public(
            "POST",
            "/api/v2/auth/token/get",
            json_body={
                "code": code,
                "shop_id": shop_id,
                "partner_id": self.settings.shopee_partner_id,
            },
        )

    async def refresh_access_token(self, refresh_token: str, shop_id: int) -> dict[str, Any]:
        return await self.call_public(
            "POST",
            "/api/v2/auth/access_token/get",
            json_body={
                "refresh_token": refresh_token,
                "shop_id": shop_id,
                "partner_id": self.settings.shopee_partner_id,
            },
        )

    # --- Product & Boost Endpoints ---
    async def get_item_list(
        self,
        access_token: str,
        shop_id: int,
        offset: int = 0,
        page_size: int = 50,
        item_status: str = "NORMAL",
    ) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/product/get_item_list",
            access_token=access_token,
            shop_id=shop_id,
            params={
                "offset": offset,
                "page_size": page_size,
                "item_status": item_status,
            },
        )

    async def get_item_base_info(
        self,
        access_token: str,
        shop_id: int,
        item_id_list: list[int],
    ) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/product/get_item_base_info",
            access_token=access_token,
            shop_id=shop_id,
            params={"item_id_list": ",".join(str(i) for i in item_id_list)},
        )

    async def get_model_list(self, access_token: str, shop_id: int, item_id: int) -> dict[str, Any]:
        return await self.call_shop(
            "GET", "/api/v2/product/get_model_list", access_token=access_token,
            shop_id=shop_id, params={"item_id": item_id},
        )

    async def boost_item(
        self,
        access_token: str,
        shop_id: int,
        item_id_list: list[int],
    ) -> dict[str, Any]:
        return await self.call_shop(
            "POST",
            "/api/v2/product/boost_item",
            access_token=access_token,
            shop_id=shop_id,
            json_body={"item_id_list": item_id_list[:5]},
        )

    async def get_boosted_list(self, access_token: str, shop_id: int) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/product/get_boosted_list",
            access_token=access_token,
            shop_id=shop_id,
        )

    # --- Order & Payment/Escrow Endpoints ---
    async def get_order_list(
        self,
        access_token: str,
        shop_id: int,
        time_from: int,
        time_to: int,
        time_range_field: str = "create_time",
        page_size: int = 50,
        cursor: str = "",
        order_status: Optional[str] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "time_range_field": time_range_field,
            "time_from": time_from,
            "time_to": time_to,
            "page_size": page_size,
        }
        if cursor:
            params["cursor"] = cursor
        if order_status:
            params["order_status"] = order_status
        return await self.call_shop(
            "GET",
            "/api/v2/order/get_order_list",
            access_token=access_token,
            shop_id=shop_id,
            params=params,
        )

    async def get_order_detail(
        self,
        access_token: str,
        shop_id: int,
        order_sn_list: list[str],
    ) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/order/get_order_detail",
            access_token=access_token,
            shop_id=shop_id,
            params={
                "order_sn_list": ",".join(order_sn_list),
                "response_optional_fields": "item_list,total_amount,pay_time,shipping_carrier,order_status",
            },
        )

    async def get_escrow_detail(
        self,
        access_token: str,
        shop_id: int,
        order_sn: str,
    ) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/payment/get_escrow_detail",
            access_token=access_token,
            shop_id=shop_id,
            params={"order_sn": order_sn},
        )

    # --- Marketing / Voucher Endpoints ---
    async def add_voucher(
        self,
        access_token: str,
        shop_id: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return await self.call_shop(
            "POST",
            "/api/v2/voucher/add_voucher",
            access_token=access_token,
            shop_id=shop_id,
            json_body=payload,
        )

    async def end_voucher(
        self,
        access_token: str,
        shop_id: int,
        voucher_id: int,
    ) -> dict[str, Any]:
        return await self.call_shop(
            "POST",
            "/api/v2/voucher/end_voucher",
            access_token=access_token,
            shop_id=shop_id,
            json_body={"voucher_id": voucher_id},
        )

    async def delete_voucher(
        self,
        access_token: str,
        shop_id: int,
        voucher_id: int,
    ) -> dict[str, Any]:
        return await self.call_shop(
            "POST",
            "/api/v2/voucher/delete_voucher",
            access_token=access_token,
            shop_id=shop_id,
            json_body={"voucher_id": voucher_id},
        )

    # --- Media, Category, Logistics & Product Publishing Endpoints ---
    async def upload_image(
        self,
        image_bytes: bytes,
        filename: str,
        *,
        content_type: str = "image/jpeg",
        scene: str = "normal",
    ) -> dict[str, Any]:
        """Unggah gambar ke Shopee Media Space (Public API multipart/form-data)."""
        path = "/api/v2/media_space/upload_image"
        ts = int(time.time())
        sign = sign_public_request(
            partner_id=self.settings.shopee_partner_id,
            partner_key=self.settings.shopee_partner_key,
            path=path,
            timestamp=ts,
        )
        query = {
            "partner_id": self.settings.shopee_partner_id,
            "timestamp": ts,
            "sign": sign,
        }
        return await self._send(
            "POST",
            path,
            params=query,
            files={"image": (filename, image_bytes, content_type)},
            data_body={"scene": scene},
        )

    async def get_category(
        self,
        access_token: str,
        shop_id: int,
        *,
        language: str = "id",
    ) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/product/get_category",
            access_token=access_token,
            shop_id=shop_id,
            params={"language": language},
        )

    async def get_attributes(
        self,
        access_token: str,
        shop_id: int,
        *,
        category_id: int,
        language: str = "id",
    ) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/product/get_attributes",
            access_token=access_token,
            shop_id=shop_id,
            params={"category_id": category_id, "language": language},
        )

    async def get_brand_list(
        self,
        access_token: str,
        shop_id: int,
        *,
        category_id: int,
        offset: int = 0,
        page_size: int = 100,
        status: int = 1,
    ) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/product/get_brand_list",
            access_token=access_token,
            shop_id=shop_id,
            params={
                "category_id": category_id,
                "offset": offset,
                "page_size": page_size,
                "status": status,
            },
        )

    async def get_logistics_channel_list(
        self,
        access_token: str,
        shop_id: int,
    ) -> dict[str, Any]:
        return await self.call_shop(
            "GET",
            "/api/v2/logistics/get_channel_list",
            access_token=access_token,
            shop_id=shop_id,
        )

    async def add_item(
        self,
        access_token: str,
        shop_id: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return await self.call_shop(
            "POST",
            "/api/v2/product/add_item",
            access_token=access_token,
            shop_id=shop_id,
            json_body=payload,
        )

    async def init_tier_variation(
        self,
        access_token: str,
        shop_id: int,
        *,
        item_id: int,
        tier_variation: list[dict[str, Any]],
        model: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return await self.call_shop(
            "POST",
            "/api/v2/product/init_tier_variation",
            access_token=access_token,
            shop_id=shop_id,
            json_body={
                "item_id": item_id,
                "tier_variation": tier_variation,
                "model": model,
            },
        )
