from pydantic import BaseModel, ConfigDict, Field


class MeasurementIn(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=64)
    batch_id: str = Field(min_length=1, max_length=64)
    bench_id: str = Field(min_length=1, max_length=16)
    actual_mpa: float = Field(ge=0.0, le=30.0)


class MeasurementSubmission(BaseModel):
    model_config = ConfigDict(extra='forbid')
    records: list[MeasurementIn] = Field(min_length=1, max_length=2000)
