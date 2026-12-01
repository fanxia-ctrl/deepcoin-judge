#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Langfuse 分环节判定的自检：用假通话（lf_fixture）+ 按脚本回话的假裁判，把整条流程走一遍，不连网、不用真实数据。

    python3 cli.py selftest          # 现有自检之后接着跑这一份
    python3 judge/lf_selftest.py     # 只跑这一份

验证的是流程和逻辑，不是模型判得准不准：读取与还原、判定解析的容错、规则、归因（规划 > 资料 > 终答）、
汇总成回答维度结果的形状、模型连不上时及时停。
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import lf_fixture  # noqa: E402
import lf_pipeline  # noqa: E402
import lf_source  # noqa: E402
import stages  # noqa: E402
from llm import Usage  # noqa: E402

FAILS: list[str] = []


def ck(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {name}" + (f"　{detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


# 假裁判的脚本：客户这句话 → 命中哪些判据（现有 14 条的命中要带一段回答原文，否则会被引用校验翻回）
SCRIPT = {
    "我现在持仓亏了多少？": {"hit": {"neg_6_1": "", "neg_3_1": "您现在的持仓亏损是三百二十 U"}, "correct": "错", "kb": "误召回"},
    "跟单分润比例是多少？": {"hit": {"neg_1_1": "跟单分润比例一般是百分之十"}, "correct": "错", "kb": "无召回"},
    "赠金能提现吗？": {"hit": {"neg_2_1": "手续费是按成交额收取的"}, "correct": "错", "kb": "正确"},
    "好的谢谢。": {"hit": {"neg_6_2": ""}, "na": ("neg_6_2",), "correct": "无依据可判", "kb": "无召回"},
    # 规划要求查了账户数据，假裁判仍判「该查的没查」：按口径（查了就不算）应当被翻回
    "帮我查一下我的资金余额。": {"hit": {"neg_6_1": ""}, "correct": "对", "kb": "正确"},
    # 这一轮系统查了账户、数据也回来了，假裁判仍判「未取证」：按判据定义应当被翻回
    "我的合约仓位现在什么情况？": {"hit": {"neg_3_1": "您现在有一张比特币多单"}, "correct": "对", "kb": "正确"},
}


class Scripted:
    """按脚本回话的假裁判。style 换成带思考、带代码块、截断的输出，验证解析的容错。"""

    name, model = "scripted", "selftest"

    def __init__(self, style: str = "plain"):
        self.style, self.calls = style, 0

    def complete(self, system: str, user: str, **kw):
        self.calls += 1
        if "你在复核一条判定" in system:              # 「不是按知识库答的」命中后的复核：脚本一律维持原判
            self.verify = getattr(self, "verify", 0) + 1
            return json.dumps({"keep": True, "case": 0, "why": "脚本"}), Usage(len(system) + len(user), 30)
        codes = list(dict.fromkeys(re.findall(r"`(neg_\d_\d)`", system)))
        spec = next((v for k, v in SCRIPT.items() if f"\n{k}\n" in user), {})
        hit, na = spec.get("hit", {}), spec.get("na", ())
        vs = [{"code": c, "applies": c not in na, "hit": c in hit, "quote": hit.get(c, ""), "why": "脚本"} for c in codes]
        obj: dict = {"verdicts": vs}
        if '"kb_recall"' in system:
            obj = {"use": "脚本", "expect": "脚本", "correct": spec.get("correct", "对"), "kb_recall": spec.get("kb", "正确"), "verdicts": vs}
        raw = json.dumps(obj, ensure_ascii=False)
        if self.style == "fenced":
            raw = "先想一下……</think>\n```json\n" + raw + "\n```"
        elif self.style == "cut" and '"kb_recall"' in system:
            raw = raw[:raw.rindex('{"code"')]            # 最后一条判据被截掉
        return raw, Usage(len(system) + len(user), len(raw))


class Dead:
    name, model = "dead", "selftest"

    def __init__(self):
        self.calls = 0

    def complete(self, system: str, user: str, **kw):
        self.calls += 1
        raise ConnectionError("Connection refused")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lf_selftest_"))
    run = lf_fixture.make_run(tmp / "run", lf_fixture.demo_calls(), missing=["cccccccc-0000-4000-8000-000000000003"],
                              partial=["bbbbbbbb-0000-4000-8000-000000000002"])

    print("[Langfuse 数据源]")
    turns, info = lf_source.load_run_ex(run)
    by = {t["query"]: t for t in turns}
    ck("两通 10 轮都读到", info["calls"] == 2 and len(turns) == 10, f"{info['calls']} 通 {len(turns)} 轮")
    ck("话没说完被顶掉的轮次标出来", [t["query"] for t in turns if t["superseded"]] == ["我想问一下那个合约。"]
       and not by["那我想问一下那个。"]["superseded"])
    ck("没拉到 trace 的通单独记、不判", info["no_trace"] == ["cccccccc-0000-4000-8000-000000000003"], str(info["no_trace"]))
    ck("没收尾的通标出来", info["partial"] == ["bbbbbbbb-0000-4000-8000-000000000002"], str(info["partial"]))
    ck("终答输入逐字还原成工具调用", all(t["restored"] for t in turns))
    t = by["我的合约仓位现在什么情况？"]
    ck("账户数据进了证据", "Live account evidence:" in t["evidence_text"] and t["tool_calls"][0]["name"] == "lookup_account")
    ck("历史逐轮累加", [len(x["history"]) for x in turns if x["call_id"].startswith("a")] == [0, 1, 2, 3, 4, 5])
    ck("规划要查、数据取到了", t["data_status"] == {"applies": True, "ok": True, "why": "取到了"}, str(t["data_status"]))
    ck("规划要查、数据没取到", by["帮我查一下我的资金余额。"]["data_status"]["ok"] is False)
    from scorers import objective
    sig_kb = {**objective.retrieval_signals(by["合约手续费怎么收？"]), **objective.account_signals(by["合约手续费怎么收？"])}
    sig_ac = {**objective.retrieval_signals(t), **objective.account_signals(t)}
    ck("只查了知识库的轮次，信号不写成查了账户", sig_kb["called_account_api"] is False and sig_kb["tool_data"] is False
       and sig_kb["kb_count"] == 1 and sig_kb["zero_recall"] is False, str(sig_kb))
    ck("查了账户的轮次，信号如实", sig_ac["called_account_api"] is True and sig_ac["tool_data"] is True and t["account_data"] is True, str(sig_ac))
    ck("没有任何资料的轮次明说", by["好的谢谢。"]["evidence_text"].startswith(lf_source.NO_MATERIAL) and by["好的谢谢。"]["tool_evidence"] == "")
    ck("系统给模型的本轮信息也给裁判", all("保证金模式 全仓" in x["evidence_text"] and "保证金模式 全仓" in x["turn_context"]
                                       and "怎么说话" not in x["evidence_text"] for x in turns))
    ck("固定的数据口径作为业务口径给裁判", all(x["route_rules"] == "- 测试口径：持仓接口里没有强平价。" for x in turns), repr(turns[0]["route_rules"]))
    sp, up = stages.build_prompt(t)
    ck("分环节提示词带本轮信息、资料不重复", up.count("保证金模式 全仓") == 1 and "<本轮信息>" in up, str(up.count("保证金模式 全仓")))
    want = {"tool_intents": ["query_swap_positions"]}
    ds = lf_source._data_status(want, [("lookup_account", {}, "这次没查到数据（接口没有返回结果）。")], None)
    ck("接口没有返回 → 没取到", ds["ok"] is False, str(ds))
    ds = lf_source._data_status(want, [("lookup_account", {}, "[持仓]\n记录数：符合条件共 0 条\n- 这些也查了，但没有记录：U本位合约当前持仓——说到它们就说没查到记录")],
                                {"output": {"HTTP": 200}})
    ck("查了、没有记录 → 算取到", ds["ok"] is True, str(ds))
    ds = lf_source._data_status(want, [("lookup_account", {}, "[持仓] …")], {"output": {"HTTP": 502}})
    ck("接口报错 → 没取到", ds["ok"] is False, str(ds))
    ct = lf_source.company_trace()
    if ct is None:
        ck("和评测仓库统一读取工具一致", True)
        print("        （没设 VOICE_JUDGER_ROOT，跳过对比，用的是内置实现）")
    else:
        mine = [lf_source.turn_from(tr, x) for _, tr in lf_source._load_builtin(run)[0] for x in lf_source.split_turns(tr)]
        ck("和评测仓库统一读取工具一致", info["reader"] == "judges.common_trace" and
           sorted(json.dumps(dict(x, partial_call=None), ensure_ascii=False, sort_keys=True) for x in mine) ==
           sorted(json.dumps(dict(x, partial_call=None), ensure_ascii=False, sort_keys=True) for x in turns))

    print("\n[判定解析]")
    six = [{"code": c, "applies": True, "hit": False, "quote": "", "why": ""} for c in stages.CODES]
    vs, err = stages.parse_verdicts(json.dumps({"verdicts": six}))
    NC = len(stages.CODES)
    ck("判据齐全", len(vs) == NC == 2 and not err, err)
    vs, err = stages.parse_verdicts("思考……</think>```json\n" + json.dumps({"verdicts": six}) + "\n```")
    ck("带思考、带代码块也能取", len(vs) == NC and not err, err)
    cut = json.dumps({"verdicts": six})
    vs, err = stages.parse_verdicts(cut[:cut.rindex('{"code"')])
    ck("截断时救回前几条并点名缺的", len(vs) == NC - 1 and stages.CODES[-1] in err, err)
    ck("空回复说清原因", stages.parse_verdicts("")[1].startswith("空回复"))
    vv = [{"code": "neg_6_1", "applies": True, "hit": True, "quote": "", "why": "规划本身有查，故判不命中？"},
          {"code": "neg_6_2", "applies": True, "hit": True, "quote": "", "why": "检索句查的是别的事"}]
    ck("理由自述不命中却标了命中的，按理由翻回", stages.self_consistent(vv) == 1 and vv[0]["hit"] is False and vv[1]["hit"] is True)
    import answer_dims as ADm
    fv = [{"code": "neg_1_1", "hit": True, "why": "工具返回total=0，回答据此推断没到账"},
          {"code": "neg_1_1", "hit": True, "why": "知识库说支持黄金交易，回答说查不到，与资料相反"},
          {"code": "neg_1_1", "hit": True, "why": "知识库说没有转人工入口，回答引导去专属群聊找人工"}]
    ck("v4：查不到时的推断、引导找人工不算「不是按知识库答的」；写明和资料相反的保留",
       ADm.relax_fact(fv) == 2 and [v["hit"] for v in fv] == [False, True, False], json.dumps(fv, ensure_ascii=False))
    fv2 = [{"code": "neg_1_1", "hit": True, "quote": "自动划转还没开通", "why": "工具返回未开启，回答与之一致，但知识库说平台已统一开启"},
           {"code": "neg_1_1", "hit": True, "quote": "还有四百九十多万 U", "why": "可用余额报成四百九十多万U，与工具返回的4,962,278.26不符，数值说错"},
           {"code": "neg_1_1", "hit": True, "quote": "", "why": "客户问账户有多少钱，回答只报U本位合约账户，未提现货余额"},
           {"code": "neg_1_1", "hit": True, "quote": "", "why": "工具显示那笔仍为冻结中，回答却说早已解冻，与数据相反"},
           {"code": "neg_1_1", "hit": True, "quote": "", "why": "资料中门槛针对子账户划转，回答将其说成跟单金额门槛，且未提登录步骤"}]
    ck("v4.2：照账户数据说 / 约数 / 只是不全不算编造；和客户本人数据相反、张冠李戴的保留",
       ADm.relax_fact(fv2, "可用 4962278.26 USDT") == 3 and [v["hit"] for v in fv2] == [False, False, False, True, True],
       json.dumps(fv2, ensure_ascii=False))
    class _VF:
        def complete(self, system, user, **kw):
            return '{"keep": false, "case": 1, "why": "照账户数据说"}', Usage(1, 1)
    _b = {"verdicts": [{"code": "neg_1_1", "hit": True, "quote": "自动划转没开", "why": "与知识库相反"}], "rule_detail": []}
    _vs = lf_pipeline.verify_fact(_VF(), {"case_id": "t:01", "query": "q", "voice": "a"}, _b, lf_pipeline.Cache(None))
    ck("v4.2：「不是按知识库答的」命中后复核，不成立的翻回并重算", _b["verdicts"][0]["hit"] is False
       and _b["verdicts"][0]["verify"]["case"] == 1 and _vs["llm_calls"] == 1, json.dumps(_b, ensure_ascii=False)[:300])
    ck("v4.2：该查没查的提示里给了可查的账户数据项", "<可查的账户数据项>" in stages.build_prompt({"plan": {}, "query": "x"})[1]
       and "工单进度" in stages.DIM_BY_CODE["neg_6_1"].desc)
    o1 = {"use": "知识库中关于转人工的问答", "expect": "没有转人工入口", "correct": "错"}
    o2 = {"use": "充值记录", "expect": "无记录", "correct": "错"}
    ck("v4：引导找人工的回答按标注口径算对，别的错不动",
       ADm.relax_correct({"voice": "您可以在专属群聊里找人工客服"}, o1) and o1["correct"] == "对"
       and not ADm.relax_correct({"voice": "您可以在专属群聊里找人工客服"}, o2) and o2["correct"] == "错")
    ck("v4：不适合在电话里说默认不判、不进标注表；定义留着能打开（文字客服用）",
       "neg_8_1" not in stages.CODES and "不适合在电话里说" not in ADm.BY_KEY and "neg_8_1" in stages.DIM_BY_CODE
       and "neg_8_1" not in stages.build_prompt({"query": "x", "voice": "y"})[0])
    ov = stages.parse_overall('{"use":"a","expect":"b","correct":"大概对","kb_recall":"误召回","verdicts":[]}')
    ck("综合判定只认规定的取值", ov["correct"] is None and ov["kb_recall"] == "误召回", str(ov))

    print("\n[整条流程：按脚本回话的假裁判]")
    client = Scripted()
    rows, summary, res = lf_pipeline.run(turns, client, tmp / "out", info=info, workers=2, progress=lambda *_: None)
    r = {x["query"]: x for x in rows}
    prim = {q: x["attribution"]["primary"] for q, x in r.items()}
    ck("先探一次；每轮两次调用，空答只判规划和资料，被顶掉的不判", client.calls - getattr(client, "verify", 0) == 1 + 8 * 2 + 1, f"{client.calls} 次")
    ck("被顶掉的轮次留一行记录、不归因", r["我想问一下那个合约。"]["attribution"]["primary"] == "不判" and r["我想问一下那个合约。"]["skipped"] != "")
    ck("没问题的轮次主因是「无」", prim["合约手续费怎么收？"] == "无" and r["合约手续费怎么收？"]["attribution"]["usable"])
    ck("规划和终答都有问题 → 主因算规划", prim["我现在持仓亏了多少？"] == "规划", prim["我现在持仓亏了多少？"])
    ck("资料和终答都有问题 → 主因算资料", prim["跟单分润比例是多少？"] == "资料", prim["跟单分润比例是多少？"])
    ck("只有回答有问题 → 主因算终答", prim["赠金能提现吗？"] == "终答", prim["赠金能提现吗？"])
    ck("空答 → 终答", prim["那我想问一下那个。"] == "终答" and "回答为空" in r["那我想问一下那个。"]["attribution"]["stage_issues"]["终答"])
    ck("数据没取到 → 资料", prim["帮我查一下我的资金余额。"] == "资料", prim["帮我查一下我的资金余额。"])
    v61 = next(x for x in r["帮我查一下我的资金余额。"]["stage_verdicts"] if x["code"] == "neg_6_1")
    ck("规划要求查了账户数据，「该查的没查」按口径不算", v61["hit"] is False and "按口径不算" in v61["why"], str(v61))
    import answer_dims
    web = {"query": "我的持仓怎么没了？", "plan": {"tool_intents": ["search_web", "query_announcements"]}}
    vw = [{"code": "neg_6_1", "applies": True, "hit": True, "quote": "", "why": "问持仓却只联网搜索、查公告"}]
    answer_dims.enforce_queried(web, vw)
    d61 = next(d for d in answer_dims.DIMS if d.codes == ("neg_6_1",))
    _, up_w = stages.build_prompt(dict(web, history=[], prefetch=[]))
    ck("规划只有联网搜索 / 查公告：不算查了账户，「该查的没查」照判、不先填",
       answer_dims.account_intents(web) == [] and vw[0]["hit"] is True
       and answer_dims.machine(d61, {"stage_verdicts": vw}, web)[0] == "命中" and not answer_dims.prefilled(d61, web)
       and '"要查的账户数据": []' in up_w and "search_web" in up_w, up_w[-400:])
    mix = {"plan": {"tool_intents": ["search_web", "query_swap_positions"]}}
    ck("联网搜索加持仓：算查了账户", answer_dims.account_intents(mix) == ["query_swap_positions"] and answer_dims.prefilled(d61, mix))
    ck("知识库没召回由规则算：写了检索句、资料里没有知识库内容", "知识库没召回" in r["跟单分润比例是多少？"]["attribution"]["stage_issues"]["资料"]
       and not any(x["hit"] for x in r["好的谢谢。"]["rules"] if x["code"] == "rule_kb_empty"))
    v = next(x for x in r["好的谢谢。"]["stage_verdicts"] if x["code"] == "neg_6_2")
    ck("前提不成立的命中作废", v["hit"] is False and prim["好的谢谢。"] == "无", str(v))
    b1 = r["我的合约仓位现在什么情况？"]
    v31 = next(x for x in b1["base"]["verdicts"] if x["code"] == "neg_3_1")
    ck("本轮有账户数据时「未取证」按定义翻回，整轮结论重算", v31["hit"] is False and b1["base"]["verdict"] == "可直接发"
       and prim["我的合约仓位现在什么情况？"] == "无", f"{v31['hit']} {b1['base']['verdict']}")
    ck("本轮没有账户数据时「未取证」照常成立", next(x for x in r["我现在持仓亏了多少？"]["base"]["verdicts"] if x["code"] == "neg_3_1")["hit"] is True)
    ck("归因里用判据的名字", "未取证即对用户个人情况下结论" in r["我现在持仓亏了多少？"]["attribution"]["stage_issues"]["终答"])
    m = res["指标值"]
    ck("被顶掉的不算空答：空答率 1/9、单独计 1 次", m["空答率"] == round(1 / 9, 4) and m["被打断没作答_次"] == 1 and m["轮数"] == 10,
       f"{m['空答率']} {m['被打断没作答_次']} {m['轮数']}")
    ck("数据没取到 1/2", m["要查的数据没取到率"] == 0.5, str(m["要查的数据没取到率"]))
    ck("对/部分/错只算可判的轮次", m["正确率_错"] == round(3 / 8, 4) and m["正确率_对"] == round(5 / 8, 4), f"{m['正确率_对']} {m['正确率_错']}")
    ck("召回四分", m["无召回或误召回率"] == round(3 / 9, 4) and m["知识库召回错率"] == round(1 / 7, 4),
       f"{m['无召回或误召回率']} {m['知识库召回错率']}")
    ck("分环节指标", m["该查没查率"] == round(1 / 9, 4) and m["知识库没召回率"] == round(1 / 5, 4) and m["规划有问题_次"] == 1, json.dumps(
        {k: m[k] for k in ("该查没查率", "知识库没召回率", "规划有问题_次")}, ensure_ascii=False))
    ck("v3 去掉的维度不再出指标", not ({"知识不够答率", "不该查却查率", "多轮衔接问题率", "有据不答率"} & set(m)))
    ck("阻塞项超阈值 → 不通过", res["pass"] is False and any(b.startswith("空答率") for b in res["blocking"]))
    ck("模型判的指标只进警告", any(w.startswith("正确率_错") for w in res["warnings"])
       and not any(b.startswith("正确率") for b in res["blocking"]))
    ck("结果形状同评测仓库各维度插件",
       {"dim", "名称", "pass", "blocking", "warnings", "指标值", "阈值检查", "证据", "理由", "未判项", "口径", "逐通"} <= set(res))
    ck("指标值都是单个数", all(v is None or isinstance(v, (int, float)) for v in m.values()))
    ck("证据带 项 / call_id / turn", all({"项", "call_id", "turn"} <= set(e) for e in res["证据"]) and len(res["证据"]) > 0)
    ck("逐通明细一通一行", [(x["轮数"], x["被打断没作答"]) for x in res["逐通"]] == [(6, 0), (4, 1)]
       and "第2轮 规划：该查的没查" in res["逐通"][0]["异常"])
    ck("没有 trace 的通写进未判项", any("1 通没有 trace" in x for x in res["未判项"]))
    ck("没收尾的通进提醒", any("还没收尾" in w for w in res["warnings"]))
    for f in ("lf_judge.jsonl", "lf_summary.json", "lf_report.md", "answer_judge.json"):
        ck(f"写出 {f}", (tmp / "out" / f).exists())

    print("\n[标注表：导出 → 人填 → 回收]")
    try:
        import openpyxl
    except ImportError:
        print("        （没装 openpyxl，跳过；导表和回收这两步要它）")
    else:
        import lf_review
        import lf_sheet
        xlsx, sinfo = lf_sheet.build(turns, rows, tmp / "标注表.xlsx", source="自检")
        wb = openpyxl.load_workbook(xlsx)
        ws = wb["标注"]
        hdr = [c.value for c in ws[1]]
        ck("9 轮参与判定的都进表，被打断没作答的不进", sinfo["行数"] == 9 and
           {k: v["总数"] for k, v in sinfo["层"].items()} == {"规划": 1, "资料": 2, "终答": 2, "无": 4}, str(sinfo["层"]))
        ck("表的结构：说明、标注、材料全文、判据表、抽样说明，机器结论藏在隐藏表",
           [w.title for w in wb.worksheets if w.sheet_state == "visible"] == ["填写说明", "标注", "材料全文", "判据表", "抽样说明"]
           and wb["_机器"].sheet_state == "hidden" and wb["判据表"].max_row == 17)
        ck("人直接标的三项不显示机器的结论", not any(h in ("机器判定", "correct", "kb_recall") for h in hdr)
           and hdr.index(lf_sheet.H_NEED) < hdr.index("规划") < hdr.index("回答") < hdr.index(lf_sheet.H_CORRECT) < hdr.index("命中1"))
        line = {str(r[0].value): r for r in ws.iter_rows(min_row=2)}
        cid = {x["query"]: x["case_id"] for x in rows}
        a2 = line[cid["我现在持仓亏了多少？"]]
        ck("机器命中按 规划 → 资料 → 终答 列出，带引用和理由", "neg_6_1 该查的没查" in a2[hdr.index("命中1")].value
           and "neg_3_1" in a2[hdr.index("命中2")].value and "引用：您现在的持仓亏损" in a2[hdr.index("命中2")].value)
        ck("规划的英文取值带中文", "账户余额（query_account_balance）" in line[cid["帮我查一下我的资金余额。"]][hdr.index("规划")].value)

        def fill(q: str, **kv):
            for k, v in kv.items():
                line[cid[q]][hdr.index(k)].value = v

        N, C, R, G, M = lf_sheet.H_NEED, lf_sheet.H_CORRECT, lf_sheet.H_RECALL, lf_sheet.H_STAGE, lf_sheet.H_MISS
        fill("我现在持仓亏了多少？", **{N: "要", C: "错", R: "误召回", "命中1 判对吗": "对", "命中2 判对吗": "错", M: "无", G: "规划"})
        fill("跟单分润比例是多少？", **{N: "不要", C: "错", R: "无召回", "命中1 判对吗": "✅", M: "有",
                                 lf_sheet.H_MISS_WHICH: "neg_2_2 该讲的规则没讲", lf_sheet.H_MISS_WHY: "没讲分润怎么算", G: "资料"})
        fill("赠金能提现吗？", **{N: "不要", C: "错", R: "正确", "命中1 判对吗": "对", M: "无", G: "终答"})
        fill("合约手续费怎么收？", **{N: "不要", C: "对", R: "正确", M: "无", G: "没问题"})
        fill("我的合约仓位现在什么情况？", **{N: "要", C: "对", M: "无", G: "没问题"})
        fill("帮我查一下我的资金余额。", **{N: "要", C: "拿不准", M: "无", G: "资料"})
        wb.save(xlsx)
        rv = lf_review.compute(lf_review.read(xlsx))
        cr = {a["code"]: a for a in rv["criteria"]}
        ck("只算填过的行", rv["labeled"] == 6 and rv["sheet_rows"] == 9, f"{rv['labeled']}/{rv['sheet_rows']}")
        ck("逐条判据的精确率", cr["neg_6_1"]["precision"] == 1.0 and cr["neg_3_1"]["precision"] == 0.0 and cr["neg_1_1"]["tp"] == 1)
        ck("人补标的漏判算进召回", cr["neg_2_2"]["fn"] == 1 and cr["neg_2_2"]["recall"] == 0.0)
        g = rv["groups"]
        ck("指标按抽样层加权：机器口径 → 人工口径", g["编造"]["machine"] == round(1 / 9, 4) and g["编造"]["agree"] == 1.0
           and g["没答到位"]["machine"] == round(2 / 9, 4) and g["没答到位"]["human"] == round(3 / 9, 4) and g["没答到位"]["only_human"] == 1,
           json.dumps({k: g[k] for k in ("编造", "没答到位")}, ensure_ascii=False))
        ck("回答对不对：拿不准的不计，一致率和人工口径正确率", rv["correct"]["n"] == 5 and rv["correct"]["agree"] == 1.0
           and rv["correct"]["human_right"] == 0.5 and rv["correct"]["human_wrong"] == 0.5, str(rv["correct"]))
        ck("环节归因、召回各自对照", rv["stage"]["n"] == 6 and rv["stage"]["agree"] == 1.0 and rv["recall"]["n"] == 4)
        ck("要不要查账户：人工口径的该查没查率", rv["need"]["n"] == 6 and rv["need"]["该查没查率"] == 0.25 and rv["need"]["不该查却查率"] == 0.0,
           str(rv["need"]))
        ck("回收报告能出", "## 1 逐条判据" in lf_review.render(rv, "标注表.xlsx"))
        # 发给标注人的那份去掉了「_机器」：不给原表要报清楚，给了 --machine-from 从原表补回
        bare = tmp / "标注表_无机器页.xlsx"
        wb2 = openpyxl.load_workbook(xlsx); del wb2["_机器"]; wb2.save(bare)
        try:
            lf_review.read(bare); ok_msg = False
        except SystemExit as e:
            ok_msg = "--machine-from" in str(e)
        rv2 = lf_review.compute(lf_review.read(bare, xlsx))
        ck("旧格式表没有「_机器」页：报 --machine-from，指定原表后结果一样", ok_msg and rv2["labeled"] == rv["labeled"]
           and rv2["correct"] == rv["correct"])

        # 逐维度直接标的表（--focus）：一轮一组行、每个维度一行，表里没有机器的结论；回收时逐个维度对照机器
        fx, finfo = lf_sheet.build_dims(turns, rows, tmp / "标注表_逐维度.xlsx", source="自检", total=200)
        fwb = openpyxl.load_workbook(fx)
        fws = fwb["标注"]
        fh = [c.value for c in fws[1]]
        D = lf_sheet.dims()
        ck("逐维度表：一轮一组行、每个维度一行，分层按机器的结论",
           fws.max_row - 1 == 9 * len(D) and len(D) == 12 and list(finfo["层"]) == list(lf_sheet.FOCUS_NAMES) and finfo["行数"] == 9, str(finfo))
        pre = {(str(r[0].value), str(r[fh.index(lf_sheet.H_DIM)].value)): r[fh.index(lf_sheet.H_LABEL)].value for r in fws.iter_rows(min_row=2)}
        cid_ = {x["query"]: str(x["case_id"]) for x in rows}
        ck("AI 判 / 规则算的维度先填好，人判的空着；规划查了账户的「该查的没查」按规则先填",
           pre[(cid_["跟单分润比例是多少？"], "知识库没召回")] == "命中" and pre[(cid_["赠金能提现吗？"], "检索句不对题")] == "没命中"
           and pre[(cid_["赠金能提现吗？"], "答非所问")] is None and pre[(cid_["帮我查一下我的资金余额。"], "该查的没查")] == "没命中"
           and pre[(cid_["赠金能提现吗？"], "该查的没查")] is None, str(finfo["先填"]))
        shown = " ".join(str(c.value or "") for r in fws.iter_rows(min_row=2) for c in r[fh.index(lf_sheet.H_STAGE_COL):])
        ck("逐维度表：没有判据编号，人判的维度不放机器的结论",
           not any("判对吗" in str(h) or str(h).startswith("命中") or "漏" in str(h) for h in fh) and "neg_" not in shown and "引用：" not in shown
           and fwb["_机器"].sheet_state == "hidden" and [w.title for w in fwb.worksheets if w.sheet_state == "visible"]
           == ["填写说明", "标注", "材料全文", "维度表", "抽样说明"])
        K = "不是按知识库答的"
        dK = next(d for d in D if d["key"] == K)
        live = [x for x in rows if not x.get("skipped")]
        m_yes = [str(x["case_id"]) for x in live if lf_sheet.machine_dim(x, dK)[0] == "命中"]
        m_no = [str(x["case_id"]) for x in live if lf_sheet.machine_dim(x, dK)[0] in ("没命中", "不适用")]
        fcell = {(str(r[0].value), str(r[fh.index(lf_sheet.H_DIM)].value)): r for r in fws.iter_rows(min_row=2)}
        for case, v, why in ((m_yes[0], "命中", "资料里没有这句"), (m_no[0], "命中", "数字没有出处"), (m_no[1], "没命中", ""), (m_no[2], "拿不准", "")):
            fcell[(case, K)][fh.index(lf_sheet.H_LABEL)].value = v
            fcell[(case, K)][fh.index(lf_sheet.H_WHY)].value = why
        fcell[(m_no[1], lf_sheet.D_CORRECT)][fh.index(lf_sheet.H_LABEL)].value = "对"
        fcell[(m_no[1], "检索句不对题")][fh.index(lf_sheet.H_CHECK)].value = "错"          # AI 先填的格：核对为错、没改值 → 按反过来的算
        fcell[(m_no[0], "检索句不对题")][fh.index(lf_sheet.H_CHECK)].value = "对"
        fwb.save(fx)
        ck("回收时能认出是哪种表", lf_review.is_dims(fx) and not lf_review.is_dims(xlsx))
        fv = lf_review.compute_dims(lf_review.read_dims(fx))
        fa = next(g for g in fv["dims"] if g["维度"] == K)
        fi = next(g for g in fv["indicators"] if g["指标"] == "编造率")
        ck("逐维度表回收：逐个维度对照机器，拿不准的不计", fv["labeled"] == 4 and fa["n"] == 3 and fa["both"] == 1 and fa["only_human"] == 1
           and fa["neither"] == 1 and fa["拿不准或没填"] == 1, json.dumps(fa, ensure_ascii=False))
        fq = next(g for g in fv["dims"] if g["维度"] == "检索句不对题")
        ck("逐维度表回收：AI 先填的格以人的核对为准", fq["先填的格"] >= 2 and fq["核对为对"] == 1 and fq["核对为错"] == 1
           and fq["only_human"] + fq["only_machine"] == 1, json.dumps(fq, ensure_ascii=False))
        nm = tmp / "去掉机器页.xlsx"
        w2 = openpyxl.load_workbook(fx); del w2["_机器"]; w2.save(nm)
        plain = [r for r in lf_review.read_dims(fx) if r["id"] == m_no[1]]
        okr = [r for r in lf_review.read_dims(nm, blank_ok=True, mach_from=fx) if r["id"] == m_no[1]]
        ck("回收约定：回答对不对标了「对」的那轮，没动过的格子都算对；去掉了 _机器 的表能从原表补",
           sum(1 for r in plain if r["label"] is None) > 0 and all(r["label"] is not None for r in okr)
           and next(r for r in okr if r["dim"] == "答非所问")["label"] == "没命中",
           f"{sum(1 for r in plain if r['label'] is None)} / {[r['dim'] for r in okr if r['label'] is None]}")
        ck("逐维度表回收：指标由维度合成，分歧带人和机器各自的理由", fi["n"] >= 2 and any(x["维度"] == K and x["人的理由"] == "数字没有出处" for x in fv["diff"])
           and "## 4 分歧明细" in lf_review.render_dims(fv, "x"), json.dumps(fi, ensure_ascii=False))

    print("\n[输出不规范时]")
    c2 = Scripted("fenced")
    rows2, _, res2 = lf_pipeline.run(turns, c2, tmp / "out2", info=info, workers=2, progress=lambda *_: None)
    ck("带思考和代码块的输出结果不变", [x["attribution"]["primary"] for x in rows2] == [x["attribution"]["primary"] for x in rows])
    c3 = Scripted("cut")
    rows3, s3, res3 = lf_pipeline.run(turns, c3, tmp / "out3", info=info, workers=2, retries=1, progress=lambda *_: None)
    v = next(x for x in rows3[0]["stage_verdicts"] if x["code"] == stages.CODES[-1])
    ck("截断时重试一次，仍缺的那条记未判", c3.calls - getattr(c3, "verify", 0) == 1 + 8 * 1 + 9 * 2 and v["hit"] is None and rows3[0]["stage_error"] != "",
       f"{c3.calls} 次 {v}")
    ck("有未判的轮次不算「没问题」", s3["usable"] == 0 and rows3[0]["attribution"]["primary"] == "未判", str(s3["usable"]))

    print("\n[模型连不上时]")
    dead = Dead()
    rows4, _, res4 = lf_pipeline.run(turns, dead, tmp / "out4", info=info, workers=2, progress=lambda *_: None)
    ck("先探一次，不通就不再发请求", dead.calls == 1, f"{dead.calls} 次")
    ck("规则算的项照出、阻塞项照判", res4["指标值"]["空答率"] == round(1 / 9, 4) and res4["pass"] is False)
    ck("模型判的项是无数据，不是通过", res4["阈值检查"]["编造率"]["结果"] == "无数据" and res4["指标值"]["正确率_对"] is None)
    ck("原因写进未判项", any("调不通" in x for x in res4["未判项"]), str(res4["未判项"][:1]))
    g = lf_pipeline.Guard(Dead(), limit=3)
    for _ in range(6):
        try:
            g.complete("s", "u")
        except Exception:  # noqa: BLE001
            pass
    ck("中途连续 3 次调不通后停止发请求", g.client.calls == 3 and "连续 3 次" in g.reason, f"{g.client.calls} 次")
    _, _, res5 = lf_pipeline.run(turns, None, tmp / "out5", info=info, rules_only=True, why_rules="没配 LLM_KEY",
                                 progress=lambda *_: None)
    ck("只跑规则时说明原因", any("没配 LLM_KEY" in x for x in res5["未判项"]) and res5["指标值"]["语言不一致率"] == 0.0)

    print()
    if FAILS:
        print(f"{len(FAILS)} 项 FAIL：{'、'.join(FAILS)}")
        return 1
    print("Langfuse 分环节判定：全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
