from sqlalchemy import JSON, Column, ForeignKey, String
from sqlalchemy.orm import relationship

from app.db.database import Base
from app.db.types import UTCDateTime


class ProblemReport(Base):
    """The last run of a check of a workspace's content, e.g. the preview build; see GET .../problems."""

    __tablename__ = "problem_reports"

    workspace_id = Column(String, ForeignKey("git_workspaces.id", ondelete="CASCADE"), primary_key=True)
    check = Column(String(20), primary_key=True)
    status = Column(String(20), nullable=False)
    finished = Column(UTCDateTime, nullable=False)
    # The selection the check ran for, for checks that depend on it
    selection = Column(JSON, nullable=True)
    problems = Column(JSON, nullable=False)

    workspace = relationship("GitWorkspace", back_populates="problem_reports")

    def __repr__(self):
        return f"<ProblemReport workspace_id={self.workspace_id} check={self.check} status={self.status}>"
