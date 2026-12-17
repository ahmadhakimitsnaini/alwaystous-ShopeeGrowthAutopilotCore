# System Architecture & ADRs (`ARCHITECTURE.md`)
## AlwaysToUs — Shopee Growth Autopilot Core

Dokumen ini menjelaskan **arsitektur teknis**, **batas modul**, **alur data & kriptografi**, **strategi deployment**, serta **Architecture Decision Records (ADRs)** yang mendasari pengembangan [AlwaysToUs](./README.md) dari Fase 1 (MVP) hingga Fase 3 (AI Concierge).

Referensi terkait: [PRD.md](./PRD.md) | [todos.md](./todos.md) | [README.md](./README.md)

---

## 1. Gaya & Prinsip Arsitektur

Sistem ini dibangun dengan pola **Modular Monolith (Event-Driven + Scheduled)** berbasiskan Python *async* penuh:
1. **Pemisahan Ketat *Core* vs *Business Plug-ins*:** Lapisan integrasi Shopee (`app/core/`) hanya bertanggung jawab atas autentikasi, penandatanganan kriptografi, transport HTTP, dan penerimaan webhook—terpisah dari modul pertumbuhan bisnis (`app/modules/`).
2. **Async-First & Fast-Ack Webhook:** Seluruh I/O (`httpx`, `SQLAlchemy Async`, `aiogram`, `ARQ`) bersifat *non-blocking* agar endpoint webhook selalu membalas `< 500 ms` (jauh di bawah SLA keras Shopee `3 detik`).
3. **Pure Logic Testability:** Perhitungan bisnis kritis (margin promo, laba bersih order, pembuatan signature) ditulis sebagai fungsi murni deterministik agar dapat diuji tanpa koneksi jaringan maupun kredensial rahasia.
4. **Defense-in-Depth Security:** Setiap lapisan (transport TLS, tanda tangan HMAC-SHA256, enkripsi token *at-rest*, isolasi admin API Key, dan filter `chat_id` Telegram) memiliki proteksi independen.
5. **Evolutionary Architecture (Fase 1 → 3):** Modul Fase 2 (*Experiment Lab*) dan Fase 3 (*AI Concierge*) menempel di atas *Core Layer* dan database yang sama tanpa merombak fondasi.

---

## 2. Topologi Sistem Tingkat Tinggi

```mermaid
flowchart LR
    Shopee["Shopee Open Platform API v2"]
    Admin["Pemilik Toko via Telegram"]

    subgraph Edge["Ingress HTTPS / TLS"]
        Proxy["Lokal: Cloudflare Tunnel HTTP/2\nProduksi: Caddy 2 Auto-TLS"]
    end

    subgraph App["AlwaysToUs Modular Monolith"]
        FastAPI["FastAPI Server\nOAuth | Webhook | Admin REST"]
        Core["Core Layer\nSecurity | ShopeeClient | TokenManager"]
        Queue["Async Queue & Scheduler\nLokal: BackgroundTasks + APScheduler\nProduksi: Redis 7 + ARQ Worker"]
        Phase1["Modul Fase 1\nAuto-Boost | Profit Radar\nReactive Promo | Catalog Sync | Bot"]
        Future["Plug-in Fase 2 & 3\nExperiment Lab | AI Concierge"]
    end

    DB[("Relational DB\nLokal: SQLite Async\nProduksi: PostgreSQL 16")]

    Shopee -- "HTTPS POST Webhook" --> Proxy --> FastAPI
    FastAPI -- "200 OK Empty Body" --> Shopee
    FastAPI --> Core
    FastAPI --> Queue
    Queue --> Phase1
    Queue -. "Ekstensi Modular" .-> Future
    Phase1 --> Core
    Future -. "Pakai Core" .-> Core
    Core -- "Signed REST API v2" --> Shopee
    Phase1 <--> DB
    Core <--> DB
    Admin <--> Phase1
```

---

## 3. Batas Lapisan & Aturan Ketergantungan (*Module Boundaries*)

```text
app/
├── config.py                  # Single source of truth konfigurasi (Pydantic Settings)
├── main.py                    # Composition root FastAPI (REST + OAuth + Webhook)
├── worker.py                  # Composition root Produksi (ARQ Worker + Cron)
├── local_runner.py            # [Sprint 2A] Composition root Lokal (FastAPI + APScheduler + Bot)
├── core/                      # Lapisan Fondasi (TIDAK bergantung pada logika bisnis)
│   ├── security.py            # HMAC-SHA256, constant-time verify, TokenCipher (Fernet), X-API-Key
│   ├── shopee_client.py       # Async HTTP wrapper & signing untuk Shopee API v2
│   ├── token_manager.py       # OAuth lifecycle, enkripsi token, & distributed lock refresh
│   └── webhook_router.py      # Verifikasi raw body -> 200 OK kosong -> enqueue async job
├── db/                        # Lapisan Persistensi
│   ├── models.py              # Entitas SQLAlchemy 2.0 (isolated per shop_id)
│   └── session.py             # AsyncEngine & AsyncSession factory
└── modules/                   # Lapisan Fitur Bisnis (plug-and-play)
    ├── boost_scheduler.py     # [Fase 1] Auto-Boost maks 5 SKU per 4 jam
    ├── profit_radar.py        # [Fase 1] Sinkron Order + Escrow vs tabel HPP
    ├── reactive_promo.py      # [Fase 1] Cold-shop detector + Margin Guard + Micro-Voucher
    ├── catalog_sync.py        # [Fase 1 / Sprint 2A] Sync SKU otomatis & Low-Stock Alert
    ├── telegram_bot.py        # [Fase 1] Notifier + Bot interaktif + Inline Keyboard
    ├── webhook_processor.py   # [Fase 1] Router event asinkron (code 2, 3, 5, ...)
    ├── experiment_lab.py      # [Fase 2] Rotasi listing/diskon terjadwal & evaluasi varian
    └── ai_concierge.py        # [Fase 3] Asisten chat LLM grounded + Human-in-the-Loop
```

**Aturan Arah Ketergantungan (*Dependency Rule*):**
* `app/modules/*` **boleh** mengimpor `app/core/*`, `app/db/*`, dan `app/config.py`.
* `app/core/*` **dilarang** mengimpor `app/modules/*` secara langsung (pengecualian tunggal: *lazy dispatch* event pada `webhook_router.py` untuk menjembatani antrean lokal tanpa Redis).
* Fungsi logika murni (`calculate_order_profit`, `evaluate_margin_safety`, `verify_webhook_signature`) **dilarang** bergantung pada `AsyncSession` atau `httpx` agar pengujian unit tetap instan dan deterministik.

---

## 4. Alur Interaksi Utama (*Sequence Diagrams*)

### 4.1. Siklus OAuth & *Auto-Refresh Token* (Anti Race Condition)

```mermaid
sequenceDiagram
    participant Worker as Worker / API Handler
    participant TM as TokenManager
    participant Lock as Lock (Redis / asyncio)
    participant DB as Database (shop_credentials)
    participant Shopee as Shopee OAuth API v2

    Worker->>TM: get_valid_access_token(shop_id)
    TM->>DB: SELECT shop_credentials WHERE shop_id
    alt Sisa masa token > 15 menit
        TM-->>Worker: Dekripsi (Fernet) -> access_token
    else Sisa masa token <= 15 menit
        TM->>Lock: Acquire lock:shopee:token:{shop_id}
        TM->>DB: Re-read credential (double-checked lock)
        alt Masih perlu refresh
            TM->>Shopee: POST /api/v2/auth/access_token/get (HMAC-SHA256)
            Shopee-->>TM: access_token baru + refresh_token baru
            TM->>DB: Enkripsi Fernet -> UPDATE shop_credentials
        end
        TM->>Lock: Release lock
        TM-->>Worker: access_token valid
    end
```

### 4.2. Penerimaan Push Webhook & Sinkronisasi Radar Profit (`< 3s` SLA)

```mermaid
sequenceDiagram
    participant Shopee as Shopee Push Server
    participant Router as webhook_router.py
    participant DB as Database
    participant Queue as ARQ / BackgroundTasks
    participant Proc as webhook_processor.py
    participant TG as Telegram Admin

    Shopee->>Router: POST /webhooks/shopee (Header Authorization + raw JSON)
    Router->>Router: Verify HMAC-SHA256(SHOPEE_PUSH_PARTNER_KEY, url|raw_body)
    alt Signature tidak valid
        Router-->>Shopee: 401 Unauthorized
    else code == 0 (Verify Ping)
        Router-->>Shopee: 200 OK (Empty Body, < 50ms)
    else Event Nyata (mis. code == 3 Order Update)
        Router->>DB: INSERT webhook_events (processed=false)
        Router->>Queue: Enqueue process_webhook_event(event_id, payload)
        Router-->>Shopee: 200 OK (Empty Body, < 500ms)
        Queue->>Proc: Eksekusi asinkron
        Proc->>Shopee: GET order_detail + GET escrow_detail
        Proc->>DB: Hitung & UPSERT order_profit_records (Escrow - HPP)
        Proc->>DB: UPDATE webhook_events SET processed=true
        Proc->>TG: Kirim notifikasi order, laba bersih, & low-stock alert
    end
```

### 4.3. Alur Promo Reaktif Semi-Otomatis (*Margin Guard* + Persetujuan Telegram)

```mermaid
sequenceDiagram
    participant Cron as Scheduler (6-Jam)
    participant Promo as reactive_promo.py
    participant DB as Database
    participant TG as Telegram Bot
    participant Shopee as Shopee Voucher API

    Cron->>Promo: evaluate_and_maybe_launch_reactive_promo()
    Promo->>DB: Cek jam sejak order terakhir & promo aktif
    alt Toko dingin (>= 36 jam) & tidak ada promo aktif
        Promo->>DB: Baca product_hpp (HPP & harga jual)
        Promo->>Promo: Hitung Margin Guard (estimasi margin >= 15%)
        alt Margin aman
            Promo->>DB: INSERT promo_runs (status=recommended)
            Promo->>TG: Kirim kartu promo + tombol [Setuju Aktifkan] / [Abaikan]
            TG->>Promo: Admin klik [Setuju Aktifkan]
            Promo->>Shopee: POST /api/v2/voucher/add_voucher
            Shopee-->>Promo: voucher_id
            Promo->>DB: UPDATE promo_runs SET status=active, voucher_id
            Promo->>TG: Konfirmasi voucher aktif (+ opsi darurat /promo_off)
        else Margin tidak aman
            Promo->>TG: Peringatan Margin Guard menolak promo
        end
    end
```

---

## 5. Arsitektur Data (*Entity-Relationship Diagram*)

```mermaid
erDiagram
    SHOP_CREDENTIALS {
        int id PK
        bigint shop_id UK
        string shop_name
        text access_token_enc
        text refresh_token_enc
        datetime access_token_expires_at
        datetime refresh_token_expires_at
    }

    PRODUCT_HPP {
        int id PK
        bigint item_id
        bigint model_id
        string sku_code
        string product_name
        float hpp_idr
        float selling_price_idr
        int boost_priority
        bool boost_enabled
    }

    ORDER_PROFIT_RECORDS {
        int id PK
        string order_sn UK
        bigint shop_id
        string order_status
        datetime order_created_at
        float gross_amount_idr
        float escrow_amount_idr
        float shopee_fees_idr
        float total_hpp_idr
        float net_profit_idr
        float margin_pct
        bool hpp_missing
        json items_json
    }

    BOOST_LOGS {
        int id PK
        bigint shop_id
        json requested_item_ids
        json success_item_ids
        json failed_items
        datetime executed_at
    }

    PROMO_RUNS {
        int id PK
        bigint shop_id
        bigint voucher_id
        string voucher_code
        string status
        float discount_pct
        int min_basket_idr
        float estimated_margin_after_pct
        datetime starts_at
        datetime ends_at
    }

    WEBHOOK_EVENTS {
        int id PK
        int code
        bigint shop_id
        bigint event_timestamp
        json payload
        bool processed
        text error_message
        datetime received_at
    }

    SHOP_CREDENTIALS ||--o{ ORDER_PROFIT_RECORDS : "shop_id"
    SHOP_CREDENTIALS ||--o{ BOOST_LOGS : "shop_id"
    SHOP_CREDENTIALS ||--o{ PROMO_RUNS : "shop_id"
    SHOP_CREDENTIALS ||--o{ WEBHOOK_EVENTS : "shop_id"
```

**Catatan Evolusi Skema:**
* Migrasi skema dikelola secara terversi melalui **Alembic** (Sprint 3, `T-08`) agar transisi SQLite → PostgreSQL 16 dan penambahan tabel Fase 2 (`listing_experiments`, `experiment_snapshots`) serta Fase 3 (`chat_sessions`, `chat_draft_logs`) berjalan tanpa kehilangan data.

---

## 6. Arsitektur Keamanan & Model Ancaman (*Threat Model*)

### 6.1. Pemisahan Domain Kunci Rahasia
| Kunci di `.env` | Fungsi Tunggal | Dampak jika Bocor / Mitigasi |
| :--- | :--- | :--- |
| `SHOPEE_PARTNER_KEY` | Menandatangani panggilan REST API keluar (`sign`) | Jangan pernah di-log atau dikirim ke frontend; simpan hanya di backend `.env`. |
| `SHOPEE_PUSH_PARTNER_KEY` | Memverifikasi header `Authorization` webhook masuk | Terpisah dari API Key sesuai konfigurasi *Push Mechanism* Console Shopee. |
| `TOKEN_ENCRYPTION_KEY` | Enkripsi Fernet *at-rest* untuk `access_token` & `refresh_token` di DB | Kebocoran file database tidak langsung membuka token OAuth aktif. |
| `ADMIN_API_KEY` *(T-02)* | Autentikasi header `X-API-Key` pada endpoint `/api/*` | Mencegah pihak luar memicu boost, mengubah HPP, atau menghentikan promo lewat URL publik. |
| `TELEGRAM_BOT_TOKEN` & `TELEGRAM_ADMIN_CHAT_ID` | Autentikasi kanal bot & otorisasi eksklusif pemilik toko | Pesan dari `chat_id` lain diabaikan secara diam-diam. |

### 6.2. Matriks Ancaman & Mitigasi

| Ancaman | Lapisan Terdampak | Mitigasi Arsitektural |
| :--- | :--- | :--- |
| **Webhook Spoofing / Tampering** | `webhook_router.py` | Verifikasi HMAC-SHA256 atas *raw bytes* (`url|raw_body`) sebelum parsing JSON; tolak `401`. |
| **Timing Side-Channel Attack** | `security.py` | Perbandingan signature & `X-API-Key` wajib memakai `hmac.compare_digest()`. |
| **Token Leak via Application Logs** | `shopee_client.py` / `main.py` | Suppress logger `httpx`/`httpcore` ke `WARNING` (`T-01`) dan wajib `DEBUG=false` di produksi. |
| **Double Refresh Race Condition** | `token_manager.py` | *Double-checked locking* dengan Redis distributed lock (`T-03`) saat multi-container. |
| **Exposed Admin Endpoints** | `main.py` | Middleware/dependency `X-API-Key` pada seluruh `/api/*` (`T-02`). |
| **Margin Bleed (Promo Rugi)** | `reactive_promo.py` | *Margin Guard* memblokir promo bila estimasi margin `< MIN_SAFE_MARGIN_PCT` + mode semi-otomatis + `/promo_off`. |
| **PII Buyer Exposure** | `models.py` / `ai_concierge.py` | Tidak menyimpan nomor HP/alamat lengkap pembeli di DB maupun mengirimkannya ke prompt LLM. |

---

## 7. Arsitektur Deployment & Resiliensi (*Failure Modes*)

### 7.1. Perbandingan Mode Hybrid

| Aspek | Mode Lokal (Sandbox / Tahap Awal) | Mode Produksi (VPS Linux + Docker Compose) |
| :--- | :--- | :--- |
| **Proses Runtime** | 1 proses terpadu (`local_runner.py`: FastAPI + APScheduler + Bot opsional) | Container terpisah: `api` (Uvicorn) + `worker` (ARQ) |
| **Ingress HTTPS** | `cloudflared tunnel --protocol http2` | **Caddy 2** (sertifikat Let's Encrypt otomatis) |
| **Database** | SQLite async (`data/alwaystous.db`) | **PostgreSQL 16** (volume persisten + `pg_dump` harian) |
| **Queue & Lock** | `BackgroundTasks` + `asyncio.Lock` | **Redis 7 (AOF)** + `ARQ` + Redis Distributed Lock |

### 7.2. Penanganan Kegagalan (*Failure Modes & Recovery*)
* **Server *Downtime* Saat Webhook Dikirim:** Shopee melakukan *retry* bertahap (5 menit, 30 menit, 3 jam). Untuk kehilangan event berkepanjangan, sistem dapat memulihkan histori pesanan via `v2.order.get_order_list` atau `v2.push.get_lost_push_message`.
* **Webhook Duplikat (At-Least-Once Delivery):** `order_profit_records.order_sn` memiliki constraint `UNIQUE`, sehingga pemrosesan ulang pesanan yang sama bersifat **idempoten** (*upsert*).
* **Escrow Belum Tersedia pada Order Baru (`UNPAID`):** `profit_radar.py` menangkap `ShopeeAPIError` secara *graceful*, memakai `gross_amount` sementara, lalu memperbarui angka escrow final ketika webhook perubahan status berikutnya (`READY_TO_SHIP`/`COMPLETED`) tiba.
* **Cold-Start Protection:** Sistem **dilarang** dipasang di platform *serverless* gratis yang *sleep* setelah idle, karena *cold start* > 3 detik memicu timeout dan penonaktifan push Shopee.

---

## 8. Architecture Decision Records (ADRs)

### ADR-001: Memilih Python 3.12 + FastAPI sebagai Stack Tunggal Fase 1–3
* **Status:** Accepted | **Tanggal:** 2026-12-18
* **Konteks:** Sistem dikelola *solo developer* dan akan berevolusi dari integrasi API (Fase 1) ke analitik eksperimen data (Fase 2) dan integrasi LLM (Fase 3). Pada uji lokal macOS `x86_64`, Python 3.14 belum memiliki *prebuilt wheel* lengkap untuk `cryptography`.
* **Keputusan:** Menggunakan **Python 3.12** dan **FastAPI** sebagai satu-satunya stack backend lintas fase.
* **Alternatif yang Dipertimbangkan:**
  * *Node.js / TypeScript:* Kuat di I/O & web UI, tetapi kurang alami untuk analisis statistik eksperimen di Fase 2.
  * *Go:* Sangat hemat memori, tetapi memperlambat iterasi fitur bisnis & integrasi SDK AI untuk *solo developer*.
* **Konsekuensi:** Kecepatan pengembangan tinggi dan nol biaya *context-switching* antar bahasa dari Fase 1 sampai Fase 3; konsumsi RAM tetap ringan (~150–300 MB).

---

### ADR-002: Telegram Bot sebagai Antarmuka Kendali Utama Fase 1 (Tanpa Web UI)
* **Status:** Accepted | **Tanggal:** 2026-12-18
* **Konteks:** Skala toko awal `< 10 SKU` dan `< 5 order/hari`. Membangun frontend web dashboard di awal akan memakan >50% waktu pengerjaan tanpa secara langsung menaikkan omzet.
* **Keputusan:** Menjadikan **Telegram Bot (`aiogram v3`)** dengan *Inline Keyboard* sebagai antarmuka harian, didampingi REST API terproteksi `X-API-Key`. Web Dashboard ditunda sebagai komponen opsional di Fase 2.
* **Alternatif yang Dipertimbangkan:** *Next.js / React Admin Panel sejak Fase 1* — ditolak karena menambah beban maintenance auth, UI, dan hosting sebelum target 10 order/hari tercapai.
* **Konsekuensi:** Waktu rilis MVP terpangkas drastis; pemilik bisa memantau profit, boost, dan menyetujui promo langsung dari HP.

---

### ADR-003: Pemisahan `SHOPEE_PUSH_PARTNER_KEY` & Respons Webhook `200 OK` Body Kosong
* **Status:** Accepted | **Tanggal:** 2026-12-18
* **Konteks:** Hasil uji live Sandbox membuktikan bahwa: (1) Shopee Console dapat menerbitkan **Push Partner Key** berbeda dari **API Partner Key**, dan (2) mekanisme *Verify & Save* mengirim ping `code=0` yang mengharapkan respons `200 OK` dengan **body kosong** dalam `< 3 detik`.
* **Keputusan:** Menambahkan `SHOPEE_PUSH_PARTNER_KEY` terpisah di `Settings` (dengan fallback ke `SHOPEE_PARTNER_KEY` jika kosong) dan mewajibkan `POST /webhooks/shopee` mengembalikan `Response(status_code=200)` tanpa body JSON.
* **Konsekuensi:** Verifikasi webhook lolos 100% (`1 ms` pemrosesan) dan tetap kompatibel untuk akun yang menggunakan kunci sama maupun berbeda.

---

### ADR-004: Strategi Database Hybrid (SQLite Async Lokal → PostgreSQL 16 Produksi)
* **Status:** Accepted | **Tanggal:** 2026-12-18
* **Konteks:** Di tahap Sandbox awal, *setup* lokal harus berjalan instan tanpa wajib menyalakan Docker, tetapi di produksi multi-container membutuhkan ACID concurrency, `JSONB`, dan ketahanan jangka panjang.
* **Keputusan:** Menggunakan **SQLAlchemy 2.0 Async** + **Alembic** dengan driver `aiosqlite` untuk lokal dan `asyncpg` (PostgreSQL 16) untuk produksi, dikendalikan murni lewat `DATABASE_URL`.
* **Konsekuensi:** Nol penulisan ulang kode query saat migrasi ke VPS; tetap wajib menjaga kompatibilitas tipe kolom SQLite/Postgres di migrasi Alembic.

---

### ADR-005: Redis + ARQ untuk Queue, Cron, & Distributed Lock di Produksi
* **Status:** Accepted | **Tanggal:** 2026-12-18
* **Konteks:** Produksi membutuhkan pemrosesan webhook asinkron, jadwal cron 4 jam/6 jam/harian, dan *distributed lock* untuk *refresh token* antar container `api` dan `worker` pada VPS berkapasitas hemat (1–2 GB RAM).
* **Keputusan:** Memilih **Redis 7 + ARQ** untuk produksi dan **APScheduler + BackgroundTasks** untuk mode runner lokal tunggal.
* **Alternatif yang Dipertimbangkan:**
  * *Celery + RabbitMQ:* Terlalu berat untuk 1 VPS kecil dan tidak *async-native* terhadap kode `httpx`/`SQLAlchemy Async`.
  * *Serverless Cron/Lambda:* Berisiko *cold start* > 3 detik yang melanggar SLA Webhook Shopee.
* **Konsekuensi:** Jejak memori sangat kecil (~30 MB Redis) dan 100% selaras dengan ekosistem `asyncio` Python.

---

### ADR-006: Promo Reaktif Semi-Otomatis dengan *Margin Guard* (*Human-in-the-Loop*)
* **Status:** Accepted | **Tanggal:** 2026-12-18
* **Konteks:** Mengaktifkan diskon secara full-otomatis tanpa pengawasan pada toko rintisan berisiko merusak margin jika data HPP belum diperbarui atau terjadi kesalahan konfigurasi.
* **Keputusan:** Menetapkan mode **semi-otomatis** sebagai default (`REACTIVE_PROMO_AUTO_ACTIVATE=false`): sistem menghitung *Margin Guard* (`>= 15%`), lalu mengirim kartu rekomendasi dengan tombol `[✅ Setuju Aktifkan]` / `[❌ Abaikan]` ke Telegram, disertai tombol darurat `/promo_off`.
* **Konsekuensi:** Keamanan finansial toko terjaga penuh sambil tetap meminimalkan usaha manual (cukup 1 ketukan di Telegram untuk menerbitkan voucher di Shopee).
