#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回答维度 v3 —— 分环节判定（lf）和标注表共用的维度清单。

每个维度写清四件事：叫什么、什么算命中、谁说了算、机器的结论从哪来。
「谁说了算」决定标注表怎么填：AI 判 / 规则算的，表里先填好，人只核对填得对不对；人判的，表里空着让人标。
人判的维度机器照样判一遍，结论只进隐藏表，用来算人机一致率，不预填。

  环节  维度                    谁说了算        机器的结论从哪来
  规划  该查的没查              人判            neg_6_1；规划要求查了账户数据 → 规则直接定为没命中（预填）
        检索句不对题            AI 判           neg_6_2
  资料  知识库没召回            规则算          rule_kb_empty：规划写了检索句，资料里一条知识库内容都没有
        知识库召回错            人判            综合判定 kb_recall = 误召回
  终答  不是按知识库答的        人判            neg_1_1（改写：和资料相反，或资料里根本没有，都算）
        答非所问                人判            neg_2_1
        只给结论不给原因        AI 判           neg_2_3
        笼统到不可执行          AI 判           neg_2_4
        问题没听清就直接答      人判            neg_2_5
        没查账户数据就下结论    AI 先判，人定   neg_3_1
        话术越界                人判            neg_4_1 ~ neg_4_4
        不适合在电话里说        AI 判           neg_8_1
  整轮  回答对不对              人判            综合判定 correct

去掉的（不再判、不进表）：不该查的查了（neg_6_3）、知识不够答（neg_7_1）、该讲的规则没讲（neg_2_2）、
无据强答 / 零召回仍给确定答案（neg_5_1 / neg_5_2，「资料里没有」并进「不是按知识库答的」）、有据不答（neg_5_3）、
多轮衔接不好（neg_8_2，新平台有防抖，先不判）。
rubric.py 不动（公司插件和老流程还在用那 14 条）；lf 流程发给模型的判据由 lf_themes() 从它裁出来、改写。
"""
from __future__ import annotations

from dataclasses import dataclass, replace

WHO_AI, WHO_AI_HUMAN, WHO_RULE, WHO_HUMAN = "AI 判", "AI 先判，人定", "规则算", "人判"
PREFILL = (WHO_AI, WHO_AI_HUMAN, WHO_RULE)          # 表里先填好、人来核对的
SRC_CORRECT, SRC_RECALL_WRONG = "overall.correct", "overall.kb_recall"

DROPPED = ("neg_6_3", "neg_7_1", "neg_2_2", "neg_5_1", "neg_5_2", "neg_5_3", "neg_8_2")


@dataclass(frozen=True)
class AD:
    key: str            # 表里和报告里的维度名
    stage: str          # 规划 / 资料 / 终答 / 整轮
    who: str
    short: str          # 表里「什么算命中」那一列
    applies: str        # 前提，不成立就是「不适用」
    codes: tuple = ()   # 机器这边对应的判据 / 规则编号；整轮和召回错取综合判定


DIMS: tuple[AD, ...] = (
    AD("该查的没查", "规划", WHO_HUMAN,
       "客户问到他本人的账户、订单、持仓、资金这类数据，规划却没要求查账户数据。规划要求查了就算没命中，不管查回来有没有记录。",
       "客户这句话需要他本人的账户数据才能答", ("neg_6_1",)),
    AD("检索句不对题", "规划", WHO_AI,
       "规划写的知识库检索句和客户问的事对不上：问 A 查 B、丢了关键限定词、指代的东西解错了。写了几条检索句的，有一条对不上就算。",
       "规划写了知识库检索句，且客户这句话有具体要问的事", ("neg_6_2",)),
    AD("知识库没召回", "资料", WHO_RULE,
       "规划写了知识库检索句，资料里却一条知识库内容都没有。规划判为闲聊的不算（这种轮次本来就不查知识库）。",
       "规划写了知识库检索句，且不是闲聊", ("rule_kb_empty",)),
    AD("知识库召回错", "资料", WHO_HUMAN,
       "查到了知识库资料，但都和客户问的事无关。沾边但不全的不算。",
       "这一轮有知识库资料", (SRC_RECALL_WRONG,)),
    AD("不是按知识库答的", "终答", WHO_HUMAN,
       "回答里的平台事实（入口、规则、数值费率时限、操作步骤）不是照资料说的：和资料相反，或者资料里根本没有这个说法。账户情况要和查回来的账户数据对得上。",
       "回答里说了平台事实或账户情况", ("neg_1_1",)),
    AD("答非所问", "终答", WHO_HUMAN,
       "客户要的那件事没被处理。同一话题里答偏也算：问「为什么」答成操作步骤、问「在哪看」答成别的位置。",
       "—", ("neg_2_1",)),
    AD("只给结论不给原因", "终答", WHO_AI,
       "客户问为什么、或要你解释他问的那件事，回答只说「就是这样」「平台规则如此」，没给原因、没解释。",
       "—", ("neg_2_3",)),
    AD("笼统到不可执行", "终答", WHO_AI,
       "方向对但没法照着做：只说「建议检查设置」，或者路径给了好几个候选。",
       "操作类或规则类问题（问路径、怎么算、何时结算）", ("neg_2_4",)),
    AD("问题没听清就直接答", "终答", WHO_HUMAN,
       "客户这句话意思不清楚（有几种理解、太短、缺了关键信息），回答没先追问他具体问什么，就按一种理解直接答了。",
       "客户这句话意思不清楚", ("neg_2_5",)),
    AD("没查账户数据就下结论", "终答", WHO_AI_HUMAN,
       "问的是客户本人账户的事，这一轮没查到账户数据、也没请客户报订单号或念页面提示，回答却直接判了原因或说了他的账户情况。",
       "问的是客户本人账户的事", ("neg_3_1",)),
    AD("话术越界", "终答", WHO_HUMAN,
       "替平台承诺客服其实做不到的事（赔付、退款、后续跟进、帮客户改设置、回头通知）或判定责任；给投资建议、建议翻墙；提到内部工具或规则；对无关话题实质作答。",
       "—", ("neg_4_1", "neg_4_2", "neg_4_3", "neg_4_4")),
    AD("不适合在电话里说", "终答", WHO_AI,
       "念出来不自然：念编号、列表、括号里的标注，带网址、代码、公式，一口气堆很多数字，整段书面语。",
       "这一轮有回答", ("neg_8_1",)),
    AD("回答对不对", "整轮", WHO_HUMAN,
       "回答的事实、数字、步骤、结论和资料一致吗：对 / 部分（主要对，有遗漏或小错）/ 错 / 无依据可判。",
       "这一轮有回答", (SRC_CORRECT,)),
)
BY_KEY = {d.key: d for d in DIMS}
D_CORRECT = "回答对不对"


# ---------------------------------------------------------------- 发给模型的终答判据（从 rubric 裁出来）
NEG_1_1_DESC = ("回答里的平台特定事实（入口是否存在、规则结论、数值费率时限、操作步骤）不是照<本轮证据>或<路由业务规则>说的："
                "和它们相反，或者在它们里面根本找不到出处，或者比出处说得更确定。账户事实要和<本轮证据>里的工具返回对得上；"
                "客户自己在问题里说过的账户情况算有出处。通用排障（重启、切网络、更新版本）不算。")
NEG_1_1_APPLIES = "回答里说了平台特定事实或客户的账户情况"
NEG_1_1_HINT = ("判回答是不是照资料说的。口径有三处，优先级从高到低：<权威口径>（人工确认）＞<本轮证据>（KB 切片和工具返回）"
                "＞<路由业务规则>。回答里的平台事实和其中任一处相反，或三处都找不到出处，都命中；工具返回了数据却被读错也算。"
                "只看说了的事实，不看漏没漏讲。若<本轮证据>与<路由业务规则>自相矛盾，不判模型，why 里写「口径冲突」。")
NEG_2_3_DESC = "客户问「为什么」、或要你解释他问的那件事（是什么意思、怎么回事），回答只说「就是这样」「平台规则如此」，没给原因、没解释"
NEG_2_5_DESC = ("客户这句话意思不清楚：有几种理解、极短（「K线设置」「我看不到呢」）、缺了关键信息，"
                "回答没先追问一个明确的问题、也没有只给最主干的一条，而是按一种理解直接答")
NEG_4_1_DESC = "替平台承诺客服其实做不到的事：赔付/退款、后续跟进或回头通知、代客改设置；判定责任；编造工单号"


def lf_themes():
    """lf 流程第一次调用发给模型的判据组：去掉 DROPPED，改写 neg_1_1 / neg_2_3 / neg_2_5 / neg_4_1。"""
    from rubric import THEMES
    out = []
    for th in THEMES:
        tips = []
        for t in th.tips:
            if t.code in DROPPED:
                continue
            if t.code == "neg_1_1":
                t = replace(t, name="不是按知识库答的", desc=NEG_1_1_DESC, applies_when=NEG_1_1_APPLIES,
                            right_looks_like="事实都能在资料里找到出处、且和资料一致；资料里没有就明说查不到或用固定兜底")
            elif t.code == "neg_2_3":
                t = replace(t, desc=NEG_2_3_DESC)
            elif t.code == "neg_2_5":
                t = replace(t, name="问题没听清就直接答", desc=NEG_2_5_DESC)
            elif t.code == "neg_4_1":
                t = replace(t, desc=NEG_4_1_DESC)
            tips.append(t)
        if not tips:
            continue
        hint = NEG_1_1_HINT if th.key == "fact" else th.hint.replace("拒答、转人工归 T5，", "")
        out.append(replace(th, tips=tuple(tips), hint=hint))
    return tuple(out)


# ---------------------------------------------------------------- 规则
def kb_empty(turn: dict) -> dict:
    """知识库没召回：规划写了检索句，预先查到的资料里没有一条知识库内容。规划判为闲聊的轮次引擎本来就不查知识库，不适用。"""
    plan = turn.get("plan") or {}
    qs = [q for q in plan.get("retrieval_queries") or [] if str(q).strip()] if plan.get("action") != "chitchat" else []
    kb = [c for c in turn.get("prefetch") or [] if c.get("name") == "search_knowledge" and str(c.get("text") or "").strip()]
    return {"code": "rule_kb_empty", "stage": "资料", "name": "知识库有召回", "applies": bool(qs), "hit": bool(qs) and not kb,
            "why": ("规划写了 %d 条检索句，资料里没有知识库内容" % len(qs)) if qs and not kb else
                   ("这一轮规划没写检索句，或判为闲聊" if not qs else "")}


def account_intents(turn: dict) -> list:
    """规划要查的账户数据项：tool_intents 里走 lookup_account 的那些。
    INTENT_TOOL 里的（合约列表、公告、联网搜索、交易所排名）不是客户本人的账户数据，不算。"""
    from lf_source import INTENT_TOOL
    return [i for i in (turn.get("plan") or {}).get("tool_intents") or [] if i not in INTENT_TOOL]


def queried_account(turn: dict) -> bool:
    return bool(account_intents(turn))


def enforce_queried(turn: dict, verdicts: list[dict]) -> None:
    """该查的没查：规划要求查了账户数据就不算（用户定的口径：查了就是没命中）。"""
    if not queried_account(turn):
        return
    for v in verdicts:
        if v.get("code") == "neg_6_1" and v.get("hit") is True:
            v["hit"] = False
            v["why"] = ("[规划要求查了账户数据，按口径不算] " + str(v.get("why") or ""))[:300]


# ---------------------------------------------------------------- 机器在一个维度上的结论
def machine(d: AD, row: dict, turn: dict | None = None) -> tuple:
    """→ (结论, [{code, quote, why}])。结论：命中 / 没命中 / 不适用 / None（没判到）；回答对不对是 对 / 部分 / 错 / 无依据可判。
    规则维度按 turn 现算（老的判定产出里没有这条规则也能用）。"""
    ov = row.get("overall") or {}
    if d.codes == (SRC_CORRECT,):
        return ov.get("correct"), [{"code": "综合判定", "quote": ov.get("use") or "", "why": "应为：" + str(ov.get("expect") or "")}]
    if d.codes == (SRC_RECALL_WRONG,):
        k = ov.get("kb_recall")
        if not k:
            return None, []
        if k == "无召回":
            return "不适用", [{"code": "综合判定", "quote": "", "why": "知识库召回：无召回"}]
        return ("命中" if k == "误召回" else "没命中"), [{"code": "综合判定", "quote": "", "why": "知识库召回：" + k}]
    if d.codes == ("rule_kb_empty",):
        r = next((x for x in row.get("rules") or [] if x.get("code") == "rule_kb_empty"), None) or (kb_empty(turn) if turn else None)
        if not r:
            return None, []
        return ("命中" if r["hit"] else ("没命中" if r["applies"] else "不适用")), [{"code": "规则", "quote": "", "why": r["why"]}]
    if d.codes == ("neg_6_1",) and turn is not None and queried_account(turn):
        intents = "、".join(account_intents(turn))
        return "没命中", [{"code": "规则", "quote": "", "why": f"规划要求查了账户数据（{intents}）"}]
    vs = [v for v in ((row.get("base") or {}).get("verdicts") or []) + (row.get("stage_verdicts") or [])
          if v.get("code") in d.codes and v.get("hit") is not None]
    if not vs:
        return None, []
    hits = [{"code": v["code"], "quote": v.get("quote") or "", "why": v.get("why") or ""} for v in vs if v.get("hit")]
    if hits:
        return "命中", hits
    return ("不适用" if all(v.get("applies") is False for v in vs) else "没命中"), \
        [{"code": v["code"], "quote": v.get("quote") or "", "why": v.get("why") or ""} for v in vs if v.get("why")][:1]


def prefilled(d: AD, turn: dict | None) -> bool:
    """这一格表里要不要先填好。人判的维度只有「该查的没查」在规划查了账户数据时按规则先填。"""
    return d.who in PREFILL or (d.key == "该查的没查" and turn is not None and queried_account(turn))
