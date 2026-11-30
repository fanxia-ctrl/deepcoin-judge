"""回答 judge：没有 trace → 不判；没配 LLM_KEY / LLM 调不通 → 只出规则项，LLM 判的项记无数据；空答超线 → FAIL。

用的是假通话（packages/answerjudge/judge/lf_fixture.py 造的跑批目录），不连 Langfuse、不调 LLM。
"""
import importlib.util
import json
from pathlib import Path

import yaml

from judges.answer import run as A

TH = yaml.safe_load((Path(A.__file__).parent / "thresholds.yaml").read_text(encoding="utf-8"))
_spec = importlib.util.spec_from_file_location("lf_fixture", A.ENGINE / "judge" / "lf_fixture.py")
FX = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FX)

OK_TURN = {"q": "合约手续费怎么收？", "queries": ["合约手续费怎么收"], "kb": [FX.KB_FEE],
           "a": "永续合约按成交额收，挂单万分之二，吃单万分之六。"}


def _no_llm(monkeypatch, why="没配 LLM_KEY"):
    monkeypatch.setattr(A, "llm_env", lambda: (None, why))


def test_no_trace_is_not_judged(tmp_path):
    """没拉过 trace：整个维度未判（pass=None），不抛错、不算失败。"""
    res = A.judge_run(tmp_path)
    assert res["pass"] is None
    assert "没有 trace" in res["理由"] and "不适用" not in res["理由"]
    assert all(c["结果"] == "无数据" for c in res["阈值检查"].values())
    assert (tmp_path / "answer_judge.json").exists()


def test_all_calls_missing_is_not_judged(tmp_path):
    FX.make_run(tmp_path, {}, missing=["c1", "c2"])
    res = A.judge_run(tmp_path, write=False)
    assert res["pass"] is None and "没有 trace" in res["理由"]


def test_no_llm_key_rules_only(tmp_path, monkeypatch):
    """没配 LLM_KEY：规则算的项照判，LLM 判的项是无数据（不是通过），原因写进未判项。"""
    _no_llm(monkeypatch)
    FX.make_run(tmp_path, {"c1": [OK_TURN, dict(OK_TURN, q="吃单费率是多少？")]})
    res = A.judge_run(tmp_path)
    assert res["pass"] is True
    assert res["阈值检查"]["空答率"]["结果"] == "通过" and res["指标值"]["空答率"] == 0
    assert res["阈值检查"]["编造率"]["结果"] == "无数据" and res["阈值检查"]["正确率_对"]["结果"] == "无数据"
    assert any("没配 LLM_KEY" in x for x in res["未判项"])
    assert "没判" in res["理由"]
    saved = json.loads((tmp_path / "answer_judge.json").read_text(encoding="utf-8"))
    assert saved["dim"] == "answer" and saved["run"] == str(tmp_path)
    assert (tmp_path / "answer_judge" / "lf_judge.jsonl").exists()


def test_empty_answer_blocks(tmp_path, monkeypatch):
    """空答率是阻塞项：超线就是 FAIL，哪怕 LLM 一项都没判。"""
    _no_llm(monkeypatch)
    FX.make_run(tmp_path, {"c1": [OK_TURN, {"q": "那我想问一下。", "a": ""}, dict(OK_TURN, q="挂单费率呢？")]})
    res = A.judge_run(tmp_path, write=False)
    assert res["pass"] is False
    assert any(b.startswith("空答率") for b in res["blocking"])
    assert any(e.get("项") == "空答" and e.get("call_id") == "c1" and e.get("turn") == 2 for e in res["证据"])


def test_superseded_turn_is_not_empty_answer(tmp_path, monkeypatch):
    """客户话没说完接着说、这一轮被新的一句顶掉没作答：按规范「扣除拆轮前段」不算空答，单独计数。"""
    _no_llm(monkeypatch)
    FX.make_run(tmp_path, {"c1": [{"q": "我想问一下那个合约。", "superseded": True},
                                  dict(OK_TURN, q="我想问一下那个合约。 手续费怎么收？")]})
    res = A.judge_run(tmp_path, write=False)
    assert res["指标值"]["空答率"] == 0 and res["指标值"]["被打断没作答_次"] == 1 and res["指标值"]["轮数"] == 2
    assert res["pass"] is True


def test_missing_trace_call_goes_to_unjudged(tmp_path, monkeypatch):
    """部分通没拉到 trace：有 trace 的照判，没有的写进未判项。"""
    _no_llm(monkeypatch)
    FX.make_run(tmp_path, {"c1": [OK_TURN]}, missing=["c9"], partial=["c1"])
    res = A.judge_run(tmp_path, write=False)
    assert res["指标值"]["通数"] == 1
    assert any("1 通没有 trace" in x and "c9" in x for x in res["未判项"])
    assert any("还没收尾" in w for w in res["warnings"])


def test_llm_unreachable_falls_back_fast(tmp_path, monkeypatch):
    """LLM 端点调不通：先探一次就停，只出规则项，不会一轮一轮等超时。"""
    monkeypatch.setattr(A, "llm_env", lambda: ({"JUDGE_BASE_URL": "http://127.0.0.1:9/v1", "JUDGE_API_KEY": "x", "JUDGE_MODEL": "x",
                                                "JUDGE_JSON_MODE": "0", "JUDGE_EXTRA_BODY": "", "JUDGE_TIMEOUT": "5", "JUDGE_NO_PROXY": "1"}, ""))
    FX.make_run(tmp_path, {"c1": [OK_TURN] * 6})
    res = A.judge_run(tmp_path, write=False)
    assert res["pass"] is True and res["阈值检查"]["编造率"]["结果"] == "无数据"
    assert any("调不通" in x for x in res["未判项"])


def test_result_fits_report(tmp_path, monkeypatch):
    """结果能被 judge_run 的报告直接用：指标值全是单个数，证据带 项 / call_id / turn，逐通一通一行。"""
    _no_llm(monkeypatch)
    FX.make_run(tmp_path, FX.demo_calls())
    res = A.judge_run(tmp_path, write=False)
    assert {"dim", "名称", "pass", "blocking", "warnings", "指标值", "阈值检查", "证据", "理由", "未判项", "口径", "逐通"} <= set(res)
    assert all(v is None or isinstance(v, (int, float)) for v in res["指标值"].values())
    assert all({"项", "call_id", "turn"} <= set(e) for e in res["证据"])
    assert [x["轮数"] for x in res["逐通"]] == [6, 4]
    assert set(res["阈值检查"]) == set(TH["metrics"])


def test_only_zh_when_run_excluded_foreign(tmp_path, monkeypatch):
    """总入口按「只评中文」排除过外语轮（留下 excluded_turns.json）时，客户说外语的轮次不判。"""
    _no_llm(monkeypatch)
    FX.make_run(tmp_path, {"c1": [OK_TURN, dict(OK_TURN, q="Please check my KYC status and my account.", a="Your KYC is verified.")]})
    res = A.judge_run(tmp_path, write=False)
    assert res["指标值"]["轮数"] == 2 and "排除外语轮_次" not in res["指标值"]
    (tmp_path / "excluded_turns.json").write_text("[]", encoding="utf-8")
    res = A.judge_run(tmp_path, write=False)
    assert res["指标值"]["轮数"] == 1 and res["指标值"]["排除外语轮_次"] == 1
    assert any("排除外语轮 1 轮" in w for w in res["warnings"])


def test_empty_rate_and_length_follow_db_when_detail_exists(tmp_path, monkeypatch):
    """有 detail.json 时空答率、字数取 DB 口径（和 judges/calldb 同一算法）：有答未播不算空答，一句拆多轮的前段扣除。"""
    _no_llm(monkeypatch)
    FX.make_run(tmp_path, {"c1": [OK_TURN, dict(OK_TURN, q="挂单费率呢？")]})
    long_answer = "这是一段很长的回答，" * 14
    det = [{"call_id": "c1", "turn": 1, "q_asr": "合约手续费怎么收", "real": "按成交额收。"},
           {"call_id": "c1", "turn": 2, "q_asr": "那我想问一下", "real": ""},                      # 拆轮前段：不算
           {"call_id": "c1", "turn": 3, "q_asr": "挂单费率呢", "real": long_answer},
           {"call_id": "c1", "turn": 4, "q_asr": "再见", "real": "", "has_real": "有答未播"},      # 测试挂断：不算
           {"call_id": "c1", "turn": 5, "q_asr": "吃单呢", "real": ""}]                           # 真的空答
    (tmp_path / "detail.json").write_text(json.dumps(det, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "split_turns.json").write_text(json.dumps({"c1|2": {"is_tail": False}, "c1|3": {"is_tail": True}}), encoding="utf-8")
    res = A.judge_run(tmp_path, write=False)
    assert res["指标值"]["空答率"] == 0.25 and res["指标值"]["空答_轮数"] == 1          # 1 /（5 − 1 个前段）
    assert res["指标值"]["整轮超100字占比"] == 0.5                                      # 两条有真答的里一条超 100 字
    assert res["pass"] is False and any(b.startswith("空答率") for b in res["blocking"])
    assert [(e["call_id"], e["turn"]) for e in res["证据"] if e["项"] == "空答"] == [("c1", 5)]
    assert "detail.json" in res["口径"]


def test_thresholds_same_as_engine():
    """本目录的阈值和判定代码自带的那份逐项一致（判定代码单独跑时用它自己那份）。"""
    eng = json.loads((A.ENGINE / "judge" / "answer_thresholds_lf.json").read_text(encoding="utf-8"))["metrics"]
    pick = lambda d: {k: {x: v[x] for x in ("max", "min", "level") if x in v} for k, v in d.items()}  # noqa: E731
    assert pick(TH["metrics"]) == pick(eng)
