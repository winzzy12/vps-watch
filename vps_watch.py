#!/usr/bin/env python3
"""
VPS Watch — monitor uptime multi-VPS + notifikasi Telegram.

Fitur:
  * Cek tiap host dengan multi-metode: ICMP ping, TCP port, HTTP GET.
  * Konfirmasi N kegagalan berurutan sebelum status OFFLINE (anti false-positive).
  * Notifikasi OFFLINE dan RECOVERY (dengan durasi downtime).
  * Heartbeat ringkasan berkala.
  * State persist -> restart service tidak memicu alert palsu.
  * Opsional: perintah interaktif (/status /list /check /mute) via bot token terpisah.
  * Stdlib saja — tanpa pip, tanpa dependency eksternal.

Mode pakai:
  python3 vps_watch.py                 # daemon (untuk systemd)
  python3 vps_watch.py --once          # satu putaran cek, cetak hasil, keluar
  python3 vps_watch.py --once --notify # sekalian kirim ringkasan ke Telegram
  python3 vps_watch.py --test-telegram # kirim pesan tes ke chat/topic
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("VPS_WATCH_CONFIG", os.path.join(BASE_DIR, "config.json"))
STATE_PATH = os.environ.get("VPS_WATCH_STATE", os.path.join(BASE_DIR, "state.json"))
LIST_FILE = os.environ.get("VPS_WATCH_LIST", "/root/listvps.md")
WIB = timezone(timedelta(hours=7))

DEFAULTS = {
    "interval": 60,
    "timeout": 5,
    "down_after": 3,
    "up_after": 2,
    "retries": 1,
    "startup_grace": 120,
    "heartbeat_hours": 6,
    "notify_startup": True,
    "commands": {"enabled": False},
    "targets": [],
}

_lock = threading.RLock()


# --------------------------------------------------------------------------- #
# util
# --------------------------------------------------------------------------- #
def now_ts() -> float:
    return time.time()


def fmt_time(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, WIB).strftime("%Y-%m-%d %H:%M:%S WIB")


def fmt_dur(seconds: float) -> str:
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d} hari")
    if h:
        parts.append(f"{h} jam")
    if m:
        parts.append(f"{m} mnt")
    if s and not (d or h or m):
        parts.append(f"{s} dtk")
    return " ".join(parts) or "0 dtk"


def log(msg: str) -> None:
    print(f"[{datetime.now(WIB).strftime('%H:%M:%S')}] {msg}", flush=True)


def load_json(path: str, fallback: dict) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else dict(fallback)
    except FileNotFoundError:
        return dict(fallback)
    except Exception as e:  # corrupt file -> jangan crash daemon
        log(f"[WARN] gagal baca {path}: {e}")
        return dict(fallback)


def save_json(path: str, data: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_config() -> dict:
    cfg = load_json(CONFIG_PATH, {})
    merged = dict(DEFAULTS)
    merged.update(cfg)
    tc = dict(DEFAULTS["commands"])
    tc.update(cfg.get("commands") or {})
    merged["commands"] = tc
    for key in ("bot_token", "chat_id"):
        if not str(merged.get(key, "")).strip():
            raise SystemExit(f"[FATAL] config {key} wajib diisi ({CONFIG_PATH})")
    merged["interval"] = max(5, int(merged["interval"]))
    merged["timeout"] = max(1, int(merged["timeout"]))
    merged["down_after"] = max(1, int(merged["down_after"]))
    merged["up_after"] = max(1, int(merged["up_after"]))
    merged["topic_id"] = merged.get("topic_id") or None
    merged["chat_id"] = str(merged["chat_id"])
    for t in merged["targets"]:
        if not t.get("name") or not t.get("host"):
            raise SystemExit("[FATAL] setiap target butuh 'name' dan 'host'")
    return merged


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def tg_api(cfg: dict, method: str, params: dict | None = None, timeout: int = 20) -> dict:
    token = cfg["bot_token"]
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(params or {}).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = str(e)
        return {"ok": False, "http": e.code, "description": body}
    except Exception as e:
        return {"ok": False, "description": str(e)}


def tg_send(cfg: dict, text: str, thread_id=None) -> bool:
    params = {
        "chat_id": cfg["chat_id"],
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    tid = thread_id if thread_id is not None else cfg.get("topic_id")
    if tid:
        params["message_thread_id"] = int(tid)
    res = tg_api(cfg, "sendMessage", params)
    if not res.get("ok"):
        log(f"[TELEGRAM ERR] {res.get('description')}")
        return False
    return True


# --------------------------------------------------------------------------- #
# checks
# --------------------------------------------------------------------------- #
PING_RE = re.compile(r"(\d+)\s+packets transmitted,\s+(\d+)\s+received")
PING_RTT = re.compile(r"rtt min/avg/max/mdev = [\d.]+/([\d.]+)/")


def check_icmp(host: str, timeout: int) -> dict:
    wait = max(1, timeout)
    count = 2
    try:
        p = subprocess.run(
            ["ping", "-n", "-q", "-c", str(count), "-W", str(wait), host],
            capture_output=True, text=True, timeout=timeout * count + 3,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "method": "icmp", "error": f"ping timeout {timeout}s"}
    except FileNotFoundError:
        return {"ok": False, "method": "icmp", "error": "ping tidak terpasang"}
    out = (p.stdout or "") + (p.stderr or "")
    m = PING_RE.search(out)
    if p.returncode == 0 and m and int(m.group(2)) > 0:
        r = PING_RTT.search(out)
        lat = float(r.group(1)) if r else None
        return {"ok": True, "method": "icmp", "latency": lat, "error": ""}
    low = out.lower()
    if "unknown host" in low or "name or service not known" in low:
        err = "DNS gagal resolve"
    elif "100% packet loss" in out or (m and int(m.group(2)) == 0):
        err = "100% packet loss"
    elif "network is unreachable" in low:
        err = "network unreachable"
    else:
        err = (out.strip().splitlines() or ["gagal"])[-1][:160]
    return {"ok": False, "method": "icmp", "error": err}


def check_tcp(host: str, port: int, timeout: int) -> dict:
    start = time.monotonic()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            ms = (time.monotonic() - start) * 1000
            return {"ok": True, "method": f"tcp/{port}", "latency": round(ms, 1), "error": ""}
    except socket.timeout:
        return {"ok": False, "method": f"tcp/{port}", "error": f"connect timeout {timeout}s"}
    except socket.gaierror:
        return {"ok": False, "method": f"tcp/{port}", "error": "DNS gagal resolve"}
    except ConnectionRefusedError:
        return {"ok": False, "method": f"tcp/{port}", "error": "connection refused"}
    except OSError as e:
        return {"ok": False, "method": f"tcp/{port}", "error": str(e)[:160]}


def check_http(url: str, timeout: int, expect: int | None = None) -> dict:
    start = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": "VPS-Watch/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code = r.status
            r.read(1)
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:
        return {"ok": False, "method": "http", "error": str(e)[:160]}
    ms = round((time.monotonic() - start) * 1000, 1)
    ok = (code == expect) if expect else (code < 500)
    return {
        "ok": ok,
        "method": f"http {code}",
        "latency": ms,
        "error": "" if ok else f"HTTP {code}",
    }


def check_target(cfg: dict, t: dict, retries: int | None = None) -> dict:
    """Semua cek yang dikonfigurasi dijalankan; target UP jika minimal satu lolos.

    Jika semua gagal, dicoba ulang `retries` kali (jeda 2s) supaya gangguan
    sesaat (tailscale/DERP wake-up, packet loss 1 paket) tidak dihitung offline.
    """
    tries = cfg.get("retries", 1) if retries is None else retries
    result = _check_target_once(cfg, t)
    while not result["ok"] and tries > 0:
        tries -= 1
        time.sleep(2)
        result = _check_target_once(cfg, t)
        result["retried"] = True
    return result


def _check_target_once(cfg: dict, t: dict) -> dict:
    host = str(t["host"])
    timeout = int(t.get("timeout") or cfg["timeout"])
    results: list[dict] = []

    if t.get("icmp", True):
        results.append(check_icmp(host, timeout))

    ports = t.get("tcp") or []
    if isinstance(ports, (int, str)):
        ports = [ports]
    for port in ports:
        results.append(check_tcp(host, int(port), timeout))

    if t.get("http"):
        results.append(check_http(str(t["http"]), timeout, t.get("expect_status")))

    if not results:
        return {"ok": False, "method": "-", "error": "tidak ada metode cek dikonfigurasi", "details": []}

    good = [r for r in results if r["ok"]]
    if good:
        best = min(good, key=lambda r: r.get("latency") or 99999)
        return {
            "ok": True,
            "method": best["method"],
            "latency": best.get("latency"),
            "error": "",
            "details": results,
        }
    return {
        "ok": False,
        "method": results[0]["method"],
        "error": " | ".join(f"{r['method']}: {r['error']}" for r in results),
        "details": results,
    }


# --------------------------------------------------------------------------- #
# message formatting
# --------------------------------------------------------------------------- #
def esc(v) -> str:
    return html.escape(str(v), quote=False)


def lat_str(v) -> str:
    return f"{v:.0f} ms" if isinstance(v, (int, float)) else "-"


def msg_down(cfg: dict, t: dict, st: dict) -> str:
    since = st.get("down_since") or now_ts()
    fails = st.get("fail", cfg["down_after"])
    return (
        "🔴 <b>VPS OFFLINE</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"<b>{esc(t['name'])}</b>\n"
        f"├─ Host : <code>{esc(t['host'])}</code>\n"
        f"├─ Gagal: {fails}x cek berurutan (interval {cfg['interval']}s)\n"
        f"├─ Error: {esc(st.get('last_error', '-'))}\n"
        f"├─ Mulai: {fmt_time(since)}\n"
        f"└─ Terakhir normal: {fmt_time(st.get('last_ok_ts'))} ({lat_str(st.get('latency'))})\n"
        f"\n<i>Cek otomatis: {esc(cfg.get('_methods', 'icmp'))}</i>"
    )


def msg_up(cfg: dict, t: dict, st: dict) -> str:
    down_for = now_ts() - (st.get("down_since") or now_ts())
    return (
        "🟢 <b>VPS ONLINE KEMBALI</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"<b>{esc(t['name'])}</b>\n"
        f"├─ Host : <code>{esc(t['host'])}</code>\n"
        f"├─ Downtime: <b>{fmt_dur(down_for)}</b>\n"
        f"├─ Metode: {esc(st.get('method', '-'))}\n"
        f"├─ Latency: <b>{lat_str(st.get('latency'))}</b>\n"
        f"└─ Pulih: {fmt_time(now_ts())}"
    )


def status_line(t: dict, st: dict) -> str:
    status = st.get("status", "unknown")
    icon = {"up": "🟢", "down": "🔴"}.get(status, "⚪")
    extra = lat_str(st.get("latency")) if status == "up" else fmt_dur(now_ts() - (st.get("down_since") or now_ts()))
    return f"{icon} <b>{esc(t['name'])}</b> <code>{esc(t['host'])}</code> — {extra}"


def build_summary(cfg: dict, state: dict, header: str = "📊 <b>Status VPS</b>") -> str:
    lines = [header, "━━━━━━━━━━━━━━━"]
    targets = cfg["targets"]
    up = down = 0
    for t in targets:
        st = state["targets"].get(t["name"], {})
        lines.append(status_line(t, st))
        if st.get("status") == "up":
            up += 1
        elif st.get("status") == "down":
            down += 1
    unknown = len(targets) - up - down
    lines.append("━━━━━━━━━━━━━━━")
    foot = f"🟢 Online: {up}   🔴 Offline: {down}"
    if unknown:
        foot += f"   ⚪ Belum dicek: {unknown}"
    lines.append(foot)
    lines.append(f"<i>{fmt_time(now_ts())} · interval {cfg['interval']}s</i>")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# monitor core
# --------------------------------------------------------------------------- #
def fresh_state() -> dict:
    return {"targets": {}, "offset": 0, "muted_until": 0, "last_heartbeat": 0, "version": 1}


def ensure_target_state(st: dict, name: str) -> dict:
    return st["targets"].setdefault(
        name,
        {
            "status": "unknown",
            "fail": 0,
            "ok": 0,
            "down_since": 0,
            "up_since": 0,
            "last_change": 0,
            "last_ok_ts": 0,
            "latency": None,
            "method": "-",
            "last_error": "",
        },
    )


def _methods_label(t: dict) -> str:
    items = []
    if t.get("icmp", True):
        items.append("icmp")
    ports = t.get("tcp") or []
    if isinstance(ports, (int, str)):
        ports = [ports]
    items += [f"tcp/{p}" for p in ports]
    if t.get("http"):
        items.append("http")
    return ", ".join(items) or "-"


def run_round(cfg: dict, state: dict, notify: bool = True, force: bool = False) -> list[dict]:
    """Satu putaran cek semua target (paralel). Mengembalikan list hasil."""
    targets = list(cfg["targets"])
    checked: dict[str, dict] = {}

    def work(t):
        return check_target(cfg, t)

    if len(targets) > 1:
        with ThreadPoolExecutor(max_workers=min(24, len(targets))) as pool:
            for t, res in zip(targets, pool.map(work, targets)):
                checked[t["name"]] = res
    else:
        for t in targets:
            checked[t["name"]] = work(t)

    results = []
    with _lock:
        muted = state.get("muted_until", 0) > now_ts()
        for t in targets:
            name = t["name"]
            if name not in checked:  # target dihapus saat pengecekan berjalan
                continue
            st = ensure_target_state(state, name)
            res = checked[name]
            cfg["_methods"] = _methods_label(t)
            res["name"] = name
            res["host"] = t["host"]
            ts = now_ts()

            if res["ok"]:
                st["ok"] += 1
                st["fail"] = 0
                st["latency"] = res.get("latency")
                st["method"] = res["method"]
                st["last_ok_ts"] = ts
                st["last_error"] = ""
                if st["status"] == "down":
                    if st["ok"] >= cfg["up_after"]:
                        st["status"] = "up"
                        st["up_since"] = ts
                        st["last_change"] = ts
                        if notify and not muted:
                            tg_send(cfg, msg_up(cfg, t, st))
                            log(f"[RECOVERY] {name} pulih ({fmt_dur(ts - st.get('down_since', ts))})")
                        else:
                            log(f"[RECOVERY] {name} pulih (notifikasi {'muted' if muted else 'off'})")
                elif st["status"] == "unknown":
                    st["status"] = "up"
                    st["up_since"] = ts
                    st["last_change"] = ts
            else:
                # warm-up setelah reboot: tailscaled/network bisa belum siap,
                # jangan hitung kegagalan & jangan alert selama grace period.
                if ts < cfg.get("_grace_until", 0) and st["status"] != "down":
                    st["last_error"] = res.get("error", "")
                    log(f"[GRACE] {name} gagal saat warm-up start, belum dihitung — {res.get('error')}")
                    results.append({**res, "status": st["status"], "fail": st["fail"]})
                    continue
                st["fail"] += 1
                st["ok"] = 0
                st["last_error"] = res.get("error", "")
                if st["status"] != "down":
                    if st["fail"] >= cfg["down_after"]:
                        st["status"] = "down"
                        st["down_since"] = ts - cfg["interval"] * (st["fail"] - 1)
                        st["last_change"] = ts
                        if notify and not muted:
                            tg_send(cfg, msg_down(cfg, t, st))
                            log(f"[DOWN] {name} OFFLINE — {st['last_error']}")
                        else:
                            log(f"[DOWN] {name} OFFLINE (notifikasi {'muted' if muted else 'off'})")
                else:
                    log(f"[STILL DOWN] {name} — {st['last_error']}")
            results.append({**res, "status": st["status"], "fail": st["fail"]})
    save_json(STATE_PATH, state)
    return results


def maybe_heartbeat(cfg: dict, state: dict, notify: bool) -> None:
    hours = float(cfg.get("heartbeat_hours") or 0)
    if hours <= 0 or not notify:
        return
    last = state.get("last_heartbeat", 0)
    if now_ts() - last >= hours * 3600:
        if state.get("muted_until", 0) > now_ts():
            return
        if tg_send(cfg, build_summary(cfg, state, "📊 <b>Heartbeat VPS</b>")):
            state["last_heartbeat"] = now_ts()
            save_json(STATE_PATH, state)
            log("[HEARTBEAT] ringkasan terkirim")


# --------------------------------------------------------------------------- #
# command listener (opsional, butuh bot token khusus tanpa webhook)
# --------------------------------------------------------------------------- #
def command_listener(cfg: dict, state: dict) -> None:
    allowed = {str(cfg["chat_id"]), str(cfg["chat_id"]).lstrip("-")}
    log("[CMD] listener aktif — bot token khusus polling getUpdates")
    while True:
        try:
            res = tg_api(
                cfg,
                "getUpdates",
                {"offset": state.get("offset", 0), "timeout": 25, "allowed_updates": ["message"]},
                timeout=40,
            )
            if not res.get("ok"):
                log(f"[CMD ERR] {res.get('description')}")
                if res.get("http") == 409:
                    log("[CMD] 409 Conflict — token ini dipakai webhook/getUpdates lain. Listener dimatikan.")
                    return
                time.sleep(10)
                continue
            for upd in res.get("result", []):
                state["offset"] = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id", ""))
                text = (msg.get("text") or "").strip()
                if not text.startswith("/") or chat_id not in allowed:
                    continue
                handle_command(cfg, state, text)
            save_json(STATE_PATH, state)
        except Exception as e:
            log(f"[CMD ERR] {e}")
            time.sleep(5)


# --------------------------------------------------------------------------- #
# manajemen target (perintah Telegram)
# --------------------------------------------------------------------------- #
HOST_RE = re.compile(
    r"^([a-zA-Z0-9_]([a-zA-Z0-9_-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$"
)
IPV4_RE = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")

HELP_TEXT = (
    "<b>VPS Watch</b>\n"
    "━━━━━━━━━━━━━━━\n"
    "<b>Monitoring</b>\n"
    "/list-vps — daftar VPS + status\n"
    "/status — ringkasan singkat\n"
    "/check &lt;nama|ip&gt; — cek satu VPS sekarang\n"
    "<b>Kelola target</b>\n"
    "/add-vps &lt;nama&gt; &lt;host&gt; [port] — tambah VPS\n"
    "/remove-vps &lt;nama|ip&gt; — hapus VPS\n"
    "<b>Notifikasi</b>\n"
    "/mute [menit] — bisukan sementara\n"
    "/unmute — aktifkan lagi\n"
    "━━━━━━━━━━━━━━━\n"
    "<i>Contoh: /add-vps vps-sg 128.199.1.2 22,443</i>"
)


def save_config(cfg: dict) -> None:
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    tmp = f"{CONFIG_PATH}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def ports_label(t: dict) -> str:
    ports = t.get("tcp") or []
    if isinstance(ports, (int, str)):
        ports = [ports]
    items = ["icmp" if t.get("icmp", True) else ""] + [f"tcp:{p}" for p in ports]
    if t.get("http"):
        items.append("http")
    return " ".join(i for i in items if i) or "-"


def list_file_add(name: str, host: str) -> str:
    """Tambahkan baris ke file daftar agar sync berikutnya tidak menghapus target baru."""
    try:
        lines = open(LIST_FILE, encoding="utf-8").read().splitlines()
    except OSError:
        return ""
    if any(l.split("\t")[-1].strip() == host for l in lines if l.strip()):
        return ""
    nums = [int(m.group(1)) for l in lines if (m := re.match(r"^(\d+)\t", l))]
    nxt = (max(nums) if nums else 0) + 1
    lines.append(f"{nxt}\t{name}\t{host}")
    with open(LIST_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return f" (+{os.path.basename(LIST_FILE)})"


def list_file_remove(host: str) -> str:
    try:
        lines = open(LIST_FILE, encoding="utf-8").read().splitlines()
    except OSError:
        return ""
    head = [l for l in lines if l.strip().upper().startswith("NO")]
    body = [l for l in lines if l.strip() and not l.strip().upper().startswith("NO")]
    kept = [l for l in body if l.split("\t")[-1].strip() != host]
    if len(kept) == len(body):
        return ""
    out = head + [
        (f"{i}\t" + "\t".join(l.split("\t")[1:])) if l.count("\t") >= 2 else l
        for i, l in enumerate(kept, 1)
    ]
    with open(LIST_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    return f" (-{os.path.basename(LIST_FILE)})"


def render_list(cfg: dict, state: dict) -> str:
    lines = ["📋 <b>Daftar VPS terpantau</b>", "━━━━━━━━━━━━━━━"]
    for i, t in enumerate(list(cfg["targets"]), 1):
        st = state["targets"].get(t["name"], {})
        status = st.get("status", "unknown")
        icon = {"up": "🟢", "down": "🔴"}.get(status, "⚪")
        if status == "up":
            val = lat_str(st.get("latency"))
        elif status == "down" and st.get("down_since"):
            val = f"down {fmt_dur(now_ts() - st['down_since'])}"
        else:
            val = "-"
        lines.append(
            f"{i}. {icon} <b>{esc(t['name'])}</b>\n"
            f"    <code>{esc(t['host'])}</code> · {esc(ports_label(t))} · {val}"
        )
    up = sum(1 for t in cfg["targets"] if state["targets"].get(t["name"], {}).get("status") == "up")
    down = sum(1 for t in cfg["targets"] if state["targets"].get(t["name"], {}).get("status") == "down")
    lines.append("━━━━━━━━━━━━━━━")
    lines.append(f"Total <b>{len(cfg['targets'])}</b> · 🟢 {up} · 🔴 {down}")
    lines.append("<i>/add-vps nama host [port] · /remove-vps nama|ip</i>")
    return "\n".join(lines)


def cmd_add(cfg: dict, state: dict, args: list[str]) -> None:
    if len(args) < 2:
        tg_send(
            cfg,
            "Format: <code>/add-vps nama host [port]</code>\n"
            "Contoh:\n"
            "<code>/add-vps vps-sg 128.199.1.2</code>\n"
            "<code>/add-vps vps-sg 128.199.1.2 22,443</code>\n"
            "Nama ber-spasi pakai kutip: <code>/add-vps \"VPS Backup\" 1.2.3.4</code>",
        )
        return
    name, host = args[0].strip(), args[1].strip()
    # toleransi urutan hanya kalau argumen pertama benar-benar IP literal:
    # /add-vps 1.2.3.4 nama-vps  ->  nama=vps, host=1.2.3.4
    if IPV4_RE.match(name) and not IPV4_RE.match(host):
        name, host = host, name
    ports_raw = args[2] if len(args) > 2 else "22"

    if not name or len(name) > 48 or any(ch in name for ch in "<>\n\r"):
        tg_send(cfg, "❌ Nama wajib diisi, maksimal 48 karakter, tanpa karakter &lt; &gt;.")
        return
    if not HOST_RE.match(host):
        tg_send(cfg, f"❌ Host <code>{esc(host)}</code> tidak valid. Pakai IP/hostname saja (tanpa http://).")
        return
    if any(t["name"].lower() == name.lower() for t in cfg["targets"]):
        tg_send(cfg, f"❌ Nama <b>{esc(name)}</b> sudah dipakai. Lihat /list-vps")
        return
    dup = next((t for t in cfg["targets"] if str(t["host"]) == host), None)
    if dup:
        tg_send(cfg, f"❌ Host <code>{esc(host)}</code> sudah terdaftar sebagai <b>{esc(dup['name'])}</b>")
        return
    ports: list[int] = []
    if ports_raw.strip() not in ("", "-", "none", "icmp"):
        for p in re.split(r"[,\s]+", ports_raw.strip()):
            if not p:
                continue
            if not p.isdigit() or not 1 <= int(p) <= 65535:
                tg_send(cfg, f"❌ Port <code>{esc(p)}</code> tidak valid (1-65535). Contoh: 22 atau 22,443")
                return
            ports.append(int(p))

    t: dict = {"name": name, "host": host, "icmp": True}
    if ports:
        t["tcp"] = ports
    with _lock:
        cfg["targets"].append(t)
        ensure_target_state(state, t["name"])
        save_config(cfg)
        extra = list_file_add(t["name"], t["host"])
        r = check_target(cfg, t)
        st = state["targets"][t["name"]]
        st["last_error"] = r.get("error", "")
        if r["ok"]:
            st.update({
                "status": "up", "fail": 0, "ok": 1, "up_since": now_ts(),
                "last_change": now_ts(), "last_ok_ts": now_ts(),
                "latency": r.get("latency"), "method": r["method"],
            })
        save_json(STATE_PATH, state)
    detail = (f"{esc(r['method'])} · {lat_str(r.get('latency'))}" if r["ok"]
              else f"belum merespons — {esc(r['error'])}")
    icon = "🟢" if r["ok"] else "🔴"
    tg_send(
        cfg,
        f"✅ <b>VPS ditambahkan</b>{esc(extra)}\n"
        f"├─ Nama: <b>{esc(t['name'])}</b>\n"
        f"├─ Host: <code>{esc(t['host'])}</code>\n"
        f"├─ Cek: {esc(ports_label(t))}\n"
        f"├─ Cek awal: {icon} {detail}\n"
        f"└─ Total target: <b>{len(cfg['targets'])}</b>",
    )
    log(f"[CMD] add-vps {t['name']} {t['host']} -> ok={r['ok']}")


def find_targets(cfg: dict, key: str) -> list[dict]:
    """Cocokkan target: persis dulu (nama/host), lalu substring nama/host."""
    k = key.strip().lower()
    exact = [t for t in cfg["targets"] if k in (t["name"].lower(), str(t["host"]).lower())]
    if exact:
        return exact
    return [t for t in cfg["targets"] if k in t["name"].lower() or k in str(t["host"]).lower()]


def cmd_remove(cfg: dict, state: dict, args: list[str]) -> None:
    if not args:
        tg_send(cfg, "Format: <code>/remove-vps nama atau ip</code>\nDaftar: /list-vps")
        return
    key = " ".join(args).strip().lower()
    match = find_targets(cfg, key)
    if not match:
        tg_send(cfg, f"❌ Tidak ada target <code>{esc(key)}</code>. Lihat /list-vps")
        return
    if len(match) > 1:
        names = ", ".join(esc(m["name"]) for m in match)
        tg_send(cfg, f"⚠️ Ambigu, cocok dengan: {names}. Sebutkan nama persisnya.")
        return
    t = match[0]
    with _lock:
        cfg["targets"] = [x for x in cfg["targets"] if x["name"] != t["name"]]
        state["targets"].pop(t["name"], None)
        save_config(cfg)
        extra = list_file_remove(str(t["host"]))
        save_json(STATE_PATH, state)
    tg_send(
        cfg,
        f"🗑 <b>VPS dihapus</b>{esc(extra)}\n"
        f"├─ Nama: <b>{esc(t['name'])}</b>\n"
        f"├─ Host: <code>{esc(t['host'])}</code>\n"
        f"└─ Sisa target: <b>{len(cfg['targets'])}</b>",
    )
    log(f"[CMD] remove-vps {t['name']} {t['host']}")


def handle_command(cfg: dict, state: dict, text: str) -> None:
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()
    if not parts:
        return
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    if cmd in ("/start", "/help"):
        tg_send(cfg, HELP_TEXT)
    elif cmd in ("/list-vps", "/listvps", "/vps"):
        tg_send(cfg, render_list(cfg, state))
    elif cmd in ("/status", "/list"):
        tg_send(cfg, build_summary(cfg, state))
    elif cmd == "/check":
        if not args:
            tg_send(cfg, "Pakai: <code>/check &lt;nama|ip&gt;</code>")
            return
        key = " ".join(args).strip().lower()
        match = find_targets(cfg, key)
        if not match:
            tg_send(cfg, f"Target <code>{esc(key)}</code> tidak ada. Coba /list-vps")
            return
        if len(match) > 1:
            names = ", ".join(esc(m["name"]) for m in match[:6])
            tg_send(cfg, f"⚠️ Ambigu: {names}. Tulis lebih spesifik atau pakai IP.")
            return
        t = match[0]
        r = check_target(cfg, t)
        icon = "🟢" if r["ok"] else "🔴"
        tg_send(
            cfg,
            f"{icon} <b>{esc(t['name'])}</b> <code>{esc(t['host'])}</code>\n"
            f"Hasil: {esc(r['method'])} · {lat_str(r.get('latency'))}\n"
            f"{('Error: ' + esc(r['error'])) if r['error'] else 'OK'}",
        )
    elif cmd in ("/add-vps", "/addvps", "/add"):
        cmd_add(cfg, state, args)
    elif cmd in ("/remove-vps", "/rm-vps", "/del-vps", "/remove", "/rm"):
        cmd_remove(cfg, state, args)
    elif cmd == "/mute":
        minutes = int(args[0]) if args and args[0].isdigit() else 60
        state["muted_until"] = now_ts() + minutes * 60
        save_json(STATE_PATH, state)
        tg_send(cfg, f"🔇 Notifikasi dibisukan {minutes} menit (cek tetap jalan).")
    elif cmd == "/unmute":
        state["muted_until"] = 0
        save_json(STATE_PATH, state)
        tg_send(cfg, "🔔 Notifikasi aktif kembali.")
    else:
        tg_send(cfg, HELP_TEXT)


# --------------------------------------------------------------------------- #
# entrypoints
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="VPS Watch — uptime monitor + Telegram alert")
    ap.add_argument("--once", action="store_true", help="satu putaran cek lalu keluar")
    ap.add_argument("--notify", action="store_true", help="dengan --once: kirim juga alert/summary")
    ap.add_argument("--test-telegram", action="store_true", help="kirim pesan tes ke Telegram")
    ap.add_argument("--summary", action="store_true", help="dengan --once: kirim ringkasan status")
    ap.add_argument("--cmd", metavar="TEKS", help="jalankan satu perintah bot ke stdout (tanpa kirim Telegram)")
    args = ap.parse_args()

    cfg = load_config()
    state = load_json(STATE_PATH, fresh_state())
    for k, v in fresh_state().items():
        state.setdefault(k, v)

    if args.cmd:
        globals()["tg_send"] = lambda c, t, thread_id=None: (print(t), True)[1]
        handle_command(cfg, state, args.cmd)
        return 0

    if args.test_telegram:
        ok = tg_send(cfg, "✅ <b>VPS Watch</b> terhubung. Bot siap kirim notifikasi offline/online.")
        log("test-telegram:", "OK" if ok else "GAGAL")
        return 0 if ok else 1

    if args.once:
        cfg["_grace_until"] = 0
        for t in cfg["targets"]:
            ensure_target_state(state, t["name"])
        results = run_round(cfg, state, notify=args.notify)
        for r in results:
            icon = {"up": "🟢", "down": "🔴"}.get(r["status"], "⚪")
            print(
                f"{icon} {r['name']:<24} {r['host']:<24} {r['method']:<10} "
                f"{lat_str(r.get('latency')):<9} ok={r['ok']} fail_streak={r['fail']} {r['error']}"[:200]
            )
        if args.summary and args.notify:
            if tg_send(cfg, build_summary(cfg, state)):
                log("summary terkirim")
        return 0

    if cfg["commands"].get("enabled"):
        threading.Thread(target=command_listener, args=(cfg, state), daemon=True).start()

    log(
        f"[START] {len(cfg['targets'])} target · interval {cfg['interval']}s · "
        f"down_after {cfg['down_after']} · heartbeat {cfg['heartbeat_hours']}j · "
        f"chat {cfg['chat_id']} topic {cfg.get('topic_id')}"
    )
    cfg["_grace_until"] = now_ts() + int(cfg.get("startup_grace") or 0)
    if cfg["_grace_until"] > now_ts():
        log(f"[GRACE] warm-up {cfg['startup_grace']}s — kegagalan cek tidak dihitung/dialert sampai lewat")
    if cfg.get("notify_startup"):
        up = sum(1 for t in cfg["targets"] if state["targets"].get(t["name"], {}).get("status") == "up")
        tg_send(
            cfg,
            "🚀 <b>VPS Watch aktif</b>\n"
            f"━━━━━━━━━━━━━━━\n"
            f"Target: <b>{len(cfg['targets'])}</b> VPS\n"
            f"Interval: {cfg['interval']}s · Alert setelah {cfg['down_after']}x gagal\n"
            f"Status tersimpan: {up} online\n"
            f"<i>{fmt_time(now_ts())}</i>",
        )

    try:
        while True:
            started = time.monotonic()
            try:
                run_round(cfg, state)
                maybe_heartbeat(cfg, state, notify=True)
            except Exception as e:
                log(f"[ERR] putaran cek gagal: {e}")
            elapsed = time.monotonic() - started
            time.sleep(max(1.0, cfg["interval"] - elapsed))
    except KeyboardInterrupt:
        log("[STOP] dihentikan")
        return 0


if __name__ == "__main__":
    sys.exit(main())