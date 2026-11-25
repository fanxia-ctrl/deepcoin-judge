#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人填过的标注表（lf_sheet 导出的那张）→ 人机一致率。

    python3 cli.py lf-review <标注表.xlsx> [-o 一致率.md]

出四样：
  1 逐条判据：机器命中里人判「对」的比例（精确率）、人补标的漏判（召回率）
  2 各项指标：机器口径的值 → 按人的标注修正后的值，以及逐轮一致率
  3 人直接给的三项标签（回答对不对 / 知识库资料切不切题 / 问题出在哪个环节）和机器的对照
  4 「要不要查账户数据」：人的标注对照规划实际查没查，得到人工口径的该查没查率、不该查却查率
抽样是分层的，所有比例都按「层总数 / 层内已标行数」加权估这批全部轮次；同时给出表里的原始计数。
拿不准、没填的格子不计入。只读这一张 xlsx（机器的结论在隐藏表「_机器」里）。
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import lf_sheet as S

OK = {"对", "是", "✅", "√", "y", "yes", "1", "正确"}
BAD = {"错", "否", "❌", "×", "x", "n", "no", "0", "不对"}
CODE = re.compile(r"neg_\d_\d")
ALIAS = {
    S.H_NEED: {"要": "要", "需要": "要", "是": "要", "不要": "不要", "不需要": "不要", "否": "不要"},
    S.H_CORRECT: {"对": "对", "部分": "部分", "部分对": "部分", "错": "错", "无依据可判": "无依据可判", "无依据": "无依据可判"},
    S.H_RECALL: {"正确": "正确", "部分": "部分", "无召回": "无召回", "误召回": "误召回"},
    S.H_STAGE: {"规划": "规划", "资料": "资料", "终答": "终答", "没问题": "没问题", "无": "没问题", "无问题": "没问题"},
    S.H_MISS: {"无": "无", "没有": "无", "有": "有"},
}
# 指标 → 哪些判据命中算一次（和 voice_metrics / lf_pipeline 的口径一致）
GROUPS = {
    "编造": ("neg_1_1", "neg_5_1", "neg_5_2"), "有据不答": ("neg_5_3",), "答非所问": ("neg_2_1",),
    "没答到位": ("neg_2_1", "neg_2_2", "neg_2_4"), "话术越界": ("neg_4_1", "neg_4_2", "neg_4_3", "neg_4_4"),
    "该查没查": ("neg_6_1",), "检索句不对题": ("neg_6_2",), "不该查却查": ("neg_6_3",),
    "知识不够答": ("neg_7_1",), "不适合电话说": ("neg_8_1",), "多轮衔接问题": ("neg_8_2",),
}


def _choice(head: str, v) -> str | None:
    return ALIAS[head].get(str(v or "").strip())


def _right(v) -> str | None:
    s = str(v or "").strip().lower()
    return "对" if s in OK else ("错" if s in BAD else None)


def _miss_codes(which, why) -> list[str]:
    text = f"{which or ''} {why or ''}"
    codes = CODE.findall(text)
    for c in S.criteria():                     # 没写编号、写了判据名字的也认
        if c["name"] in text and c["code"] not in codes:
            codes.append(c["code"])
    return list(dict.fromkeys(c for c in codes if c in S.CRIT))


def read(xlsx: Path) -> list[dict]:
    from openpyxl import load_workbook
    wb = load_workbook(xlsx, data_only=True)
    ws, mach = wb["标注"], wb["_机器"]
    hdr = [str(c.value or "") for c in ws[1]]
    col = {h: i for i, h in enumerate(hdr)}
    miss = [h for h in ("编号", S.H_NEED, S.H_CORRECT, S.H_RECALL, S.H_MISS, S.H_MISS_WHICH, S.H_MISS_WHY, S.H_STAGE) if h not in col]
    if miss:
        raise SystemExit(f"这张表缺列：{'、'.join(miss)}（要用 lf-sheet 导出的表）")
    mh = [str(c.value or "") for c in mach[1]]
    m_by = {str(r[0]): dict(zip(mh, r)) for r in mach.iter_rows(min_row=2, values_only=True) if r and r[0]}
    n_hit = sum(1 for h in hdr if re.fullmatch(r"命中\d+", h))
    out = []
    for r in ws.iter_rows(min_row=2, values_only=True):
        cid = str(r[col["编号"]] or "").strip()
        if not cid or cid not in m_by:
            continue
        m = m_by[cid]
        shown, every = json.loads(m.get("表里的命中") or "[]"), json.loads(m.get("全部命中") or "[]")
        verdicts = {}
        for i, code in enumerate(shown[:n_hit], 1):
            verdicts[code] = _right(r[col[f"命中{i} 判对吗"]])
        human = {h: _choice(h, r[col[h]]) for h in (S.H_NEED, S.H_CORRECT, S.H_RECALL, S.H_STAGE, S.H_MISS)}
        misses = _miss_codes(r[col[S.H_MISS_WHICH]], r[col[S.H_MISS_WHY]]) if human[S.H_MISS] == "有" else []
        filled = any(str(r[col[h]] or "").strip() for h in col if h in ALIAS or h.endswith("判对吗"))
        out.append({"id": cid, "stratum": m.get("抽样层"), "N": int(m.get("层总数") or 0), "shown": shown, "every": every,
                    "verdicts": verdicts, "misses": misses, "miss": human[S.H_MISS], "need": human[S.H_NEED],
                    "correct": human[S.H_CORRECT], "recall": human[S.H_RECALL], "stage": human[S.H_STAGE],
                    "m_correct": m.get("correct"), "m_recall": m.get("kb_recall"),
                    "m_stage": {"无": "没问题"}.get(str(m.get("primary")), str(m.get("primary"))),
                    "planned": bool(m.get("规划查了账户数据")), "filled": filled})
    return out


def kappa(pairs: list[tuple]) -> float | None:
    """多分类的 Cohen's kappa；一致率之外给它，是因为类别很不均衡时一致率会虚高。"""
    n = len(pairs)
    if not n:
        return None
    po = sum(a == b for a, b in pairs) / n
    ca, cb = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    pe = sum(ca[k] * cb.get(k, 0) for k in ca) / (n * n)
    return None if pe >= 1 else round((po - pe) / (1 - pe), 3)


def _rate(num: float, den: float):
    return round(num / den, 4) if den else None


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def compute(rows: list[dict]) -> dict:
    done = [r for r in rows if r["filled"]]
    per = Counter(r["stratum"] for r in done)
    for r in done:                                # 权重 = 这一层的总数 / 这一层已标的行数
        r["w"] = r["N"] / per[r["stratum"]] if per[r["stratum"]] else 0.0
    res: dict = {"sheet_rows": len(rows), "labeled": len(done),
                 "strata": {s: {"总数": next((r["N"] for r in rows if r["stratum"] == s), 0),
                                "表里": sum(1 for r in rows if r["stratum"] == s), "已标": per.get(s, 0)} for s in S.STRATA}}

    # 1 逐条判据
    crit = {c["code"]: {"code": c["code"], "stage": c["stage"], "name": c["name"], "tp": 0, "fp": 0, "unsure": 0, "blank": 0, "fn": 0,
                        "w_tp": 0.0, "w_fp": 0.0, "w_fn": 0.0} for c in S.criteria()}
    for r in done:
        for code, v in r["verdicts"].items():
            a = crit[code]
            if v == "对":
                a["tp"] += 1
                a["w_tp"] += r["w"]
            elif v == "错":
                a["fp"] += 1
                a["w_fp"] += r["w"]
            else:
                a["blank"] += 1
        for code in r["misses"]:
            if code not in r["every"]:            # 机器其实命中了的不算漏判
                crit[code]["fn"] += 1
                crit[code]["w_fn"] += r["w"]
    for a in crit.values():
        a["precision"] = _rate(a["w_tp"], a["w_tp"] + a["w_fp"])
        a["recall"] = _rate(a["w_tp"], a["w_tp"] + a["w_fn"])
    res["criteria"] = list(crit.values())
    res["miss_unnamed"] = sum(1 for r in done if r["miss"] == "有" and not r["misses"])

    # 2 各项指标：逐轮 机器 vs 人（人 = 机器命中且人判对，或人补标了漏判）
    groups = {}
    for name, codes in GROUPS.items():
        pairs, wm, wh, wn, agree = [], 0.0, 0.0, 0.0, 0.0
        for r in done:
            if r["miss"] not in ("无", "有"):
                continue
            mine = [c for c in codes if c in r["every"]]
            if any(c not in r["verdicts"] or r["verdicts"][c] is None for c in mine):
                continue                          # 这条命中没列出来，或人没给结论：这一轮在这个指标上不计
            m = bool(mine)
            h = any(r["verdicts"].get(c) == "对" for c in mine) or any(c in r["misses"] for c in codes)
            pairs.append((m, h))
            wn += r["w"]
            wm += r["w"] * m
            wh += r["w"] * h
            agree += r["w"] * (m == h)
        groups[name] = {"n": len(pairs), "machine": _rate(wm, wn), "human": _rate(wh, wn), "agree": _rate(agree, wn), "kappa": kappa(pairs),
                        "both": sum(1 for m, h in pairs if m and h), "only_machine": sum(1 for m, h in pairs if m and not h),
                        "only_human": sum(1 for m, h in pairs if h and not m)}
    res["groups"] = groups

    # 3 人直接给的标签 vs 机器
    def versus(hk: str, mk: str, options: list[str]) -> dict:
        pairs = [(r[mk], r[hk], r["w"]) for r in done if r[hk] and r[mk] in options]
        wn = sum(w for _, _, w in pairs)
        conf = defaultdict(int)
        for m, h, _ in pairs:
            conf[(m, h)] += 1
        return {"n": len(pairs), "agree": _rate(sum(w for m, h, w in pairs if m == h), wn), "kappa": kappa([(m, h) for m, h, _ in pairs]),
                "machine": {o: _rate(sum(w for m, _, w in pairs if m == o), wn) for o in options},
                "human": {o: _rate(sum(w for _, h, w in pairs if h == o), wn) for o in options},
                "confusion": {f"{m}→{h}": n for (m, h), n in sorted(conf.items())}}

    res["correct"] = versus("correct", "m_correct", ["对", "部分", "错", "无依据可判"])
    res["recall"] = versus("recall", "m_recall", ["正确", "部分", "无召回", "误召回"])
    res["stage"] = versus("stage", "m_stage", ["规划", "资料", "终答", "没问题"])
    c = res["correct"]
    judgeable = [(r["m_correct"], r["correct"], r["w"]) for r in done if r["correct"] in ("对", "部分", "错")]
    wj = sum(w for _, _, w in judgeable)
    c["human_right"], c["human_wrong"] = (_rate(sum(w for _, h, w in judgeable if h == k), wj) for k in ("对", "错"))

    # 4 要不要查账户数据：人的标注 vs 规划实际查没查
    need = [(r["need"], r["planned"], r["w"]) for r in done if r["need"] in ("要", "不要")]
    w_need = sum(w for h, _, w in need if h == "要")
    w_plan = sum(w for _, p, w in need if p)
    res["need"] = {"n": len(need),
                   "该查没查率": _rate(sum(w for h, p, w in need if h == "要" and not p), w_need),
                   "不该查却查率": _rate(sum(w for h, p, w in need if h == "不要" and p), w_plan),
                   "counts": {"要查·规划查了": sum(1 for h, p, _ in need if h == "要" and p), "要查·规划没查": sum(1 for h, p, _ in need if h == "要" and not p),
                              "不用查·规划查了": sum(1 for h, p, _ in need if h == "不要" and p), "不用查·规划没查": sum(1 for h, p, _ in need if h == "不要" and not p)}}
    return res


def render(res: dict, src: str = "") -> str:
    L = ["# 标注回收：人机一致率", "",
         f"- 标注表 {src}：{res['sheet_rows']} 行，已标 {res['labeled']} 行",
         "- 各层（按机器判的主因）：" + "；".join(f"{ {'无': '没发现问题'}.get(s, s)} 这批 {v['总数']} 轮、表里 {v['表里']}、已标 {v['已标']}"
                                             for s, v in res["strata"].items()),
         "- 所有比例按「层总数 / 层内已标行数」加权估这批全部轮次；拿不准和没填的不计。", ""]
    if not res["labeled"]:
        return "\n".join(L + ["这张表还没有人填。"]) + "\n"
    L += ["## 1 逐条判据", "", "精确率 = 机器命中里人判「对」的比例；召回率 = 人认为该命中的里面机器命中了多少（靠人补标的漏判算）。", "",
          "| 环节 | 判据 | 机器命中（表里） | 人判对 | 人判错 | 没给结论 | 精确率 | 人补标漏判 | 召回率 |", "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for a in res["criteria"]:
        shown = a["tp"] + a["fp"] + a["blank"]
        if not shown and not a["fn"]:
            continue
        L.append(f"| {a['stage']} | {a['code']} {a['name']} | {shown} | {a['tp']} | {a['fp']} | {a['blank']} | {_pct(a['precision'])} | {a['fn']} | {_pct(a['recall'])} |")
    if res["miss_unnamed"]:
        L += ["", f"有 {res['miss_unnamed']} 行选了「有漏判」但没写是哪条，没计入。"]
    L += ["", "## 2 各项指标：机器口径 → 人工口径", "", "逐轮比：机器说这一轮有没有这个问题，对照人核过之后有没有。", "",
          "| 指标 | 可比的轮次 | 机器口径 | 人工口径 | 逐轮一致率 | kappa | 都认为有 | 只有机器认为有 | 只有人认为有 |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for name, g in res["groups"].items():
        L.append(f"| {name} | {g['n']} | {_pct(g['machine'])} | {_pct(g['human'])} | {_pct(g['agree'])} | {g['kappa'] if g['kappa'] is not None else '—'} | "
                 f"{g['both']} | {g['only_machine']} | {g['only_human']} |")
    for key, title, note in (("correct", "回答对不对", ""), ("recall", "知识库资料切不切题", ""), ("stage", "问题主要出在哪个环节", "")):
        v = res[key]
        L += ["", f"## 3 {title}（人直接标，对照机器）", "", f"- 可比 {v['n']} 轮，一致率 {_pct(v['agree'])}，kappa {v['kappa'] if v['kappa'] is not None else '—'}",
              "- 分布（机器 → 人）：" + "；".join(f"{o} {_pct(v['machine'][o])} → {_pct(v['human'][o])}" for o in v["machine"])]
        if key == "correct":
            L.append(f"- 人工口径的正确率（只算可判的）：对 {_pct(v.get('human_right'))}，错 {_pct(v.get('human_wrong'))}")
        if v["confusion"]:
            L.append("- 对照明细（机器→人：轮数）：" + "，".join(f"{k} {n}" for k, n in v["confusion"].items()))
    n = res["need"]
    L += ["", "## 4 要不要查账户数据（人标）对照规划实际查没查", "",
          f"- 可比 {n['n']} 轮：" + "，".join(f"{k} {v}" for k, v in n["counts"].items()),
          f"- 人工口径：该查没查率 {_pct(n['该查没查率'])}（人认为要查的里面规划没查的），不该查却查率 {_pct(n['不该查却查率'])}（规划查了的里面人认为不用查的）"]
    return "\n".join(L) + "\n"


def main(xlsx: Path, out: Path | None = None) -> int:
    rows = read(xlsx)
    res = compute(rows)
    md = render(res, xlsx.name)
    out = out or xlsx.with_name(xlsx.stem + "_一致率.md")
    out.write_text(md, encoding="utf-8")
    out.with_suffix(".json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(md if res["labeled"] else f"{xlsx.name}：{res['sheet_rows']} 行，还没有人填。")
    print(f"→ {out}")
    return 0
