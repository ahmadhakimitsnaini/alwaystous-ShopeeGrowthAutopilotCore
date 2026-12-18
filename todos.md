# Daftar Tugas & Roadmap Eksekusi (`todos.md`)

## AlwaysToUs — Shopee Growth Autopilot Core (Fase 1, Fase 2, & Fase 3)

Dokumen ini merupakan turunan teknis dari [PRD.md](./PRD.md) yang memecah seluruh pekerjaan menjadi tugas-tugas kecil (_vertical slices_ berukuran `XS`–`M`), berurutan berdasarkan grafik dependensi, serta dilengkapi **saran branch Git**, **sub-task teknis**, **kriteria penerimaan (_Acceptance Criteria_)**, dan **langkah verifikasi**.

---

## 1. Definition of Done (DoD) & Konvensi Git

Setiap task dianggap **SELESAI** jika dan hanya jika memenuhi seluruh syarat berikut:

1. Seluruh sub-task dan _Acceptance Criteria_ task terpenuhi.
2. Seluruh suite pengujian lulus tanpa error: `.venv/bin/pytest -v`.
3. Tidak ada kredensial, token mentah, path lokal absolut, atau file `.env` / `*.db` di `git diff --staged`.
4. Commit menggunakan format _Conventional Commits_ (`feat:`, `fix:`, `test:`, `docs:`, `chore:`, `ci:`) pada branch fitur pendek, lalu di-push dan di-merge ke `main` dengan `--no-ff`.

---

## 2. Grafik Dependensi End-to-End

```mermaid
flowchart TD
    B0["[Baseline ✅] Core OAuth, HMAC, Auto-Boost, Webhook Verify, CI"]

    subgraph F1["FASE 1: Growth Autopilot Core (Target: 0 → 10 Order/Hari)"]
        S1["Sprint 1 (P0 — Keamanan & Stabilitas Inti)<br/>T-01 Log Redaction | T-02 X-API-Key | T-03 Redis Lock"]
        S2A["Sprint 2A (P1 — Operasional Mandiri Tanpa Wajib Telegram)<br/>T-04 Sync Katalog & Low-Stock | T-05 Local Runner + APScheduler"]
        S2B["Sprint 2B (P1 — Kendali Telegram & Mock Test CI)<br/>T-06 Inline Keyboard Promo | T-07 Command Sync & Uji Mock Bot"]
        S3["Sprint 3 (P1 — Migrasi DB, Uji Live & Go-Live VPS)<br/>T-08 Alembic | T-09 Live E2E Order/Voucher | T-10 Docker VPS & v1.0.0"]
    end

    G2{"Entry Gate Fase 2:<br/>Live >= 5-10 order/hari (2 minggu)"}

    subgraph F2["FASE 2: Conversion & Experiment Lab"]
        S4["Sprint 4 (Experiment Engine)<br/>T-11 Skema DB & Media Uploader | T-12 Rotasi Listing & Diskon 7-Hari"]
        S5["Sprint 5 (Evaluasi & Dashboard Opsional)<br/>T-13 Evaluasi Varian + Impor CSV CTR | T-14 Web Dashboard Ringan"]
    end

    G3{"Entry Gate Fase 3:<br/>Chat >= 15/hari & Izin Chat API Disetujui"}

    subgraph F3["FASE 3: AI Customer & Conversion Concierge"]
        S6["Sprint 6 (Chat Pipeline & Context Builder)<br/>T-15 Integrasi Chat API & Skema Sesi | T-16 Context Builder Anti-Halusinasi"]
        S7["Sprint 7 (Human-in-the-Loop & Guardrail)<br/>T-17 LLM Draft + Tombol Kirim/Edit Telegram | T-18 Eskalasi Komplain & Uji Beban"]
    end

    B0 --> S1 --> S2A --> S2B --> S3 --> G2
    G2 --> S4 --> S5 --> G3
    G3 --> S6 --> S7
```

---

## 3. Baseline yang Sudah Selesai (`main`)

- [x] **T-00: Fondasi Proyek, Core Integrasi Shopee v2, Modul Awal & CI** _(Selesai — `main`)_
  - [x] `app/core/security.py`: HMAC-SHA256 Public/Shop, constant-time Webhook (`SHOPEE_PUSH_PARTNER_KEY`), enkripsi token Fernet _at-rest_.
  - [x] `app/core/shopee_client.py` & `app/core/token_manager.py`: OAuth callback, penyimpanan token terenkripsi, & _auto-refresh_.
  - [x] `app/core/webhook_router.py`: Verifikasi `code=0` (`200 OK` body kosong `< 1s`) & dispatch asinkron (`AC-3`, `AC-4`).
  - [x] `app/modules/`: Implementasi awal `boost_scheduler.py`, `profit_radar.py`, `reactive_promo.py`, `telegram_bot.py`, `webhook_processor.py`.
  - [x] `tests/` & `.github/workflows/ci.yml`: 10/10 `pytest` lulus + GitHub Actions CI aktif.
  - [x] Verifikasi live Sandbox: OAuth `authorized`, `boost_item` sukses, & Push Webhook `Verified and saved successfully`.

---

## 4. FASE 1 — Growth Autopilot Core (Detail Penuh Menuju `v1.0.0`)

### Sprint 1 (P0): Keamanan & Reliabilitas Inti

_Saran Branch:_ `fix/p0-security-and-token-lock`

- [x] **T-01: Redaksi `access_token` pada Log HTTP (`AC-1` Hardening)**
  - **Prioritas:** P0 | **Ukuran:** `XS` (1–2 file) | **Dependensi:** `T-00`
  - **File Target:** `app/main.py`, `app/core/shopee_client.py`, `tests/test_security.py`
  - **Sub-task Teknis:**
    - [x] Atur level logger `httpx` dan `httpcore` ke `WARNING` secara default agar query string `access_token=...` & `sign=...` tidak tercetak di log `INFO` stdout.
    - [x] Tambahkan helper sanitasi URL (masking `access_token` dan `sign`) bila perlu mencatat log panggilan API di mode debug.
    - [x] Pastikan `ShopeeAPIError` tidak menyertakan nilai `access_token` atau `partner_key` di pesan exception.
  - **Acceptance Criteria (`AC-1`):**
    - [x] Tidak ada substring `access_token=` mentah yang muncul pada stdout/log aplikasi saat panggilan Shop API berjalan.
  - **Verifikasi:** `.venv/bin/pytest -v tests/test_security.py` + cek log manual saat memanggil `/api/boost/run`.

- [x] **T-02: Proteksi `X-API-Key` untuk Endpoint Admin (`AC-5`)**
  - **Prioritas:** P0 | **Ukuran:** `S` (3 file) | **Dependensi:** `T-01`
  - **File Target:** `app/config.py`, `app/core/security.py`, `app/main.py`, `app/core/webhook_router.py`, `.env.example`, `tests/test_core_and_modules.py`
  - **Sub-task Teknis:**
    - [x] Tambahkan `admin_api_key: str = ""` di `Settings` (`app/config.py`) dan placeholder `ADMIN_API_KEY=` di `.env.example`.
    - [x] Buat dependency FastAPI `require_admin_api_key` menggunakan `hmac.compare_digest` terhadap header `X-API-Key`.
    - [x] Pasang dependency pada `/api/*` (`/api/hpp`, `/api/profit/summary`, `/api/boost/run`, `/api/promo/evaluate`, `/api/promo/stop`) dan `/oauth/authorize-url`.
    - [x] Biarkan `/health`, `/oauth/callback`, dan `/webhooks/shopee` tetap dapat diakses publik sesuai kontrak Shopee.
    - [x] Tulis unit/integration test untuk kasus: tanpa header (`401`), kunci salah (`401`), dan kunci valid (`200`).
  - **Acceptance Criteria (`AC-5`):**
    - [x] Seluruh endpoint admin menolak request tanpa `X-API-Key` yang valid dengan HTTP `401`.
    - [x] Endpoint publik (`/health`, `/oauth/callback`, `/webhooks/shopee`) tetap bekerja normal tanpa `X-API-Key`.
  - **Verifikasi:** `.venv/bin/pytest -v -k "api_key or webhook"`.

- [x] **T-03: Redis Distributed Lock pada `TokenManager` (`AC-2`)**
  - **Prioritas:** P0 | **Ukuran:** `S` (2–3 file) | **Dependensi:** `T-02`
  - **File Target:** `app/core/token_manager.py`, `tests/test_core_and_modules.py`
  - **Sub-task Teknis:**
    - [x] Tambahkan _async context manager_ `_acquire_refresh_lock(shop_id)` di `TokenManager`: gunakan `redis.asyncio` lock (`lock:shopee:token:{shop_id}`, TTL 30 detik) ketika `settings.use_redis_queue=True`, dan otomatis fallback ke `asyncio.Lock` lokal saat mode lokal tanpa Redis.
    - [x] Pastikan setelah lock diperoleh, `TokenManager` membaca ulang record `ShopCredential` dari DB (_double-checked locking_) agar proses kedua memakai token yang baru di-refresh proses pertama.
    - [x] Tulis test simulasi 2 coroutine paralel meminta token kadaluarsa secara bersamaan dan verifikasi endpoint `refresh_access_token` hanya terpanggil **1 kali**.
  - **Acceptance Criteria (`AC-2`):**
    - [x] Pemanggilan paralel `get_valid_access_token()` saat token hampir kadaluarsa hanya mengeksekusi 1 kali request refresh ke Shopee.
    - [x] Sistem tetap berjalan mulus tanpa error jika Redis tidak aktif pada mode `USE_REDIS_QUEUE=false`.
  - **Verifikasi:** `.venv/bin/pytest -v -k "token_manager"`.

> **Checkpoint 1 (Akhir Sprint 1):**
>
> - [x] `pytest -v` lulus 100% dan siap diverifikasi GitHub Actions CI setelah push.
> - [x] Endpoint admin aman dengan `X-API-Key`, log bebas `access_token`, dan lock refresh token teruji paralel.
> - [x] Branch `fix/p0-security-and-token-lock` sudah di-merge `--no-ff` ke `main` (siap `git push`).

---

### Sprint 2A (P1): Operasional Mandiri Tanpa Wajib Telegram (API & Scheduler Lokal)

_Saran Branch:_ `feat/p1-catalog-sync-and-local-runner`

- [x] **T-04: Sinkronisasi Katalog Otomatis & Logika _Low-Stock Alert_**
  - **Prioritas:** P1 | **Ukuran:** `M` (4 file) | **Dependensi:** `T-03`
  - **File Target:** `app/modules/catalog_sync.py` _(baru)_, `app/modules/webhook_processor.py`, `app/main.py`, `tests/test_core_and_modules.py`
  - **Sub-task Teknis:**
    - [x] Buat `sync_shop_products()` di `app/modules/catalog_sync.py`: ambil produk `NORMAL` (+ opsional `item_id` manual) via `get_item_list` + `get_item_base_info`, simpan/update nama & `selling_price_idr` ke `product_hpp` **tanpa menimpa** `hpp_idr` yang sudah diisi seller.
    - [x] Buat `check_low_stock_items()` yang membaca `stock_info_v2.summary_info.total_available_stock` dan mengembalikan daftar SKU dengan stok `<= LOW_STOCK_THRESHOLD`.
    - [x] Tambahkan endpoint terproteksi `POST /api/products/sync` dan `GET /api/products/low-stock` di `app/main.py`.
    - [x] Hubungkan pengecekan stok menipis ke `webhook_processor.py` saat pesanan masuk (`code=3`), mengirim alert ke Telegram hanya jika Telegram terkonfigurasi.
    - [x] Tulis unit test untuk _sync_ (memastikan `hpp_idr` lama tidak ter-reset) dan deteksi stok di bawah ambang batas.
  - **Acceptance Criteria:**
    - [x] `POST /api/products/sync` mengisi SKU baru ke `product_hpp` dengan `hpp_idr=0` dan mempertahankan `hpp_idr` SKU lama.
    - [x] SKU dengan stok `<= LOW_STOCK_THRESHOLD` terdeteksi dan tercatat di respons API maupun notifikasi.
  - **Verifikasi:** `.venv/bin/pytest -v -k "sync or stock"`.

- [x] **T-05: Runner Lokal Terpadu (`FastAPI` + `APScheduler`, Telegram Opsional)**
  - **Prioritas:** P1 | **Ukuran:** `M` (3 file) | **Dependensi:** `T-04`
  - **File Target:** `app/local_runner.py` _(baru)_, `app/config.py`, `README.md`, `tests/test_core_and_modules.py`
  - **Sub-task Teknis:**
    - [x] Buat `app/local_runner.py` yang menjalankan `Uvicorn` (`app.main:app`) dan `AsyncIOScheduler` (`APScheduler`) dalam satu event loop:
      - Job Auto-Boost setiap 4 jam (`IntervalTrigger(hours=4)`).
      - Job Evaluasi Promo Reaktif setiap 6 jam (`IntervalTrigger(hours=6)`).
      - Job Ringkasan Profit Harian pukul 21:00 WIB (`CronTrigger(hour=21, minute=0, timezone="Asia/Jakarta")`).
    - [x] Jalankan polling `aiogram` Bot secara otomatis **hanya jika** `TELEGRAM_BOT_TOKEN` terisi; jika kosong, log pesan informatif dan lanjutkan server + scheduler tanpa error.
    - [x] Tambahkan penanganan _graceful shutdown_ (`SIGINT`/`SIGTERM`) agar scheduler, HTTP client, dan polling berhenti bersih.
    - [x] Dokumentasikan perintah jalankan tunggal (`.venv/bin/python -m app.local_runner`) di `README.md`.
  - **Acceptance Criteria (`AC-6`):**
    - [x] Menjalankan `python -m app.local_runner` saat `TELEGRAM_BOT_TOKEN` kosong tetap menyalakan FastAPI + 3 job APScheduler tanpa crash.
  - **Verifikasi:** Uji start/stop lokal `python -m app.local_runner` + cek `/health` + unit test pendaftaran jadwal `build_local_scheduler()`.

---

### Sprint 2B (P1): Kendali Telegram Interaktif & Mock Test CI

_Saran Branch:_ `feat/p1-telegram-interactive-controls`

- [x] **T-06: Inline Keyboard Persetujuan Promo Reaktif Semi-Otomatis (`AC-8`, `AC-9`)**
  - **Prioritas:** P1 | **Ukuran:** `M` (3 file) | **Dependensi:** `T-05`
  - **File Target:** `app/modules/reactive_promo.py`, `app/modules/telegram_bot.py`, `tests/test_core_and_modules.py`
  - **Sub-task Teknis:**
    - [x] Tambahkan fungsi `activate_recommended_promo(promo_run_id)` dan `dismiss_recommended_promo(promo_run_id)` di `app/modules/reactive_promo.py` agar status `recommended` dapat dikonversi menjadi `active` (memanggil `v2.voucher.add_voucher`) atau `dismissed` secara idempoten.
    - [x] Perbarui `TelegramNotifier` / `telegram_bot.py` agar pesan rekomendasi promo menampilkan _Inline Keyboard_:
      - Tombol `✅ Setuju Aktifkan Voucher` (`callback_data="promo:approve:{promo_run_id}"`)
      - Tombol `❌ Abaikan` (`callback_data="promo:dismiss:{promo_run_id}"`)
    - [x] Tambahkan handler `@router.callback_query(F.data.startswith("promo:"))` yang memvalidasi `admin_chat_id`, mengeksekusi aksi, lalu mengedit pesan agar tombol tidak bisa diklik dua kali.
  - **Acceptance Criteria (`AC-8`, `AC-9`):**
    - [x] Mode default semi-otomatis tidak pernah memanggil `add_voucher` sebelum tombol `Setuju Aktifkan` ditekan.
    - [x] Klik ulang tombol pada `PromoRun` yang sudah `active`/`dismissed` ditolak dengan pesan status yang jelas (idempoten).
  - **Verifikasi:** `.venv/bin/pytest -v -k "promo"`.

- [x] **T-07: Perintah `/sync_products` & Suite Mock Unit Test Telegram Bot (`AC-10`)**
  - **Prioritas:** P1 | **Ukuran:** `S` (2 file) | **Dependensi:** `T-06`
  - **File Target:** `app/modules/telegram_bot.py`, `tests/test_telegram_bot.py` _(baru)_
  - **Sub-task Teknis:**
    - [x] Tambahkan perintah `/sync_products` di `telegram_bot.py` yang memanggil `sync_shop_products()`, menampilkan jumlah SKU tersinkron, dan mengingatkan SKU mana saja yang masih `hpp_idr == 0`.
    - [x] Buat `tests/test_telegram_bot.py` yang menguji otorisasi `admin_chat_id` (non-admin diabaikan), perintah `/help`, `/hpp`, `/profit`, `/promo_check`, `/promo_off`, serta _callback query_ approve/dismiss menggunakan mock `Message`/`CallbackQuery` **tanpa membutuhkan `TELEGRAM_BOT_TOKEN` asli**.
    - [ ] _(Opsional Live Manual)_ Uji seluruh perintah di HP setelah mengisi token `@BotFather` di `.env` lokal.
  - **Acceptance Criteria (`AC-10`):**
    - [x] Pesan dari `chat_id` selain `TELEGRAM_ADMIN_CHAT_ID` diabaikan tanpa balasan.
    - [x] Seluruh mock test bot lulus 100% di lokal maupun GitHub Actions CI.
  - **Verifikasi:** `.venv/bin/pytest -v tests/test_telegram_bot.py`.

> **Checkpoint 2 (Akhir Sprint 2A & 2B):**
>
> - [x] `pytest -v` lulus 100% termasuk seluruh mock test Telegram tanpa token asli.
> - [x] Runner lokal berjalan mulus baik tanpa maupun dengan `TELEGRAM_BOT_TOKEN`.
> - [x] Kedua branch Sprint 2A & 2B sudah di-merge `--no-ff` ke `main` (siap `git push`).

---

### Sprint 3 (P1): Migrasi DB, Uji Live End-to-End & Siap Go-Live VPS (`v1.0.0`)

_Saran Branch:_ `chore/p1-alembic-and-production-readiness`

- [x] **T-08: Setup Migrasi Database `Alembic` (Siap SQLite → PostgreSQL 16)**
  - **Prioritas:** P1 | **Ukuran:** `S` (4 file) | **Dependensi:** `T-07`
  - **File Target:** `requirements.txt`, `alembic.ini` _(baru)_, `alembic/env.py` _(baru)_, `alembic/versions/0001_initial_phase1.py` _(baru)_
  - **Sub-task Teknis:**
    - [x] Tambahkan `alembic>=1.14.0` ke `requirements.txt` dan instal ke `.venv`.
    - [x] Konfigurasi `alembic/env.py` dalam mode _async_ membaca `get_settings().database_url` dan `Base.metadata`.
    - [x] Generate migrasi awal `0001_initial_phase1` untuk ke-6 tabel Fase 1 (`shop_credentials`, `product_hpp`, `order_profit_records`, `boost_logs`, `promo_runs`, `webhook_events`).
    - [x] Uji `alembic upgrade head` dan `alembic downgrade base` pada database SQLite uji sementara.
  - **Acceptance Criteria:**
    - [x] `alembic upgrade head` menciptakan seluruh 6 tabel bersih tanpa error.
  - **Verifikasi:** `.venv/bin/alembic upgrade head` pada DB baru + `.venv/bin/pytest -v`.

- [ ] **T-09: Verifikasi Live End-to-End Sandbox (_Test Order_ `code=3`, Escrow, & Voucher)**
  - **Prioritas:** P0 (sebelum Go-Live) | **Ukuran:** `S` (1–2 file bila ada penyesuaian payload Shopee) | **Dependensi:** `T-06`, `T-08`
  - **File Target:** `app/modules/profit_radar.py`, `app/modules/reactive_promo.py`, `app/modules/webhook_processor.py`
  - **Sub-task Teknis:**
    - [x] Aktifkan toggle Push **Order Status Update (`code=3`)** di Console Shopee Sandbox (terverifikasi webhook masuk `200 OK`).
    - [ ] Buat 1 _Test Order_ nyata untuk produk uji `NORMAL` (`shop_id=228063536`) di Sandbox dan pastikan webhook diterima (`200 OK`), memicu `get_order_detail` + `get_escrow_detail`, dan menyimpan laba bersih ke `order_profit_records`.
    - [x] Uji `POST /api/promo/evaluate?force_activate=true` (atau via tombol Telegram) untuk memverifikasi `v2.voucher.add_voucher` di Sandbox, lalu hentikan dengan `POST /api/promo/stop` (`/promo_off`) untuk memverifikasi `v2.voucher.end_voucher` & `v2.voucher.delete_voucher`.
    - [x] Sesuaikan parser/payload bila ada perbedaan struktur field respons nyata Shopee Sandbox (lalu tambah regression test-nya): `voucher_code` maks. 5 karakter, diskon persentase minimal `10%`, dan fallback `delete_voucher` untuk voucher *upcoming*.
  - **Acceptance Criteria (`AC-7`, `AC-8`, `AC-9`):**
    - [ ] 1 _Test Order_ Sandbox tercatat di `order_profit_records` dengan nilai `gross`, `escrow`, `hpp`, dan `net_profit` yang cocok dengan Seller Centre Sandbox.
    - [x] Siklus buat → hentikan micro-voucher berhasil `200 OK` di Shopee Sandbox.
  - **Verifikasi:** Log server + query DB `order_profit_records` & `promo_runs` + `pytest -v`.

- [x] **T-10: Uji Stack Produksi Docker Compose & Checklist Go-Live VPS**
  - **Prioritas:** P1 | **Ukuran:** `M` (3–4 file) | **Dependensi:** `T-08`, `T-09`
  - **File Target:** `docker-compose.yml`, `Dockerfile`, `.dockerignore` _(baru)_, `Caddyfile`, `docs/DEPLOYMENT.md` _(baru)_, `CHANGELOG.md` _(baru)_
  - **Sub-task Teknis:**
    - [x] Tambahkan langkah otomatis `alembic upgrade head` pada _entrypoint_ container `api` sebelum menjalankan `uvicorn` serta `.dockerignore` agar `.env`/`.venv` tidak masuk image.
    - [x] Uji `docker compose up --build` lokal (Postgres 16 + Redis 7 + FastAPI + ARQ Worker + Caddy) dan pastikan `/health`, migrasi Alembic Postgres, Redis distributed lock, serta ARQ cron terdaftar tanpa error.
    - [x] Tulis `docs/DEPLOYMENT.md` berisi checklist migrasi VPS (DNS A-record, Caddy Auto-TLS, `DEBUG=false`, `SHOPEE_HOST=https://partner.shopeemobile.com`, rotasi `ADMIN_API_KEY`, backup harian `pg_dump`).
    - [x] Tulis `CHANGELOG.md` untuk rilis `v1.0.0` (tag Git `v1.0.0` siap dibuat kapan saja setelah 1 order uji/live selesai).
  - **Acceptance Criteria:**
    - [x] Seluruh service di `docker-compose.yml` berstatus `healthy`/`running` dan lolos smoke test `/health` + auth `X-API-Key`.
  - **Verifikasi:** `docker compose ps`, `curl -i http://127.0.0.1:8000/health`, dan `.venv/bin/pytest -v`.

> **Checkpoint 3 (Rilis Fase 1 — `v1.0.0` Production-Ready):**
>
> - [ ] Seluruh `AC-1` s.d. `AC-10` pada `PRD.md` terpenuhi dan terverifikasi.
> - [ ] Tag rilis `v1.0.0` dibuat dan di-push ke GitHub.

---

## 5. FASE 2 — Conversion & Experiment Lab _(Terkunci di Belakang Entry Gate)_

> **Entry Gate Wajib Sebelum Mulai Fase 2:**
>
> - [ ] Aplikasi sudah lolos review **Go-Live (Production)** di Shopee Open Platform untuk toko asli AlwaysToUs.
> - [ ] Toko mencapai rata-rata **`>= 5–10 order/hari`** secara stabil minimal selama 2 minggu.

### Sprint 4: Mesin Eksperimen Listing & Diskon

_Saran Branch:_ `feat/phase2-experiment-lab-engine`

- [ ] **T-11: Skema Database Eksperimen & Wrapper Media/Update Produk**
  - **Prioritas:** P2 | **Ukuran:** `M` (4 file) | **Dependensi:** `T-10` + Entry Gate Fase 2
  - **File Target:** `app/db/models.py`, `alembic/versions/0002_phase2_experiments.py`, `app/core/shopee_client.py`, `tests/test_experiment_lab.py` _(baru)_
  - **Sub-task Teknis:**
    - [ ] Tambahkan model `ListingExperiment` (status `draft`/`running`/`completed`/`aborted`, `item_id`, `variant_a_json`, `variant_b_json`, `rotation_days >= 7`, `active_variant`) dan `ExperimentSnapshot` (periode, `order_count`, `gross_idr`, `net_profit_idr`, `clicks_optional`).
    - [ ] Buat migrasi Alembic `0002_phase2_experiments`.
    - [ ] Tambahkan method `upload_image()` (`v2.media_space.upload_image`), `update_item()` (`v2.product.update_item`), dan `add_discount()` (`v2.discount.add_discount`) di `ShopeeClient`.
  - **Acceptance Criteria:**
    - [ ] Validasi menolak `rotation_days < 7` untuk melindungi indeks pencarian SEO produk.
  - **Verifikasi:** `.venv/bin/alembic upgrade head` + `.venv/bin/pytest -v tests/test_experiment_lab.py`.

- [ ] **T-12: Scheduler Rotasi Varian Terjadwal & Rollback Aman**
  - **Prioritas:** P2 | **Ukuran:** `M` (3 file) | **Dependensi:** `T-11`
  - **File Target:** `app/modules/experiment_lab.py` _(baru)_, `app/worker.py`, `app/main.py`
  - **Sub-task Teknis:**
    - [ ] Implementasikan `advance_experiments()` untuk memutar varian A → B setelah `rotation_days` tercapai, mengambil snapshot performa periode sebelumnya dari `order_profit_records`, dan melaporkannya ke Telegram.
    - [ ] Terapkan proteksi _Margin Guard_ sebelum rotasi varian diskon agar eksperimen tidak pernah menjual di bawah `MIN_SAFE_MARGIN_PCT`.
    - [ ] Sediakan endpoint `POST /api/experiments/{id}/abort` untuk mengembalikan listing ke varian baseline (A) seketika.
  - **Acceptance Criteria:**
    - [ ] Rotasi otomatis mengubah foto/diskon sesuai jadwal, mencatat snapshot metrik, dan mendukung _rollback_ 1 klik ke varian awal.
  - **Verifikasi:** `.venv/bin/pytest -v tests/test_experiment_lab.py`.

### Sprint 5: Evaluasi Statistik & Web Dashboard Ringan (Opsional)

_Saran Branch:_ `feat/phase2-analytics-and-dashboard`

- [ ] **T-13: Evaluasi Pemenang Varian & Impor CSV Statistik Klik/CTR Seller Centre**
  - **Prioritas:** P2 | **Ukuran:** `M` (3 file) | **Dependensi:** `T-12`
  - **File Target:** `app/modules/experiment_lab.py`, `app/main.py`, `tests/test_experiment_lab.py`
  - **Sub-task Teknis:**
    - [ ] Buat parser upload CSV statistik performa produk dari Seller Centre (`POST /api/experiments/{id}/import-csv`) untuk melengkapi data _impressions_, _clicks_, dan _CTR_ yang tidak dibuka Open API.
    - [ ] Buat fungsi `summarize_experiment()` yang membandingkan varian A vs B berdasarkan konversi, omzet, dan laba bersih, lalu menandai apakah sampel sudah cukup (`min_orders_per_variant >= 15`).
  - **Acceptance Criteria:**
    - [ ] Laporan eksperimen memberi peringatan `"Sampel belum cukup"` bila order per varian `< 15`, sehingga seller tidak mengambil keputusan prematur.
  - **Verifikasi:** `.venv/bin/pytest -v tests/test_experiment_lab.py`.

- [ ] **T-14: Web Dashboard Ringan (_Read-Only_ Grafik Profit + Editor Tabel HPP)**
  - **Prioritas:** P2 (Opsional) | **Ukuran:** `M` (3–5 file di folder `dashboard/`) | **Dependensi:** `T-13`
  - **File Target:** `dashboard/app.py` _(Streamlit ringan atau Next.js)_, `docker-compose.yml`
  - **Sub-task Teknis:**
    - [ ] Bangun antarmuka ringan yang hanya memanggil REST API FastAPI menggunakan `X-API-Key` (tanpa akses langsung ke DB).
    - [ ] Tampilkan 3 tampilan inti: tren laba bersih harian/mingguan, editor cepat tabel HPP, dan tabel hasil eksperimen Fase 2.
  - **Acceptance Criteria:**
    - [ ] Dashboard berjalan terpisah dan tidak mengubah kontrak maupun SLA backend FastAPI.
  - **Verifikasi:** Smoke test akses lokal + verifikasi seluruh endpoint backend tetap lulus `pytest`.

> **Checkpoint 4 (Rilis Fase 2 — `v2.0.0`):**
>
> - [ ] Minimal 1 eksperimen A/B nyata selesai 14 hari dengan laporan perbandingan laba bersih & konversi.

---

## 6. FASE 3 — AI Customer & Conversion Concierge _(Terkunci di Belakang Entry Gate)_

> **Entry Gate Wajib Sebelum Mulai Fase 3:**
>
> - [ ] Volume chat pembeli mencapai **`>= 15 chat/hari`** sehingga respons manual mulai menghambat _Chat Response Rate_.
> - [ ] Izin akses **Shopee Webchat / Chat API** telah disetujui secara resmi pada akun _Seller In-House System_.

### Sprint 6: Integrasi Chat API & Context Builder Anti-Halusinasi

_Saran Branch:_ `feat/phase3-chat-pipeline-and-context`

- [ ] **T-15: Integrasi Shopee Chat API, Webhook Chat, & Skema Sesi**
  - **Prioritas:** P2 | **Ukuran:** `M` (4 file) | **Dependensi:** `T-10` + Entry Gate Fase 3
  - **File Target:** `app/db/models.py`, `alembic/versions/0003_phase3_ai_concierge.py`, `app/core/shopee_client.py`, `app/modules/webhook_processor.py`
  - **Sub-task Teknis:**
    - [ ] Tambahkan tabel `ChatSession` (tanpa menyimpan PII sensitif mentah — simpan `conversation_id` & hash anonim) dan `ChatDraftLog` (`status: pending/sent/edited/escalated`).
    - [ ] Tambahkan method `get_messages()` dan `send_message()` di `ShopeeClient` sesuai kontrak Shopee Chat API v2.
    - [ ] Tangani event webhook pesan masuk di `webhook_processor.py` menuju antrean asinkron.
  - **Acceptance Criteria:**
    - [ ] Pesan masuk terekam di `chat_draft_logs` tanpa menyimpan nomor telepon/alamat pembeli secara terbuka.
  - **Verifikasi:** `.venv/bin/pytest -v tests/test_ai_concierge.py`.

- [ ] **T-16: Grounded Context Builder (Katalog + Stok + Status Resi Aktual)**
  - **Prioritas:** P2 | **Ukuran:** `M` (3 file) | **Dependensi:** `T-15`
  - **File Target:** `app/modules/ai_concierge.py` _(baru)_, `tests/test_ai_concierge.py` _(baru)_
  - **Sub-task Teknis:**
    - [ ] Buat `build_grounded_context()` yang hanya menyuntikkan fakta terverifikasi dari Shopee API & DB: daftar varian, stok _real-time_, harga aktif, dan status pengiriman pesanan terkait.
    - [ ] Buat detektor niat sensitif (_intent classifier_ berbasis aturan + structured output): komplain rusak, permintaan retur/refund, dan negosiasi di luar promo wajib diberi label `ESCALATE_TO_HUMAN`.
  - **Acceptance Criteria:**
    - [ ] Pertanyaan retur/komplain selalu menghasilkan status `escalated` tanpa draf janji otomatis.
  - **Verifikasi:** `.venv/bin/pytest -v tests/test_ai_concierge.py`.

### Sprint 7: Asisten Draf LLM (_Human-in-the-Loop_) & Guardrail

_Saran Branch:_ `feat/phase3-llm-draft-and-guardrails`

- [ ] **T-17: Generator Draf LLM + Persetujuan `[Kirim]` / `[Edit]` di Telegram**
  - **Prioritas:** P2 | **Ukuran:** `M` (4 file) | **Dependensi:** `T-16`
  - **File Target:** `app/modules/ai_concierge.py`, `app/modules/telegram_bot.py`, `app/config.py`, `tests/test_ai_concierge.py`
  - **Sub-task Teknis:**
    - [ ] Integrasikan SDK LLM (`google-genai` atau `openai` via interface abstrak agar mudah ganti model) dengan _system prompt_ ketat berbasis _grounded context_.
    - [ ] Kirim pesan pembeli + draf jawaban ke Telegram Admin dengan _Inline Keyboard_: `[✅ Kirim Balasan]`, `[✏️ Balas Manual di Seller Centre]`, `[🚫 Abaikan]`.
    - [ ] Saat admin menekan `[✅ Kirim Balasan]`, panggil `ShopeeClient.send_message()` dan tandai `ChatDraftLog.status = "sent"`.
  - **Acceptance Criteria:**
    - [ ] Tidak ada pesan AI yang terkirim otomatis ke pembeli tanpa persetujuan admin (mode _Human-in-the-Loop_ default).
    - [ ] Seluruh unit test berjalan dengan mock LLM client tanpa memanggil API LLM berbayar di CI.
  - **Verifikasi:** `.venv/bin/pytest -v tests/test_ai_concierge.py`.

- [ ] **T-18: Pengingat Batas Pengiriman (`days_to_ship`) & Audit Keamanan Akhir Fase 3**
  - **Prioritas:** P2 | **Ukuran:** `S` (3 file) | **Dependensi:** `T-17`
  - **File Target:** `app/modules/ai_concierge.py`, `app/worker.py`, `tests/test_ai_concierge.py`
  - **Sub-task Teknis:**
    - [ ] Tambahkan job berkala mengecek pesanan `READY_TO_SHIP` yang mendekati tenggat `ship_by_date` (< 12 jam) dan mengirim pengingat prioritas ke Telegram.
    - [ ] Audit seluruh log & prompt LLM untuk memastikan tidak ada kebocoran `partner_key`, `access_token`, atau PII pembeli ke pihak ketiga.
  - **Acceptance Criteria:**
    - [ ] Pesanan mendekati batas kirim memicu 1 kali pengingat (idempoten, tidak spam berulang tiap jam).
  - **Verifikasi:** `.venv/bin/pytest -v` + audit grep log & prompt.

> **Checkpoint 5 (Rilis Fase 3 — `v3.0.0`):**
>
> - [ ] _Chat Response Rate_ terjaga tinggi dengan waktu draf `< 10 detik`, `0` halusinasi harga/stok, dan `0` kebocoran PII.

---

## 7. Matriks Risiko & Peluang Paralelisasi

| Pekerjaan                               | Bisa Paralel?                                 | Risiko Utama                                         | Mitigasi                                                   |
| :-------------------------------------- | :-------------------------------------------- | :--------------------------------------------------- | :--------------------------------------------------------- |
| `T-01` → `T-02` → `T-03` (Sprint 1)     | Sekuensial (cepat, < 1 hari)                  | Endpoint admin lupa diproteksi saat di-tunnel        | Wajib cek dengan test otomatis untuk tiap route `/api/*`   |
| `T-04` (Sync/Stock) & `T-06` (Promo UI) | Bisa paralel setelah `T-03`                   | Perbedaan field stok/voucher di Shopee Sandbox       | Uji live langsung di `T-09` & simpan fixture respons asli  |
| `T-08` (Alembic)                        | Sekuensial sebelum migrasi Postgres           | Drift antara `models.py` dan tabel SQLite lama       | Uji `alembic upgrade head` pada DB bersih + backup DB lama |
| Fase 2 & Fase 3                         | Dikerjakan **hanya** setelah Entry Gate lolos | _Over-engineering_ sebelum toko tembus 10 order/hari | Patuhi Entry Gate; fokus menumbuhkan omzet di Fase 1 dulu  |
