#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Langfuse 分环节判定的命令行入口（只含这条流程用到的命令；并入评测仓库时带的就是这个入口）。

    python3 judge/lf_cli.py lf <Langfuse跑批目录> --out <产出目录> [--llm openai|mock|rules] [--only-zh]
    python3 judge/lf_cli.py lf-sheet <Langfuse跑批目录> --judge <判定产出目录>     导出给人填的标注表
    python3 judge/lf_cli.py lf-review <标注表.xlsx>                               回收标注表，算人机一致率
    python3 judge/lf_cli.py selftest                                              自检（假通话 + 假裁判，不联网）

模型配置只从环境变量读（JUDGE_BASE_URL / JUDGE_API_KEY / JUDGE_MODEL …），这里不读任何配置文件。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def cmd_lf(a, default_out: Path | None = None) -> int:
    """读 <run>/traces（评测仓库 pull_traces 的产出）→ 每轮判定 → 回答维度结果。"""
    import lf_pipeline
    import lf_source
    import voice_metrics
    from llm import get_client

    run = Path(a.run)
    turns, info = lf_source.load_run_ex(run)
    if getattr(a, "only_zh", False):                  # judge 先只做中文：外语轮判定前排除（和评测仓库总入口同一个判法）
        keep = [t for t in turns if lf_source.is_zh(t.get("query")) and lf_source.is_zh(t.get("user_text"))]
        info["excluded_foreign"] = len(turns) - len(keep)
        turns = keep
    if a.limit:
        turns = turns[:a.limit]
    out = Path(a.out) if a.out else (default_out or HERE.parent / "data" / "runs") / (a.name or f"lf-{run.name}")
    rules_only = a.llm == "rules"
    try:
        client = None if rules_only else get_client(a.llm)
    except NotImplementedError as exc:
        print(exc)
        return 1
    print(f"读取方式：{info['reader']}　{info['calls']} 通 / {len(turns)} 轮"
          f"　无 trace 不判 {len(info['no_trace'])} 通　没收尾 {len(info['partial'])} 通"
          + (f"　排除外语轮 {info['excluded_foreign']} 轮" if info.get("excluded_foreign") else ""))
    print(f"裁判：{'只跑规则，不调模型' if rules_only else getattr(client, 'name', '')}　→ {out}")
    t0 = time.time()
    rows, summary, res = lf_pipeline.run(turns, client, out, info=info, workers=a.workers, retries=a.retries,
                                         rules_only=rules_only, why_rules=a.why_rules, max_fail=a.max_fail)
    print(voice_metrics.brief(res))
    for x in res.get("未判项") or []:
        print(f"  未判  {x[:160]}")
    print(f"主因分布：{summary['primary']}　模型调用 {summary['llm_calls']} 次　用时 {time.time() - t0:.0f}s")
    print(f"产出：{out}/lf_report.md、answer_judge.json、lf_judge.jsonl")
    return 0


def cmd_lf_sheet(a) -> int:
    import lf_sheet
    return lf_sheet.main([Path(x) for x in a.run], [Path(x) for x in a.judge], a.out, a.n_final, a.n_clean, a.seed, a.focus, a.total, a.keep)


def cmd_lf_review(a) -> int:
    import lf_review
    return lf_review.main(a.sheet, a.out, a.blank_ok, a.machine_from)


def cmd_selftest(a) -> int:
    import lf_selftest
    return lf_selftest.main()


def add_parsers(sub) -> None:
    """把这几个子命令挂到一个 argparse 的 subparsers 上（本仓库的 cli.py 也用它，两边参数只写一份）。"""
    p = sub.add_parser("lf")
    p.add_argument("run", help="Langfuse 跑批目录（里面有 traces/<call_id>.json 和 index.json）")
    p.add_argument("--name", default="", help="产出目录名，默认 lf-<run目录名>")
    p.add_argument("--out", default="", help="产出目录（给了就不用 --name）")
    p.add_argument("--llm", default="auto", choices=("auto", "openai", "dify", "mock", "rules"),
                   help="rules = 只跑规则不调模型；mock = 模拟裁判，只验证流程")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--retries", type=int, default=1)
    p.add_argument("--why-rules", default="", help="--llm rules 时，把「为什么没调模型」记进结果（例如：没配 LLM_KEY）")
    p.add_argument("--max-fail", type=int, default=3, help="模型连续调不通几次就停（后面只跑规则）")
    p.add_argument("--only-zh", action="store_true", help="只评中文：客户这句话不是中文的轮次判定前排除")
    p.set_defaults(fn=cmd_lf)

    p = sub.add_parser("lf-sheet")
    p.add_argument("run", nargs="+", help="Langfuse 跑批目录（要里面的资料原文）；可以给几个，合起来抽")
    p.add_argument("--judge", required=True, nargs="+", help="lf 的产出目录（或里面的 lf_judge.jsonl）；和跑批目录按顺序一一对应")
    p.add_argument("-o", "--out", type=Path, default=None, help="默认写到判定产出目录下的 标注表.xlsx")
    p.add_argument("--n-final", type=int, default=45, help="机器判主因在终答的轮次抽多少（规划、资料两层全取）")
    p.add_argument("--n-clean", type=int, default=45, help="机器没发现问题的轮次抽多少（用来找漏判）")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--focus", action="store_true",
                   help="逐维度直接标的表：共抽 --total 轮，每个维度一行，人直接标有没有命中和理由（表里没有机器的结论）；抽样重点照顾机器和期望差得多的几项")
    p.add_argument("--total", type=int, default=200, help="--focus 时一共抽多少轮")
    p.add_argument("--keep", type=Path, default=None, help="--focus 时沿用这张旧表的同一批轮次和抽样层（判定产出里只要有这些轮次就行）")
    p.set_defaults(fn=cmd_lf_sheet)

    p = sub.add_parser("lf-review")
    p.add_argument("sheet", type=Path, help="人填过的标注表 xlsx")
    p.add_argument("-o", "--out", type=Path, default=None)
    p.add_argument("--blank-ok", action="store_true",
                   help="标注约定：一轮的「回答对不对」标了「对」，这轮没动过的格子都算对（先填的算核对为对，人判维度空着算没命中）")
    p.add_argument("--machine-from", type=Path, default=None, help="表里没有「_机器」页时（发给标注人前去掉了），从这张原表补")
    p.set_defaults(fn=cmd_lf_review)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="answerjudge", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    add_parsers(sub)
    sub.add_parser("selftest").set_defaults(fn=cmd_selftest)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
