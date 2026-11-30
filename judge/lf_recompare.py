#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""判定规则改版后，拿同一张已回收的标注表比新旧两版：各维度机器和人的一致率、精确率、召回率并排。

    python3 judge/lf_recompare.py <人填过的表.xlsx> <原导出表（带 _机器）.xlsx> <新版判定目录> [--blank-ok] [-o 对照.md]

人的结论取法和 lf-review 一样（read_dims，AI 先填的格子以人的核对为准），所以和表里先填的是哪一版无关；
新版机器的结论按 answer_dims.machine 从新判定目录的 lf_judge.jsonl 现算。新版去掉的维度不比。
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

import answer_dims as AD
import lf_review as R

HIT = {"命中": True, "没命中": False, "不适用": False}


def truth(sheet: Path, orig: Path, blank_ok: bool) -> tuple[dict, dict]:
    """→ ({(编号, 维度): 人的结论}, {(编号, 维度): 旧版机器结论})"""
    rows = R.read_dims(sheet, blank_ok, orig)
    hum = {(r["id"], r["dim"]): r["label"] for r in rows if r["label"]}
    old = {(r["id"], r["dim"]): r["m"] for r in rows}
    why = {(r["id"], r["dim"]): r["why"] for r in rows}
    return hum, old, why


def new_machine(run: Path) -> dict:
    out = {}
    for l in open(run / "lf_judge.jsonl", encoding="utf-8"):
        row = json.loads(l)
        for d in AD.DIMS:
            m, ev = AD.machine(d, row)
            out[(row["case_id"], d.key)] = (m, ev)
    return out


def stats(pairs):
    tp = sum(1 for m, h in pairs if m and h); fp = sum(1 for m, h in pairs if m and not h)
    fn = sum(1 for m, h in pairs if not m and h); n = len(pairs)
    return {"n": n, "agree": (n - fp - fn) / n if n else None, "fp": fp, "fn": fn, "tp": tp,
            "precision": tp / (tp + fp) if tp + fp else None, "recall": tp / (tp + fn) if tp + fn else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sheet", type=Path); ap.add_argument("orig", type=Path); ap.add_argument("run", type=Path)
    ap.add_argument("--blank-ok", action="store_true"); ap.add_argument("-o", "--out", type=Path)
    a = ap.parse_args()
    hum, old, why = truth(a.sheet, a.orig, a.blank_ok)
    new = new_machine(a.run)
    res, diffs = [], defaultdict(list)
    for d in AD.DIMS:
        keys = [k for k in hum if k[1] == d.key and k in new]
        if d.key == AD.D_CORRECT:
            pv = [(old.get(k), hum[k]) for k in keys if old.get(k)]
            pn = [(new[k][0], hum[k]) for k in keys if new[k][0]]
            res.append({"维度": d.key, "环节": d.stage, "可比": len(pn),
                        "旧版一致": sum(1 for m, h in pv if m == h) / len(pv) if pv else None,
                        "新版一致": sum(1 for m, h in pn if m == h) / len(pn) if pn else None})
            for k in keys:
                if new[k][0] and new[k][0] != hum[k]:
                    diffs[d.key].append((k[0], hum[k], why.get(k, ""), new[k][0], new[k][1]))
            continue
        po = [(HIT.get(old.get(k)), HIT[hum[k]]) for k in keys if HIT.get(old.get(k)) is not None]
        pn = [(HIT.get(new[k][0]), HIT[hum[k]]) for k in keys if HIT.get(new[k][0]) is not None]
        so, sn = stats(po), stats(pn)
        res.append({"维度": d.key, "环节": d.stage, "可比": sn["n"],
                    "旧版一致": so["agree"], "新版一致": sn["agree"], "旧版误判": so["fp"], "新版误判": sn["fp"],
                    "旧版漏判": so["fn"], "新版漏判": sn["fn"], "人认为命中": sn["tp"] + sn["fn"]})
        for k in keys:
            m = HIT.get(new[k][0])
            if m is not None and m != HIT[hum[k]]:
                diffs[d.key].append((k[0], hum[k], why.get(k, ""), new[k][0], new[k][1]))
    pct = lambda x: "—" if x is None else f"{x * 100:.1f}%"
    L = ["# 判定改版前后对照（同一批人工标注）", "",
         f"- 标注表：{a.sheet.name}；新版判定：{a.run}", "- 一致 = 机器和人结论相同的轮次占可比轮次；误判 = 机器命中、人没命中；漏判 = 人命中、机器没命中。", "",
         "| 环节 | 维度 | 可比 | 旧版一致 | 新版一致 | 旧版误判 | 新版误判 | 旧版漏判 | 新版漏判 | 人认为命中 |",
         "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in res:
        L.append(f"| {r['环节']} | {r['维度']} | {r['可比']} | {pct(r['旧版一致'])} | {pct(r['新版一致'])} | "
                 f"{r.get('旧版误判', '—')} | {r.get('新版误判', '—')} | {r.get('旧版漏判', '—')} | {r.get('新版漏判', '—')} | {r.get('人认为命中', '—')} |")
    L += ["", "## 新版仍和人不一致的地方", ""]
    for dk, xs in diffs.items():
        L += [f"### {dk}（{len(xs)} 处）", ""]
        for cid, h, w, m, ev in xs[:15]:
            mw = "；".join(f"{e.get('quote', '')[:40]} {e.get('why', '')[:80]}" for e in ev)[:160]
            L.append(f"- `{cid}` 人：{h}{'（' + w[:60] + '）' if w else ''}　机器：{m}（{mw}）")
        L.append("")
    md = "\n".join(L) + "\n"
    out = a.out or a.run / "对照_人工标注.md"
    out.write_text(md, encoding="utf-8")
    out.with_suffix(".json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(md[:4000]); print("→", out)


if __name__ == "__main__":
    main()
