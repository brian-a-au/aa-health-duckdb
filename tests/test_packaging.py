"""The package metadata, the README and the release workflow agree with each other."""

import ast
import fnmatch
import hashlib
import json
import re
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

from ahd.fetch import DIST_NAME, _tool_version

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def test_the_pypi_name_is_the_one_the_tool_reads_its_version_from():
    assert PROJECT["name"] == DIST_NAME == "aa-health-duckdb"
    assert _tool_version() == PROJECT["version"]


def test_the_changelog_has_a_section_for_the_version():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(
        rf"^## {re.escape(PROJECT['version'])} \(\d{{4}}-\d{{2}}-\d{{2}}\)$",
        changelog,
        re.MULTILINE,
    )


def test_the_readme_has_no_relative_links():
    # PyPI shows the README outside the repository, where a relative link points at pypi.org.
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    targets = re.findall(r"\]\(([^)\s]+)\)", readme)
    assert targets
    assert [t for t in targets if not re.match(r"(https?:|mailto:|#)", t)] == []


def test_the_readme_installs_from_pypi():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"uv tool install {DIST_NAME}" in readme and f"pipx install {DIST_NAME}" in readme


def test_the_release_workflow_matches_the_pypi_publisher():
    # PyPI trusts this file name and environment. Changing either one breaks the upload.
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert 'tags:\n      - "v*.*.*"' in workflow and "workflow_dispatch:" in workflow
    assert "environment: pypi" in workflow and "id-token: write" in workflow
    assert "pypa/gh-action-pypi-publish@" in workflow
    # The tag, signature and main checks, the upload and the check after it run only for a pushed tag,
    # never for a dry run. The GitHub release needs the upload, so it never runs in a dry run.
    assert workflow.count("if: github.event_name == 'push'") == 5


def test_codeql_scans_python_javascript_and_the_workflows():
    workflow = (ROOT / ".github" / "workflows" / "codeql.yml").read_text(encoding="utf-8")
    for language in ("python", "javascript-typescript", "actions"):
        assert f"- language: {language}" in workflow
    assert "queries: security-and-quality" in workflow and "security-events: write" in workflow


def _workflows():
    folder = ROOT / ".github" / "workflows"
    paths = sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")])
    assert paths, "no workflow file found"
    return {path.name: path.read_text(encoding="utf-8") for path in paths}


def test_review_script_matches_the_standard():
    # The script is a copy of the shared one in bau-claude-skills. SOURCE.json records its hash.
    record = json.loads((ROOT / "scripts" / "dependabot_review.SOURCE.json").read_text("utf-8"))
    script = (ROOT / "scripts" / "dependabot_review.py").read_bytes()
    assert hashlib.sha256(script).hexdigest() == record["sha256"]


def test_only_the_reviewed_workflow_merges_a_dependabot_update():
    # The shared script merges, and only the auto-merge workflow passes --apply to it.
    # No workflow uses gh pr merge, --auto or enablePullRequestAutoMerge.
    for name, text in _workflows().items():
        for banned in ("gh pr merge", "--auto", "enablePullRequestAutoMerge"):
            assert banned not in text, f"{name} holds {banned}"
        assert ("--apply" in text) == (name == "dependabot-auto-merge.yml"), name


def test_the_auto_merge_workflow_runs_the_script_from_main_and_not_on_pull_request():
    text = _workflows()["dependabot-auto-merge.yml"]
    on_block = text.split("\npermissions:")[0]
    assert "workflow_run:" in on_block and "pull_request:" not in on_block
    assert "pull_request_target" not in text
    assert "ref: main" in text and "persist-credentials: false" in text
    assert "scripts/dependabot_review.py" in text
    assert "github.event.pull_request.head" not in text
    # The concurrency is on the job, so a run for another workflow cannot cancel a waiting merge.
    assert text.index("concurrency:") > text.index("review-and-merge:")


def test_the_policy_workflow_reads_the_script_from_the_base_and_never_merges():
    text = _workflows()["dependabot-policy.yml"]
    assert "ref: ${{ github.event.pull_request.base.sha }}" in text
    assert "APPROVE" not in text and "pull-requests: write" not in text


def test_both_workflows_pass_the_same_trusted_tools_and_required_checks():
    def arguments(text, flag):
        return re.findall(rf'--{flag} "([^"]+)"', text)

    policy = _workflows()["dependabot-policy.yml"]
    merge = _workflows()["dependabot-auto-merge.yml"]
    for flag in ("trusted", "required-check", "package"):
        assert arguments(policy, flag) == arguments(merge, flag) != [], flag


def test_the_dependabot_config_follows_the_standard():
    text = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert text.count("default-days: 4") == 1 and text.count("default-days: 7") == 1
    assert "day: monday" in text and "day: wednesday" in text
    assert text.index("dev-minor-and-patch") < text.index("runtime-minor-and-patch")
    trusted = ["ruff", "pytest", "pytest-cov", "pytest-xdist", "mypy"]
    config = yaml_free_group(text, "dev-minor-and-patch")
    assert config == trusted
    for name in ("dependabot-policy.yml", "dependabot-auto-merge.yml"):
        assert re.findall(r'--trusted "([^"]+)"', _workflows()[name]) == trusted
        assert re.findall(r'--package "([^"]+)"', _workflows()[name]) == [PROJECT["name"]]


def yaml_free_group(text, group):
    # The names under `patterns:` of one group, read without a YAML parser.
    block = text.split(f"      {group}:\n", 1)[1].split("update-types:", 1)[0]
    return re.findall(r"^          - (\S+)$", block, re.MULTILINE)


def test_the_auto_merge_workflow_waits_for_every_workflow_that_makes_a_required_check():
    names = {
        re.search(r"^name: (.+)$", text, re.MULTILINE).group(1) for text in _workflows().values()
    }
    merge = _workflows()["dependabot-auto-merge.yml"]
    listed = re.search(r"workflows: \[(.+)\]", merge).group(1).split(", ")
    assert set(listed) <= names
    assert {"dependabot-policy", "dependency-review", "lint", "tests", "codeql"} <= set(listed)


def test_the_release_workflow_checks_the_package_data_of_the_wheel():
    # ahd --help loads no package data. check_wheel.py reads views.sql, the template and the
    # page files from the installed wheel.
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert '"$RUNNER_TEMP/try/bin/python" -I scripts/check_wheel.py' in workflow


def test_check_wheel_runs_ahd_from_its_package_data(tmp_path):
    done = subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts" / "check_wheel.py"), str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "from its package data" in done.stdout
    [page] = tmp_path.glob("*.html")
    assert "Orders" in page.read_text(encoding="utf-8")


def test_the_source_package_holds_the_files_its_tests_read():
    # The tests in the source package read these files, e.g., test_docs checks the links of
    # AGENTS.md and the README link to docs/showcase.png, and test_packaging reads the workflows.
    tool = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    excluded = tool["hatch"]["build"]["targets"]["sdist"]["exclude"]
    needed_files = ("AGENTS.md", "CONTRIBUTING.md", "SECURITY.md", "README.md", ".github")
    for needed in (*needed_files, "docs/showcase.png"):
        assert (ROOT / needed).exists()
        assert not any(fnmatch.fnmatch(needed, pattern) for pattern in excluded), needed


RELEASE = ROOT / ".github" / "workflows" / "release.yml"


def _jobs(text: str) -> dict[str, str]:
    """The text of each job of a workflow, by the name of the job."""
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([\w-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _steps(job: str) -> dict[str, str]:
    """The text of each named step of a job, by its name."""
    parts = re.split(r"^      - name: (.+)\n", job, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


# The gates before the upload, as steps of the build job, each with the commands that make it a
# gate. The upload needs the build job, so a failed gate stops it.
GATES = {
    "Check that the tagged commit is on main": (
        'git merge-base --is-ancestor "$GITHUB_SHA" origin/main',
    ),
    "Check that the tag is signed and annotated": ('"$(jq -r .verification.verified <<<"$tag")"',),
    "Check that the version files agree": (
        "run: uv run --locked python scripts/check_version_sync.py\n",
    ),
    "Lint": (
        "uv run --locked ruff check\n",
        "uv run --locked ruff format --check\n",
        "uv run --locked mypy\n",
    ),
    "Test": ("--cov-fail-under=95",),
    "Check that the tag matches the version and the changelog": (
        'TAG_VERSION="${GITHUB_REF_NAME#v}"\n',
        (
            "PKG_VERSION=\"$(uv run --locked python -c 'import tomllib; print(tomllib.load(open("
            '"pyproject.toml", "rb"))["project"]["version"])\')"\n'
        ),
        'grep -q "^## $PKG_VERSION "',
    ),
    "Build the wheel and the source package": (
        "uv build --no-build-isolation --out-dir dist/packages",
    ),
    "Install the wheel and run ahd": (
        'uv venv --python 3.14 "$RUNNER_TEMP/try"\n',
        'uv pip install --python "$RUNNER_TEMP/try" dist/packages/*.whl\n',
        '"$RUNNER_TEMP/try/bin/ahd" --help\n',
    ),
    "Write SHA256SUMS": ("sha256sum",),
}

# The condition of each gate whose failing branch must end the step with an error.
FAILS = {
    "Check that the tagged commit is on main": (
        'if ! git merge-base --is-ancestor "$GITHUB_SHA" origin/main; then',
    ),
    "Check that the tag matches the version and the changelog": (
        'if [ "$TAG_VERSION" != "$PKG_VERSION" ]; then',
        'if ! grep -q "^## $PKG_VERSION " CHANGELOG.md; then',
    ),
    "Install the wheel and run ahd": ('if [ "$GOT" != "$WANT" ]; then',),
}


def _fails(step: str, condition: str) -> bool:
    """Whether the step runs condition, then prints an error and exits with 1 when it holds."""
    branch = re.escape(condition) + r'\n +echo "::error::[^\n]+"\n +exit 1\n +fi\n'
    return re.search(branch, step) is not None


def _python(step: str) -> ast.Module:
    """The parsed Python script that the step runs as a heredoc."""
    [script] = re.findall(r"<<'PYTHON'\n(.*?)\n *PYTHON\n", step, re.DOTALL)
    return ast.parse(textwrap.dedent(script))


def _stops(tree: ast.Module, condition: str) -> bool:
    """Whether the script has an if on condition whose branch raises SystemExit and does no more."""
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and ast.unparse(node.test) == condition:
            stop = node.body[-1]
            return (
                len(node.body) == 1
                and not node.orelse
                and isinstance(stop, ast.Raise)
                and isinstance(stop.exc, ast.Call)
                and ast.unparse(stop.exc.func) == "SystemExit"
            )
    return False


def _assigned(tree: ast.Module) -> dict[str, list[str]]:
    """The values that the script assigns to each plain name, in the order of the script."""
    values: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            values.setdefault(node.targets[0].id, []).append(ast.unparse(node.value))
    return values


def test_the_upload_needs_every_gate_and_runs_only_when_they_pass():
    """The signed tag publishes with no approval, so the workflow itself holds every gate."""
    jobs = _jobs(RELEASE.read_text(encoding="utf-8"))
    assert list(jobs) == ["checks", "build", "check-dist", "publish", "github-release", "verify"]
    # The gates are steps of the checks, build and check-dist jobs. The upload needs all three.
    build = {
        **_steps(jobs["checks"]),
        **_steps(jobs["build"]),
        **_steps(jobs["check-dist"]),
    }
    assert re.search(r"^    needs: checks$", jobs["build"], re.MULTILINE)
    assert re.search(r"^    needs: build$", jobs["check-dist"], re.MULTILINE)
    for name, commands in GATES.items():
        for command in commands:
            assert command in build[name], (name, command)
    for name, conditions in FAILS.items():
        assert "set -euo pipefail" in build[name], name
        for condition in conditions:
            assert _fails(build[name], condition), (name, condition)
    # A gate that only warns, or that is skipped for a tag, would not stop the upload.
    assert "continue-on-error" not in RELEASE.read_text(encoding="utf-8")
    for name in GATES:
        step_if = re.findall(r"^        if: (.+)$", build[name], re.MULTILINE)
        assert step_if in ([], ["github.event_name == 'push'"]), name
    assert "fetch-depth: 0" in jobs["checks"]
    publish = jobs["publish"]
    assert re.search(r"^    needs: \[build, check-dist\]$", publish, re.MULTILINE)
    assert re.search(r"^    if: github.event_name == 'push'$", publish, re.MULTILINE)
    assert re.search(r"^    environment: pypi$", publish, re.MULTILINE)
    # The upload checks that it has the files that build checked.
    assert list(_steps(publish)) == [
        "Fetch the checked files",
        "Check the SHA-256 sums",
        "Upload to PyPI",
    ]
    sums = _steps(publish)["Check the SHA-256 sums"]
    assert "cd dist/packages && sha256sum -c ../SHA256SUMS\n" in sums
    # No condition such as always() lets a job run after a failed or skipped gate.
    for job in jobs.values():
        assert "always()" not in job and "failure()" not in job and "cancelled()" not in job


def test_the_installed_wheel_must_have_the_version_of_the_package():
    install = _steps(_jobs(RELEASE.read_text(encoding="utf-8"))["check-dist"])[
        "Install the wheel and run ahd"
    ]
    lines = [line.strip() for line in install.splitlines()]
    # WANT is the version in pyproject.toml. GOT is the version of the installed package, read
    # with the python of the new environment, not with the python of the project.
    assert (
        "WANT=\"$(python3 -c 'import tomllib; print(tomllib.load(open("
        '"pyproject.toml", "rb"))["project"]["version"])\')"'
    ) in lines
    assert (
        'GOT="$("$RUNNER_TEMP/try/bin/python" -c \'from importlib.metadata import version; '
        'print(version("aa-health-duckdb"))\')"'
    ) in lines
    # The environment is made and the wheel installed before the versions are read and compared.
    order = [
        lines.index('uv venv --python 3.14 "$RUNNER_TEMP/try"'),
        lines.index('uv pip install --python "$RUNNER_TEMP/try" dist/packages/*.whl'),
        next(i for i, line in enumerate(lines) if line.startswith("GOT=")),
        lines.index('if [ "$GOT" != "$WANT" ]; then'),
    ]
    assert order == sorted(order)
    # The failing branch of the comparison ends the step with an error.
    assert "set -euo pipefail" in lines
    assert _fails(install, 'if [ "$GOT" != "$WANT" ]; then')


def test_the_github_release_and_the_checks_after_the_upload_follow_the_upload():
    jobs = _jobs(RELEASE.read_text(encoding="utf-8"))
    assert re.search(r"^    needs: \[build, publish\]$", jobs["github-release"], re.MULTILINE)
    verify = jobs["verify"]
    assert re.search(r"^    needs: \[publish, github-release\]$", verify, re.MULTILINE)
    assert re.search(r"^    permissions:\n      contents: read$", verify, re.MULTILINE)
    steps = _steps(verify)
    release = steps["Check that the GitHub release holds the same files"]
    # The release holds exactly the built files and SHA256SUMS, with the same sums.
    for check in (
        "set -euo pipefail\n",
        "diff <(find release -type f -printf '%f\\n' | sort) \\\n",
        "<( (find dist/packages -type f -printf '%f\\n'; echo SHA256SUMS) | sort)\n",
        "cmp release/SHA256SUMS dist/SHA256SUMS\n",
        "cd release && sha256sum -c SHA256SUMS\n",
    ):
        assert check in release, check
    tree = _python(steps["Check the digests and the attestations on PyPI"])
    # Each check that fails stops the step with an error.
    for condition in ("files != built", "(filename, digest) not in subjects"):
        assert _stops(tree, condition), condition
    # The built digests come from the checked files, the listed files from the JSON of the
    # version on PyPI, and the attestations from the provenance of each file on PyPI.
    values = _assigned(tree)
    assert values["built"] == [
        "{p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path('dist/packages').iterdir()}"
    ]
    assert values["files"] == [
        "{}",
        "{u['filename']: u['digests']['sha256'] for u in json.load(resp)['urls']}",
    ]
    assert values["provenance"] == [
        "get(f'https://pypi.org/integrity/{name}/{version}/{filename}/provenance')"
    ]
    [listing] = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.With)
        and any(
            isinstance(t, ast.Assign) and ast.unparse(t.targets[0]) == "files" for t in node.body
        )
    ]
    assert [ast.unparse(item) for item in listing.items] == [
        "urllib.request.urlopen(f'https://pypi.org/pypi/{name}/{version}/json', timeout=30) as resp"
    ]


def test_no_release_step_waits_for_a_person():
    """The docs say that the tag push publishes, and tell no one to approve anything."""
    text = (ROOT / "docs" / "development.md").read_text(encoding="utf-8")
    release = text.split("## Release a new version", 1)[1].split("\n## ", 1)[0]
    assert 'git tag -s v0.2.0 <release commit> -m "Release v0.2.0"' in release
    assert "publishes to PyPI with no further approval" in release
    for word in ("approve", "reviewer"):
        assert word not in release.lower(), word


def test_the_signed_tag_gate_cannot_be_left_out_or_skipped():
    """The gate reads the tag with the GitHub API and the workflow token, so it needs no key."""
    text = RELEASE.read_text(encoding="utf-8")
    # A step that is commented out is not a step, so no line may hide one.
    assert not re.search(r"^\s*#.*(- name:|run:|if:)", text, re.MULTILINE)
    jobs = _jobs(text)
    build = _steps(jobs["checks"])
    gate = build["Check that the tag is signed and annotated"]
    # It is in the job that the build needs, so a tag that fails it never reaches the upload.
    assert re.search(r"^    needs: checks$", jobs["build"], re.MULTILINE)
    assert re.findall(r"^        if: (.+)$", gate, re.MULTILINE) == ["github.event_name == 'push'"]
    assert "GH_TOKEN: ${{ github.token }}" in gate
    for check in (
        '"repos/$GITHUB_REPOSITORY/git/ref/tags/$GITHUB_REF_NAME"',
        '"$(jq -r .object.type <<<"$ref")" != "tag"',
        '"$(jq -r .tag <<<"$tag")" != "$GITHUB_REF_NAME"',
        '"$(jq -r .object.sha <<<"$tag")" != "$GITHUB_SHA"',
        '"$(jq -r .verification.verified <<<"$tag")" != "true"',
    ):
        assert check in gate, check
    # Only a failed API call is tried again, a bounded number of times, each with a time limit.
    assert "for wait in 5 15 30 0; do" in gate and 'timeout 30 gh api "$1"' in gate
    assert gate.count("exit 1") == 4


VERSION_GATE = "Check that the version files agree"
VERSION_CHECK = "uv run --locked python scripts/check_version_sync.py"


def _check_the_version_gate(text: str) -> None:
    """The version files gate runs once in checks, for a tag and a dry run, before the lint."""
    build_job = _jobs(text)["checks"]
    # One step of that name, which a comment cannot hide.
    assert build_job.count(f"- name: {VERSION_GATE}\n") == 1
    assert len(re.findall(rf"^      - name: {VERSION_GATE}\n", build_job, re.MULTILINE)) == 1
    build = _steps(build_job)
    step = build[VERSION_GATE]
    # The command is on a line that is not a comment.
    assert re.search(rf"^        run: {re.escape(VERSION_CHECK)}$", step, re.MULTILINE)
    # Nothing skips the step or lets it fail without stopping the job.
    assert not re.search(r"^        if:", step, re.MULTILINE)
    assert "continue-on-error" not in step
    names = list(build)
    assert names.index(VERSION_GATE) < names.index("Lint")


def test_the_release_checks_the_version_files_before_the_build():
    _check_the_version_gate(RELEASE.read_text(encoding="utf-8"))


def _remove_step(text: str) -> str:
    start = text.index(f"      - name: {VERSION_GATE}\n")
    end = text.index("      - name: ", start + 1)
    return text[:start] + text[end:]


def _comment_out_step(text: str) -> str:
    start = text.index(f"      - name: {VERSION_GATE}\n")
    end = text.index("\n\n", start)
    step = "\n".join("      # " + line.lstrip() for line in text[start:end].splitlines())
    return text[:start] + step + text[end:]


def _skip_step(text: str) -> str:
    line = f"      - name: {VERSION_GATE}\n"
    return text.replace(line, line + "        if: false\n")


def _allow_failure(text: str) -> str:
    line = f"      - name: {VERSION_GATE}\n"
    return text.replace(line, line + "        continue-on-error: true\n")


def _move_after_build(text: str) -> str:
    start = text.index(f"      - name: {VERSION_GATE}\n")
    end = text.index("      - name: ", start + 1)
    step, rest = text[start:end], text[:start] + text[end:]
    after = rest.index("      - name: ", rest.index("      - name: Lint") + 1)
    return rest[:after] + step + rest[after:]


@pytest.mark.parametrize(
    "change",
    [_remove_step, _comment_out_step, _skip_step, _allow_failure, _move_after_build],
    ids=lambda f: f.__name__,
)
def test_the_version_gate_check_fails_without_the_gate(change):
    changed = change(RELEASE.read_text(encoding="utf-8"))
    with pytest.raises(AssertionError):
        _check_the_version_gate(changed)


def test_lint_checks_the_version_files_for_every_pull_request():
    lint = (ROOT / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    assert "  pull_request:\n" in lint
    step = _steps(_jobs(lint)["lint"])[VERSION_GATE]
    assert re.search(rf"^        run: {re.escape(VERSION_CHECK)}$", step, re.MULTILINE)
    assert "if:" not in step and "continue-on-error" not in step


def test_the_checks_after_the_upload_are_bounded_and_end_before_the_job_times_out():
    verify = _jobs(RELEASE.read_text(encoding="utf-8"))["verify"]
    [minutes] = re.findall(r"^    timeout-minutes: (\d+)$", verify, re.MULTILINE)
    steps = _steps(verify)
    release = steps["Check that the GitHub release holds the same files"]
    assert "for wait in 10 30 60 0; do" in release
    assert 'timeout 120 gh release download "$GITHUB_REF_NAME"' in release
    pypi = steps["Check the digests and the attestations on PyPI"]
    assert "for attempt in range(20):" in pypi and "time.sleep(30)" in pypi
    assert "if set(files) >= set(built):" in pypi and "if files != built:" in pypi
    assert pypi.count("timeout=30") == 2 and "for wait in (5, 15, 30, None):" in pypi
    files = 2
    download = 4 * 120 + 10 + 30 + 60
    listing = 20 * (30 + 30)
    attestations = files * (4 * 30 + 5 + 15 + 30)
    assert int(minutes) * 60 > download + listing + attestations


def test_the_docs_say_how_to_recover_after_the_upload():
    text = (ROOT / "docs" / "development.md").read_text(encoding="utf-8")
    recovery = text.split("### When a job fails after the upload", 1)[1].split("\n## ", 1)[0]
    assert '"Re-run failed jobs"' in recovery and 'Do not choose "Re-run all jobs"' in recovery
    assert "PyPI refuses a file that it already holds" in recovery
    assert "has not yet been used in a real release of this repository" in recovery


def test_the_build_job_installs_no_development_package_and_builds_last():
    """The job that makes the files that PyPI gets installs only the build backend."""
    jobs = _jobs(RELEASE.read_text(encoding="utf-8"))
    build = jobs["build"]
    for word in (
        "--dev",
        "--all-extras",
        "--extra",
        "--group",
        "--all-groups",
        "--with",
        "uvx",
        "uv run",
        "uv pip",
        "uv tool run",
        "pip install",
    ):
        assert word not in build, word
    # The build job has exactly these steps, and runs only these uv commands.
    assert list(_steps(build)) == [
        "Install uv",
        "Set up Python",
        "Install the build backend",
        "Write the release notes",
        "Build the wheel and the source package",
        "Write SHA256SUMS",
        "Keep the checked files",
    ]
    commands = [
        line.strip().removeprefix("run: ")
        for line in build.splitlines()
        if re.match(r"(run: )?uv\s", line.strip())
    ]
    assert commands == [
        "uv python install 3.14",
        "uv sync --locked --only-group build --no-install-project",
        "uv build --no-build-isolation --out-dir dist/packages",
    ]
    text = RELEASE.read_text(encoding="utf-8")
    assert "uvx" not in text
    assert len(re.findall(r"^          version: \d+\.\d+\.\d+$", text, re.MULTILINE)) == 3
    assert "uv sync --locked --only-group build --no-install-project" in build
    assert "uv build --no-build-isolation --out-dir dist/packages" in build
    assert "enable-cache: false" in build and "enable-cache: true" not in build
    assert re.search(r"^          version: \d+\.\d+\.\d+$", build, re.MULTILINE)
    # Nothing runs after the build but the hashes and the upload.
    after = list(_steps(build))
    after = after[after.index("Build the wheel and the source package") + 1 :]
    assert after == ["Write SHA256SUMS", "Keep the checked files"]
    # The checks that install packages from PyPI run in a later job, on the checked files.
    check_dist = _steps(jobs["check-dist"])
    assert "sha256sum -c" in check_dist["Check the SHA-256 sums"]
    assert "Install the wheel and run ahd" in check_dist
    assert "Install the wheel and run ahd" not in _steps(build)


def test_the_upload_jobs_check_the_hash_of_the_sums_file_from_the_build_job():
    """A later job cannot replace both the files and SHA256SUMS in the artifact."""
    jobs = _jobs(RELEASE.read_text(encoding="utf-8"))
    assert re.search(
        r"^    outputs:\n      sums_sha256: \$\{\{ steps\.sums\.outputs\.sums_sha256 \}\}$",
        jobs["build"],
        re.MULTILINE,
    )
    sums = _steps(jobs["build"])["Write SHA256SUMS"]
    assert "id: sums" in sums and 'digest="$(sha256sum dist/SHA256SUMS' in sums
    assert 'echo "sums_sha256=$digest" >> "$GITHUB_OUTPUT"' in sums
    for name in ("publish", "github-release"):
        job = _steps(jobs[name])
        assert re.search(r"^    needs: \[build, .+\]$", jobs[name], re.MULTILINE), name
        step = job["Check the SHA-256 sums"]
        assert "SUMS_SHA256: ${{ needs.build.outputs.sums_sha256 }}" in step, name
        assert '"$(sha256sum dist/SHA256SUMS | cut -d \' \' -f 1)" != "$SUMS_SHA256"' in step


def test_the_upload_jobs_need_build_and_check_every_file_against_the_sums():
    jobs = _jobs(RELEASE.read_text(encoding="utf-8"))
    for name in ("publish", "github-release"):
        assert re.search(r"^    needs: \[(build, .+|.+, build)\]$", jobs[name], re.MULTILINE), name
        step = _steps(jobs[name])["Check the SHA-256 sums"]
        # An empty hash fails, and a file that SHA256SUMS does not list fails.
        assert '[ -z "$SUMS_SHA256" ]' in step, name
        assert "find dist/packages -mindepth 1 -printf '%P\\n' | LC_ALL=C sort" in step
        assert 'if [ "$actual" != "$expected" ]; then' in step
        assert step.index('!= "$SUMS_SHA256" ]') < step.index("sha256sum -c")
        # Each failing check prints an error and ends the step.
        assert "set -euo pipefail\n" in step, name
        for condition in (
            'if [ -z "$SUMS_SHA256" ]; then',
            'if [ "$(sha256sum dist/SHA256SUMS | cut -d \' \' -f 1)" != "$SUMS_SHA256" ]; then',
            'if [ "$actual" != "$expected" ]; then',
        ):
            assert _fails(step, condition), (name, condition)
    notes = _steps(jobs["github-release"])["Check the SHA-256 sums"]
    assert "notes_sha256: ${{ steps.sums.outputs.notes_sha256 }}" in jobs["build"]
    assert "NOTES_SHA256: ${{ needs.build.outputs.notes_sha256 }}" in notes
    assert '[ -z "$NOTES_SHA256" ]' in notes and "sha256sum dist/NOTES.md" in notes
    assert _fails(
        notes,
        'if [ -z "$NOTES_SHA256" ] || '
        '[ "$(sha256sum dist/NOTES.md | cut -d \' \' -f 1)" != "$NOTES_SHA256" ]; then',
    )


def test_the_jobs_that_run_development_packages_can_only_read_the_contents():
    jobs = _jobs(RELEASE.read_text(encoding="utf-8"))
    for name in ("checks", "check-dist", "build"):
        assert re.search(r"^    permissions:\n      contents: read\n", jobs[name], re.MULTILINE), (
            name
        )
        assert not re.search(r"^      [a-z-]+: write", jobs[name], re.MULTILINE)
