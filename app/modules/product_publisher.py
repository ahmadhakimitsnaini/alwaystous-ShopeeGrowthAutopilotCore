"""Modul Otomatisasi Upload Produk Baru ke Shopee Open Platform API v2.

Mendukung:
1. Validasi gambar (magic bytes JPEG/PNG/WEBP, maks. 2 MB) & proteksi path traversal.
2. Template 1-3 kategori utama (category_id, brand, kurir, atribut wajib).
3. Validasi Margin Guard sebelum publikasi (default status aman: UNLIST / draf).
4. Produk tunggal maupun bervarian (init_tier_variation untuk Ukuran/Warna).
5. Auto-simpan HPP induk & varian ke tabel product_hpp (langsung masuk Radar Profit & Auto-Boost).
6. Batch upload dari CSV secara tangguh (1 baris gagal tidak membatalkan baris lainnya).
"""

from __future__ import annotations

import csv
import io
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import PROJECT_ROOT, Settings
from app.core.shopee_client import ShopeeClient
from app.core.token_manager import TokenManager
from app.modules.profit_radar import upsert_product_hpp
from app.modules.reactive_promo import ESTIMATED_SHOPEE_FEE_PCT

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 2 * 1024 * 1024  # 2 MB batas aman Shopee Media Space
ALLOWED_ITEM_STATUSES = frozenset({"UNLIST", "NORMAL"})


class ProductPublishValidationError(ValueError):
    """Input produk, foto, kategori, atau margin tidak memenuhi syarat publikasi."""


class ProductTierInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=30)
    options: list[str] = Field(..., min_length=1, max_length=50)


class ProductVariantInput(BaseModel):
    tier_values: list[str] = Field(..., min_length=1, max_length=2)
    sku_code: str = Field(default="", max_length=100)
    hpp_idr: float = Field(..., ge=0)
    selling_price_idr: float = Field(..., gt=0)
    stock: int = Field(..., ge=0)


class ProductPublishInput(BaseModel):
    product_name: str = Field(..., min_length=5, max_length=120)
    description: str = Field(..., min_length=10, max_length=3000)
    hpp_idr: float = Field(..., ge=0)
    selling_price_idr: float = Field(..., gt=0)
    stock: int = Field(default=10, ge=0)
    weight_kg: float = Field(default=0.25, gt=0, le=100)
    category_id: Optional[int] = Field(default=None, gt=0)
    template_key: str = Field(default="", max_length=64)
    sku_code: str = Field(default="", max_length=100)
    item_status: Literal["UNLIST", "NORMAL"] = "UNLIST"
    image_paths: list[str] = Field(default_factory=list)
    image_ids: list[str] = Field(default_factory=list)
    logistic_ids: list[int] = Field(default_factory=list)
    brand_id: int = Field(default=0, ge=0)
    brand_name: str = Field(default="NoBrand", max_length=100)
    attributes: list[dict[str, Any]] = Field(default_factory=list)
    tiers: list[ProductTierInput] = Field(default_factory=list, max_length=2)
    variants: list[ProductVariantInput] = Field(default_factory=list)
    boost_priority: int = Field(default=0)
    boost_enabled: bool = Field(default=True)
    allow_low_margin: bool = Field(default=False)


@dataclass
class ProductPublishResult:
    shop_id: int
    item_id: int
    item_status: str
    product_name: str
    image_ids: list[str]
    model_ids: list[int]
    estimated_margin_pct: float
    hpp_saved_count: int


@dataclass
class BatchPublishResult:
    total_rows: int
    succeeded_count: int
    failed_count: int
    succeeded: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)


def detect_image_mime(image_bytes: bytes) -> Optional[str]:
    """Deteksi tipe MIME gambar asli menggunakan magic bytes (bukan sekadar ekstensi)."""
    if len(image_bytes) < 12:
        return None
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_image_file(image_bytes: bytes, filename: str) -> str:
    """Validasi ukuran & magic bytes gambar; kembalikan content_type yang valid."""
    if not image_bytes:
        raise ProductPublishValidationError(f"File gambar '{filename}' kosong.")
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise ProductPublishValidationError(
            f"Ukuran gambar '{filename}' melebihi batas 2 MB ({len(image_bytes)} bytes)."
        )
    mime = detect_image_mime(image_bytes)
    if mime is None:
        raise ProductPublishValidationError(
            f"Format gambar '{filename}' tidak didukung. Gunakan JPEG, PNG, atau WEBP asli."
        )
    return mime


def validate_product_margin(
    *,
    hpp_idr: float,
    selling_price_idr: float,
    min_safe_margin_pct: float,
    estimated_platform_fee_pct: float = ESTIMATED_SHOPEE_FEE_PCT,
) -> tuple[bool, float]:
    """Hitung estimasi margin bersih setelah potongan Shopee dan cek batas aman."""
    if selling_price_idr <= 0:
        return False, 0.0
    gross_margin_pct = ((selling_price_idr - hpp_idr) / selling_price_idr) * 100.0
    net_margin_pct = round(gross_margin_pct - estimated_platform_fee_pct, 2)
    return net_margin_pct >= min_safe_margin_pct, net_margin_pct


def load_category_templates(path: Path) -> dict[str, dict[str, Any]]:
    """Muat template kategori lokal dari file JSON bila tersedia."""
    if not path.exists() or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        logger.warning("Gagal membaca template kategori dari %s.", path, exc_info=True)
        return {}


def resolve_safe_local_path(raw_path: str, allowed_root: Path) -> Path:
    """Pastikan path file lokal berada di dalam direktori yang diizinkan (anti path traversal)."""
    root = allowed_root.resolve()
    candidate = Path(raw_path)
    resolved = (root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ProductPublishValidationError(
            f"Path file '{raw_path}' ditolak karena berada di luar direktori yang diizinkan."
        ) from exc
    if not resolved.exists() or not resolved.is_file():
        raise ProductPublishValidationError(f"File lokal tidak ditemukan: '{raw_path}'.")
    return resolved


def build_add_item_payload(
    draft: ProductPublishInput,
    *,
    image_ids: list[str],
    category_id: int,
    logistic_ids: list[int],
    brand_id: int,
    brand_name: str,
    attributes: list[dict[str, Any]],
    item_status: str,
) -> dict[str, Any]:
    """Susun payload standar Shopee API v2.product.add_item."""
    if not image_ids:
        raise ProductPublishValidationError("Minimal 1 gambar produk wajib tersedia.")
    if category_id <= 0:
        raise ProductPublishValidationError(
            "category_id belum ditentukan (isi di input, template kategori, atau DEFAULT_PRODUCT_CATEGORY_ID)."
        )
    if not logistic_ids:
        raise ProductPublishValidationError(
            "Minimal 1 channel logistik aktif wajib tersedia untuk upload produk Shopee."
        )
    normalized_status = item_status.upper()
    if normalized_status not in ALLOWED_ITEM_STATUSES:
        raise ProductPublishValidationError(
            f"item_status tidak valid: '{item_status}'. Gunakan 'UNLIST' atau 'NORMAL'."
        )

    payload: dict[str, Any] = {
        "original_price": float(draft.selling_price_idr),
        "description": draft.description.strip(),
        "weight": round(float(draft.weight_kg), 3),
        "item_name": draft.product_name.strip(),
        "item_status": normalized_status,
        "category_id": int(category_id),
        "seller_stock": [{"stock": int(draft.stock)}],
        "image": {"image_id_list": list(image_ids[:9])},
        "logistic_info": [
            {"enabled": True, "logistic_id": int(lid)}
            for lid in dict.fromkeys(logistic_ids)
        ],
        "brand": {
            "brand_id": int(brand_id),
            "original_brand_name": brand_name or "NoBrand",
        },
        "condition": "NEW",
    }
    if draft.sku_code.strip():
        payload["item_sku"] = draft.sku_code.strip()
    if attributes:
        payload["attribute_list"] = attributes
    return payload


def build_tier_variation_payload(
    tiers: list[ProductTierInput],
    variants: list[ProductVariantInput],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Bangun payload tier_variation & model untuk v2.product.init_tier_variation."""
    if not tiers or not variants:
        raise ProductPublishValidationError(
            "Tiers dan variants harus sama-sama diisi untuk produk bervarian."
        )
    if len(tiers) > 2:
        raise ProductPublishValidationError("Shopee mendukung maksimal 2 level tier varian.")

    tier_variation: list[dict[str, Any]] = []
    option_maps: list[dict[str, int]] = []
    for tier in tiers:
        unique_options = list(dict.fromkeys(opt.strip() for opt in tier.options if opt.strip()))
        if not unique_options:
            raise ProductPublishValidationError(f"Tier '{tier.name}' tidak memiliki opsi valid.")
        tier_variation.append(
            {
                "name": tier.name.strip(),
                "option_list": [{"option": opt} for opt in unique_options],
            }
        )
        option_maps.append({opt: idx for idx, opt in enumerate(unique_options)})

    models: list[dict[str, Any]] = []
    seen_indexes: set[tuple[int, ...]] = set()
    for variant in variants:
        if len(variant.tier_values) != len(tiers):
            raise ProductPublishValidationError(
                f"Varian {variant.tier_values} harus memiliki {len(tiers)} nilai tier."
            )
        tier_index: list[int] = []
        for idx, raw_val in enumerate(variant.tier_values):
            val = raw_val.strip()
            if val not in option_maps[idx]:
                raise ProductPublishValidationError(
                    f"Nilai varian '{val}' tidak ditemukan di tier '{tiers[idx].name}'."
                )
            tier_index.append(option_maps[idx][val])
        index_key = tuple(tier_index)
        if index_key in seen_indexes:
            raise ProductPublishValidationError(
                f"Kombinasi varian duplikat terdeteksi: {variant.tier_values}."
            )
        seen_indexes.add(index_key)

        model_entry: dict[str, Any] = {
            "tier_index": tier_index,
            "original_price": float(variant.selling_price_idr),
            "seller_stock": [{"stock": int(variant.stock)}],
        }
        if variant.sku_code.strip():
            model_entry["model_sku"] = variant.sku_code.strip()
        models.append(model_entry)

    return tier_variation, models


def parse_products_csv(
    csv_text: str,
    *,
    default_status: Literal["UNLIST", "NORMAL"] = "UNLIST",
) -> list[ProductPublishInput]:
    """Parse teks CSV batch menjadi daftar ProductPublishInput.

    Kolom inti:
        product_name, description, hpp_idr, selling_price_idr, stock, weight_kg
    Kolom opsional:
        category_id, template_key, sku_code, item_status, image_paths (pisah ';'),
        image_ids (pisah ';'), tier_name, variant_options (pisah ';'),
        variant_prices (pisah ';'), variant_stocks (pisah ';'), variant_hpps (pisah ';'),
        variant_skus (pisah ';'), allow_low_margin
    """
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    drafts: list[ProductPublishInput] = []

    for row_num, raw_row in enumerate(reader, start=2):
        row = {
            (k or "").strip().lower(): (v or "").strip()
            for k, v in raw_row.items()
            if k is not None
        }
        if not any(row.values()):
            continue

        try:
            hpp_idr = float(row.get("hpp_idr") or 0.0)
            selling_price = float(row["selling_price_idr"])
            stock = int(row.get("stock") or 10)
            weight_kg = float(row.get("weight_kg") or 0.25)
        except (KeyError, ValueError) as exc:
            raise ProductPublishValidationError(
                f"Baris CSV #{row_num} tidak valid pada kolom angka/wajib: {exc}"
            ) from exc

        cat_raw = row.get("category_id", "")
        category_id = int(cat_raw) if cat_raw.isdigit() and int(cat_raw) > 0 else None

        status_raw = (row.get("item_status") or default_status).upper()
        item_status: Literal["UNLIST", "NORMAL"] = (
            "NORMAL" if status_raw == "NORMAL" else "UNLIST"
        )

        image_paths = [p.strip() for p in row.get("image_paths", "").split(";") if p.strip()]
        image_ids = [i.strip() for i in row.get("image_ids", "").split(";") if i.strip()]
        logistic_ids = [
            int(tok.strip())
            for tok in row.get("logistic_ids", "").split(";")
            if tok.strip().isdigit()
        ]

        tiers: list[ProductTierInput] = []
        variants: list[ProductVariantInput] = []
        tier_name = row.get("tier_name", "")
        variant_opts = [
            o.strip() for o in row.get("variant_options", "").split(";") if o.strip()
        ]
        if tier_name and variant_opts:
            tiers.append(ProductTierInput(name=tier_name, options=variant_opts))
            v_prices = [p.strip() for p in row.get("variant_prices", "").split(";") if p.strip()]
            v_stocks = [s.strip() for s in row.get("variant_stocks", "").split(";") if s.strip()]
            v_hpps = [h.strip() for h in row.get("variant_hpps", "").split(";") if h.strip()]
            v_skus = [k.strip() for k in row.get("variant_skus", "").split(";") if k.strip()]

            for idx, opt in enumerate(variant_opts):
                v_price = float(v_prices[idx]) if idx < len(v_prices) else selling_price
                v_stock = int(v_stocks[idx]) if idx < len(v_stocks) else stock
                v_hpp = float(v_hpps[idx]) if idx < len(v_hpps) else hpp_idr
                v_sku = v_skus[idx] if idx < len(v_skus) else (
                    f"{row.get('sku_code', '')}-{opt}".strip("-")
                )
                variants.append(
                    ProductVariantInput(
                        tier_values=[opt],
                        sku_code=v_sku,
                        hpp_idr=v_hpp,
                        selling_price_idr=v_price,
                        stock=v_stock,
                    )
                )

        allow_low_margin = row.get("allow_low_margin", "").lower() in {"true", "1", "yes"}

        drafts.append(
            ProductPublishInput(
                product_name=row.get("product_name", ""),
                description=row.get("description", ""),
                hpp_idr=hpp_idr,
                selling_price_idr=selling_price,
                stock=stock,
                weight_kg=weight_kg,
                category_id=category_id,
                template_key=row.get("template_key", ""),
                sku_code=row.get("sku_code", ""),
                item_status=item_status,
                image_paths=image_paths,
                image_ids=image_ids,
                logistic_ids=logistic_ids,
                tiers=tiers,
                variants=variants,
                allow_low_margin=allow_low_margin,
            )
        )

    return drafts


async def fetch_publish_metadata(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    category_id: Optional[int] = None,
    shop_id: Optional[int] = None,
) -> dict[str, Any]:
    """Ambil channel logistik aktif, template lokal, dan (opsional) atribut wajib kategori."""
    target_shop_id = shop_id or settings.shopee_shop_id
    access_token = await token_manager.get_valid_access_token(session, target_shop_id)

    logistics_resp = await client.get_logistics_channel_list(
        access_token=access_token,
        shop_id=target_shop_id,
    )
    raw_channels = logistics_resp.get("response", {}).get("logistics_channel_list", [])
    enabled_channels = [
        {
            "logistics_channel_id": int(ch["logistics_channel_id"]),
            "logistics_channel_name": ch.get("logistics_channel_name", ""),
            "enabled": bool(ch.get("enabled")),
        }
        for ch in raw_channels
        if ch.get("enabled") and ch.get("logistics_channel_id")
    ]

    templates_path = Path(settings.product_templates_path)
    if not templates_path.is_absolute():
        templates_path = PROJECT_ROOT / templates_path
    templates = load_category_templates(templates_path)

    result: dict[str, Any] = {
        "shop_id": target_shop_id,
        "default_product_status": settings.default_product_status,
        "default_product_category_id": settings.default_product_category_id,
        "enabled_logistics": enabled_channels,
        "templates": list(templates.keys()),
    }

    if category_id and category_id > 0:
        attr_resp = await client.get_attributes(
            access_token=access_token,
            shop_id=target_shop_id,
            category_id=category_id,
        )
        raw_attrs = attr_resp.get("response", {}).get("attribute_list", [])
        result["mandatory_attributes"] = [
            {
                "attribute_id": a.get("attribute_id"),
                "display_attribute_name": a.get("display_attribute_name")
                or a.get("original_attribute_name", ""),
                "input_type": a.get("input_type"),
                "is_mandatory": bool(a.get("is_mandatory")),
            }
            for a in raw_attrs
            if a.get("is_mandatory")
        ]

    return result


async def publish_single_product(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    draft: ProductPublishInput,
    *,
    image_blobs: Optional[list[tuple[str, bytes]]] = None,
    allowed_file_root: Optional[Path] = None,
    shop_id: Optional[int] = None,
) -> ProductPublishResult:
    """Validasi, unggah gambar, buat produk (+ varian opsional), dan simpan HPP otomatis."""
    target_shop_id = shop_id or settings.shopee_shop_id
    file_root = allowed_file_root or PROJECT_ROOT

    # 1. Resolusi template kategori (jika dipakai)
    templates_path = Path(settings.product_templates_path)
    if not templates_path.is_absolute():
        templates_path = PROJECT_ROOT / templates_path
    templates = load_category_templates(templates_path)
    tpl = templates.get(draft.template_key.strip(), {}) if draft.template_key.strip() else {}

    category_id = int(
        draft.category_id
        or tpl.get("category_id")
        or settings.default_product_category_id
        or 0
    )
    brand_id = int(draft.brand_id or tpl.get("brand_id") or 0)
    brand_name = draft.brand_name if draft.brand_name != "NoBrand" else str(tpl.get("brand_name") or "NoBrand")
    attributes = draft.attributes or list(tpl.get("attributes") or [])

    # 2. Validasi Margin Guard (induk + seluruh varian)
    is_safe, est_margin = validate_product_margin(
        hpp_idr=draft.hpp_idr,
        selling_price_idr=draft.selling_price_idr,
        min_safe_margin_pct=settings.min_safe_margin_pct,
    )
    if not is_safe and not draft.allow_low_margin:
        raise ProductPublishValidationError(
            f"Ditolak Margin Guard: estimasi margin bersih produk '{draft.product_name}' "
            f"adalah {est_margin}% (< batas aman {settings.min_safe_margin_pct}%). "
            "Naikkan harga jual atau set allow_low_margin=true."
        )
    for variant in draft.variants:
        v_safe, v_margin = validate_product_margin(
            hpp_idr=variant.hpp_idr,
            selling_price_idr=variant.selling_price_idr,
            min_safe_margin_pct=settings.min_safe_margin_pct,
        )
        if not v_safe and not draft.allow_low_margin:
            raise ProductPublishValidationError(
                f"Ditolak Margin Guard: estimasi margin varian {variant.tier_values} "
                f"adalah {v_margin}% (< batas aman {settings.min_safe_margin_pct}%)."
            )

    # Validasi struktur varian lebih awal sebelum memanggil API Shopee
    tier_payload: Optional[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = None
    if draft.tiers or draft.variants:
        tier_payload = build_tier_variation_payload(draft.tiers, draft.variants)

    # 3. Validasi seluruh gambar lokal & blob sebelum mengunggah apa pun
    validated_uploads: list[tuple[str, bytes, str]] = []
    for raw_img_path in draft.image_paths:
        safe_path = resolve_safe_local_path(raw_img_path, file_root)
        img_bytes = safe_path.read_bytes()
        mime = validate_image_file(img_bytes, safe_path.name)
        validated_uploads.append((safe_path.name, img_bytes, mime))

    for filename, img_bytes in image_blobs or []:
        mime = validate_image_file(img_bytes, filename)
        validated_uploads.append((filename, img_bytes, mime))

    if not validated_uploads and not draft.image_ids:
        raise ProductPublishValidationError(
            "Minimal 1 gambar (image_paths, image_ids, atau foto upload) wajib disertakan."
        )

    access_token = await token_manager.get_valid_access_token(session, target_shop_id)

    # 4. Resolusi channel logistik aktif
    logistic_ids = (
        list(draft.logistic_ids)
        or [int(x) for x in (tpl.get("logistic_ids") or [])]
        or settings.default_logistic_id_list
    )
    if not logistic_ids:
        log_resp = await client.get_logistics_channel_list(
            access_token=access_token,
            shop_id=target_shop_id,
        )
        channels = log_resp.get("response", {}).get("logistics_channel_list", [])
        logistic_ids = [
            int(ch["logistics_channel_id"])
            for ch in channels
            if ch.get("enabled") and ch.get("logistics_channel_id")
        ]

    # 5. Unggah gambar ke Shopee Media Space
    uploaded_image_ids = list(draft.image_ids)
    for filename, img_bytes, mime in validated_uploads:
        up_resp = await client.upload_image(
            img_bytes,
            filename,
            content_type=mime,
            scene="normal",
        )
        img_info = up_resp.get("response", {}).get("image_info", {})
        image_id = str(img_info.get("image_id") or "")
        if not image_id:
            raise ProductPublishValidationError(
                f"Shopee tidak mengembalikan image_id untuk gambar '{filename}'."
            )
        uploaded_image_ids.append(image_id)

    # 6. Buat produk via v2.product.add_item
    item_status = draft.item_status or settings.default_product_status
    add_payload = build_add_item_payload(
        draft,
        image_ids=uploaded_image_ids,
        category_id=category_id,
        logistic_ids=logistic_ids,
        brand_id=brand_id,
        brand_name=brand_name,
        attributes=attributes,
        item_status=item_status,
    )
    add_resp = await client.add_item(
        access_token=access_token,
        shop_id=target_shop_id,
        payload=add_payload,
    )
    item_id = int(add_resp.get("response", {}).get("item_id") or 0)
    if item_id <= 0:
        raise ProductPublishValidationError("Shopee tidak mengembalikan item_id valid.")

    # 7. Inisialisasi varian (jika ada) via v2.product.init_tier_variation
    created_model_ids: list[int] = []
    if tier_payload is not None:
        tier_variation, models = tier_payload
        tier_resp = await client.init_tier_variation(
            access_token=access_token,
            shop_id=target_shop_id,
            item_id=item_id,
            tier_variation=tier_variation,
            model=models,
        )
        resp_models = tier_resp.get("response", {}).get("model", [])
        created_model_ids = [
            int(m["model_id"]) for m in resp_models if m.get("model_id") is not None
        ]

    # 8. Simpan otomatis HPP induk & varian ke product_hpp lokal
    hpp_saved = 0
    await upsert_product_hpp(
        session,
        item_id=item_id,
        model_id=0,
        sku_code=draft.sku_code,
        product_name=draft.product_name,
        hpp_idr=draft.hpp_idr,
        selling_price_idr=draft.selling_price_idr,
        boost_priority=draft.boost_priority,
        boost_enabled=draft.boost_enabled,
    )
    hpp_saved += 1

    for idx, variant in enumerate(draft.variants):
        if idx < len(created_model_ids) and created_model_ids[idx] > 0:
            variant_label = " / ".join(variant.tier_values)
            await upsert_product_hpp(
                session,
                item_id=item_id,
                model_id=created_model_ids[idx],
                sku_code=variant.sku_code,
                product_name=f"{draft.product_name} ({variant_label})"[:255],
                hpp_idr=variant.hpp_idr,
                selling_price_idr=variant.selling_price_idr,
                boost_priority=draft.boost_priority,
                boost_enabled=False,
            )
            hpp_saved += 1

    logger.info(
        "Produk baru berhasil di-upload shop_id=%s item_id=%s status=%s models=%s hpp_saved=%d",
        target_shop_id,
        item_id,
        item_status,
        created_model_ids,
        hpp_saved,
    )
    return ProductPublishResult(
        shop_id=target_shop_id,
        item_id=item_id,
        item_status=item_status,
        product_name=draft.product_name,
        image_ids=uploaded_image_ids,
        model_ids=created_model_ids,
        estimated_margin_pct=est_margin,
        hpp_saved_count=hpp_saved,
    )


async def publish_products_from_csv(
    session: AsyncSession,
    settings: Settings,
    client: ShopeeClient,
    token_manager: TokenManager,
    *,
    csv_text: str,
    allowed_file_root: Optional[Path] = None,
    shop_id: Optional[int] = None,
) -> BatchPublishResult:
    """Upload batch produk dari CSV secara tangguh (error per baris diisolasi)."""
    default_status: Literal["UNLIST", "NORMAL"] = (
        "NORMAL" if settings.default_product_status.upper() == "NORMAL" else "UNLIST"
    )
    drafts = parse_products_csv(csv_text, default_status=default_status)

    result = BatchPublishResult(
        total_rows=len(drafts),
        succeeded_count=0,
        failed_count=0,
    )
    for idx, draft in enumerate(drafts, start=1):
        try:
            pub = await publish_single_product(
                session,
                settings,
                client,
                token_manager,
                draft,
                allowed_file_root=allowed_file_root,
                shop_id=shop_id,
            )
            result.succeeded.append(pub.__dict__)
            result.succeeded_count += 1
        except Exception as exc:
            logger.warning("Batch upload baris #%d (%s) gagal: %s", idx, draft.product_name, exc)
            result.failed.append(
                {
                    "row_index": idx,
                    "product_name": draft.product_name,
                    "error": str(exc),
                }
            )
            result.failed_count += 1

    return result
