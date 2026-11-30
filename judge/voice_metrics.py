#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回答维度汇总：把逐轮判定收成评测规范第 6 节的那几个指标，按阈值出通过 / 不通过。

输出的形状就是 voice-judger 各维度插件的那一套：
    {dim, pass, blocking, warnings, 指标值, 阈值检查, 证据, 理由, 样本}
pass 三值：True / False / None（没有一项指标有数据）。

两类指标分开算，分母不一样：
  规则类   空答率 / 报错话术 / 字数 / 语言一致 —— 不调模型，所有轮次都算
  判据类   答非所问 / 答到位 / 话术越界 / 编造 / 有据不答 —— 只算 judge 真判到了那条判据的轮次；
           一条都没判到（比如没有证据）记 None，报告里是「无数据」，不是 0
"""
from __future__ import annotations

import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent

ERROR_TALK = re.compile(r"系统繁忙|稍后再试|稍后重试|暂时无法|服务(异常|不可用)|出了点问题|网络(异常|开小差)")
LONG_TURN, SHORT_SENT = 100, 50
EVIDENCE_CAP = 300         # 证据清单最多列多少轮，全量在 judge.jsonl

# 指标 → 哪些判据命中算一次。分母 = 这些判据里至少有一条被判到（hit 不是 None）的轮次
TIP_METRICS = {
    "答非所问率": ("neg_2_1",),
    "话术越界率": ("neg_4_1", "neg_4_2", "neg_4_3", "neg_4_4"),
    "编造率": ("neg_1_1", "neg_5_1", "neg_5_2"),
    "有据不答率": ("neg_5_3",),
}
# 答到位 = 既没答偏，也没漏讲该讲的规则，也没笼统到不可执行
NOT_SOLVED = ("neg_2_1", "neg_2_2", "neg_2_4")


def _answer(t: dict) -> str:
    return (str(t.get("voice") or "") + str(t.get("detail") or "")).strip()


def _ratio(num: int, den: int):
    return round(num / den, 4) if den else None


def check(metrics: dict, th: dict):
    """和 voice-judger judges/common.check 同一个口径，搬过去不用改。"""
    checks, blocking, warnings = {}, [], []
    for k, spec in (th.get("metrics") or {}).items():
        v = metrics.get(k)
        if v is None:
            checks[k] = {"值": None, "阈值": spec, "结果": "无数据"}
            continue
        ok = not (("max" in spec and v > spec["max"]) or ("min" in spec and v < spec["min"]))
        checks[k] = {"值": v, "阈值": spec, "结果": "通过" if ok else "超阈值"}
        if not ok:
            (blocking if spec.get("level") == "block" else warnings).append(
                f"{k}={v}（{spec.get('spec', '')}）")
    return checks, blocking, warnings


def summarize(turns: list[dict], rows: list[dict], th: dict | None = None) -> dict:
    """turns：数据源读出来的全部轮次（含空答）；rows：judge.jsonl（只有非空答的轮次）。"""
    th = th if th is not None else json.loads(
        (HERE / "answer_thresholds.json").read_text(encoding="utf-8"))
    by_id = {str(t.get("case_id")): t for t in turns}
    answered = [t for t in turns if _answer(t)]
    m: dict = {}
    evid: list[dict] = []

    def note(kind: str, t: dict, why: str = "", quote: str = ""):
        evid.append({"类型": kind, "case_id": t.get("case_id"), "call_id": t.get("call_id"),
                     "turn": t.get("turn_no"), "问题": str(t.get("query") or "")[:120],
                     "回答": _answer(t)[:200], "引用": quote, "理由": why})

    # ── 规则类 ──
    empty = [t for t in turns if not _answer(t)]
    m["空答率"] = _ratio(len(empty), len(turns))
    for t in empty:
        note("空答", t)
    err = [(t, ERROR_TALK.search(_answer(t))) for t in answered]
    err = [(t, x) for t, x in err if x]
    m["报错话术占比"] = _ratio(len(err), len(answered))
    for t, x in err:
        note("报错话术", t, quote=x.group(0))
    m["整轮超100字占比"] = _ratio(sum(1 for t in answered if len(str(t.get("voice") or "")) > LONG_TURN),
                               len(answered))
    sents = [s for t in answered for s in (t.get("sentences") or [])]
    m["单句50字内占比"] = _ratio(sum(1 for s in sents if len(s) <= SHORT_SENT), len(sents))
    lang = [r for r in rows if "R8" in (r.get("scored_rules") or [])]
    m["语言不一致率"] = _ratio(len(lang), len(rows))
    for r in lang:
        d = next((x for x in r.get("rule_detail") or [] if x.get("rule") == "R8"), {})
        note("语言不一致", by_id.get(str(r.get("case_id")), r), d.get("why", ""), d.get("quote", ""))

    # ── 判据类 ──
    def judged(r: dict, codes) -> dict:
        return {v["code"]: v for v in r.get("verdicts") or []
                if v.get("code") in codes and v.get("hit") is not None}

    for name, codes in TIP_METRICS.items():
        num = den = 0
        for r in rows:
            vs = judged(r, codes)
            if not vs:
                continue
            den += 1
            hits = [v for v in vs.values() if v.get("hit")]
            if hits:
                num += 1
                note(name[:-1], by_id.get(str(r.get("case_id")), r),
                     "；".join(f"{v['code']} {v.get('why', '')}" for v in hits),
                     hits[0].get("quote", ""))
        m[name] = _ratio(num, den)
    num = den = 0
    for r in rows:
        vs = judged(r, NOT_SOLVED)
        sent = {v.get("code") for v in r.get("verdicts") or []} & set(NOT_SOLVED)   # lf 流程没发 neg_2_2，按发了的那几条算
        if not sent or len(vs) < len(sent):
            continue
        den += 1
        num += not any(v.get("hit") for v in vs.values())
    m["答到位率"] = _ratio(num, den)

    checks, blocking, warnings = check(m, th)
    has_data = any(c["结果"] != "无数据" for c in checks.values())
    with_ev = sum(1 for r in rows if str(r.get("evidence") or "").strip())
    no_data = [k for k, c in checks.items() if c["结果"] == "无数据"]
    reason = ("阻塞项超阈值：" + "；".join(blocking)) if blocking else (
        "阻塞项全部通过" if has_data else "没有任何指标有数据")
    if no_data:
        reason += f"。未判：{'、'.join(no_data)}（缺证据或没有样本）"
    return {
        "dim": "answer", "名称": "回答",
        "pass": None if not has_data else not blocking,
        "blocking": blocking, "warnings": warnings,
        "指标值": m, "阈值检查": checks,
        "证据": evid[:EVIDENCE_CAP], "证据总数": len(evid),
        "理由": reason,
        "样本": {"轮次": len(turns), "有回答": len(answered), "已判": len(rows),
                 "带证据": with_ev,
                 "判定不完整": sum(1 for r in rows if not r.get("complete")),
                 "通话": len({t.get("call_id") for t in turns if t.get("call_id")})},
    }


def write(turns: list[dict], rows: list[dict], out: Path) -> dict:
    res = summarize(turns, rows)
    Path(out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def brief(res: dict) -> str:
    st = {True: "PASS", False: "FAIL", None: "未判（无数据）"}[res["pass"]]
    s = res["样本"]
    lines = [f"回答维度：{st}　{s['通话']} 通 / {s['轮次']} 轮，已判 {s['已判']}，带证据 {s['带证据']}"]
    for k, c in res["阈值检查"].items():
        v = c["值"]
        lim = c["阈值"]
        bound = f"≤{lim['max']:.0%}" if "max" in lim else f"≥{lim['min']:.0%}"
        lines.append(f"  {'阻塞' if lim.get('level') == 'block' else '观察'}  {k:<10} "
                     f"{'无数据' if v is None else f'{v:.1%}':>7}  {bound:<6} {c['结果']}")
    v = res["指标值"].get("单句50字内占比")
    lines.append(f"  记录  单句50字内占比 {'无数据' if v is None else f'{v:.1%}'}")
    return "\n".join(lines)
