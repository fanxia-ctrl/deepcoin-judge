"""回答 judge（规范第 6 节；Langfuse 口径，分环节判：规划 / 资料 / 终答）。

    python3 judges/answer/run.py <run目录>     # → <run>/answer_judge.json；逐轮明细和给人看的汇总在 <run>/answer_judge/

输入：<run>/traces/（judge_run 跑批结束后 pull_traces 拉下来的这批通话的 Langfuse trace）。统一用 judges/common_trace 读，
本插件不连 Langfuse。没拉到 trace 的通写「无 trace，不判」，不算失败；一通都没有时整个维度记未判。

判什么（thresholds.yaml）：
  规则算（不调 LLM）：空答率、报错话术占比、语言不一致率（三项阻塞）；整轮超 100 字占比、要查的数据没取到率、长度超档位率（观察）
  LLM 判（每轮两次调用）：正确率（先出 use / expect 再比对，对 / 部分 / 错）、KB 召回四分、编造（不是按知识库答的）、答非所问、答到位、话术越界；
      分环节的 该查没查 / 检索句不对题（规划）、知识库召回错（资料）、不适合电话说（终答）；知识库没召回是规则算的
  维度清单（v3）见 packages/answerjudge/judge/answer_dims.py
      —— LLM 判的指标在 calib/ 人工标注校准、一致率达标前一律 observe，只出参考分、不卡版本
  每轮出了问题归到一个环节：规划 > 资料 > 终答（上游出了问题，下游的错算在上游）
判不了的（路由正确率要人工标注、端一致要两端各跑一遍、数字逐个核对、第 12 节的逐条回归规则）如实列在「未判项」。
空答率、整轮超 100 字占比按规范取 DB 口径：有 <run>/detail.json 时照 judges/calldb 的算法从它算（真答为空且不是「有答未播」，扣除一句拆多轮的前段；
字数按去标点后的长度），两个维度的数对得上；只有 trace 的批次才用 trace 里的终答算。
只评中文：<run>/excluded_turns.json 存在（总入口按 --lang zh 排除过外语轮）时，客户这句话不是中文的轮次不判。

判定代码在 packages/answerjudge，本文件只做接入：不改那边的代码，子进程里调它的命令行（和 judges/tts 调 packages/voicejudge 一个做法）。
LLM 用 voice_agent2_pipeline/config 的 LLM_BASE / LLM_KEY / LLM_MODEL（环境变量 > Nacos > .env），不新增配置项。
没配 LLM_KEY 或端点调不通：只出规则算的项，LLM 判的项记「无数据」（不算通过），原因写进「未判项」；
端点中途连续调不通会停止调用（thresholds.yaml 的 max_fail），整个维度有总时限（timeout_min），不会把平台任务拖住。

插件接口：judge(通话证据) → 结果 dict，通话证据 = {"run": run目录}。
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from judges import common as C  # noqa: E402
from judges import common_trace as T  # noqa: E402

ENGINE = ROOT / "packages" / "answerjudge"
NAME = "回答"
METHOD = "数据 = 这批通话的 Langfuse trace（judges/common_trace 读 <run>/traces）；判定代码在 packages/answerjudge"


def _log(msg: str):
    print(f"[answer] {msg}", file=sys.stderr, flush=True)


def llm_env() -> tuple[dict | None, str]:
    """→ (传给判定代码的 LLM 环境变量 | None, 调不了 LLM 的原因)。配置只从 voice_agent2_pipeline/config 取。"""
    try:
        pipe = str(ROOT / "voice_agent2_pipeline")
        if pipe not in sys.path:
            sys.path.insert(0, pipe)
        import config as cfg
    except Exception as e:  # noqa: BLE001
        return None, f"LLM 配置不可用：{type(e).__name__}: {str(e)[:80]}"
    if not cfg.LLM_KEY:
        return None, "没配 LLM_KEY"
    # JSON mode 关掉、不带额外请求字段、走系统代理：和 judges/common.llm_json 调同一个端点的方式保持一致
    return {"JUDGE_BASE_URL": str(cfg.LLM_BASE), "JUDGE_API_KEY": str(cfg.LLM_KEY), "JUDGE_MODEL": str(cfg.LLM_MODEL),
            "JUDGE_JSON_MODE": "0", "JUDGE_EXTRA_BODY": "", "JUDGE_TIMEOUT": "90", "JUDGE_NO_PROXY": "0"}, ""


def blank(reason: str, th: dict) -> dict:
    """一通 trace 都没有：整个维度记未判（pass=None），不是失败。"""
    checks, _, _ = C.check({}, th)
    return {"dim": "answer", "名称": NAME, "pass": None, "blocking": [], "warnings": [],
            "指标值": {"通数": 0, "轮数": 0}, "阈值检查": checks, "证据": [], "理由": reason,
            "未判项": [f"全部指标：{reason}"], "口径": METHOD}


def run_engine(run: Path, th: dict) -> dict:
    """子进程跑判定代码 → 它写出的回答维度结果（<run>/answer_judge/answer_judge.json）。日志逐行转到 stderr。"""
    entry = ENGINE / "judge" / "lf_cli.py"
    if not entry.exists():
        raise SystemExit(f"没有判定代码 {entry}（回答维度的判定代码放在 packages/answerjudge）")
    env, why = llm_env()
    out = Path(run) / "answer_judge"
    cmd = [sys.executable, "-u", str(entry), "lf", str(run), "--out", str(out),
           "--workers", str(int(th.get("workers", 4))), "--max-fail", str(int(th.get("max_fail", 3)))]
    cmd += ["--llm", "openai"] if env else ["--llm", "rules", "--why-rules", why]
    if (Path(run) / "excluded_turns.json").exists():      # 总入口按「只评中文」排除过外语轮：这里也不判外语轮
        cmd.append("--only-zh")
    if not env:
        _log(f"{why}：只出规则算的项，LLM 判的项记无数据")
    limit = float(th.get("timeout_min", 120)) * 60
    penv = dict(os.environ, VOICE_JUDGER_ROOT=str(ROOT), PYTHONIOENCODING="utf-8", **(env or {}))
    t0 = time.time()
    p = subprocess.Popen(cmd, env=penv, cwd=str(ENGINE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", bufsize=1)
    killer = threading.Timer(limit, p.kill)
    killer.start()
    tail: collections.deque = collections.deque(maxlen=8)
    try:
        for line in p.stdout:
            line = line.rstrip()
            if line:
                tail.append(line)
                _log(line)
        rc = p.wait()
    finally:
        killer.cancel()
    f = out / "answer_judge.json"
    if rc != 0 and time.time() - t0 >= limit:
        raise SystemExit(f"回答判定超过 {th.get('timeout_min', 120)} 分钟没跑完，已停止")
    if rc != 0 or not f.exists():
        raise SystemExit(f"回答判定没跑成（退出码 {rc}）：{' | '.join(tail)[-600:]}")
    return json.loads(f.read_text(encoding="utf-8"))


def db_metrics(run: Path) -> dict | None:
    """空答率、整轮超 100 字占比的 DB 口径（规范第 6 节写的数据来源是 detail.json / DB），算法和 judges/calldb/run.py 一样：
    真答为空且不是「有答未播」的轮算空答，扣除一句拆多轮的前段（split_turns.json 里 is_tail 为假的）；字数按去标点后的长度。
    没有 detail.json（只有 trace 的批次）返回 None。"""
    f = Path(run) / "detail.json"
    if not f.exists():
        return None
    try:
        det = [r for r in json.loads(f.read_text(encoding="utf-8")) if isinstance(r, dict) and r.get("call_id")]
    except (OSError, ValueError):
        return None
    pre = set()
    try:
        split = json.loads((Path(run) / "split_turns.json").read_text(encoding="utf-8"))
        pre = {str(k) for k, v in split.items() if isinstance(v, dict) and "is_tail" in v and not v["is_tail"]}
    except (OSError, ValueError, AttributeError):
        pass
    empty = [r for r in det if not C.txt(r.get("real")).strip() and r.get("has_real") != "有答未播"]
    real_empty = [r for r in empty if f"{r.get('call_id')}|{r.get('turn')}" not in pre]
    with_real = [r for r in det if C.txt(r.get("real")).strip()]
    denom = len(det) - (len(empty) - len(real_empty))
    return {"空答率": round(len(real_empty) / denom, 4) if denom > 0 else None, "空答_轮数": len(real_empty), "DB轮数": len(det),
            "整轮超100字占比": round(sum(1 for r in with_real if len(C.norm(C.txt(r["real"]))) > 100) / len(with_real), 4) if with_real else None,
            "证据": [{"项": "空答", "类型": "空答", "call_id": r.get("call_id"), "turn": r.get("turn"),
                    "问题": C.txt(r.get("q_asr"))[:120], "回答": "", "引用": "", "理由": "detail.json 里这一轮没有真答"} for r in real_empty]}


def finish(res: dict, th: dict, run: Path | None = None) -> dict:
    """判定代码给指标值、证据、逐通明细；阈值以本目录 thresholds.yaml 为准，用 judges/common.check 统一判。"""
    db = db_metrics(run) if run is not None else None
    if db:
        m = res.setdefault("指标值", {})
        m.update({k: db[k] for k in ("空答率", "空答_轮数", "DB轮数", "整轮超100字占比")})
        res["证据"] = [e for e in res.get("证据") or [] if e.get("项") != "空答"] + db["证据"]
        res["口径"] = "空答率、整轮超 100 字占比取 detail.json（DB 口径，和「通话与事件」同一算法）。" + (res.get("口径") or "")
    else:
        res["口径"] = "这批没有 detail.json，空答率、整轮超 100 字占比用 trace 里的终答算。" + (res.get("口径") or "")
    checks, blocking, warnings = C.check(res.get("指标值") or {}, th)
    warnings += [w for w in res.get("提示") or [] if w not in warnings]
    has_data = any(c["结果"] != "无数据" for c in checks.values())
    reason = "；".join(blocking) if blocking else ("全部阻塞项通过" if has_data else "没有任何指标有数据")
    if (res.get("样本") or {}).get("模型判定") == "规则":
        reason += "（LLM 判的项这次没判，见未判项）"
    res.update({"dim": "answer", "名称": NAME, "pass": None if not has_data else not blocking,
                "blocking": blocking, "warnings": warnings, "阈值检查": checks, "理由": reason})
    res["口径"] = f"{METHOD}。{res.get('口径') or ''}"
    return res


def evaluate(run: Path, th: dict) -> dict:
    st = T.trace_status(run)
    calls = st.get("calls") or {}
    if not T.load_traces(run):
        note = (st.get("summary") or {}).get("note") or (f"{len(calls)} 通都没拉到 trace" if calls else "没拉过 trace")
        return blank(f"这批通话没有 trace（{note}），回答维度不判", th)
    return finish(run_engine(Path(run), th), th, Path(run))


def judge(通话证据: dict) -> dict:
    th = yaml.safe_load((HERE / "thresholds.yaml").read_text(encoding="utf-8"))
    return evaluate(Path(通话证据["run"]), th)


def judge_run(run: Path, write=True) -> dict:
    res = judge({"run": str(run)})
    res["run"] = str(run)
    if write:
        (Path(run) / "answer_judge.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    a = ap.parse_args(argv)
    res = judge_run(Path(a.run))
    print(json.dumps({k: res.get(k) for k in ("pass", "blocking", "warnings", "指标值", "理由", "未判项")}, ensure_ascii=False, indent=1))
    return 0 if res["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
