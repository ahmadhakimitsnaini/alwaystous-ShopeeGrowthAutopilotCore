# AlwaysToUs — Shopee Growth Autopilot Core

## Problem Statement
> **How Might We:** *Bagaimana kita membangun sistem integrasi Shopee Open Platform yang modular dan otomatis untuk toko rintisan (<10 SKU, <5 order/hari) agar konsisten menjaga visibilitas organik, memecah kebuntuan order lewat promo reaktif, dan mengawal margin bersih menuju target 10 order/hari—tanpa beban perawatan UI yang rumit?*

## Recommended Direction
**Arah A: Growth Autopilot Core** dibangun sebagai *backend service* Python (`FastAPI` + `ARQ/Redis` + `PostgreSQL/SQLite` + `Telegram Bot`) dengan arsitektur modular:
1. **Core Integration Layer:** OAuth 2.0 auto-refresh (dengan *lock* & enkripsi *at-rest*), HMAC-SHA256 request signer, dan penerima Webhook terverifikasi (`url|raw_body`) yang merespons `200 OK < 3 detik`.
2. **Fase 1 (MVP):** Auto-Boost 5 SKU tiap 4 jam, Order & Stock Alert ke Telegram, Radar Profit Riil (`Order` + `Escrow` vs HPP), dan Promo Reaktif berbasis momentum order + batas margin aman.
3. **Ekstensi Masa Depan (Plug-and-Play):**
   - **Fase 2:** `experiment_lab` (rotasi listing/diskon terjadwal & evaluasi performa).
   - **Fase 3:** `ai_concierge` (asisten chat LLM berbasis katalog, stok, & status resi aktual).

## Key Assumptions to Validate
- [ ] Akun *Seller In-House System* dapat naik dari Sandbox ke *Production/Live* dengan akses modul `product`, `order`, `voucher`/`discount`, dan `payment`.
- [ ] Siklus *auto-refresh* `access_token` (4 jam) dan penerima webhook `<3 detik` stabil di Sandbox v2 selama 3–7 hari berturut-turut.
- [ ] Produk memiliki harga/foto/judul dasar yang kompetitif sehingga visibilitas dari *Auto-Boost* & *Reactive Promo* terkonversi menjadi transaksi.
- [ ] Rincian biaya dari `v2.payment.get_escrow_detail` cocok dengan laporan keuangan aktual di Seller Centre.

## MVP Scope (Fase 1)
- **Masuk MVP:** Core OAuth/HMAC/Webhook, Auto-Boost 4 jam, Order & Low-Stock Alert Telegram, Radar Profit HPP vs Escrow, Promo Reaktif aman margin (`/promo_off` darurat).
- **Keluar dari MVP (*Not Doing*):**
  - Web dashboard admin panel (diganti Telegram Bot untuk kecepatan & efisiensi).
  - Sinkronisasi multi-channel (Tokopedia/TikTok Shop).
  - AI Chat auto-reply (ditunda ke Fase 3).
  - A/B testing otomatis (ditunda ke Fase 2 setelah 5+ order/hari).
  - Manajemen Shopee Ads via API (akses terbatas partner khusus).
