import logging
import mimetypes
import os
import shutil
from collections.abc import Iterator
from email.utils import formatdate
from typing import Any, BinaryIO

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.db.database import get_db
from app.dependencies import get_preview_service
from app.schemas.problems import ProblemReportsResponse
from app.schemas.workspace import SelectionItem
from app.services.auth_service import require_github_user
from app.services.preview_service import PreviewService
from app.utils.http_utils import USER_CONTENT_HEADERS, compute_file_etag, if_none_match_matches, internal_errors
from app.utils.limits import KB
from app.utils.session_cookie import require_client_id

logger = logging.getLogger(__name__)


def _chunks(file: BinaryIO) -> Iterator[bytes]:
    with file:
        while chunk := file.read(64 * KB):
            yield chunk


router = APIRouter(prefix="/workspaces", tags=["Previews"])


@router.post(
    "/{workspace_id}/previews",
    summary="Generate Previews",
    description="Generate the preview for a workspace (owner only); everyone else sees this build",
    status_code=status.HTTP_200_OK,
)
async def generate_preview(
    workspace_id: str,
    db: Session = Depends(get_db),
    current_user: dict[str, Any] = Depends(require_github_user),
    preview_service: PreviewService = Depends(get_preview_service),
):
    with internal_errors("generate preview", logger):
        generated_previews = await preview_service.generate_preview(db=db, workspace_id=workspace_id, user_id=current_user["user"].id)

        # Preview HTML is regenerated on every request; never let the browser cache it.
        return Response(
            content=generated_previews,
            status_code=status.HTTP_200_OK,
            media_type="text/html",
            headers={"Cache-Control": "no-store", **USER_CONTENT_HEADERS},
        )


@router.get(
    "/{workspace_id}/previews/current",
    summary="Get the current preview",
    description="The owner's last generated preview for the workspace's selection, without building",
    status_code=status.HTTP_200_OK,
)
async def get_current_preview(
    workspace_id: str,
    db: Session = Depends(get_db),
    current_user: dict[str, Any] = Depends(require_github_user),
    preview_service: PreviewService = Depends(get_preview_service),
):
    with internal_errors("get current preview", logger):
        html = await preview_service.get_current_preview(db=db, workspace_id=workspace_id, user_id=current_user["user"].id)
        return Response(
            content=html, status_code=status.HTTP_200_OK, media_type="text/html", headers={"Cache-Control": "no-store", **USER_CONTENT_HEADERS}
        )


@router.get(
    "/{workspace_id}/problems",
    summary="Get the problems of the workspace",
    description="The last report of each check that found problems in the workspace's content, e.g. the last preview build",
    status_code=status.HTTP_200_OK,
    response_model=ProblemReportsResponse,
    response_model_exclude_none=True,
)
async def get_problems(
    workspace_id: str,
    db: Session = Depends(get_db),
    current_user: dict[str, Any] = Depends(require_github_user),
    preview_service: PreviewService = Depends(get_preview_service),
):
    with internal_errors("get problems", logger):
        return await preview_service.get_problems(db=db, workspace_id=workspace_id, user_id=current_user["user"].id)


@router.get(
    "/{workspace_id}/render/{file_path:path}",
    summary="Render a file",
    description="Render a single file of the workspace as HTML, for workspace types that preview the open file",
    status_code=status.HTTP_200_OK,
)
async def render_file(
    workspace_id: str,
    file_path: str,
    db: Session = Depends(get_db),
    current_user: dict[str, Any] = Depends(require_github_user),
    preview_service: PreviewService = Depends(get_preview_service),
):
    with internal_errors("render file", logger):
        html = await preview_service.render_file(db=db, file_path=file_path, workspace_id=workspace_id, user_id=current_user["user"].id)
        return Response(
            content=html, status_code=status.HTTP_200_OK, media_type="text/html", headers={"Cache-Control": "no-store", **USER_CONTENT_HEADERS}
        )


@router.get(
    "/{workspace_id}/previews/{file_path:path}",
    summary="Get preview static file asset",
    description="Get preview static file asset for a workspace",
    status_code=status.HTTP_200_OK,
)
async def get_preview_static_file(
    request: Request,
    workspace_id: str,
    file_path: str,
    db: Session = Depends(get_db),
    current_user: dict[str, Any] = Depends(require_github_user),
    preview_service: PreviewService = Depends(get_preview_service),
):
    with internal_errors("get preview static file", logger):
        # Raises 404 if the asset no longer exists (e.g. it was deleted).
        file, path = await preview_service.open_preview_static_file(
            db=db, file_path=file_path, workspace_id=workspace_id, user_id=current_user["user"].id
        )
        # Sent from the file opened after the check, never opened again by path
        stat_result = os.fstat(file.fileno())
        etag = compute_file_etag(stat_result)
        cache_headers = {
            "ETag": etag,
            "Last-Modified": formatdate(stat_result.st_mtime, usegmt=True),
            # Cache, but always revalidate: the browser sends If-None-Match and we answer with
            # 304 (unchanged), 200 (changed) or 404 (deleted). This keeps revalidation cheap
            # while guaranteeing a stale asset is never served.
            "Cache-Control": "no-cache",
        }

        if_none_match = request.headers.get("if-none-match")
        # Also on the 304: browsers update a cached response's headers from it
        headers = {**cache_headers, **USER_CONTENT_HEADERS}
        if if_none_match and if_none_match_matches(if_none_match, etag):
            file.close()
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)

        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return StreamingResponse(_chunks(file), media_type=media_type, headers=headers, background=BackgroundTask(file.close))


@router.get(
    "/{workspace_id}/download",
    summary="Download Previews PDF Document or DOCX",
    dependencies=[Depends(require_client_id)],
    description="Download Previews PDF Document or DOCX for a workspace",
    status_code=status.HTTP_200_OK,
)
async def download_preview_document(
    workspace_id: str,
    db: Session = Depends(get_db),
    current_user: dict[str, Any] = Depends(require_github_user),
    preview_service: PreviewService = Depends(get_preview_service),
    format: str = Query(..., enum=["pdf", "docx"]),
    selection: list[SelectionItem] = Query(min_length=1, max_length=50),
):
    media_types = {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    media_type = media_types.get(format, "application/octet-stream")
    with internal_errors("download preview document", logger):
        document = await preview_service.download_preview_document(
            db=db, selection=selection, format=format, workspace_id=workspace_id, user_id=current_user["user"].id
        )
        # Streamed from disk; the folder goes once sent, also when the client left early.
        return FileResponse(
            document, filename=document.name, media_type=media_type, background=BackgroundTask(shutil.rmtree, document.parent, ignore_errors=True)
        )
