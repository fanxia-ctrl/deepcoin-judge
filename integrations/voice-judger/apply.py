#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把回答维度套进评测仓库（voice-judger）的一份检出或快照。只动文件，不提交、不推送。

    python3 integrations/voice-judger/apply.py <评测仓库目录> [--check]

五处（清单和原因见同目录 README.md）：
  1 judges/answer/        放接入层的 4 个文件；README 里「插件接口（待实现）」一节换成已实现的说明
  2 packages/answerjudge/ 放判定代码：只带 Langfuse 分环节判定这条流程实际用到的文件（从入口顺着 import 找出来的），别的不带
  3 judge_run.py          维度表 answer 一行；文件头「现在能判的」说明
  4 service/recipes.py    平台维度清单的文案；配方说明
  5 .gitlab-ci.yml        加 test-answer 任务

每处都先核对原文：对得上才改，已经改过就跳过，对不上（评测仓库那边动过）就停下来报出是哪一处，不硬改。
放判定代码之前先扫一遍要带过去的文件，有本机路径、邮箱、凭证、内部地址就停。
--check 只核对和扫描，不写任何文件。

评测仓库对外部包的规定是用 git subtree --squash 并入、源仓库为上游。真推时第 2 处不走拷贝：
  python3 integrations/voice-judger/apply.py --export <目录>     先把要带的文件导出成一棵干净的目录树（提交成导出分支）
  git subtree add --prefix=packages/answerjudge <本仓库> <导出分支> --squash
  python3 integrations/voice-judger/apply.py <评测仓库目录> --no-package   再套其余四处
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]                      # 本仓库根
PLUGIN = HERE / "judges" / "answer"
PLUGIN_FILES = ["__init__.py", "run.py", "thresholds.yaml", "test_run.py"]
ENTRY = ["lf_cli.py", "lf_selftest.py", "lf_fixture.py"]       # 从这几个文件顺着 import 找，找到的才带
DATA_FILES = ["answer_thresholds_lf.json", "answer_thresholds.json"]
PACKAGE_README = """# answerjudge

回答维度的判定代码：读一批通话的 Langfuse trace，按 规划 / 资料 / 终答 三个环节逐轮判定，再把问题归到一个环节。
业务接入在 `judges/answer/`，那边用子进程调这里的命令行。只用 Python 标准库（导出和回收标注表另要 openpyxl）。

这个目录是从上游仓库 deepcoin-judge 导出的一部分（只含 Langfuse 分环节判定这条流程用到的文件），用 `git subtree --squash` 并入；
要改判定逻辑请改上游再同步，不要直接改这里。

```bash
python3 packages/answerjudge/judge/lf_cli.py lf <run目录> --out <产出目录> [--llm openai|rules] [--only-zh]
python3 packages/answerjudge/judge/lf_cli.py lf-sheet <run目录> --judge <产出目录>      # 导出给人填的标注表
python3 packages/answerjudge/judge/lf_cli.py lf-review <标注表.xlsx>                    # 回收标注表，算人机一致率
python3 packages/answerjudge/judge/lf_selftest.py                                       # 自检：假通话 + 假裁判，不联网
```

模型配置只从环境变量读（`JUDGE_BASE_URL` / `JUDGE_API_KEY` / `JUDGE_MODEL`），`judges/answer/run.py` 会把评测仓库的
`LLM_BASE` / `LLM_KEY` / `LLM_MODEL` 传进来。这里不读任何配置文件，也不带任何凭证。
"""

# 不该带进评测仓库的东西
HYGIENE = [
    ("本机路径", re.compile(r"/Users/[A-Za-z0-9_.-]+|/home/[a-z][a-z0-9_-]*/")),
    ("邮箱", re.compile(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")),
    ("凭证", re.compile(r"sk-[A-Za-z0-9]{12,}|pk-lf-[A-Za-z0-9-]{8,}|Bearer\s+[A-Za-z0-9._-]{16,}")),
    ("内网或固定 IP", re.compile(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
    ("内部域名", re.compile(r"deepcoin-tc\.com|deepcoin\.name|do-api\.com|modeaix|devops-tools\.org")),
]

DIMS_OLD = '"answer": ("回答", None, "要 Langfuse 的 KB 召回原文 + baseline，未接入"),'
DIMS_NEW = '"answer": ("回答", "judges.answer.run", None),   # 要这批通话的 Langfuse trace；规则项阻塞，LLM 判的项校准前只观察'
DOC_OLD = ("              现在能判的：DB 口径的 latency / filler / asr / calldb，以及 barge_in（DB 事件 + 录音：回声消除有没有叠两层、插话有没有被吞）；\n")
DOC_NEW = ("              现在能判的：DB 口径的 latency / filler / asr / calldb，barge_in（DB 事件 + 录音：回声消除有没有叠两层、插话有没有被吞），\n"
           "              以及 answer（要这批通话的 Langfuse trace：规则项 + LLM 参考分，按规划 / 资料 / 终答归因）；\n")
OPT_OLD = '["answer", "回答（要 Langfuse）"]'
OPT_NEW = '["answer", "回答（要 Langfuse trace；规则项 + LLM 参考分，按规划 / 资料 / 终答归因）"]'
DESC_OLD = ('现在能判的是不靠 Langfuse 的三个：速度/响应、垫话、"\n'
            '                            "ASR 错别字；其余勾了也只会在总览里写「未接入」和原因，不会假装判过"')
DESC_NEW = ('现在能判的：不靠 Langfuse 的速度/响应、垫话、"\n'
            '                            "ASR 错别字，以及要 Langfuse trace 的回答；其余勾了也只会在总览里写「未接入」和原因，不会假装判过"')
README_OLD_HEAD = "## 插件接口（待实现）"
README_NEW = """## 插件接口

`python3 judges/answer/run.py <run目录>` → `<run>/answer_judge.json`，逐轮明细和给人看的汇总在 `<run>/answer_judge/`。
`judge_run(run, write=True)` 返回 `{pass, blocking, warnings, 指标值, 阈值检查, 证据, 理由, 未判项, 口径, 指标归属, 逐通}`，阈值在本目录 `thresholds.yaml`。

- 数据：这批通话的 Langfuse trace（`<run>/traces/`，用 `judges/common_trace.py` 读）。没拉到 trace 的通写「无 trace，不判」。
- 判定代码在 `packages/answerjudge`，本目录只做接入，子进程调它的命令行（和 `judges/tts` 调 `packages/voicejudge` 一个做法）。
- 分环节判：规划（该查的查了 / 检索句对题 / 不该查的没查）、资料（要查的数据取到了 / 知识够答）、终答（14 条判据 + 适合在电话里说 + 多轮衔接），
  每轮出了问题归到一个环节（规划 > 资料 > 终答）。
- 规则算的三项（空答率、报错话术占比、语言不一致率）是阻塞项。LLM 判的指标用 `LLM_BASE / LLM_KEY / LLM_MODEL`，
  先用人工标注校准，一致率达标前一律 observe，只出参考分、不卡版本。没配 `LLM_KEY` 或端点调不通时只出规则项，原因写进「未判项」。
- 空答率按规范「扣除拆轮前段」：客户话没说完接着说、这一轮被新的一句顶掉而没作答的不算空答，单独计数。
- 判不了的（路由正确率、端一致、数字逐个核对、第 12 节逐条回归规则）列在「未判项」。
- 空答率、整轮超 100 字占比取 DB 口径（`detail.json`，和 `judges/calldb` 同一算法）；只有 trace 的批次才用 trace 里的终答算。
- 只评中文：总入口排除过外语轮（有 `excluded_turns.json`）时，客户说外语的轮次不判。
- 校准：`python3 packages/answerjudge/judge/lf_cli.py lf-sheet <run目录> --judge <run>/answer_judge` 导出标注表，填完用 `lf-review` 回收。
"""
CI_JOB = """
# 回答 judge（judges/answer + packages/answerjudge）：离线用例，假通话 + 假裁判，不联网、不连 Langfuse
test-answer:
  stage: test
  image: python:3.12-slim
  variables:
    PIP_NO_CACHE_DIR: "1"
  script:
    - pip install "PyYAML>=6.0" "pytest>=8"
    - python packages/answerjudge/judge/lf_selftest.py
    - python -m pytest -q judges/answer
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
      changes: [packages/answerjudge/**/*, judges/answer/**/*, judges/common.py, judges/common_trace.py, .gitlab-ci.yml]
    - if: $CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"
      changes: [packages/answerjudge/**/*, judges/answer/**/*, judges/common.py, judges/common_trace.py, .gitlab-ci.yml]
"""


class Mismatch(Exception):
    """评测仓库那边的原文和这里记的对不上。"""


def closure() -> list[Path]:
    """从入口文件顺着 import 找出这条流程实际用到的 judge/ 下的文件。只认本仓库 judge/ 里的模块，标准库和第三方库不管。"""
    import ast
    base = ROOT / "judge"
    seen: dict[Path, None] = {}
    todo = [base / n for n in ENTRY]
    while todo:
        f = todo.pop()
        if f in seen or not f.exists():
            continue
        seen[f] = None
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            for name in names:
                parts = name.split(".")
                for k in range(len(parts), 0, -1):
                    mod = base.joinpath(*parts[:k])
                    if mod.with_suffix(".py").exists():
                        todo.append(mod.with_suffix(".py"))
                    if (mod / "__init__.py").exists():
                        todo.append(mod / "__init__.py")
    return sorted(seen)


def export_files() -> list[Path]:
    """要带进评测仓库的全部文件（判定代码 + 接入层）。"""
    return [PLUGIN / n for n in PLUGIN_FILES] + closure() + [ROOT / "judge" / n for n in DATA_FILES]


def export_tree(dst: Path) -> int:
    """把判定代码导出成一棵干净的目录树（<dst>/judge/… + README.md），内容就是 packages/answerjudge 里该有的。→ 文件数"""
    dst = Path(dst)
    if dst.exists():
        shutil.rmtree(dst)
    files = closure() + [ROOT / "judge" / n for n in DATA_FILES]
    for f in files:
        to = dst / f.relative_to(ROOT)
        to.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(f, to)
    (dst / "README.md").write_text(PACKAGE_README, encoding="utf-8")
    return len(files) + 1


def scan(files: list[Path] | None = None) -> list[str]:
    """→ 不该带过去的内容，每条「文件:行 类别 片段」。空列表 = 干净。"""
    bad = []
    for f in files if files is not None else export_files():
        try:
            text = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            bad.append(f"{f.relative_to(ROOT)} 不是文本文件")
            continue
        for i, line in enumerate(text.splitlines(), 1):
            for kind, rx in HYGIENE:
                m = rx.search(line)
                if m:
                    shown = re.sub(r"(sk-[A-Za-z0-9]{4})[A-Za-z0-9]+", r"\1…", m.group(0))
                    bad.append(f"{f.relative_to(ROOT)}:{i} {kind} {shown}")
    return bad


def _swap(path: Path, old: str, new: str, what: str, write: bool) -> str:
    text = path.read_text(encoding="utf-8")
    if new in text and old not in text.replace(new, ""):
        return f"已是新的：{what}"
    if text.count(old) != 1:
        raise Mismatch(f"{path.name}：{what} —— 原文出现 {text.count(old)} 次（应为 1 次），评测仓库这处改过了，先对一下")
    if write:
        path.write_text(text.replace(old, new), encoding="utf-8")
    return f"{'改了' if write else '可以改'}：{what}"


def apply(company: Path, write: bool = True, package: bool = True) -> list[str]:
    """→ 做了什么（逐条）。对不上抛 Mismatch；要带过去的文件不干净抛 ValueError。
    package=False 不放 packages/answerjudge（真推时那一处用 git subtree 并入）。"""
    company = Path(company)
    for need in ("judge_run.py", "service/recipes.py", ".gitlab-ci.yml", "judges/common_trace.py", "judges/answer/README.md"):
        if not (company / need).exists():
            raise Mismatch(f"{company} 里没有 {need}，不像评测仓库（或版本太旧，还没有统一读 trace 的工具）")
    bad = scan()
    if bad:
        raise ValueError("要带过去的文件里有不该带的内容：\n  " + "\n  ".join(bad[:20]))
    log = []
    # 3 / 4：先核对文字，全部对得上再动文件
    edits = [("judge_run.py", DIMS_OLD, DIMS_NEW, "维度表 answer 一行"), ("judge_run.py", DOC_OLD, DOC_NEW, "文件头「现在能判的」"),
             ("service/recipes.py", OPT_OLD, OPT_NEW, "平台维度清单里「回答」的文案"), ("service/recipes.py", DESC_OLD, DESC_NEW, "配方说明")]
    for rel, old, new, what in edits:
        _swap(company / rel, old, new, what, write=False)
    readme = company / "judges" / "answer" / "README.md"
    rtext = readme.read_text(encoding="utf-8")
    readme_done = README_NEW.strip() in rtext
    if not readme_done and rtext.count(README_OLD_HEAD) != 1:
        raise Mismatch("judges/answer/README.md：找不到「插件接口（待实现）」一节，评测仓库这处改过了，先对一下")
    ci = company / ".gitlab-ci.yml"
    ctext = ci.read_text(encoding="utf-8")
    ci_done = "\ntest-answer:" in ctext

    # 1 接入层
    dst = company / "judges" / "answer"
    for n in PLUGIN_FILES:
        if write:
            shutil.copy(PLUGIN / n, dst / n)
    log.append(f"{'放了' if write else '可以放'}：judges/answer/ 接入层 {len(PLUGIN_FILES)} 个文件")
    if readme_done:
        log.append("已是新的：judges/answer/README.md 的插件接口一节")
    else:
        if write:
            readme.write_text(rtext[:rtext.index(README_OLD_HEAD)] + README_NEW, encoding="utf-8")
        log.append(f"{'改了' if write else '可以改'}：judges/answer/README.md 的插件接口一节")
    # 2 判定代码
    if package:
        eng = company / "packages" / "answerjudge"
        n_files = export_tree(eng) if write else len(closure()) + len(DATA_FILES) + 1
        log.append(f"{'放了' if write else '可以放'}：packages/answerjudge/ 判定代码 {n_files} 个文件（只带用到的；已扫过，没有本机路径 / 邮箱 / 凭证 / 内部地址）")
    # 3 / 4
    for rel, old, new, what in edits:
        log.append(f"{rel}　" + _swap(company / rel, old, new, what, write))
    # 5
    if ci_done:
        log.append("已是新的：.gitlab-ci.yml 的 test-answer 任务")
    else:
        if write:
            ci.write_text(ctext.rstrip("\n") + "\n" + CI_JOB, encoding="utf-8")
        log.append(f"{'加了' if write else '可以加'}：.gitlab-ci.yml 的 test-answer 任务")
    return log


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("company", nargs="?", help="评测仓库的检出或快照目录")
    ap.add_argument("--check", action="store_true", help="只核对和扫描，不写文件")
    ap.add_argument("--no-package", action="store_true", help="不放 packages/answerjudge（那一处用 git subtree 并入）")
    ap.add_argument("--export", default="", help="只做一件事：把判定代码导出成一棵干净的目录树到这个目录")
    a = ap.parse_args(argv)
    if a.export:
        bad = scan()
        if bad:
            print("停：要带过去的文件里有不该带的内容：\n  " + "\n  ".join(bad[:20]))
            return 1
        print(f"导出了 {export_tree(Path(a.export).expanduser())} 个文件 → {a.export}")
        return 0
    if not a.company:
        ap.error("要给评测仓库目录，或者用 --export <目录>")
    try:
        log = apply(Path(a.company).expanduser(), write=not a.check, package=not a.no_package)
    except (Mismatch, ValueError) as exc:
        print(f"停：{exc}")
        return 1
    for line in log:
        print("  " + line)
    print("核对通过，没有写文件" if a.check else "套用完成（没有提交、没有推送）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
