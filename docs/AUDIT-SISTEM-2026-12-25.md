# Audit sistem AlwaysToUs · 25 Desember 2026

**Keputusan yang disarankan.** Pertahankan pengawasan manual untuk aktivasi voucher dan periksa kelengkapan biaya sebelum memakai ringkasan profit untuk keputusan harga. Tiga syarat utama sebelum mengandalkan autopilot produksi adalah hasil margin yang dapat dipercaya, pemulihan event setelah gangguan, dan jalur persetujuan serta penghentian voucher yang bekerja pada konfigurasi deployment sebenarnya.

Audit mencakup checkout `a13e6bd` pada cabang `main`. Bukti berasal dari PRD, arsitektur, runbook, kode, konfigurasi Compose, tes lokal dan simulasi data sintetis. Frekuensi kejadian, konfigurasi VPS aktual, kondisi akun, transaksi toko, SLA aktual, dan pencapaian target 10 order/hari berada di luar bukti yang diperiksa. Prioritas di bawah menimbang dampak terhadap uang, kendali pemilik, dan kemungkinan memulihkan operasi.

## Cara sistem bekerja

| Alur | Implementasi dan sumber data | Ketergantungan yang menentukan hasil |
|---|---|---|
| Otorisasi dan perintah | FastAPI melindungi API administrasi dengan kunci. Callback OAuth menyimpan kredensial terenkripsi per toko. Klien bersama menangani panggilan Shopee dan refresh token. | Konfigurasi identitas toko, rahasia yang valid, dan koordinasi refresh antarproses. |
| Pesanan dan profit | Webhook diverifikasi lalu dicatat di DB. Untuk pembaruan pesanan, pemroses mengambil detail order dan escrow, mencocokkan HPP per varian atau induk, menyimpan hasil per order, lalu mengirim notifikasi. | Keberhasilan HTTP penerimaan, keberhasilan pemrosesan, dan finalitas escrow merupakan tiga keadaan berbeda. |
| Katalog dan publikasi | Sinkronisasi memperbarui katalog dan mempertahankan HPP lama. Publisher menerima produk atau CSV, memeriksa gambar dan margin, membuat listing, menginisialisasi varian, lalu menyimpan HPP. | Satu operasi melintasi Shopee dan beberapa penulisan DB. ID listing yang sudah dibuat harus dapat ditemukan setelah gangguan. |
| Pertumbuhan | Boost memilih kandidat sesuai prioritas, memeriksa cooldown dan membatasi slot. Promo mengukur waktu sejak order, mengevaluasi margin lalu merekomendasikan atau mengaktifkan voucher. | Riwayat order lokal memengaruhi deteksi toko sepi. Kelengkapan katalog dan biaya memengaruhi keputusan diskon. |
| Operasi | Runner lokal menggabungkan API, APScheduler dan polling Telegram. Compose memisahkan Caddy, API, PostgreSQL, Redis dan worker ARQ. Worker menjalankan cron dan mengirim pesan Telegram. | Setiap topologi memerlukan jalur masuk perintah dan satu penanggung jawab untuk setiap jadwal. |

Pemisahan modul memungkinkan perbaikan per alur. Pertahankan verifikasi webhook, pemeriksaan kunci admin, default publikasi UNLIST, migrasi Alembic, dan tes yang memakai layanan tiruan. Fase 2 dan 3 masih tercatat sebagai rencana dalam PRD. Ukuran keberhasilan teknis Fase 1 yang paling relevan adalah berapa banyak order dapat ditelusuri sampai laba terverifikasi dan berapa banyak tindakan toko dapat dikonfirmasi hasil akhirnya.

## Temuan prioritas tinggi

### 1. Modal belum diisi dapat meloloskan voucher dan menaikkan laba yang dilaporkan

Sinkronisasi menyimpan SKU baru dengan HPP 0 dan menganggap nilai tersebut perlu dilengkapi. Penjaga margin menerima HPP 0 dan menghitung rata-rata sederhana seluruh baris berharga positif. Radar Profit hanya menandai HPP hilang ketika pencarian menghasilkan nilai kosong. Akibatnya dua modul hilir membaca placeholder sebagai modal sah. [Sinkronisasi katalog](../app/modules/catalog_sync.py#L207) · [Evaluasi margin](../app/modules/reactive_promo.py#L66) · [Perhitungan order](../app/modules/profit_radar.py#L67)

**Bukti simulasi lokal.** Dua SKU masing-masing dijual Rp100.000, dengan HPP tersimpan Rp0 dan Rp95.000. Menggunakan estimasi biaya 8,5% dalam kode, usulan diskon 10% dan ambang 15%, fungsi menghasilkan keputusan lolos dengan margin rata-rata 34%. Margin SKU kedua setelah diskon menurut rumus yang sama adalah −13,5%. Dalam simulasi order terpisah, escrow Rp90.000 dan HPP tersimpan Rp0 menghasilkan laba Rp90.000 dengan penanda HPP hilang bernilai salah. Angka ini sintetis. Tarif 8,5% adalah asumsi aplikasi.

**Perbaikan dan uji penerimaan.** Bedakan HPP terverifikasi, HPP belum diisi, dan biaya nol yang sengaja disahkan. Tandai nol historis untuk ditinjau. Evaluasi SKU yang dapat menggunakan voucher berikut variannya. Untuk voucher seluruh toko, tahan aktivasi bila ada SKU yang datanya belum lengkap atau marginnya di bawah batas yang disepakati. Kedua kasus simulasi wajib memunculkan alasan penahanan yang terlihat pemilik.

### 2. Escrow yang belum tersedia dapat masuk ke laporan laba

Saat pembacaan escrow gagal atau detail pendapatan belum tersedia, sinkronisasi dapat memakai omzet sebagai escrow. Ringkasan menjumlahkan seluruh order selain dua status pembatalan, termasuk baris yang HPP-nya belum lengkap. Digest harian menyebut hasil agregat sebagai laba bersih. Order beromzet Rp100.000 dan HPP Rp70.000 dapat tercatat berlaba Rp30.000 selama escrow belum diketahui. [Sinkronisasi](../app/modules/profit_radar.py#L177) · [Agregasi](../app/modules/profit_radar.py#L245) · [Digest](../app/worker.py)

**Perbaikan dan uji penerimaan.** Simpan status verifikasi escrow dan HPP secara terpisah, tampilkan jumlah order dan nominal sementara terpisah dari laba terverifikasi, lalu jadwalkan rekonsiliasi. Uji satu order yang mula-mula belum memiliki escrow lalu menerima pencairan Rp85.000. Laba terverifikasi akhirnya harus Rp15.000 tepat sekali. Terapkan rekonsiliasi juga terhadap data historis sebelum memakai tren laba.

### 3. Webhook dapat tercatat tetapi pekerjaannya tertinggal atau berulang

Router melakukan commit event sebelum mengantrekan pekerjaan, membuka pool Redis per permintaan, dan menunggu hasil enqueue sebelum menjawab. Saat antrean gagal, pekerjaan dialihkan ke proses API. Tabel event tidak memiliki identitas pengiriman unik. Pemroses juga menangkap kegagalan dan dapat kembali normal setelah mencatat pesan error. Mati proses setelah commit dapat meninggalkan event tertunda. Pengiriman ulang dapat memicu panggilan Shopee dan notifikasi tambahan, meskipun order memiliki nomor unik. Keterlambatan sinkronisasi juga dapat membuat toko tampak sepi saat sebenarnya ada order. [Penerimaan](../app/core/webhook_router.py#L125) · [Model event](../app/db/models.py#L117) · [Pemroses](../app/modules/webhook_processor.py#L29)

**Perbaikan dan uji penerimaan.** Gunakan tabel event sebagai kotak masuk persisten. Simpan identitas pengiriman yang stabil menurut kontrak provider, klaim pekerjaan secara atomik, catat percobaan dan jadwalkan ulang pekerjaan tertunda. Bedakan pengiriman ulang dari perubahan status yang sah untuk order yang sama. Sertakan deduplikasi notifikasi dan pemantauan umur event tertua. Uji restart antara commit dan enqueue, dua pengiriman identik, dan dua pembaruan status berbeda. Ukur latensi penerimaan terhadap target PRD rata-rata <500 ms dan batas 3 detik saat Redis lambat.

### 4. Topologi Docker belum menutup alur persetujuan dan penghentian lewat Telegram

Worker produksi dapat mengirim rekomendasi dengan tombol. Penerimaan callback tombol dan perintah membutuhkan dispatcher Telegram. Polling aktif di runner lokal, sedangkan Compose menjalankan Uvicorn dan worker ARQ. Pada stack Compose bawaan saja, pemilik dapat menerima rekomendasi tanpa ada proses yang menangani klik atau perintah /promo_off. Endpoint HTTP penghentian promo tetap tersedia untuk admin. [Compose](../docker-compose.yml#L29) · [Polling lokal](../app/local_runner.py#L150) · [Handler Telegram](../app/modules/telegram_bot.py#L633)

**Perbaikan dan uji penerimaan.** Jalankan satu konsumen Telegram yang hanya menangani pesan dan callback, dengan koneksi DB yang sama seperti API dan worker. Uji pengiriman rekomendasi, persetujuan, konfirmasi voucher, dan penghentian menggunakan toko sandbox pada topologi Compose. Periksa hasil di sisi provider dan DB, serta pastikan hanya satu scheduler yang menjalankan tiap tugas.

### 5. Persetujuan lama atau bersamaan dapat mengubah voucher tanpa pemeriksaan ulang

Evaluasi awal hanya mencari promo aktif. Rekomendasi yang menunggu dapat terbuat lagi. Handler persetujuan membaca status, memanggil Shopee, kemudian menyimpan hasil. Jika jadwal sudah lewat, handler menggeser periode ke depan dan tidak menghitung ulang HPP atau margin. Respons tanpa voucher_id juga dapat menghasilkan status aktif, sementara fungsi stop dapat menandai voucher tersebut selesai tanpa konfirmasi Shopee. [Evaluasi](../app/modules/reactive_promo.py#L107) · [Penghentian](../app/modules/reactive_promo.py#L239) · [Persetujuan](../app/modules/reactive_promo.py#L294)

**Perbaikan dan uji penerimaan.** Beri rekomendasi masa berlaku, periksa kembali biaya, promo aktif dan kondisi toko saat disetujui, lalu klaim rekomendasi dengan pembaruan status bersyarat sebelum memanggil provider. Simpan status menunggu rekonsiliasi jika penciptaan atau penghentian belum pasti. Uji persetujuan paralel, perubahan HPP sebelum klik, dan respons tanpa ID. Satu rekomendasi hanya boleh berakhir dengan satu voucher terkonfirmasi.

## Temuan deployment, akses, dan ketahanan

| Prioritas | Bukti dan dampak | Perbaikan dan verifikasi |
|---|---|---|
| Tinggi sebelum akses publik | Compose menerbitkan port API 8000 di host, terpisah dari Caddy. Paparan aktual bergantung pada firewall. Caddy membaca APP_DOMAIN tetapi service tersebut tidak menerima variabel itu dari konfigurasi bawaan. Domain yang ditulis sesuai runbook di .env saja belum cukup. [Compose](../docker-compose.yml#L48) · [Caddyfile](../Caddyfile) | Jadikan Caddy pintu masuk publik tunggal, atau ikat port pemeliharaan ke loopback bila diperlukan. Teruskan APP_DOMAIN secara eksplisit. Uji resolusi domain dan HTTPS serta akses port pada staging. [Publikasi port Docker](https://docs.docker.com/engine/network/port-publishing/) · [Environment Compose](https://docs.docker.com/compose/how-tos/environment-variables/set-environment-variables/) |
| Tinggi sebelum akses publik | Kunci admin contoh berupa string tak kosong, dan pemeriksaan hanya menolak kunci kosong atau tidak cocok. Compose juga memakai password DB bawaan bila variabel kosong. Ini risiko konfigurasi instalasi baru. Keadaan rahasia produksi belum diperiksa. [Template](../.env.example#L22) · [Pemeriksaan admin](../app/core/security.py#L68) · [PostgreSQL](../docker-compose.yml#L7) | Validasi konfigurasi produksi saat startup, tolak placeholder dan wajibkan password DB eksplisit. Uji konfigurasi kosong, contoh, dan konfigurasi valid menggunakan nilai sintetis. |
| Tinggi untuk publikasi berulang | Listing dibuat sebelum varian dan HPP tersimpan. Kegagalan setelah add_item dapat meninggalkan listing parsial. Pengulangan baris CSV mulai lagi dari awal. [Publisher](../app/modules/product_publisher.py#L584) | Catat upaya dan ID listing sedini mungkin, beri identitas stabil untuk setiap pengajuan, sediakan rekonsiliasi untuk respons yang hilang. Uji kegagalan setelah pembuatan listing dan saat menulis HPP varian. Percobaan ulang harus menyelesaikan listing yang sama. |
| Menengah | Ketika koneksi Redis untuk lock refresh bermasalah, mekanisme cadangan hanya mengunci dalam satu proses. API dan worker dapat menyegarkan token yang sama secara bersamaan pada kondisi tersebut. [Token manager](../app/core/token_manager.py#L64) | Gunakan koordinasi bersama melalui DB atau tunda refresh sampai koordinasi pulih. Uji dua proses dengan satu kredensial kedaluwarsa dan Redis tidak tersedia. |
| Menengah | Mode debug secara default aktif. Handler webhook yang menolak permintaan dapat mencatat bagian isi dan header autentikasi. Runbook mengandalkan operator untuk menonaktifkan debug. [Konfigurasi](../app/config.py#L18) · [Router](../app/core/webhook_router.py#L104) | Simpan ID korelasi, ukuran dan hasil validasi saja. Uji log menggunakan penanda sintetis dan pastikan penanda tidak tercatat pada kedua mode. |
| Menengah | Health API mengembalikan status konstan. CI menjalankan pytest, tetapi workflow tidak menyediakan PostgreSQL dan Redis. Stack yang lolos validasi sintaks masih dapat kehilangan pekerja atau koneksi setelah startup. [Health](../app/main.py#L77) · [CI](../.github/workflows/ci.yml) | Pertahankan pemeriksaan proses yang ringan. Tambahkan pemeriksaan kesiapan DB, heartbeat worker dan usia antrean, lalu smoke test migrasi dan satu siklus event menggunakan PostgreSQL serta Redis. |
| Menengah | Contoh backup menjalankan pg_dump melalui gzip dalam pipeline. Kegagalan dump dapat tertutup oleh keberhasilan gzip, sementara file keluaran sudah dibuat dan rotasi dapat berjalan. [Runbook](../docs/DEPLOYMENT.md#L71) | Periksa hasil dump sebelum mempromosikan file sementara menjadi arsip harian, lalu lakukan rotasi. Uji restore ke DB terpisah dan cocokkan jumlah serta relasi data sampel sebelum mengandalkan backup. |

## Verifikasi yang dilakukan

- Konfigurasi Compose lolos `docker compose config --quiet`. Pemeriksaan ini memvalidasi konfigurasi dan tidak membuktikan konektivitas, sertifikat atau perilaku VPS.
- Pada virtual environment proyek, pytest berhenti saat koleksi empat modul. Paket cryptography 51.0.1 yang terpasang merujuk ke libssl.4.dylib yang tidak tersedia di mesin ini. Tes migrasi SQLite dapat dijalankan sendiri dan lulus.
- Dengan Python 3.12 dari virtual environment yang sama dan cryptography 49.0.0 dari cache lokal melalui PYTHONPATH, **30 tes lulus**. Versi alternatif memenuhi rentang requirements.txt. Untuk hasil yang dapat diulang, validasi instalasi bersih pada target deployment, simpan versi dependensi yang lulus dan periksa impor saat build.
- Simulasi HPP dan margin di atas menjalankan fungsi aplikasi langsung. Temuan lain berasal dari penelusuran kode dan konfigurasi. Tidak ada penulisan ke Shopee, pengiriman Telegram, percobaan serangan, maupun verifikasi transaksi produksi.

## Urutan pelaksanaan

1. **Sebelum mengandalkan angka dan promo.** Selesaikan status HPP dan escrow, perbaiki perhitungan per SKU, bangun rekonsiliasi, lalu uji masa berlaku, konkurensi dan penghentian voucher. Untuk data lama, ukur jumlah order sementara dan SKU dengan HPP belum diketahui sebelum menghitung ulang.
2. **Sebelum membuka deployment produksi.** Tutup akses langsung API yang tidak diperlukan, validasi konfigurasi rahasia dan domain, aktifkan konsumen Telegram, lalu uji siklus persetujuan sampai penghentian di sandbox. Pastikan operator bisa mengetahui jika konsumen berhenti.
3. **Sebelum menaikkan volume otomatisasi.** Selesaikan pemulihan webhook dan publikasi parsial. Jalankan tes gangguan pada PostgreSQL dan Redis, ukur latensi webhook dan umur antrean, lalu lakukan latihan restore. Bukti penerimaan berupa hasil uji dan rekonsiliasi DB dengan provider.
4. **Sesudah alur inti stabil.** Pantau per hari jumlah order masuk versus tersinkron, proporsi laba terverifikasi, tindakan promo berstatus belum pasti, dan listing parsial. Gunakan data tersebut untuk menilai kesiapan eksperimen pertumbuhan Fase 2.

## Tindak lanjut di repositori

| Temuan | Perubahan yang dikerjakan | Bukti dan batas verifikasi |
|---|---|---|
| HPP kosong dan margin | HPP nol memerlukan konfirmasi eksplisit. Margin promo memakai nilai terendah dari SKU yang diperiksa. Jalur aktivasi memeriksa katalog, varian, harga, serta HPP terkini. | Regresi SKU dengan biaya kosong dan margin negatif diuji. Cek katalog pada akun sandbox sebelum mengizinkan voucher toko. |
| Escrow dan pelaporan | Laporan membedakan pesanan sementara dari laba terverifikasi. Job rekonsiliasi memeriksa kembali catatan lama dan pesanan yang belum lengkap. | Skenario Rp100.000 omzet, Rp70.000 HPP, dan Rp85.000 escrow menghasilkan laba Rp15.000 tepat satu kali. Default sementara mensyaratkan pesanan selesai. |
| Pemulihan webhook | Event masuk dicatat di DB sebelum ACK. Identitas dihitung dari JSON kanonik. Worker mengklaim event secara atomik dan mengambil ulang klaim kedaluwarsa. | Tes mencakup pengiriman identik dan worker mengambil alih event yang tertinggal. Jika provider mengubah isi payload pada redelivery, identitas payload dapat berubah. Latensi di staging belum diukur. Telegram dikirim setelah penyimpanan; pesan dapat terlewat saat koneksi Telegram gagal. |
| Kendali Telegram dan deployment | Compose memiliki konsumen Telegram terpisah, port API terikat ke loopback, Caddy menerima domain, dan password database wajib. Aplikasi menolak kunci admin placeholder. | Sintaks Compose tervalidasi. Siklus Telegram dengan token nyata, DNS dan TLS VPS masih memerlukan pemeriksaan sandbox/staging. |
| Siklus promo | Persetujuan kedaluwarsa setelah 30 menit secara default. Aktivasi memeriksa ulang keadaan toko, mengklaim satu promo, serta mencatat respons yang belum pasti untuk rekonsiliasi. | Uji menahan persetujuan setelah HPP berubah. Pemilik perlu mengonfirmasi cakupan voucher sebelum aktivasi seluruh toko diizinkan. |
| Publikasi parsial | Pengajuan identik memakai tahap yang tersimpan. ID varian dipadankan berdasarkan kombinasi tier. Penulisan HPP dan penyelesaian pengajuan memakai satu transaksi. | Uji mengulang publikasi setelah gagal menulis HPP varian tanpa membuat listing atau varian kedua. Bila ID listing hilang pada respons provider, operator perlu mencocokkan listing di Seller Centre. |
| Refresh, log, readiness, backup | Refresh tertunda bila lock bersama gagal. Log webhook tidak memuat isi atau signature. Endpoint kesiapan memeriksa DB, umur antrean, dan worker. Skrip backup memvalidasi arsip sebelum rotasi. | Migrasi dan pemulihan event diuji dengan PostgreSQL serta Redis lokal. Dump lokal berhasil dipulihkan ke DB terpisah dan versi migrasi serta event hasil restore dicocokkan. |
