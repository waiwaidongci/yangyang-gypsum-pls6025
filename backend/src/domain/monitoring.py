"""上线后 CUSUM 偏差监控口径。

每个制板批以「估计减实测」的平均偏差作为一个观测点，按制板顺序分别累计正向
偏差与其相反数；每步扣除约定容差 k，累计值为负时归零；累计值达到报警线 h 即
报警。晚到的实测整批补回，缺批用相邻已登记批平均偏差在登记区间内插补后再推
一张补录视图。无论怎样补齐两张视图都报警则退役，都不报警且无缺批才开放下载，
其余情形暂扣。
"""

from dataclasses import dataclass
from enum import StrEnum

from .records import LIMITS
from .settings import TARGET


class GateStatus(StrEnum):
    PENDING = "pending"      # 尚未启用
    HOLD = "hold"            # 监控中，结论暂扣
    OPEN = "open"            # 全部批次到位且无报警，开放正式下载
    RETIRED = "retired"      # 任何补齐口径下均报警，模型退役


BENCHES = ("A", "B")


@dataclass(frozen=True)
class BatchTrace:
    batch_id: str
    strips: int
    bias_mpa: float | None          # 缺批为 None
    imputed: bool
    board_index: int


@dataclass(frozen=True)
class ChartStep:
    index: int
    batch_id: str
    bias_mpa: float
    imputed: bool
    positive_cusum: float
    negative_cusum: float
    alarm: str                      # "" / "positive" / "negative" / "both"


@dataclass(frozen=True)
class MonitorChart:
    key: str
    title: str
    steps: tuple[ChartStep, ...]

    @property
    def alarmed(self) -> bool:
        return any(step.alarm for step in self.steps)

    @property
    def alarms(self) -> list[dict]:
        return [
            {"chart": self.key, "index": step.index, "batch_id": step.batch_id,
             "side": side, "cusum_mpa": round(
                 step.negative_cusum if side == "negative" else step.positive_cusum, 8)}
            for step in self.steps for side in _alarm_sides(step.alarm)
        ]


def _alarm_sides(flag: str) -> tuple[str, ...]:
    if flag == "both":
        return ("positive", "negative")
    return (flag,) if flag else ()


def assemble_batches(batch_order: list[str], accepted: list[dict]) -> list[BatchTrace]:
    """按制板顺序汇总已接纳记录；同一制板批可由两台实验台共同组成。"""
    groups: dict[str, list[dict]] = {batch_id: [] for batch_id in batch_order}
    for record in accepted:
        groups.setdefault(record["batch_id"], []).append(record)
    traces = []
    for index, batch_id in enumerate(batch_order, start=1):
        rows = groups.get(batch_id, [])
        bias = None
        if rows:
            bias = sum(row["predicted_mpa"] - row["actual_mpa"] for row in rows) / len(rows)
        traces.append(BatchTrace(batch_id, len(rows),
                                 round(bias, 8) if bias is not None else None,
                                 imputed=False, board_index=index))
    return traces


def _impute_missing(traces: list[BatchTrace]) -> list[BatchTrace]:
    """登记区间内的缺批用前后两个已登记批的平均偏差补值；首尾未闭合区间跳过。"""
    filled = list(traces)
    observed = [trace for trace in traces if trace.bias_mpa is not None]
    for left, right in zip(observed, observed[1:]):
        if right.board_index - left.board_index <= 1:
            continue
        midpoint = (left.bias_mpa + right.bias_mpa) / 2
        for index in range(left.board_index, right.board_index - 1):
            original = filled[index]
            filled[index] = BatchTrace(original.batch_id, 0, round(midpoint, 8),
                                       imputed=True, board_index=original.board_index)
    return filled


def run_chart(key: str, title: str, traces: list[BatchTrace],
              tolerance: float, threshold: float) -> MonitorChart:
    """单侧 CUSUM：S_t = max(0, S_{t-1} + 观测 - k)，触线 h 即报警。"""
    positive = negative = 0.0
    steps = []
    for trace in traces:
        if trace.bias_mpa is None:
            continue
        positive = max(0.0, positive + trace.bias_mpa - tolerance)
        negative = max(0.0, negative - trace.bias_mpa - tolerance)
        flag = ""
        if positive >= threshold and negative >= threshold:
            flag = "both"
        elif positive >= threshold:
            flag = "positive"
        elif negative >= threshold:
            flag = "negative"
        steps.append(ChartStep(trace.board_index, trace.batch_id, trace.bias_mpa,
                               trace.imputed, round(positive, 8), round(negative, 8), flag))
    return MonitorChart(key, title, tuple(steps))


def evaluate(batch_order: list[str], accepted: list[dict],
             tolerance: float, threshold: float) -> dict:
    """返回两张 CUSUM 视图、逐批轨迹与下载闸门结论。"""
    traces = assemble_batches(batch_order, accepted)
    observed_chart = run_chart("observed", "实测登记 CUSUM",
                               [trace for trace in traces if trace.bias_mpa is not None],
                               tolerance, threshold)
    backfill_chart = run_chart("backfill", "缺批区间补录 CUSUM",
                               _impute_missing(traces), tolerance, threshold)
    charts = (observed_chart, backfill_chart)
    missing = [trace.batch_id for trace in traces if trace.bias_mpa is None]
    if all(chart.alarmed for chart in charts):
        gate = GateStatus.RETIRED
    elif not any(chart.alarmed for chart in charts) and not missing:
        gate = GateStatus.OPEN
    else:
        gate = GateStatus.HOLD
    return {
        "gate": gate,
        "missing_batches": missing,
        "batch_traces": [trace.__dict__ for trace in traces],
        "charts": [
            {"key": chart.key, "title": chart.title,
             "alarmed": chart.alarmed, "alarms": chart.alarms,
             "steps": [step.__dict__ for step in chart.steps]}
            for chart in charts
        ],
    }


def validate_measurements(records: list[dict]) -> None:
    """整批原子校验：任一台提交的任一条不合规即整体退回。"""
    low, high = LIMITS[TARGET]
    for line, record in enumerate(records, start=1):
        bench = record.get("bench_id")
        if bench not in BENCHES:
            raise ValueError(f"第 {line} 条实验台编号须为 {' 或 '.join(BENCHES)}。")
        value = record.get("actual_mpa")
        if type(value) not in (int, float) or isinstance(value, bool) \
                or not low <= float(value) <= high:
            raise ValueError(f"第 {line} 条实测抗折须为 {low:g} 至 {high:g} MPa 的有限数值。")
