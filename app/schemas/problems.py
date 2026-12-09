from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class Problem(BaseModel):
    file: str | None = None
    pfs: str | None = None
    line: int | None = None
    column: int | None = None
    severity: Literal["error", "warning"]
    message: str


class ProblemReportResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    status: Literal["succeeded", "failed"]
    finished: datetime
    selection: list[str] | None = None
    problems: list[Problem]


class ProblemReportsResponse(BaseModel):
    build: ProblemReportResponse | None = None
