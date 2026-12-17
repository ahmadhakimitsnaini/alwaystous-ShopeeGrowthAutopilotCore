# Changelog

Seluruh perubahan penting pada **AlwaysToUs — Shopee Growth Autopilot Core** dicatat di dokumen ini mengikuti format [Keep a Changelog](https://keepachangelog.com/id/1.1.0/) dan [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- **Alembic Database Migrations (`T-08`):** Konfigurasi async Alembic (`alembic.ini`, `alembic/env.py`) dan migrasi awal `0001_initial_phase1` untuk seluruh 6 tabel Fase 1 (kompatibel SQLite async & PostgreSQL 16).
- **Production Readiness (`T-10`):** Entrypoint container `scripts/entrypoint.sh` untuk menjalankan `alembic upgrade head` otomatis pada service `api`, healthcheck container API di `docker-compose.yml`, serta panduan go-live VPS di `docs/DEPLOYMENT.md`.
- **Telegram Interactive Controls (`T-06`, `T-07`):**
  - Persetujuan promo reaktif semi-otomatis via *Inline Keyboard* (`✅ Setuju Aktifkan Voucher` / `❌ Abaikan`) dengan aksi idempoten `activate_recommended_promo()` & `dismiss_recommended_promo()`.
  - Perintah `/sync_products` dan suite pengujian mock penuh (`tests/test_telegram_bot.py`) tanpa membutuhkan token bot asli.
- **Catalog Sync & Unified Local Runner (`T-04`, `T-05`):**
  - Modul `app/modules/catalog_sync.py` untuk sinkronisasi katalog Shopee tanpa menimpa HPP lama serta deteksi stok menipis (`<= LOW_STOCK_THRESHOLD`) pada API dan webhook `code=3`.
  - Runner lokal tunggal (`python -m app.local_runner`) yang menggabungkan FastAPI + APScheduler (Auto-Boost 4 jam, Cek Promo 6 jam, Digest Profit 21:00 WIB) + Telegram Bot opsional.

### Security
- **HTTP Log Redaction (`T-01`):** Menekan logger `httpx`/`httpcore` ke `WARNING` secara default, menambahkan helper redaksi URL/teks sensitif, dan menyanitasi `ShopeeAPIError` dari kebocoran `access_token`/`sign`/`partner_key`.
- **Admin API Isolation (`T-02`):** Proteksi header `X-API-Key` (*constant-time*, *fail-closed*) pada seluruh endpoint `/api/*` dan `/oauth/authorize-url` sambil mempertahankan `/health`, `/oauth/callback`, dan `/webhooks/shopee` tetap publik.
- **Distributed Token Refresh Lock (`T-03`):** Dukungan Redis distributed lock (`lock:shopee:token:{shop_id}`, TTL 30s) dengan *double-checked locking* dan fallback aman ke `asyncio.Lock` lokal.

## [0.1.0] - 2026-12-18

### Added
- Fondasi integrasi Shopee Open Platform API v2 (`app/core/`), 6 model SQLAlchemy 2.0 async, modul awal Auto-Boost, Radar Profit, Promo Reaktif, Telegram Bot, ARQ Worker, dan GitHub Actions CI.
- Dokumentasi spesifikasi produk (`PRD.md`), arsitektur & ADRs (`ARCHITECTURE.md`), dan roadmap eksekusi (`todos.md`).
