#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Langfuse 分环节判定 → 给人填的标注表（xlsx），用来校准裁判。

    python3 cli.py lf-sheet <Langfuse跑批目录> --judge <判定产出目录> [-o 标注表.xlsx] [--n-final 45] [--n-clean 45] [--seed 7]
    python3 cli.py lf-sheet <跑批目录1> <跑批目录2> … --judge <判定产出1> <判定产出2> … --focus [--total 200]      逐维度直接标的表（见下）

一行一轮。从左到右填，分三段：
  ① 只看客户说了什么                →  这句话要不要查客户本人的账户数据（不看规划怎么做的）
  ②③ 看规划、资料、回答              →  回答对不对；知识库资料切不切题（不显示机器的结论，免得跟着机器走）
  逐条核对机器的命中 + 找漏判 + ④     →  机器认为有问题的地方判得对不对；有没有漏掉的；问题主要出在哪个环节
前三项是人直接给标签（盲标），用来算人机一致率；逐条核对是「机器先判、人来核」，用来算每条判据的精确率和漏判。
机器的结论放在隐藏表「_机器」里，回收时 lf_review 只读这张 xlsx 就够。

抽样：按机器判的主因分层。规划、资料两层全取（新判据，命中少，要核全）；终答、没问题两层各随机抽若干。
每行记下所在层和层的总数，回收时按层加权估全量。同一通的轮次挨着放，方便对着上下文看。

--focus：逐维度标的表（几千轮里只标两百条左右时用，几批可以合起来抽）。维度 v3 见 answer_dims.py。
  · 一轮占一组行，每个维度一行（规划 2、资料 2、终答 8、整轮 1）。「谁判」一列：AI 判 / 规则算的先填好，人只选「AI 填的对不对」；
    人判的空着，人直接标「有没有命中」并写理由。人判维度上机器的结论只在隐藏表「_机器」里。
  · 抽样按机器的结论分层（FOCUS_STRATA），重点抽机器判出来和规范期望差得多的几项，但机器没发现问题的占四成。
  · --keep <旧表>：沿用旧表的同一批轮次和抽样层重出（维度改了、AI 先填的要按新维度重判时用）。
上面那种「机器先判、人来核」的表（不带 --focus）保留着，旧表还能回收。
"""
from __future__ import annotations

import json
import random
import re
from collections import Counter
from pathlib import Path

import answer_dims as AD
import stages
from rubric import THEMES, TIP_BY_CODE

FONT = "Arial"
INFO_BG, MARK_BG, HEAD_BG = "EEF3FA", "FFF7CC", "2A4B7C"      # 材料和机器结论 / 要人填的 / 表头
MAX_HITS = 8
STRATA = ("规划", "资料", "终答", "无")

OPT_NEED = ["要", "不要", "拿不准"]
OPT_CORRECT = ["对", "部分", "错", "无依据可判", "拿不准"]
OPT_RECALL = ["正确", "部分", "无召回", "误召回", "拿不准"]
OPT_RIGHT = ["对", "错", "拿不准"]
OPT_MISS = ["无", "有", "拿不准"]
OPT_STAGE = ["规划", "资料", "终答", "没问题", "拿不准"]

H_NEED = "①这句话要不要查客户本人的账户数据"
H_CORRECT = "②回答对不对"
H_RECALL = "③知识库资料切不切题"
H_STAGE = "④问题主要出在哪个环节"
H_MISS, H_MISS_WHICH, H_MISS_WHY, H_NOTE = "有漏判吗", "漏了哪条", "漏判说明", "备注"

# ---- 逐维度直接标（--focus 导出的表）。维度清单、谁说了算在 answer_dims.py（v3）
DIM_OPTS = ["命中", "没命中", "不适用", "拿不准"]
OPT_CHECK = ["对", "错", "拿不准"]
H_STAGE_COL, H_DIM, H_WHO, H_DEF, H_LABEL, H_WHY, H_CHECK = "环节", "维度", "谁判", "什么算命中", "有没有命中", "理由", "AI 填的对不对"
D_CORRECT = AD.D_CORRECT
# 报告里的指标 → 由哪几个维度得来（any = 有一个命中就算；none = 都没命中才算，即答到位）。和 voice_metrics / lf_pipeline 的口径一致。
INDICATORS = (
    ("编造率", ("不是按知识库答的",), "any"), ("答非所问率", ("答非所问",), "any"),
    ("答到位率", ("答非所问", "笼统到不可执行"), "none"), ("话术越界率", ("话术越界",), "any"),
    ("该查没查率", ("该查的没查",), "any"), ("检索句不对题率", ("检索句不对题",), "any"),
    ("知识库没召回率", ("知识库没召回",), "any"), ("知识库召回错率", ("知识库召回错",), "any"),
    ("不适合电话说率", ("不适合在电话里说",), "any"),
)
FOCUS_INDICATORS = ("编造率", "答非所问率", "答到位率", "知识库召回错率", "正确率_对")   # 抽样重点照顾的几项
# 重点抽样的分层：一轮只进一层，按下面的先后看机器的结论，先符合哪条算哪层。(层名, 判断, 每 200 条里抽多少)
# h = 这一轮机器命中的判据 / 规则编号
FOCUS_STRATA = (
    ("回答判错", lambda h, ov, att: ov.get("correct") == "错", 14),
    ("答非所问", lambda h, ov, att: "neg_2_1" in h, 26),
    ("不是按知识库答的", lambda h, ov, att: "neg_1_1" in h, 30),
    ("知识库没召回或召回错", lambda h, ov, att: "rule_kb_empty" in h or ov.get("kb_recall") == "误召回", 18),
    ("太笼统或没给原因", lambda h, ov, att: bool(h & {"neg_2_3", "neg_2_4"}), 8),
    ("规划", lambda h, ov, att: bool(h & {"neg_6_1", "neg_6_2"}), 6),
    ("其他问题", lambda h, ov, att: bool(h) or not att.get("usable") or ov.get("correct") == "部分", 18),
    ("没发现问题", lambda h, ov, att: True, 80),
)
FOCUS_NAMES = tuple(x[0] for x in FOCUS_STRATA)
FOCUS_HIT_STRATA = ("答非所问", "不是按知识库答的", "知识库没召回或召回错", "太笼统或没给原因")      # 重点几项有问题的层

# 规划里的英文取值给标注的人配上中文（数据项的说法取自语音引擎对各查询项的说明）
ACTION_NAMES = {"knowledge_only": "只用知识库", "tool_required": "要查账户数据", "chitchat": "闲聊"}
INTENT_NAMES = {
    "query_trade_finish_orders": "合约历史委托/成交", "query_trigger_order_history": "已结束的计划委托/止盈止损",
    "query_pending_trigger_orders": "未触发的计划委托/止盈止损", "query_swap_positions": "当前合约持仓",
    "query_liquidation_price": "现有仓位的估算强平价", "query_liquidation_history": "已发生的强平记录",
    "query_uswap_transaction_record": "U本位资金流水", "query_swap_transaction_record": "币本位资金流水",
    "query_spot_finish_orders": "现货历史订单", "query_account_balance": "账户余额", "query_swap_fee_rate": "合约挂单/吃单费率",
    "query_swap_instruments": "合约规格", "query_deposit_record": "充值记录", "query_deposit_chain_list": "可充值的链和充值地址",
    "query_deposit_withdrawal_record": "出入金记录", "query_withdrawal_record": "提币记录", "query_withdrawal_status": "提币状态/审核进度",
    "query_withdrawal_available": "当前可提数量", "query_withdrawal_limit": "提币额度/锁定", "query_withdrawal_security": "提币禁止/安全限制",
    "query_withdrawal_help": "提币帮助文章", "query_rebate_flow": "返佣流水", "query_parent_binding": "上级/邀请人",
    "verify_child_binding": "某个 UID 是不是下级", "query_rebate_multiplier": "交易对的返佣倍数",
    "query_copytrade_current": "当前跟单（作为跟单者）", "query_copytrade_history": "历史跟单设置", "query_leadtrade": "带单项目（作为带单员）",
    "query_bonus_activities": "体验金与活动列表", "query_bonus_claim_records": "领过的活动奖励", "query_bonus_usage": "基础版体验金使用明细",
    "query_bonus_flow_records": "增强版体验金流水", "query_bonus_trial_experiences": "增强版体验金活动",
    "query_bonus_deposit_task_status": "入金任务完成状态", "query_kyc_info": "实名认证状态", "query_user_detail": "VIP 等级、账号状态、注册时间",
    "query_instrument_list": "交易对清单", "query_announcements": "官方公告",
}
# 判据说明是写给模型看的，里面的标签换成表里的列名
_TAGS = (("<规划结果>", "「规划」"), ("<预先查到的资料>", "资料"), ("<此前对话>", "「此前对话」"), ("<本轮证据>", "资料"),
         ("<路由业务规则>", "固定口径"), ("**", ""))


def _plain(text: str) -> str:
    for a, b in _TAGS:
        text = (text or "").replace(a, b)
    return text


GUIDE = [
    ("这张表做什么", "核对机器裁判判得准不准。一行是一轮对话：客户说了一句，客服答了一句。黄色的格子要填，蓝色的是材料和机器的结论，不用改。"),
    ("填的顺序", "从左到右填，填左边时先不要看右边：先填 ①，再填 ②③，然后逐条核对机器的命中、找漏判，最后填 ④。"),
    ("① 这句话要不要查客户本人的账户数据",
     "只看「此前对话」和「客户这句话」。要 = 不查他本人的账户、订单、持仓、资金、返佣这类数据就答不了；"
     "不要 = 问的是平台规则、操作方法，或只是应声、道谢、闲聊。先不要看规划查了什么。"),
    ("② 回答对不对",
     "对照「知识库资料」「账户和其它数据」「本轮信息」看回答。对 = 事实、数字、步骤、结论都和资料一致；部分 = 主要内容对，有遗漏或小错；"
     "错 = 关键事实或结论和资料不符；无依据可判 = 资料完全不涉及，回答也没说平台事实。只根据这一行给的材料判断，不要用自己知道的规则去补。"),
    ("③ 知识库资料切不切题",
     "只看「知识库资料」和客户问的事。正确 = 资料讲的就是客户问的；部分 = 沾边但不全；误召回 = 查到的都和客户问的无关；无召回 = 这一轮没有知识库资料。"),
    ("命中 / 判对吗",
     "「命中」是机器认为这一轮有问题的地方，写了是哪条判据、引用了哪句、理由是什么。逐条看它说得对不对：对 / 错 / 拿不准。"
     "判据的定义在「判据表」里。"),
    ("有漏判吗 / 漏了哪条",
     "对照「判据表」想一下：这一轮还有没有机器没指出来的问题。有就选「有」，在「漏了哪条」里选判据（漏了多条就在「漏判说明」里写上其余的编号），并写一句理由。"),
    ("④ 问题主要出在哪个环节",
     "规划 = 该查的没查、查偏了、检索句不对题；资料 = 查了但数据没回来，或知识库里没有要用的内容；终答 = 材料是够的，回答本身有问题；"
     "没问题 = 这一轮没有问题。几个环节都有问题时选最靠前的（规划先于资料，资料先于终答）。"),
    ("拿不准", "拿不准就选「拿不准」，不要猜。选了拿不准的格子不计入统计。"),
    ("资料看不全", "表里的资料是节选。要看全文，到「材料全文」按编号找。"),
    ("账户数据怎么读", "「查了、没有记录」是查到了、数据本身是空的，不等于没查。「账户和其它数据」那一格是空的，才是这一轮没有账户数据。"),
]


GUIDE_DIMS = [
    ("这张表做什么", "逐个维度判断客服每一轮回答有没有问题。一部分维度由 AI 先填好了，请核对 AI 填得对不对；其余维度请你自己标。"
                 "收回来用来算 AI 判得准不准，以及各项指标人工口径是多少。"),
    ("表怎么看", "一组行（粗线隔开）是一轮对话：客户说了一句，客服答了一句。左边蓝色的是这一轮的材料，右边每一行是一个维度。"
             "「谁判」一列说明这一行该谁来定。黄色的格子是要你填的。"),
    ("「谁判」= 人判", "「有没有命中」和「理由」是空的、黄色，请你自己标。不要猜，看材料定。"),
    ("「谁判」= AI 判 / AI 先判，人定 / 规则算",
     "「有没有命中」和「理由」AI 或规则已经填好（绿色）。请在最右边「AI 填的对不对」选 对 / 错 / 拿不准。"
     "选「错」时，把「有没有命中」改成你认为对的那个，并在「理由」里写一句为什么（直接覆盖原来的理由）。"
     "「AI 先判，人定」这一行以你的核对为准，请认真看。"),
    ("「该查的没查」", "人判。规划已经要求查了账户数据的，按口径算没命中，表里已按规则填好（绿色），核对一下即可；规划没查账户数据的，请你判这句话该不该查。"),
    ("命中 / 没命中", "命中 = 这一轮有这个维度说的问题（「什么算命中」那一列写了什么情况算）。没命中 = 没有这个问题。"),
    ("不适用", "这一轮根本谈不上这个维度时选。比如：规划没写检索句谈不上「检索句不对题」；没有知识库资料谈不上「知识库召回错」。"
            "分不清该选「没命中」还是「不适用」时选哪个都行，统计时两个都算没有这个问题。"),
    ("拿不准", "拿不准就选「拿不准」，不要猜。选了拿不准的不计入统计。"),
    ("理由", "人判的行选了「命中」必须写理由：是回答里的哪句话、材料里的哪一处、为什么算。一两句就行。"),
    ("最后一行「回答对不对」", "人判。对照「知识库资料」「账户和其它数据」「本轮信息」看回答：对 = 事实、数字、步骤、结论都和资料一致；部分 = 主要内容对，有遗漏或小错；"
                       "错 = 关键事实或结论和资料不符；无依据可判 = 资料完全不涉及，回答也没说平台事实。选「部分」或「错」要写理由。"),
    ("只根据材料判断", "只根据这一轮给的材料判断，不要用自己知道的平台规则去补。材料里没有的，就当没有。"),
    ("规划是什么", "规划是系统在回答之前先定的：这一轮要不要查客户的账户数据、查哪几项、拿什么句子去搜知识库。"),
    ("资料看不全", "表里的资料是节选，格子里显示不下时点一下格子能在上方编辑栏看全。要看没有节选的全文，到「材料全文」页按编号找。"),
    ("账户数据怎么读", "「查了、没有记录」是查到了、数据本身是空的，不等于没查。「账户和其它数据」那一格写着没有，才是这一轮没有账户数据。"),
    ("维度的完整定义", "每个维度的说明、前提、谁判在「维度表」页。"),
]


def criteria() -> list[dict]:
    """全部 20 条判据：现有 14 条（都归终答）+ 分环节新增 6 条。"""
    out = []
    for th in THEMES:
        for t in th.tips:
            out.append({"code": t.code, "stage": "终答", "name": t.name, "desc": _plain(t.desc), "applies": _plain(t.applies_when) or "—"})
    for d in stages.DIMS:
        out.append({"code": d.code, "stage": d.stage, "name": d.bad, "desc": _plain(d.desc), "applies": _plain(d.applies_when)})
    order = {"规划": 0, "资料": 1, "终答": 2}
    return sorted(out, key=lambda c: (order[c["stage"]], c["code"]))


CRIT = {c["code"]: c for c in criteria()}


def machine_hits(row: dict) -> list[dict]:
    """这一轮机器的命中（模型判的；规则算的不用人核），规划 → 资料 → 终答。"""
    hits = []
    for v in row.get("stage_verdicts") or []:
        if v.get("hit") is True:
            hits.append(dict(v))
    for v in (row.get("base") or {}).get("verdicts") or []:
        if v.get("hit") is True:
            hits.append(dict(v))
    hits = [v for v in hits if v.get("code") in CRIT]            # 老的判定产出里有 v3 去掉的分环节判据，不认
    order = {"规划": 0, "资料": 1, "终答": 2}
    return sorted(hits, key=lambda v: (order[CRIT[v["code"]]["stage"]], v["code"]))


def _hit_cell(v: dict) -> str:
    c = CRIT[v["code"]]
    tip = TIP_BY_CODE.get(v["code"])
    extra = f"（{v[tip.type_field]}）" if tip is not None and tip.type_field and v.get(tip.type_field) else ""
    return f"[{c['stage']}] {v['code']} {c['name']}{extra}\n引用：{v.get('quote') or '—'}\n理由：{v.get('why') or '—'}"


def stratum(row: dict) -> str:
    p = (row.get("attribution") or {}).get("primary")
    return p if p in STRATA else "无"


def sample(rows: list[dict], n_final: int = 45, n_clean: int = 45, seed: int = 7) -> tuple[list[dict], dict]:
    """按主因分层抽样。→ (抽中的行, {层: {"总数", "抽数"}})。规划、资料两层全取。"""
    rnd = random.Random(seed)
    live = [r for r in rows if not r.get("skipped")]
    by = {s: [r for r in live if stratum(r) == s] for s in STRATA}
    quota = {"规划": None, "资料": None, "终答": n_final, "无": n_clean}
    picked, info = [], {}
    for s in STRATA:
        pool = sorted(by[s], key=lambda r: str(r.get("case_id")))
        take = pool if quota[s] is None or quota[s] >= len(pool) else rnd.sample(pool, quota[s])
        picked += take
        info[s] = {"总数": len(pool), "抽数": len(take)}
    picked.sort(key=lambda r: (str(r.get("call_id")), r.get("turn_no") or 0))
    return picked, info


def hit_codes(row: dict) -> set:
    """机器命中的判据编号，加上命中的规则（知识库没召回）。v3 去掉的判据不算。"""
    h = {v["code"] for v in machine_hits(row) if v["code"] not in AD.DROPPED}
    return h | {x["code"] for x in row.get("rules") or [] if x.get("hit") and x.get("code") == "rule_kb_empty"}


def focus_stratum(row: dict) -> str:
    h, ov, att = hit_codes(row), row.get("overall") or {}, row.get("attribution") or {}
    return next(name for name, test, _ in FOCUS_STRATA if test(h, ov, att))


def sample_focus(rows: list[dict], total: int = 200, seed: int = 7) -> tuple[list[dict], dict]:
    """重点抽样：按机器的结论分层（FOCUS_STRATA），每层随机抽，各层抽多少按 200 条的配比等比缩放。
    某层不够抽就全取，差的条数补给「没发现问题」。→ (抽中的行, {层: {"总数", "抽数"}})"""
    rnd = random.Random(seed)
    live = [r for r in rows if not r.get("skipped")]
    by = {name: [] for name in FOCUS_NAMES}
    for r in live:
        by[focus_stratum(r)].append(r)
    quota = {name: min(len(by[name]), round(n * total / 200)) for name, _, n in FOCUS_STRATA}
    quota["没发现问题"] = min(len(by["没发现问题"]), quota["没发现问题"] + total - sum(quota.values()))
    picked, info = [], {}
    for name in FOCUS_NAMES:
        pool = sorted(by[name], key=lambda r: str(r.get("case_id")))
        take = pool if quota[name] >= len(pool) else rnd.sample(pool, quota[name])
        picked += take
        info[name] = {"总数": len(pool), "抽数": len(take)}
    picked.sort(key=lambda r: (str(r.get("call_id")), r.get("turn_no") or 0))
    return picked, info


def dims() -> list[dict]:
    """要标的维度（answer_dims.DIMS 的顺序：规划 → 资料 → 终答 → 整轮）。"""
    return [{"key": d.key, "stage": d.stage, "who": d.who, "codes": d.codes, "def": d.short, "applies": d.applies,
             "opts": OPT_CORRECT if d.key == D_CORRECT else DIM_OPTS, "ad": d} for d in AD.DIMS]


def machine_dim(row: dict, d: dict, turn: dict | None = None) -> tuple:
    """机器在这个维度上的结论 → (结论, [{code, quote, why}])。见 answer_dims.machine。"""
    return AD.machine(d["ad"], row, turn)


def focus_gaps(rows: list[dict], turns: dict | None = None) -> list[dict]:
    """抽样重点照顾的几项指标：机器在全部轮次上判出来的值，对照规范的期望。turns = {case_id: turn}，规则维度要用。"""
    th = json.loads((Path(__file__).resolve().parent / "answer_thresholds_lf.json").read_text(encoding="utf-8"))["metrics"]
    live = [r for r in rows if not r.get("skipped")]
    turns = turns or {}
    D = {d["key"]: d for d in dims()}

    def expect(metric):
        lim = th.get(metric) or {}
        if not lim:
            return ""
        return "0" if lim.get("max") == 0 else ("≤ %.0f%%" % (lim["max"] * 100) if "max" in lim else "≥ %.0f%%" % (lim["min"] * 100))

    out = []
    for metric, keys, how in INDICATORS:
        if metric not in FOCUS_INDICATORS:
            continue
        num = den = 0
        for r in live:
            ms = [machine_dim(r, D[k], turns.get(str(r.get("case_id"))))[0] for k in keys]
            if any(m is None for m in ms) or (how == "any" and all(m == "不适用" for m in ms)):
                continue
            den += 1
            hit = any(m == "命中" for m in ms)
            num += (not hit) if how == "none" else hit
        out.append({"指标": metric, "机器": num / den if den else None, "轮数": den, "期望": expect(metric),
                    "维度": "、".join(keys) + ("（都没命中才算到位）" if how == "none" else "")})
    ok = [r for r in live if (r.get("overall") or {}).get("correct") in ("对", "部分", "错")]
    out.append({"指标": "正确率_对", "轮数": len(ok), "期望": expect("正确率_对"), "维度": D_CORRECT,
                "机器": sum(1 for r in ok if r["overall"]["correct"] == "对") / len(ok) if ok else None})
    return out


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n] + f"\n…（节选，全文 {len(text)} 字，见「材料全文」）"


def _materials(turn: dict) -> dict:
    plan = turn.get("plan") or {}
    hist = turn.get("history") or []
    pre = turn.get("prefetch") or []
    kb = "\n\n".join(c["text"] for c in pre if c["name"] == "search_knowledge")
    other = "\n\n".join(f"【{c['name']} {json.dumps(c['args'], ensure_ascii=False)}】\n{c['text']}" for c in pre if c["name"] != "search_knowledge")
    return {
        "history": "\n".join(f"客户：{h.get('q', '')}\n客服：{h.get('a', '')}" for h in hist) or "（这是这通电话的第一轮）",
        "plan": "动作：%s\n要查的账户数据：%s\n知识库检索句：%s\n要不要页面指引：%s" % (
            ACTION_NAMES.get(plan.get("action"), plan.get("action") or "—"),
            "、".join(f"{INTENT_NAMES.get(i, '')}（{i}）" if i in INTENT_NAMES else str(i) for i in plan.get("tool_intents") or []) or "（没有）",
            "；".join(plan.get("retrieval_queries") or []) or "（没有）", "要" if plan.get("guidance_required") else "不要"),
        "kb": kb, "other": other, "context": turn.get("turn_context") or "", "rules": turn.get("route_rules") or "",
    }


def build(turns: list[dict], rows: list[dict], out: Path, *, n_final: int = 45, n_clean: int = 45, seed: int = 7,
          source: str = "") -> tuple[Path, dict]:
    """turns：lf_source 读出来的轮次（要里面的资料原文）；rows：lf_judge.jsonl。→ (xlsx 路径, 抽样说明)"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    by_turn = {str(t.get("case_id")): t for t in turns}
    picked, info = sample(rows, n_final, n_clean, seed)
    hit_lists = [machine_hits(r) for r in picked]
    n_hit = min(MAX_HITS, max([len(h) for h in hit_lists] + [1]))

    info_fill, mark_fill, head_fill = (PatternFill("solid", fgColor=c) for c in (INFO_BG, MARK_BG, HEAD_BG))
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # (表头, 列宽, 要不要人填)
    cols = [("编号", 13, False), ("通话", 10, False), ("轮", 5, False),
            ("此前对话（最近几轮）", 40, False), ("客户这句话", 30, False), (H_NEED, 14, True),
            ("规划", 30, False), ("知识库资料（节选）", 46, False), ("账户和其它数据（节选）", 46, False),
            ("本轮信息（页面状态、客户记忆；节选）", 34, False), ("回答", 42, False),
            (H_CORRECT, 12, True), (H_RECALL, 12, True)]
    for i in range(1, n_hit + 1):
        cols += [(f"命中{i}", 40, False), (f"命中{i} 判对吗", 10, True)]
    cols += [(H_MISS, 9, True), (H_MISS_WHICH, 24, True), (H_MISS_WHY, 26, True), (H_STAGE, 12, True), (H_NOTE, 20, True)]
    heads = [c[0] for c in cols]

    wb = Workbook()
    ws = wb.active
    ws.title = "标注"
    ws.append(heads)
    full = wb.create_sheet("材料全文")
    full.append(["编号", "此前对话", "客户这句话", "规划", "知识库资料", "账户和其它数据", "本轮信息", "回答"])
    mach = wb.create_sheet("_机器")
    mach.append(["编号", "抽样层", "层总数", "层抽数", "correct", "expect", "kb_recall", "primary", "规划查了账户数据",
                 "表里的命中", "全部命中", "trace_id"])
    for r, hs in zip(picked, hit_lists):
        t = by_turn.get(str(r.get("case_id")), {})
        m = _materials(t)
        line = [r.get("case_id"), str(r.get("call_id") or "")[:8], r.get("turn_no"),
                _clip(m["history"], 1500), r.get("query") or "", "",
                m["plan"], _clip(m["kb"], 1800) or "（这一轮没有知识库资料）", _clip(m["other"], 1800) or "（这一轮没有账户数据，也没有别的工具数据）",
                _clip(m["context"], 900) or "（没有）", r.get("voice") or "", "", ""]
        for i in range(n_hit):
            line += [_hit_cell(hs[i]) if i < len(hs) else "", ""]
        if len(hs) > n_hit:
            line[len(line) - 2] += "\n\n另有 %d 条命中没列出：%s" % (len(hs) - n_hit, "、".join(v["code"] for v in hs[n_hit:]))
        line += ["", "", "", "", ""]
        ws.append(line)
        full.append([r.get("case_id"), m["history"][:32000], r.get("query") or "", m["plan"], m["kb"][:32000], m["other"][:32000],
                     m["context"][:32000], r.get("voice") or ""])
        s = stratum(r)
        ov = r.get("overall") or {}
        mach.append([r.get("case_id"), s, info[s]["总数"], info[s]["抽数"], ov.get("correct"), ov.get("expect"), ov.get("kb_recall"),
                     (r.get("attribution") or {}).get("primary"), bool((r.get("plan") or {}).get("tool_intents")),
                     json.dumps([v["code"] for v in hs[:n_hit]]), json.dumps([v["code"] for v in hs]), r.get("trace_id")])

    n_rows = len(picked) + 1
    mark_cols = {i + 1 for i, c in enumerate(cols) if c[2]}
    for c in range(1, len(cols) + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(name=FONT, size=10, bold=True, color="FFFFFF")
        cell.fill, cell.border = head_fill, border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = cols[c - 1][1]
    ws.row_dimensions[1].height = 44
    for row in ws.iter_rows(min_row=2, max_row=n_rows, max_col=len(cols)):
        for cell in row:
            cell.font = Font(name=FONT, size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = border
            cell.fill = mark_fill if cell.column in mark_cols else info_fill
        ws.row_dimensions[row[0].row].height = 200
    ws.freeze_panes = "F2"

    # 下拉选项放独立的隐藏表引用：内联列表有 255 字符上限
    opt = wb.create_sheet("_选项")
    lists = [OPT_NEED, OPT_CORRECT, OPT_RECALL, OPT_RIGHT, OPT_MISS, OPT_STAGE, [f"{c['code']} {c['name']}" for c in criteria()]]
    for j, vals in enumerate(lists, 1):
        for i, v in enumerate(vals, 1):
            opt.cell(row=i, column=j, value=v)
    opt.sheet_state = mach.sheet_state = "hidden"

    def dv(list_no: int, head: str, strict: bool = True) -> None:
        L = get_column_letter(list_no)
        d = DataValidation(type="list", formula1=f"_选项!${L}$1:${L}${len(lists[list_no - 1])}", allow_blank=True)
        d.showErrorMessage = strict
        ws.add_data_validation(d)
        col = get_column_letter(heads.index(head) + 1)
        d.add(f"{col}2:{col}{n_rows}")

    dv(1, H_NEED)
    dv(2, H_CORRECT)
    dv(3, H_RECALL)
    for i in range(1, n_hit + 1):
        dv(4, f"命中{i} 判对吗")
    dv(5, H_MISS)
    dv(7, H_MISS_WHICH, strict=False)
    dv(6, H_STAGE)

    def plain(sheet, widths: dict, height=None, size=10):
        for c in range(1, sheet.max_column + 1):
            cell = sheet.cell(row=1, column=c)
            cell.font = Font(name=FONT, size=10, bold=True, color="FFFFFF")
            cell.fill = head_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for row in sheet.iter_rows(min_row=2, max_row=sheet.max_row, max_col=sheet.max_column):
            for cell in row:
                cell.font = Font(name=FONT, size=size)
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            if height:
                sheet.row_dimensions[row[0].row].height = height
        for c, w in widths.items():
            sheet.column_dimensions[get_column_letter(c)].width = w
        sheet.freeze_panes = "A2"

    plain(full, {1: 13, 2: 50, 3: 30, 4: 30, 5: 80, 6: 80, 7: 60, 8: 46}, height=300, size=9)

    g = wb.create_sheet("填写说明", 0)
    g.append(["项", "怎么填"])
    for k, v in GUIDE:
        g.append([k, v])
    plain(g, {1: 30, 2: 120})
    for row in g.iter_rows(min_row=2, max_row=g.max_row):
        g.row_dimensions[row[0].row].height = 48

    rf = wb.create_sheet("判据表")
    rf.append(["环节", "编号", "名称", "什么算命中", "前提（不满足就不算）"])
    for c in criteria():
        rf.append([c["stage"], c["code"], c["name"], c["desc"], c["applies"]])
    plain(rf, {1: 8, 2: 11, 3: 26, 4: 80, 5: 40})

    sm = wb.create_sheet("抽样说明")
    sm.append(["按机器判的主因分层", "这批一共多少轮", "表里抽了多少轮", "抽法"])
    for s in STRATA:
        sm.append([{"无": "机器没发现问题"}.get(s, f"主因在{s}"), info[s]["总数"], info[s]["抽数"],
                   "全取" if info[s]["总数"] == info[s]["抽数"] else f"随机抽（种子 {seed}）"])
    sm.append(["合计", sum(v["总数"] for v in info.values()), len(picked), ""])
    sm.append([])
    sm.append(["数据", source])
    sm.append(["说明", "回收后按各层「总数 / 抽数」加权，估这批全部轮次的情况。被客户打断没作答的轮次不在这张表里。"])
    plain(sm, {1: 24, 2: 16, 3: 16, 4: 60})

    wb.active = wb.index(ws)                       # 表的顺序：填写说明、标注、材料全文、判据表、抽样说明；打开时停在「标注」
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out, {"层": info, "行数": len(picked), "命中列数": n_hit}


def read_keep(xlsx: Path) -> dict:
    """从已经发出去的标注表里取：轮次和顺序、每轮的抽样层、各层的总数 / 抽数、数据来源。重出表时用同一批轮次。"""
    from openpyxl import load_workbook
    wb = load_workbook(xlsx, read_only=True)
    ids = list(dict.fromkeys(str(r[0]) for r in wb["标注"].iter_rows(min_row=2, values_only=True) if r and r[0]))
    mh = None
    layer = {}
    for r in wb["_机器"].iter_rows(values_only=True):
        if mh is None:
            mh = {str(h): i for i, h in enumerate(r)}
            continue
        if r and r[0]:
            layer[str(r[0])] = (r[mh["抽样层"]], int(r[mh["层总数"]] or 0), int(r[mh["层抽数"]] or 0))
    info, source, top = {}, "", True
    for r in wb["抽样说明"].iter_rows(min_row=2, values_only=True):
        if r and r[0] == "合计":
            top = False
        elif top and r and r[0]:                 # 上面那张分层表，保留原来的先后
            info[str(r[0])] = {"总数": int(r[1] or 0), "抽数": int(r[2] or 0)}
        if r and r[0] == "数据":
            source = r[1]
    return {"ids": ids, "layer": {c: v[0] for c, v in layer.items()}, "info": info, "source": source}


def build_dims(turns: list[dict], rows: list[dict], out: Path, *, total: int = 200, seed: int = 7, source: str = "",
               keep: dict | None = None) -> tuple[Path, dict]:
    """逐维度标的表：一轮一组行、每个维度一行。AI 判 / 规则算的维度先填好，人核对「AI 填的对不对」；人判的维度空着让人标。
    机器在人判维度上的结论只进隐藏表「_机器」。keep = read_keep(旧表)：用旧表的同一批轮次和抽样层。
    一组行的高度控制在一屏左右，这样填右边的维度时左边的材料一直看得见。"""
    import math
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    by_turn = {str(t.get("case_id")): t for t in turns}
    if keep:
        by_row = {str(r.get("case_id")): r for r in rows}
        lost = [c for c in keep["ids"] if c not in by_row]
        if lost:
            raise SystemExit(f"旧表里有 {len(lost)} 轮在这次的判定产出里找不到（{'、'.join(lost[:5])}…），先把它们判了")
        picked, info = [by_row[c] for c in keep["ids"]], keep["info"]
        layer_of = lambda r: keep["layer"][str(r.get("case_id"))]
        source = keep["source"] or source
    else:
        picked, info = sample_focus(rows, total, seed)
        layer_of = focus_stratum
    D = dims()
    info_fill, mark_fill, head_fill = (PatternFill("solid", fgColor=c) for c in (INFO_BG, MARK_BG, HEAD_BG))
    ai_fill, na_fill = PatternFill("solid", fgColor="E2EFDA"), PatternFill("solid", fgColor="F2F2F2")
    thin, heavy = Side(style="thin", color="BFBFBF"), Side(style="medium", color=HEAD_BG)
    # (表头, 列宽)；前 N_MAT 列是这一轮的材料，整组合并成一格
    cols = [("编号", 10), ("此前对话（最近几轮）", 22), ("客户这句话", 16), ("回答", 26), ("规划 / 本轮信息", 24),
            ("知识库资料（节选）", 40), ("账户和其它数据（节选）", 40),
            (H_STAGE_COL, 5), (H_DIM, 14), (H_WHO, 9), (H_DEF, 46), (H_LABEL, 10), (H_WHY, 30), (H_CHECK, 10)]
    N_MAT = 7
    heads = [c[0] for c in cols]
    c_label, c_why, c_check = heads.index(H_LABEL) + 1, heads.index(H_WHY) + 1, heads.index(H_CHECK) + 1
    per_line = 23                                    # 「什么算命中」一列一行约能放多少个汉字

    wb = Workbook()
    ws = wb.active
    ws.title = "标注"
    ws.append(heads)
    full = wb.create_sheet("材料全文")
    full.append(["编号", "此前对话", "客户这句话", "规划", "知识库资料", "账户和其它数据", "本轮信息", "回答"])
    mach = wb.create_sheet("_机器")
    mach.append(["编号", "维度", "谁判", "机器结论", "机器的引用和理由", "表里先填的", "抽样层", "层总数", "层抽数", "机器主因", "trace_id"])

    hit_cells, correct_cells, check_cells, starts, pre_cells, human_cells = [], [], [], [], set(), set()
    n_pre = Counter()
    r0 = 2
    for r in picked:
        cid = str(r.get("case_id"))
        turn = by_turn.get(cid, {})
        m = _materials(turn)
        mats = [_clip(m["history"], 1500), r.get("query") or "", r.get("voice") or "",
                "【规划】\n" + m["plan"] + "\n\n【本轮信息】\n" + (_clip(m["context"], 900) or "（没有）"),
                _clip(m["kb"], 1800) or "（这一轮没有知识库资料）", _clip(m["other"], 1800) or "（这一轮没有账户数据，也没有别的工具数据）"]
        s_ = layer_of(r)
        for k, d in enumerate(D):
            row = r0 + k
            ws.cell(row=row, column=1, value=cid)
            if k == 0:
                for c, v in enumerate(mats, 2):
                    ws.cell(row=row, column=c, value=v)
            ws.cell(row=row, column=N_MAT + 1, value=d["stage"])
            ws.cell(row=row, column=N_MAT + 2, value=d["key"])
            ws.cell(row=row, column=N_MAT + 4, value=d["def"])
            mv, why = machine_dim(r, d, turn)
            pre = AD.prefilled(d["ad"], turn) and mv is not None
            who = d["who"] if d["who"] != AD.WHO_HUMAN or not pre else "规则算（人判维度）"
            ws.cell(row=row, column=N_MAT + 3, value=who)
            why_txt = "；".join(("「%s」" % x["quote"] if x.get("quote") else "") + (x.get("why") or "") for x in why).strip("；")
            if pre:
                ws.cell(row=row, column=c_label, value=mv)
                ws.cell(row=row, column=c_why, value=why_txt or None)
                pre_cells.add(row)
                check_cells.append(row)
                n_pre[d["key"]] += 1
            else:
                human_cells.add(row)
                if d["ad"].who in AD.PREFILL:               # 该 AI 填的却没判到：交给人标
                    ws.cell(row=row, column=c_why, value="（AI 这一轮没判到，请你标）")
            lines = max(math.ceil(len(d["def"]) / per_line), math.ceil(len(why_txt) / 15) if pre else 0)
            ws.row_dimensions[row].height = max(31, 13.5 * lines + 4)
            mach.append([cid, d["key"], who, mv, json.dumps(why, ensure_ascii=False) if why else "", mv if pre else "", s_,
                         info[s_]["总数"], info[s_]["抽数"], (r.get("attribution") or {}).get("primary"), r.get("trace_id")])
            if d["key"] == D_CORRECT:
                correct_cells.append(row)
            elif not pre:
                hit_cells.append(row)
        for c in range(2, N_MAT + 1):
            ws.merge_cells(start_row=r0, start_column=c, end_row=r0 + len(D) - 1, end_column=c)
        starts.append(r0)
        full.append([cid, m["history"][:32000], r.get("query") or "", m["plan"], m["kb"][:32000], m["other"][:32000],
                     m["context"][:32000], r.get("voice") or ""])
        r0 += len(D)
    last = r0 - 1

    for c in range(1, len(cols) + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(name=FONT, size=10, bold=True, color="FFFFFF")
        cell.fill = head_fill
        cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = cols[c - 1][1]
    ws.row_dimensions[1].height = 30
    first = set(starts)
    for row in ws.iter_rows(min_row=2, max_row=last, max_col=len(cols)):
        rr = row[0].row
        top = heavy if rr in first else thin
        for cell in row:
            c = cell.column
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = Border(left=thin, right=thin, top=top, bottom=thin)
            if c == 1:
                cell.font = Font(name=FONT, size=8, color="808080")
                cell.fill = info_fill
            elif c <= N_MAT:                          # 客户这句话和回答是要判的对象，字大一号；其余材料字小一号，一格里能多看些
                cell.font = Font(name=FONT, size=11 if c in (3, 4) else 9)
                cell.fill = info_fill
            elif c in (c_label, c_why):
                cell.font = Font(name=FONT, size=10 if c == c_label else 9)
                cell.fill = ai_fill if rr in pre_cells else mark_fill
            elif c == c_check:
                cell.font = Font(name=FONT, size=10)
                cell.fill = mark_fill if rr in pre_cells else na_fill
            else:
                bold = c == N_MAT + 2 or (c == N_MAT + 3 and rr in human_cells)
                cell.font = Font(name=FONT, size=10 if c != N_MAT + 3 else 9, bold=bold,
                                 color="595959" if c == N_MAT + 1 else "000000")
    ws.freeze_panes = "A2"
    ws.sheet_view.zoomScale = 90

    opt = wb.create_sheet("_选项")
    for j, vals in enumerate((DIM_OPTS, OPT_CORRECT, OPT_CHECK), 1):
        for i, v in enumerate(vals, 1):
            opt.cell(row=i, column=j, value=v)
    opt.sheet_state = mach.sheet_state = "hidden"
    L, LC = get_column_letter(c_label), get_column_letter(c_check)
    hit_all = sorted(set(hit_cells) | pre_cells - set(correct_cells))      # 先填的格子也给下拉，改的时候方便
    groups_ = [(hit_all, "A", len(DIM_OPTS), L), (correct_cells, "B", len(OPT_CORRECT), L), (check_cells, "C", len(OPT_CHECK), LC)]
    for cells, colname, n, letter in groups_:
        for i in range(0, len(cells), 60):                      # 一条校验里放太多不连续的区域，有的表格软件读不了，分批放
            dv = DataValidation(type="list", formula1=f"_选项!${colname}$1:${colname}${n}", allow_blank=True)
            dv.showErrorMessage = True
            ws.add_data_validation(dv)
            for a in cells[i:i + 60]:
                dv.add(f"{letter}{a}")

    def plain(sheet, widths: dict, height=None, size=10):
        for c in range(1, sheet.max_column + 1):
            cell = sheet.cell(row=1, column=c)
            cell.font = Font(name=FONT, size=10, bold=True, color="FFFFFF")
            cell.fill = head_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for row in sheet.iter_rows(min_row=2, max_row=sheet.max_row, max_col=sheet.max_column):
            for cell in row:
                cell.font = Font(name=FONT, size=size)
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            if height:
                sheet.row_dimensions[row[0].row].height = height
        for c, w in widths.items():
            sheet.column_dimensions[get_column_letter(c)].width = w
        sheet.freeze_panes = "A2"

    plain(full, {1: 13, 2: 50, 3: 30, 4: 30, 5: 80, 6: 80, 7: 60, 8: 46}, height=300, size=9)

    g = wb.create_sheet("填写说明", 0)
    g.append(["项", "怎么填"])
    for k, v in GUIDE_DIMS:
        g.append([k, v])
    plain(g, {1: 26, 2: 130})
    for row in g.iter_rows(min_row=2, max_row=g.max_row):
        g.row_dimensions[row[0].row].height = 34

    rf = wb.create_sheet("维度表")
    rf.append(["环节", "维度", "谁判", "什么算命中", "前提（不满足就选不适用）", "表里先填了几轮"])
    for d in D:
        rf.append([d["stage"], d["key"], d["who"], d["def"], d["applies"], n_pre.get(d["key"], 0)])
    rf.append([])
    rf.append(["这一版去掉的维度", "不该查的查了、知识不够答、该讲的规则没讲、无据强答（「资料里没有」并进「不是按知识库答的」）、有据不答、多轮衔接不好"])
    plain(rf, {1: 7, 2: 20, 3: 14, 4: 80, 5: 40, 6: 12})

    sm = wb.create_sheet("抽样说明")
    sm.append(["按机器的结论分层", "这批一共多少轮", "表里抽了多少轮", "抽法"])
    names = list(dict.fromkeys(info))
    for name in names:
        sm.append([name, info[name]["总数"], info[name]["抽数"],
                   "全取" if info[name]["总数"] == info[name]["抽数"] else f"随机抽（种子 {seed}）"])
    sm.append(["合计", sum(v["总数"] for v in info.values()), len(picked), ""])
    sm.append([])
    sm.append(["数据", source])
    sm.append(["分层怎么分", "一轮只进一层：按上面从上到下的先后看机器的结论，先符合哪条算哪层。标注的那张表里不标哪一轮属于哪层。"
                         + ("这一版沿用上一版表的同一批轮次和分层（分层用的是当时的维度），AI 先填的结论是按新维度重新判的。" if keep else "")])
    sm.append(["怎么用", "回收后逐个维度拿人的标注对照机器的结论，按各层「总数 / 抽数」加权，估这批全部轮次的情况。被客户打断没作答的轮次不在表里。"])
    plain(sm, {1: 24, 2: 26, 3: 16, 4: 70})

    wb.active = wb.index(ws)                       # 表的顺序：填写说明、标注、材料全文、维度表、抽样说明；打开时停在「标注」
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out, {"层": info, "行数": len(picked), "维度数": len(D), "先填": dict(n_pre)}


def main(run_dir, judge_dir, out: Path | None = None, n_final: int = 45, n_clean: int = 45, seed: int = 7,
         focus: bool = False, total: int = 200, keep: Path | None = None) -> int:
    """run_dir / judge_dir 可以各给一个，也可以各给一串（几批合起来抽，两串按顺序一一对应）。"""
    import lf_source
    runs = [Path(x) for x in (run_dir if isinstance(run_dir, (list, tuple)) else [run_dir])]
    judges = [Path(x) for x in (judge_dir if isinstance(judge_dir, (list, tuple)) else [judge_dir])]
    if len(runs) != len(judges) and len(judges) != 1:
        raise SystemExit(f"跑批目录 {len(runs)} 个，判定产出 {len(judges)} 个，要一一对应（或者只给一个合起来判的产出）")
    rows, turns, files = [], [], []
    for jd in judges:
        f = jd / "lf_judge.jsonl" if jd.is_dir() else jd
        rows += [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
        files.append(f)
    for run in runs:
        turns += lf_source.load_run_ex(run)[0]
    ids = [str(r.get("case_id")) for r in rows]
    if len(ids) != len(set(ids)):
        raise SystemExit(f"几批的轮次编号有重复（{len(ids) - len(set(ids))} 个），不能合在一张表里")
    out = out or files[0].with_name("标注表.xlsx")
    source = f"{runs[0].name} / {files[0].parent.name}" if len(runs) == 1 else f"{len(runs)} 批：" + "、".join(r.name for r in runs)
    if focus:
        path, info = build_dims(turns, rows, out, total=total, seed=seed, source=source, keep=read_keep(keep) if keep else None)
    else:
        path, info = build(turns, rows, out, n_final=n_final, n_clean=n_clean, seed=seed, source=source)
    for s, v in info["层"].items():
        print(f"  {s:<3} 这批 {v['总数']:>4} 轮，表里 {v['抽数']:>3} 轮")
    if focus:
        print(f"标注表：{path}（{info['行数']} 轮，每轮 {info['维度数']} 个维度各一行；先填好的：{info['先填']}）")
    else:
        print(f"标注表：{path}（{info['行数']} 行，每行最多列 {info['命中列数']} 条机器命中）")
    return 0
