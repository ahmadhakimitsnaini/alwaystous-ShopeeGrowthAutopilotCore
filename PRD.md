# PRODUCT REQUIREMENTS DOCUMENT (PRD)
## AlwaysToUs — Shopee Growth Autopilot Core (Integrasi Shopee Open Platform API v2)

| Atribut | Detail |
| :--- | :--- |
| **Nama Produk** | AlwaysToUs — Shopee Growth Autopilot Core |
| **Versi Dokumen** | 1.0 (Baseline Pasca-Verifikasi Live Sandbox) |
| **Tanggal** | 18 Desember 2026 |
| **Kategori Aplikasi Shopee** | Seller In-House System (Toko Individu) |
| **Target Toko Awal** | Toko rintisan AlwaysToUs (`< 10 SKU`, `< 5 order/hari` → target `10 order/hari`) |
| **Status Integrasi Saat Ini** | Core OAuth 2.0, Auto-Boost Live, dan Push Webhook Terverifikasi di Sandbox |

---

## 1. Ikhtisar Produk & Tujuan Bisnis (*Objective*)

### 1.1. Latar Belakang & Rumusan Masalah
Mengelola toko Shopee rintisan secara manual melalui Seller Centre oleh *solo seller* menghadapi tiga hambatan utama:
1. **Inkonsistensi visibilitas organik:** Fitur gratis *Naikkan Produk* (maks. 5 produk tiap 4 jam) sering terlewat sehingga produk tenggelam di hasil pencarian.
2. **Toko "dingin" tanpa respons cepat:** Saat 24–48 jam tidak ada transaksi, algoritma toko melemah, namun memasang diskon statis berisiko menggerus margin.
3. **Buta profit riil:** Seller kerap melihat omzet naik, tetapi tidak sadar laba bersih sebenarnya tipis atau negatif setelah dikurangi HPP modal, biaya admin/layanan Shopee, dan voucher toko.

> **How Might We:** *Bagaimana kita membangun sistem integrasi Shopee Open Platform yang modular, aman, dan ringan untuk toko rintisan AlwaysToUs agar konsisten menjaga visibilitas organik, memecah kebuntuan order lewat promo reaktif yang aman margin, dan menyajikan radar profit riil melalui Telegram Bot menuju target **10 order/hari**—serta siap berkembang ke Fase 2 (Experiment Lab) dan Fase 3 (AI Concierge)?*

### 1.2. Target Pengguna
* **Pengguna Utama (Fase 1–3):** Pemilik toko individu (*solo seller* dengan latar belakang teknis) yang membutuhkan kendali harian cepat dari HP via **Telegram Bot** tanpa harus merawat frontend web kompleks di tahap awal.
* **Arsitektur Multi-Tenant Ready:** Meskipun dioperasikan sebagai *Seller In-House System* untuk 1 toko terlebih dahulu, seluruh tabel data dan manajemen token diisolasi per `shop_id`.

### 1.3. Indikator Keberhasilan (*Success Criteria / KPI*)

| Kategori | Metrik Keberhasilan | Target Terukur |
| :--- | :--- | :--- |
| **Pertumbuhan Bisnis** | Volume pesanan harian valid | Tumbuh dari `< 5` menjadi **`>= 10 order/hari`** secara stabil |
| **Konsistensi Marketing** | Kepatuhan siklus *Auto-Boost* (6 siklus/hari) | **`>= 98%`** eksekusi tepat waktu setiap 4 jam |
| **Keamanan Margin** | Transaksi promo yang melanggar batas margin aman | **`0`** voucher reaktif diterbitkan di bawah `MIN_SAFE_MARGIN_PCT` (default `15%`) |
| **SLA Teknis Webhook** | Waktu respons `POST /webhooks/shopee` | **`< 500 ms`** rata-rata (batas keras Shopee `< 3.000 ms`) dengan `200 OK` body kosong |
| **Reliabilitas Token** | Kegagalan panggilan API akibat `access_token` kedaluwarsa | **`0`** kejadian setelah *auto-refresh* + *distributed lock* aktif |
| **Keandalan Kode** | Pengujian otomatis (`pytest`) | **100% lulus** untuk seluruh modul inti & keamanan sebelum deployment |

---

## 2. Arsitektur Sistem & Tech Stack

### 2.1. Diagram Arsitektur (Hybrid: Lokal Sandbox → VPS Produksi)

```mermaid
flowchart LR
    Shopee["Shopee Open Platform API v2<br/>(REST + Push Webhook)"]
    Owner["Pemilik Toko<br/>(Telegram App)"]

    subgraph Edge["HTTPS Ingress"]
        Tunnel["Lokal: Cloudflare Tunnel<br/>Produksi: Caddy Auto-TLS"]
    end

    subgraph Core["AlwaysToUs Backend (Python 3.12+)"]
        API["FastAPI Server<br/>/oauth/*, /webhooks/shopee, /api/* (X-API-Key)"]
        Security["Core Security & Token Manager<br/>HMAC-SHA256 | Push Key | Fernet At-Rest"]
        Queue["Lokal: APScheduler + BackgroundTasks<br/>Produksi: Redis + ARQ Worker + Dist. Lock"]
        Mod1["Fase 1: Auto-Boost | Profit Radar<br/>Reactive Promo | Stock Alert | Telegram Bot"]
        Mod23["Plug-in Masa Depan:<br/>Fase 2: Experiment Lab | Fase 3: AI Concierge"]
    end

    DB[("Lokal: SQLite Async<br/>Produksi: PostgreSQL 16")]

    Shopee -- "HTTPS POST Webhook<br/>(Authorization HMAC)" --> Tunnel --> API
    API -- "200 OK Empty Body < 3s" --> Shopee
    API --> Security
    API --> Queue --> Mod1
    Mod1 --> Security -- "Signed REST API v2" --> Shopee
    Mod1 <--> DB
    Mod1 <--> Owner
    Mod23 -. "Plug-in Modular" .-> Queue
```

### 2.2. Tech Stack Standar

| Lapisan | Teknologi | Alasan Pemilihan & Keberlanjutan Fase 1–3 |
| :--- | :--- | :--- |
| **Bahasa & Runtime** | **Python 3.12+** *(hindari 3.14 sementara karena keterbatasan prebuilt wheel C/Rust di macOS x86_64)* | Satu bahasa konsisten untuk API (Fase 1), analitik eksperimen `pandas/polars` (Fase 2), dan SDK LLM (Fase 3). |
| **Web Framework** | **FastAPI** (`>=0.115`) + **Uvicorn** + **Pydantic v2** | *Async* native untuk SLA webhook `< 3 detik`, validasi skema ketat, dan dokumentasi Swagger otomatis. |
| **HTTP Client** | **httpx** (`AsyncClient`) | *Connection pooling*, *timeout* terukur, dan mudah di-mock saat unit test (`MockTransport`). |
| **Database & ORM** | **SQLAlchemy 2.0 (Async)** + **Alembic** (`SQLite aiosqlite` lokal → `PostgreSQL 16 asyncpg` produksi) | Tidak perlu ubah logika query saat migrasi dari lokal ke VPS produksi; Postgres mendukung `JSONB` & analitik Fase 2. |
| **Queue, Scheduler & Lock** | **APScheduler** (runner lokal) / **Redis 7 + ARQ** (produksi multi-container) | Memisahkan penerimaan webhook dari proses berat, menjalankan cron 4 jam, dan menyediakan *distributed lock* untuk *refresh token*. |
| **Antarmuka Kendali** | **Telegram Bot (`aiogram` v3)** | Nol beban perawatan frontend di Fase 1; mendukung *Inline Keyboard* untuk persetujuan promo semi-otomatis. |
| **Keamanan & Kriptografi** | **`hmac`/`hashlib`** + **`cryptography` (Fernet)** | Penandatanganan HMAC-SHA256, perbandingan *constant-time* (`hmac.compare_digest`), dan enkripsi token *at-rest*. |
| **Reverse Proxy & Tunnel** | **Cloudflare Tunnel (`cloudflared`)** lokal / **Caddy 2** di VPS Docker Compose | HTTPS valid wajib untuk Shopee; Caddy mengurus sertifikat Let's Encrypt otomatis. |

### 2.3. Kontrak & Batasan Teknis Shopee Open Platform (Hasil Verifikasi Live Sandbox)
Spesifikasi ini mengunci fakta lapangan yang telah diverifikasi langsung terhadap server Sandbox Shopee:
1. **Pemisahan Kunci Rahasia:** `SHOPEE_PARTNER_KEY` dipakai untuk menandatangani REST API (`partner_id + path + timestamp [+ access_token + shop_id]`), sedangkan **`SHOPEE_PUSH_PARTNER_KEY`** (yang nilainya bisa berbeda di halaman *Push Mechanism*) dipakai untuk memverifikasi header `Authorization` pada Webhook (`callback_url + "|" + raw_body`).
2. **Kontrak Verifikasi Webhook (`code: 0`):** Endpoint wajib membalas **`HTTP 200 OK` dengan body kosong** dalam **< 3 detik**. Pengembalian JSON body menyebabkan *Verify & Save* gagal.
3. **Format Respons `v2.product.boost_item`:** Field `response.success_list` berbentuk objek `{"item_id_list": [int, ...]}` (bukan array datar). Parser wajib mendukung format dict maupun list secara defensif.
4. **Status Produk & Indeksasi:** Produk kategori sensitif (mis. alat kesehatan) dapat masuk status `REVIEWING` dan tidak bisa di-boost sampai berstatus `NORMAL`. Selain itu, `v2.product.get_item_list(NORMAL)` dapat mengalami jeda indeksasi di Sandbox, sehingga daftar SKU lokal (`product_hpp`) menjadi sumber prioritas utama sebelum fallback ke API.
5. **Keterbatasan Layanan Tunnel:** Layanan tunnel dengan *browser warning interstitial* atau latensi tinggi (> 3 detik) menyebabkan verifikasi webhook ditolak; gunakan **Cloudflare Tunnel** (`--protocol http2`) di lokal atau **VPS + Caddy** di produksi.

---

## 3. Spesifikasi Fungsional Rinci — Fase 1 MVP (*Growth Autopilot Core*)

### 3.1. Modul Inti (*Core Integration Layer*)

#### F1.1 — OAuth 2.0 Lifecycle & Manajemen Token Terenkripsi
* **Alur:**
  1. `GET /oauth/authorize-url` menghasilkan tautan otorisasi bertanda tangan HMAC-SHA256 (berlaku ±5 menit).
  2. `GET /oauth/callback?code=...&shop_id=...` menukar `code` menjadi `access_token` (~4 jam) dan `refresh_token` (~30 hari), mengenkripsi keduanya dengan `TokenCipher` (Fernet), lalu menyimpannya ke tabel `shop_credentials`.
  3. Setiap panggilan Shop API melalui `TokenManager.get_valid_access_token()` otomatis me-refresh token **15 menit sebelum kedaluwarsa** (`REFRESH_BUFFER_SECONDS = 900`).
* **Kriteria Penerimaan:**
  * **AC-1:** Token mentah tidak pernah tersimpan dalam *plaintext* di database maupun tercetak di log aplikasi.
  * **AC-2:** Pada mode produksi multi-proses (`api` + `worker`), mekanisme *refresh token* wajib menggunakan **Redis distributed lock** per `shop_id` (fallback `asyncio.Lock` pada mode tunggal lokal) agar tidak terjadi *double refresh* yang membatalkan `refresh_token`.

#### F1.2 — Penerima Push Webhook Berkecepatan Tinggi
* **Endpoint:** `POST /webhooks/shopee` (terbuka publik, diproteksi verifikasi kriptografi).
* **Alur:**
  1. Baca `raw_body` mentah sebelum parsing JSON.
  2. Verifikasi header `Authorization` terhadap `HMAC-SHA256(SHOPEE_PUSH_PARTNER_KEY, callback_url + "|" + raw_body)` menggunakan `hmac.compare_digest`. Tolak dengan `401 Unauthorized` jika tidak cocok.
  3. Jika `code == 0` (*verify ping*), langsung kembalikan `HTTP 200 OK` body kosong.
  4. Untuk event nyata (`code == 1, 2, 3, 4, 5, ...`), simpan ke `webhook_events`, masukkan tugas ke antrean asinkron (`ARQ` / `BackgroundTasks`), lalu segera kembalikan `HTTP 200 OK` body kosong.
* **Kriteria Penerimaan:**
  * **AC-3:** Payload dengan tanda tangan salah atau 1 byte body dimanipulasi wajib ditolak `401`.
  * **AC-4:** Ping `code=0` terverifikasi dan event valid membalas `200 OK` dengan `Content-Length: 0` dalam `< 1 detik`.

#### F1.3 — Proteksi Keamanan Endpoint Admin (`/api/*`) *(Gap P0 — Wajib sebelum Go-Live)*
* **Kebutuhan:** Seluruh endpoint kontrol administratif (`/api/hpp`, `/api/profit/summary`, `/api/boost/run`, `/api/promo/evaluate`, `/api/promo/stop`, `/oauth/authorize-url`) wajib memerlukan header `X-API-Key: <ADMIN_API_KEY>` (diverifikasi secara *constant-time*).
* **Endpoint Publik yang Diizinkan Tanpa `X-API-Key`:** Hanya `GET /health`, `GET /oauth/callback`, dan `POST /webhooks/shopee`.
* **Kriteria Penerimaan:**
  * **AC-5:** Request ke `/api/*` tanpa `X-API-Key` valid wajib ditolak `401/403`.

---

### 3.2. Modul Bisnis Fase 1

#### F1.4 — Auto-Boost Terjadwal 24/7 (`boost_scheduler.py`)
* **Aturan Bisnis:**
  * Berjalan otomatis setiap **4 jam** (6 siklus/hari) menggunakan `APScheduler` (lokal) atau `ARQ Cron` (produksi).
  * Mengecek daftar produk yang sedang *cooldown* via `v2.product.get_boosted_list`, menghitung sisa slot (`5 - len(cooldown)`), lalu memilih kandidat dari tabel `product_hpp` (`boost_enabled=True`, diurutkan `boost_priority DESC`) → fallback `AUTO_BOOST_ITEM_IDS` → fallback `v2.product.get_item_list(NORMAL)`.
  * Mencatat setiap eksekusi ke `boost_logs` dan mengirim ringkasan singkat ke Telegram bila ada item yang berhasil di-boost atau terjadi kegagalan API.
* **Kriteria Penerimaan:**
  * **AC-6:** Sistem tidak pernah mengirim lebih dari sisa slot aktif (maks. 5 item) dan selalu melewatkan `item_id` yang masih dalam masa *cooldown*.

#### F1.5 — Radar Profit Riil & Master HPP (`profit_radar.py`)
* **Aturan Bisnis:**
  * Pemilik toko mencatat modal per SKU melalui Telegram `/hpp` atau `POST /api/hpp` (didukung perintah `/sync_products` *(P1)* untuk menarik daftar SKU toko otomatis dari Shopee).
  * Setiap kali webhook **Order Status Update (`code: 3`)** masuk, sistem memanggil `v2.order.get_order_detail` + `v2.payment.get_escrow_detail` (dengan *graceful fallback* jika pesanan baru belum memiliki escrow final).
  * Rumus perhitungan:
    $$\text{Total HPP} = \sum (\text{HPP per unit} \times \text{Qty})$$
    $$\text{Laba Bersih} = \text{Escrow Amount} - \text{Total HPP}$$
    $$\text{Margin (\%)} = \frac{\text{Laba Bersih}}{\text{Gross Amount}} \times 100\%$$
  * Pesanan berstatus `CANCELLED` dan `IN_CANCEL` dikecualikan dari ringkasan omzet & laba.
  * Jika ada item yang belum punya data HPP, tandai `hpp_missing = True` dan tampilkan peringatan pada notifikasi Telegram.
  * Mengirim **Ringkasan Profit Harian** otomatis ke Telegram setiap pukul **21:00 WIB**.
* **Kriteria Penerimaan:**
  * **AC-7:** Kalkulasi laba bersih & margin per order akurat hingga 2 desimal, menandai `hpp_missing` bila modal belum tercatat, dan mengabaikan order batal pada ringkasan harian/mingguan.

#### F1.6 — Promo Reaktif Semi-Otomatis & *Margin Guard* (`reactive_promo.py`)
* **Aturan Bisnis:**
  * Dievaluasi otomatis setiap **6 jam** (atau manual via `/promo_check`).
  * **Pemicu Toko Dingin:** Aktif bila belum ada order atau jeda sejak order valid terakhir `>= COLD_SHOP_HOURS` (default `36 jam`) dan belum ada promo reaktif lain yang masih aktif.
  * ***Margin Guard* (Wajib):** Hitung rata-rata estimasi margin bersih produk dari `product_hpp`:
    $$\text{Margin Setelah Diskon} = \overline{\left(\frac{\text{Harga Jual} - \text{HPP}}{\text{Harga Jual}} \times 100\% - \text{Est. Fee Shopee } 8{,}5\%\right)} - \text{Diskon (\%)}$$
    Jika hasil `< MIN_SAFE_MARGIN_PCT` (default `15%`), rekomendasi **dibatalkan otomatis** dan bot memberi peringatan bahwa margin terlalu tipis.
  * **Mode Semi-Otomatis (Sesuai Keputusan Produk):**
    * Bila lolos *Margin Guard*, sistem menyimpan catatan `PromoRun` berstatus `recommended` dan mengirim pesan ke Telegram dilengkapi **Inline Keyboard**:
      * `[✅ Setuju Aktifkan Voucher]` → memicu `v2.voucher.add_voucher` (durasi default 4 jam, diskon default 5%, kuota 10 klaim, minimal belanja Rp50.000) dan mengubah status menjadi `active`.
      * `[❌ Abaikan]` → menandai `PromoRun` menjadi `dismissed`.
  * **Tombol Darurat (`/promo_off`):** Memanggil `v2.voucher.end_voucher` untuk seluruh voucher reaktif yang masih aktif dan mengubah status menjadi `ended_manual`.
* **Kriteria Penerimaan:**
  * **AC-8:** Tidak ada panggilan `v2.voucher.add_voucher` yang dieksekusi jika `Margin Guard` gagal **atau** jika pemilik belum menekan tombol konfirmasi `[Setuju Aktifkan]` (pada mode semi-otomatis default).
  * **AC-9:** Perintah `/promo_off` menghentikan seluruh voucher reaktif aktif di Shopee dan memperbarui status di database.

#### F1.7 — Pemantauan Stok Menipis & Notifikasi Event (`Low-Stock Alert`) *(Gap P1)*
* **Aturan Bisnis:**
  * Setelah setiap pesanan masuk atau cek berkala, jika stok tersedia suatu SKU `<= LOW_STOCK_THRESHOLD` (default `3`), kirim peringatan ke Telegram.
  * Notifikasi instan untuk webhook `code: 5` (produk diblokir/pelanggaran) dan `code: 2` (otorisasi toko dicabut).

#### F1.8 — Antarmuka Kendali Telegram Bot & Runner Lokal Terpadu (`telegram_bot.py`)
* **Otorisasi Admin:** Bot hanya merespons `chat_id` yang cocok dengan `TELEGRAM_ADMIN_CHAT_ID`.
* **Daftar Perintah Resmi Fase 1:**
  * `/start`, `/help` — Menampilkan panduan ringkas.
  * `/status` — Menampilkan status koneksi Shopee, sisa masa berlaku token OAuth, mode environment, dan jadwal aktif.
  * `/sync_products` *(P1)* — Menarik daftar produk dari Shopee ke `product_hpp` agar pemilik tinggal melengkapi angka HPP.
  * `/hpp <item_id> <hpp_idr> <harga_jual> <nama>` — Menyimpan/memperbarui HPP & prioritas boost SKU.
  * `/boost` — Menjalankan 1 siklus Auto-Boost secara manual.
  * `/profit [hari]` — Menampilkan laporan omzet, dana escrow, total HPP, dan laba bersih `N` hari terakhir.
  * `/promo_check` — Mengevaluasi kondisi toko dingin & mengirim kartu persetujuan *Inline Keyboard*.
  * `/promo_off` — Tombol darurat menghentikan semua promo reaktif aktif.
* **Runner Lokal Terpadu *(P1)*:** Menyediakan entry point `python -m app.local_runner` (atau integrasi *lifespan* terkonfigurasi) yang menjalankan **FastAPI + APScheduler (Auto-Boost 4 jam, Cek Promo 6 jam, Digest Profit 21:00 WIB) + Telegram Bot Polling** dalam satu perintah untuk penggunaan di Mac lokal tanpa wajib Docker/Redis.
* **Kriteria Penerimaan:**
  * **AC-10:** Pengguna di luar `TELEGRAM_ADMIN_CHAT_ID` diabaikan tanpa balasan; seluruh perintah admin berjalan end-to-end dengan pesan error yang ramah bila token/Shopee bermasalah.

---

## 4. Arsitektur Data & Skema Database

### 4.1. Skema Tabel Fase 1 (Aktif di `app/db/models.py`)

| Tabel | Tujuan | Kolom Kunci |
| :--- | :--- | :--- |
| `shop_credentials` | Token OAuth terenkripsi per toko | `shop_id (UQ)`, `access_token_enc`, `refresh_token_enc`, `access_token_expires_at`, `refresh_token_expires_at` |
| `product_hpp` | Master HPP modal, harga jual, & prioritas boost | `(item_id, model_id) UQ`, `sku_code`, `product_name`, `hpp_idr`, `selling_price_idr`, `boost_priority`, `boost_enabled` |
| `order_profit_records` | Catatan omzet, escrow, potongan, HPP, & laba bersih per order | `order_sn (UQ)`, `shop_id`, `order_status`, `order_created_at`, `gross_amount_idr`, `escrow_amount_idr`, `shopee_fees_idr`, `total_hpp_idr`, `net_profit_idr`, `margin_pct`, `hpp_missing`, `items_json` |
| `boost_logs` | Audit riwayat Auto-Boost 4-jaman | `shop_id`, `requested_item_ids (JSON)`, `success_item_ids (JSON)`, `failed_items (JSON)`, `executed_at` |
| `promo_runs` | Riwayat rekomendasi, persetujuan, & aktivasi micro-voucher | `shop_id`, `voucher_id`, `voucher_code`, `status`, `discount_pct`, `min_basket_idr`, `estimated_margin_after_pct`, `starts_at`, `ends_at` |
| `webhook_events` | Log audit & idempotensi payload webhook masuk | `code`, `shop_id`, `event_timestamp`, `payload (JSON)`, `processed`, `error_message`, `received_at` |

### 4.2. Strategi Migrasi & Ekstensi Skema (Fase 2–3)
* **Alembic *(P1)*:** Menggantikan `Base.metadata.create_all()` di produksi dengan migrasi terversi (`alembic/versions/`).
* **Tabel Rencana Fase 2 (`Experiment Lab`):** `listing_experiments` (definisi eksperimen A/B, varian foto/judul/diskon, jadwal rotasi) dan `experiment_snapshots` (ringkasan order, omzet, & margin per periode varian).
* **Tabel Rencana Fase 3 (`AI Concierge`):** `chat_sessions` (konteks percakapan per pembeli ter-anonymize) dan `chat_draft_logs` (draf respons LLM, status persetujuan seller, & akurasi).

---

## 5. Keamanan, Kriptografi & Batasan Operasional (*Boundaries*)

### 5.1. Kontrol Keamanan Inti
1. **Transport Confidentiality:** Seluruh komunikasi eksternal wajib melalui **HTTPS/TLS 1.2+** (Cloudflare Tunnel di lokal, Caddy Auto-TLS di VPS).
2. **Request Integrity & Authentication:** Setiap panggilan REST API ditandatangani **HMAC-SHA256** (`SHOPEE_PARTNER_KEY`); setiap Webhook diverifikasi menggunakan **`SHOPEE_PUSH_PARTNER_KEY`** dan `hmac.compare_digest()` untuk mencegah *timing attack*.
3. **Secret & Token Protection:** `access_token` dan `refresh_token` dienkripsi *at-rest* dengan Fernet (`TOKEN_ENCRYPTION_KEY`) sebelum masuk DB. Seluruh kunci rahasia disimpan hanya di `.env` / secret manager (tidak pernah di-commit ke Git).
4. **Admin API Isolation:** Endpoint `/api/*` diproteksi `X-API-Key`; Bot Telegram dibatasi ketat ke `TELEGRAM_ADMIN_CHAT_ID`.
5. **Privasi PII Pembeli:** Sistem tidak menyimpan nomor telepon, alamat rinci, atau nama lengkap pembeli di log maupun tabel `order_profit_records`.
6. **Non-Disclosure di Log:** Mode `DEBUG=false` wajib aktif di produksi agar raw body webhook dan metadata sensitif tidak ditulis ke log aplikasi.

### 5.2. Batasan Pengembangan (*Three-Tier Boundaries*)
* **Always Do (Selalu Lakukan):**
  * Jalankan seluruh suite `pytest -v` sebelum menyelesaikan perubahan kode.
  * Validasi seluruh input API dengan Pydantic v2 dan gunakan *parameterized query* SQLAlchemy.
  * Uji perubahan panggilan API Shopee di lingkungan Sandbox terlebih dahulu sebelum menyentuh toko Live.
  * Pastikan `webhook_router` selalu membaca raw byte stream sebelum parsing JSON dan membalas body kosong `< 3 detik`.
* **Ask First (Tanya Pemilik Terlebih Dahulu):**
  * Perubahan skema database produksi atau penambahan tabel baru.
  * Penambahan dependensi Python eksternal baru atau perubahan arsitektur deployment.
  * Pengubahan mode Promo Reaktif dari semi-otomatis (`REACTIVE_PROMO_AUTO_ACTIVATE=false`) ke full-otomatis.
  * Pergantian `SHOPEE_HOST` dari Sandbox ke Production (`https://partner.shopeemobile.com`).
* **Never Do (Dilarang Keras):**
  * Memasukkan `.env`, `SHOPEE_PARTNER_KEY`, `SHOPEE_PUSH_PARTNER_KEY`, `TOKEN_ENCRYPTION_KEY`, atau `TELEGRAM_BOT_TOKEN` ke Git, log, atau pesan error.
  * Menghapus atau menonaktifkan test yang gagal demi meloloskan build.
  * Melakukan *broadcast* pemasaran di luar kanal resmi Shopee menggunakan PII pembeli.
  * Menjalankan layanan produksi di platform *serverless* dengan *cold start* > 3 detik.

---

## 6. Roadmap Terstruktur (Fase 1 → Fase 2 → Fase 3)

### Fase 1: Growth Autopilot Core *(Aktif — Target 0 → 10 Order/Hari)*
* **Fokus:** Stabilitas fondasi API/Webhook, konsistensi Auto-Boost 24/7, Radar Profit HPP vs Escrow, Promo Reaktif semi-otomatis, pengamanan API Key & Redis lock, serta runner lokal + migrasi ke VPS Docker Compose saat Go-Live.

### Fase 2: Conversion & Experiment Lab *(Plug-in `app/modules/experiment_lab.py`)*
* **Entry Gate (Syarat Masuk Fase 2):**
  * Toko sudah berjalan di mode **Live/Production** dan mencapai volume rata-rata **`>= 5–10 order/hari`** selama minimal 2 minggu (agar sampel statistik eksperimen bermakna).
* **Ruang Lingkup:**
  1. **Rotasi Listing Terjadwal:** Menguji 2 varian foto sampul/bingkai promo (`v2.media_space.upload_image` + `v2.product.update_item`) atau struktur harga/diskon (`v2.discount.*`) dengan jeda aman (minimal 7 hari per varian agar tidak merusak indeks pencarian Shopee).
  2. **Evaluasi Kinerja Varian:** Membandingkan laju order, omzet, dan laba bersih antar periode eksperimen (didukung impor opsional CSV statistik klik/CTR dari Seller Centre untuk metrik yang tidak dibuka Open API).
  3. **Web Dashboard Ringan (Opsional):** Tampilan *read-only* + editor tabel HPP & grafik tren profit (mis. Next.js / Streamlit) yang membaca REST API FastAPI terproteksi.
* **Risiko & Mitigasi:** Perubahan judul terlalu sering mengganggu SEO internal Shopee → batasi eksperimen awal pada **foto sampul & diskon** dengan durasi rotasi minimal 7 hari.

### Fase 3: AI Customer & Conversion Concierge *(Plug-in `app/modules/ai_concierge.py`)*
* **Entry Gate (Syarat Masuk Fase 3):**
  * Volume pertanyaan pembeli **`>= 15 chat/hari`** sehingga balas manual mulai menurunkan *Chat Response Rate*, **DAN** izin **Shopee Webchat / Chat API** telah disetujui untuk akun *Seller In-House* Anda.
* **Ruang Lingkup:**
  1. **Asisten Draf Cerdas (*Human-in-the-Loop*):** Saat pesan pembeli masuk via webhook, LLM (Gemini / OpenAI) membaca katalog SKU, stok *real-time*, dan status resi pesanan pembeli, lalu mengirim **draf jawaban + tombol `[Kirim]` / `[Edit]`** ke Telegram seller.
  2. **Guardrail Anti-Halusinasi:** AI dilarang mengarang harga, stok, atau janji ongkir di luar data terstruktur dari Shopee API; pertanyaan komplain/retur otomatis dieskalasi ke manusia.
  3. **Pengingat Proaktif Status Pesanan:** Memberi notifikasi cepat kepada seller bila ada pesanan yang mendekati batas pengiriman (`days_to_ship`).

---

## 7. Status Implementasi Saat Ini & Backlog Prioritas (Hasil Analisa Celah)

### 7.1. Matriks Status Modul Eksisting

| Komponen | Status | Catatan Verifikasi |
| :--- | :--- | :--- |
| Core HMAC-SHA256 & Token Encryption | ✅ Selesai & Live | Lulus 10/10 unit/integrasi test + live Sandbox |
| OAuth Callback & Token Storage | ✅ Selesai & Live | Terverifikasi pada akun Test Shop Sandbox |
| Auto-Boost (`v2.product.boost_item`) | ✅ Selesai & Live | Produk uji berstatus `NORMAL` sukses di-boost di Sandbox |
| Webhook Verification (`code=0`, Push Key) | ✅ Selesai & Live | `Verified and saved successfully` (`200 OK`, 1 ms) |
| Radar Profit & Margin Guard | ⚠️ Teruji Unit/Lokal | Perlu uji live terhadap *Test Order* Sandbox (`code=3` + `get_escrow_detail`) |
| Promo Reaktif (`add_voucher` / `end_voucher`) | ⚠️ Teruji Mock | Perlu uji live `add_voucher` & tombol *Inline Keyboard* Telegram |
| Telegram Bot Interaktif | ⚠️ Teruji Kode | Belum disambungkan ke `TELEGRAM_BOT_TOKEN` & runner lokal |
| Docker Compose + Caddy + Postgres + Redis | ⚠️ Siap Konfigurasi | Belum diuji nyala penuh di Docker/VPS |

### 7.2. Backlog Perbaikan Fase 1 (Berurutan Berdasarkan Prioritas)

* **Prioritas P0 — Wajib Sebelum Ekspos Produksi / Go-Live:**
  1. **Proteksi `X-API-Key` pada Endpoint Admin (`/api/*` & `/oauth/authorize-url`):** Menutup celah akses publik saat server di-tunnel atau dipasang di VPS.
  2. **Redis Distributed Lock pada `TokenManager`:** Mencegah *race condition* refresh token saat container `api` dan `worker` berjalan paralel di Docker Compose.
  3. **Uji End-to-End Sandbox Order & Voucher:** Verifikasi langsung webhook `code=3` → `get_order_detail` → `get_escrow_detail` → hitung laba bersih, serta `add_voucher` + `end_voucher` di Sandbox.

* **Prioritas P1 — Siap Pakai Harian (Fase 1 Lengkap):**
  4. **Inline Keyboard Konfirmasi Promo Reaktif di Telegram:** Tombol `[✅ Setuju Aktifkan]` / `[❌ Abaikan]` beserta handler callback query (`aiogram v3`).
  5. **Runner Lokal Terpadu (`app/local_runner.py`):** Menjalankan FastAPI + APScheduler (Auto-Boost 4 jam, Cek Promo 6 jam, Ringkasan Harian 21:00 WIB) + Telegram Bot Polling dalam satu perintah untuk pemakaian di Mac.
  6. **Sinkronisasi Produk (`/sync_products`) & Low-Stock Alert:** Menarik daftar produk Shopee ke `product_hpp` otomatis + mengirim peringatan ke Telegram saat stok `<= LOW_STOCK_THRESHOLD`.
  7. **Setup Migrasi Database `Alembic`:** Mengelola perubahan skema secara terversi untuk persiapan transisi SQLite → PostgreSQL & Fase 2–3.

---

## 8. Panduan Perintah (*Commands*), Struktur Proyek & Strategi Pengujian

### 8.1. Struktur Direktori Standar
```text
AlwaysToUs/
├── PRD.md                      # Dokumen spesifikasi produk (dokumen ini)
├── README.md                   # Panduan singkat instalasi & operasional
├── docs/ideas/                 # Catatan brainstorming & konsep awal
├── app/
│   ├── config.py               # Pydantic Settings (resolve path absolut & keys)
│   ├── main.py                 # Entry point FastAPI REST + OAuth + Webhook
│   ├── worker.py               # ARQ Async Worker & Cron Scheduler (Produksi Redis)
│   ├── local_runner.py         # [P1] Runner terpadu lokal (FastAPI + APScheduler + Bot)
│   ├── core/                   # Fondasi integrasi (security, shopee_client, token_manager, webhook_router)
│   ├── db/                     # SQLAlchemy 2.0 async models & session (+ alembic/)
│   └── modules/                # Modul plug-and-play (Fase 1, dan nanti Fase 2–3)
├── tests/                      # Unit & integration tests (pytest + httpx MockTransport)
├── docker-compose.yml          # Stack produksi: postgres + redis + api + worker + caddy
├── Dockerfile & Caddyfile      # Container & Auto-TLS Reverse Proxy
└── requirements.txt            # Daftar dependensi Python (venv + pip/uv)
```

### 8.2. Perintah Eksekusi Utama
```bash
# 1. Jalankan seluruh pengujian otomatis
.venv/bin/pytest -v

# 2. Jalankan server FastAPI lokal (mode pengembangan)
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

# 3. Jalankan tunnel HTTPS lokal untuk Sandbox OAuth & Webhook
cloudflared tunnel --protocol http2 --url http://127.0.0.1:8000

# 4. Jalankan worker produksi (membutuhkan Redis)
.venv/bin/arq app.worker.WorkerSettings

# 5. Jalankan seluruh stack produksi (VPS Docker Compose)
docker compose up -d --build
```

### 8.3. Konvensi Gaya Kode
* Seluruh I/O jaringan dan database menggunakan **`async`/`await`** (`httpx.AsyncClient`, `SQLAlchemy AsyncSession`).
* Model input/output menggunakan **Pydantic v2** di level modul (tidak didefinisikan di dalam fungsi lokal agar kompatibel dengan `from __future__ import annotations`).
* Fungsi logika bisnis murni (seperti `calculate_order_profit`, `evaluate_margin_safety`) dipisahkan dari panggilan HTTP/DB agar dapat diuji deterministik tanpa koneksi eksternal.

### 8.4. Strategi Pengujian (*Testing Strategy*)
* **Level 1 — Unit Test Kriptografi & Logika Bisnis (`tests/test_security.py`, `tests/test_core_and_modules.py`):** Memverifikasi HMAC-SHA256 Public/Shop/Webhook, penolakan tamper, Fernet cipher, Margin Guard, kalkulasi laba bersih, dan kuota 5 slot Auto-Boost.
* **Level 2 — Integrasi HTTP & DB In-Memory:** Memakai `httpx.MockTransport` + `ASGITransport` + SQLite `:memory:` untuk menguji alur endpoint FastAPI, auth `X-API-Key`, dan `TokenManager` auto-refresh tanpa ketergantungan jaringan.
* **Level 3 — Verifikasi Live Sandbox (Manual / Smoke Test):** Pengujian berkala langsung ke `openplatform.sandbox.test-stable.shopee.sg` mencakup OAuth, `boost_item`, Push Verify `code=0`, *Test Order* `code=3` + `get_escrow_detail`, dan `add_voucher`/`end_voucher`.

---

## 9. Ruang Lingkup di Luar Target (*Not Doing*) & Pertanyaan Terbuka

### 9.1. Not Doing (Eksplisit Ditunda / Tidak Dikerjakan di Fase 1)
* **Web Dashboard Admin Panel di Fase 1** — Digantikan Telegram Bot untuk mempercepat waktu rilis dan kemudahan akses dari HP (ditinjau ulang sebagai fitur opsional Fase 2).
* **Sinkronisasi Multi-Channel (Tokopedia / TikTok Shop / Kasir Offline)** — Fokus tunggal pada ekosistem Shopee sampai target 10 order/hari tercapai.
* **Otomatisasi Shopee Ads Berbayar via API** — Endpoint Ads API dibatasi pada tipe partner khusus; iklan tetap diatur di Seller Centre dipandu data margin dari Radar Profit.
* **Pengeditan Dekorasi Visual Toko (*Shop Decoration*)** — Tidak tersedia di Shopee Open Platform API v2; tata letak halaman depan tetap dikelola di Seller Centre.

### 9.2. Pertanyaan Terbuka Sebelum Go-Live Produksi
1. Kapan target pengajuan **App Review / Go-Live** akun *Seller In-House System* Anda ke Shopee Open Platform untuk toko asli AlwaysToUs?
2. Berapa **daftar HPP asli** dan batas **margin bersih minimum** (`MIN_SAFE_MARGIN_PCT`) yang ingin ditetapkan untuk tiap SKU toko asli?
3. Apakah sudah ada domain/VPS tertentu yang disiapkan untuk tahap migrasi produksi Docker Compose + Caddy?
