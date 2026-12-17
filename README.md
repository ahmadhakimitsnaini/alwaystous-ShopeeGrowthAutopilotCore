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
  - `telegram_bot.py`: Notifikasi instan & perintah interaktif (`/status`, `/boost`, `/profit`, `/hpp`, `/promo_check`, `/promo_off`).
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

### 2. Jalankan Server FastAPI
```bash
.venv/bin/uvicorn app.main:app --reload --port 8000
```
- Health check: `http://127.0.0.1:8000/health`
- OAuth link generator: `http://127.0.0.1:8000/oauth/authorize-url`
- OAuth callback: `http://127.0.0.1:8000/oauth/callback`
- Shopee Webhook: `POST http://127.0.0.1:8000/webhooks/shopee`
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
Atau jalankan semua layanan (FastAPI + Worker ARQ + PostgreSQL + Redis + Caddy HTTPS) sekaligus dengan Docker:
```bash
docker compose up -d --build
```

### 5. Jalankan Pengujian Otomatis
```bash
.venv/bin/pytest -v
```
