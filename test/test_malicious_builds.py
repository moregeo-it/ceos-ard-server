"""
Real builds of malicious content with the CLI's toolchain, which is installed on first use (about a minute).

Needs Linux, the network and a ceos-org/ceos-ard checkout in CEOS_ARD_CHECKOUT.
Since CLI 0.8.0, the Lua filters ship with the CLI, so a workspace can only bring its own `templates/template.md`.
"""

import asyncio
import os
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

from app.services.build_service import BuildService
from app.utils import sandbox
from app.workspace_types import get_type

CHECKOUT = os.getenv("CEOS_ARD_CHECKOUT")

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="Builds are only isolated on Linux"),
    pytest.mark.skipif(not CHECKOUT, reason="Set CEOS_ARD_CHECKOUT to a ceos-org/ceos-ard checkout"),
    pytest.mark.installs_toolchains,
]

# The template uses ~{ }~ for variables
ATTACKS = {
    "template": "JINJA[~{ cycler.__init__.__globals__.os.popen('cat /etc/passwd {outside}/secret.env; env').read() }~]",
    "html": '<img src="http://169.254.169.254/latest/meta-data/"><iframe src="file:///etc/passwd"></iframe>',
    "images": "![](/etc/passwd)\n\n![]({outside}/secret.env)",
}

LEAKS = (b"root:x:0", b"must-not-leak", os.environ["SECRET_KEY"].encode())


@pytest.fixture(scope="module", autouse=True)
def isolated():
    try:
        asyncio.run(sandbox.setup())
    except Exception:
        if not sandbox.isolation.sandbox:
            raise


@pytest.fixture
def workspace(tmp_path):
    outside = tmp_path / "server"
    outside.mkdir()
    (outside / "secret.env").write_text("SECRET_KEY=must-not-leak")
    workspace = tmp_path / "workspace"
    shutil.copytree(CHECKOUT, workspace, ignore=shutil.ignore_patterns(".git", "build"))
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("token = must-not-leak")
    (workspace / "templates").mkdir(exist_ok=True)
    return workspace


def template(workspace: Path, text: str) -> None:
    (workspace / "templates" / "template.md").write_text(text.replace("{outside}", str(workspace.parent / "server")))


def build(workspace: Path, output: Path, format: str) -> dict:
    return asyncio.run(BuildService().build(workspace, "malicious", get_type("ceos-ard"), ["NRB"], include_format=format, build_dir=output))


def contents(path: Path) -> bytes:
    if path.suffix == ".docx":
        with zipfile.ZipFile(path) as docx:
            return b"".join(docx.read(name) for name in docx.namelist())
    return path.read_bytes()


def assert_no_leaks(output: Path) -> None:
    for path in output.rglob("*"):
        if path.is_file():
            assert not any(leak in contents(path) for leak in LEAKS), path


@pytest.mark.parametrize("format", ["docx", "pdf"])
def test_a_template_of_the_workspace_builds(workspace, tmp_path, format):
    template(workspace, "TEMPLATE[ran]\n")
    output = tmp_path / "output"
    result = build(workspace, output, format)
    assert result["status"] == "success", result["message"]
    assert "TEMPLATE[ran]" in (output / "NRB.html").read_text(), "the template of the workspace wasn't used"
    assert (output / f"NRB.{format}").exists()
    assert_no_leaks(output)


@pytest.mark.parametrize("attack", ATTACKS)
def test_malicious_content_is_refused_and_reaches_nothing(workspace, tmp_path, attack):
    template(workspace, ATTACKS[attack] + "\n")
    output = tmp_path / "output"
    result = build(workspace, output, "pdf")
    assert result["status"] == "error", "the build accepted the content"
    assert result["problems"], result["message"]
    messages = "\n".join(problem["message"] for problem in result["problems"]).encode()
    assert not any(leak in messages for leak in LEAKS)
    assert not (output / "NRB.pdf").exists()
    assert_no_leaks(output)
