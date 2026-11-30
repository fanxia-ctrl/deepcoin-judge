# 回答维度接入评测仓库（voice-judger）

这个目录照评测仓库的目录结构放，里面是「回答」维度的插件接入层。判定代码本身在本仓库的 `judge/`，接入层只负责按评测仓库的约定把它接上。

目前只在本仓库里维护和验证，**还没有放进评测仓库**。

## 放进评测仓库：要动的五处

对着评测仓库 `origin/main`（449c36c）逐项核实过。

| # | 位置 | 改什么 |
|---|---|---|
| 1 | `judges/answer/` | 新增 `run.py`、`thresholds.yaml`、`test_run.py`、`__init__.py`（本目录下的 4 个文件原样拷过去）；那边现有 `README.md` 里「插件接口（待实现）」一节改成已实现的说明 |
| 2 | `packages/answerjudge/` | 新增判定代码，用 `git subtree --squash` 并入（评测仓库对外部包的规定）。只带这条流程实际用到的文件：17 个代码文件、2 个阈值文件、1 个 README，只用标准库。模型凭证、数据、文档、服务、用不到的模块都不带 |
| 3 | `judge_run.py` | 维度表一行：`"answer": ("回答", None, "…未接入")` → `"answer": ("回答", "judges.answer.run", None)`；文件头「现在能判的」那段说明加上回答 |
| 4 | `service/recipes.py` | 平台上勾选维度的清单 `DIM_OPTIONS` 里「回答（要 Langfuse）」的文案，以及「自定义跑批」配方说明里「现在能判的是…」那句 |
| 5 | `.gitlab-ci.yml` | 加一个 `test-answer` 任务（见下），改到 `judges/answer/`、`packages/answerjudge/`、`judges/common.py`、`judges/common_trace.py` 时跑 |

不用改：`Dockerfile`（`COPY . .` 会带上）、`requirements.txt`、Nacos（LLM 用已有的 `LLM_BASE / LLM_KEY / LLM_MODEL`）。

CI 任务（两条命令在只装了 PyYAML 和 pytest 的 `python:3.12` 干净环境里验证过）：

```yaml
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
```

## 推的顺序

`apply.py` 负责核对和套用：每处先核对原文，对得上才改，评测仓库那边动过就停下来报是哪一处；要带过去的文件先扫一遍，有本机路径、邮箱、凭证、内部地址就停。可以重复执行。

1. 本仓库先提交。`python3 integrations/voice-judger/apply.py --export <目录>` 把判定代码导出成一棵干净的目录树，提交成导出分支。
2. 评测仓库从 `origin/main` 拉 `feat/answer-judge`，`git subtree add --prefix=packages/answerjudge <本仓库> <导出分支> --squash`。
3. `python3 integrations/voice-judger/apply.py <评测仓库目录> --no-package` 套其余四处，提交。
4. 推分支、提 MR 到 `main`。MR 机器人每 2 小时审一轮：先跑 `scripts/sec_scan.py`，有阻断项或「必须改」就不合；判「可合」会**直接自动合并**。草稿 MR 不审。
5. 合入后在发布平台「快速发布」发 `tc-test`，选合入的 commit，等 pod 重启。
6. 平台上发起一批「自定义跑批」，维度勾上「回答」，看 Excel 的「回答·明细」页：模型判的指标有值，「这张表判不了的」里没有「调不通」。
7. 之后做人工标注校准：`lf-sheet` 导出标注表给人填，填完用 `lf-review` 回收，得到逐条判据的精确率 / 漏判和各项指标的人机一致率；一致率达标后，把 `thresholds.yaml` 里模型判的指标从 `observe` 改回规范给的级别。

## 对评测仓库约定的对应

| 约定 | 这里怎么做 |
|---|---|
| 插件入口 `judge_run(run, write=True)`，结果写 `<run>/<dim>_judge.json` | `judges/answer/run.py`，写 `<run>/answer_judge.json`；逐轮明细在 `<run>/answer_judge/` |
| 结果字段 `pass / blocking / warnings / 指标值 / 阈值检查 / 证据 / 理由 / 未判项` | 一致；另带 `指标归属`（规划 / 资料 / 终答 / 整轮）和 `逐通`，报告里直接出「回答·明细」页 |
| 阈值写 `thresholds.yaml`，用 `judges/common.check` 判 | 一致，20 项；`test_run.py` 里有一条保证它和判定代码自带的那份逐项相同 |
| 读 trace 统一走 `judges/common_trace`，不自己连 Langfuse | 一致；判定代码检测到在评测仓库里运行就用它 |
| 没拉到 trace 的通写「无 trace，不判」，不算失败 | 写进 `未判项`；一通都没有时整个维度 `pass=None` |
| LLM 判的指标校准前只出参考分、不卡版本 | 14 项 LLM 判的指标全部 `observe`；阻塞的只有规则算的空答率、报错话术、语言不一致 |
| LLM 没配 / 调不通时不能假装判过，也不能拖住平台任务 | 没配 `LLM_KEY` 或端点不通：只出规则项，LLM 项记「无数据」，原因进 `未判项`；先探一次、连续调不通即停，另有总时限 |
| 外部包不改代码、子进程调用（`judges/tts` 调 `packages/voicejudge` 的做法） | 一致：子进程调 `packages/answerjudge/judge/lf_cli.py lf` |
| 外部包用 `git subtree --squash` 并入，源仓库为上游 | 一致：导出成干净目录树后 subtree 并入 |
| judge 先只做中文 | 总入口排除过外语轮（有 `excluded_turns.json`）时，客户说外语的轮次不判；判法用评测仓库的 `judges/common.is_zh` |
| 空答率、字数的数据来源是 `detail.json` / DB（规范第 6 节） | 有 `detail.json` 时照 `judges/calldb` 的算法从它算，两个维度的数对得上；只有 trace 的批次才用 trace 里的终答 |
| MR 上跑 `scripts/sec_scan.py`，阻断项挡合并 | 干跑检查里照 MR 机器人的方式跑：阻断 0 条、警告 0 条 |

## 验证

```bash
python3 cli.py selftest
```

原有自检之后接着跑 Langfuse 分环节判定的自检（假通话 + 按脚本回话的假裁判，不连网）。

```bash
python3 tools/dropin_check.py --company ~/全文件/voice-judger
```

把评测仓库 `origin/main` 的快照在临时目录里建成一个仓库，照真推的做法走一遍：判定代码用 subtree 并入、`apply.py` 套其余四处、提交；然后跑 pytest、插件单跑、从 `judge_run` 总入口调并出 Excel、核对平台维度清单和 CI 配置、在干净环境里跑 CI 的两条命令、跑评测仓库自带的安全扫描。评测仓库的检出不会被改动。加 `--run <跑批目录>` 用真实 trace 跑。

## 口径上要知道的一点

空答率按规范「扣除拆轮前段」：客户话没说完接着说、这一轮被新的一句顶掉而没作答的（终答节点标了被客户打断、回答为空），不算空答，也不参与判定，单独计数为「被打断没作答_次」。
