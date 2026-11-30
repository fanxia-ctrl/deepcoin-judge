#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Langfuse 数据源：把拉下来的通话 trace 读成一轮一条的 Turn。

输入目录的形状 = 评测仓库 pull_traces.py 的产出：<run>/traces/<call_id>.json（一通一个）+ index.json。
也认直接放着一堆 <call_id>.json 的目录。

一轮里用到三个节点（名字按前缀找，mcp_batch_8016 这类带端口后缀的也认）：
  planner        规划：这一轮要查什么（规划结果在 metadata.plan_json）
  final_answer   终答：input = {system, user, query}，output = {answer}
                 其中 user 是「历史对话 + 预先查好的资料」压成的一段文字，和发给模型的消息一一对应，
                 这里用 unflatten 还原成 历史（一问一答）+ 一次次工具调用（名字、参数、返回原文）
  filler / kb_search / mcp_batch   垫话、检索命中数、账户接口状态，只取信号

读 trace 一律走公司评测仓库的统一读取工具 judges/common_trace.py（load_traces / trace_status / turns / node），
这是评测仓库对各维度插件的要求：插件只读本地文件，不自己连 Langfuse；没拉到 trace 的通记「无 trace，不判」，不算失败。
在评测仓库里运行、或设了 VOICE_JUDGER_ROOT 指向它时用它；单独在本仓库里跑、找不到它时，用本文件里等价的实现（split_turns）。

出来的 Turn 同时带两套字段：
  1) 现有 14 条判据要的那套（query / voice / evidence_text / tool_calls / history / kb_count …），原样喂 pipeline.judge_turn
  2) 分环节判定要的那套（plan / prefetch / data_status / answer_depth / reply_language …），给 stages.py
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

HEAD, FIRST = "【对话记录】", "（这是第一轮）"
_CALL = re.compile(r"\n\n【已调用 ([A-Za-z_][A-Za-z0-9_]*) ")
_DEC = json.JSONDecoder()
_TURN = re.compile(r"^turn-(\d+)$")
_SIM = re.compile(r"相似度\s*([01](?:\.\d+)?)")

# 工具名 → 证据里的小标题。前两个沿用现有 judge 提示词里的叫法（context.EVIDENCE_HEADERS）
KNOWLEDGE_TOOLS = ("search_knowledge",)
ACCOUNT_TOOLS = ("lookup_account",)
# 数据「没取到」时引擎写进工具结果里的原话（voice-engine-core filler_service：agent.prefetched_calls / postplan.unresponsive_note）。
# 按原话认，不按「超时」「没查到」这类词猜：正常结果里也有「没查到记录」的说明，那是查了、没有记录，不是没取到
FETCH_NONE = ("这次没查到数据（接口没有返回结果）", "这次要查的账户数据都没拿到")     # 一项都没拿到
FETCH_PART = "其中有几项没拿到"                                                     # 接口超时，拿到一部分
TOOL_OFF = "暂时查不了。"                                                           # 交易对清单 / 公告 / 排名这类工具停用时的整句返回
HISTORY_ROUNDS = 6        # 带给 judge 看的最近几轮（模型看到的是全部历史，judge 只用来看懂指代和衔接）
# 终答输入还原成功、里面确实一份资料都没有：这是「模型这一轮没拿到任何资料」，不是「我们没拿到材料」，要明说，
# 否则现有判定会把它当成缺材料、整轮记「判定不完整」
NO_MATERIAL = "（这一轮模型没有拿到任何资料：没有查知识库，也没有查账户数据）"


# ---------------------------------------------------------------- 文字 ⇄ 消息
def flatten(history: list[dict], calls: list[tuple]) -> str:
    """引擎 flat_user 的原样照抄：只用来验证 unflatten 还原得对不对。"""
    lines = [HEAD]
    for m in history:
        lines.append(("客户：" if m["role"] == "user" else "客服：") + m["content"])
    if len(lines) == 1:
        lines.append(FIRST)
    for name, args, text in calls:
        lines += ["", "【已调用 %s %s】" % (name, json.dumps(args, ensure_ascii=False)), text]
    return "\n".join(lines)


def unflatten(text: str) -> tuple[list[dict], list[tuple]]:
    """「【对话记录】… 【已调用 工具 参数】结果」→ (历史消息, [(工具名, 参数, 返回原文)])。"""
    if not text.startswith(HEAD):
        raise ValueError("不是以【对话记录】开头")
    marks, pos = [], 0
    while True:
        m = _CALL.search(text, pos)
        if not m:
            break
        try:
            args, end = _DEC.raw_decode(text, m.end())
        except ValueError:
            pos = m.end()
            continue
        if text[end:end + 1] != "】":
            pos = m.end()
            continue
        marks.append((m.start(), m.group(1), args, end + 1))
        pos = end
    head_end = marks[0][0] if marks else len(text)
    calls = []
    for i, (_, name, args, body_start) in enumerate(marks):
        body_end = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        body = text[body_start:body_end]
        calls.append((name, args, body[1:] if body.startswith("\n") else body))
    history: list[dict] = []
    body = text[len(HEAD):head_end]
    body = body[1:] if body.startswith("\n") else body
    if body != FIRST:
        for line in body.split("\n"):
            if line.startswith("客户："):
                history.append({"role": "user", "content": line[3:]})
            elif line.startswith("客服："):
                history.append({"role": "assistant", "content": line[3:]})
            elif history:
                history[-1]["content"] += "\n" + line
            else:
                raise ValueError("对话记录第一行不是「客户：」或「客服：」")
    return history, calls


# ---------------------------------------------------------------- trace → 轮
def split_turns(trace: dict) -> list[dict]:
    """按 turn-N 拆轮。turn-N 可能是顶层，也可能挂在整通的根节点（voice-call）下；
    规则：名字是 turn-N、且它的上级不是另一个 turn-N，就算一轮。nodes = 这一轮下面的全部节点（按时间）。"""
    obs = trace.get("observations") or []
    by_id = {o["id"]: o for o in obs}

    def is_turn(o):
        if not _TURN.match(o.get("name") or ""):
            return False
        p = by_id.get(o.get("parentObservationId"))
        return not (p and _TURN.match(p.get("name") or ""))

    def root_turn(o):
        seen = set()
        while o and o["id"] not in seen:
            seen.add(o["id"])
            if is_turn(o):
                return o["id"]
            o = by_id.get(o.get("parentObservationId"))
        return None

    groups: dict[str, list] = {}
    for o in obs:
        p = by_id.get(o.get("parentObservationId"))
        tid = root_turn(p) if p else None
        if tid:
            groups.setdefault(tid, []).append(o)
    out = []
    for o in obs:
        if not is_turn(o):
            continue
        inp = o.get("input") if isinstance(o.get("input"), dict) else {}
        out.append({"no": int(_TURN.match(o["name"]).group(1)), "id": o["id"],
                    "user_text": inp.get("user_text") or "", "eot_reason": inp.get("eot_reason"),
                    "start": o.get("startTime"), "end": o.get("endTime"), "span": o,
                    "nodes": sorted(groups.get(o["id"], []), key=lambda x: x.get("startTime") or "")})
    return sorted(out, key=lambda t: t["no"])


def node(turn: dict, prefix: str) -> dict | None:
    for o in turn["nodes"]:
        if (o.get("name") or "").startswith(prefix):
            return o
    return None


def _d(x) -> dict:
    return x if isinstance(x, dict) else {}


CONTEXT_HEAD = "## 本轮信息"          # 终答系统提示词的最后一段：当前时间、客户端、客户页面状态、这位客户之前通话的记忆（每轮不同）
RULES_HEAD = "## 数据口径"            # 固定的一段：各个工具 / 字段管什么
CONTEXT_LABEL = ("Turn context（系统在提示词里直接给作答模型的本轮信息：当前时间、客户用的端、客户页面上现在的设置、"
                 "这位客户之前通话的记忆。模型看得到，回答用到里面的内容算有出处）:")


def _section(system: str, head: str) -> str:
    """系统提示词里以 head 开头的那个二级标题段（到下一个「## 」之前），不含标题行。没有返回空串。"""
    m = re.search(r"^%s[^\n]*\n" % re.escape(head), system or "", re.M)
    if not m:
        return ""
    rest = system[m.end():]
    n = re.search(r"^## ", rest, re.M)
    return (rest[:n.start()] if n else rest).strip()


def _evidence_text(calls: list[tuple]) -> str:
    """模型这一轮看到的资料，按现有 judge 提示词认的小标题分段：知识库 / 账户 / 其他工具。原文不改。"""
    kb = [t for n, _, t in calls if n in KNOWLEDGE_TOOLS]
    acc = [t for n, _, t in calls if n in ACCOUNT_TOOLS]
    other = [(n, a, t) for n, a, t in calls if n not in KNOWLEDGE_TOOLS + ACCOUNT_TOOLS]
    parts = []
    if kb:
        parts.append("Knowledge evidence:\n" + "\n\n".join(kb))
    if acc:
        parts.append("Live account evidence:\n" + "\n\n".join(acc))
    for n, a, t in other:
        parts.append("Tool evidence（%s %s）:\n%s" % (n, json.dumps(a, ensure_ascii=False), t))
    return "\n\n".join(parts)


# 规划里的查询意图 → 该由哪个工具把数据带回来。没列出的都是账户数据（lookup_account）。
# search_web / exchange_rank 不带 query_ 前缀，也各有自己的工具；漏了它们，规划一要联网搜索或交易所排名就会被记成「没取到」
# （整套 2645 轮里这样错记了 58 轮）。联网搜索「没有搜到相关结果」是查了、没有结果，照口径算取到。
INTENT_TOOL = {"query_instrument_list": "find_instruments", "query_announcements": "get_announcements",
               "search_web": "search_web", "exchange_rank": "get_exchange_rank"}


def _data_status(plan: dict, calls: list[tuple], mcp: dict | None) -> dict:
    """规划要求查的数据取没取到（规则）。applies = 规划这一轮要求查数据（tool_intents 非空）。
    「查了、没有记录」算取到（那是数据本身为空）；没取到 = 资料里根本没有这份数据，或接口没回 / 超时 / 停用。"""
    intents = list(plan.get("tool_intents") or [])
    if not intents:
        return {"applies": False, "ok": None, "why": "规划没要求查数据"}
    by_tool: dict[str, str] = {}
    for n, _, t in calls:
        by_tool[n] = (by_tool.get(n, "") + "\n" + t).strip()
    missing = [i for i in intents if INTENT_TOOL.get(i, "lookup_account") not in by_tool]
    if missing:
        return {"applies": True, "ok": False, "why": "规划要求查 %s，但资料里没有对应的数据" % "、".join(missing)}
    need_account = any(INTENT_TOOL.get(i, "lookup_account") == "lookup_account" for i in intents)
    acc = by_tool.get("lookup_account", "")
    http = _d(_d(mcp).get("output")).get("HTTP") if mcp else None
    if need_account and http not in (None, 200):
        return {"applies": True, "ok": False, "why": "账户接口返回 HTTP %s" % http}
    if need_account and any(w in acc for w in FETCH_NONE):
        return {"applies": True, "ok": False, "why": "账户数据一项都没拿到（接口没有返回或超时）"}
    off = [i for i in intents if i in INTENT_TOOL and by_tool[INTENT_TOOL[i]].endswith(TOOL_OFF) and len(by_tool[INTENT_TOOL[i]]) < 40]
    if off:
        return {"applies": True, "ok": False, "why": "%s 暂时查不了" % "、".join(off)}
    if need_account and FETCH_PART in acc:
        return {"applies": True, "ok": True, "why": "取到了一部分（接口超时，有几项没拿到）"}
    return {"applies": True, "ok": True, "why": "取到了"}


def turn_from(trace: dict, t: dict) -> dict | None:
    fa, pl, fl = node(t, "final_answer"), node(t, "planner"), node(t, "filler")
    kb, mcp = node(t, "kb_search"), node(t, "mcp_batch")
    if not fa or not isinstance(fa.get("input"), dict):
        return None
    fin, fmeta = fa["input"], _d(fa.get("metadata"))
    answer = _d(fa.get("output")).get("answer") or ""
    try:
        history, calls = unflatten(fin.get("user") or "")
        restored = flatten(history, calls) == (fin.get("user") or "")
    except ValueError:
        history, calls, restored = [], [], False
    plan = _d(_d(pl).get("metadata")).get("plan_json") if pl else None
    plan = plan if isinstance(plan, dict) else {}
    pin = _d(_d(pl).get("input")) if pl else {}
    fout = _d(_d(fl).get("output")) if fl else {}
    kout = _d(_d(kb).get("output")) if kb else {}
    hits = kout.get("命中内容（按相似度）") or []
    sims = [float(x) for h in hits for x in _SIM.findall(str(h))[:1]]
    call_id = str(trace.get("sessionId") or "")
    turn_context = _section(fin.get("system") or "", CONTEXT_HEAD)
    data_rules = _section(fin.get("system") or "", RULES_HEAD)
    evidence = _evidence_text(calls) or (NO_MATERIAL if restored else "")
    if turn_context and restored:                 # 模型看到的不只是工具结果，还有系统直接给的本轮信息；不给裁判就会把据此说的话判成无据
        evidence += "\n\n" + CONTEXT_LABEL + "\n" + turn_context
    ended_by = _d(_d(t.get("span")).get("metadata")).get("ended_by")
    # 客户话没说完接着说、这一轮被新的一句顶掉：终答节点标了「被客户打断」且一个字都没答。
    # 评测规范算空答率时要扣掉这种（「扣除拆轮前段」），所以单独标出来，不当空答、也不拿半句话去判规划
    superseded = (not answer.strip()) and bool(fmeta.get("interrupted"))
    rounds, q = [], None
    for m in history:                      # 历史消息 → [{"q","a"}]，给现有提示词的「本通此前对话」
        if m["role"] == "user":
            if q is not None:
                rounds.append({"q": q, "a": ""})
            q = m["content"]
        else:
            rounds.append({"q": q or "", "a": m["content"]})
            q = None
    if q is not None:
        rounds.append({"q": q, "a": ""})
    # 现有判定里的「工具」指知识库检索以外的数据工具（账户、页面路径、交易对清单…），知识库那份由 kb_count / 相似度表示。
    # 把 search_knowledge 也算进来，会让「查没查账户」「手里有没有工具数据」这两个机器信号失真
    tool_calls = [{"name": n, "args": a, "chars": len(x),
                   "empty": not x.strip() or (n in ACCOUNT_TOOLS and any(w in x for w in FETCH_NONE))
                   or (x.strip().endswith(TOOL_OFF) and len(x) < 40)}
                  for n, a, x in calls if n not in KNOWLEDGE_TOOLS]
    account_tools = [c["name"] for c in tool_calls if c["name"] in ACCOUNT_TOOLS]
    account_data = any(c["name"] in ACCOUNT_TOOLS and not c["empty"] for c in tool_calls)
    return {
        # ---- 现有 14 条判据要的字段
        "case_id": "%s:%02d" % (call_id[:8], t["no"]), "suite": "langfuse",
        "query": fin.get("query") or t["user_text"], "voice": answer, "detail": "",
        # 语音回答是纯文字、没有信封，照通话库数据源的做法拼一个，让契约规则 R1 有东西可查；空答保持空，交给空答率
        "raw_answer": json.dumps({"voice": answer, "detail": ""}, ensure_ascii=False) if answer else "",
        "envelope_ok": True, "kb_hits": [], "kb_count": int(kout.get("命中条数") or 0) if kb else len(hits),
        "kb_top_score": max(sims) if sims else None, "route_case": plan.get("route_case"),
        "evidence_text": evidence, "route_rules": data_rules or None, "tool_calls": tool_calls,
        "account_tools": account_tools, "account_data": account_data,
        "history": rounds[-HISTORY_ROUNDS:], "evidence_available": restored, "voice_max": 0,
        "trace_id": trace.get("id"), "call_id": call_id, "turn_no": t["no"], "client": pin.get("客户端"),
        "fillers": [fout["text"]] if fout.get("text") else [], "interrupted": bool(fmeta.get("interrupted")),
        "ended_by": ended_by, "superseded": superseded,
        "sentences": [x.strip() for x in re.split(r"[。！？!?；;]+", answer) if len(x.strip()) >= 2],
        # ---- 分环节判定要的字段
        "user_text": t["user_text"], "planner_utterance": pin.get("客户这句话"),
        "plan": plan, "prefetch": [{"name": n, "args": a, "text": x} for n, a, x in calls],
        "turn_context": turn_context, "tool_evidence": _evidence_text(calls),
        "data_status": _data_status(plan, calls, mcp),
        "answer_depth": fmeta.get("answer_depth"), "reply_language": fout.get("reply_language"),
        "history_all": history, "system_chars": len(fin.get("system") or ""), "restored": restored,
        "model": fa.get("model"), "started": t.get("start"),
    }


_HAN = re.compile(r"[\u4e00-\u9fff]")
_KANA_HANGUL = re.compile(r"[\u3040-\u30ff\uac00-\ud7af]")
_NON_LATIN_SCRIPT = re.compile(r"[^\W\d_A-Za-z]")
_LATIN_WORD = re.compile(r"[A-Za-z]*[a-z][A-Za-z]*")


def is_zh(q) -> bool:
    """算不算中文题。在评测仓库里运行时直接用它的 judges/common.is_zh；单独运行时用下面这份照抄的（判法相同）：
    没有日文假名 / 韩文，且有汉字，或者只是「USDT」「123456」这种短词 / 数字；没有汉字时含其他文字或有 ≥2 个带小写的英文词算外语。"""
    root = os.environ.get("VOICE_JUDGER_ROOT", "").strip()
    if root:
        if root not in sys.path:
            sys.path.insert(0, root)
        try:
            from judges import common  # type: ignore
            return bool(common.is_zh(q))
        except Exception:  # noqa: BLE001
            pass
    q = str(q or "")
    if _KANA_HANGUL.search(q):
        return False
    if _HAN.search(q):
        return True
    if _NON_LATIN_SCRIPT.search(q):
        return False
    return len(_LATIN_WORD.findall(q)) < 2


def company_trace():
    """公司评测仓库的 judges.common_trace；拿不到返回 None。"""
    root = os.environ.get("VOICE_JUDGER_ROOT", "").strip()
    if root and root not in sys.path:
        sys.path.insert(0, root)
    try:
        from judges import common_trace  # type: ignore
        return common_trace
    except Exception:  # noqa: BLE001  不在评测仓库里跑
        return None


def _load_builtin(d: Path) -> tuple[list[tuple[str, dict]], list[str]]:
    """没有 judges.common_trace 时的等价实现（口径照它的 load_traces）：有 index.json 就按它的状态取（ok / partial 才读，
    其余算「无 trace」）；一通有多条 trace 时合并，第 2 条起的 turn-N 顺延编号。→ ([(call_id, trace)], 无 trace 的通)"""
    dd = d / "traces" if (d / "traces").is_dir() else d
    idx_f = dd / "index.json"
    status = json.loads(idx_f.read_text(encoding="utf-8")).get("calls", {}) if idx_f.exists() else None
    if status is None:
        status = {f.stem: {"status": "ok"} for f in sorted(dd.glob("*.json"))}
        if not status:
            raise FileNotFoundError(f"{dd} 下没有 trace 文件（期望 <call_id>.json）")
    out, missing = [], []
    for cid, rec in status.items():
        f = dd / f"{cid}.json"
        if rec.get("status") not in ("ok", "partial") or not f.exists():
            missing.append(cid)
            continue
        try:
            t = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            missing.append(cid)
            continue
        if "traces" in t:
            ts, obs, base = t["traces"], [], 0
            for x in ts:
                top = 0
                for o in x.get("observations") or []:
                    m = _TURN.match(o.get("name") or "")
                    if m:
                        top = max(top, int(m.group(1)))
                        if base:
                            o = dict(o, name="turn-%d" % (int(m.group(1)) + base))
                    obs.append(o)
                base += top
            t = dict(ts[0], observations=sorted(obs, key=lambda o: o.get("startTime") or ""))
        t["_partial"] = rec.get("status") == "partial"
        out.append((cid, t))
    return out, sorted(missing)


def load_run_ex(run_dir) -> tuple[list[dict], dict]:
    """→ (轮次列表, 说明)。说明里有：读取方式、通话数、没拉到 trace 的通（不判）、没收尾的通（末尾几轮可能缺）。"""
    d = Path(run_dir)
    ct = company_trace()
    info = {"reader": "", "calls": 0, "no_trace": [], "partial": [], "bad_turns": 0}
    traces: list[tuple[dict, list]] = []
    if ct is not None and (d / "traces" / "index.json").exists():
        info["reader"] = "judges.common_trace"
        st = ct.trace_status(d).get("calls", {})
        loaded = ct.load_traces(d)
        info["no_trace"] = sorted(c for c in st if c not in loaded)
        for cid, trace in loaded.items():
            trace.setdefault("sessionId", cid)
            traces.append((trace, ct.turns(trace)))
    else:
        info["reader"] = "内置实现（没找到 judges.common_trace）"
        loaded, info["no_trace"] = _load_builtin(d)
        for cid, trace in loaded:
            trace.setdefault("sessionId", cid)
            traces.append((trace, split_turns(trace)))
    info["partial"] = sorted(str(t.get("sessionId")) for t, _ in traces if t.get("_partial"))
    turns = []
    for trace, ts in traces:
        info["calls"] += 1
        for t in ts:
            row = turn_from(trace, t)
            if row:
                row["partial_call"] = bool(trace.get("_partial"))
                turns.append(row)
            else:
                info["bad_turns"] += 1          # 这一轮没有终答节点（还没答完就断了等）
    turns.sort(key=lambda r: (r["call_id"], r["turn_no"]))
    return turns, info


def load_run(run_dir) -> list[dict]:
    return load_run_ex(run_dir)[0]
