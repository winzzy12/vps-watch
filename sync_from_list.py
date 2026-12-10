#!/usr/bin/env python3
"""Sinkronkan daftar target vps-watch dari file list (TSV/markdown).

Format file: satu baris per VPS, minimal kolom  NO <TAB> Nama <TAB> Host
Pemisah boleh TAB atau 2+ spasi. Baris duplikat (host sama) otomatis dibuang.

Pakai:
    python3 sync_from_list.py                    # default /root/listvps.md
    python3 sync_from_list.py /root/listvps.md   # eksplisit
    python3 sync_from_list.py --dry-run          # lihat hasil tanpa menulis
Setelah sinkron, restart service: systemctl restart vps-watch
"""
from __future__ import annotations

import json
import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.environ.get("VPS_WATCH_CONFIG", os.path.join(BASE_DIR, "config.json"))
STATE = os.environ.get("VPS_WATCH_STATE", os.path.join(BASE_DIR, "state.json"))
DEFAULT_LIST = os.environ.get("VPS_WATCH_LIST", "/root/listvps.md")
IP_RE = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")

# Port yang dicek per host (selain ICMP). Host web dapat tambahan port + cek HTTP.
DEFAULT_PORTS = [22]

# Host khusus (opsional) — isi lewat env supaya repo tetap bebas data pribadi:
#   export VPS_WATCH_WEB_HOSTS='{"203.0.113.30": {"ports": [22, 80, 443], "http": "http://203.0.113.30/"}}'
try:
    WEB_HOSTS = json.loads(os.environ.get("VPS_WATCH_WEB_HOSTS") or "{}")
    if not isinstance(WEB_HOSTS, dict):
        raise ValueError("harus objek JSON")
except Exception as exc:  # noqa: BLE001
    print(f"[WARN] VPS_WATCH_WEB_HOSTS tidak valid ({exc}) — diabaikan")
    WEB_HOSTS = {}


def parse(path: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip().lstrip("\ufeff")
            if not line or line.upper().startswith("NO"):
                continue
            parts = [p.strip() for p in re.split(r"\t+|\s{2,}", line) if p.strip()]
            if len(parts) < 3:
                parts = [p.strip() for p in line.split("\t") if p.strip()]
            if len(parts) < 3:
                print(f"[SKIP] kolom kurang: {line}")
                continue
            name, host = parts[1], parts[-1].replace("`", "").strip()
            if not IP_RE.match(host):
                print(f"[SKIP] host tidak valid: {line}")
                continue
            rows.append((name, host))
    return rows


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    path = args[0] if args else DEFAULT_LIST
    if not os.path.exists(path):
        print(f"[FATAL] file list tidak ada: {path}")
        return 1

    rows = parse(path)
    targets, seen, dups = [], {}, []
    for name, host in rows:
        if host in seen:
            dups.append(f"{name} == {seen[host]} ({host})")
            continue
        seen[host] = name
        extra = WEB_HOSTS.get(host, {})
        t = {"name": name, "host": host, "icmp": True, "tcp": extra.get("ports", DEFAULT_PORTS)}
        if extra.get("http"):
            t["http"] = extra["http"]
        targets.append(t)

    print(f"file     : {path}")
    print(f"baris    : {len(rows)} → target unik {len(targets)}")
    for t in targets:
        print(f"  - {t['name']:<38} {t['host']:<16} icmp+tcp{t['tcp']}{'+http' if t.get('http') else ''}")
    for d in dups:
        print(f"  ! duplikat dibuang: {d}")

    if dry:
        print("\n[dry-run] config tidak diubah")
        return 0

    cfg = json.load(open(CONFIG, encoding="utf-8"))
    cfg["targets"] = targets
    tmp = f"{CONFIG}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG)
    os.chmod(CONFIG, 0o600)
    if os.path.exists(STATE):
        os.remove(STATE)  # state lama tidak relevan untuk daftar baru
        print(f"state lama dihapus: {STATE}")
    print(f"\n[OK] {len(targets)} target ditulis ke {CONFIG}")
    print("Jalankan: systemctl restart vps-watch")
    return 0


if __name__ == "__main__":
    sys.exit(main())