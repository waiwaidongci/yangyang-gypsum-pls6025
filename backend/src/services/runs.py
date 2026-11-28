from sqlalchemy import select

from src.constants.workflow import Decision, Role, RunStatus
from src.models.monitor import MonitorState
from src.models.review import Review
from src.models.run import Run
from src.services.audit import record
from src.services.catalog import get_dataset
from src.services.monitoring import ensure_download_open
from src.services.queue import notify_worker
from src.utils.time import utc_stamp


def run_info(run, review, gate=None):
    fields = ('id', 'label', 'dataset_id', 'created_at', 'status', 'settings')
    return {**{key: getattr(run, key) for key in fields},
            'decision': review.decision if review else None, 'monitor_gate': gate}


def list_runs(session, actor):
    statement = (select(Run, Review, MonitorState)
                 .outerjoin(Review, Run.id == Review.run_id)
                 .outerjoin(MonitorState, Run.id == MonitorState.run_id)
                 .order_by(Run.id.desc()).limit(100))
    if actor.role == Role.VIEWER:
        statement = statement.where(Review.decision == Decision.APPROVED)
    return [run_info(run, review, state.gate if state else None)
            for run, review, state in session.execute(statement)]


def get_run(session, run_id, actor):
    run = session.get(Run, run_id)
    review = session.get(Review, run_id)
    if run is None or (actor.role == Role.VIEWER and (not review or review.decision != Decision.APPROVED)):
        raise LookupError('找不到可查看的运行')
    state = session.get(MonitorState, run_id)
    return run, review, (state.gate if state else None)


def validate_settings(settings):
    from src.domain.settings import parse_settings
    maximum, threshold, tolerance, alarm_line = parse_settings(dict(settings))
    return {
        'max_components': maximum,
        'screening_mpa': threshold,
        'monitor_tolerance_mpa': tolerance,
        'monitor_threshold_mpa': alarm_line,
    }


def create_run(session, payload, actor):
    get_dataset(session, payload.dataset_id)
    run = Run(label=payload.label, dataset_id=payload.dataset_id, created_by=actor.id,
              created_at=utc_stamp(), status=RunStatus.QUEUED, settings=validate_settings(payload.settings))
    session.add(run)
    session.flush()
    record(session, 'run.queued', run.id, actor.id)
    session.commit()
    notify_worker()
    return run_info(run, None)


def export_table(session, run_id, key, actor):
    run, review, _gate = get_run(session, run_id, actor)
    ensure_download_open(session, run, review)
    for table in run.result['tables']:
        if table['key'] == key:
            return table
    raise LookupError('找不到结果表')
