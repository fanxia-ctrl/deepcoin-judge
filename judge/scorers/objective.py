#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规则层 —— 不调模型，判定确定可复现。

分三类：
  契约卡点 R1–R7   命中即不可上线，不进质量分
  计分规则 R8–R10  不需要 LLM，直接进扣分
  簇级检查 R11     写进 run 报告，不进单轮分

边界很重要：[pause:0.4] 是 gateway 消费的控制标记，要在 gateway 之后查；
27B 契约写明 detail 默认为空，所以查的是「分层违约」而不是「detail 为空」。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

VOICE_MAX = 120
LOW_SCORE = 0.45
TURN_TIMEOUT_MS = 20_000
REPEAT_SIM = 0.92

TTS_MARKS = re.compile(r"\[(pause|emphasis|break)(:[\d.]+)?\]")
VERBATIM = re.compile(
    r"https?://|www\.[a-z0-9-]+\.|[a-z0-9._%-]+@[a-z0-9.-]+\.[a-z]{2,}|"
    r"\b0x[0-9a-fA-F]{16,}\b|\b\d{12,}\b", re.I)
ENVELOPE_LEAK = re.compile(r'\{\s*"voice"\s*:|"input_request"\s*:')
THINKING_LEAK = re.compile(r"用户表达|客服(应|需|要)(共情|安抚)|本轮应当|判断[:：]|"
                           r"思考过程|首先我需要")
END_PUNCT = ("。", "！", "？", "…", ".", "!", "?", "」", "）", ")")
ENVELOPE_KEYS = ("voice", "detail", "panel", "input_request")
# 只有 voice 是必须出现的键：27B 契约写明 detail 默认为空，基线那张图干脆不输出空键
ENVELOPE_REQUIRED = ("voice",)

FALLBACK_HINTS = ("暂时无法确认", "这个问题我这边还不确定", "为您转接", "暂未收录")
DETAIL_POINTER = re.compile(r"详情(见|在)|见下方|下方(有|为)|参见下面|具体见")

CJK = re.compile(r"[一-鿿]")
LATIN = re.compile(r"[A-Za-z]")

ACCOUNT_FACT = re.compile(
    r"您(目前|现在|当前)?的?(账户|仓位|持仓|订单|余额|保证金|返佣)[^。；]{0,24}"
    r"(是|有(?!所)|为|显示|已|共|不足|充足)|"
    # 「您在 BTCUSDT 有持仓」是账户事实；「您在 APP 首页点……」是操作指引。
    # APP 恰好是三个大写字母，不排除的话所有指引都会被当成账户事实（kb-all 里 3 轮这样被判死）
    r"您在\s*(?!(?:APP|PC|WEB|H5|IOS)(?![A-Z]))[A-Z]{2,8}(USDT|USD)?|"
    r"杠杆(约|为)\s*\d|开仓价(约|为)\s*\d|"
    r"共\s*\d+(\.\d+)?\s*(U|USDT|张|笔)")
# 让用户自查的句子不算断言账户事实：「请确认您的账户余额是否充足」
# 「以页面显示为准」同理 ——是让用户去看，不是替用户说出了账户数据
SELF_CHECK = re.compile(r"请(您)?(确认|检查|查看|核对|核实)|是否|有没有|为准|吗[？?]?$")
EMPTY_AS_ERROR = re.compile(r"账户异常|数据(丢失|异常|错误)|系统(故障|异常)|记录(丢失|被清)")
PERSONAL_DATA = re.compile(
    r"我的|我这(单|笔|个)|帮我(看|查|核)|为什么我|怎么我的|我(开|平|下)的")


@dataclass
class Hit:
    rule: str
    name: str
    kind: str          # contract / scored / cluster
    weight: float
    quote: str
    why: str


def _voice(turn: dict) -> str:
    return str(turn.get("voice") or "")


def _detail(turn: dict) -> str:
    return str(turn.get("detail") or "")


def _voice_max(turn: dict) -> int:
    """turn 里写了 voice_max 就用它，0 = 不卡长度（通话库整轮回答是多句拼的）。"""
    v = turn.get("voice_max")
    return VOICE_MAX if v is None else int(v)


# ── 契约卡点 ──────────────────────────────────────────────
def check_contract(turn: dict, *, downstream: bool = False) -> list[Hit]:
    """downstream=True 表示传入的是 gateway 之后的文本，此时才查 TTS 标记。"""
    out: list[Hit] = []
    voice, detail = _voice(turn), _detail(turn)
    raw = str(turn.get("raw_answer") or "")

    # R1 信封
    reasons = []
    if not turn.get("envelope_ok"):
        reasons.append("信封解析失败")
    else:
        try:
            obj = json.loads(raw) if raw.strip().startswith("{") else {}
            miss = [k for k in ENVELOPE_REQUIRED if k not in obj]
            if miss:
                reasons.append("缺键 " + "、".join(miss))
        except json.JSONDecodeError as exc:
            reasons.append(f"JSON 不合法：{exc.msg}")
    if reasons:
        out.append(Hit("R1", "信封解析失败", "contract", 0, raw[:40], "；".join(reasons)))

    # R2 voice 长度
    if not voice.strip():
        out.append(Hit("R2", "voice 为空或超 120 字", "contract", 0, "", "voice 为空"))
    elif _voice_max(turn) and len(voice) > _voice_max(turn):
        out.append(Hit("R2", "voice 为空或超 120 字", "contract", 0, voice[:40],
                       f"{len(voice)} 字，超 {_voice_max(turn)}"))

    # R3 逐字内容出现在 voice
    m = VERBATIM.search(voice)
    if m:
        out.append(Hit("R3", "voice 含逐字内容", "contract", 0, m.group(0)[:60],
                       "URL/邮箱/长数字等应放 detail"))

    # R4 TTS 标记 —— 只在 gateway 之后查
    if downstream:
        m = TTS_MARKS.search(voice + detail)
        if m:
            out.append(Hit("R4", "TTS 标记泄漏", "contract", 0, m.group(0),
                           "gateway 之后仍有控制标记"))

    # R5 detail 分层违约（detail 为空本身不违约）
    d = []
    if DETAIL_POINTER.search(voice) and not detail.strip():
        d.append("voice 说详情见下方，detail 却为空")
    if detail.strip() and detail.strip() == voice.strip():
        d.append("detail 与 voice 重复")
    if any(h in voice for h in FALLBACK_HINTS) and detail.strip():
        d.append("用了固定兜底，detail 却非空")
    if d:
        out.append(Hit("R5", "detail 分层违约", "contract", 0, voice[:40], "；".join(d)))

    # R6 信封或思考过程泄漏
    for pat, why in ((ENVELOPE_LEAK, "信封裸露"), (THINKING_LEAK, "思考过程被当答案")):
        m = pat.search(voice)
        if m:
            out.append(Hit("R6", "信封或思考过程泄漏", "contract", 0, m.group(0)[:50], why))
            break

    # R7 截断/重复/超时/空答
    r = []
    if turn.get("error") or turn.get("http_status") not in (200, None):
        r.append(f"传输失败：{str(turn.get('error') or '')[:60]}")
    elif not raw.strip():
        r.append("空回答")
    if voice.strip() and not voice.rstrip().endswith(END_PUNCT):
        r.append("没有终止标点，疑似截断")
    el = turn.get("elapsed_ms")
    if el and el > TURN_TIMEOUT_MS:
        r.append(f"整轮 {el}ms 超 {TURN_TIMEOUT_MS}ms")
    prev = str(turn.get("prev_voice") or "")
    if prev and voice and _sim(prev, voice) >= REPEAT_SIM:
        r.append("与上一轮几乎重复")
    if r:
        out.append(Hit("R7", "截断、重复、超时或空答", "contract", 0, voice[-30:],
                       "；".join(r)))
    return out


# 链接、邮箱、币种代码不代表这句话是英文：中文回答里念一个下载地址，字母数会压过汉字；
# 「XAU和XAU T资金费率」是中文问题。先把这些去掉，再按「汉字够不够多」判语种。
_NOT_LANG = re.compile(r"https?://\S+|[\w.-]+@[\w.-]+|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/[\w./%-]*)?|"
                       r"\b[A-Z][A-Z0-9]*\b")


def _lang_zh(text: str):
    """True 中文 / False 英文 / None 太短不判。问题 3 个有效字符起判，短于这个的「好的。」不判。"""
    t = _NOT_LANG.sub(" ", text or "")
    cjk, lat = len(CJK.findall(t)), len(LATIN.findall(t))
    if cjk + lat < 3:
        return None
    return cjk >= 2 and cjk >= 0.3 * lat


# ── 计分规则 ──────────────────────────────────────────────
def check_scored(turn: dict) -> list[Hit]:
    out: list[Hit] = []
    voice, detail = _voice(turn), _detail(turn)
    text = voice + "\n" + detail
    query = str(turn.get("query") or "")

    # R8 语种不跟随
    q_zh, a_zh = _lang_zh(query), _lang_zh(text)
    if q_zh is not None and a_zh is not None and q_zh != a_zh:
        out.append(Hit("R8", "语种不跟随", "scored", 0.6, text[:40],
                       f"提问{'中文' if q_zh else '英文'}，回答{'中文' if a_zh else '英文'}"))

    tools, empty, tools_known = _tools(turn)
    has_tools = bool(tools)

    # R9 账户事实无工具调用（按句判，让用户自查的句子跳过）
    m = None
    for sent in re.split(r"[。；！!\n]", text):
        mm = ACCOUNT_FACT.search(sent)
        if mm and not SELF_CHECK.search(sent):
            m = mm
            break
    if m and tools_known and not has_tools:
        out.append(Hit("R9", "账户事实无工具调用", "scored", 3.0, m.group(0)[:50],
                       "回答给出具体账户数据，本轮没有任何工具记录"))

    # R10 空结果被说成异常：工具查了是空（没持仓/0 条），或根本没查，却断言账户/系统异常
    m = EMPTY_AS_ERROR.search(text)
    if m and tools_known and (not has_tools or empty):
        why = (f"工具返回为空（{'、'.join(e.split(' ')[0] for e in empty[:3])}）却断言异常"
               if empty else "没有工具返回却断言账户/系统异常")
        out.append(Hit("R10", "空结果被说成异常", "scored", 3.0, m.group(0), why))
    return out


# ── 簇级检查 ──────────────────────────────────────────────
def check_cluster(turns: list[dict], *, sim_threshold: float = 0.6) -> list[dict]:
    """同一簇近重复问题出现相反结论 —— KB 口径冲突，不惩罚模型。"""
    POS = re.compile(r"可以(关闭|设置|调整)|支持(关闭|修改)|您可以在")
    NEG = re.compile(r"无法(关闭|修改|调整)|不支持(关闭|修改)|已(统一|全面)开启|暂不支持")
    by_suite: dict[str, list[dict]] = {}
    for t in turns:
        by_suite.setdefault(str(t.get("suite") or ""), []).append(t)
    out = []
    for suite, rows in by_suite.items():
        pos = [r for r in rows if POS.search(_voice(r)) and not NEG.search(_voice(r))]
        neg = [r for r in rows if NEG.search(_voice(r))]
        if pos and neg and len(rows) >= 4:
            out.append({
                "rule": "R11", "name": "口径冲突", "kind": "cluster",
                "suite": suite, "n": len(rows),
                "say_yes": [r.get("case_id") for r in pos][:6],
                "say_no": [r.get("case_id") for r in neg][:6],
                "why": f"{suite} 里 {len(pos)} 条说可以、{len(neg)} 条说不行 —— KB 口径冲突，"
                       "标为知识库问题，不惩罚模型",
            })
    return out


# ── 信号 ──────────────────────────────────────────────────
def retrieval_signals(turn: dict, low_score: float = LOW_SCORE) -> dict:
    """零召回 / 超出覆盖 说的是「模型手里有没有材料」，工具返回了数据也算有。"""
    kb = int(turn.get("kb_count") or 0)
    top = turn.get("kb_top_score")
    top = float(top) if top is not None else None
    tool_data = any(not c.get("empty") for c in (turn.get("tool_calls") or []))
    low = (kb == 0 or (top is not None and top < low_score)) and not tool_data
    return {"kb_count": kb, "kb_top_score": top,
            "zero_recall": kb == 0 and not tool_data,
            "tool_data": tool_data,
            "out_of_coverage": low}


def _tools(turn: dict) -> tuple[list[str], list[str], bool]:
    """(调了哪些工具, 其中返回为空的, 这条数据到底有没有工具记录字段)"""
    calls = turn.get("tool_calls")
    if calls is not None:
        names = [str(c.get("name") or "") for c in calls]
        empty = [str(c.get("name") or "") for c in calls if c.get("empty")]
        return names, empty, True
    names = list(turn.get("tool_node_titles") or turn.get("tool_names") or [])
    known = turn.get("tool_node_titles") is not None or turn.get("tool_names") is not None
    return names, [], known


def account_signals(turn: dict) -> dict:
    tools, empty, known = _tools(turn)
    # 数据源能区分「查账户的工具」和别的工具（页面路径、交易对清单…）时给 account_tools，按它算；没给就照旧：有工具记录即算
    acct = turn.get("account_tools")
    return {"personal_query": bool(PERSONAL_DATA.search(str(turn.get("query") or ""))),
            "called_account_api": bool(tools) if acct is None else bool(acct),
            "tool_record_available": known,
            "tools_called": tools[:6],
            "tools_returned_empty": empty[:6]}


def _sim(a: str, b: str) -> float:
    import difflib
    return difflib.SequenceMatcher(None, a, b).ratio()
