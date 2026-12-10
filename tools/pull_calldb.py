#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从通话库拉一批真实通话，落成 judge 能直接判的 data/in/<name>/turns.jsonl。

    .venv/bin/python tools/pull_calldb.py --hours 24 --name tc-test-1120
    .venv/bin/python tools/pull_calldb.py --call-id 824ac876-... --name one-call
    python3 cli.py run data/in/tc-test-1120 --no-truth        # 判
    python3 cli.py answer data/in/tc-test-1120                # 回答维度指标

只读：全程只有 SELECT。连库配置读环境变量，没有再读仓库根的 config.local.env（已 gitignore）：
    CALLDB_HOST / CALLDB_PORT / CALLDB_USER / CALLDB_PASSWORD / CALLDB_NAME(默认 ai_db)
    CALLDB_IFACE   出口网卡。auto（默认）= 路由表里带 30.100/14 的那张（飞连）；
                   none = 走系统默认路由。测试库只认飞连出口，默认路由会超时。

要 pymysql（判定本身零依赖，只有这个工具要）：python3 -m venv .venv && .venv/bin/pip install pymysql
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "judge"))
import adapters  # noqa: E402

IP_BOUND_IF = 25          # macOS：把 socket 绑到指定网卡，不用 sudo 加路由
COLS = ("call_id", "seq", "role", "modality", "source", "text", "query_id",
        "turn_trace_id", "tts_status", "created_at")


def load_env() -> None:
    f = ROOT / "config.local.env"
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def vpn_iface() -> str | None:
    out = subprocess.run(["netstat", "-rn", "-f", "inet"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        p = line.split()
        if p and p[0] == "30.100/14":
            return p[-1]
    return None


def bind_iface(name: str) -> str | None:
    """让之后新建的连接都从这张网卡出去。返回实际绑的网卡名。"""
    iface = vpn_iface() if name == "auto" else (None if name == "none" else name)
    if not iface or sys.platform != "darwin":
        return None
    idx = socket.if_nametoindex(iface)

    def create_connection(addr, timeout=None, source_address=None, **_):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.IPPROTO_IP, IP_BOUND_IF, idx)
        s.settimeout(timeout or 10)
        s.connect((socket.gethostbyname(addr[0]), addr[1]))
        return s

    socket.create_connection = create_connection
    return iface


def connect():
    try:
        import pymysql
    except ImportError:
        sys.exit("没装 pymysql：python3 -m venv .venv && .venv/bin/pip install pymysql，再用 .venv/bin/python 跑")
    miss = [k for k in ("CALLDB_HOST", "CALLDB_USER", "CALLDB_PASSWORD") if not os.environ.get(k)]
    if miss:
        sys.exit(f"缺连库配置 {'、'.join(miss)}：写进环境变量或 {ROOT / 'config.local.env'}")
    return pymysql.connect(
        host=os.environ["CALLDB_HOST"], port=int(os.environ.get("CALLDB_PORT", "3306")),
        user=os.environ["CALLDB_USER"], password=os.environ["CALLDB_PASSWORD"],
        database=os.environ.get("CALLDB_NAME", "ai_db"), charset="utf8mb4",
        connect_timeout=10, read_timeout=60, cursorclass=pymysql.cursors.DictCursor)


def fetch(conn, a) -> tuple[list[dict], dict]:
    with conn.cursor() as cur:
        if a.call_id:
            ids = list(a.call_id)
        else:
            # 先定通话，再整通取行 —— 按时间窗直接取行会把跨窗口的通话切掉一半
            cur.execute(
                "SELECT call_id FROM voice_call_turn WHERE created_at >= NOW() - INTERVAL %s HOUR "
                "AND source = 'dify' GROUP BY call_id ORDER BY MAX(id) DESC LIMIT %s",
                (a.hours, a.limit_calls))
            ids = [r["call_id"] for r in cur.fetchall()]
        if not ids:
            return [], {}
        marks = ",".join(["%s"] * len(ids))
        cur.execute(f"SELECT {', '.join(COLS)} FROM voice_call_turn "
                    f"WHERE call_id IN ({marks}) ORDER BY call_id, seq", ids)
        rows = cur.fetchall()
        cur.execute(f"SELECT call_id, client, uid, start_at, duration_s, end_reason "
                    f"FROM voice_call WHERE call_id IN ({marks})", ids)
        calls = {r["call_id"]: r for r in cur.fetchall()}
    for r in rows:
        r["client"] = (calls.get(r["call_id"]) or {}).get("client")
        r["created_at"] = str(r.get("created_at") or "")
    return rows, calls


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", required=True, help="落到 data/in/<name>/")
    ap.add_argument("--hours", type=int, default=24, help="取最近多少小时内有真答的通话")
    ap.add_argument("--limit-calls", type=int, default=200)
    ap.add_argument("--call-id", action="append", help="只取指定通话，可重复")
    a = ap.parse_args()

    load_env()
    iface = bind_iface(os.environ.get("CALLDB_IFACE", "auto"))
    conn = connect()
    try:
        rows, calls = fetch(conn, a)
    finally:
        conn.close()
    turns = adapters.rounds_from_calldb_rows(rows)
    if not turns:
        print("没取到任何一轮：时间窗里没有带真答的通话")
        return 1

    out = ROOT / "data/in" / a.name
    out.mkdir(parents=True, exist_ok=True)
    (out / "turns.jsonl").write_text(
        "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in turns), encoding="utf-8")
    empty = sum(1 for t in turns if not (t["voice"] or t["detail"]))
    traced = sum(1 for t in turns if t["trace_id"])
    manifest = {
        "source": "calldb", "db": os.environ.get("CALLDB_NAME", "ai_db"),
        "pulled_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "window": {"call_id": a.call_id} if a.call_id else {"hours": a.hours},
        "calls": len(calls), "rounds": len(turns), "empty_answer": empty,
        "with_trace_id": traced, "evidence": "未接（没有 evidence.jsonl 时证据类判据不判）",
        "clients": {str(k): sum(1 for c in calls.values() if c.get("client") == k)
                    for k in {c.get("client") for c in calls.values()}},
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
    print(f"OK {out / 'turns.jsonl'}  {len(calls)} 通 / {len(turns)} 轮"
          f"（空答 {empty}，带 trace id {traced}）　出口网卡 {iface or '系统默认'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
