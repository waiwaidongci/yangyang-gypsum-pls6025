"""获批模型的上线监控：启用、两台实测接纳、CUSUM 重算与下载闸门。"""

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from src.constants.workflow import Decision, RunStatus
from src.domain.monitoring import BENCHES, GateStatus, evaluate, validate_measurements
from src.models.dataset import Dataset
from src.models.monitor import MonitorState
from src.models.review import Review
from src.models.run import Run
from src.services.audit import record
from src.utils.time import utc_stamp

DEFAULT_TOLERANCE = 0.10
DEFAULT_THRESHOLD = 0.50


def _monitor_parameters(run: Run) -> tuple[float, float]:
    settings = run.settings or {}
    return (float(settings.get("monitor_tolerance_mpa", DEFAULT_TOLERANCE)),
            float(settings.get("monitor_threshold_mpa", DEFAULT_THRESHOLD)))


def frozen_predictions(run: Run) -> dict[str, dict]:
    """从冻结运行结果中取出每条独立留出试条的制板批与估计抗折。

    上线监控针对独立留出批：这些试条在批准时即带实测，晚到记录按整批补回。
    """
    predictions = {}
    for table in run.result["tables"]:
        if table["key"] == "holdout_predictions":
            for row in table["rows"]:
                predictions[row["id"]] = {"batch_id": row["batch_id"],
                                          "predicted_mpa": row["predicted_mpa"]}
    return predictions


def board_order(dataset_rows: list[dict], predictions: dict[str, dict]) -> list[str]:
    """制板顺序：来源台账中受监控批次的首次出现顺序。"""
    monitored = {item["batch_id"] for item in predictions.values()}
    order: list[str] = []
    for row in dataset_rows:
        if row["batch_id"] in monitored and row["batch_id"] not in order:
            order.append(row["batch_id"])
    return order


def _load(run_id: int, session, lock: bool = False):
    statement = select(Run).where(Run.id == run_id)
    if lock:
        statement = statement.with_for_update()
    run = session.scalar(statement)
    if run is None:
        raise LookupError("找不到运行")
    return run


def _require_approved(run: Run, review: Review | None) -> None:
    if run.status != RunStatus.COMPLETED or review is None or review.decision != Decision.APPROVED:
        raise HTTPException(409, "仅获批且计算成功的运行可以启用监控。")


def enable(session, run_id: int, actor) -> dict:
    run = _load(run_id, session, lock=True)
    review = session.get(Review, run_id)
    _require_approved(run, review)
    state = session.get(MonitorState, run_id)
    if state is not None:
        raise HTTPException(409, "该运行的监控已启用，不能重复启用。")
    predictions = frozen_predictions(run)
    tolerance, threshold = _monitor_parameters(run)
    dataset = session.get(Dataset, run.dataset_id)
    order = board_order(dataset.rows, predictions)
    state = MonitorState(
        run_id=run_id, gate=GateStatus.HOLD, enabled_at=utc_stamp(),
        tolerance_mpa=tolerance, threshold_mpa=threshold, batch_order=order,
        accepted=[], evaluation=evaluate(order, [], tolerance, threshold))
    session.add(state)
    record(session, "monitor.enabled", run_id, actor.id)
    session.commit()
    return snapshot(state, run)


def submit(session, run_id: int, payload, actor) -> dict:
    run = _load(run_id, session, lock=True)
    state = session.get(MonitorState, run_id)
    if state is None:
        raise HTTPException(409, "监控尚未启用，请先启用获批运行的上线监控。")
    predictions = frozen_predictions(run)
    incoming = [record.model_dump() for record in payload.records]
    # 整批原子校验：任何一条不合规，整次提交退回，不接纳任何记录。
    validate_measurements(incoming)
    accepted_keys = {(row["id"], row["bench_id"]) for row in state.accepted}
    accepted_ids = {row["id"] for row in state.accepted}
    validations: list[tuple[str, str, str, float]] = []
    for row in incoming:
        if row["bench_id"] not in BENCHES:
            raise ValueError(f"实验台编号 {row['bench_id']} 不在本工坊登记的两台实验台内。")
        if (row["id"], row["bench_id"]) in accepted_keys:
            raise ValueError(f"试条 {row['id']} 在 {row['bench_id']} 台的实测已接纳，不能重复登记。")
        if row["id"] in accepted_ids:
            raise ValueError(f"试条 {row['id']} 已由另一台实验台登记，同一试条不可重复实测。")
        frozen = predictions.get(row["id"])
        if frozen is None:
            raise ValueError(f"试条 {row['id']} 不在获批运行的冻结台账内，超界补录退回。")
        if frozen["batch_id"] != row["batch_id"]:
            raise ValueError(f"试条 {row['id']} 的制板批与冻结台账不一致，补录退回。")
        validations.append((row["id"], frozen["batch_id"], row["bench_id"],
                            float(row["actual_mpa"]), frozen["predicted_mpa"]))
    now = utc_stamp()
    for strip_id, batch_id, bench_id, actual, predicted in validations:
        state.accepted.append({
            "id": strip_id, "batch_id": batch_id, "bench_id": bench_id,
            "actual_mpa": actual, "predicted_mpa": predicted,
            "source": f"bench-{bench_id.lower()}", "received_at": now,
        })
    # 基于全部已接纳记录（含两台实验台的历次提交）重算两张 CUSUM 视图。
    state.evaluation = evaluate(state.batch_order, state.accepted,
                                state.tolerance_mpa, state.threshold_mpa)
    state.gate = state.evaluation["gate"]
    flag_modified(state, "accepted")
    flag_modified(state, "evaluation")
    record(session, "monitor.measurements", run_id, actor.id)
    if state.gate == GateStatus.RETIRED:
        record(session, "monitor.retired", run_id, actor.id)
    elif state.gate == GateStatus.OPEN:
        record(session, "monitor.opened", run_id, actor.id)
    session.commit()
    return snapshot(state, run)


def snapshot(state: MonitorState, run: Run) -> dict:
    return {
        "run_id": state.run_id, "gate": state.gate, "enabled_at": state.enabled_at,
        "tolerance_mpa": state.tolerance_mpa, "threshold_mpa": state.threshold_mpa,
        "accepted_count": len(state.accepted),
        "missing_batches": state.evaluation["missing_batches"],
        "alarms": [alarm for chart in state.evaluation["charts"] for alarm in chart["alarms"]],
        "batch_traces": state.evaluation["batch_traces"],
        "charts": state.evaluation["charts"],
        "accepted": state.accepted,
        "label": run.label,
    }


def get_state(session, run_id: int) -> tuple[Run, MonitorState | None]:
    run = _load(run_id, session)
    return run, session.get(MonitorState, run_id)


def ensure_download_open(session, run: Run, review: Review | None) -> None:
    """正式下载门槛：获批且监控闸门开放。未启用监控的运行维持暂扣。"""
    if review is None or review.decision != Decision.APPROVED:
        raise HTTPException(409, "复核通过后可下载正式 CSV")
    state = session.get(MonitorState, run.id)
    if state is None:
        raise HTTPException(409, "监控尚未启用，正式下载暂不开放。")
    if state.gate == GateStatus.RETIRED:
        raise HTTPException(409, "监控在全部补齐口径下均报警，模型已退役，停止下载。")
    if state.gate != GateStatus.OPEN:
        raise HTTPException(409, "监控结论尚未一致（缺批或补录口径报警），正式下载暂扣。")
