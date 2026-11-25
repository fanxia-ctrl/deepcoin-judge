#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Langfuse 分环节判定 → 给人填的标注表（xlsx），用来校准裁判。

    python3 cli.py lf-sheet <Langfuse跑批目录> --judge <判定产出目录> [-o 标注表.xlsx] [--n-final 45] [--n-clean 45] [--seed 7]

一行一轮。从左到右填，分三段：
  ① 只看客户说了什么                →  这句话要不要查客户本人的账户数据（不看规划怎么做的）
  ②③ 看规划、资料、回答              →  回答对不对；知识库资料切不切题（不显示机器的结论，免得跟着机器走）
  逐条核对机器的命中 + 找漏判 + ④     →  机器认为有问题的地方判得对不对；有没有漏掉的；问题主要出在哪个环节
前三项是人直接给标签（盲标），用来算人机一致率；逐条核对是「机器先判、人来核」，用来算每条判据的精确率和漏判。
机器的结论放在隐藏表「_机器」里，回收时 lf_review 只读这张 xlsx 就够。

抽样：按机器判的主因分层。规划、资料两层全取（新判据，命中少，要核全）；终答、没问题两层各随机抽若干。
每行记下所在层和层的总数，回收时按层加权估全量。同一通的轮次挨着放，方便对着上下文看。
"""
from __future__ import annotations

import json
import random
from pathlib import Path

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


def main(run_dir: Path, judge_dir: Path, out: Path | None = None, n_final: int = 45, n_clean: int = 45, seed: int = 7) -> int:
    import lf_source
    f = judge_dir / "lf_judge.jsonl" if judge_dir.is_dir() else judge_dir
    rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
    turns, _ = lf_source.load_run_ex(run_dir)
    out = out or f.with_name("标注表.xlsx")
    path, info = build(turns, rows, out, n_final=n_final, n_clean=n_clean, seed=seed, source=f"{Path(run_dir).name} / {f.parent.name}")
    for s in STRATA:
        print(f"  {s:<3} 这批 {info['层'][s]['总数']:>3} 轮，表里 {info['层'][s]['抽数']:>3} 轮")
    print(f"标注表：{path}（{info['行数']} 行，每行最多列 {info['命中列数']} 条机器命中）")
    return 0
