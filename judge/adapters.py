#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把各个 agent 的跑批产物读成统一的 Turn 形状。

judge 不该知道 voice_agent_v3 的目录结构。加一个新数据源 = 在这里加一个 loader。
"""
from __future__ import annotations

import json
from pathlib import Path

# judge 需要的字段。缺的用 None，缺材料的主题会标「无法判定」而不是算 0 分。
FIELDS = ("case_id", "suite", "query", "voice", "detail", "raw_answer", "envelope_ok",
          "kb_hits", "kb_count", "kb_top_score", "route_case",
          # 模型实际看到的证据与工具返回（extract_run 新字段；老数据没有就是 None）
          "evidence_text", "route_rules", "tool_calls",
          # 评测集字段（data/evalset），judge 不用，进复核表
          "group", "expect", "gold_intent", "gold_segment_ids",
          "tool_node_titles", "tool_names", "elapsed_ms", "http_status", "error",
          # 通话库数据源（from_calldb / tools/pull_calldb.py）：
          #   history            本通此前几轮 [{"q","a"}]，只用来让 judge 看懂指代
          #   evidence_available False = 这一轮的证据「不知道」（没接 trace），不是「零召回」
          #   voice_max          0 = 不卡 120 字（语音整轮回答是多句拼的，字数另算）
          "history", "evidence_available", "voice_max",
          "trace_id", "call_id", "turn_no", "client", "sentences", "fillers", "interrupted")


def from_voice_run(run_dir: Path) -> list[dict]:
    """voice agent 跑批目录（bench/runs/<run_id>/turns.jsonl）。"""
    f = Path(run_dir) / "turns.jsonl"
    if not f.exists():
        raise FileNotFoundError(f"{f} 不存在 —— 先在 voice 仓库跑 extract_run.py")
    rows = [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
    merge_evidence(rows, Path(run_dir) / "evidence.jsonl")
    return [{k: r.get(k) for k in FIELDS} | {"_raw": r} for r in rows]


# trace 进来的入口。evidence.jsonl 一行一轮，用 trace_id 或 case_id 对上 turns.jsonl 里的轮次；
# 带得上的字段就这几个，和 FIELDS 同名同义。拿到 trace 之后只要产出这个文件，别的都不用动。
EVIDENCE_FIELDS = ("evidence_text", "route_rules", "tool_calls", "kb_hits", "kb_count",
                   "kb_top_score", "route_case", "tool_node_titles", "tool_names")


def merge_evidence(rows: list[dict], path: Path) -> int:
    """把 evidence.jsonl 并进轮次，返回并上了几轮。并上的轮次 evidence_available 置 True。"""
    if not Path(path).exists():
        return 0
    by_key: dict[str, dict] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        for k in (e.get("trace_id"), e.get("case_id")):
            if k:
                by_key[str(k)] = e
    n = 0
    for r in rows:
        e = by_key.get(str(r.get("trace_id") or "")) or by_key.get(str(r.get("case_id") or ""))
        if not e:
            continue
        for k in EVIDENCE_FIELDS:
            if e.get(k) is not None:
                r[k] = e[k]
        r["evidence_available"] = True
        n += 1
    return n


# ── 通话库 ────────────────────────────────────────────────
# ai_db.voice_call_turn 一行是一句话，不是一轮。同一通里 query_id 相同的行是一轮：
# 一条 user + 若干 agent。agent 行按 source 分：dify = 真答，filler% = 垫话，
# greeting / silence / hangup 不属于任何一轮的回答。modality=text 的是文字详情，不念。
SKIP_SOURCES = ("greeting", "silence", "hangup")
HISTORY_ROUNDS = 4


def rounds_from_calldb_rows(rows: list[dict]) -> list[dict]:
    """voice_call_turn 的行（dict：call_id seq role modality source text query_id
    turn_trace_id tts_status client）→ 一轮一条的 Turn。纯函数，不连库。"""
    calls: dict[str, list[dict]] = {}
    for r in rows:
        calls.setdefault(str(r.get("call_id") or ""), []).append(r)
    out: list[dict] = []
    for call_id, crow in calls.items():
        crow.sort(key=lambda r: int(r.get("seq") or 0))
        rounds: dict[str, dict] = {}
        for r in crow:
            qid = r.get("query_id")
            if qid in (None, ""):
                continue
            rd = rounds.setdefault(str(qid), {"q": [], "voice": [], "detail": [], "fillers": [],
                                              "trace": "", "interrupted": False, "seq": r.get("seq")})
            text = str(r.get("text") or "").strip()
            src = str(r.get("source") or "")
            if r.get("role") == "user":
                if text:
                    rd["q"].append(text)
                rd["trace"] = rd["trace"] or str(r.get("turn_trace_id") or "")
            elif src in SKIP_SOURCES:
                continue
            elif src.startswith("filler"):
                if text:
                    rd["fillers"].append(text)
            elif src == "dify":
                if not text:
                    continue
                if r.get("modality") == "text":
                    rd["detail"].append(text)
                else:
                    rd["voice"].append(text)
                    rd["interrupted"] = rd["interrupted"] or r.get("tts_status") == "interrupted"
        history: list[dict] = []
        for qid, rd in rounds.items():
            query = "".join(rd["q"])
            if not query:
                continue            # 没有用户话的「轮」（纯 agent 侧），不是一轮问答
            voice, detail = "".join(rd["voice"]), "\n".join(rd["detail"])
            out.append({
                "case_id": f"call:{call_id[:8]}:{qid}", "suite": "calldb",
                "query": query, "voice": voice, "detail": detail,
                # 通话库里没有信封，拼一个让契约规则 R1 有东西可查；空答保持空，交给空答率
                "raw_answer": json.dumps({"voice": voice, "detail": detail}, ensure_ascii=False)
                              if (voice or detail) else "",
                "envelope_ok": True, "voice_max": 0,
                "history": list(history[-HISTORY_ROUNDS:]),
                "evidence_available": False,
                "trace_id": rd["trace"].split(":")[0], "call_id": call_id, "turn_no": qid,
                "client": crow[0].get("client"),
                "sentences": rd["voice"], "fillers": rd["fillers"],
                "interrupted": rd["interrupted"],
            })
            history.append({"q": query, "a": voice or detail})
    return out


def from_jsonl(path: Path) -> list[dict]:
    """通用 jsonl：每行一条，字段名和 FIELDS 对齐即可。"""
    rows = [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines()
            if l.strip()]
    merge_evidence(rows, Path(path).with_name("evidence.jsonl"))
    return [{k: r.get(k) for k in FIELDS} | {"_raw": r} for r in rows]


LOADERS = {"voice_run": from_voice_run, "jsonl": from_jsonl}


def load(source: str, path: Path) -> list[dict]:
    if source == "auto":
        source = "voice_run" if (Path(path) / "turns.jsonl").exists() else "jsonl"
    return LOADERS[source](Path(path))


def ok(t: dict) -> bool:
    return (t.get("http_status") in (200, None)
            and bool(str(t.get("raw_answer") or "").strip())
            and not t.get("error"))
