import shutil
import sys
from collections import OrderedDict
from pathlib import Path

import pygit2
import pytest
from conftest import file_url
from fastapi.testclient import TestClient

from app.db.database import SessionLocal
from app.main import app
from app.models.workspace import GitWorkspace
from app.services.events_service import event_broker
from app.utils import limits, yaml_cache
from app.utils.pfs_utils import PlainStringSafeLoader
from app.workspace_types.ceos_ard import CeosArdType

MB = 1024 * 1024


def names(response):
    assert response.status_code == 200, response.text
    return [item["name"] for item in response.json()]


def test_root_hides_build_files_and_templates(client, workspace):
    response = client.get(f"/workspaces/{workspace['id']}/files", params={"path": "/"})
    assert names(response) == ["glossary", "images", "pfs", "references", "requirements", "sections", "README.md"]


def test_search_skips_hidden_folders(client, workspace):
    # .github/workflows/build.yml and templates/template.html
    response = client.get(f"/workspaces/{workspace['id']}/search", params={"query": "build"})
    assert names(response) == []
    response = client.get(f"/workspaces/{workspace['id']}/search", params={"query": "template"})
    assert names(response) == []


@pytest.mark.parametrize("path", ["/templates", "/.github", "/.git"])
def test_hidden_folders_are_not_listed(client, workspace, path):
    response = client.get(f"/workspaces/{workspace['id']}/files", params={"path": path})
    assert response.status_code in (400, 403, 404), response.text


def test_workspaces_cloned_with_symlinks_check_out_none_after_a_restart(client, workspace):
    with SessionLocal() as db:
        path = str(db.get(GitWorkspace, workspace["id"]).abs_path)
    # As before core.symlinks=false was set for new clones
    pygit2.Repository(path).config["core.symlinks"] = True
    with TestClient(app):
        pass
    assert pygit2.Repository(path).config.get_bool("core.symlinks") is False


@pytest.mark.skipif(sys.platform == "win32", reason="Symlinks need extra rights on Windows")
def test_symlinks_are_not_listed_or_searched(client, workspace, tmp_path):
    secret = tmp_path / "secret.yaml"
    secret.write_text("SECRET_KEY: must-not-leak\n")
    with SessionLocal() as db:
        root = db.get(GitWorkspace, workspace["id"]).abs_path
    (root / "requirements" / "leak.yaml").symlink_to(secret)
    (root / "outside").symlink_to(tmp_path, target_is_directory=True)

    assert "leak.yaml" not in names(client.get(f"/workspaces/{workspace['id']}/files", params={"path": "/requirements"}))
    assert "outside" not in names(client.get(f"/workspaces/{workspace['id']}/files", params={"path": "/"}))
    assert names(client.get(f"/workspaces/{workspace['id']}/search", params={"query": "must-not-leak"})) == []
    response = client.get(file_url(workspace, "files", "/requirements/leak.yaml"))
    assert response.status_code in (400, 403, 404), response.text


def test_search_finds_names_and_contents(client, workspace):
    response = client.get(f"/workspaces/{workspace['id']}/search", params={"query": "machine readable"})
    assert response.status_code == 200, response.text
    results = response.json()
    assert [result["path"] for result in results] == ["/requirements/general/metadata-machine-readable.yaml"]
    assert results[0]["type"] == "content"
    assert results[0]["line"] == 6

    response = client.get(f"/workspaces/{workspace['id']}/search", params={"query": "accuracy"})
    assert [(result["path"], result["type"]) for result in response.json()] == [("/glossary/accuracy.yaml", "filename")]


def test_search_refuses_filters_the_type_does_not_have(client, workspace):
    response = client.get(f"/workspaces/{workspace['id']}/search", params={"filter": ["unknown:Requirement"]})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Unknown search filter: unknown"


def test_search_filters_by_file_type(client, workspace):
    def paths(**params):
        response = client.get(f"/workspaces/{workspace['id']}/search", params=params)
        assert response.status_code == 200, response.text
        return [result["path"] for result in response.json()]

    assert paths(filter=["type:Requirement"]) == ["/requirements/general/metadata-machine-readable.yaml", "/requirements/general/unused.yaml"]
    assert paths(filter=["type:Glossary term", "type:PFS"]) == ["/glossary/accuracy.yaml", "/pfs/NRB/document.yaml", "/pfs/SR/document.yaml"]
    assert paths(query="general", filter=["type:Section"]) == ["/sections/requirement-categories/general.yaml"]
    # References are found by their BibTeX text
    assert paths(query="flattening", filter=["type:Reference"]) == ["/references/small2011.bib"]

    response = client.get(f"/workspaces/{workspace['id']}/search", params={"filter": ["type:Image"]})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Unknown values of the search filter type: Image"


def test_search_skips_other_file_types(client, workspace):
    response = client.get(f"/workspaces/{workspace['id']}/search", params={"query": "<svg>"})
    assert response.status_code == 200, response.text
    assert response.json() == []


@pytest.mark.parametrize(
    ("path", "usage"),
    [
        (
            "/requirements/general/metadata-machine-readable.yaml",
            [{"label": "NRB", "path": "/pfs/NRB/document.yaml"}, {"label": "SR", "path": "/pfs/SR/document.yaml"}],
        ),
        ("/requirements/general/unused.yaml", []),
        ("/glossary/accuracy.yaml", None),
        ("/README.md", None),
    ],
)
def test_usage_lists_the_pfs_using_a_requirement(client, workspace, path, usage):
    response = client.get(file_url(workspace, "context", path))
    assert response.status_code == 200, response.text
    context = response.json()
    assert context["path"] == path
    assert context["tracks_usage"] == (usage is not None)

    response = client.get(file_url(workspace, "usage", path))
    if usage is None:
        assert response.status_code == 404, response.text
    else:
        assert response.status_code == 200, response.text
        assert sorted(response.json()["usage"], key=lambda item: item["label"]) == usage


def test_folders_do_not_track_usage(client, workspace):
    response = client.get(file_url(workspace, "context", "/requirements/general"))
    assert response.status_code == 200, response.text
    assert response.json()["tracks_usage"] is False


def test_requirements_are_unused_without_pfs(client, workspace):
    with SessionLocal() as db:
        root = db.get(GitWorkspace, workspace["id"]).abs_path
    shutil.rmtree(root / "pfs")
    response = client.get(file_url(workspace, "usage", "/requirements/general/metadata-machine-readable.yaml"))
    assert response.status_code == 200, response.text
    assert response.json() == {"usage": []}


def test_files_open_even_if_their_usage_fails(client, workspace, monkeypatch):
    def fail(self, workspace_path, file_path):
        raise ValueError("A PFS document that can't be parsed")

    monkeypatch.setattr(CeosArdType, "_requirement_usage", fail)
    path = "/requirements/general/unused.yaml"
    response = client.get(file_url(workspace, "context", path))
    assert response.status_code == 200, response.text
    assert response.json()["tracks_usage"] is True
    response = client.get(file_url(workspace, "usage", path))
    assert response.status_code == 500, response.text


def test_create_rename_and_delete_files(client, workspace):
    base = f"/workspaces/{workspace['id']}/files"
    response = client.post(base, json={"path": "/requirements/general", "name": "new.yaml", "type": "file"})
    assert response.status_code == 201, response.text
    assert response.json()["path"] == "/requirements/general/new.yaml"

    response = client.patch(file_url(workspace, "files", "/requirements/general/new.yaml"), json={"operation": "rename", "target": "renamed.yaml"})
    assert response.status_code == 200, response.text
    assert response.json()["path"] == "/requirements/general/renamed.yaml"

    response = client.delete(file_url(workspace, "files", "/requirements/general/renamed.yaml"))
    assert response.status_code in (200, 204), response.text
    assert "renamed.yaml" not in names(client.get(base, params={"path": "/requirements/general"}))


def test_existing_pfs_can_not_be_renamed_or_deleted(client, workspace):
    base = f"/workspaces/{workspace['id']}/files"
    response = client.patch(file_url(workspace, "files", "/pfs/SR"), json={"operation": "rename", "target": "SR2"})
    assert response.status_code == 403, response.text
    response = client.delete(file_url(workspace, "files", "/pfs/SR"))
    assert response.status_code == 403, response.text
    response = client.delete(file_url(workspace, "files", "/pfs/SR/document.yaml"))
    assert response.status_code == 403, response.text
    response = client.post(base, json={"path": "/pfs", "name": "notes.md", "type": "file"})
    assert response.status_code == 403, response.text


@pytest.fixture
def events(monkeypatch):
    emitted = []
    monkeypatch.setattr(event_broker, "emit", lambda workspace_id, event_type, **fields: emitted.append((event_type.value, fields["path"])))
    return emitted


def test_saving_a_new_file_uploads_it(client, workspace, events):
    response = client.put(file_url(workspace, "files", "/images/logo.png"), content=b"x" * MB)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "added"
    assert events == [("file.created", "/images/logo.png")]


def test_saving_an_existing_file(client, workspace, events):
    response = client.put(file_url(workspace, "files", "/README.md"), content="# Changed\n")
    assert response.status_code == 200, response.text
    assert events == [("file.saved", "/README.md")]


def test_file_contents_are_never_taken_from_a_cache(client, workspace):
    # Browsers would otherwise reuse a response without asking, and miss saves from other tabs
    response = client.get(file_url(workspace, "files", "/README.md"))
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["etag"]


@pytest.mark.parametrize("streamed", [False, True], ids=["content-length", "streamed"])
def test_files_over_the_limit_are_refused(client, workspace, events, streamed):
    content = b"x" * (MB + 1)
    response = client.put(file_url(workspace, "files", "/README.md"), content=iter([content[:MB], content[MB:]]) if streamed else content)
    assert response.status_code == 413, response.text
    assert client.get(file_url(workspace, "files", "/README.md")).text == "# CEOS-ARD\n"
    assert events == []


@pytest.mark.parametrize("path", ["/images/logo.svg", "/images/logo.html", "/images/my logo.png", "/images/ logo.png", "/images/.hidden/logo.png"])
def test_uploads_need_an_allowed_name_and_format(client, workspace, events, path):
    listing = names(client.get(f"/workspaces/{workspace['id']}/files", params={"path": "/images"}))
    response = client.put(file_url(workspace, "files", path), content=b"x")
    assert response.status_code == 400, response.text
    assert names(client.get(f"/workspaces/{workspace['id']}/files", params={"path": "/images"})) == listing
    assert events == []


@pytest.mark.parametrize("path", ["/pfs/notes.md", "/pfs/XYZ/document.yaml"])
def test_saving_does_not_create_files_where_the_menu_does_not_offer_it(client, workspace, path):
    response = client.put(file_url(workspace, "files", path), content="title: New\n")
    assert response.status_code == 403, response.text
    assert names(client.get(f"/workspaces/{workspace['id']}/files", params={"path": "/pfs"})) == ["NRB", "SR"]


def test_saving_creates_files_where_the_menu_offers_it(client, workspace):
    response = client.put(file_url(workspace, "files", "/requirements/general/new.yaml"), content="title: New\n")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "added"


def test_saving_restores_deleted_files(client, workspace):
    # E.g. a file that stayed open in the editor while its folder was deleted
    response = client.delete(file_url(workspace, "files", "/requirements/general"))
    assert response.status_code in (200, 204), response.text

    response = client.put(file_url(workspace, "files", "/requirements/general/unused.yaml"), content="title: Unused\n")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "modified"


def test_files_too_large_to_hold_in_memory_are_not_read(client, workspace, monkeypatch):
    monkeypatch.setattr(limits, "MAX_TEXT_SIZE", 1000)
    with SessionLocal() as db:
        root = db.get(GitWorkspace, workspace["id"]).abs_path
    large = "description: needle\n" + "#" * 2000 + "\n"
    (root / "README.md").write_text(large)
    (root / "pfs/SR/document.yaml").write_text("title: Surface Reflectance\n" + large)

    response = client.get(file_url(workspace, "files", "/README.md"))
    assert response.status_code == 413, response.text
    response = client.get(file_url(workspace, "diffs", "/README.md"))
    assert response.status_code == 413, response.text
    assert names(client.get(f"/workspaces/{workspace['id']}/search", params={"query": "needle"})) == []
    # The PFS whose document can't be read is left out
    response = client.get(file_url(workspace, "usage", "/requirements/general/metadata-machine-readable.yaml"))
    assert response.json()["usage"] == [{"label": "NRB", "path": "/pfs/NRB/document.yaml"}]


def test_diff_of_a_changed_file(client, workspace):
    response = client.put(file_url(workspace, "files", "/README.md"), content="# Changed\n")
    assert response.status_code == 200, response.text
    response = client.get(file_url(workspace, "diffs", "/README.md"))
    assert response.status_code == 200, response.text
    assert "-# CEOS-ARD" in response.text
    assert "+# Changed" in response.text


def test_other_files_have_a_limit_of_their_own(client, workspace, monkeypatch):
    with SessionLocal() as db:
        (db.get(GitWorkspace, workspace["id"]).abs_path / "images" / "large.png").write_bytes(b"x" * 2000)
    # Larger than text may be, but not than other files
    monkeypatch.setattr(limits, "MAX_TEXT_SIZE", 1000)
    response = client.get(file_url(workspace, "files", "/images/large.png"))
    assert response.status_code == 200, response.text
    assert response.content == b"x" * 2000

    monkeypatch.setattr(limits, "MAX_BINARY_SIZE", 1000)
    response = client.get(file_url(workspace, "files", "/images/large.png"))
    assert response.status_code == 413, response.text


def test_the_yaml_cache_holds_a_limited_size(tmp_path, monkeypatch):
    monkeypatch.setattr(yaml_cache, "_MAX_BYTES", 250)
    monkeypatch.setattr(yaml_cache, "_cache", OrderedDict())
    monkeypatch.setattr(yaml_cache, "_cached_bytes", 0)
    for name in ("a", "b", "c"):
        (tmp_path / f"{name}.yaml").write_text(f"name: {name}\n" + "#" * 90 + "\n")
        yaml_cache.load_yaml_cached(tmp_path / f"{name}.yaml", PlainStringSafeLoader)
    assert [Path(key).name for key in yaml_cache._cache] == ["b.yaml", "c.yaml"]
    assert yaml_cache._cached_bytes <= 250


def test_new_names_the_workspace_hides_are_refused(client, workspace):
    base = f"/workspaces/{workspace['id']}/files"
    # CEOS-ARD hides the root folders build and templates
    response = client.post(base, json={"path": "/", "name": "templates", "type": "folder"})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "The workspace hides templates, choose another name"
    response = client.patch(file_url(workspace, "files", "/sections"), json={"operation": "rename", "target": "build"})
    assert response.status_code == 400, response.text
    assert "build" not in names(client.get(base, params={"path": "/"}))


def test_references_need_a_lowercase_bib_extension(client, workspace):
    message = "References are BibTeX files with the extension .bib in lowercase, e.g. Bell2023.bib"
    response = client.put(file_url(workspace, "files", "/references/Bell2023.BIB"), content="@article{Bell2023, title = {T}}")
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == message

    response = client.patch(file_url(workspace, "files", "/references/small2011.bib"), json={"operation": "rename", "target": "small2011.BIB"})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == message

    response = client.put(file_url(workspace, "files", "/references/Bell2023.bib"), content="@article{Bell2023, title = {T}}")
    assert response.status_code in (200, 201), response.text
