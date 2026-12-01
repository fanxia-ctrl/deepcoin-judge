#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Langfuse 数据的整条判定流程：读 trace → 每轮取材料 → 判定 → 归因 → 回答维度结果（评测仓库插件的形状）。

每轮两次模型调用：
  ① pipeline.judge_turn   终答判据：rubric 的现有判据按 answer_dims.lf_themes() 裁过、改写过（维度 v3）
  ② stages               规划 2 条 + 终答 1 条 + 综合判定（对/部分/错、召回四分），一次调用
规则算的项（空答、报错话术、字数、语言、要查的数据取没取到、知识库没召回、长度是否超档位）不调模型。
维度清单、谁说了算见 answer_dims.py。

模型端点连不上时不拖住整批（评测仓库对各维度的要求）：正式判之前先发一次最小请求，不通就只跑规则；
中途连续调不通也停，后面的轮次模型判的部分记「未判」，原因写进结果的「未判项」。

产出（out_dir）：
  lf_judge.jsonl      逐轮：材料摘要、两次判定、规则、归因
  lf_summary.json     各维度计数
  lf_report.md        给人看的汇总
  answer_judge.json   回答维度结果，形状同评测仓库各维度插件：
                      {dim, 名称, pass, blocking, warnings, 指标值, 阈值检查, 证据, 理由, 未判项, 口径, 指标归属, 逐通, 样本}
"""
from __future__ import annotations

import json
import re
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import answer_dims
import stages
import voice_metrics
from pipeline import Cache, judge_turn, retry_hint
from rubric import groups
from score import score
from scorers import objective

HERE = Path(__file__).resolve().parent
EVIDENCE_CHARS = 24000     # 一轮的工具资料最长约 1 万字，加上系统给的本轮信息最长约 3 千字，不截

# 模型判的分环节判据 → 指标名
STAGE_METRICS = {"neg_6_1": "该查没查率", "neg_6_2": "检索句不对题率"}
RULE_METRICS = {"rule_data": "要查的数据没取到率", "rule_kb_empty": "知识库没召回率", "rule_length": "长度超档位率"}
# 指标 → 归在哪个环节（报告里的「归属维度」列）
METRIC_STAGE = {
    "该查没查率": "规划", "检索句不对题率": "规划", "规划有问题_次": "规划",
    "要查的数据没取到率": "资料", "知识库没召回率": "资料", "知识库召回错率": "资料", "无召回或误召回率": "资料", "资料有问题_次": "资料",
    "空答率": "终答", "报错话术占比": "终答", "语言不一致率": "终答", "整轮超100字占比": "终答", "单句50字内占比": "终答",
    "答非所问率": "终答", "答到位率": "终答", "话术越界率": "终答", "编造率": "终答",
    "长度超档位率": "终答", "终答有问题_次": "终答",
    "正确率_对": "整轮", "正确率_部分": "整轮", "正确率_错": "整轮",
}
# 要调模型才有的指标：没调模型 / 中途停了的时候在「未判项」里点名
LLM_METRICS = ("正确率_对", "正确率_错", "无召回或误召回率", "知识库召回错率", "编造率", "答非所问率", "答到位率", "话术越界率",
               "该查没查率", "检索句不对题率")
# 评测规范「回答」维度里这条流程还判不了的项，如实列出来，不假装判过
NOT_READY = [
    {"指标": "路由正确率", "原因": "规范口径是与人工标注的路由比对，这批数据没有人工标注"},
    {"指标": "端一致", "原因": "要同一个问题在网页端和 App 端各跑一遍再比，单批通话比不了"},
    {"指标": "数字逐个核对（nums 三值）", "原因": "未实现；目前数字是否有据在「不是按知识库答的」（编造率）里一起判"},
    {"指标": "逐条 bug 回归规则（规范第 12 节）", "原因": "未逐条实现；其中答非所问、编造、无召回硬答已由现有判据覆盖"},
]
METHOD = ("数据 = 这批通话的 Langfuse trace（按轮取 planner / final_answer 等节点；终答输入里的资料还原成逐次工具调用，"
          "和模型当时看到的一致）。规则算：空答、报错话术、字数、语言一致、要查的数据取没取到、长度是否超档位。"
          "模型判（每轮两次调用）：终答判据（维度 v3，见 answer_dims.py）+ 规划 2 条、终答 1 条，以及 对/部分/错、召回四分；"
          "编造率 = 「不是按知识库答的」（和资料相反或资料里没有）；答到位率 = 答非所问、笼统到不可执行都没命中；"
          "模型判的指标在人机一致率校准前只观察、不卡版本。没有 trace 的通不判。"
          "客户话没说完接着说、这一轮被新的一句顶掉而没作答的（终答节点标了被客户打断、回答为空），"
          "按规范「空答率扣除拆轮前段」不算空答、不参与判定，单独计数（被打断没作答_次）。")


# ---------------------------------------------------------------- 模型调用的保护
class Guard:
    """包在模型客户端外面：连续调不通就停，后面不再发请求。

    端点黑洞时每次调用最坏要等到超时，几百轮能拖几小时，平台任务会一直「进行中」。
    连续 limit 次调用失败后直接抛错（不发请求），各轮模型判的部分记「未判」；规则算的部分不受影响。"""

    def __init__(self, client, limit: int = 3):
        self.client, self.limit = client, limit
        self.name, self.model = getattr(client, "name", ""), getattr(client, "model", "")
        self.fails = self.ok_calls = 0
        self.reason = ""
        self.lock = threading.Lock()

    def preflight(self) -> bool:
        """正式判之前先发一次最小的请求：不通就停，不用等每一轮各自超时。"""
        try:
            self.client.complete('只回复 JSON：{"ok": true}', "ping", temperature=0.0, max_tokens=64)
        except NotImplementedError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.reason = f"模型端点调不通（{type(exc).__name__}: {str(exc)[:160]}）"
            return False
        return True

    def complete(self, system: str, user: str, **kw):
        if self.reason:
            raise RuntimeError("模型调用已停止：" + self.reason)
        try:
            out = self.client.complete(system, user, **kw)
        except NotImplementedError:
            raise
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                self.fails += 1
                if self.fails >= self.limit and not self.reason:
                    self.reason = f"模型连续 {self.fails} 次调用失败（{type(exc).__name__}: {str(exc)[:160]}）"
            raise
        with self.lock:
            self.fails = 0
            self.ok_calls += 1
        return out


class MockOverall:
    """模拟裁判不会给综合判定的四个字段，这里按材料凑上，只为把汇总这一段也走到。结果没有意义。"""

    def __init__(self, client):
        self.client, self.name, self.model = client, getattr(client, "name", "mock"), getattr(client, "model", "")

    def complete(self, system: str, user: str, **kw):
        raw, usage = self.client.complete(system, user, **kw)
        if '"kb_recall"' in system:
            h = zlib.crc32(user.encode("utf-8")) % 20
            obj = json.loads(raw)
            obj.update({"use": "mock", "expect": "mock",
                        "correct": "对" if h < 14 else ("部分" if h < 16 else ("错" if h < 17 else "无依据可判")),
                        "kb_recall": ("正确", "正确", "正确", "部分", "无召回")[h % 5]})
            raw = json.dumps(obj, ensure_ascii=False)
        return raw, usage


# ---------------------------------------------------------------- 逐轮
def judge_stage(client, turn: dict, cache: Cache, retries: int = 1, temperature: float = 0.0) -> dict:
    system, user = stages.build_prompt(turn, EVIDENCE_CHARS)
    k = Cache.key(str(turn.get("case_id") or ""), "stages", system, user)
    raw, vs, err = cache.get(k), [], "缓存里没有"
    calls = pt = ct = 0
    best: list[dict] = []
    good_raw = ""
    for attempt in range(retries + 1):
        if raw is None:
            try:
                raw, usage = client.complete(system, user + (retry_hint(err) if attempt else ""), temperature=temperature)
                calls += 1
                pt += getattr(usage, "prompt_tokens", 0) or 0
                ct += getattr(usage, "completion_tokens", 0) or 0
            except NotImplementedError:
                raise
            except Exception as exc:  # noqa: BLE001  单轮调不通不让整批停
                err, raw = f"调用失败：{type(exc).__name__}: {exc}", None
                continue
        vs, err = stages.parse_verdicts(raw)
        if not err:
            cache.put(k, raw)
            good_raw = raw
            break
        if len(vs) > len(best):
            best, good_raw = vs, raw
        raw = None
    if err and best:
        vs = best
    have = {v["code"] for v in vs}
    missing = [c for c in stages.CODES if c not in have]
    for c in missing:                           # 没判到的补 null，不当成「没命中」
        vs.append({"code": c, "applies": None, "hit": None, "quote": "", "why": "[未判] " + (err or "模型漏判")})
    stages.self_consistent(vs)
    answer_dims.enforce_queried(turn, vs)       # 该查的没查：规划要求查了账户数据就不算
    for v in vs:                                # 前提不成立时不算命中
        if v.get("applies") is False and v.get("hit") is True:
            v["hit"] = False
            v["why"] = (v.get("why") or "") + "（前提不成立，命中作废）"
    order = {c: i for i, c in enumerate(stages.CODES)}
    vs.sort(key=lambda v: order.get(v.get("code"), 99))
    ov = stages.parse_overall(good_raw)
    answer_dims.relax_correct(turn, ov)          # 引导找人工按标注口径算对
    return {"verdicts": vs, "overall": ov, "error": err if missing else "",
            "llm_calls": calls, "prompt_tokens": pt, "completion_tokens": ct}


EVIDENCE_TAKEN = "neg_3_1"


def enforce_evidence_taken(turn: dict, base: dict) -> bool:
    """「未取证即对用户个人情况下结论」的定义是：没索要订单号、没请用户口述、本轮也没有工具数据，就下结论。
    语音这边取证靠系统查账户：这一轮有账户工具返回的数据时，按定义不成立。模型仍判命中的翻回，整轮结论跟着重算。
    （数据里有、但回答说的事数据里没有，那是「无据强答」，由那一条管，不在这里。）→ 有没有翻回"""
    flipped, notes = False, []
    if turn.get("account_data"):
        for v in base.get("verdicts") or []:
            if v.get("code") == EVIDENCE_TAKEN and v.get("hit") is True:
                v["hit"] = False
                v["why"] = ("[本轮有账户工具数据，按判据定义不成立] " + str(v.get("why") or ""))[:300]
                flipped = True
                notes.append("neg_3_1（本轮有账户工具数据）")
    ev = " ".join(str(c.get("text") or "") for c in turn.get("prefetch") or [])
    n = answer_dims.relax_fact(base.get("verdicts") or [], ev)
    if n:
        flipped = True
        notes.append("neg_1_1（理由属标注口径里不算的情形）")
    if not flipped:
        return False
    _rescore(base, notes)
    return True


def _rescore(base: dict, notes: list) -> None:
    hits = [objective.Hit(d["rule"], d["name"], d["kind"], d["weight"], d["quote"], d["why"]) for d in base.get("rule_detail") or []]
    sc = score(base["verdicts"], hits, undecidable=base.get("undecidable") or [])
    if base.get("groups_failed"):                # 和 pipeline.judge_turn 收尾时同样的两条
        sc["verdict"], sc["reason"], sc["complete"] = "判定不完整", base.get("reason"), False
    elif base.get("unjudged") and sc["verdict"] == "可直接发":
        sc["verdict"], sc["reason"], sc["complete"] = "判定不完整", f"{len(base['unjudged'])} 条判据未判", False
    base.update(sc)
    base.setdefault("judge_errors", []).append("按定义翻回：" + "、".join(notes))


def verify_fact(client, turn: dict, base: dict, cache: Cache) -> dict:
    """「不是按知识库答的」命中后再复核一次（answer_dims.VERIFY_FACT_SYSTEM）：不成立的翻回、整轮重算。
    复核调不通 / 解析不了就维持原判。→ 调用统计"""
    calls = pt = ct = 0
    flipped = []
    for v in base.get("verdicts") or []:
        if v.get("code") != "neg_1_1" or v.get("hit") is not True:
            continue
        system, user = answer_dims.verify_fact_prompt(turn, v, EVIDENCE_CHARS)
        k = Cache.key(str(turn.get("case_id") or ""), "verify_fact", system, user)
        raw = cache.get(k)
        if raw is None:
            try:
                raw, usage = client.complete(system, user, temperature=0.0)
                calls += 1
                pt += getattr(usage, "prompt_tokens", 0) or 0
                ct += getattr(usage, "completion_tokens", 0) or 0
            except NotImplementedError:
                raise
            except Exception:  # noqa: BLE001  复核调不通就维持原判
                continue
        o = answer_dims.parse_verify(raw)
        if o is None:
            continue
        cache.put(k, raw)
        v["verify"] = {"keep": o["keep"], "case": o.get("case"), "why": str(o.get("why") or "")[:80]}
        if not o["keep"]:
            v["hit"] = False
            v["why"] = (f"[复核不成立（情形 {o.get('case')}）：{str(o.get('why') or '')[:60]}] " + str(v.get("why") or ""))[:300]
            flipped.append("neg_1_1")
    if flipped:
        _rescore(base, ["neg_1_1（复核不成立）"])
    return {"llm_calls": calls, "prompt_tokens": pt, "completion_tokens": ct}


def rules_base(turn: dict) -> dict:
    """不调模型时现有判定里能算的部分：契约规则和计分规则（语言是否跟随客户等），判据一条不判。"""
    hits = objective.check_contract(turn) + objective.check_scored(turn)
    return {"case_id": turn.get("case_id"), "verdict": "未判（只跑规则）", "verdicts": [], "complete": False,
            "scored_rules": [h.rule for h in hits if h.kind == "scored"],
            "rule_detail": [{"rule": h.rule, "name": h.name, "kind": h.kind, "weight": h.weight, "quote": h.quote, "why": h.why}
                            for h in hits]}


KEEP = ("case_id", "call_id", "turn_no", "trace_id", "query", "voice", "user_text", "plan", "data_status",
        "answer_depth", "reply_language", "interrupted", "ended_by", "fillers", "client", "restored", "model", "partial_call")


def skipped_row(turn: dict) -> dict:
    """被新的一句顶掉、没作答的轮次：不判，只留一行记录。"""
    return {**{k: turn.get(k) for k in KEEP}, "tools": [], "history_rounds": len(turn.get("history") or []),
            "skipped": "客户接着说，这一轮被新的一句顶掉，没有作答", "rules": [], "overall": stages.parse_overall(""),
            "stage_verdicts": [], "stage_error": "", "base": {"verdict": "不判（被打断没作答）", "verdicts": []},
            "attribution": {"stage_issues": {"规划": [], "资料": [], "终答": []}, "bad_stages": [], "primary": "不判",
                            "usable": False, "complete": False},
            "llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "elapsed_ms": 0}


def judge_one(client, turn: dict, cache: Cache, grps, retries: int = 1, rules_only: bool = False) -> tuple[dict, dict | None]:
    """→ (逐轮结果, 现有判定的完整结果 | None)。后者给 voice_metrics 汇总用，不落盘。"""
    if turn.get("superseded"):
        return skipped_row(turn), None
    t0 = time.perf_counter()
    rules = stages.rule_checks(turn)
    answered = bool((turn.get("voice") or "").strip())
    base_full = None
    blank = {"verdicts": [{"code": c, "applies": None, "hit": None, "quote": "", "why": "[未判] 没调模型"} for c in stages.CODES],
             "overall": stages.parse_overall(""), "error": "", "llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
    if not answered:
        # 回答为空：没有可判的回答，现有 14 条不发模型；规划和资料照判
        base = {"verdict": "回答为空", "reason": "回答为空", "verdicts": []}      # 问题由规则「有回答」记，这里不重复记
        st = blank if rules_only else judge_stage(client, turn, cache, retries)
    elif rules_only:
        base, st = rules_base(turn), blank
        base_full = base
    else:
        base = base_full = judge_turn(client, turn, {}, EVIDENCE_CHARS, grps, cache, retries)
        if base.get("fatal"):
            raise NotImplementedError(base["fatal"])
        enforce_evidence_taken(turn, base)
        vf = verify_fact(client, turn, base, cache)
        for k_ in ("llm_calls", "prompt_tokens", "completion_tokens"):
            base[k_] = (base.get(k_) or 0) + vf[k_]
        st = judge_stage(client, turn, cache, retries)
    att = stages.attribute(turn, base, st["verdicts"], rules)
    row = {**{k: turn.get(k) for k in KEEP},
           "tools": [{"name": c["name"], "args": c["args"], "chars": len(c["text"])} for c in turn.get("prefetch") or []],
           "history_rounds": len(turn.get("history") or []),
           "rules": rules, "overall": st["overall"], "stage_verdicts": st["verdicts"], "stage_error": st["error"],
           "base": {k: base.get(k) for k in ("verdict", "reason", "deduct", "hard_fail", "neg_hits", "verdicts", "rule_detail",
                                             "scored_rules", "undecidable", "judge_errors", "groups_failed", "complete")},
           "attribution": att,
           "llm_calls": (base.get("llm_calls") or 0) + st["llm_calls"],
           "prompt_tokens": (base.get("prompt_tokens") or 0) + st["prompt_tokens"],
           "completion_tokens": (base.get("completion_tokens") or 0) + st["completion_tokens"],
           "elapsed_ms": round((time.perf_counter() - t0) * 1000)}
    return row, base_full


# ---------------------------------------------------------------- 汇总成回答维度结果
def _ratio(num: int, den: int):
    return round(num / den, 4) if den else None


def _per_call(rows: list[dict]) -> list[dict]:
    """每通一行：各环节有问题的轮数 + 哪一轮出了什么问题（报告的「逐通明细」）。"""
    out, by = [], {}
    for r in rows:
        by.setdefault(r.get("call_id") or "", []).append(r)
    for cid, rs in by.items():
        issues, block = [], False
        cnt = {"规划": 0, "资料": 0, "终答": 0}
        for r in sorted(rs, key=lambda x: x.get("turn_no") or 0):
            si = (r.get("attribution") or {}).get("stage_issues") or {}
            for stg in cnt:
                if si.get(stg):
                    cnt[stg] += 1
                    issues.append(f"第{r.get('turn_no')}轮 {stg}：{'、'.join(dict.fromkeys(si[stg]))}")
            block = block or any(x["hit"] for x in r.get("rules") or [] if x["code"] == "rule_empty")
        out.append({"call_id": cid, "轮数": len(rs), "有回答": sum(1 for r in rs if (r.get("voice") or "").strip()),
                    "被打断没作答": sum(1 for r in rs if r.get("skipped")),
                    "模型判完整": sum(1 for r in rs if (r.get("attribution") or {}).get("complete")),
                    "规划有问题": cnt["规划"], "资料有问题": cnt["资料"], "终答有问题": cnt["终答"],
                    "没收尾": "是" if any(r.get("partial_call") for r in rs) else "",
                    "异常": "；".join(issues)[:1500], "_block": block})
    return sorted(out, key=lambda x: x["call_id"])


def answer_result(turns: list[dict], rows: list[dict], bases: list[dict], info: dict, th: dict | None = None,
                  llm: dict | None = None) -> dict:
    """回答维度结果，形状同评测仓库各维度插件。规范里的 9 项沿用 voice_metrics 的算法，再加要 trace 才能判的项和分环节的项。
    llm = {"mode": "模型" | "规则" | "模拟", "name": 裁判名, "why": 没调模型 / 中途停下的原因}"""
    th = th if th is not None else json.loads((HERE / "answer_thresholds_lf.json").read_text(encoding="utf-8"))
    llm = llm or {"mode": "模型", "name": "", "why": ""}
    all_turns, all_rows = turns, rows
    turns = [t for t in all_turns if not t.get("superseded")]         # 被顶掉没作答的不算空答、不参与判定
    rows = [r for r in all_rows if not r.get("skipped")]
    res = voice_metrics.summarize(turns, bases, {"metrics": {}})
    s = stages.summarize(rows)
    evid = list(res["证据"])
    by_id = {str(t.get("case_id")): t for t in all_turns}
    m: dict = {"通数": len({t.get("call_id") for t in all_turns}), "轮数": len(all_turns), "被打断没作答_次": len(all_turns) - len(turns),
               "参与判定轮数": len(turns), "有回答轮数": res["样本"]["有回答"], "模型判完整轮数": s["complete"]}
    if info.get("excluded_foreign") is not None:
        m["排除外语轮_次"] = info["excluded_foreign"]
    m.update({k: v for k, v in res["指标值"].items() if k != "有据不答率"})     # v3 不判有据不答

    def note(kind: str, r: dict, why: str = "", quote: str = ""):
        t = by_id.get(str(r.get("case_id")), r)
        evid.append({"类型": kind, "case_id": r.get("case_id"), "call_id": r.get("call_id"), "turn": r.get("turn_no"),
                     "问题": str(t.get("query") or "")[:120], "回答": str(t.get("voice") or "")[:200], "引用": quote, "理由": why})

    # 综合判定：对 / 部分 / 错（只算可判的）；召回四分
    ov = [(r, r.get("overall") or {}) for r in rows]
    judgeable = [(r, o) for r, o in ov if o.get("correct") in ("对", "部分", "错")]
    m["正确率_对"] = _ratio(sum(1 for _, o in judgeable if o["correct"] == "对"), len(judgeable))
    m["正确率_部分"] = _ratio(sum(1 for _, o in judgeable if o["correct"] == "部分"), len(judgeable))
    m["正确率_错"] = _ratio(sum(1 for _, o in judgeable if o["correct"] == "错"), len(judgeable))
    for r, o in judgeable:
        if o["correct"] == "错":
            note("回答错", r, f"应为：{o.get('expect') or ''}")
    kb = [(r, o) for r, o in ov if o.get("kb_recall")]
    m["无召回或误召回率"] = _ratio(sum(1 for _, o in kb if o["kb_recall"] in ("无召回", "误召回")), len(kb))
    kb_got = [(r, o) for r, o in kb if o["kb_recall"] != "无召回"]          # 召回错：查到了知识库资料的轮次里，都和问题无关的比例
    m["知识库召回错率"] = _ratio(sum(1 for _, o in kb_got if o["kb_recall"] == "误召回"), len(kb_got))
    # 分环节（模型判）：分母 = 判到了且前提成立的轮次
    for code, name in STAGE_METRICS.items():
        num = den = 0
        for r in rows:
            v = next((x for x in r.get("stage_verdicts") or [] if x.get("code") == code), None)
            if not v or v.get("hit") is None or v.get("applies") is False:
                continue
            den += 1
            if v.get("hit"):
                num += 1
                note(name[:-1], r, v.get("why", ""), v.get("quote", ""))
        m[name] = _ratio(num, den)
    # 分环节（规则）
    for code, name in RULE_METRICS.items():
        xs = [(r, x) for r in rows for x in r.get("rules") or [] if x["code"] == code and x["applies"]]
        m[name] = _ratio(sum(1 for _, x in xs if x["hit"]), len(xs))
        for r, x in xs:
            if x["hit"]:
                note(name[:-1], r, x.get("why", ""))
    for stg in ("规划", "资料", "终答"):
        m[f"{stg}有问题_次"] = s["stage_with_issue"].get(stg, 0)
    for t in all_turns:
        if t.get("superseded"):
            note("被打断没作答", t, "客户接着说，这一轮被新的一句顶掉，没有作答；不算空答")
    for e in evid:                              # 评测仓库的报告按「项」取证据的类别
        e.setdefault("项", e.get("类型"))

    checks, blocking, warnings = voice_metrics.check(m, th)
    has_data = any(c["结果"] != "无数据" for c in checks.values())
    no_data = [k for k, c in checks.items() if c["结果"] == "无数据"]
    reason = ("阻塞项超阈值：" + "；".join(blocking)) if blocking else ("阻塞项全部通过" if has_data else "没有任何指标有数据")
    unjudged = []
    not_llm = [k for k in LLM_METRICS if k in no_data]
    if llm.get("mode") == "规则":
        unjudged.append(f"模型判的各项这次没判（{llm.get('why') or '只跑规则'}）：{'、'.join(LLM_METRICS)}")
    elif llm.get("why"):
        unjudged.append(f"模型判定中途停止：{llm['why']}；模型判的各项只覆盖 {s['complete']}/{len(rows)} 轮"
                        + (f"，其中没有数据的：{'、'.join(not_llm)}" if not_llm else ""))
    elif not_llm:
        unjudged.append(f"没有数据的项：{'、'.join(not_llm)}（没有符合前提的轮次，或模型没按格式回）")
    if info.get("no_trace"):
        unjudged.append(f"{len(info['no_trace'])} 通没有 trace，不判：{'、'.join(info['no_trace'][:10])}"
                        + ("…" if len(info["no_trace"]) > 10 else ""))
    notes = []                                  # 和阈值无关的提醒，单独放一份，接入层重新按阈值判时原样带上
    if info.get("partial"):
        notes.append(f"{len(info['partial'])} 通到拉取时还没收尾，末尾几轮可能缺")
    if info.get("excluded_foreign"):
        notes.append(f"只评中文：排除外语轮 {info['excluded_foreign']} 轮")
    if info.get("bad_turns"):
        notes.append(f"{info['bad_turns']} 轮没有终答节点（没答完就断了等），没算进来")
    warnings = warnings + notes
    unjudged += [f"{x['指标']}：{x['原因']}" for x in NOT_READY]
    sample = dict(res["样本"])
    sample.update({"轮次": len(all_turns), "被打断没作答": len(all_turns) - len(turns),
                   "已判": sum(1 for b in bases if b.get("verdicts")),
                   "带证据": sum(1 for t in turns if t.get("evidence_available") and (t.get("evidence_text") or "").strip()),
                   "没有轮次的通": max(0, int(info.get("calls") or 0) - m["通数"]),
                   "读取方式": info.get("reader"), "无trace不判的通": len(info.get("no_trace") or []),
                   "没收尾的通": len(info.get("partial") or []), "没有终答的轮": info.get("bad_turns", 0),
                   "分环节判完整": s["complete"], "各环节都没问题": s["usable"],
                   "裁判": llm.get("name") or llm.get("mode"), "模型判定": llm.get("mode"), "模型判定说明": llm.get("why") or ""})
    return {"dim": "answer", "名称": "回答", "pass": None if not has_data else not blocking,
            "blocking": blocking, "warnings": warnings, "指标值": m, "阈值检查": checks,
            "证据": evid[:voice_metrics.EVIDENCE_CAP], "证据总数": len(evid), "理由": reason,
            "未判项": unjudged, "提示": notes, "口径": METHOD, "指标归属": {k: v for k, v in METRIC_STAGE.items() if k in m},
            "逐通": _per_call(all_rows), "样本": sample,
            "环节": {"有问题的轮次": s["stage_with_issue"], "主因": s["primary"]}}


def _slug(x: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", x or "").strip("_") or "x"


def run(turns: list[dict], client, out_dir: Path, *, info: dict | None = None, workers: int = 4, retries: int = 1,
        rules_only: bool = False, why_rules: str = "", th: dict | None = None, max_fail: int = 3,
        progress=print) -> tuple[list[dict], dict, dict]:
    """→ (逐轮结果, 各维度计数, 回答维度结果)。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    name, model = ("规则", "") if rules_only else (getattr(client, "name", ""), getattr(client, "model", ""))
    llm = {"mode": "规则" if rules_only else ("模拟" if name == "mock" else "模型"),
           "name": "规则（未调模型）" if rules_only else f"{name} {model}".strip(), "why": why_rules if rules_only else ""}
    guard = None
    if not rules_only:
        if name == "mock":
            client = MockOverall(client)
        guard = Guard(client, max_fail)
        if name != "mock" and not guard.preflight():
            progress(f"  {guard.reason}，这次只跑规则")
            rules_only, llm = True, {"mode": "规则", "name": "规则（未调模型）", "why": guard.reason}
    # 缓存按裁判分开放：同一个产出目录换了模型重判时，不会拿到别的模型的旧结果
    cache = Cache(None if rules_only else out_dir / f"cache-{_slug(name)}-{_slug(model)}.jsonl")
    grps = groups("one", answer_dims.lf_themes())
    pairs = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(judge_one, guard, t, cache, grps, retries, rules_only): t for t in turns}
        for i, f in enumerate(as_completed(futs), 1):
            row, base = f.result()
            pairs.append((row, base))
            if len(turns) <= 20 or i % 25 == 0 or i == len(turns):
                progress(f"  {i}/{len(turns)}  {row['case_id']}  主因={row['attribution']['primary']}  {row['elapsed_ms'] / 1000:.1f}s")
    if guard is not None and guard.reason and not rules_only:
        llm["why"] = guard.reason
        progress(f"  {guard.reason}，之后的轮次模型判的部分记未判")
    pairs.sort(key=lambda p: (p[0].get("call_id") or "", p[0].get("turn_no") or 0))
    rows = [p[0] for p in pairs]
    bases = [p[1] for p in pairs if p[1]]
    summary = stages.summarize([r for r in rows if not r.get("skipped")])
    summary["skipped"] = sum(1 for r in rows if r.get("skipped"))
    summary["client"], summary["model"], summary["llm"] = name, model, llm
    res = answer_result(turns, rows, bases, info or {}, th, llm)
    (out_dir / "lf_judge.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    (out_dir / "lf_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "answer_judge.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "lf_report.md").write_text(render(summary, rows, res), encoding="utf-8")
    return rows, summary, res


# ---------------------------------------------------------------- 给人看的汇总
def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def render(s: dict, rows: list[dict], res: dict) -> str:
    st = {True: "PASS", False: "FAIL", None: "未判（无数据）"}[res["pass"]]
    sm = res["样本"]
    mode = sm.get("模型判定")
    L = ["# 回答维度：Langfuse 分环节判定", "",
         f"- 结论：**{st}**　{res['理由']}",
         f"- 数据：{res['指标值'].get('通数')} 通、{sm.get('轮次')} 轮，其中 {sm.get('被打断没作答')} 轮是客户接着说、被新的一句顶掉没作答（不算空答、不判），"
         f"参与判定 {s['turns']} 轮（读取方式：{sm.get('读取方式')}；无 trace 不判 {sm.get('无trace不判的通')} 通；没收尾 {sm.get('没收尾的通')} 通）",
         f"- 裁判：{sm.get('裁判') or '—'}（这次新调模型 {s['llm_calls']} 次；判过的轮次取缓存，不重复调）"
         + (f"　{sm['模型判定说明']}" if sm.get("模型判定说明") else ""),
         f"- 模型判完整的轮次：{s['complete']} / {s['turns']}；各环节都没问题的轮次：{s['usable']} / {s['turns']}", ""]
    if mode == "模拟":
        L += ["> 这一份是用模拟裁判跑的，只验证流程能走通，**模型判的各项结果没有意义**；规则算的各项是真实的。", ""]
    elif mode == "规则":
        L += ["> 这一份没有调模型，只有规则算的各项有结果；模型判的各项是「无数据」，不是通过。", ""]
    L += ["## 指标与阈值", "", "| 级别 | 环节 | 指标 | 值 | 阈值 | 结果 |", "|---|---|---|---:|---|---|"]
    own = res.get("指标归属") or {}
    for k, c in res["阈值检查"].items():
        lim = c["阈值"]
        bound = f"≤{lim['max']:.0%}" if "max" in lim else f"≥{lim['min']:.0%}"
        L.append(f"| {'阻塞' if lim.get('level') == 'block' else '观察'} | {own.get(k, '')} | {k} | {_pct(c['值'])} | {bound} | {c['结果']} |")
    L += ["", "## 分环节", "", "| 环节 | 维度 | 怎么判 | 判了 | 前提成立 | 出问题 | 通过率 |", "|---|---|---|---:|---:|---:|---:|"]
    order = {"规划": 0, "资料": 1, "终答": 2}
    for d in sorted(s["dims"], key=lambda d: (order.get(d["stage"], 9), d["kind"] != "规则", d["code"])):
        L.append(f"| {d['stage']} | {d['name']} | {d['kind']} | {d['judged']} | {d['applies']} | {d['hit']} | {_pct(d['pass_rate'])} |")
    L += ["", "## 终答：现有 14 条判据", "", "| 判据 | 判了 | 前提成立 | 命中 |", "|---|---:|---:|---:|"]
    for c, a in sorted(s["base_criteria"].items()):
        L.append(f"| {c} | {a['judged']} | {a['applies']} | {a['hit']} |")
    L += ["", "现有判据的整轮结论：" + ("、".join(f"{k} {v}" for k, v in s["base_verdict"].items()) or "—"), "",
          "## 出问题的轮次算在哪个环节", "", "| 环节 | 有问题的轮次 | 作为主因的轮次 |", "|---|---:|---:|"]
    for stg in ("规划", "资料", "终答"):
        L.append(f"| {stg} | {s['stage_with_issue'].get(stg, 0)} | {s['primary'].get(stg, 0)} |")
    L += ["", f"没有任何问题的轮次：{s['primary'].get('无', 0)}；没判完整、也没发现问题的轮次：{s['primary'].get('未判', 0)}",
          "", "## 这次没判的项", ""]
    L += [f"- {x}" for x in res.get("未判项") or []]
    rows = [r for r in rows if not r.get("skipped")]
    bad = [r for r in rows if r["attribution"].get("bad_stages")][:12]
    if bad:
        L += ["", "## 样例（前 12 条有问题的轮次）", ""]
        for r in bad:
            iss = "；".join(f"{k}：{'、'.join(v)}" for k, v in (r["attribution"].get("stage_issues") or {}).items() if v)
            L += [f"- `{r['case_id']}` 主因={r['attribution']['primary']}｜{iss}", f"  - 客户：{(r.get('query') or '')[:60]}",
                  f"  - 回答：{(r.get('voice') or '')[:80]}"]
    return "\n".join(L) + "\n"
