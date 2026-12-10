#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调用 deepcoin-judge 服务的示例客户端。单文件、只用标准库，拷走就能用。

    # 提交一批轮次，等它判完，结果落到 ./judge-out/<任务id>/
    python3 judge_client.py submit turns.jsonl --url http://服务器:8787 --key <你的key>

    # 中途断了（Ctrl-C、网络掉了），任务在服务端照常跑，拿 id 接着等
    python3 judge_client.py wait 20260928-121700-10f683 --url ... --key ...

    # 看看状态、取消
    python3 judge_client.py status <id>
    python3 judge_client.py cancel <id>

--url / --key 也可以用环境变量 JUDGE_URL / JUDGE_KEY。

输入文件：.jsonl 一行一轮，或 .json（一个数组，或 {"turns": [...]}）。
每轮至少要有 query 和回答（voice，或者直接叫 answer）。字段说明见服务端 docs/service.md。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

TERMINAL = ("done", "failed", "cancelled")


class Client:
    def __init__(self, url: str, key: str, *, use_proxy: bool = False, timeout: int = 60):
        self.url, self.key, self.timeout = url.rstrip("/"), key, timeout
        # 服务端多半是裸 IP，本机的系统代理常常把它代理坏 —— 默认直连，要走代理加 --use-proxy
        handlers = [] if use_proxy else [urllib.request.ProxyHandler({})]
        self.open = urllib.request.build_opener(*handlers).open

    def _req(self, method: str, path: str, body: bytes | None = None,
             ctype: str = "application/json") -> tuple[int, bytes]:
        req = urllib.request.Request(self.url + path, data=body, method=method, headers={
            "Authorization": f"Bearer {self.key}", "Content-Type": ctype})
        try:
            with self.open(req, timeout=self.timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def _json(self, method: str, path: str, body: bytes | None = None,
              ctype: str = "application/json") -> dict:
        code, raw = self._req(method, path, body, ctype)
        data = json.loads(raw) if raw[:1] in (b"{", b"[") else {"error": raw.decode("utf-8", "replace")}
        if code >= 400:
            raise SystemExit(f"HTTP {code}：{data.get('error', data)}")
        return data

    def submit(self, turns: list[dict], options: dict) -> dict:
        body = json.dumps({"turns": turns, "options": options}, ensure_ascii=False).encode("utf-8")
        return self._json("POST", "/v1/jobs", body)

    def job(self, jid: str) -> dict:
        return self._json("GET", f"/v1/jobs/{jid}")

    def results(self, jid: str, full: bool = False) -> list[dict | None]:
        return self._json("GET", f"/v1/jobs/{jid}/results" + ("?full=1" if full else ""))["results"]

    def file(self, jid: str, what: str) -> bytes | None:
        code, raw = self._req("GET", f"/v1/jobs/{jid}/{what}")
        return raw if code == 200 else None

    def cancel(self, jid: str) -> dict:
        return self._json("POST", f"/v1/jobs/{jid}/cancel", b"")

    def wait(self, jid: str, every: float = 10.0) -> dict:
        """轮询到任务结束。默认 10 秒一次：一轮要判几十秒，问得再勤也不会更快。"""
        last = None
        while True:
            j = self.job(jid)
            line = f"{j['status']} {j['progress']['done']}/{j['progress']['total']}"
            if j.get("queue_position"):
                line += f"（前面还有 {j['queue_position']} 个任务）"
            if j.get("note"):
                line += f"　{j['note']}"
            if line != last:
                print(f"  {time.strftime('%H:%M:%S')}  {line}", flush=True)
                last = line
            if j["status"] in TERMINAL:
                return j
            time.sleep(every)


def load_turns(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        return [json.loads(l) for l in text.splitlines() if l.strip()]
    data = json.loads(text)
    return data["turns"] if isinstance(data, dict) else data


def save(c: Client, j: dict, out: Path) -> Path:
    d = out / j["id"]
    d.mkdir(parents=True, exist_ok=True)
    rows = c.results(j["id"])
    (d / "results.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    (d / "job.json").write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")
    for what, name in (("report", "report.md"), ("sheet", "复核表.xlsx")):
        blob = c.file(j["id"], what)
        if blob:
            (d / name).write_bytes(blob)
    return d


def summarize(j: dict, out_dir: Path | None) -> None:
    s = j.get("summary") or {}
    print(f"\n任务 {j['id']}：{j['status']}，{j['progress']['done']}/{j['progress']['total']} 轮")
    print(f"判据指纹 {j.get('rubric')}　端点指纹 {', '.join(j.get('endpoint') or []) or '（这次没实际调模型）'}")
    if s.get("verdicts"):
        print("结论：" + "　".join(f"{k} {v}" for k, v in s["verdicts"].items()))
    if s.get("incomplete"):
        print(f"其中 {s['incomplete']} 轮判定不完整，结论不可信")
    if j.get("error"):
        print(f"原因：{j['error']}")
    if out_dir:
        print(f"结果在 {out_dir}/")


def main() -> int:
    ap = argparse.ArgumentParser(description="deepcoin-judge 服务客户端")
    ap.add_argument("--url", default=os.environ.get("JUDGE_URL", "http://127.0.0.1:8787"))
    ap.add_argument("--key", default=os.environ.get("JUDGE_KEY", ""))
    ap.add_argument("--use-proxy", action="store_true", help="走系统代理（默认直连）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("submit", help="提交并等结果")
    p.add_argument("file", type=Path)
    p.add_argument("--name", default="")
    p.add_argument("--samples", type=int, default=None,
                   help="每轮判几次，默认 3（bench 协议）；1 快三倍但结果会抖")
    p.add_argument("--out", type=Path, default=Path("judge-out"))
    p.add_argument("--no-wait", action="store_true", help="只提交，打印任务 id 就退出")

    p = sub.add_parser("wait", help="等一个已提交的任务")
    p.add_argument("id")
    p.add_argument("--out", type=Path, default=Path("judge-out"))

    sub.add_parser("status", help="看状态").add_argument("id")
    sub.add_parser("cancel", help="取消").add_argument("id")

    a = ap.parse_args()
    if not a.key:
        ap.error("缺 --key（或环境变量 JUDGE_KEY）")
    c = Client(a.url, a.key, use_proxy=a.use_proxy)

    if a.cmd == "submit":
        opts = {k: v for k, v in (("name", a.name or a.file.stem), ("samples", a.samples))
                if v not in (None, "")}
        j = c.submit(load_turns(a.file), opts)
        print(f"已提交：任务 {j['id']}，{j['progress']['total']} 轮")
        for w in j.get("warnings") or []:
            print(f"  ！{w}")
        if a.no_wait:
            print(f"之后用：python3 {Path(sys.argv[0]).name} wait {j['id']}")
            return 0
        print(f"（Ctrl-C 只是不等了，任务在服务端照常跑；之后 wait {j['id']} 接着等）")
    elif a.cmd == "wait":
        j = c.job(a.id)
    elif a.cmd == "status":
        print(json.dumps(c.job(a.id), ensure_ascii=False, indent=1))
        return 0
    else:
        print(json.dumps(c.cancel(a.id), ensure_ascii=False, indent=1))
        return 0

    try:
        j = c.wait(j["id"])
    except KeyboardInterrupt:
        print(f"\n不等了。任务 {j['id']} 还在服务端跑，之后 wait {j['id']} 接着等")
        return 130
    d = save(c, j, a.out) if j["progress"]["done"] else None
    summarize(j, d)
    return 0 if j["status"] == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
