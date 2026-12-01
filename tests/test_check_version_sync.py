"""scripts/check_version_sync.py, with version files in a temporary folder."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_version_sync.py"


@pytest.fixture(scope="module")
def sync():
    spec = importlib.util.spec_from_file_location("check_version_sync", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write(root: Path, version="1.2.3", known="1.2.3", lock="1.2.3") -> Path:
    """A folder with the three version files, each with the given version."""
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "aa-health-duckdb"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / "known-differences.json").write_text(
        json.dumps({"spec": "adobe-credentials/v1", "tool_version": known}), encoding="utf-8"
    )
    (root / "uv.lock").write_text(
        "version = 1\n\n"
        '[[package]]\nname = "duckdb"\nversion = "9.9.9"\n\n'
        f'[[package]]\nname = "aa-health-duckdb"\nversion = "{lock}"\n'
        'source = { editable = "." }\n',
        encoding="utf-8",
    )
    return root


def test_files_that_agree_pass(sync, tmp_path, capsys):
    write(tmp_path)
    assert sync.problems(tmp_path) == []
    assert sync.main(["--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "The version files agree" in out and "1.2.3" in out


def test_known_differences_with_another_version_fails(sync, tmp_path, capsys):
    write(tmp_path, known="1.2.2")
    assert sync.problems(tmp_path) == [
        "known-differences.json holds the version 1.2.2, but pyproject.toml holds 1.2.3"
    ]
    assert sync.main(["--root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "::error::known-differences.json holds the version 1.2.2" in out
    assert "The version files do not agree" in out


def test_a_lock_with_another_version_fails(sync, tmp_path):
    write(tmp_path, lock="1.2.2")
    assert sync.problems(tmp_path) == [
        "uv.lock holds the version 1.2.2, but pyproject.toml holds 1.2.3"
    ]


def test_every_file_that_differs_is_named(sync, tmp_path):
    write(tmp_path, version="2.0.0")
    assert sync.problems(tmp_path) == [
        "known-differences.json holds the version 1.2.3, but pyproject.toml holds 2.0.0",
        "uv.lock holds the version 1.2.3, but pyproject.toml holds 2.0.0",
    ]


@pytest.mark.parametrize("name", ["known-differences.json", "uv.lock"])
def test_a_missing_version_file_fails(sync, tmp_path, name):
    write(tmp_path)
    (tmp_path / name).unlink()
    assert sync.problems(tmp_path) == [f"{name}: the file is missing"]
    assert sync.main(["--root", str(tmp_path)]) == 1


def test_a_missing_pyproject_fails(sync, tmp_path):
    write(tmp_path)
    (tmp_path / "pyproject.toml").unlink()
    assert sync.problems(tmp_path) == ["pyproject.toml: the file is missing"]
    assert sync.main(["--root", str(tmp_path)]) == 1


def test_known_differences_without_tool_version_fails(sync, tmp_path):
    write(tmp_path)
    (tmp_path / "known-differences.json").write_text('{"spec": "x"}', encoding="utf-8")
    assert sync.problems(tmp_path) == ["known-differences.json: the file has no field tool_version"]


def test_a_lock_without_the_package_fails(sync, tmp_path):
    write(tmp_path)
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "duckdb"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    assert sync.problems(tmp_path) == [
        "uv.lock: the file has no version for the package aa-health-duckdb"
    ]


def test_a_pyproject_without_a_version_fails(sync, tmp_path):
    write(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    assert sync.problems(tmp_path) == ["pyproject.toml: the project table has no version"]


def test_a_pyproject_whose_project_is_not_a_table_fails(sync, tmp_path):
    write(tmp_path)
    (tmp_path / "pyproject.toml").write_text('project = "1.2.3"\n', encoding="utf-8")
    assert sync.problems(tmp_path) == ["pyproject.toml: the project table has no version"]
    assert sync.main(["--root", str(tmp_path)]) == 1


def test_a_lock_whose_package_is_not_a_list_fails(sync, tmp_path):
    write(tmp_path)
    (tmp_path / "uv.lock").write_text('version = 1\npackage = "1.2.3"\n', encoding="utf-8")
    assert sync.problems(tmp_path) == [
        "uv.lock: the file has no version for the package aa-health-duckdb"
    ]
    assert sync.main(["--root", str(tmp_path)]) == 1


@pytest.mark.parametrize(
    ("name", "text", "problem"),
    [
        ("known-differences.json", "{", "known-differences.json: the file is not valid JSON"),
        ("known-differences.json", "[]", "known-differences.json: the file has no field"),
        ("uv.lock", "[[package", "uv.lock: the file is not valid TOML"),
        ("known-differences.json", b"\xff", "known-differences.json: the file cannot be read"),
    ],
)
def test_a_file_that_cannot_be_read_fails(sync, tmp_path, name, text, problem):
    write(tmp_path)
    path = tmp_path / name
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    [found] = sync.problems(tmp_path)
    assert found.startswith(problem), found


def test_the_repository_files_agree():
    # The same command as the lint and release workflows, with only the standard library.
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "The version files agree" in done.stdout
