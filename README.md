# AlwaysToUs — Shopee Growth Autopilot Core

Sistem backend modular untuk mengintegrasikan **Shopee Open Platform API v2** dengan toko Shopee **AlwaysToUs**, fokus pada pertumbuhan toko rintisan menuju **10 order/hari** dan otomatisasi harian via **Telegram Bot**.

## Arsitektur & Fitur Fase 1 (MVP)
- **Core Layer (`app/core/`):**
  - `security.py`: Generator tanda tangan **HMAC-SHA256** (Public/Shop API), verifikasi Webhook **constant-time** (`url|raw_body`), dan enkripsi token **at-rest** (Fernet AES-CBC+HMAC).
  - `shopee_client.py`: Async HTTP client (`httpx`) dengan signing otomatis, *timeout*, dan *error handling*.
  - `token_manager.py`: OAuth 2.0 URL builder, pertukaran `code -> token`, dan *auto-refresh* aman dari *race condition* (async lock / Redis lock).
  - `webhook_router.py`: Endpoint `POST /webhooks/shopee` terverifikasi yang segera membalas `200 OK` (< 3 detik) dan mendelegasikan pemrosesan secara asinkron.
- **Modul Bisnis Fase 1 (`app/modules/`):**
  - `boost_scheduler.py`: Auto-Boost hingga 5 SKU unggulan setiap 4 jam (`v2.product.boost_item`).
  - `profit_radar.py`: Sinkronisasi pesanan (`Order` + `Escrow`) terhadap tabel HPP modal untuk menghitung laba bersih & margin riil per transaksi.
  - `reactive_promo.py`: Deteksi toko "dingin" (24–48 jam tanpa order) + rekomendasi/aktivasi *micro-voucher* sesuai batas margin aman + tombol darurat `/promo_off`.
  - `catalog_sync.py`: Sinkronisasi katalog produk otomatis (tanpa menimpa HPP lama) & peringatan stok menipis (*Low-Stock Alert*).
  - `product_publisher.py`: Otomatisasi upload produk baru ke Shopee (default aman `UNLIST` / draf, dukungan varian, *Margin Guard*, template kategori, batch CSV, & auto-simpan HPP).
  - `telegram_bot.py`: Notifikasi instan & perintah interaktif (`/status`, `/sync_products`, `/upload_help`, `/boost`, `/profit`, `/hpp`, `/promo_check`, `/promo_off`, serta upload foto langsung dengan konfirmasi *Inline Keyboard*).
- **Siap Fase 2 & Fase 3:** Struktur modul sudah disiapkan untuk menempelkan `experiment_lab.py` (Fase 2) dan `ai_concierge.py` (Fase 3) tanpa mengubah inti integrasi.

---

## Cara Menjalankan di Lokal (Mode Sandbox)

### 1. Konfigurasi Environment
Salin `.env.example` menjadi `.env`, lalu isi kredensial Sandbox Shopee Open Platform dan token Bot Telegram Anda:
```bash
cp .env.example .env
```
Generate kunci enkripsi token (`TOKEN_ENCRYPTION_KEY`) sekali saja:
```bash
.venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 2. Jalankan Server Lokal
Untuk menjalankan **FastAPI + APScheduler (Auto-Boost 4 jam, Cek Promo 6 jam, Ringkasan Profit 21:00 WIB) + Telegram Bot (opsional)** sekaligus dalam satu perintah:
```bash
.venv/bin/python -m app.local_runner
```
*(Jika `TELEGRAM_BOT_TOKEN` belum diisi, runner tetap menyalakan server API & scheduler tanpa error.)*

Atau jalankan server FastAPI saja (mode pengembangan dengan auto-reload):
```bash
.venv/bin/uvicorn app.main:app --reload --port 8000
```
- Health check (publik): `http://127.0.0.1:8000/health`
- OAuth link generator (wajib header `X-API-Key`): `http://127.0.0.1:8000/oauth/authorize-url`
- OAuth callback (publik): `http://127.0.0.1:8000/oauth/callback`
- Shopee Webhook (publik, verifikasi HMAC): `POST http://127.0.0.1:8000/webhooks/shopee`
- Sync katalog & stok menipis (wajib header `X-API-Key`): `POST /api/products/sync`, `GET /api/products/low-stock`
- Otomatisasi upload produk baru (wajib header `X-API-Key`): `GET /api/products/publish-metadata`, `POST /api/products/publish`, `POST /api/products/publish-csv` (salin `config/product_templates.example.json` → `config/product_templates.json` untuk template kategori)
- Swagger API Docs: `http://127.0.0.1:8000/docs`

### 3. Ekspos HTTPS Lokal untuk Sandbox Webhook
Gunakan Cloudflare Tunnel atau ngrok agar Sandbox Shopee bisa mengakses `https://<domain-anda>/webhooks/shopee`:
```bash
cloudflared tunnel --url http://127.0.0.1:8000
```

### 4. Jalankan Worker & Scheduler (Opsional dengan Redis)
```bash
.venv/bin/arq app.worker.WorkerSettings
```
Untuk menjalankan API, worker, PostgreSQL, Redis, Telegram dan Caddy dengan Docker, isi `POSTGRES_PASSWORD` di `.env` terlebih dahulu. Lihat [panduan deployment](docs/DEPLOYMENT.md) untuk konfigurasi dan smoke test.
```bash
docker compose up -d --build
```

### 5. Jalankan Pengujian Otomatis
```bash
.venv/bin/pytest -v
```
