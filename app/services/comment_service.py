from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2
from fastapi import HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app.models.comment import Comment, CommentThread, ThreadStatus
from app.models.user import User
from app.models.workspace import GitWorkspace, WorkspaceStatus
from app.models.workspace_share import AccessMode
from app.schemas.comment import CommentRequest, Selection, ThreadCreateRequest, ThreadResponse, ThreadUpdateRequest
from app.schemas.events import EventType
from app.services.events_service import EventBroker, event_broker
from app.utils.git_utils import get_renamed_files
from app.utils.limits import MAX_TEXT_SIZE, FileTooLarge, check_read_size
from app.utils.locks import run_exclusive
from app.utils.text_anchor import (
    InvalidSelection,
    SelectionMismatch,
    SourceFile,
    create_anchor,
    create_form_anchor,
    field_pointer,
    resolve_anchor,
)
from app.utils.validation import normalize_workspace_path, validate_workspace_path

if TYPE_CHECKING:
    from app.services.workspace_service import WorkspaceService

logger = logging.getLogger(__name__)

# Files shown in a viewer, which are commented on as a whole. Any other file is text if it is UTF-8,
# whatever the workspace type's formats, e.g. AsciiDoc or MDX.
NOT_TEXT_EXTENSIONS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"})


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


class SourceFiles:
    """The saved files that threads are on, each read once."""

    def __init__(self, workspace_path: Path):
        self.workspace_path = workspace_path
        self._sources: dict[str, SourceFile | None] = {}

    def exists(self, path: str) -> bool:
        return (self.workspace_path / path.lstrip("/")).is_file()

    def source(self, path: str) -> SourceFile | None:
        if path not in self._sources:
            target = self.workspace_path / path.lstrip("/")
            try:
                self._sources[path] = _read_source(target)
            except (OSError, UnicodeDecodeError, FileTooLarge):
                self._sources[path] = None
        return self._sources[path]


def locate(files: SourceFiles, path: str, anchor: dict | None) -> tuple[bool, dict | None]:
    """Whether a thread is outdated, and its anchor as the API shows it, with where its text is now.

    Computed on every read from the anchor as it was made, so edits, reverts and syncs need no bookkeeping,
    and text that comes back makes the thread current again."""
    if anchor is None:
        return not files.exists(path), None
    source = files.source(path)
    match = resolve_anchor(source, anchor) if source is not None else None
    if match is not None and match.field is not None:
        field = match.field
    elif anchor.get("field"):
        field = field_pointer(anchor["field"])
    else:
        field = anchor.get("form_field")
    shown = {
        "view": anchor["view"],
        "field": field,
        "quote": anchor["quote"],
        "prefix": anchor["prefix"],
        "suffix": anchor["suffix"],
        "lines": anchor["lines"],
        "commit": anchor.get("commit"),
        "position": source.position(match.start, match.end) if match is not None else None,
    }
    return match is None, shown


def serialize_thread(thread: CommentThread, located: tuple[bool, dict | None]) -> dict:
    """The Thread response body as JSON, which the thread events carry unmodified. `located` comes from `locate`."""
    outdated, anchor = located
    thread_data = {
        "id": thread.id,
        "workspace_id": thread.workspace_id,
        "path": thread.path,
        "previous_paths": list(thread.previous_paths or []),
        "status": thread.status.value,
        "outdated": outdated,
        "anchor": anchor,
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
    return ThreadResponse.model_validate(thread_data).model_dump(mode="json", by_alias=True)


def _head_commit(workspace_path: Path) -> str | None:
    try:
        return str(pygit2.Repository(str(workspace_path)).head.target)
    except (pygit2.GitError, KeyError):
        return None


def _read_source(target: Path) -> SourceFile:
    check_read_size(target.stat().st_size, target.name, MAX_TEXT_SIZE)
    return SourceFile(target.read_text(encoding="utf-8"), target.name)


def _anchor_of(target: Path, workspace_path: Path, selection: Selection) -> dict:
    """The anchor of text selected in a saved file, in its source or in a form."""
    if target.suffix.lower() in NOT_TEXT_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Only text can be selected for a comment; comment on this file as a whole"
        )
    try:
        source = _read_source(target)
        if selection.view == "form":
            anchor = create_form_anchor(source, selection.field, selection.text, selection.prefix, selection.suffix)
        else:
            anchor = create_anchor(source, selection.from_, selection.to, selection.text)
    except (UnicodeDecodeError, FileTooLarge) as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="This file can't be commented on as text; comment on it as a whole"
        ) from e
    except InvalidSelection as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)) from e
    except SelectionMismatch as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    return {**anchor, "view": selection.view, "commit": _head_commit(workspace_path)}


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
        self.broker.emit(workspace.id, event_type, actor_user_id=user.id, path=thread["path"], thread=thread)

    @staticmethod
    async def _serialize(thread: CommentThread, workspace: GitWorkspace) -> dict:
        # In a thread: locating the text reads and parses the file
        located = await asyncio.to_thread(locate, SourceFiles(workspace.abs_path), thread.path, thread.anchor)
        return serialize_thread(thread, located)

    async def list_threads(self, db: Session, workspace_id: str, user: User, path: str | None = None) -> list[dict]:
        workspace = self._workspace(db, workspace_id, user, write=False)
        query = db.query(CommentThread).options(selectinload(CommentThread.comments)).filter(CommentThread.workspace_id == workspace.id)
        if path is not None:
            query = query.filter(CommentThread.path == f"/{path.lstrip('/')}")
        threads = query.order_by(CommentThread.created_at.desc()).all()

        files = SourceFiles(workspace.abs_path)
        anchors = [(thread.path, thread.anchor) for thread in threads]
        located = await asyncio.to_thread(lambda: [locate(files, *anchor) for anchor in anchors])
        return [serialize_thread(thread, at) for thread, at in zip(threads, located, strict=True)]

    async def create_thread(self, db: Session, workspace_id: str, user: User, request: ThreadCreateRequest) -> dict:
        workspace = self._workspace(db, workspace_id, user, write=True)

        # Under the workspace lock, so a rename can't move the file away between the check and the insert
        async def transaction():
            # Again: access may have changed while waiting for the lock, so reload what the session holds
            db.expire_all()
            workspace = self._workspace(db, workspace_id, user, write=True)
            target = validate_workspace_path(request.path, workspace.abs_path, exists=True, type="file", rules=workspace.workspace_type.paths)
            anchor = None
            if request.selection is not None:
                anchor = await asyncio.to_thread(_anchor_of, target, workspace.abs_path, request.selection)
            now = datetime.now(UTC)
            thread = CommentThread(
                workspace_id=workspace.id,
                repository=f"{workspace.upstream_owner}/{workspace.upstream_repo}",
                path=normalize_workspace_path(target, workspace.abs_path),
                previous_paths=[],
                anchor=anchor,
                status=ThreadStatus.OPEN,
                created_by_user_id=user.id,
                created_by_github_id=user.external_id,
                created_by_username=user.username,
                created_at=now,
                updated_at=now,
            )
            thread.comments.append(self._new_comment(user, request.body, now))
            db.add(thread)
            db.commit()
            result = await self._serialize(thread, workspace)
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
            result = await self._serialize(thread, workspace)
            self._emit(workspace, EventType.THREAD_UPDATED, user, result)
            return result
        return await self._serialize(thread, workspace)

    async def add_comment(self, db: Session, workspace_id: str, thread_id: str, user: User, request: CommentRequest) -> dict:
        workspace = self._workspace(db, workspace_id, user, write=True)
        thread = self._thread(db, workspace, thread_id)
        now = datetime.now(UTC)
        thread.comments.append(self._new_comment(user, request.body, now))
        thread.updated_at = now
        db.commit()
        result = await self._serialize(thread, workspace)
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
            result = await self._serialize(thread, workspace)
            self._emit(workspace, EventType.THREAD_UPDATED, user, result)
            return result
        return await self._serialize(thread, workspace)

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
            path, thread_id = thread.path, thread.id
            db.delete(thread)
            db.commit()
            self.broker.emit(workspace.id, EventType.THREAD_DELETED, actor_user_id=user.id, path=path, thread_id=thread_id)
            return None

        thread.updated_at = now
        db.commit()
        result = await self._serialize(thread, workspace)
        self._emit(workspace, EventType.THREAD_UPDATED, user, result)
        return result

    @staticmethod
    def _new_comment(user: User, body: str, now: datetime) -> Comment:
        return Comment(author_user_id=user.id, author_github_id=user.external_id, author_username=user.username, body=body, created_at=now)
