# VPS Watch

Monitor uptime multi-VPS dengan alert Telegram — **stdlib Python 3 saja**, tanpa pip,
tanpa dependency eksternal. Cek tiap host dengan tiga metode (ICMP ping, TCP port,
HTTP GET), konfirmasi beberapa kegagalan berurutan sebelum menandai OFFLINE, kirim
notifikasi saat down **dan** saat pulih lengkap dengan durasi downtime.

```
  VPS / node Tailscale ──┐
  VPS publik            ──┼──► vps_watch.py ──► Telegram (alert down/pulih + heartbeat)
  website (HTTP)        ──┘        │
                                   └──► state.json (tahan restart, tanpa alert palsu)
```

## Quick start

```bash
git clone https://github.com/0xWanz/vps-watch.git
cd vps-watch
sudo ./install.sh                     # interaktif: minta bot token + chat id
```

Sekali jalan, `install.sh` akan:

1. cek `python3 >= 3.8` (dan `ping`/`timeout`),
2. copy program ke `/opt/vps-watch` (bisa diubah: `--dir`),
3. membuat `config.json` mode `600` dari `config.example.json`,
4. memasang `/etc/systemd/system/vps-watch.service`, `daemon-reload`, `enable --now`,
5. smoke test satu putaran cek, lalu opsional kirim pesan tes (`--test`).

Non-interaktif (untuk provisioning / Cloud-init / Ansible):

```bash
sudo ./install.sh --token 123456:ABC-DEF --chat-id 123456789 --test --yes
sudo ./install.sh --dir /srv/vps-watch --list /root/listvps.md --yes
sudo ./install.sh --update            # update kode, config & state dipertahankan
./install.sh --dry-run                # lihat rencana tanpa mengubah apa pun
```

Dapatkan `chat_id`: kirim satu pesan ke bot, lalu buka
`https://api.telegram.org/bot<TOKEN>/getUpdates` → `result[0].message.chat.id`.

> **Quick start (EN):** clone, then `sudo ./install.sh` → it installs to
> `/opt/vps-watch`, writes `config.json` (mode 600), installs and starts the
> systemd unit, and runs one smoke-test check. Pass `--token`, `--chat-id`,
> `--yes` for fully non-interactive setup, `--test` to verify Telegram delivery.

## Isi repo

| File | Fungsi |
|---|---|
| `vps_watch.py` | program utama: cek paralel, anti false-alarm, alert Telegram, listener perintah |
| `sync_from_list.py` | sinkron daftar target dari file list TSV/markdown (`/root/listvps.md`) |
| `install.sh` | quick setup / update: copy file, bikin config, pasang systemd unit, smoke test |
| `config.example.json` | template konfigurasi (tanpa secret) |
| `vps-watch.service` | systemd unit (hardening: `ProtectSystem=strict`, `ReadWritePaths=<dir>`) |
| `README.md` | dokumen ini |

File yang **tidak** masuk repo (lihat `.gitignore`): `config.json` (berisi bot token),
`state.json` (state runtime), `listvps.md` (daftar VPS pribadi).

## Konfigurasi (`config.json`)

| Key | Arti | Default |
|---|---|---|
| `bot_token` | token bot Telegram dari @BotFather | wajib |
| `chat_id` | chat/grup tujuan alert | wajib |
| `topic_id` | id topic forum (null = chat utama) | null |
| `interval` | jeda antar putaran cek (detik) | 60 |
| `timeout` | timeout per cek (detik) | 5 |
| `retries` | ulang cek setelah gagal, sebelum dihitung gagal | 1 |
| `startup_grace` | detik warm-up setelah start; kegagalan tidak dihitung/dialert | 120 |
| `down_after` | jumlah putaran gagal berurutan → status OFFLINE | 3 |
| `up_after` | jumlah putaran sukses → status PULIH | 2 |
| `heartbeat_hours` | kirim ringkasan tiap X jam (0 = mati) | 6 |
| `notify_startup` | kirim pesan saat service start | true |
| `commands.enabled` | aktifkan perintah `/list-vps` dsb (butuh bot tanpa webhook) | false |

Format target:

```json
{"name": "vps-jakarta", "host": "103.1.2.3", "icmp": true, "tcp": [22, 443],
 "http": "https://vps-jakarta.example.com/health", "timeout": 8}
```

* `icmp` — ping (default true). Set `false` kalau provider memblokir ICMP.
* `tcp` — daftar port; cukup satu port terbuka untuk dianggap hidup.
* `http` — GET URL; dianggap hidup kalau status < 500 (atau `expect_status`).
* Target dianggap **hidup jika minimal satu metode lolos**, jadi VPS yang memblokir
  ICMP tetap terpantau lewat TCP/HTTP.
* `timeout` per-target menimpa timeout global. Hostname boleh (bukan hanya IP).

## Anti false-alarm

1. Semua target dicek paralel (thread pool) → satu putaran ±5 detik untuk belasan host.
2. Cek yang gagal diulang `retries` kali (jeda 2 detik).
3. Status baru OFFLINE setelah `down_after` putaran gagal berturut-turut
   (default 3 × 60s ≈ 3 menit), dan PULIH setelah `up_after` putaran sukses.
4. State disimpan di `state.json` → restart service tidak memicu alert palsu dan
   durasi downtime tetap benar.
5. Ada `startup_grace` 120 detik: selama warm-up, kegagalan hanya dicatat `[GRACE]`
   dan tidak dihitung/di-alert — supaya `tailscaled`/network yang belum siap tidak
   memicu OFFLINE palsu setelah reboot.

## Perintah harian

```bash
systemctl status vps-watch
journalctl -u vps-watch -f                 # log realtime
systemctl restart vps-watch                # setelah edit config.json

python3 /opt/vps-watch/vps_watch.py --once                  # tes cek, tanpa alert
python3 /opt/vps-watch/vps_watch.py --test-telegram         # tes pesan Telegram
python3 /opt/vps-watch/vps_watch.py --once --notify --summary
python3 /opt/vps-watch/vps_watch.py --cmd "/list-vps"       # uji perintah tanpa kirim
```

## Perintah Telegram interaktif

Bot hanya melayani chat pemilik (`chat_id` di config).

| Perintah | Fungsi |
|---|---|
| `/list-vps` | daftar semua VPS + status, latency/downtime, metode cek |
| `/status` | ringkasan singkat 🟢 Online / 🔴 Offline |
| `/check <nama\|ip>` | cek satu VPS saat itu juga |
| `/add-vps <nama> <host> [port]` | tambah VPS (langsung dicek, hasil dikirim) |
| `/remove-vps <nama\|ip>` | hapus VPS dari pantauan |
| `/mute [menit]` · `/unmute` | bisukan/aktifkan notifikasi |
| `/start` · `/help` | daftar perintah |

Contoh `/add-vps`:

```
/add-vps vps-sg 128.199.1.2              # icmp + tcp 22 (default)
/add-vps vps-sg 128.199.1.2 22,443       # icmp + tcp 22 & 443
/add-vps "VPS Backup" 1.2.3.4            # nama ber-spasi pakai kutip
/add-vps 1.2.3.4 vps-backup              # urutan IP dulu juga diterima
/add-vps vps-icmp 1.2.3.4 -              # tanpa cek TCP, ICMP saja
```

Validasi: nama unik & maks 48 karakter, host harus IP/hostname (tanpa `http://`),
host duplikat ditolak, port 1-65535.

Perubahan dari bot **langsung disimpan** ke `config.json` (atomic write, mode 600)
dan ikut ditulis ke file list (`VPS_WATCH_LIST`, default `/root/listvps.md`), jadi
`sync_from_list.py` di kemudian hari tidak menghapus target yang ditambahkan lewat bot.
Tidak perlu restart service.

## Menambah / menghapus VPS lewat file list

Sumber daftar: file TSV/markdown (default `/root/listvps.md`, override dengan env
`VPS_WATCH_LIST` atau argumen pertama), kolom `NO / Nama / Host`.

```bash
python3 /opt/vps-watch/sync_from_list.py --dry-run   # lihat hasil
python3 /opt/vps-watch/sync_from_list.py             # tulis ke config.json
systemctl restart vps-watch
```

Skrip membuang baris duplikat (host sama), memakai nama persis dari file, dan
menambahkan cek HTTP untuk host yang terdaftar di `WEB_HOSTS`.

Tambah manual tanpa file list:

```bash
python3 - <<'EOF'
import json
p = '/opt/vps-watch/config.json'; c = json.load(open(p))
c['targets'].append({"name": "vps-singapore", "host": "128.199.1.2", "icmp": True, "tcp": [22]})
json.dump(c, open(p, 'w'), indent=2, ensure_ascii=False)
EOF
systemctl restart vps-watch
```

## Transport Telegram (webhook vs polling)

Perintah interaktif butuh `getUpdates`, yang **ditolak (409 Conflict)** kalau token
sudah diikat webhook. Cek dulu sebelum mengaktifkan `commands.enabled`:

```bash
curl -s "https://api.telegram.org/bot<TOKEN>/getWebhookInfo"        # url harus kosong
curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates?timeout=0"  # harus {"ok":true,...}
```

Kalau webhook terisi: matikan `commands.enabled` (mode `sendMessage` saja, alert tetap
jalan) atau buat bot baru di @BotFather dan jangan set webhook untuk bot itu.

## Deploy ulang / pindah host

```bash
# host baru
git clone https://github.com/0xWanz/vps-watch.git && cd vps-watch
sudo ./install.sh --token <TOKEN> --chat-id <CHAT_ID> --test --yes

# update kode di host yang sudah jalan (config & state aman)
git pull && sudo ./install.sh --update
```

`install.sh` idempoten: `config.json` dan `state.json` tidak pernah ditimpa kecuali
kamu menghapusnya sendiri.

## Catatan

* Alert dikirim ke chat pribadi pemilik (`chat_id`). Kalau host monitor ini sendiri
  mati, tidak ada alert — pasang watchdog eksternal (cron di VPS lain yang ping host
  ini lalu kirim pesan sendiri) bila perlu.
* `config.json` berisi bot token: mode `600`, jangan pernah di-commit. Kalau token
  bocor, revoke di @BotFather (`/revoke`) lalu update config.
* Bot token hanya bisa satu konsumen: satu instance `vps_watch.py` per token.

## Lisensi

MIT — lihat [LICENSE](LICENSE).