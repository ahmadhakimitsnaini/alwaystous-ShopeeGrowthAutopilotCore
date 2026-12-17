# Panduan Deployment Produksi VPS (`docs/DEPLOYMENT.md`)

Dokumen ini berisi checklist lengkap untuk memigrasikan **AlwaysToUs — Shopee Growth Autopilot Core** dari mode lokal Sandbox ke VPS Linux produksi menggunakan **Docker Compose** (PostgreSQL 16 + Redis 7 + FastAPI + ARQ Worker + Caddy 2 Auto-TLS).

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
| `DEBUG` | `false` *(wajib agar raw body webhook tidak tercatat di log)* |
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
| `POSTGRES_PASSWORD` | Password kuat khusus produksi |
| `TELEGRAM_BOT_TOKEN` | Token bot produksi dari `@BotFather` |
| `TELEGRAM_ADMIN_CHAT_ID` | Chat ID eksklusif pemilik toko |
| `REACTIVE_PROMO_AUTO_ACTIVATE` | `false` *(pertahankan mode semi-otomatis + konfirmasi Telegram)* |

---

## 3. Menjalankan Stack Produksi
```bash
# Build dan jalankan seluruh container di background
docker compose up -d --build

# Pastikan seluruh layanan berstatus healthy/running
docker compose ps

# Pantau log migrasi Alembic & startup API
docker compose logs -f api worker caddy
```
> Container `api` otomatis menjalankan `alembic upgrade head` melalui `scripts/entrypoint.sh` sebelum menyalakan `uvicorn`.

---

## 4. Smoke Test Pasca-Deploy
1. **Health Check Publik (200 OK):**
   ```bash
   curl -i https://shop.alwaystous.id/health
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

## 5. Backup Harian PostgreSQL & Rotasi Kunci
Tambahkan cron harian di host VPS (`crontab -e`) untuk backup otomatis setiap pukul 03:00 WIB (retensi 14 hari):

```cron
0 20 * * * mkdir -p /var/backups/alwaystous && docker compose -f /opt/alwaystous/docker-compose.yml exec -T postgres pg_dump -U alwaystous alwaystous | gzip > /var/backups/alwaystous/alwaystous_$(date +\%Y\%m\%d).sql.gz && find /var/backups/alwaystous -name "*.sql.gz" -mtime +14 -delete
```

### Prosedur Restore Cepat
```bash
gunzip -c /var/backups/alwaystous/alwaystous_YYYYMMDD.sql.gz | docker compose exec -T postgres psql -U alwaystous alwaystous
```

### Prosedur Rollback Aplikasi
```bash
git checkout <tag-atau-commit-sebelumnya>
docker compose up -d --build
```
