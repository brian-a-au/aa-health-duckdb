"""Check that every version file holds the version in pyproject.toml.

The release workflow runs it before the build, and the lint workflow runs it for every pull
request:

    uv run --locked python scripts/check_version_sync.py

The version in the project table of pyproject.toml is the version of the package. These files
repeat it and must always hold the same version:

- known-differences.json, in its field tool_version
- uv.lock, in the version of the package aa-health-duckdb

The script prints one line for each file that differs, is missing or lacks the field, and exits
with 1. It exits with 0 when every file agrees. It uses only the standard library. --root checks
another folder, e.g., a copy in a test.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = "aa-health-duckdb"


class VersionError(Exception):
    """A version file that is missing, cannot be read or lacks its version."""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise VersionError(f"{path.name}: the file is missing") from None
    except (OSError, UnicodeDecodeError) as e:
        raise VersionError(f"{path.name}: the file cannot be read ({type(e).__name__})") from None


def _toml(path: Path) -> dict:
    try:
        return tomllib.loads(_read(path))
    except tomllib.TOMLDecodeError as e:
        raise VersionError(f"{path.name}: the file is not valid TOML ({e})") from None


def package_version(root: Path) -> str:
    """The version in the project table of pyproject.toml."""
    project = _toml(root / "pyproject.toml").get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version:
        raise VersionError("pyproject.toml: the project table has no version")
    return version


def known_differences_version(root: Path) -> str:
    """The field tool_version of known-differences.json."""
    path = root / "known-differences.json"
    try:
        data = json.loads(_read(path))
    except json.JSONDecodeError as e:
        raise VersionError(f"{path.name}: the file is not valid JSON ({e})") from None
    version = data.get("tool_version") if isinstance(data, dict) else None
    if not isinstance(version, str) or not version:
        raise VersionError(f"{path.name}: the file has no field tool_version")
    return version


def lock_version(root: Path) -> str:
    """The version of this package in uv.lock."""
    packages = _toml(root / "uv.lock").get("package")
    if not isinstance(packages, list):
        packages = []
    versions = [p.get("version") for p in packages if isinstance(p, dict) and p.get("name") == NAME]
    if len(versions) != 1 or not isinstance(versions[0], str) or not versions[0]:
        raise VersionError(f"uv.lock: the file has no version for the package {NAME}")
    return versions[0]


# Each version file, with the function that reads its version.
FILES = {
    "known-differences.json": known_differences_version,
    "uv.lock": lock_version,
}


def problems(root: Path) -> list[str]:
    """One line for each version file that does not hold the version of pyproject.toml."""
    try:
        want = package_version(root)
    except VersionError as e:
        return [str(e)]
    found = []
    for name, read in FILES.items():
        try:
            got = read(root)
        except VersionError as e:
            found.append(str(e))
            continue
        if got != want:
            found.append(f"{name} holds the version {got}, but pyproject.toml holds {want}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the folder to check")
    args = parser.parse_args(argv)
    found = problems(args.root)
    if found:
        for line in found:
            print(f"::error::{line}")
        print("The version files do not agree. Put the version of pyproject.toml in each of them.")
        return 1
    names = ", ".join(FILES)
    print(f"The version files agree: pyproject.toml, {names} hold {package_version(args.root)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
