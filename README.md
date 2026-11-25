# answerjudge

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
