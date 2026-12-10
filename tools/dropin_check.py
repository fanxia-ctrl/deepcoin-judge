#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""干跑检查：把回答维度套进评测仓库后，能不能照评测仓库的方式跑通。

    python3 tools/dropin_check.py --company ~/全文件/voice-judger [--ref origin/main] [--run <跑批目录>] [--keep]

做的事（全部在临时目录里，评测仓库的检出一个字节都不动），和真推时的做法一样：
  1. git archive 取评测仓库指定版本的快照，在临时目录里建成一个 git 仓库（当作 main）
  2. 判定代码导出成一棵干净的目录树，用 git subtree add --squash 并进 packages/answerjudge（评测仓库对外部包的规定）
  3. 用 integrations/voice-judger/apply.py 套其余四处，提交；再套一遍确认可以重复执行
  4. 用评测仓库要求的 Python 3.12 跑：
       a. pytest judges/answer/test_run.py
       b. python judges/answer/run.py <run>                 插件单跑
       c. judge_run.judge_dims + report                      从评测仓库总入口调，出 Excel
       d. 平台维度清单读得到新文案；.gitlab-ci.yml 语法正确、有 test-answer
       e. test-answer 的两条命令，在只装了 PyYAML 和 pytest 的干净环境里跑
       f. 评测仓库自带的安全扫描 scripts/sec_scan.py，照 MR 机器人的方式只扫这次的改动；有阻断项就算不过
     <run> 默认是假通话（lf_fixture.demo_calls）；给了 --run 就用那批真实 trace（只读，结果写在临时目录）
默认不带任何 LLM 配置跑，b / c 只验证规则算的部分和整条接线；模型判的部分由 cli.py selftest 覆盖。
  --with-llm   保留环境变量里的 LLM_BASE / LLM_KEY / LLM_MODEL（评测仓库的配置项名），b / c 真调模型，验证接入层那条配置通路
  --cache F    把一份已有的判定缓存（data/runs/<名字>/cache-*.jsonl）先放进去：同样的轮次不再调模型，直接出结果
  --save DIR   把 c 出的 Excel 和回答维度结果拷一份到 DIR
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "integrations" / "voice-judger"))
import apply as plugin_apply  # noqa: E402  套用五处改动的脚本

PY = ["uv", "run", "--quiet", "--python", "3.12", "--with", "pyyaml", "--with", "openpyxl", "--with", "requests",
      "--with", "pytest", "python"]
LEAN = ["uv", "run", "--quiet", "--python", "3.12", "--no-project", "--with", "pyyaml>=6.0", "--with", "pytest>=8", "python"]   # CI 任务的环境

DRIVER = r'''
import json, sys
from pathlib import Path
import judge_run as J
from openpyxl import load_workbook
run = Path(sys.argv[1])
res = J.judge_dims(run, ["answer"])
r = res["answer"]
meta = {"run": str(run), "维度": ["answer"], "总结论": r.get("status"), "题集": "", "并发": 1, "客户端": "half"}
xlsx, _ = J.report(run, meta, res)
wb = load_workbook(xlsx)
ws = wb["整体"]
rows = [[c.value for c in row] for row in ws.iter_rows()]
line = next(x for x in rows if x and x[0] == "回答")
print(json.dumps({"status": r.get("status"), "理由": r.get("理由"), "sheets": wb.sheetnames,
                  "整体页_回答行": [str(v)[:90] if v else v for v in line],
                  "整体页_指标行数": sum(1 for x in rows if x and x[0] in (r.get("指标值") or {})),
                  "明细页行数": wb[wb.sheetnames[-1]].max_row, "xlsx": xlsx.name}, ensure_ascii=False))
'''

CHECK = r'''
import importlib.util, json, yaml
sp = importlib.util.spec_from_file_location("recipes", "service/recipes.py")
m = importlib.util.module_from_spec(sp)
sp.loader.exec_module(m)
ci = yaml.safe_load(open(".gitlab-ci.yml", encoding="utf-8"))
import judge_run as J
print(json.dumps({"label": dict(m.DIM_OPTIONS)["answer"], "desc_ok": "以及要 Langfuse trace 的回答" in m.RECIPES["run_custom"]["desc"],
                  "ci_script": ci["test-answer"]["script"], "ci_jobs": sum(1 for v in ci.values() if isinstance(v, dict) and "script" in v),
                  "dims_answer": list(J.DIMS["answer"][:2]), "doc_ok": "以及 answer（要这批通话的 Langfuse trace" in (J.__doc__ or "")}, ensure_ascii=False))
'''


def sh(cmd, cwd, env, title) -> tuple[int, str]:
    print(f"\n── {title}")
    p = subprocess.run(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out = p.stdout.strip()
    print("\n".join("   " + x for x in out.splitlines()[-14:]))
    print(f"   → 退出码 {p.returncode}")
    return p.returncode, out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--company", required=True, help="评测仓库的本地检出（只读取，不改）")
    ap.add_argument("--ref", default="origin/main")
    ap.add_argument("--run", default="", help="真实跑批目录（里面有 traces/）；不给就用假通话")
    ap.add_argument("--keep", action="store_true", help="跑完保留临时目录")
    ap.add_argument("--with-llm", action="store_true", help="保留 LLM_BASE / LLM_KEY / LLM_MODEL，真调模型")
    ap.add_argument("--cache", default="", help="已有的判定缓存文件，先放进产出目录")
    ap.add_argument("--save", default="", help="把 Excel 和 answer_judge.json 拷到这个目录")
    a = ap.parse_args()
    company = Path(a.company).expanduser()
    tmp = Path(tempfile.mkdtemp(prefix="dropin_"))
    vj = tmp / "voice-judger"
    vj.mkdir()
    rev = subprocess.check_output(["git", "-C", str(company), "rev-parse", "--short", a.ref], text=True).strip()
    ar = subprocess.Popen(["git", "-C", str(company), "archive", a.ref], stdout=subprocess.PIPE)
    subprocess.check_call(["tar", "-x", "-C", str(vj)], stdin=ar.stdout)
    ar.wait()
    print(f"评测仓库快照 {a.ref} = {rev} → {vj}")

    def git(cwd, *args) -> str:
        return subprocess.check_output(["git", "-c", "user.name=dropin", "-c", "user.email=dropin@example.invalid", "-c", "commit.gpgsign=false",
                                        "-c", "advice.detachedHead=false", *args], cwd=str(cwd), text=True, stderr=subprocess.STDOUT)

    fails = []
    try:
        git(vj, "init", "-q", "-b", "main")
        git(vj, "add", "-A")
        git(vj, "commit", "-q", "-m", f"snapshot {rev}")
        base = git(vj, "rev-parse", "HEAD").strip()
        exp = tmp / "export"
        n_exp = plugin_apply.export_tree(exp)
        git(exp, "init", "-q", "-b", "export")
        git(exp, "add", "-A")
        git(exp, "commit", "-q", "-m", "answerjudge export")
        git(vj, "subtree", "add", "--prefix=packages/answerjudge", str(exp), "export", "--squash", "-m", "packages/answerjudge: sync deepcoin-judge export（干跑）")
        print(f"   subtree 并入：packages/answerjudge/ {n_exp} 个文件")
        log = plugin_apply.apply(vj, package=False)
        again = plugin_apply.apply(vj, package=False)
        git(vj, "add", "-A")
        git(vj, "commit", "-q", "-m", "judges/answer：回答维度插件接入（干跑）")
    except (plugin_apply.Mismatch, ValueError) as exc:
        print(f"FAIL：套用改动时停下了 —— {exc}")
        shutil.rmtree(tmp, ignore_errors=True)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"FAIL：git 这一步没成 —— {' '.join(exc.cmd[-4:])}\n{exc.output[-600:]}")
        shutil.rmtree(tmp, ignore_errors=True)
        return 1
    for line in log:
        print("   " + line)
    if not all("已是新的" in x for x in again if not x.startswith("放了")):
        fails.append("重复套用又改了一遍，脚本不是可重复执行的")
    same = sorted(str(f.relative_to(exp)) for f in exp.rglob("*") if f.is_file() and ".git" not in f.parts) == \
        sorted(str(f.relative_to(vj / "packages" / "answerjudge")) for f in (vj / "packages" / "answerjudge").rglob("*") if f.is_file())
    if not same:
        fails.append("subtree 并进去的文件和导出的目录树对不上")
    changed = [x for x in git(vj, "diff", "--name-only", base, "HEAD").splitlines() if x.strip()]
    outside = [x for x in changed if not x.startswith(("packages/answerjudge/", "judges/answer/")) and x not in ("judge_run.py", "service/recipes.py", ".gitlab-ci.yml")]
    print(f"   这次改动共 {len(changed)} 个文件，五处之外的：{outside or '没有'}")
    if outside:
        fails.append("改到了五处之外的文件")

    run = tmp / "run"
    if a.run:
        src = Path(a.run).expanduser()
        run.mkdir()
        (run / "traces").symlink_to(src / "traces", target_is_directory=True)
        for f in ("db_calls.json", "run.json"):
            if (src / f).exists():
                shutil.copy(src / f, run / f)
        print(f"数据：{src} 的 trace（只读）")
    else:
        sys.path.insert(0, str(ROOT / "judge"))
        import lf_fixture
        lf_fixture.make_run(run, lf_fixture.demo_calls(), missing=["cccccccc-0000-4000-8000-000000000003"])
        print("数据：假通话 2 通 10 轮 + 1 通没有 trace")

    drop = ("JUDGE_", "NACOS_", "VOICE_JUDGER_") + (() if a.with_llm else ("LLM_",))
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
    if a.cache:
        (run / "answer_judge").mkdir(parents=True, exist_ok=True)
        shutil.copy(Path(a.cache).expanduser(), run / "answer_judge" / Path(a.cache).name)
        print(f"判定缓存：{Path(a.cache).name}")
    if a.with_llm:
        print(f"LLM：{env.get('LLM_MODEL', '（没设 LLM_MODEL）')}（b / c 真调模型）" if env.get("LLM_KEY") else "LLM：--with-llm 但环境里没有 LLM_KEY")
    env.update(DATA_DIR=str(tmp / "data"), RESULTS_DIR=str(tmp / "results"), TESTSET_DIR=str(tmp / "testset"), PYTHONIOENCODING="utf-8")

    rc, out = sh(PY + ["-m", "pytest", "judges/answer/test_run.py", "-q", "-p", "no:cacheprovider"], vj, env, "a. 接入层的测试（pytest）")
    if rc != 0:
        fails.append("pytest")
    rc, out = sh(PY + ["judges/answer/run.py", str(run)], vj, env, "b. 插件单跑：python judges/answer/run.py <run>")
    f = run / "answer_judge.json"
    if not f.exists():
        fails.append("插件单跑没写出 answer_judge.json")
    else:
        r = json.loads(f.read_text(encoding="utf-8"))
        print(f"   → pass={r['pass']}　{r['理由']}　读取方式：{(r.get('样本') or {}).get('读取方式')}")
        if (r.get("样本") or {}).get("读取方式") != "judges.common_trace":
            fails.append("没有走评测仓库的统一读取工具")
        if a.with_llm:
            sm = r.get("样本") or {}
            print(f"   → 模型判定：{sm.get('模型判定')}　{sm.get('裁判')}　判完整 {sm.get('分环节判完整')} / {r['指标值'].get('参与判定轮数')} 轮　{sm.get('模型判定说明')}")
            if sm.get("模型判定") != "模型" or not sm.get("分环节判完整"):
                fails.append("带了 LLM 配置但模型没判成")
        if rc != (0 if r["pass"] else 1):
            fails.append("插件退出码和结论不一致")
    (vj / "_driver.py").write_text(DRIVER, encoding="utf-8")
    rc, out = sh(PY + ["_driver.py", str(run)], vj, env, "c. 从评测仓库总入口调：judge_dims + report（出 Excel）")
    try:
        d = json.loads(out.splitlines()[-1])
        print(f"   → 状态 {d['status']}；Excel 的页：{d['sheets']}；整体页指标 {d['整体页_指标行数']} 行；明细页 {d['明细页行数']} 行")
        if d["status"] not in ("PASS", "FAIL") or "回答·明细" not in d["sheets"] or d["整体页_指标行数"] < 20:
            fails.append("总入口的结果或 Excel 不对")
    except (ValueError, IndexError, KeyError):
        fails.append("总入口没跑通")
    if a.save:
        dst_dir = Path(a.save).expanduser()
        dst_dir.mkdir(parents=True, exist_ok=True)
        for f in list(run.glob("评测_*.xlsx")) + [run / "answer_judge.json", run / "answer_judge" / "lf_report.md",
                                                  run / "answer_judge" / "lf_judge.jsonl"]:
            if f.exists():
                shutil.copy(f, dst_dir / f.name)
        print(f"   结果拷到 {dst_dir}")

    (vj / "_check.py").write_text(CHECK, encoding="utf-8")
    rc, out = sh(PY + ["_check.py"], vj, env, "d. 平台维度清单、总入口的维度表和说明、CI 配置")
    try:
        d = json.loads(out.splitlines()[-1])
        if ("未接入" in d["label"] or "规则项" not in d["label"] or not d["desc_ok"] or len(d["ci_script"]) != 3
                or d["dims_answer"] != ["回答", "judges.answer.run"] or not d["doc_ok"]):
            fails.append("平台文案、维度表或 CI 任务不对")
    except (ValueError, IndexError, KeyError):
        fails.append("平台维度清单或 CI 配置读不出来")
    clean = {k: os.environ[k] for k in ("HOME", "PATH") if k in os.environ}
    rc1, _ = sh(LEAN + ["packages/answerjudge/judge/lf_selftest.py"], vj, clean, "e1. CI 命令：python packages/answerjudge/judge/lf_selftest.py（只装 PyYAML、pytest）")
    rc2, _ = sh(LEAN + ["-m", "pytest", "-q", "judges/answer", "-p", "no:cacheprovider"], vj, clean, "e2. CI 命令：python -m pytest -q judges/answer（只装 PyYAML、pytest）")
    if rc1 or rc2:
        fails.append("CI 里的两条命令没过")

    # f. 评测仓库自带的安全扫描：MR 机器人就是这么跑的（--base/--head 只扫这次的改动），阻断项会挡合并
    scan_py = ["uv", "run", "--quiet", "--python", "3.12", "--no-project", "--with", "bandit", "--with", "pip-audit", "python"]
    p = subprocess.run(scan_py + ["scripts/sec_scan.py", ".", "--base", base, "--head", "HEAD", "--json"], cwd=str(vj), env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    print("\n── f. 安全扫描 scripts/sec_scan.py（只扫这次的改动，含 bandit / pip-audit）")
    try:
        sc = json.loads(p.stdout)
        print(f"   → 阻断 {len(sc['block'])} 条，警告 {len(sc['warn'])} 条　工具：{json.dumps(sc.get('tools'), ensure_ascii=False)[:200]}")
        for x in sc["block"]:
            print("   阻断：" + json.dumps(x, ensure_ascii=False)[:260])
        for x in sc["warn"]:
            print("   警告：" + json.dumps(x, ensure_ascii=False)[:260])
        if sc["block"]:
            fails.append(f"安全扫描有 {len(sc['block'])} 条阻断项")
        scan_summary = {"block": len(sc["block"]), "warn": len(sc["warn"])}
    except ValueError:
        print("   " + (p.stdout + p.stderr)[-500:])
        fails.append("安全扫描没跑出结果")
        scan_summary = None

    print()
    if a.keep:
        print(f"临时目录保留在 {tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
    if fails:
        print(f"FAIL：{'；'.join(fails)}")
        return 1
    print(f"干跑通过：评测仓库 {rev} 用 subtree 并入判定代码、套上其余四处后，测试、插件单跑、总入口出 Excel、平台清单、CI 命令全部通过；"
          f"安全扫描阻断 {scan_summary['block']} 条、警告 {scan_summary['warn']} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
