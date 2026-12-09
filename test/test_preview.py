import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_comments import client_of, create_user

from app import dependencies
from app.db.database import SessionLocal
from app.models.workspace import GitWorkspace
from app.models.workspace_share import AccessMode, CollaboratorStatus, WorkspaceCollaborator
from app.services.build_service import BuildService
from app.services.events_service import event_broker
from app.services.preview_service import PreviewService
from app.utils.locks import build_locks


@pytest.fixture
def builds(monkeypatch):
    """Replaces the ceos-ard CLI with a build that writes a small document."""
    calls = []

    async def build(workspace_path, workspace_id, workspace_type, selection, include_format=None, build_dir=None):
        calls.append({"selection": selection, "include_format": include_format})
        prefix = Path(dependencies.build_service.output_prefix(workspace_type, workspace_path, selection, build_dir))
        prefix.parent.mkdir(parents=True, exist_ok=True)
        prefix.with_suffix(".html").write_text(
            "<h1>Preview</h1><!-- edit: pfs/NRB/document.yaml --><p>Text</p><h2><!-- edit:pfs/NRB/document.yaml#/background -->Background</h2>",
            encoding="utf-8",
        )
        for suffix in (".pdf", ".docx"):
            prefix.with_suffix(suffix).write_bytes(b"document")
        return {"status": "success", "message": "Build completed successfully.", "output_file": str(prefix), "problems": []}

    monkeypatch.setattr(dependencies.build_service, "build", build)
    return calls


ERROR = {"file": "pfs/NRB/document.yaml", "line": 3, "column": 1, "severity": "error", "message": "Unknown PFS XYZ"}
WARNING = {"pfs": "NRB", "severity": "warning", "message": "Glossary term x is deprecated"}


@pytest.fixture
def build_result(monkeypatch):
    """Replaces the build with one that answers with the result given by `set()`, and writes a preview if it succeeds."""
    result = {}

    async def build(workspace_path, workspace_id, workspace_type, selection, include_format=None, build_dir=None):
        prefix = Path(dependencies.build_service.output_prefix(workspace_type, workspace_path, selection, build_dir))
        if result.get("status") == "success":
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".html").write_text("<h1>Preview</h1>", encoding="utf-8")
        return {"output_file": str(prefix), **result}

    monkeypatch.setattr(dependencies.build_service, "build", build)
    return SimpleNamespace(set=lambda **values: result.update(values))


@pytest.fixture
def events(monkeypatch):
    emitted = []
    monkeypatch.setattr(event_broker, "emit", lambda workspace_id, event_type, **fields: emitted.append((event_type.value, fields)))
    return emitted


def test_preview_builds_the_selected_pfs(client, workspace, builds):
    response = client.post(f"/workspaces/{workspace['id']}/previews")
    assert response.status_code == 200, response.text
    assert builds == [{"selection": ["NRB"], "include_format": None}]
    assert '<button class="edit" value="/pfs/NRB/document.yaml">Edit</button>' in response.text
    assert '<a name="/pfs/NRB/document.yaml"></a><button class="edit" value="/pfs/NRB/document.yaml#/background">Edit</button>' in response.text
    assert "<!--" not in response.text

    response = client.get(f"/workspaces/{workspace['id']}/previews/current")
    assert response.status_code == 200, response.text
    assert "<h1>Preview</h1>" in response.text


def test_preview_requires_a_pfs(client, workspace, builds):
    with SessionLocal() as db:
        db.get(GitWorkspace, workspace["id"]).selection = []
        db.commit()

    response = client.post(f"/workspaces/{workspace['id']}/previews")
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Select at least one PFS for the preview"


@pytest.mark.parametrize(("format", "media_type"), [("pdf", "application/pdf"), ("docx", "application/vnd.openxmlformats")])
def test_download_document(client, workspace, builds, format, media_type):
    response = client.get(f"/workspaces/{workspace['id']}/download", params={"format": format, "selection": ["NRB"]})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(media_type)
    assert builds[0]["selection"] == ["NRB"]


def test_each_user_runs_one_build_at_a_time():
    running = []
    peak = 0

    async def build(**kwargs):
        nonlocal peak
        running.append(kwargs["workspace_id"])
        peak = max(peak, len(running))
        await asyncio.sleep(0.05)
        running.pop()
        return {"status": "success", "output_file": "prefix"}

    service = PreviewService(build_service=SimpleNamespace(build=build))
    workspace = SimpleNamespace(abs_path=Path("."), id="workspace", workspace_type=None)

    async def builds(users):
        await asyncio.gather(*(service._build(workspace, user, ["NRB"]) for user in users))

    asyncio.run(builds(["jane", "jane", "jane"]))
    assert peak == 1
    peak = 0
    asyncio.run(builds(["jane", "john"]))
    assert peak == 2


@pytest.mark.skipif(sys.platform == "win32", reason="Symlinks need extra rights on Windows")
def test_preview_assets_are_not_read_through_symlinks(client, workspace, builds, tmp_path):
    response = client.post(f"/workspaces/{workspace['id']}/previews")
    assert response.status_code == 200, response.text
    secret = tmp_path / "secret.png"
    secret.write_text("SECRET_KEY=must-not-leak")
    with SessionLocal() as db:
        build = db.get(GitWorkspace, workspace["id"]).abs_path / "build"
    # A build can leave symlinks in its output, the sandbox only stops it from reading their targets
    (build / "leak.png").symlink_to(secret)
    (build / "workspace.png").symlink_to(build.parent / "README.md")

    for asset in ("leak.png", "workspace.png"):
        response = client.get(f"/workspaces/{workspace['id']}/previews/{asset}")
        assert response.status_code in (400, 404), response.text
        assert "must-not-leak" not in response.text


def test_downloads_only_offer_pdf_and_word(client, workspace, builds):
    response = client.get(f"/workspaces/{workspace['id']}/download", params={"format": "escape/../../../etc/hostname", "selection": ["NRB"]})
    assert response.status_code == 400, response.text
    assert builds == []


def test_downloads_only_build_existing_pfs(client, workspace, builds):
    response = client.get(f"/workspaces/{workspace['id']}/download", params={"format": "pdf", "selection": ["XYZ"]})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "The workspace has no PFS XYZ"
    assert builds == []


def test_build_results_are_only_taken_from_their_folder(tmp_path):
    output = tmp_path / "output"
    # A build can create a folder that a document's name then leads through
    (output / "NRB.escape").mkdir(parents=True)
    (tmp_path / "secret.env").write_text("SECRET_KEY=must-not-leak")
    assert BuildService.artifact(output / "NRB.escape/../../secret.env", output) is None
    assert BuildService.artifact(tmp_path / "secret.env", output) is None

    (output / "NRB.pdf").write_bytes(b"document")
    assert BuildService.artifact(output / "NRB.pdf", output) == output / "NRB.pdf"


def test_preview_assets_are_opened_while_no_build_runs(client, workspace, builds, user):
    response = client.post(f"/workspaces/{workspace['id']}/previews")
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        (db.get(GitWorkspace, workspace["id"]).abs_path / "build" / "logo.png").write_bytes(b"image")

    async def request_during_a_build():
        # A running build could swap a checked folder for a symlink before the asset is opened
        async with build_locks(workspace["id"]):
            with SessionLocal() as db:
                request = asyncio.create_task(dependencies.preview_service.open_preview_static_file(db, "logo.png", workspace["id"], user.id))
                await asyncio.sleep(0.2)
                assert not request.done()
        file, _ = await request
        with file:
            return file.read()

    assert asyncio.run(request_during_a_build()) == b"image"
    response = client.get(f"/workspaces/{workspace['id']}/previews/logo.png")
    assert response.status_code == 200, response.text
    assert response.content == b"image"
    assert response.headers["content-type"] == "image/png"


def test_problems_are_empty_until_the_first_build(client, workspace):
    response = client.get(f"/workspaces/{workspace['id']}/problems")
    assert response.status_code == 200, response.text
    assert response.json() == {}


def test_builds_that_fail_because_of_the_content_are_reported(client, workspace, build_result, events):
    build_result.set(status="error", message="Generating the document failed with 1 error", problems=[ERROR, WARNING])
    response = client.post(f"/workspaces/{workspace['id']}/previews")
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == {"message": "Generating the document failed with 1 error", "problems": [ERROR, WARNING]}

    report = client.get(f"/workspaces/{workspace['id']}/problems").json()["build"]
    assert datetime.fromisoformat(report.pop("finished")) <= datetime.now(UTC)
    assert report == {"status": "failed", "selection": ["NRB"], "problems": [ERROR, WARNING]}
    # Without an actor, so the client that built gets it too; no new preview
    assert events == [("problems.updated", {"check": "build", "status": "failed", "errors": 1, "warnings": 1})]


def test_successful_builds_replace_the_report_with_their_warnings(client, workspace, build_result, events):
    build_result.set(status="error", message="Generating the document failed with 1 error", problems=[ERROR])
    assert client.post(f"/workspaces/{workspace['id']}/previews").status_code == 422
    assert client.get(f"/workspaces/{workspace['id']}/previews/current").status_code == 404

    events.clear()
    build_result.set(status="success", message="Build completed successfully.", problems=[WARNING])
    response = client.post(f"/workspaces/{workspace['id']}/previews")
    assert response.status_code == 200, response.text
    report = client.get(f"/workspaces/{workspace['id']}/problems").json()["build"]
    assert (report["status"], report["selection"], report["problems"]) == ("succeeded", ["NRB"], [WARNING])
    assert [event for event, _ in events] == ["problems.updated", "preview.generated"]
    assert events[0][1] == {"check": "build", "status": "succeeded", "errors": 0, "warnings": 1}


@pytest.mark.parametrize(
    "message",
    ["Generating the document took longer than 600 seconds and was stopped.", "The toolchain ceos-ard-cli-0.8.8 isn't installed"],
)
def test_builds_that_could_not_run_are_reported_with_their_error(client, workspace, build_result, events, message):
    build_result.set(status="error", message=message)
    response = client.post(f"/workspaces/{workspace['id']}/previews")
    assert response.status_code == 500, response.text
    assert response.json()["detail"] == message

    report = client.get(f"/workspaces/{workspace['id']}/problems").json()["build"]
    assert (report["status"], report["problems"]) == ("failed", [{"severity": "error", "message": message}])
    assert events == [("problems.updated", {"check": "build", "status": "failed", "errors": 1, "warnings": 0})]


def test_downloads_only_report_problems_in_their_response(client, workspace, build_result, events):
    build_result.set(status="error", message="Generating the document failed with 1 error", problems=[ERROR])
    response = client.get(f"/workspaces/{workspace['id']}/download", params={"format": "pdf", "selection": ["NRB"]})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["problems"] == [ERROR]

    assert client.get(f"/workspaces/{workspace['id']}/problems").json() == {}
    assert events == []


def test_every_role_sees_the_problems(client, workspace, build_result, user):
    build_result.set(status="error", message="Generating the document failed with 1 error", problems=[ERROR])
    assert client.post(f"/workspaces/{workspace['id']}/previews").status_code == 422

    viewer = create_user("problemviewer", "8181")
    with SessionLocal() as db:
        db.add(
            WorkspaceCollaborator(
                workspace_id=workspace["id"],
                invitee_github_id=viewer.external_id,
                invitee_github_username=viewer.username,
                invitee_user_id=viewer.id,
                invited_by_user_id=user.id,
                mode=AccessMode.READONLY,
                status=CollaboratorStatus.ACCEPTED,
                accepted_at=datetime.now(UTC),
            )
        )
        db.commit()
    with client_of(viewer) as viewer_client:
        response = viewer_client.get(f"/workspaces/{workspace['id']}/problems")
        assert response.status_code == 200, response.text
        assert response.json()["build"]["problems"] == [ERROR]
        # Building stays the owner's
        assert viewer_client.post(f"/workspaces/{workspace['id']}/previews").status_code == 403


def test_the_report_replaces_what_the_build_wrote_in_its_place(client, workspace, build_result, monkeypatch):
    forged = {"build": {"status": "succeeded", "finished": "2026-01-01T00:00:00Z", "selection": ["NRB"], "problems": []}}
    build = dependencies.build_service.build

    async def forging_build(workspace_path, *args, **kwargs):
        result = await build(workspace_path, *args, **kwargs)
        (workspace_path / "build").mkdir(exist_ok=True)
        (workspace_path / "build" / "problems.json").write_text(json.dumps(forged), encoding="utf-8")
        return result

    monkeypatch.setattr(dependencies.build_service, "build", forging_build)
    build_result.set(status="error", message="Generating the document failed with 1 error", problems=[ERROR])
    assert client.post(f"/workspaces/{workspace['id']}/previews").status_code == 422
    assert client.get(f"/workspaces/{workspace['id']}/problems").json()["build"]["problems"] == [ERROR]


def test_unreadable_reports_count_as_none(client, workspace):
    with SessionLocal() as db:
        path = db.get(GitWorkspace, workspace["id"]).abs_path / "build"
    path.mkdir(exist_ok=True)
    (path / "problems.json").write_text("{not json", encoding="utf-8")
    assert client.get(f"/workspaces/{workspace['id']}/problems").json() == {}
