from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class MonitorState(Base):
    """获批运行的上线监控状态，每个运行至多一条。"""

    __tablename__ = 'monitor_states'

    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), primary_key=True)
    gate: Mapped[str] = mapped_column(String(16), index=True)
    enabled_at: Mapped[str] = mapped_column(String(32))
    tolerance_mpa: Mapped[float]
    threshold_mpa: Mapped[float]
    batch_order: Mapped[list] = mapped_column(JSON)
    # 已接纳实测：{id, batch_id, bench_id, actual_mpa, predicted_mpa, source, received_at}
    accepted: Mapped[list] = mapped_column(JSON)
    # evaluate() 的完整输出（两张 CUSUM 视图、逐批轨迹与闸门结论）
    evaluation: Mapped[dict] = mapped_column(JSON)
