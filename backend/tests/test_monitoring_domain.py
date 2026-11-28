"""CUSUM 监控口径的纯领域测试。"""

import pytest

from src.domain.monitoring import (
    BENCHES, GateStatus, assemble_batches, evaluate, run_chart, validate_measurements,
)

K = 0.1
H = 0.5
ORDER = ["B1", "B2", "B3", "B4"]


def rec(strip_id, batch, bench, predicted, actual):
    return {"id": strip_id, "batch_id": batch, "bench_id": bench,
            "predicted_mpa": predicted, "actual_mpa": actual,
            "source": f"bench-{bench.lower()}", "received_at": "t"}


def chart(result, key):
    return next(chart for chart in result["charts"] if chart["key"] == key)


def positives(result, key="observed"):
    return [step["positive_cusum"] for step in chart(result, key)["steps"]]


def negatives(result, key="observed"):
    return [step["negative_cusum"] for step in chart(result, key)["steps"]]


def test_cusum_basic_accumulation_floored_at_zero():
    # 偏差 0.2：每步净增 0.1，累计为 0.1、0.2、0.3、0.4，均未触线 0.5。
    accepted = [rec(f"s{i}", ORDER[i - 1], "A", 5.2, 5.0) for i in range(1, 5)]
    result = evaluate(ORDER, accepted, K, H)
    assert positives(result) == pytest.approx([0.1, 0.2, 0.3, 0.4])
    assert all(value == 0 for value in negatives(result))
    assert not chart(result, "observed")["alarmed"]
    assert result["gate"] == GateStatus.OPEN
    assert result["missing_batches"] == []


def test_negative_side_tracks_opposite_sign():
    # 偏差 -0.2（高估为负）：负向累计 0.1、0.2…，正向始终归零。
    accepted = [rec(f"s{i}", ORDER[i - 1], "A", 4.8, 5.0) for i in range(1, 5)]
    result = evaluate(ORDER, accepted, K, H)
    assert negatives(result) == pytest.approx([0.1, 0.2, 0.3, 0.4])
    assert all(value == 0 for value in positives(result))


def test_alarm_trips_at_threshold_and_marks_side():
    accepted = [rec(f"s{i}", ORDER[i - 1], "A", 5.3, 5.0) for i in range(1, 5)]
    # 每步 0.3 - 0.1 = 0.2：0.2、0.4、0.6 -> 第 3 批触线。
    result = evaluate(ORDER, accepted, K, H)
    observed, backfill = result["charts"]
    assert observed["alarmed"] and backfill["alarmed"]
    assert observed["alarms"][0] == {"chart": "observed", "index": 3, "batch_id": "B3",
                                     "side": "positive", "cusum_mpa": 0.6}
    assert result["gate"] == GateStatus.RETIRED


def test_batch_bias_averages_strips_and_two_benches_merge():
    accepted = [
        rec("s1", "B1", "A", 5.30, 5.00),   # 偏差 0.30
        rec("s2", "B1", "A", 5.10, 5.00),   # 偏差 0.10
        rec("s3", "B1", "B", 5.20, 5.00),   # 偏差 0.20，另一台
    ]
    traces = assemble_batches(ORDER, accepted)
    assert traces[0].strips == 3
    assert traces[0].bias_mpa == pytest.approx(0.2)


def test_missing_batches_hold_gate_until_complete():
    accepted = [rec("s1", "B1", "A", 5.2, 5.0), rec("s2", "B3", "A", 5.2, 5.0)]
    result = evaluate(ORDER, accepted, K, H)
    assert result["missing_batches"] == ["B2", "B4"]
    # 无报警但批次未齐 -> 暂扣，不开放。
    assert result["gate"] == GateStatus.HOLD


def test_gap_imputed_with_mean_of_bracketing_batches():
    # B1 偏差 0.0、B3 偏差 0.4，中间缺批 B2 补 (0.0+0.4)/2 = 0.2；首尾 B4 仍缺。
    accepted = [rec("s1", "B1", "A", 5.0, 5.0), rec("s2", "B3", "A", 5.4, 5.0)]
    result = evaluate(ORDER, accepted, K, H)
    observed, backfill = result["charts"]
    assert [step["batch_id"] for step in observed["steps"]] == ["B1", "B3"]
    backfill_steps = {step["batch_id"]: step for step in backfill["steps"]}
    assert backfill_steps["B2"]["imputed"] is True
    assert backfill_steps["B2"]["bias_mpa"] == pytest.approx(0.2)
    assert "B4" not in backfill_steps  # 末端未闭合区间不补
    assert result["gate"] == GateStatus.HOLD


def test_imputed_alarm_while_observed_silent_holds_gate():
    # B1、B3 偏差各 0.32，缺 B2。
    # 实测视图两步 0.22、0.44，不触线；补录视图插入 B2=0.32 后
    # 0.22、0.44、0.66 在 B3 触线 -> 仅补录口径报警，结论不一暂扣。
    accepted = [rec("s1", "B1", "A", 5.32, 5.0), rec("s2", "B3", "A", 5.32, 5.0)]
    result = evaluate(ORDER, accepted, K, H)
    observed, backfill = result["charts"]
    assert not observed["alarmed"]
    assert backfill["alarmed"]
    assert result["gate"] == GateStatus.HOLD  # 结论不一，暂扣而非退役


def test_late_backfill_turning_both_views_alarms_retire():
    # 先到 B1、B3、B4（偏差各 0.3），缺 B2：
    # 实测视图 0.2、0.4、0.6 在 B4 报警；补录视图因 B2 插值也报警 -> 一开始即退役。
    early = [rec(f"s{i}", b, "A", 5.3, 5.0) for i, b in enumerate(("B1", "B3", "B4"), 1)]
    retired_early = evaluate(ORDER, early, K, H)
    assert retired_early["gate"] == GateStatus.RETIRED
    # 改用更温和偏差构造「先暂扣、补齐后退役」：偏差 0.25，缺 B2 时
    # 实测 0.15、0.30、0.45 不报警；补录 B2=0.25 后 0.15、0.30、0.45、0.60 触线 -> 暂扣。
    mild = [rec(f"s{i}", b, "A", 5.25, 5.0) for i, b in enumerate(("B1", "B3", "B4"), 1)]
    held = evaluate(ORDER, mild, K, H)
    assert held["gate"] == GateStatus.HOLD
    full = mild + [rec("s9", "B2", "B", 5.25, 5.0)]
    retired = evaluate(ORDER, full, K, H)
    assert all(chart["alarmed"] for chart in retired["charts"])
    assert retired["gate"] == GateStatus.RETIRED


def test_validate_rejects_bad_bench_and_out_of_range_atomically():
    with pytest.raises(ValueError):
        validate_measurements([{"id": "s1", "batch_id": "B1", "bench_id": "C",
                                "actual_mpa": 5.0, "predicted_mpa": 5.0}])
    with pytest.raises(ValueError):
        validate_measurements([{"id": "s1", "batch_id": "B1", "bench_id": "A",
                                "actual_mpa": 99.0, "predicted_mpa": 5.0}])
    with pytest.raises(ValueError):
        validate_measurements([{"id": "s1", "batch_id": "B1", "bench_id": "A",
                                "actual_mpa": True, "predicted_mpa": 5.0}])


def test_chart_with_no_observations_is_silent():
    chart = run_chart("x", "空", [], K, H)
    assert chart.steps == () and not chart.alarmed and chart.alarms == []
    assert BENCHES == ("A", "B")
