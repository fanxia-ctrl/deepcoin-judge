#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""deepcoin-judge 命令行。

    python3 cli.py probe                            一次真调用，验端点与 JSON mode
    python3 cli.py ingest  <bench跑批目录> --name X   把 turns.jsonl 收进 data/in/X/
    python3 cli.py check   <run>                    预检，不发请求
    python3 cli.py run     <run> [--llm auto]       判一遍
    python3 cli.py answer  <run>                    回答维度汇总（通过/阻塞项/指标），不调模型
    python3 cli.py sheet   <run|judge.jsonl>        导出人工复核 xlsx
    python3 cli.py review  <复核表.xlsx>            复核结果：逐判据精确率/召回率、漏判清单、抽权威口径
    python3 cli.py agree   <judge.jsonl> <labels>   人机一致率（老标注格式）
    python3 cli.py truth   <labels.xlsx>            抽权威口径
    python3 cli.py rubric                           打印判据表
    python3 cli.py selftest                         自检
    python3 cli.py serve   [--port 8787]            起异步服务（接口见 docs/service.md）
    python3 cli.py lf      <Langfuse跑批目录>        分环节判定（规划 / 资料 / 终答 + 归因），出回答维度结果
    python3 cli.py lf-sheet  <Langfuse跑批目录> --judge <判定产出目录>   导出给人填的标注表（校准裁判用）
    python3 cli.py lf-review <标注表.xlsx>           回收标注表：逐条判据精确率 / 漏判、各项指标的人机一致率
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "judge"))


def load_config() -> None:
    import os
    for name in ("config.env", "judge/config.env"):
        cfg = ROOT / name
        if not cfg.exists():
            continue
        for line in cfg.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def _load(a) -> tuple[list[dict], dict]:
    import adapters
    turns = [t for t in adapters.load(a.source, a.run) if adapters.ok(t)]
    if a.limit:
        turns = turns[:a.limit]
    truth = {}
    if getattr(a, "no_truth", False):
        return turns, truth
    tp = a.truth or (ROOT / "data/labels/truth.jsonl")
    if tp and Path(tp).exists():
        for line in Path(tp).read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                truth[r["case_id"]] = r.get("truth") or ""
    return turns, truth


def cmd_run(a) -> int:
    load_config()
    import llm, pipeline, report, rubric, sheet
    from rubric import groups
    turns, truth = _load(a)
    from rubric import THEMES as themes
    grps = groups(a.group, themes)
    client = llm.get_client(a.llm)
    out_dir = Path(a.out or ROOT / "data/runs" / Path(a.run).name)
    out_dir.mkdir(parents=True, exist_ok=True)
    n_tips = sum(len(th.tips) for th in themes)
    print(f"judge: {len(turns)} 轮 × {len(grps)} 组（--group {a.group}）= "
          f"约 {len(turns) * len(grps)} 次调用，模型 {client.name}，"
          f"判据 {n_tips} 条，权威口径 "
          f"{'不用（--no-truth，T1 以召回切片为口径）' if getattr(a, 'no_truth', False) else str(len(truth)) + ' 条'}")
    t0 = time.perf_counter()
    rows, cache = pipeline.run(
        turns, client, truth, grps, workers=a.workers,
        cache_path=None if a.no_cache else out_dir / "cache.jsonl",
        retries=a.retries, evidence_chars=a.evidence_chars, downstream=a.downstream,
        samples=a.samples, vote_k=a.vote_k, temperature=a.temp)
    (out_dir / "judge.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    report.write(rows, turns, out_dir / "report.md",
                 {"source": Path(a.run).name, "llm": client.name, "group": a.group,
                  "samples": a.samples, "vote_k": a.vote_k or (a.samples // 2 + 1),
                  "temp": a.temp,
                  "elapsed": time.perf_counter() - t0,
                  "fingerprints": sorted(llm.SEEN_FINGERPRINTS),
                  "rubric": rubric.fingerprint()})
    print(f"\nOK {out_dir / 'judge.jsonl'}\nOK {out_dir / 'report.md'}")
    try:
        sheet.build(rows, out_dir / "复核表.xlsx")
        print(f"OK {out_dir / '复核表.xlsx'}　← 发给标注的就是这张")
    except ImportError:
        print("！ 没装 openpyxl，复核表没导出（判定结果已经写好了）。"
              "\n   pip3 install openpyxl 之后：python3 cli.py sheet " + str(out_dir))
    print(f"   调用 {sum(r.get('llm_calls', 0) for r in rows)} 次（缓存命中 {cache.hits}）"
          f"　token 入 {sum(r.get('prompt_tokens', 0) for r in rows):,}"
          f" 出 {sum(r.get('completion_tokens', 0) for r in rows):,}")
    bad = [r for r in rows if not r.get("complete")]
    if bad:
        print(f"   {len(bad)} 条判定不完整（缺材料或判据组失败），不计入结论")
    if any(t.get("call_id") for t in turns) and not a.limit:
        # 通话库来的批次顺手出回答维度汇总；--limit 是试跑，样本不全不出
        _answer(a.run, a.source, out_dir)
    return 0


def _answer(run: Path, source: str, out_dir: Path) -> int:
    import adapters, voice_metrics
    f = out_dir / "judge.jsonl"
    if not f.exists():
        print(f"{f} 不存在 —— 先 python3 cli.py run {run}")
        return 1
    rows = [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
    turns = adapters.load(source, run)          # 全部轮次，空答也要，空答率的分母是它
    res = voice_metrics.write(turns, rows, out_dir / "answer_judge.json")
    print("\n" + voice_metrics.brief(res) + f"\nOK {out_dir / 'answer_judge.json'}")
    return 0


def cmd_answer(a) -> int:
    return _answer(a.run, a.source, Path(a.out or ROOT / "data/runs" / Path(a.run).name))


def cmd_ingest(a) -> int:
    import shutil
    src = Path(a.run_dir).resolve()
    if not (src / "turns.jsonl").exists():
        print(f"{src} 里没有 turns.jsonl —— 先在 voice_agent_v3 里跑 python3 bench/extract_run.py <run>")
        return 1
    dst = ROOT / "data/in" / a.name
    dst.mkdir(parents=True, exist_ok=True)
    for n in ("turns.jsonl", "manifest.json"):
        if (src / n).exists():
            shutil.copy2(src / n, dst / n)
    n = sum(1 for l in (dst / "turns.jsonl").read_text(encoding="utf-8").splitlines() if l.strip())
    print(f"OK {dst}/turns.jsonl  {n} 轮\n   git add data/in && git commit && git push，服务器上 pull 后："
          f"\n   python3 cli.py run data/in/{a.name}")
    return 0


def cmd_check(a) -> int:
    load_config()
    import preflight
    turns, truth = _load(a)
    return preflight.run(turns, truth, a)


def cmd_sheet(a) -> int:
    import sheet
    return sheet.main(a.judge, a.out, a.vs)


def cmd_review(a) -> int:
    import review
    return review.main(a.review, a.out, a.truth_out, a.judge)


def cmd_agree(a) -> int:
    import agreement
    return agreement.main(a.judge_jsonl, a.labels, a.out)


def cmd_truth(a) -> int:
    import make_truth
    return make_truth.main(a.labels, a.out or ROOT / "data/labels/truth.jsonl")


def cmd_lf(a) -> int:
    """Langfuse 分环节判定。实现在 judge/lf_cli.py（并入评测仓库时带的是那个入口），这里只多做一步：读本仓库的 config.env。"""
    load_config()
    import lf_cli
    return lf_cli.cmd_lf(a, default_out=ROOT / "data" / "runs")


def cmd_probe(a) -> int:
    load_config()
    import probe
    return probe.run()


def cmd_rubric(a) -> int:
    import rubric
    print(rubric.summary())
    return 0


def cmd_selftest(a) -> int:
    import lf_selftest
    import selftest
    rc = selftest.main()
    print("\n" + "=" * 20 + " Langfuse 分环节判定 " + "=" * 20)
    return lf_selftest.main() or rc


def cmd_serve(a) -> int:
    load_config()
    import llm
    from service.app import serve
    try:
        client = llm.get_client(a.llm)
    except NotImplementedError as exc:
        print(exc)
        return 1
    return serve(a.host, a.port, a.data, client, workers=a.workers)


def main() -> int:
    ap = argparse.ArgumentParser(prog="deepcoin-judge")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_run_args(p):
        p.add_argument("run", type=Path, help="跑批产物目录或 jsonl")
        p.add_argument("--source", default="auto", choices=("auto", "voice_run", "jsonl"))
        p.add_argument("--truth", type=Path, default=None)
        p.add_argument("--limit", type=int, default=0)
        p.add_argument("--group", default="one", choices=("one", "bundle", "theme"),
                       help="one 一次输入判全部判据（默认）· bundle 按材料需求合并 · "
                            "theme 一主题一次，调 prompt 时用")
        p.add_argument("--evidence-chars", type=int, default=4000)
        p.add_argument("--no-truth", action="store_true",
                       help="不读 truth.jsonl；T1 改以召回切片为口径，14 条判据照判")

    p = sub.add_parser("run"); add_run_args(p)
    p.add_argument("--llm", default="auto", choices=("auto", "mock", "dify", "openai"))
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--retries", type=int, default=1)
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--downstream", action="store_true",
                   help="传入的是 gateway 之后的文本，此时才查 TTS 标记（R4）")
    p.add_argument("--samples", type=int, default=1,
                   help="同一组判据判几遍做多数表决。同配置重跑本来就有抖动，"
                        "表决把抖动换成稳定性，代价是成倍的调用")
    p.add_argument("--vote-k", dest="vote_k", type=int, default=0,
                   help="命中票数达到几票才算命中，默认过半")
    p.add_argument("--temp", type=float, default=0.0,
                   help="采样温度。>0 给 --samples 更多样性，单次判定用 0")
    p.add_argument("-o", "--out", type=Path, default=None)
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("ingest")
    p.add_argument("run_dir", type=Path, help="voice_agent_v3/bench/runs/<run_id>（或 runs/latest）")
    p.add_argument("--name", required=True, help="data/in/ 下的目录名，如 evalset-v1-base")
    p.set_defaults(fn=cmd_ingest)

    p = sub.add_parser("check"); add_run_args(p); p.set_defaults(fn=cmd_check)

    p = sub.add_parser("answer")
    p.add_argument("run", type=Path, help="判过的那批数据（data/in/<name>）")
    p.add_argument("--source", default="auto", choices=("auto", "voice_run", "jsonl"))
    p.add_argument("--out", type=Path, default=None, help="judge.jsonl 所在目录，默认 data/runs/<name>")
    p.set_defaults(fn=cmd_answer)

    p = sub.add_parser("sheet")
    p.add_argument("judge", type=Path, help="judge 输出目录或 judge.jsonl")
    p.add_argument("-o", "--out", type=Path, default=None)
    p.add_argument("--vs", type=Path, default=None,
                   help="已核过的复核表。给了就只导**这张表没裁过**的命中 —— "
                        "封闭世界口径下，没被问到的命中一律算 FP，补核这批才能打开精确率天花板")
    p.set_defaults(fn=cmd_sheet)

    p = sub.add_parser("review")
    p.add_argument("review", type=Path, help="人核过的复核表 xlsx")
    p.add_argument("-o", "--out", type=Path, default=None)
    p.add_argument("--truth-out", type=Path, default=None,
                   help="把复核里的事实抽成权威口径并入这个 truth.jsonl（不给就不抽）")
    p.add_argument("--judge", type=Path, default=None,
                   help="拿这张复核表当 GT，对照新一轮的 judge.jsonl 算指标")
    p.set_defaults(fn=cmd_review)

    p = sub.add_parser("agree")
    p.add_argument("judge_jsonl", type=Path)
    p.add_argument("labels", type=Path)
    p.add_argument("-o", "--out", type=Path, default=None)
    p.set_defaults(fn=cmd_agree)

    p = sub.add_parser("truth")
    p.add_argument("labels", type=Path)
    p.add_argument("-o", "--out", type=Path, default=None)
    p.set_defaults(fn=cmd_truth)

    import lf_cli
    lf_cli.add_parsers(sub)                 # lf / lf-sheet / lf-review，参数只在 judge/lf_cli.py 写一份
    sub.choices["lf"].set_defaults(fn=cmd_lf)

    sub.add_parser("probe").set_defaults(fn=cmd_probe)
    sub.add_parser("rubric").set_defaults(fn=cmd_rubric)
    sub.add_parser("selftest").set_defaults(fn=cmd_selftest)

    p = sub.add_parser("serve")
    p.add_argument("--host", default="127.0.0.1",
                   help="默认只听本机；对外提供服务用 0.0.0.0，并配好 JUDGE_SERVICE_KEYS")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--workers", type=int, default=4,
                   help="全局并发上限，所有任务共用。上游只有一台 vLLM，别开太大")
    p.add_argument("--llm", default="auto", choices=("auto", "mock", "dify", "openai"))
    p.add_argument("--data", type=Path, default=ROOT / "data/service",
                   help="任务库、模型缓存、每个任务的产物都放这里")
    p.set_defaults(fn=cmd_serve)

    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
