from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pygit2
from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app.models.comment import Comment, CommentThread, CommentThreadRead, ThreadStatus
from app.models.user import User
from app.models.workspace import GitWorkspace, WorkspaceStatus
from app.models.workspace_share import AccessMode
from app.schemas.comment import CommentRequest, ThreadCreateRequest, ThreadResponse, ThreadUpdateRequest
from app.schemas.events import EventType
from app.services.events_service import EventBroker, event_broker
from app.services.share_service import workspace_members
from app.utils.git_utils import get_renamed_files
from app.utils.locks import run_exclusive
from app.utils.validation import normalize_workspace_path, validate_workspace_path

if TYPE_CHECKING:
    from app.services.workspace_service import WorkspaceService

logger = logging.getLogger(__name__)


def _move_threads(db: Session, workspace_id: str, new_path_of: Callable[[str], str | None]) -> None:
    """A failure is logged, not raised: the rename itself has happened, and the threads only show as outdated."""
    try:
        for thread in db.query(CommentThread).filter(CommentThread.workspace_id == workspace_id):
            if new_path := new_path_of(thread.path):
                thread.previous_paths = [*thread.previous_paths, thread.path]
                thread.path = new_path
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        logger.error(f"Failed to move the comment threads of renamed files in workspace {workspace_id}: {e}")


def move_threads(db: Session, workspace_id: str, old_path: str, new_path: str) -> None:
    """Let the threads follow a renamed file, or the files of a renamed folder. Paths as the file API names them."""
    if old_path == new_path:
        return

    # Compared in Python: LIKE ignores case in SQLite, while file paths don't
    def new_path_of(path: str) -> str | None:
        return new_path + path[len(old_path) :] if path == old_path or path.startswith(f"{old_path}/") else None

    _move_threads(db, workspace_id, new_path_of)


def follow_renames(db: Session, workspace_id: str, repo: pygit2.Repository, before: pygit2.Oid) -> None:
    """Let the threads follow the files that a sync with GitHub renamed."""
    # Per file, also for a renamed folder
    renames = {f"/{old}": f"/{new}" for old, new in get_renamed_files(repo, before, repo.head.target)}
    if renames:
        _move_threads(db, workspace_id, renames.get)


def _author(user_id: str | None, github_id: str | None, username: str | None) -> dict | None:
    if github_id is None:
        return None
    return {"user_id": user_id, "github_id": github_id, "username": username}


def serialize_thread(thread: CommentThread, workspace: GitWorkspace) -> dict:
    """The Thread response body as JSON, which the thread events carry unmodified."""
    thread_data = {
        "id": thread.id,
        "workspace_id": thread.workspace_id,
        "path": thread.path,
        "previous_paths": list(thread.previous_paths or []),
        "status": thread.status.value,
        "outdated": not (workspace.abs_path / thread.path.lstrip("/")).is_file(),
        "created_by": _author(thread.created_by_user_id, thread.created_by_github_id, thread.created_by_username),
        "created_at": thread.created_at,
        "updated_at": thread.updated_at,
        "resolved_by": _author(thread.resolved_by_user_id, thread.resolved_by_github_id, thread.resolved_by_username),
        "resolved_at": thread.resolved_at,
        "comments": [
            {
                "id": comment.id,
                "author": _author(comment.author_user_id, comment.author_github_id, comment.author_username),
                "body": comment.body,
                "deleted": comment.deleted_at is not None,
                "created_at": comment.created_at,
                "edited_at": comment.edited_at,
            }
            for comment in thread.comments
        ],
    }
    return ThreadResponse.model_validate(thread_data).model_dump(mode="json")


class CommentService:
    """Comment threads on the files of a workspace.

    Everyone with access reads them. Commenters and the owner write, reply, resolve and reopen,
    and edit and delete their own comments; the owner deletes any comment. Read-only for everyone
    on an archived workspace.
    """

    def __init__(self, workspace_service: WorkspaceService, broker: EventBroker | None = None):
        self.workspace_service = workspace_service
        self.broker = broker or event_broker

    def _workspace(self, db: Session, workspace_id: str, user: User, write: bool) -> GitWorkspace:
        min_role = AccessMode.COMMENT.value if write else AccessMode.READONLY.value
        workspace = self.workspace_service.get_workspace_by_id(db, workspace_id, user.id, min_role=min_role)
        if write and workspace.status == WorkspaceStatus.ARCHIVED:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The workspace is archived, so its comments can't be changed")
        return workspace

    @staticmethod
    def _thread(db: Session, workspace: GitWorkspace, thread_id: str) -> CommentThread:
        thread = db.query(CommentThread).filter(CommentThread.id == thread_id, CommentThread.workspace_id == workspace.id).first()
        if not thread:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Thread not found")
        return thread

    @staticmethod
    def _comment(thread: CommentThread, comment_id: str) -> Comment:
        comment = next((comment for comment in thread.comments if comment.id == comment_id), None)
        if not comment or comment.deleted_at is not None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")
        return comment

    def _emit(self, workspace: GitWorkspace, event_type: EventType, user: User, thread: dict) -> None:
        """Also to the members' user streams, as comments change the unread counts of their workspace list."""
        self.broker.emit(workspace.id, event_type, actor_user_id=user.id, users=workspace_members(workspace), path=thread["path"], thread=thread)

    async def list_threads(self, db: Session, workspace_id: str, user: User) -> list[dict]:
        workspace = self._workspace(db, workspace_id, user, write=False)
        threads = (
            db.query(CommentThread)
            .options(selectinload(CommentThread.comments))
            .filter(CommentThread.workspace_id == workspace.id)
            .order_by(CommentThread.created_at.desc())
            .all()
        )
        return [serialize_thread(thread, workspace) for thread in threads]

    async def create_thread(self, db: Session, workspace_id: str, user: User, request: ThreadCreateRequest) -> dict:
        workspace = self._workspace(db, workspace_id, user, write=True)

        # Under the workspace lock, so a rename can't move the file away between the check and the insert
        async def transaction():
            # Again: access may have changed while waiting for the lock, so reload what the session holds
            db.expire_all()
            workspace = self._workspace(db, workspace_id, user, write=True)
            target = validate_workspace_path(request.path, workspace.abs_path, exists=True, type="file", rules=workspace.workspace_type.paths)
            now = datetime.now(UTC)
            thread = CommentThread(
                workspace_id=workspace.id,
                repository=f"{workspace.upstream_owner}/{workspace.upstream_repo}",
                path=normalize_workspace_path(target, workspace.abs_path),
                previous_paths=[],
                status=ThreadStatus.OPEN,
                created_by_user_id=user.id,
                created_by_github_id=user.external_id,
                created_by_username=user.username,
                created_at=now,
                updated_at=now,
            )
            thread.comments.append(self._new_comment(user, request.body, now))
            db.add(thread)
            db.flush()
            self._mark_read(db, thread.id, user, now)
            db.commit()
            result = serialize_thread(thread, workspace)
            self._emit(workspace, EventType.THREAD_CREATED, user, result)
            return result

        return await run_exclusive(workspace.id, transaction)

    async def update_thread(self, db: Session, workspace_id: str, thread_id: str, user: User, request: ThreadUpdateRequest) -> dict:
        workspace = self._workspace(db, workspace_id, user, write=True)
        thread = self._thread(db, workspace, thread_id)
        if thread.status != request.status:
            thread.status = request.status
            if request.status == ThreadStatus.RESOLVED:
                thread.resolved_by_user_id = user.id
                thread.resolved_by_github_id = user.external_id
                thread.resolved_by_username = user.username
                thread.resolved_at = datetime.now(UTC)
            else:
                thread.resolved_by_user_id = thread.resolved_by_github_id = thread.resolved_by_username = thread.resolved_at = None
            db.commit()
            result = serialize_thread(thread, workspace)
            self._emit(workspace, EventType.THREAD_UPDATED, user, result)
            return result
        return serialize_thread(thread, workspace)

    async def add_comment(self, db: Session, workspace_id: str, thread_id: str, user: User, request: CommentRequest) -> dict:
        workspace = self._workspace(db, workspace_id, user, write=True)
        thread = self._thread(db, workspace, thread_id)
        now = datetime.now(UTC)
        thread.comments.append(self._new_comment(user, request.body, now))
        thread.updated_at = now
        self._mark_read(db, thread.id, user, now)
        db.commit()
        result = serialize_thread(thread, workspace)
        self._emit(workspace, EventType.THREAD_UPDATED, user, result)
        return result

    async def edit_comment(self, db: Session, workspace_id: str, thread_id: str, comment_id: str, user: User, request: CommentRequest) -> dict:
        workspace = self._workspace(db, workspace_id, user, write=True)
        thread = self._thread(db, workspace, thread_id)
        comment = self._comment(thread, comment_id)
        if comment.author_github_id != user.external_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only edit your own comments")
        if comment.body != request.body:
            comment.body = request.body
            comment.edited_at = thread.updated_at = datetime.now(UTC)
            db.commit()
            result = serialize_thread(thread, workspace)
            self._emit(workspace, EventType.THREAD_UPDATED, user, result)
            return result
        return serialize_thread(thread, workspace)

    async def delete_comment(self, db: Session, workspace_id: str, thread_id: str, comment_id: str, user: User) -> dict | None:
        """A comment with replies after it becomes a placeholder. The last one is removed, with the placeholders
        directly before it. Returns the thread, or None when nothing was left of it."""
        workspace = self._workspace(db, workspace_id, user, write=True)
        thread = self._thread(db, workspace, thread_id)
        comment = self._comment(thread, comment_id)
        if comment.author_github_id != user.external_id and workspace.viewer_role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only delete your own comments")

        now = datetime.now(UTC)
        if comment is thread.comments[-1]:
            thread.comments.remove(comment)
            while thread.comments and thread.comments[-1].deleted_at is not None:
                thread.comments.pop()
        else:
            comment.body = None
            comment.deleted_at = now

        if not thread.comments:
            result = serialize_thread(thread, workspace)
            db.delete(thread)
            db.commit()
            self.broker.emit(
                workspace.id,
                EventType.THREAD_DELETED,
                actor_user_id=user.id,
                users=workspace_members(workspace),
                path=result["path"],
                thread_id=result["id"],
            )
            return None

        thread.updated_at = now
        db.commit()
        result = serialize_thread(thread, workspace)
        self._emit(workspace, EventType.THREAD_UPDATED, user, result)
        return result

    async def list_reads(self, db: Session, workspace_id: str, user: User) -> list[dict]:
        workspace = self._workspace(db, workspace_id, user, write=False)
        reads = (
            db.query(CommentThreadRead)
            .join(CommentThread, CommentThread.id == CommentThreadRead.thread_id)
            .filter(CommentThread.workspace_id == workspace.id, CommentThreadRead.user_id == user.id)
            .all()
        )
        return [{"thread_id": read.thread_id, "read_at": read.read_at} for read in reads]

    async def mark_read(self, db: Session, workspace_id: str, thread_id: str, user: User) -> dict:
        """Also on archived workspaces and for viewers: reading changes nothing for others."""
        workspace = self._workspace(db, workspace_id, user, write=False)
        thread = self._thread(db, workspace, thread_id)
        read = self._mark_read(db, thread.id, user, datetime.now(UTC))
        db.commit()
        result = {"thread_id": read.thread_id, "read_at": read.read_at}
        # Only to the reader: their other tabs and their workspace list
        self.broker.emit(workspace.id, EventType.THREAD_READ, actor_user_id=user.id, target_user_id=user.id, users=[user.id], read=result)
        return result

    def unread_counts(self, db: Session, user: User) -> list[dict]:
        """The number of unread threads per workspace the user has access to, for the workspaces with any."""
        workspace_ids = [workspace.id for workspace in self.workspace_service.get_user_workspaces(db, user)]
        if not workspace_ids:
            return []
        # The newest comment of someone else per open thread of these workspaces
        latest = (
            db.query(CommentThread.workspace_id, Comment.thread_id, func.max(Comment.created_at).label("created_at"))
            .join(CommentThread, CommentThread.id == Comment.thread_id)
            .filter(
                CommentThread.workspace_id.in_(workspace_ids),
                CommentThread.status == ThreadStatus.OPEN,
                Comment.author_github_id != user.external_id,
                Comment.deleted_at.is_(None),
            )
            .group_by(CommentThread.workspace_id, Comment.thread_id)
            .subquery()
        )
        read = and_(CommentThreadRead.thread_id == latest.c.thread_id, CommentThreadRead.user_id == user.id)
        rows = (
            db.query(latest.c.workspace_id, func.count(latest.c.thread_id))
            .outerjoin(CommentThreadRead, read)
            .filter(or_(CommentThreadRead.read_at.is_(None), latest.c.created_at > CommentThreadRead.read_at))
            .group_by(latest.c.workspace_id)
            .all()
        )
        return [{"workspace_id": workspace_id, "unread_threads": count} for workspace_id, count in rows]

    @staticmethod
    def _mark_read(db: Session, thread_id: str, user: User, at: datetime) -> CommentThreadRead:
        read = db.get(CommentThreadRead, (thread_id, user.id))
        if read is None:
            read = CommentThreadRead(thread_id=thread_id, user_id=user.id, read_at=at)
            db.add(read)
        elif read.read_at < at:
            read.read_at = at
        return read

    @staticmethod
    def _new_comment(user: User, body: str, now: datetime) -> Comment:
        return Comment(author_user_id=user.id, author_github_id=user.external_id, author_username=user.username, body=body, created_at=now)
