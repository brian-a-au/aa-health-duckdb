"""The example report for GitHub Pages from scripts/make_demo.py.

The pages workflow runs the script with the latest release and publishes the page. These tests
build the page and check that it is the whole report, that it names the data as synthetic, that
it loads nothing from the internet, and that the workflow publishes only a release.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from ahd.fetch import _tool_version as tool_version

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "pages.yml"


def _load():
    spec = importlib.util.spec_from_file_location("make_demo", ROOT / "scripts/make_demo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_page_is_the_whole_report_of_this_version(tmp_path):
    page = _load().make(tmp_path / "site")
    assert page == tmp_path / "site" / "index.html"
    assert (tmp_path / "site" / ".nojekyll").read_text(encoding="utf-8") == ""
    html = page.read_text(encoding="utf-8")
    assert html.lower().startswith("<!doctype html>")
    assert "Example Retail (synthetic data)" in html
    assert 'http-equiv="Content-Security-Policy"' in html
    assert tool_version() in html
    # The three tabs of the report are all on the page.
    for tab in ("Components Summary", "Individual Component Summary", "Alerts Summary"):
        assert tab in html


def test_the_page_loads_nothing_from_the_internet(tmp_path):
    html = _load().make(tmp_path).read_text(encoding="utf-8")
    addresses = set(re.findall(r"https?://[^\s\"'<>)]+", html))
    assert addresses <= {"http://www.w3.org/2000/svg"}
    assert not re.search(r"<(script|link|img)[^>]+(src|href)=\"(https?:)?//", html)


def test_the_page_names_no_file_of_the_computer_that_made_it(tmp_path):
    html = _load().make(tmp_path / "site").read_text(encoding="utf-8")
    assert "demo.duckdb" not in html and "ahd-demo-" not in html and str(tmp_path) not in html


def test_the_workflow_publishes_the_latest_release_after_the_release_workflow():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "workflows: [release]" in workflow and "types: [completed]" in workflow
    assert "github.event.workflow_run.conclusion == 'success'" in workflow
    # A dry run of the release workflow is a workflow_dispatch, which publishes nothing.
    assert "github.event.workflow_run.event == 'push'" in workflow
    assert "gh release view" in workflow
    assert "ref: refs/tags/${{ steps.release.outputs.tag }}" in workflow
    assert "scripts/make_demo.py --out site" in workflow
    assert "persist-credentials: false" in workflow


def test_only_the_deploy_job_can_write_to_pages():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    top, build, deploy = re.split(r"\n  (?:build|deploy):\n", workflow)
    assert "permissions:\n  contents: read\n" in top
    assert "pages: write" not in build and "id-token: write" not in build
    assert "pages: write" in deploy and "id-token: write" in deploy
    assert "name: github-pages" in deploy


def test_every_action_is_pinned_to_a_commit():
    for line in WORKFLOW.read_text(encoding="utf-8").splitlines():
        if "uses:" in line:
            assert re.search(r"@[0-9a-f]{40} # v", line), line
