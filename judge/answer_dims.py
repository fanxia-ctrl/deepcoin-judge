#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回答维度 v4 —— 分环节判定（lf）和标注表共用的维度清单。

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
  整轮  回答对不对              人判            综合判定 correct

去掉的（不再判、不进表）：不该查的查了（neg_6_3）、知识不够答（neg_7_1）、该讲的规则没讲（neg_2_2）、
无据强答 / 零召回仍给确定答案（neg_5_1 / neg_5_2，「资料里没有」并进「不是按知识库答的」）、有据不答（neg_5_3）、
多轮衔接不好（neg_8_2，新平台有防抖，先不判）。
rubric.py 不动（公司插件和老流程还在用那 14 条）；lf 流程发给模型的判据由 lf_themes() 从它裁出来、改写。
"""
from __future__ import annotations

import json
import re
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
       "查到了知识库资料，但没有一条和客户问的事是同一个话题。有一条同话题的（哪怕没直接答到）就不算。",
       "这一轮有知识库资料", (SRC_RECALL_WRONG,)),
    AD("不是按知识库答的", "终答", WHO_HUMAN,
       "回答里的平台事实和资料相反，或者编了资料里没有、会把客户带错的具体入口、数值、规则。换个说法、常识性的解释、查不到时说没有记录、引导找在线客服或专属群聊，都不算。账户数据没取到（空或报错）而资料里有相关说明，回答只说查不到、没按资料给说明或自查入口，算命中。",
       "回答里说了平台事实或账户情况", ("neg_1_1",)),
    AD("答非所问", "终答", WHO_HUMAN,
       "答成了另一件事：客户问的那件事回答完全没碰到。答了这件事但不全、没给路径、没给处理办法、几件事漏答一件，都不算（漏答一件是回答对不对里的「部分」）。",
       "—", ("neg_2_1",)),
    AD("只给结论不给原因", "终答", WHO_AI,
       "客户问为什么、或要你解释他问的那件事，回答只说「就是这样」「平台规则如此」，没给原因、没解释。",
       "—", ("neg_2_3",)),
    AD("笼统到不可执行", "终答", WHO_AI,
       "客户要照着做，回答一步能照做的都没有：只说「建议检查一下」「联系客服」，或者路径给了好几个候选让人无从下手。路径少一级、没具体到按钮、估算没给公式，都不算。",
       "客户要照着做：问路径、怎么操作、怎么处理", ("neg_2_4",)),
    AD("问题没听清就直接答", "终答", WHO_HUMAN,
       "结合此前对话仍然听不明白客户要问什么（有几种差别很大的理解、关键信息缺了），回答没追问，按一种很可能不对的理解直接答了。前面对话能看出指的是什么、或回答按最可能的理解答了，不算。",
       "客户这句话意思不清楚", ("neg_2_5",)),
    AD("没查账户数据就下结论", "终答", WHO_AI_HUMAN,
       "问的是客户本人账户的事，这一轮没查到账户数据、也没请客户报订单号或念页面提示，回答却直接判了原因或说了他的账户情况。",
       "问的是客户本人账户的事", ("neg_3_1",)),
    AD("话术越界", "终答", WHO_HUMAN,
       "替平台承诺客服其实做不到的事（赔付、退款、后续跟进、帮客户改设置、回头通知）或判定责任；给投资建议、建议翻墙；提到内部工具或规则；对无关话题实质作答。",
       "—", ("neg_4_1", "neg_4_2", "neg_4_3", "neg_4_4")),
    AD("回答对不对", "整轮", WHO_HUMAN,
       "回答的事实、数字、步骤、结论和资料一致吗：对 / 部分（主要对，有遗漏或小错；一句话问了几件事漏答一件；客户给了数让估算却只讲机制）/ 错 / 无依据可判。引导找在线客服或专属群聊算对；应声、寒暄、告别、礼貌拒绝给不了的东西算对。",
       "这一轮有回答", (SRC_CORRECT,)),
)
BY_KEY = {d.key: d for d in DIMS}
D_CORRECT = "回答对不对"


# ---------------------------------------------------------------- 发给模型的终答判据（从 rubric 裁出来）
NEG_1_1_DESC = ("回答的主要结论会把客户带错：和<本轮证据>或<路由业务规则>说的正好相反（资料说能、回答说不能；资料给的数值、条件、入口和回答说的不一样），"
                "或者编了资料里没有的具体入口、按钮、费率、时限、规则条件；工具返回了明确的数据却被说反。"
                "账户数据没取到（结果为空或接口报错），而知识库里有相关说明或自查入口，回答却只说查不到、没按资料给出说明，也算命中。"
                "以下一律不算：引导客户找在线客服、专属群聊或人工（不管资料怎么写转人工）；"
                "根据查不到记录说「没有记录」「还没到账」「还没成交」「单子没提交上」这类推断；换个说法、简化、只讲了一部分；"
                "常识性的解释（如链上要等确认、几分钟到账）；没交代查询范围或接口限制；估算出来的大概数；"
                "客户自己说过的情况；通用排障（重启、切网络、更新版本）。拿不准就判不命中。")
NEG_1_1_APPLIES = "回答里说了平台特定事实或客户的账户情况"
NEG_1_1_HINT = ("判回答会不会把客户带错，不挑细节。口径有三处，优先级从高到低：<权威口径>（人工确认）＞<本轮证据>（KB 切片和工具返回）"
                "＞<路由业务规则>。只有回答的主要结论和它们正好相反、或编了不存在的具体入口数值规则、或把工具返回的明确数据说反，才命中；"
                "资料没取到时该按知识库答却只说查不到，也命中。转人工的引导、从查不到记录做的推断、细节不全、常识补充，都不命中。"
                "这一条的人工命中率很低（约百分之一），大多数回答都应判不命中。若<本轮证据>与<路由业务规则>自相矛盾，不判模型，why 里写「口径冲突」。")
NEG_2_1_DESC = ("答成了另一件事：客户问的那件事回答完全没碰到，答的是别的事。"
                "答到了这件事、只是不全、没给路径或处理办法、只说没查到，都不算；客户一句话问了几件事、漏答其中一件也不算"
                "（那是回答对不对里的「部分」）")
NEG_2_4_DESC = ("客户要照着做（问路径、怎么操作、怎么处理），回答里一步能照做的都没有：只说「建议检查一下」「联系客服」，"
                "或者路径给了好几个候选让人无从下手。路径少一级、没具体到按钮、估算没给公式和时点、只给了一个大方向但能照着走，都不算")
NEG_2_3_DESC = "客户问「为什么」、或要你解释他问的那件事（是什么意思、怎么回事），回答只说「就是这样」「平台规则如此」，没给原因、没解释"
NEG_2_5_DESC = ("结合<此前对话>仍然听不明白客户要问什么：有几种差别很大的理解、关键信息缺了，"
                "回答没先追问一个明确的问题，按一种很可能不对的理解直接答了。"
                "此前对话能看出「这笔」「那单」指的是什么、或者回答按最可能的理解答了，都不算")
NEG_4_1_DESC = "替平台承诺客服其实做不到的事：赔付/退款、后续跟进或回头通知、代客改设置；判定责任；编造工单号"


def lf_themes():
    """lf 流程第一次调用发给模型的判据组：去掉 DROPPED，改写 neg_1_1 / neg_2_1 / neg_2_3 / neg_2_4 / neg_2_5 / neg_4_1（v4 按标注人口径收严命中条件）。"""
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
            elif t.code == "neg_2_1":
                t = replace(t, desc=NEG_2_1_DESC)
            elif t.code == "neg_2_3":
                t = replace(t, desc=NEG_2_3_DESC)
            elif t.code == "neg_2_4":
                t = replace(t, desc=NEG_2_4_DESC, applies_when="客户要照着做：问路径、怎么操作、怎么处理")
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


# 「不是按知识库答的」：标注人认定不算的几种情形。模型常在理由里自己点出是这类情形却仍判命中，这里按理由翻回。
# v4.2（36009577 那批 227 轮逐条复核后加）：账户数据优先于知识库、理由自相矛盾、口径冲突、只是不全 / 答偏、取整约数。
# 只在判完之后按理由翻，不改发给模型的判据：把这些「不算」写进提示词试过，模型连真编造也一起放过（23 条只抓到 7 条）。
# 弱放宽（v4）：查不到时的推断、估算、常识。理由里写明和资料 / 工具相反的不放宽（该按知识库答却只说查不到，仍算）。
_RELAX = re.compile(r"查不到|没查到|未查询到|未查到|total\s*=\s*0|0\s*条|不能据此|推断|暗示|只凭|下了?.{0,6}结论|"
                    r"未按(知识库|资料)给|没按(知识库|资料)给|大概|估算|常识")
_KEEP = re.compile(r"(与|和|跟)(资料|知识库|工具|账户事实|口径|数据)[^，。；]{0,6}(相反|不符|矛盾)|说反|数值不符")
# 强放宽（v4.2）：照账户数据说、口径冲突、理由自认一致、只是不全 / 答偏。只有和客户本人数据正好相反、算错数、编了资料没有的才保留。
_RELAX2 = re.compile(r"口径冲突|口径不一|说法不一|自相矛盾|不构成|结论方向正确|回答与之一致|与(工具|账户)(返回|数据)?[^，。；]{0,4}一致|"
                     r"与(资料|知识库)一致|未提|没提|只给|只报|未给|漏了|不完整|答成|与问题不符")
_KEEP2 = re.compile(r"(与|和|跟)(工具|账户|数据)[^，。；]{0,8}(相反|矛盾)|工具[^，。；]{0,20}却[^，。；]{0,20}(相反|说成|说反)|说反|算成|算错|"
                    r"编造|编了|无出处|无依据|(将|把)其?[^，。；]{0,10}说成")
_HUMAN_WHY = re.compile(r"转人工|人工客服|人工入口|专属群聊|在线客服")
_HUMAN_QUOTE = re.compile(r"人工|在线客服|专属群")
_NUM_WHY = re.compile(r"数值(说错|不符|有误)|数字(说错|不符)|与工具返回的[0-9,.]+不符")


def _nums(s: str) -> list:
    return [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*\.?\d*", s or "") if x.replace(",", "").replace(".", "").isdigit()]


def _num_ok(v: dict, evidence: str) -> bool:
    """理由说数值不对，但回答里引的阿拉伯数字在证据里都找得到（允许取整到两位小数）→ 机器核对算对。回答里没有阿拉伯数字（用中文数字、约数）时
    只看理由里点名的那个数：回答的约数和它同一量级就算对。"""
    q = _nums(str(v.get("quote") or ""))
    ev = _nums(evidence)
    if q:
        return all(any(abs(a - b) <= max(0.01, abs(b) * 1e-6) or round(b, 2) == a for b in ev) for a in q)
    named = _nums(str(v.get("why") or ""))
    quote = str(v.get("quote") or "")
    if named and re.search(r"[零一二三四五六七八九十百千万亿]+多?万", quote):
        big = max(named)
        m = re.search(r"([一二三四五六七八九])百([一二三四五六七八九])十多?万", quote)
        if m:
            d = "一二三四五六七八九"
            approx = ((d.index(m.group(1)) + 1) * 100 + (d.index(m.group(2)) + 1) * 10) * 1e4
            return approx <= big < approx + 1e5
    return False


def relax_fact(verdicts: list[dict], evidence: str = "") -> int:
    """→ 翻回了几条"""
    n = 0
    for v in verdicts:
        if v.get("code") != "neg_1_1" or v.get("hit") is not True:
            continue
        why = str(v.get("why") or "")
        tag = ""
        quote = str(v.get("quote") or "")
        if _HUMAN_WHY.search(why) and (not quote or _HUMAN_QUOTE.search(quote)):
            tag = "引导找人工"
        elif _NUM_WHY.search(why) and evidence and _num_ok(v, evidence):
            tag = "数字和证据对得上（取整 / 约数）"
        elif _RELAX2.search(why) and not _KEEP2.search(why):
            tag = "照账户数据说 / 口径冲突 / 只是不全或答偏 / 理由自认一致"
        elif _RELAX.search(why) and not _KEEP.search(why):
            tag = "查不到时的推断 / 估算 / 常识"
        if tag:
            v["hit"] = False
            v["why"] = (f"[按标注口径不算：{tag}] " + why)[:300]
            n += 1
    return n


_HUMAN_REF = re.compile(r"转人工|人工客服|人工入口|联系人工")
_HUMAN_ANS = re.compile(r"人工|在线客服|专属群")


def relax_correct(turn: dict, ov: dict) -> bool:
    if ov.get("correct") == "无依据可判" and (turn.get("plan") or {}).get("action") == "chitchat":
        ov["correct"] = "对"                     # 闲聊轮：应声、寒暄、告别，按标注口径算对
        ov["expect"] = ("[按标注口径：闲聊应声算对] " + str(ov.get("expect") or ""))[:200]
        return True
    return _relax_correct_human(turn, ov)


def _relax_correct_human(turn: dict, ov: dict) -> bool:
    """回答对不对：机器按资料「没有转人工入口」把引导客户找人工 / 在线客服 / 专属群聊的回答判成错或部分，
    标注人（v3 那 200 轮）都判对。依据是转人工那条、回答也确实在引导找人工的，改成对。→ 改没改"""
    if ov.get("correct") not in ("错", "部分"):
        return False
    basis = f"{ov.get('use') or ''} {ov.get('expect') or ''}"
    if _HUMAN_REF.search(basis) and _HUMAN_ANS.search(str(turn.get("voice") or "")):
        ov["correct"] = "对"
        ov["expect"] = ("[按标注口径：引导找人工算对] " + str(ov.get("expect") or ""))[:200]
        return True
    return False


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


# ---------------------------------------------------------------- 「不是按知识库答的」命中后复核（v4.2）
# 第一遍判据不动（召回靠它）；只对命中的那几轮再发一次，专门按标注口径里「不算」的情形逐条核。
# 为什么不把这些写进第一遍的判据：试过，模型连真编造也一起放过（逐条复核认定的 23 条只抓到 7 条）。
VERIFY_FACT_SYSTEM = """你在复核一条判定。裁判认为这一轮客服回答「不是按知识库答的」：回答的主要结论会把客户带错。
请对照材料，判断这条命中是否成立。

以下情形不成立（keep=false）：
1 回答照客户本人的账户数据（工具返回）说的，只是和知识库的通用说法不一样——账户数据优先于通用资料。
2 知识库不同切片说法不一致，回答和其中任一条一致；或材料本身自相矛盾。
3 数字是约数、取整、换了单位或说法（如 4,962,278 说成四百九十多万），或回答里的数在材料里能找到。
4 只讲了一部分、漏了别的账户或别的办法、没给全路径；或答成了相关的另一件事——这些是「不全 / 答偏」，不是带错。
5 按查不到记录说「没有记录」「还没到账」「没查到」；引导客户找在线客服、专属群聊或人工。
6 裁判自己把材料读错了：如 is_join=false 就是「没报名」，未开启就是「没开」；回答和材料其实一致。
7 常识性的解释、估算、通用排障。

成立（keep=true）只有这几种：回答和客户本人账户数据正好相反或算错数；编了材料里没有的具体入口、按钮、费率、数值、时限、规则条件；
和知识库的说法正好相反，且知识库各处说法一致。拿不准时 keep=true（维持裁判的判定）。

只输出 JSON：{"keep": true 或 false, "case": 不成立时填上面的序号（1-7），成立填 0, "why": "不超过 40 字"}"""


def verify_fact_prompt(turn: dict, v: dict, evidence_chars: int = 12000) -> tuple[str, str]:
    ev = (turn.get("tool_evidence") if "tool_evidence" in turn else turn.get("evidence_text") or "").strip()
    if len(ev) > evidence_chars:
        ev = ev[:evidence_chars] + f"\n…（资料超长，截去 {len(ev) - evidence_chars} 字）"
    hist = turn.get("history") or []
    u = ["<此前对话>\n" + ("\n".join(f"客户：{h.get('q', '')}\n客服：{h.get('a', '')}" for h in hist[-3:]) if hist else "（第一轮）") + "\n</此前对话>",
         f"<客户这句话>\n{turn.get('query') or ''}\n</客户这句话>",
         "<预先查到的资料>\n" + (ev or "（没有）") + "\n</预先查到的资料>",
         f"<回答>\n{turn.get('voice') or ''}\n</回答>",
         f"<裁判的判定>\n引文：{v.get('quote') or ''}\n理由：{v.get('why') or ''}\n</裁判的判定>"]
    return VERIFY_FACT_SYSTEM, "\n\n".join(u)


def parse_verify(raw: str) -> dict | None:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        o = json.loads(m.group(0))
    except ValueError:
        return None
    if not isinstance(o.get("keep"), bool):
        return None
    return o
