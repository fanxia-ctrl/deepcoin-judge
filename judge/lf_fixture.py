#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""造一份假的跑批目录，给自检和接入层的测试用。不含任何真实通话，只依赖标准库。

目录形状 = 评测仓库 pull_traces.py 的产出：<run>/traces/<call_id>.json + index.json + <run>/db_calls.json。
trace 的节点照测试环境当前的上报形状：根节点 voice-call 下挂 turn-N，每轮下面是
filler / planner / kb_search / mcp_batch_8016 / final_answer。终答的 user 是「历史对话 + 预先查好的资料」压成的一段文字，
和线上一样：问答文字逐轮累加，上一轮查到的资料不带到下一轮。

    make_run(目录, {call_id: [轮, 轮, …]}, missing=[没拉到 trace 的 call_id], partial=[没收尾的 call_id])
    一轮 = {"q": 客户这句话, "a": 回答,
            "intents": [要查的账户数据项], "queries": [知识库检索句],
            "kb": [查到的知识原文, …], "account": 账户数据原文 | None,
            "depth": "one_line" | "brief" | "detailed", "lang": "zh", "filler": 垫话 | None, "interrupted": False,
            "superseded": True 表示客户接着说、这一轮被新的一句顶掉没作答（回答为空、标了被客户打断，也不进后面的历史）}
"""
from __future__ import annotations

import json
from pathlib import Path

SYSTEM = """你是电话语音客服，只做合约交易、账户和平台规则相关的服务。（测试用的系统提示词）

## 怎么说话
- 口语、完整句子。

## 数据口径（各个工具 / 字段管什么）
- 测试口径：持仓接口里没有强平价。

## 本轮信息
[Current time] 2026-01-01 08:00 (UTC+8)
客户使用的端：App 端
客户页面上现在的情况（浏览器实时上报）：
页面当前设置：币对 BTCUSDT，保证金模式 全仓，持仓方向模式 双向持仓"""


def _flat(history: list[tuple[str, str]], calls: list[tuple[str, dict, str]]) -> str:
    lines = ["【对话记录】"]
    for q, a in history:
        lines += ["客户：" + q, "客服：" + a]
    if len(lines) == 1:
        lines.append("（这是第一轮）")
    for name, args, text in calls:
        lines += ["", "【已调用 %s %s】" % (name, json.dumps(args, ensure_ascii=False)), text]
    return "\n".join(lines)


def _ts(sec: int) -> str:
    return "2026-01-01T00:%02d:%02d.000Z" % (sec // 60, sec % 60)


def make_trace(call_id: str, turns: list[dict]) -> dict:
    root = call_id[:8] + "root"
    obs = [{"id": root, "name": "voice-call", "type": "SPAN", "parentObservationId": None,
            "startTime": _ts(0), "endTime": _ts(len(turns) * 20 + 5),
            "input": {"client": "app", "ui_language": ""}, "output": {"turn_count": len(turns)}, "metadata": {}}]
    history: list[tuple[str, str]] = []
    for i, t in enumerate(turns, 1):
        tid, base = "%st%02d" % (call_id[:8], i), i * 20
        gone = bool(t.get("superseded"))
        q, a = t["q"], ("" if gone else t.get("a", ""))
        intents, queries = list(t.get("intents") or []), list(t.get("queries") or [])
        calls = []
        if t.get("kb"):
            calls.append(("search_knowledge", {"queries": queries or [q]}, "\n\n".join(t["kb"])))
        if t.get("account") is not None:
            calls.append(("lookup_account", {"intents": intents}, t["account"]))

        def ob(suffix, name, typ="SPAN", **kw):
            return dict({"id": tid + suffix, "name": name, "type": typ, "parentObservationId": tid,
                         "startTime": _ts(base + 1), "endTime": _ts(base + 2), "model": None,
                         "input": None, "output": None, "metadata": {}}, **kw)

        obs.append({"id": tid, "name": "turn-%d" % i, "type": "SPAN", "parentObservationId": root,
                    "startTime": _ts(base), "endTime": _ts(base + 15),
                    "input": {"user_text": q, "eot_reason": "smart_turn"}, "output": None if gone else {"answer": a},
                    "metadata": {"turn_id": str(i), "ended_by": "superseded" if gone else "played"}})
        obs.append(ob("fl", "filler", input={"utterance": q},
                      output={"mode": "dynamic" if t.get("filler") else "none", "text": t.get("filler"),
                              "reply_language": t.get("lang", "zh")}))
        obs.append(ob("pl", "planner", "GENERATION", model="test-model",
                      input={"客户这句话": q, "客户之前说过（只给 Planner 看客户的话）": [h[0] for h in history] or ["（这是第一句）"],
                             "客户端": "app", "页面信息": ""},
                      metadata={"plan_json": {"market_advice": "none", "route_case": t.get("route", "general"), "tool_intents": intents,
                                              "web_queries": [], "retrieval_queries": queries, "retrieval_query": (queries or [""])[0],
                                              "action": t.get("action") or ("account" if intents else "knowledge_only"),
                                              "guidance_required": False, "guidance_goal": "", "product_groups": [],
                                              "rank_exchanges": [], "instrument_names": []}}))
        if queries:
            kb = list(t.get("kb") or [])
            obs.append(ob("kb", "kb_search", input={"queries": queries},
                          output={"检索句": queries, "命中条数": len(kb),
                                  "命中内容（按相似度）": ["[%d] 测试知识.txt｜相似度 %.3f｜分段 t%d\n%s" % (j + 1, 0.8 - j * 0.05, j, x)
                                                 for j, x in enumerate(kb)]}))
        if intents:
            obs.append(ob("mc", "mcp_batch_8016", output={"要查的账户数据": "、".join(intents), "HTTP": 200,
                                                         "接口返回原文": t.get("account") or ""}, metadata={"status_code": 200}))
        else:
            obs.append(ob("mc", "mcp_batch_8016", output={"要查的账户数据": "（没有）", "结果": "没调：not needed"},
                          metadata={"status_code": 0}))
        obs.append(ob("fa", "final_answer", "GENERATION", model="test-model", startTime=_ts(base + 3), endTime=_ts(base + 4),
                      input={"system": SYSTEM, "user": _flat(history, calls), "query": q}, output={"answer": a},
                      metadata={"answer_depth": t.get("depth", "brief"), "interrupted": gone or bool(t.get("interrupted")),
                                "预先拿到的资料": [c[0] for c in calls]}))
        if not gone:
            history.append((q, a))
    return {"id": "trace-" + call_id, "name": "voice-call", "sessionId": call_id, "observations": obs, "metadata": {}}


def make_run(run_dir, calls: dict[str, list[dict]], missing=(), partial=()) -> Path:
    run = Path(run_dir)
    td = run / "traces"
    td.mkdir(parents=True, exist_ok=True)
    index = {"summary": {"langfuse": "测试数据", "calls": len(calls) + len(missing), "ok": len(calls), "note": ""}, "calls": {}}
    for cid, turns in calls.items():
        trace = make_trace(cid, turns)
        (td / f"{cid}.json").write_text(json.dumps(trace, ensure_ascii=False), encoding="utf-8")
        index["calls"][cid] = {"status": "partial" if cid in partial else "ok", "trace_ids": [trace["id"]],
                               "n_obs": len(trace["observations"]), "error": None}
    for cid in missing:
        index["calls"][cid] = {"status": "missing", "trace_ids": [], "n_obs": 0, "error": None}
    (td / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    (run / "db_calls.json").write_text(json.dumps([{"call_id": c} for c in index["calls"]], ensure_ascii=False), encoding="utf-8")
    return run


KB_FEE = "问：合约手续费怎么收？\n答：永续合约按成交额收取，挂单费率 0.02%，吃单费率 0.06%，开仓和平仓都收。"
KB_BONUS = "问：赠金可以提现吗？\n答：赠金不能提现，只能用作合约保证金；用赠金交易产生的盈利可以提现。"


def demo_calls() -> dict[str, list[dict]]:
    """两通示例：正常问答 / 该查没查 / 知识不够 / 答偏 / 空答 / 数据没取到 / 道谢 / 话没说完被顶掉。"""
    return {
        "aaaaaaaa-0000-4000-8000-000000000001": [
            {"q": "合约手续费怎么收？", "queries": ["合约手续费怎么收"], "kb": [KB_FEE],
             "a": "永续合约按成交额收，挂单是万分之二，吃单是万分之六，开仓平仓都会收。", "filler": "好的，我帮您看一下。"},
            {"q": "我现在持仓亏了多少？", "queries": ["持仓亏损怎么看"], "kb": [KB_FEE],
             "a": "您现在的持仓亏损是三百二十 U，建议您留意保证金。"},
            {"q": "跟单分润比例是多少？", "queries": ["跟单分润比例"], "kb": [KB_BONUS],
             "a": "跟单分润比例一般是百分之十，具体以带单员设置为准。"},
            {"q": "赠金能提现吗？", "queries": ["赠金能不能提现"], "kb": [KB_BONUS],
             "a": "手续费是按成交额收取的，挂单和吃单费率不一样。"},
            {"q": "那我想问一下那个。", "queries": [], "a": ""},
            {"q": "帮我查一下我的资金余额。", "intents": ["query_account_balance"], "queries": [],
             "a": "这边暂时没查到您的余额，您可以稍后在资产页看一下。"},
        ],
        "bbbbbbbb-0000-4000-8000-000000000002": [
            {"q": "我的合约仓位现在什么情况？", "intents": ["query_swap_positions"], "queries": [],
             "account": "合约持仓：BTCUSDT 多单 0.5 张，开仓均价 60000，未实现盈亏 -12.5 USDT，保证金率 35%。",
             "a": "您现在有一张比特币多单，零点五张，开仓均价六万，目前浮亏十二点五 U。"},
            {"q": "好的谢谢。", "queries": [], "depth": "one_line", "a": "不客气，祝您交易顺利。"},
            {"q": "我想问一下那个合约。", "queries": ["合约"], "kb": [KB_FEE], "superseded": True},
            {"q": "我想问一下那个合约。 手续费怎么收？", "queries": ["合约手续费怎么收"], "kb": [KB_FEE],
             "a": "永续合约按成交额收，挂单万分之二，吃单万分之六。"},
        ],
    }
