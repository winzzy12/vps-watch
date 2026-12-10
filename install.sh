#!/usr/bin/env bash
# ============================================================================= #
#  VPS Watch — quick setup / update
#  Monitor uptime multi-VPS (ICMP / TCP / HTTP) + alert Telegram.
#  Stdlib Python 3 saja: tanpa pip, tanpa dependency eksternal.
#
#  Pakai:
#    sudo ./install.sh                       # interaktif (tanya token + chat id)
#    sudo ./install.sh --token 123:ABC --chat-id 123456789
#    sudo ./install.sh --dir /opt/vps-watch --test
#    sudo ./install.sh --update              # kode saja, config & state dipertahankan
#    ./install.sh --dry-run                  # lihat rencana, tidak mengubah apa pun
# ============================================================================= #
set -Eeuo pipefail

SERVICE="vps-watch"
SRC_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DIR="${VPS_WATCH_DIR:-/opt/vps-watch}"
UNIT_PATH="/etc/systemd/system/${SERVICE}.service"

TOKEN="${BOT_TOKEN:-}"
CHAT_ID_IN="${CHAT_ID:-}"
TOPIC_ID_IN="${TOPIC_ID:-}"
LIST_FILE=""
NO_SERVICE=0
DO_TEST=0
DRY_RUN=0
ASSUME_YES=0

# ---------------------------------------------------------------- output ---- #
if [ -t 1 ]; then
  C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_DIM=$'\033[2m'; C_END=$'\033[0m'
else
  C_OK=''; C_WARN=''; C_ERR=''; C_DIM=''; C_END=''
fi
step() { printf '%s==>%s %s\n' "$C_DIM" "$C_END" "$*"; }
ok()   { printf '%s[OK]%s %s\n' "$C_OK" "$C_END" "$*"; }
warn() { printf '%s[!]%s %s\n' "$C_WARN" "$C_END" "$*"; }
die()  { printf '%s[FATAL]%s %s\n' "$C_ERR" "$C_END" "$*" >&2; exit 1; }
trap 'die "gagal di baris $LINENO (perintah: $BASH_COMMAND)"' ERR

usage() {
  sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  cat <<'EOT'

Flag:
  --dir DIR         direktori instalasi (default: /opt/vps-watch)
  --token TOKEN     bot token dari @BotFather
  --chat-id ID      chat/grup tujuan alert
  --topic-id ID     message_thread_id untuk grup forum (opsional)
  --list FILE       setelah instalasi, sinkronkan target dari file list (TSV)
  --update          pertahankan config.json & state.json yang sudah ada
  --test            kirim pesan tes Telegram setelah service hidup
  --no-service      jangan sentuh systemd (hanya copy file)
  --dry-run         cetak rencana, tidak menulis apa pun
  --yes             non-interaktif, jawab ya untuk semua prompt
  -h, --help        bantuan ini
EOT
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir)        DIR="${2:?--dir butuh nilai}"; shift 2 ;;
    --token)      TOKEN="${2:?--token butuh nilai}"; shift 2 ;;
    --chat-id)    CHAT_ID_IN="${2:?--chat-id butuh nilai}"; shift 2 ;;
    --topic-id)   TOPIC_ID_IN="${2:?--topic-id butuh nilai}"; shift 2 ;;
    --list)       LIST_FILE="${2:?--list butuh nilai}"; shift 2 ;;
    --update)     ASSUME_YES=1; shift ;;
    --test)       DO_TEST=1; shift ;;
    --no-service) NO_SERVICE=1; shift ;;
    --dry-run)    DRY_RUN=1; shift ;;
    --yes|-y)     ASSUME_YES=1; shift ;;
    -h|--help)    usage; exit 0 ;;
    *)            die "flag tidak dikenal: $1 (lihat --help)" ;;
  esac
done

# --------------------------------------------------------------- preflight -- #
step "preflight"
[ "$(id -u)" -eq 0 ] || [ "$DRY_RUN" -eq 1 ] || die "jalankan sebagai root: sudo $0"

for f in vps_watch.py sync_from_list.py config.example.json vps-watch.service; do
  [ -f "$SRC_DIR/$f" ] || die "file wajib hilang: $SRC_DIR/$f"
done

command -v python3 >/dev/null || die "python3 tidak ada. Install dulu: apt-get update && apt-get install -y python3"
PY_VER="$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)' \
  || die "butuh Python >= 3.8, ketemu $PY_VER"
ok "python3 $PY_VER"

if [ "$NO_SERVICE" -eq 0 ]; then
  command -v systemctl >/dev/null || die "systemd tidak tersedia; pakai --no-service"
fi
if [ "$NO_SERVICE" -eq 0 ]; then
  for cmd in ping timeout; do
    command -v "$cmd" >/dev/null || warn "'$cmd' tidak ditemukan — cek ICMP/tcp bisa gagal (apt-get install -y iputils-ping coreutils)"
  done
fi

CONFIG="$DIR/config.json"
EXISTING_CONFIG=0
[ -f "$CONFIG" ] && EXISTING_CONFIG=1

step "target instalasi: $DIR  (config lama: $([ $EXISTING_CONFIG -eq 1 ] && echo ada || echo tidak ada))"

if [ "$DRY_RUN" -eq 1 ]; then
  cat <<EOT

  Rencana:
    * copy      vps_watch.py, sync_from_list.py, config.example.json, README.md -> $DIR
    * config    $([ $EXISTING_CONFIG -eq 1 ] && echo 'dipertahankan (tidak ditimpa)' || echo 'dibuat baru dari config.example.json (mode 600)')
    * systemd   $UNIT_PATH  $([ $NO_SERVICE -eq 1 ] && echo '(dilewati: --no-service)' || echo '(enable --now)')
    * verifikasi: python3 $DIR/vps_watch.py --once
EOT
  ok "dry-run selesai, tidak ada perubahan"
  exit 0
fi

# ------------------------------------------------------------------ config -- #
if [ "$EXISTING_CONFIG" -eq 1 ]; then
  ok "config.json sudah ada — dipertahankan (tidak ditimpa)"
else
  step "membuat config.json"
  if [ -z "$TOKEN" ] && [ "$ASSUME_YES" -eq 0 ] && [ -t 0 ]; then
    printf 'Bot token (@BotFather, input tersembunyi): '
    read -rs TOKEN; echo
  fi
  if [ -z "$CHAT_ID_IN" ] && [ "$ASSUME_YES" -eq 0 ] && [ -t 0 ]; then
    printf 'Chat ID tujuan (mis. 123456789): '
    read -r CHAT_ID_IN
  fi
  [ -n "$TOKEN" ] || die "bot_token kosong. Ambil token di @BotFather lalu ulangi dengan --token <TOKEN>"
  [ -n "$CHAT_ID_IN" ] || die "chat_id kosong. Kirim pesan ke bot, buka https://api.telegram.org/bot<TOKEN>/getUpdates, lihat result[0].message.chat.id"
fi

# --------------------------------------------------------------- copy files -- #
step "menyalin file ke $DIR"
mkdir -p "$DIR"
install -m 755 "$SRC_DIR/vps_watch.py"      "$DIR/vps_watch.py"
install -m 755 "$SRC_DIR/sync_from_list.py" "$DIR/sync_from_list.py"
install -m 644 "$SRC_DIR/config.example.json" "$DIR/config.example.json"
[ -f "$SRC_DIR/README.md" ] && install -m 644 "$SRC_DIR/README.md" "$DIR/README.md"
chmod 755 "$DIR"
ok "file program terpasang"

if [ "$EXISTING_CONFIG" -eq 0 ]; then
  TOKEN="$TOKEN" CHAT_ID_IN="$CHAT_ID_IN" TOPIC_ID_IN="$TOPIC_ID_IN" \
  DIR="$DIR" python3 - <<'PY'
import json, os, sys
src = os.path.join(os.environ["DIR"], "config.example.json")
dst = os.path.join(os.environ["DIR"], "config.json")
cfg = json.load(open(src, encoding="utf-8"))
cfg["bot_token"] = os.environ["TOKEN"].strip()
chat = os.environ["CHAT_ID_IN"].strip()
cfg["chat_id"] = int(chat) if chat.lstrip("-").isdigit() else chat
topic = os.environ.get("TOPIC_ID_IN", "").strip()
cfg["topic_id"] = (int(topic) if topic.lstrip("-").isdigit() else topic) if topic else None
with open(dst + ".tmp", "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
    f.write("\n")
os.replace(dst + ".tmp", dst)
os.chmod(dst, 0o600)
print(f"config ditulis: {dst} ({len(cfg.get('targets', []))} target contoh — ganti dengan VPS kamu)")
PY
  ok "config.json dibuat (mode 600)"
else
  chmod 600 "$CONFIG"
fi

# -------------------------------------------------------------- systemd unit -- #
if [ "$NO_SERVICE" -eq 0 ]; then
  step "memasang systemd unit"
  sed "s#/opt/vps-watch#${DIR}#g" "$SRC_DIR/vps-watch.service" > "$UNIT_PATH"
  chmod 644 "$UNIT_PATH"
  systemctl daemon-reload
  systemctl enable --now "$SERVICE" >/dev/null 2>&1
  sleep 3
  if systemctl is-active --quiet "$SERVICE"; then
    ok "$SERVICE aktif (enabled + running)"
  else
    systemctl --no-pager --lines=15 status "$SERVICE" || true
    die "service gagal start — cek log di atas (journalctl -u $SERVICE -n 30)"
  fi
  if systemctl show "$SERVICE" -p NRestarts --value | grep -qv '^0$'; then
    warn "service pernah restart otomatis — cek 'journalctl -u $SERVICE -n 30'"
  fi
fi

# ---------------------------------------------------------- sync list target -- #
if [ -n "$LIST_FILE" ]; then
  step "sinkron target dari $LIST_FILE"
  python3 "$DIR/sync_from_list.py" "$LIST_FILE"
  [ "$NO_SERVICE" -eq 0 ] && systemctl restart "$SERVICE" && sleep 2
fi

# -------------------------------------------------------------- smoke test -- #
step "smoke test: satu putaran cek (tanpa alert)"
set +e
python3 "$DIR/vps_watch.py" --once 2>&1 | tail -n 20
SMOKE=${PIPESTATUS[0]}
set -e
if [ "${SMOKE:-1}" -ne 0 ]; then
  warn "smoke test gagal (exit $SMOKE) — cek config.json dan koneksi"
else
  ok "program jalan"
fi

if [ "$DO_TEST" -eq 1 ]; then
  step "kirim pesan tes Telegram"
  python3 "$DIR/vps_watch.py" --test-telegram || warn "tes Telegram gagal — cek token/chat_id"
fi

# ------------------------------------------------------------------ ringkas -- #
cat <<EOT

${C_OK}VPS Watch siap.${C_END}

  Direktori : $DIR
  Config    : $CONFIG  (mode 600, jangan di-commit)
  Service   : $([ "$NO_SERVICE" -eq 1 ] && echo 'tidak dipasang (--no-service)' || echo "$SERVICE (systemd, enabled)")

Perintah harian:
  systemctl status $SERVICE
  journalctl -u $SERVICE -f
  python3 $DIR/vps_watch.py --once --notify --summary
  python3 $DIR/vps_watch.py --test-telegram
  python3 $DIR/vps_watch.py --cmd "/list-vps"

Tambah VPS lewat Telegram:  /add-vps namavps 1.2.3.4
Atau sinkron dari file list: python3 $DIR/sync_from_list.py --dry-run

EOT