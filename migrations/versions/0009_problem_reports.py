"""The last report of each check of a workspace's content, e.g. the preview build

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-09 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "problem_reports",
        sa.Column("workspace_id", sa.String(), nullable=False),
        sa.Column("check", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("finished", sa.DateTime(), nullable=False),
        sa.Column("selection", sa.JSON(), nullable=True),
        sa.Column("problems", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["git_workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("workspace_id", "check"),
    )


def downgrade() -> None:
    op.drop_table("problem_reports")
