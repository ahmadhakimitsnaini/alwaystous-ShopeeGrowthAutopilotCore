# Panduan Deployment Produksi VPS (`docs/DEPLOYMENT.md`)

Dokumen ini berisi checklist lengkap untuk memigrasikan **AlwaysToUs — Shopee Growth Autopilot Core** dari mode lokal Sandbox ke VPS Linux produksi menggunakan **Docker Compose** (PostgreSQL 16, Redis 7, FastAPI, ARQ, konsumen Telegram, dan Caddy 2).

---

## 1. Prasyarat VPS & DNS
- **Spesifikasi Minimum:** Linux Ubuntu 22.04/24.04 LTS, 1–2 vCPU, 1–2 GB RAM, 20 GB SSD.
- **Docker Engine & Docker Compose Plugin** terpasang (`docker compose version`).
- **DNS A-Record:** Arahkan subdomain (mis. `shop.alwaystous.id`) ke IP publik VPS Anda.
- **Firewall (`ufw`):** Buka hanya port `22` (SSH), `80` (HTTP ACME challenge), dan `443` (HTTPS). Jangan ekspos port `5432` (PostgreSQL) atau `6379` (Redis) ke publik.

---

## 2. Konfigurasi `.env` Produksi
Salin `.env.example` menjadi `.env` di VPS lalu pastikan pengaturan wajib berikut:

| Variabel | Nilai Produksi Wajib |
| :--- | :--- |
| `APP_ENV` | `production` |
| `DEBUG` | `false` |
| `APP_DOMAIN` | Domain publik Anda (mis. `shop.alwaystous.id`) untuk `Caddyfile` |
| `PUBLIC_BASE_URL` | `https://shop.alwaystous.id` |
| `SHOPEE_HOST` | `https://partner.shopeemobile.com` |
| `SHOPEE_PARTNER_ID` | Live Partner ID (setelah App Review Go-Live) |
| `SHOPEE_PARTNER_KEY` | Live API Partner Key |
| `SHOPEE_PUSH_PARTNER_KEY` | Live Push Partner Key (kosongkan jika sama dengan API Key) |
| `SHOPEE_SHOP_ID` | Live Shop ID toko AlwaysToUs |
| `SHOPEE_REDIRECT_URL` | `https://shop.alwaystous.id/oauth/callback` |
| `TOKEN_ENCRYPTION_KEY` | Kunci Fernet acak unik produksi (jangan pakai ulang kunci Sandbox) |
| `ADMIN_API_KEY` | Kunci acak kuat minimal 32 karakter (`openssl rand -hex 32`) |
| `POSTGRES_PASSWORD` | Password kuat khusus database. Compose mewajibkan nilai ini. Pada volume lama, gunakan password role yang sudah berlaku sampai rotasinya dilakukan. |
| `TELEGRAM_BOT_TOKEN` | Token bot produksi dari `@BotFather` |
| `TELEGRAM_ADMIN_CHAT_ID` | Chat ID eksklusif pemilik toko |
| `REACTIVE_PROMO_AUTO_ACTIVATE` | `false` selama verifikasi operasional. |
| `REACTIVE_PROMO_ALLOW_SHOP_VOUCHER` | `false` sampai cakupan voucher seluruh toko disetujui dan diuji di sandbox. |
| `PROFIT_REQUIRE_COMPLETED` | `true` untuk menghitung laba setelah pesanan selesai, escrow tersedia, dan HPP lengkap. |

---

## 3. Menjalankan Stack Produksi
```bash
# Build dan jalankan seluruh container di background
docker compose up -d --build

# Pastikan seluruh layanan berstatus healthy/running
docker compose ps

# Pantau log migrasi Alembic & startup API
docker compose logs -f api worker telegram caddy
```
Container `api` menjalankan migrasi Alembic sebelum Uvicorn. Buat backup sebelum upgrade. Empat migrasi audit mempertahankan data lama. Baris HPP nol lama memerlukan verifikasi ulang. Laba historis akan tampil sebagai menunggu verifikasi sampai rekonsiliasi memperoleh data yang cukup.

Akses publik masuk melalui Caddy pada port 80/443. Port API 8000 terikat ke loopback untuk pemeliharaan di host. Jalankan satu konsumen per token Telegram. Untuk stack Compose, gunakan service `telegram` dan jadwal ARQ dari service `worker`.

---

## 4. Smoke Test Pasca-Deploy
1. **Health Check Publik (200 OK):**
   ```bash
   curl -i https://shop.alwaystous.id/health
   curl -i https://shop.alwaystous.id/ready
   ```
2. **Proteksi Endpoint Admin (`401` tanpa kunci, `200` dengan `X-API-Key`):**
   ```bash
   curl -i https://shop.alwaystous.id/api/hpp
   curl -i -H "X-API-Key: $ADMIN_API_KEY" https://shop.alwaystous.id/api/hpp
   ```
3. **Verifikasi Push Webhook (`code=0`):**
   - Masukkan `https://shop.alwaystous.id/webhooks/shopee` pada halaman *Push Mechanism* Shopee Open Platform Console dan klik **Verify & Save**.
4. **Otorisasi OAuth Toko Live:**
   - Ambil tautan dari `GET /oauth/authorize-url` (dengan header `X-API-Key`), buka di browser, dan selesaikan otorisasi toko asli.

---

Periksa `/ready` selepas worker berjalan. Status 503 berarti DB atau Redis bermasalah, heartbeat worker kedaluwarsa, atau ada webhook tertunda lebih dari 15 menit. Periksa status koneksi dan log worker. Kotak masuk mencoba kembali webhook yang gagal dengan jeda bertahap. Notifikasi Telegram dikirim setelah data berhasil disimpan. Gangguan pengiriman pesan dapat menyebabkan satu notifikasi terlewat, sementara data pesanan tetap tersedia.

Di sandbox, uji satu order sampai data tampil di laporan, ulangi pengiriman webhook identik, dan pastikan perubahan status yang sah tetap diproses. Uji bot dengan `/status`, kemudian persetujuan promo dan `/promo_off` setelah cakupan voucher diizinkan untuk sandbox.

## 5. Menyelesaikan tindakan dengan hasil belum pasti

- **Voucher.** Ambil ID run dan kode dari `GET /api/promo/runs`. Cocokkan kode di Seller Centre. Panggil `POST /api/promo/runs/{id}/reconcile` dengan `voucher_code` serta `confirmed_status` bernilai `active` atau `inactive`. Sertakan `voucher_id` untuk status aktif. Setelah voucher aktif tercatat, gunakan `/promo_off` atau endpoint admin penghentian. Proses yang terhenti saat aktivasi atau penghentian baru dapat direkonsiliasi manual setelah lima menit.
- **Listing.** Ambil `publication_key` dari `GET /api/products/publications`. Cari listing berdasarkan nama dan SKU di Seller Centre. Untuk hasil pembuatan yang belum pasti, hubungkan listing yang benar melalui `POST /api/products/publications/{publication_key}/reconcile` dengan `item_id`. Setelah itu, kirim ulang pengajuan asli untuk meneruskan varian dan HPP. Bila Shopee telah membuat varian, pengulangan membaca ID varian berdasarkan kombinasi tier. Jika Shopee memastikan belum punya varian, endpoint rekonsiliasi dapat membuka tahap inisialisasi kembali setelah lima menit.
- **Pengajuan belum menghasilkan listing.** Jika pemeriksaan Seller Centre memastikan tidak ada listing yang dibuat, buat pengajuan baru dengan `submission_id` yang berbeda. Kolom tersebut tersedia untuk JSON dan CSV. Gunakan pengajuan dan gambar yang sama saat melanjutkan listing yang sudah ada.
- **HPP nol.** Jika biaya benar-benar nol, kirim `zero_hpp_confirmed=true` melalui API HPP. Padankan biaya varian memakai `model_id` ketika voucher akan mencakup produk bervarian.

## 6. Backup dan latihan restore

Jalankan skrip dari cron pada host yang dapat memakai Docker, misalnya pukul 20.00 UTC atau 03.00 WIB pada hari berikutnya.

```cron
0 20 * * * /bin/sh /opt/alwaystous/scripts/backup-postgres.sh /var/backups/alwaystous
```

Skrip menyimpan dump ke berkas sementara dan memeriksa apakah seluruh arsip dapat dibaca sebelum memindahkannya ke nama final. Rotasi 14 hari berjalan setelah backup berhasil.

Lakukan latihan restore ke database terpisah dan kosong. Pilih file backup yang akan diuji sebagai argumen:

```bash
docker compose exec -T postgres createdb -U alwaystous alwaystous_restore_test
docker compose exec -T postgres pg_restore --exit-on-error -U alwaystous \
  -d alwaystous_restore_test < /var/backups/alwaystous/FILE.dump
docker compose exec -T postgres psql -U alwaystous -d alwaystous_restore_test \
  -c 'select version_num from alembic_version'
```

Bandingkan jumlah order, event yang sudah diproses, dan sampel keterkaitan produk dan HPP dengan database sumber atau catatan saat backup. Simpan hasil pemeriksaan bersama arsip. Untuk rollback, cocokkan target versi aplikasi dengan skema database dan uji jalurnya pada salinan data terlebih dahulu.
