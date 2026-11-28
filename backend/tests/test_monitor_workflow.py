"""获批模型上线监控的端到端工作流（SQLite + FastAPI TestClient）。"""

import pytest

from src.constants.workflow import Role
from src.models.account import Account
from src.services.execution import claim, execute
from src.domain.project import SPEC
from src.config.database import Session
from src.utils.security import hash_password, token_for


@pytest.fixture
def accounts():
    tokens = {}
    with Session.begin() as session:
        for role in Role:
            account = Account(email=f"{role.value}@t.local", role=role,
                              password_hash=hash_password("pw-123456"))
            session.add(account)
            session.flush()
            tokens[role.value] = (account.id, token_for(account.id))
    return tokens


@pytest.fixture
def approved_run(client, accounts, demo_csv):
    analyst = accounts["analyst"][1]
    admin = accounts["admin"][1]
    created = client.post("/api/datasets", headers={"Authorization": f"Bearer {analyst}"},
                          json={"name": "监控演示台账", "csv": demo_csv})
    assert created.status_code == 201, created.text
    dataset_id = created.json()["id"]
    queued = client.post("/api/runs", headers={"Authorization": f"Bearer {analyst}"},
                         json={"dataset_id": dataset_id, "label": "监控校准运行",
                               "settings": {"monitor_tolerance_mpa": 0.1,
                                            "monitor_threshold_mpa": 0.5}})
    assert queued.status_code == 202, queued.text
    run_id = queued.json()["id"]
    # 同步执行 worker 任务，避免依赖真实 Redis 循环。
    job = claim()
    assert job is not None
    execute(job)
    review = client.post(f"/api/runs/{run_id}/review",
                         headers={"Authorization": f"Bearer {admin}"},
                         json={"decision": "approved", "note": "独立批误差可接受，批准交接。"})
    assert review.status_code == 201, review.text
    return run_id


def _holdout_predictions(run_id):
    with Session() as session:
        from src.models.run import Run
        run = session.get(Run, run_id)
        for table in run.result["tables"]:
            if table["key"] == "holdout_predictions":
                return list(table["rows"])
    raise AssertionError("缺少 holdout_predictions 表")


def test_full_monitor_lifecycle_to_open_and_download(client, accounts, approved_run):
    run_id = approved_run
    admin, analyst, viewer = (accounts[r][1] for r in ("admin", "analyst", "viewer"))
    rows = _holdout_predictions(run_id)
    batches = sorted({row["batch_id"] for row in rows})
    assert len(batches) == 3

    # 未启用监控：获批也不能下载。
    blocked = client.get(f"/api/runs/{run_id}/export/holdout_errors",
                         headers={"Authorization": f"Bearer {viewer}"})
    assert blocked.status_code == 409

    # 查阅员无权启用，负责人才可以。
    forbidden = client.post(f"/api/runs/{run_id}/monitor/enable",
                            headers={"Authorization": f"Bearer {analyst}"})
    assert forbidden.status_code == 403
    enabled = client.post(f"/api/runs/{run_id}/monitor/enable",
                          headers={"Authorization": f"Bearer {admin}"})
    assert enabled.status_code == 201, enabled.text
    assert enabled.json()["gate"] == "hold"
    assert client.post(f"/api/runs/{run_id}/monitor/enable",
                       headers={"Authorization": f"Bearer {admin}"}).status_code == 409

    # 实测与估计完全一致，保证零偏差、零报警；按批次拆给两台实验台，
    # 首台只交第一批，制造缺批暂扣，补齐后开放。
    payload_a, payload_b = [], []
    for row in rows:
        record = {"id": row["id"], "batch_id": row["batch_id"],
                  "actual_mpa": float(row["predicted_mpa"])}
        if row["batch_id"] == batches[0]:
            payload_a.append({**record, "bench_id": "A"})
        else:
            payload_b.append({**record, "bench_id": "B"})

    first = client.post(f"/api/runs/{run_id}/monitor/measurements",
                        headers={"Authorization": f"Bearer {analyst}"}, json={"records": payload_a})
    assert first.status_code == 202, first.text
    assert first.json()["gate"] == "hold"  # 批次未齐
    second = client.post(f"/api/runs/{run_id}/monitor/measurements",
                         headers={"Authorization": f"Bearer {analyst}"}, json={"records": payload_b})
    assert second.status_code == 202, second.text
    assert second.json()["gate"] == "open"
    assert second.json()["missing_batches"] == []
    assert second.json()["accepted_count"] == len(rows)
    assert {item["source"] for item in second.json()["accepted"]} == {"bench-a", "bench-b"}

    # 开放后查阅员可正式下载，运行列表带回 monitor_gate。
    download = client.get(f"/api/runs/{run_id}/export/holdout_errors",
                          headers={"Authorization": f"Bearer {viewer}"})
    assert download.status_code == 200
    listing = client.get("/api/runs", headers={"Authorization": f"Bearer {viewer}"})
    assert listing.json()[0]["monitor_gate"] == "open"


def test_duplicate_unknown_and_mismatched_submissions_are_rejected(client, accounts, approved_run):
    run_id = approved_run
    admin, analyst = (accounts[r][1] for r in ("admin", "analyst"))
    client.post(f"/api/runs/{run_id}/monitor/enable",
                headers={"Authorization": f"Bearer {admin}"})
    rows = _holdout_predictions(run_id)
    row = rows[0]
    good = [{"id": row["id"], "batch_id": row["batch_id"], "bench_id": "A",
             "actual_mpa": round(row["predicted_mpa"], 3)}]
    assert client.post(f"/api/runs/{run_id}/monitor/measurements",
                       headers={"Authorization": f"Bearer {analyst}"},
                       json={"records": good}).status_code == 202

    # 同台重复
    assert client.post(f"/api/runs/{run_id}/monitor/measurements",
                       headers={"Authorization": f"Bearer {analyst}"},
                       json={"records": good}).status_code == 422
    # 另一台重复同一条试条
    other_bench = [{**good[0], "bench_id": "B"}]
    assert client.post(f"/api/runs/{run_id}/monitor/measurements",
                       headers={"Authorization": f"Bearer {analyst}"},
                       json={"records": other_bench}).status_code == 422
    # 冻结台账之外的试条：超界补录退回
    ghost = [{"id": "GP-X99-01", "batch_id": "GP-X99", "bench_id": "A", "actual_mpa": 5.0}]
    assert client.post(f"/api/runs/{run_id}/monitor/measurements",
                       headers={"Authorization": f"Bearer {analyst}"},
                       json={"records": ghost}).status_code == 422
    # 批号与冻结台账不一致
    mismatched = [{"id": rows[1]["id"], "batch_id": "GP-H99", "bench_id": "A",
                   "actual_mpa": 5.0}]
    assert client.post(f"/api/runs/{run_id}/monitor/measurements",
                       headers={"Authorization": f"Bearer {analyst}"},
                       json={"records": mismatched}).status_code == 422
    # 原子性：全部退回，已接纳数量不增加。
    status = client.get(f"/api/runs/{run_id}/monitor",
                        headers={"Authorization": f"Bearer {admin}"}).json()
    assert status["accepted_count"] == 1


def test_large_bias_retire_blocks_download(client, accounts, approved_run):
    run_id = approved_run
    admin, analyst, viewer = (accounts[r][1] for r in ("admin", "analyst", "viewer"))
    client.post(f"/api/runs/{run_id}/monitor/enable",
                headers={"Authorization": f"Bearer {admin}"})
    rows = _holdout_predictions(run_id)
    # 每条实测都比估计低 1.0 MPa，制造持续正向偏差。
    payload = [{"id": row["id"], "batch_id": row["batch_id"], "bench_id": "A",
                "actual_mpa": max(0.1, round(row["predicted_mpa"] - 1.0, 3))} for row in rows]
    outcome = client.post(f"/api/runs/{run_id}/monitor/measurements",
                          headers={"Authorization": f"Bearer {analyst}"},
                          json={"records": payload})
    assert outcome.status_code == 202
    assert outcome.json()["gate"] == "retired"
    assert outcome.json()["alarms"]
    download = client.get(f"/api/runs/{run_id}/export/holdout_errors",
                          headers={"Authorization": f"Bearer {viewer}"})
    assert download.status_code == 409


def test_gap_keeps_gate_held_and_status_exposes_two_charts(client, accounts, approved_run):
    run_id = approved_run
    admin, analyst = accounts["admin"][1], accounts["analyst"][1]
    client.post(f"/api/runs/{run_id}/monitor/enable",
                headers={"Authorization": f"Bearer {admin}"})
    rows = _holdout_predictions(run_id)
    first_batch = sorted({row["batch_id"] for row in rows})[0]
    payload = [{"id": row["id"], "batch_id": row["batch_id"], "bench_id": "A",
                "actual_mpa": round(row["predicted_mpa"], 3)}
               for row in rows if row["batch_id"] == first_batch]
    outcome = client.post(f"/api/runs/{run_id}/monitor/measurements",
                          headers={"Authorization": f"Bearer {analyst}"},
                          json={"records": payload}).json()
    assert outcome["gate"] == "hold"
    assert len(outcome["charts"]) == 2
    assert {chart["key"] for chart in outcome["charts"]} == {"observed", "backfill"}
    assert outcome["missing_batches"]


def test_viewer_cannot_submit_but_can_read_status(client, accounts, approved_run):
    run_id = approved_run
    admin, viewer = accounts["admin"][1], accounts["viewer"][1]
    client.post(f"/api/runs/{run_id}/monitor/enable",
                headers={"Authorization": f"Bearer {admin}"})
    row = _holdout_predictions(run_id)[0]
    denied = client.post(f"/api/runs/{run_id}/monitor/measurements",
                         headers={"Authorization": f"Bearer {viewer}"},
                         json={"records": [{"id": row["id"], "batch_id": row["batch_id"],
                                            "bench_id": "A", "actual_mpa": 4.0}]})
    assert denied.status_code == 403
    assert client.get(f"/api/runs/{run_id}/monitor",
                      headers={"Authorization": f"Bearer {viewer}"}).status_code == 200


def test_monitor_settings_validated_on_run_creation(client, accounts, demo_csv):
    analyst = accounts["analyst"][1]
    dataset_id = client.post("/api/datasets", headers={"Authorization": f"Bearer {analyst}"},
                             json={"name": "参数边界台账", "csv": demo_csv}).json()["id"]
    bad = client.post("/api/runs", headers={"Authorization": f"Bearer {analyst}"},
                      json={"dataset_id": dataset_id, "label": "容差过大运行",
                            "settings": {"monitor_tolerance_mpa": 1.0,
                                         "monitor_threshold_mpa": 0.5}})
    assert bad.status_code == 422
    assert SPEC["settings"][2]["key"] == "monitor_tolerance_mpa"
