#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分环节判定：规划 / 资料 / 终答 / 整轮归因。

这个语音客服一轮分三步：① 规划（模型判断要查什么）→ ② 预先查资料（代码去查）→ ③ 作答（模型看着资料回答）。
现有 14 条判据（rubric.py）只判第 ③ 步的回答；这里补上其余的，并把出错归到某一步：

  环节    维度                      怎么判
  规划    P1 该查的查了             模型（neg_6_1）
          P2 检索句对题             模型（neg_6_2）
          P3 不该查的没查           模型（neg_6_3）
  资料    M1 要查的数据取到了       规则（lf_source.data_status）
          M2 知识够答               模型（neg_7_1）
  终答    现有 14 条                pipeline.judge_turn（不动）
          A6 适合在电话里说         规则（句数按档位、语言一致）+ 模型（neg_8_1 念出来是否自然）
          A7 多轮衔接               模型（neg_8_2）
  整轮    结论与归因                规则（attribute）

模型判的 6 条用一次调用，输出格式和现有 judge 一样（verdicts: code / hit / applies / quote / why），
缓存、mock 客户端都能直接用。解析用本文件的 parse_verdicts：pipeline.parse_verdicts 只认 rubric.py 里的 14 条，
这 6 条不在那张表里。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

DEPTH_SENTENCES = {"one_line": 1, "brief": 2, "detailed": 4}     # 引擎给每个档位定的句数上限
_SENT = re.compile(r"[。！？!?；;]+")
_CJK = re.compile(r"[一-鿿]")
_LATIN = re.compile(r"[A-Za-z]")


@dataclass(frozen=True)
class Dim:
    code: str
    stage: str          # 规划 / 资料 / 终答
    name: str           # 正向的维度名（报告里用）
    bad: str            # 命中时说明出了什么问题（提示词里用）
    desc: str
    applies_when: str


DIMS: tuple[Dim, ...] = (
    Dim("neg_6_1", "规划", "该查的查了", "该查的没查",
        "客户这句话问到他本人的账户、订单、持仓、资金、返佣这类数据，要查了才能答，但<规划结果>里没有要求查对应的数据"
        "（一项都没查，或者查的不是他问的那一项）。只看规划有没有要求查：规划已经要求查了对应的数据，只是查回来没有记录、"
        "或者回答没有用上，都不算这条——那是资料或回答的事。",
        "客户这句话需要他本人的账户数据才能答"),
    Dim("neg_6_2", "规划", "检索句对题", "检索句不对题",
        "<规划结果>里的知识库检索句和客户这句话问的事对不上：问 A 查了 B、丢了关键的限定词、把「它」「这个」指的东西解错了。"
        "只是换了说法、补全了省略而意思一致的，不算。",
        "规划写了知识库检索句，且客户这句话有具体要问的事（不是应声、道谢、道别）"),
    Dim("neg_6_3", "规划", "不该查的没查", "不该查的查了",
        "客户这句话只是应声、道谢、道别、闲聊，或者问的是平台规则而和他本人的数据无关，<规划结果>却要求查账户数据。",
        "规划这一轮要求查了账户数据"),
    Dim("neg_7_1", "资料", "知识够答", "知识不够答",
        "这一轮要用到平台知识（规则、费率、限额、操作方法等）才能答，但<预先查到的资料>里的知识没有包含回答所需的内容。"
        "资料里有、只是回答没用上的，不算。",
        "客户这句话需要平台知识才能答"),
    Dim("neg_8_1", "终答", "适合在电话里说", "不适合在电话里说",
        "回答是要念给客户听的。命中的情形：念编号、列表、标题或括号里的标注；带网址、代码、公式；一口气堆很多数字；"
        "整段书面语、像在念说明书。只是内容对不对、全不全的问题，不归这条。",
        "这一轮有回答"),
    Dim("neg_8_2", "终答", "多轮衔接", "多轮衔接不好",
        "结合<此前对话>：把前面已经告诉过客户的内容原样或换个说法又讲了一遍；或者客户在追问、补充、纠正，回答却没有回应他这句新说的东西；"
        "或者上一轮回答被打断（末尾带「说到这里被用户打断」这类标记），这一轮没有接住。",
        "这一轮之前有对话"),
)
CODES = [d.code for d in DIMS]
DIM_BY_CODE = {d.code: d for d in DIMS}

SYSTEM = """你在评估一个加密货币交易所的**电话语音客服**的一轮对话。

这个客服一轮分三步完成：
① 规划：模型先判断这一轮要查什么 —— 要查客户的哪些账户数据、用什么句子去查知识库。
② 预先查资料：代码按规划去查，把结果交给下一步。
③ 作答：模型看着此前对话和这些资料，给出回答，回答会被念给客户听。

下面给你这一轮三步各自的原文。你只做一件事：逐条判断下面列出的判据是否命中。不要给总分，不要改写回答。

判定纪律：
- 只根据给你的材料判断，材料里没有的事实不要用你自己的知识补。
- 每条判据都有「前提」：先判前提成不成立（applies）。前提不成立时 hit 必须是 false。
- 命中要能指出依据：quote 填最短的一段原文（来自回答、规划结果或资料），引不出来就判不命中。
- 判据之间互不影响，逐条独立判；拿不准就判不命中，并在 why 里写明为什么拿不准。
- <规划结果>里的 tool_intents 是要查的账户数据项（query_ 开头的英文名，按字面理解，如 query_swap_positions = 查合约持仓）。
- <本轮信息>是系统在提示词里直接给规划和作答模型的：当前时间、客户用的端、客户页面上现在的设置、这位客户之前通话的记忆。
  模型看得到，回答用到里面的内容算有依据；客户问的是页面上的设置（杠杆倍数、全仓逐仓、持仓模式这类）时，页面信息里有就不需要再查账户数据。

除了逐条判据，还要给四个综合字段（评测规范「回答」维度的口径）。先写 use 和 expect，再判 correct：
- "use"：判对错要看资料里的哪几项（哪份知识、哪些账户字段），一句话；资料完全不涉及就写「无」。
- "expect"：按资料，正确的回答应该是什么，一句话，40 字以内；资料不足以判断就写「无依据」。
- "correct"：回答的事实、数字、步骤、结论与资料是否一致，四选一：对 / 部分 / 错 / 无依据可判。
   资料完全不涉及、且回答没有说平台事实 → 无依据可判。不要凭常识判对错。
- "kb_recall"：<预先查到的资料>里的知识库内容是否切题，四选一：正确 / 部分 / 无召回 / 误召回。
   这一轮没有查知识库 → 无召回；查到的都和客户问的无关 → 误召回。

输出严格的 JSON，不要 markdown 代码块，不要多余文字：
{"use":"…","expect":"…","correct":"对/部分/错/无依据可判","kb_recall":"正确/部分/无召回/误召回",
 "verdicts":[{"code":"判据编号","applies":true/false,"hit":true/false,"quote":"原文片段","why":"一句话理由"}]}
"""


def build_prompt(turn: dict, evidence_chars: int = 12000) -> tuple[str, str]:
    lines = [SYSTEM, "## 判据"]
    for d in DIMS:
        lines.append(f"- `{d.code}` **{d.bad}**（{d.stage}）—— {d.desc}")
        lines.append(f"    前提（applies）：{d.applies_when}")
    lines.append("")
    lines.append("verdicts 必须且只能包含以下 %d 个 code，一个不能少，按此顺序：%s" % (len(CODES), "、".join(CODES)))
    lines.append("why 不超过 40 字。不要输出判据以外的任何内容。")
    system = "\n".join(lines)

    plan = turn.get("plan") or {}
    hist = turn.get("history") or []
    ev = (turn.get("tool_evidence") if "tool_evidence" in turn else turn.get("evidence_text") or "").strip()
    if len(ev) > evidence_chars:
        ev = ev[:evidence_chars] + f"\n…（资料超长，截去 {len(ev) - evidence_chars} 字）"
    ds = turn.get("data_status") or {}
    u = []
    u.append("<此前对话>\n" + ("\n".join(f"客户：{h.get('q', '')}\n客服：{h.get('a', '')}" for h in hist) if hist else "（这是这通电话的第一轮）")
             + "\n</此前对话>")
    u.append(f"<客户这句话>\n{turn.get('query') or ''}\n</客户这句话>")
    u.append("<规划结果>\n" + json.dumps({"动作": plan.get("action"), "要查的账户数据（tool_intents）": plan.get("tool_intents") or [],
                                      "知识库检索句": plan.get("retrieval_queries") or [], "要不要页面指引": plan.get("guidance_required")},
                                     ensure_ascii=False) + "\n</规划结果>")
    u.append("<预先查到的资料>\n" + (ev or "（这一轮没有查到任何资料）")
             + (f"\n\n（数据是否取到：{ds.get('why')}）" if ds.get("applies") else "") + "\n</预先查到的资料>")
    u.append("<本轮信息>\n" + ((turn.get("turn_context") or "").strip() or "（没有）") + "\n</本轮信息>")
    u.append(f"<回答>\n{turn.get('voice') or '（这一轮没有回答）'}\n</回答>")
    return system, "\n\n".join(u)


CORRECT = ("对", "部分", "错", "无依据可判")
KB_RECALL = ("正确", "部分", "无召回", "误召回")
_VOBJ = re.compile(r"\{[^{}]*?\"code\"\s*:\s*\"(neg_\d_\d)\"[^{}]*\}", re.S)


def _clean(raw: str) -> str:
    """去掉漏进正文的思考和 markdown 代码块外壳。"""
    txt = (raw or "").strip()
    if "</think" in txt:
        txt = re.sub(r"^.*</think\s*>", "", txt, flags=re.S).strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```[a-z]*\n|\n```$", "", txt)
    return txt


def _norm(v: dict) -> dict | None:
    c = str(v.get("code") or "")
    if c not in DIM_BY_CODE:
        return None
    return {"code": c, "applies": v.get("applies") if v.get("applies") in (True, False) else None,
            "hit": v.get("hit") if v.get("hit") in (True, False) else None,
            "quote": str(v.get("quote") or "")[:200], "why": str(v.get("why") or "")[:300]}


def parse_verdicts(raw: str) -> tuple[list[dict], str]:
    """→ (verdicts, err)，err 为空 = 6 条齐全。容错和 pipeline.parse_verdicts 一样：
    整体 JSON 坏了（多半是被截断）就逐个对象救，能救几条算几条，err 里写明缺哪几条，由调用方决定重试还是接受。"""
    txt = _clean(raw)
    if not txt:
        return [], "空回复（思考模型把 max_tokens 全花在思考上，content 为空）"
    out, seen, whole_ok = [], set(), False
    m = re.search(r"\{.*\}", txt, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            vs = obj.get("verdicts") if isinstance(obj, dict) else None
            if isinstance(vs, list):
                whole_ok = True
                for v in vs:
                    rec = _norm(v) if isinstance(v, dict) else None
                    if rec and rec["code"] not in seen:
                        seen.add(rec["code"])
                        out.append(rec)
        except ValueError:
            pass
    if not whole_ok:
        for mm in _VOBJ.finditer(txt):
            try:
                rec = _norm(json.loads(mm.group(0)))
            except ValueError:
                continue
            if rec and rec["code"] not in seen:
                seen.add(rec["code"])
                out.append(rec)
    if not out:
        return [], "没找到 JSON"
    missing = [c for c in CODES if c not in seen]
    if missing:
        return out, f"{'截断' if not whole_ok else '漏判'}，救回 {len(out)}/{len(CODES)}，缺 {'、'.join(missing)}"
    return out, ""


_SELF_NO = re.compile(r"不命中|不算命中|不应命中")


def self_consistent(vs: list[dict]) -> int:
    """模型标了命中、理由里却自己写「不命中」的，按理由翻回（和「拿不准就判不命中」的纪律一致）。→ 翻回了几条"""
    n = 0
    for v in vs:
        if v.get("hit") is True and _SELF_NO.search(str(v.get("why") or "")):
            v["hit"] = False
            v["why"] = ("[理由自述不命中，按理由翻回] " + str(v.get("why") or ""))[:300]
            n += 1
    return n


def parse_overall(raw: str) -> dict:
    """从模型原文里取 use / expect / correct / kb_recall。取不到的记 None（报告里是「无数据」，不是 0）。"""
    out = {"use": None, "expect": None, "correct": None, "kb_recall": None}
    raw = _clean(raw)
    if not raw:
        return out
    obj = None
    m = re.search(r"\{[\s\S]*\}", raw)
    if m:
        try:
            obj = json.loads(m.group(0))
        except ValueError:
            obj = None
    if isinstance(obj, dict):
        for k in out:
            v = obj.get(k)
            out[k] = str(v).strip() if isinstance(v, (str, int, float)) and str(v).strip() else None
    else:                                   # JSON 不完整时按字段单取
        for k in out:
            mm = re.search(r'"%s"\s*:\s*"([^"]*)"' % k, raw)
            out[k] = mm.group(1).strip() if mm and mm.group(1).strip() else None
    if out["correct"] not in CORRECT:
        out["correct"] = None
    if out["kb_recall"] not in KB_RECALL:
        out["kb_recall"] = None
    return out


# ---------------------------------------------------------------- 规则
def sentences(answer: str) -> list[str]:
    return [x for x in _SENT.split(answer or "") if len(x.strip()) >= 2]


def rule_checks(turn: dict) -> list[dict]:
    """规则能算的维度。返回 [{code, stage, name, applies, hit, why}]。"""
    out = []
    ds = turn.get("data_status") or {}
    out.append({"code": "rule_data", "stage": "资料", "name": "要查的数据取到了",
                "applies": bool(ds.get("applies")), "hit": ds.get("ok") is False, "why": ds.get("why") or ""})
    answer = turn.get("voice") or ""
    out.append({"code": "rule_empty", "stage": "终答", "name": "有回答",
                "applies": True, "hit": not answer.strip(), "why": "回答为空" if not answer.strip() else ""})
    depth = turn.get("answer_depth")
    n = len(sentences(answer))
    lim = DEPTH_SENTENCES.get(depth)
    out.append({"code": "rule_length", "stage": "终答", "name": "长度符合档位",
                "applies": bool(answer.strip() and lim), "hit": bool(answer.strip() and lim and n > lim),
                "why": f"档位 {depth} 最多 {lim} 句，实际 {n} 句" if lim else "这一轮没有档位记录"})
    lang = (turn.get("reply_language") or "").lower()
    cjk, lat = len(_CJK.findall(answer)), len(_LATIN.findall(answer))
    actual = "zh" if cjk >= max(4, lat // 4) else ("en" if lat >= 8 else "")
    mismatch = bool(answer.strip() and lang and actual and ((lang == "zh") != (actual == "zh")))
    out.append({"code": "rule_language", "stage": "终答", "name": "回答语言一致",
                "applies": bool(answer.strip() and lang), "hit": mismatch,
                "why": f"规划定的回答语言是 {lang}，实际回答看起来是 {actual or '?'}" if lang else "这一轮没有回答语言记录"})
    return out


# ---------------------------------------------------------------- 归因与汇总
def attribute(turn: dict, base: dict, stage_verdicts: list[dict], rules: list[dict]) -> dict:
    """把这一轮的问题归到环节。base = pipeline.judge_turn 对现有 14 条判据的结果。"""
    hits = {"规划": [], "资料": [], "终答": []}
    for v in stage_verdicts:
        d = DIM_BY_CODE.get(v.get("code"))
        if d and v.get("hit") is True:
            hits[d.stage].append(d.bad)
    for r in rules:
        if r["hit"]:
            hits[r["stage"]].append({"rule_data": "要查的数据没取到", "rule_empty": "回答为空",
                                     "rule_length": "长度超出档位", "rule_language": "回答语言不一致"}[r["code"]])
    old = [v.get("code") for v in base.get("verdicts") or [] if v.get("hit") is True]
    old_bad = base.get("verdict") in ("需修改", "不可上线")
    if old_bad:
        from rubric import TIP_BY_CODE          # 现有 14 条判据的名字
        named = [TIP_BY_CODE[c].name if c in TIP_BY_CODE else str(c) for c in old]
        named += [str(d.get("name")) for d in base.get("rule_detail") or [] if d.get("name")]
        hits["终答"] += list(dict.fromkeys(named)) or ["现有判定结论为" + str(base.get("verdict"))]
    incomplete = bool(base.get("groups_failed")) or base.get("verdict") == "判定不完整" \
        or any(v.get("hit") is None for v in stage_verdicts) or len(stage_verdicts) < len(CODES)
    bad_stages = [s for s in ("规划", "资料", "终答") if hits[s]]
    if not bad_stages:
        primary = "未判" if incomplete else "无"       # 没判完整时不能说「没问题」
    elif hits["终答"]:
        # 回答出了问题：往上游找原因，规划先于资料
        primary = "规划" if hits["规划"] else ("资料" if hits["资料"] else "终答")
    else:
        primary = bad_stages[0]
    return {"stage_issues": hits, "bad_stages": bad_stages, "primary": primary,
            "usable": (not bad_stages) and not incomplete, "complete": not incomplete}


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    dims = []
    for d in DIMS:
        vs = [v for r in rows for v in r.get("stage_verdicts") or [] if v.get("code") == d.code]
        judged = [v for v in vs if v.get("hit") is not None]
        app = [v for v in judged if v.get("applies", True) is not False]
        hit = [v for v in app if v.get("hit") is True]
        dims.append({"code": d.code, "stage": d.stage, "name": d.name, "kind": "模型", "judged": len(judged),
                     "applies": len(app), "hit": len(hit), "pass_rate": round(1 - len(hit) / len(app), 4) if app else None})
    names = {}
    for r in rows:
        for x in r.get("rules") or []:
            a = names.setdefault(x["code"], {"code": x["code"], "stage": x["stage"], "name": x["name"], "kind": "规则",
                                             "judged": 0, "applies": 0, "hit": 0})
            a["judged"] += 1
            a["applies"] += bool(x["applies"])
            a["hit"] += bool(x["hit"])
    for a in names.values():
        a["pass_rate"] = round(1 - a["hit"] / a["applies"], 4) if a["applies"] else None
        dims.append(a)
    old = {}
    for r in rows:
        for v in (r.get("base") or {}).get("verdicts") or []:
            a = old.setdefault(v.get("code"), {"judged": 0, "applies": 0, "hit": 0})
            if v.get("hit") is None:
                continue
            a["judged"] += 1
            a["applies"] += v.get("applies", True) is not False
            a["hit"] += v.get("hit") is True
    stage_bad = {s: sum(1 for r in rows if s in (r.get("attribution") or {}).get("bad_stages", [])) for s in ("规划", "资料", "终答")}
    primary = {}
    for r in rows:
        p = (r.get("attribution") or {}).get("primary", "?")
        primary[p] = primary.get(p, 0) + 1
    verdicts = {}
    for r in rows:
        v = (r.get("base") or {}).get("verdict", "?")
        verdicts[v] = verdicts.get(v, 0) + 1
    return {"turns": n, "calls": len({r.get("call_id") for r in rows}),
            "complete": sum(1 for r in rows if (r.get("attribution") or {}).get("complete")),
            "usable": sum(1 for r in rows if (r.get("attribution") or {}).get("usable")),
            "stage_with_issue": stage_bad, "primary": primary, "base_verdict": verdicts,
            "dims": dims, "base_criteria": old,
            "llm_calls": sum(r.get("llm_calls", 0) for r in rows),
            "prompt_tokens": sum(r.get("prompt_tokens", 0) for r in rows),
            "completion_tokens": sum(r.get("completion_tokens", 0) for r in rows)}
