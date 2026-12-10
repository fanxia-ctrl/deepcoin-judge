#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 `cli.py run` 会发给 LLM 的每一次调用原样导出来，另配一个回灌脚本。

    python3 tools/dump_prompts.py <run_dir> -o /tmp/jdg          # 导出
    python3 tools/dump_prompts.py <run_dir> -o /tmp/jdg --ingest  # 回灌成 cache.jsonl

为什么要这个：judge 的端点（glm）不通时，不想为了换后端去改 pipeline。
pipeline 的缓存是内容寻址的 —— 键是 case_id | 分组 | sha256(system + user)，
值是 LLM 的原始输出。所以只要把「同样的 prompt」交给别的后端产出原始输出，
按同样的键写进 `<out>/cache.jsonl`，再跑一遍 `cli.py run`，就 100% 命中缓存：
rubric、prompt 拼装、解析、引用校验、计分、报告、复核表全是 judge 自己的代码，
唯一换掉的是「谁来回答这个 prompt」。

组装逻辑逐行照抄 pipeline.judge_turn（只取 samples=1、首次尝试那一次调用）——
改了 judge_turn 的组装方式，这里要跟着改，否则键对不上、缓存全 miss（run 会照常
去打 LLM，不会静默出错，只是白导了）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "judge"))

import adapters                                   # noqa: E402
import prompts                                    # noqa: E402
from context import build_ctx, missing_materials  # noqa: E402
from pipeline import Cache, parse_verdicts        # noqa: E402
from rubric import NEEDS_EVIDENCE, NEEDS_TRUTH, THEMES, group_key, groups  # noqa: E402


def safe(cid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", cid)


def calls_for(turn: dict, truth: dict, evidence_chars: int, grps) -> list[dict]:
    """照 judge_turn：每个没被材料缺失整组挡掉的分组 → 一次调用。"""
    cid = str(turn.get("case_id") or "")
    ctx = build_ctx(turn, truth, evidence_chars)
    missing = missing_materials(ctx)
    out = []
    for grp in grps:
        blocked = [th.key for th in grp
                   if (NEEDS_TRUTH in th.needs and "truth" in missing)
                   or (NEEDS_EVIDENCE in th.needs and "evidence" in missing)]
        if blocked and len(blocked) == len(grp):
            continue
        codes = [t.code for th in grp for t in th.tips]
        system, user = prompts.build(grp, ctx)
        gk = group_key(grp)
        out.append({"k": Cache.key(cid, gk, system, user), "case_id": cid, "group": gk,
                    "codes": codes, "system": system, "user": user})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run", type=Path)
    ap.add_argument("-o", "--out", type=Path, required=True)
    ap.add_argument("--group", default="one", choices=("one", "bundle", "theme"))
    ap.add_argument("--evidence-chars", type=int, default=4000)
    ap.add_argument("--ingest", action="store_true",
                    help="读 <out>/answers/*.txt，校验后写 <out>/cache.jsonl")
    a = ap.parse_args()

    turns = [t for t in adapters.load("auto", a.run) if adapters.ok(t)]
    grps = groups(a.group, THEMES)
    calls = [c for t in turns for c in calls_for(t, {}, a.evidence_chars, grps)]
    pdir, adir = a.out / "prompts", a.out / "answers"

    if not a.ingest:
        pdir.mkdir(parents=True, exist_ok=True)
        adir.mkdir(parents=True, exist_ok=True)
        idx = []
        for c in calls:
            name = safe(c["case_id"]) + "__" + safe(c["group"])
            (pdir / f"{name}.system.txt").write_text(c["system"], encoding="utf-8")
            (pdir / f"{name}.user.txt").write_text(c["user"], encoding="utf-8")
            idx.append({"name": name, "k": c["k"], "case_id": c["case_id"],
                        "codes": c["codes"], "system_chars": len(c["system"]),
                        "user_chars": len(c["user"])})
        (a.out / "index.json").write_text(json.dumps(idx, ensure_ascii=False, indent=1),
                                          encoding="utf-8")
        sc = sorted(i["system_chars"] for i in idx)
        uc = sorted(i["user_chars"] for i in idx)
        print(f"{len(turns)} 轮（ok 过滤后）→ {len(calls)} 次调用，写到 {pdir}")
        print(f"   system 字符 p50 {sc[len(sc)//2]:,} max {sc[-1]:,}　"
              f"user 字符 p50 {uc[len(uc)//2]:,} max {uc[-1]:,}")
        print(f"   不同 system prompt 共 {len({c['system'] for c in calls})} 种")
        return 0

    # ── 回灌 ──
    idx = {i["name"]: i for i in json.loads((a.out / "index.json").read_text(encoding="utf-8"))}
    ok, bad, missing = [], [], []
    for name, i in idx.items():
        f = adir / f"{name}.txt"
        if not f.exists():
            missing.append(name)
            continue
        raw = f.read_text(encoding="utf-8")
        vs, err = parse_verdicts(raw, i["codes"])
        (bad if err else ok).append((i, raw, err))
    cache = a.out / "cache.jsonl"
    with cache.open("w", encoding="utf-8") as fh:
        for i, raw, _ in ok:
            fh.write(json.dumps({"k": i["k"], "raw": raw}, ensure_ascii=False) + "\n")
    print(f"校验通过 {len(ok)}　解析失败 {len(bad)}　缺答案 {len(missing)}　→ {cache}")
    for i, _, err in bad[:20]:
        print(f"   ✗ {i['name']}: {err[:120]}")
    if missing:
        print("   缺:", missing[:20])
    (a.out / "ingest_report.json").write_text(json.dumps(
        {"ok": len(ok), "bad": [{"name": i["name"], "err": e} for i, _, e in bad],
         "missing": missing}, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if not bad and not missing else 1


raise SystemExit(main())
