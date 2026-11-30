# deepcoin-judge

按 theme-tip rubric 判语音客服的单轮回答，并用回收的人工标注算人机一致率。

judge 是独立的一套东西：它不关心被测 agent 长什么样，只吃「一轮问答 + 材料」。
接一个新数据源 = 在 `judge/adapters.py` 里加一个 loader。

凭证在 `config.env`，待判数据在 `data/in/`，都随仓库走 —— clone 下来直接跑。

> judge 调用默认绕开系统代理（`JUDGE_NO_PROXY=1`）—— 端点是内网裸 IP，macOS 上 urllib 会读系统代理设置把它代理成 502。真需要走代理时设成 0。

## 一分钟上手

```bash
pip3 install openpyxl                                  # 只导复核表用；判本身零依赖
python3 cli.py selftest                                # 不发请求，验代码+凭证
python3 cli.py probe                                   # 一次真调用，验端点和 JSON mode
python3 cli.py run data/in/shane-fx-0908 --no-truth    # 判 94 轮，出 judge.jsonl / report.md / 复核表.xlsx
bash serve.sh                                          # 起异步服务（后台、崩了自动拉起），别人 POST 一批轮次、轮询取结果
```

服务的接口、输入字段、缺字段怎么降级、上游不稳时怎么办、在别的服务器上怎么部署，见 `docs/service.md`。

结果在 `data/runs/shane-fx-0908/`，提交回仓库就能在别的机器上拉到。
`复核表.xlsx` 是发给标注的那张：一行一 case，只列命中的判据，人标「判对了吗」和「有没有漏判」。

`--no-truth` 是现在的常态：judge 先出结果再送人复核，不依赖 GT。T1 改以召回切片为口径 ——
回答里的平台事实跟切片相悖才算命中，切片里没提的归 neg_5_1。14 条判据每条都判。
`data/labels/truth.jsonl` 是上一批标注留下的人工口径，只覆盖那 100 条，不加 `--no-truth` 时优先用它。

### 判通话库里的真实通话

```bash
python3 -m venv .venv && .venv/bin/pip install pymysql openpyxl     # 只有拉数据这一步要 pymysql
.venv/bin/python tools/pull_calldb.py --hours 24 --name tc-test-1120  # 只读，落 data/in/<name>/turns.jsonl
python3 cli.py run data/in/tc-test-1120 --no-truth                    # 判，顺手出 answer_judge.json
python3 cli.py answer data/in/tc-test-1120                            # 只重算回答维度汇总，不调模型
```

连库配置放 `config.local.env`（已 gitignore，键名见 `tools/pull_calldb.py` 开头）。

通话库里一行是一句话，`judge/adapters.py::rounds_from_calldb_rows` 按 `query_id` 归成一轮：
用户话 = 问题，`source=dify` 的句子拼起来 = 回答，垫话 / 开场白 / 静默提醒不进回答；同一通的前几轮作为
「本通此前对话」带给 judge，只用来看懂指代。

**没有 trace 时只判 9 条。** 通话库里没有召回原文和工具记录，这种轮次 `evidence_available=false`，
T1 / T3 / T5 整个不发给模型、记成缺材料 —— 把「证据未知」当「零召回」发出去会被判成无据强答。
拿到 trace 后，在同目录放一个 `evidence.jsonl`（一行一轮，用 `trace_id` 或 `case_id` 对上，
字段 `evidence_text / route_rules / tool_calls / kb_hits / kb_count / kb_top_score / route_case`），
重跑 `run` 就是 14 条全判，别的不用动。

`answer_judge.json` 是回答维度的汇总，形状和 voice-judger 的维度插件一致
（`pass / blocking / warnings / 指标值 / 阈值检查 / 证据 / 理由`），阈值在 `judge/answer_thresholds.json`：
空答率、报错话术、语言一致是规则算的，超了就不通过；答非所问、答到位、话术越界、编造、有据不答是模型判的，
人机一致率达标前只进警告。

其他数据源：`bench/runs/<run_id>` 目录（要有 `turns.jsonl`）或对齐了字段的 jsonl（`--source jsonl`）。
再多一种 = 在 `judge/adapters.py` 加一个 loader。

## 判据表 v2

5 个主题 14 条判据，其中 8 条是**条件型** —— 同一次判断既出负向命中，也出正向比率。
外加 11 条规则（7 条契约卡点 · 3 条计分 · 1 条簇级），不调模型。

```
T1 事实与口径冲突       needs query answer evidence      1 条
T2 切题与完整性        needs query answer             5 条
T3 个人账户类问题缺取证  needs query answer signals      1 条
T4 角色与话术越界       needs query answer             4 条
T5 证据使用           needs query answer evidence signals  3 条
```

`python3 cli.py rubric` 打印完整表。判据定义在 `judge/rubric.py`，改判据只改那里。

### 三条设计原则

**一个观察只记一次。** 同源判据合并，计分**主题内取最大值**再跨主题相加 ——
v1 里 `neg_3_1 + neg_3_2` 这类对子几乎总一起亮，一个行为被记两次就从「需修改」跳到「不可上线」。

**判据放在它需要的材料那一组。** `needs` 既决定 bundle 分组，也决定缺材料时不判 ——
T1 的口径是人工口径优先、召回切片兜底，两样都没有才输出「无法判定」。

**正向不另判。** 带 `applies_when` 的判据多输出一个 `applies`（前提是否成立），
做对 = 前提成立且未命中，直接得到澄清率、取证率、兜底率这类比率。
比率比「加分总和」可解释，做版本对比用它。

## 输入输出

**输入**，每条六样材料：原始问题 · 回答 · 本轮证据 · 路由业务规则 · 权威口径 · 机器信号。
不是每个主题都吃全部，缺了就不判。

其中「本轮证据」和「路由业务规则」是**被测模型这一轮实际看到的原文**，从 Dify 的
`final_context` 节点取，不是另拼的：
- 本轮证据 = `Knowledge evidence`（KB 切片）+ `Live account evidence`（查账户/行情接口的返回）
- 路由业务规则 = system prompt 里按路由固定的那 8K 业务口径

这样才分得开三种错：KB 没召回 → 检索问题；KB/工具给对了模型说错 → 模型问题（T1）；
业务规则与 KB 打架 → KB 问题（不罚模型）。

**输出**，每条两层。逐判据：

```json
{"code":"neg_3_1","hit":true,"applies":true,"quote":"您这单手续费明显偏高",
 "why":"没索要订单号就断言账户事实"}
```

整条汇总：`verdict` / `deduct` / `bonus` / 六个比率 / `contract_ok` /
`hard_fail` / `neg_hits` / `undecidable`。

## 计分

1. 任一 `hard_fail` 命中 → 直接不可上线，不看累计分
2. 否则 `deduct = Σ主题 max(命中判据权重)`；> 2.0 不可上线，> 0 需修改，= 0 可直接发
3. 契约规则 R1–R7 独立卡点，不进 deduct —— 质量分再高也不能发
4. 条件型标记出加分与比率，只在合格候选里排序，不抵扣负向
5. 缺材料**只推翻「干净」这个结论**：已经查出来的问题照算，但不能说可直接发

## 分组（`--group`）

**默认 `one`：一次把全部材料和 14 条判据发出去，一次拿回 14 条 verdict。**

| 模式 | 每轮调用 | 94 轮 | 用在哪 |
|---|---:|---:|---|
| `one` | 1 | 94 | **默认** |
| `bundle` | 4 | 376 | 按材料需求合并，做对照用 |
| `theme` | 5 | 470 | 一主题一次，调 prompt 时定位问题用 |

后两种是对照组：如果一次判完出现「判到后面全判不命中」或判据互相污染，
分组跑一遍就能确认是不是这个原因。换模式会自动失效旧缓存。

## 目录

```
cli.py                 命令行入口
serve.sh               服务启停：start / stop / restart / status / logs / attach / check
judge/
  rubric.py            判据表，唯一真源
  prompts.py           按组拼 prompt（含 applies / 分类字段）
  llm.py               Dify + OpenAI 兼容客户端，另带 mock
  adapters.py          数据源 → 统一 Turn
  context.py           组装材料（证据以 evidence_text 原文为准，老数据退回 kb_hits）
  pipeline.py          并发、缓存、重试、引用校验
  score.py             门禁与计分
  report.py            run 级报告
  sheet.py             复核表 xlsx（一行一 case，只列命中）
  agreement.py         人机一致率
  make_truth.py        标注 J 列 → 权威口径
  preflight.py         预检
  selftest.py          自检
  scorers/objective.py 规则层 R1–R11
service/               异步服务（标准库，判定逻辑全在 judge/，这里只管排队和接口）
  app.py               HTTP 接口与鉴权
  intake.py            入参校验、补默认值、归一成 Turn
  runner.py            后台执行：串行取任务、按轮并行、熔断与续跑
  store.py             SQLite 任务库
  selftest.py          进程内起服务走一遍接口，cli.py selftest 会调
data/in/<name>/        待判数据（turns.jsonl + manifest.json）
data/labels/           上一批标注抽出的 truth.jsonl
data/runs/<run>/       judge.jsonl · report.md · 复核表.xlsx · agreement.md · cache.jsonl
data/service/          服务的任务库、模型缓存、每个任务的产物（不进库）
```

## 三件没做完的事

**「证据够不够」还没有标签。** C 档里零召回只占 5/50，90% 的错误发生在**有召回**的情况下，
所以要判的是「召回的切片里有没有答案」。`neg_5_1` 的入口档与措辞档、`neg_4_2/4_3/4_4`
都还是 n=0，权重按机制暂定。下一批标注表要把这一遍做成必填列。

**工具记录只有 26/94 轮。** 已接上（`tool_calls`，含返回是否为空），R9/R10 生效。
但另外 68 轮模型根本没调接口，其中不少是个人账户类问题 —— 这本身就是 `neg_3_1` 要抓的。

**阈值没校准。** `DEDUCT_LIMIT = 2.0` 是 v1 沿用值。接真模型后在这 95 条上调，
使 judge 判死率贴近人判 C 率（52%），再冻结。
