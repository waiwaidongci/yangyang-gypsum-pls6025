from fastapi import APIRouter

from src.controllers.dependencies import Actor, Admin, Db, Writer
from src.schemas.monitoring import MeasurementSubmission
from src.services import monitoring

router = APIRouter(prefix='/runs/{run_id}/monitor')


@router.post('/enable', status_code=201)
def enable(run_id: int, session: Db, actor: Admin):
    return monitoring.enable(session, run_id, actor)


@router.post('/measurements', status_code=202)
def measurements(run_id: int, payload: MeasurementSubmission, session: Db, actor: Writer):
    return monitoring.submit(session, run_id, payload, actor)


@router.get('')
def status(run_id: int, session: Db, actor: Actor):
    run, state = monitoring.get_state(session, run_id)
    if state is None:
        return {'run_id': run_id, 'gate': 'pending', 'label': run.label,
                'enabled_at': None, 'accepted_count': 0, 'missing_batches': [],
                'alarms': [], 'batch_traces': [], 'charts': [], 'accepted': []}
    return monitoring.snapshot(state, run)
