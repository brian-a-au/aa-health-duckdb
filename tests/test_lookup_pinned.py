"""The credential that each combination of sources gives, from release 0.2.0.

From 0.2.0 ahd follows the Level 3 rules of the Adobe credentials standard, version 1. The
first source that holds any credential value gives the whole credential, in this order:
--profile or --config, the AA_PROFILE variable, the environment variables, the .env file in
the working folder, and the config.json file in the working folder. A source that holds only
some of the four values stops the command. Each test runs a whole command and reads the
credential that reaches the sign-in. A change that changes any of these results changes which
credential the tool uses, and needs a minor release.
"""

import json
import os
from pathlib import Path

import pytest
from fakes import FakeClient

from ahd.cli import main
from ahd.config import profile_dir

A = {
    "org_id": "A1B2C3D4E5F6A7B8C9D0E1F2@AdobeOrg",
    "client_id": "aaaa1111bbbb2222cccc3333dddd4444",
    "secret": "fake-secret-A-not-a-credential-0001",
    "scopes": "openid,AdobeID,additional_info.projectedProductContext",
}
B = {
    "org_id": "B9B8B7B6B5B4B3B2B1B0BABB@AdobeOrg",
    "client_id": "bbbb5555cccc6666dddd7777eeee8888",
    "secret": "fake-secret-B-not-a-credential-0002",
    "scopes": "openid,AdobeID,read_organizations",
}
# A third credential for the plain variables and the .env file, so that a result that came
# from one of them shows.
C = {
    "org_id": "C0C0C0C0C0C0C0C0C0C0C0C0@AdobeOrg",
    "client_id": "cccc9999dddd0000eeee1111ffff2222",
    "secret": "fake-secret-C-not-a-credential-0003",
    "scopes": "openid,AdobeID",
}
FIELDS = ("org_id", "client_id", "secret", "scopes")
# The sources below the environment variables, which a test can add to show that they do not
# change the result.
BELOW = ("nothing", ".env", "config.json", ".env and config.json")


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("ORG_ID", "CLIENT_ID", "SECRET", "SCOPES"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _file(path: Path, values: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values), encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)
    return path


def _profile(name: str, values: dict) -> None:
    _file(profile_dir(name) / "config.json", values)


def _variables(monkeypatch, values: dict, prefix: str = "AHD_", *leave_out: str) -> None:
    for key, value in values.items():
        if key not in leave_out:
            monkeypatch.setenv(f"{prefix}{key.upper()}", value)


def _dotenv(folder: Path, values: dict) -> None:
    lines = [f"{key.upper()}={value}" for key, value in values.items()]
    # A .env file must not choose the profile or the anomaly method.
    lines += ["AA_PROFILE=fromdotenv", "AHD_ANOMALY_METHOD=no-such-method"]
    (folder / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _below(folder: Path, which: str, values: dict) -> None:
    """Add the sources below the environment variables that which names."""
    if ".env" in which:
        _dotenv(folder, values)
    if "config.json" in which:
        _file(folder / "config.json", values)


def _run(capsys, *options: str):
    """Run ahd suites. Gives the exit code, the credential that reached the sign-in as
    (values, source), or None when the command stopped before it, and the error text."""
    seen = []

    def factory(creds, company_id=None):
        seen.append(creds)
        return FakeClient(
            gets={"/reportsuites/collections/suites": {"content": [{"rsid": "r", "name": "R"}]}}
        )

    try:
        code = main(["suites", *options], client_factory=factory)
    except SystemExit as stop:
        code = stop.code
    out, err = capsys.readouterr()
    if not seen:
        return code, None, err
    [creds] = seen
    assert f"Signed in using {creds.source}\n" in out
    return code, ({k: getattr(creds, k) for k in FIELDS}, creds.source), err


def test_the_profile_option_wins_over_everything(folder, monkeypatch, capsys):
    _profile("prod", A)
    _profile("other", B)
    monkeypatch.setenv("AA_PROFILE", "other")
    _variables(monkeypatch, B)
    _variables(monkeypatch, B, "")
    _below(folder, ".env and config.json", B)
    assert _run(capsys, "--profile", "prod")[:2] == (0, (A, "profile prod"))


@pytest.mark.parametrize("which", BELOW)
def test_the_profile_variable_wins_over_the_variables_and_the_files(
    folder, monkeypatch, capsys, which
):
    _profile("prod", A)
    monkeypatch.setenv("AA_PROFILE", "prod")
    _variables(monkeypatch, B)
    _below(folder, which, C)
    assert _run(capsys)[:2] == (0, (A, "profile prod"))


def test_a_profile_alone_is_used(monkeypatch, capsys):
    _profile("prod", A)
    assert _run(capsys, "--profile", "prod")[:2] == (0, (A, "profile prod"))
    monkeypatch.setenv("AA_PROFILE", "prod")
    assert _run(capsys)[:2] == (0, (A, "profile prod"))


def test_a_profile_that_does_not_exist_stops_the_command(folder, monkeypatch, capsys):
    _variables(monkeypatch, B)
    _file(folder / "config.json", B)
    code, found, err = _run(capsys, "--profile", "missing")
    assert (code, found) == (1, None) and "Profile 'missing' was not found" in err


def test_a_profile_without_a_key_stops_the_command(monkeypatch, capsys):
    _profile("prod", {k: v for k, v in A.items() if k != "scopes"})
    _variables(monkeypatch, B)
    code, found, err = _run(capsys, "--profile", "prod")
    assert (code, found) == (1, None)
    assert err == "Error [partial_source]: Missing credential keys in profile prod: scopes\n"


def test_a_profile_option_and_a_config_option_stop_the_command(folder, capsys):
    _profile("prod", A)
    path = _file(folder / "given.json", B)
    code, found, err = _run(capsys, "--profile", "prod", "--config", str(path))
    assert (code, found) == (2, None) and "Use a profile or --config, not both" in err


def test_a_config_option_wins_over_everything_but_a_profile_option(folder, monkeypatch, capsys):
    _profile("prod", B)
    monkeypatch.setenv("AA_PROFILE", "prod")
    _variables(monkeypatch, B)
    _variables(monkeypatch, B, "")
    _below(folder, ".env and config.json", B)
    path = _file(folder / "given.json", A)
    assert _run(capsys, "--config", str(path))[:2] == (0, (A, "given.json"))


def test_a_config_option_without_a_key_stops_the_command(folder, monkeypatch, capsys):
    """The variables do not fill in a key that the file lacks."""
    _variables(monkeypatch, A)
    path = _file(folder / "given.json", {k: v for k, v in A.items() if k != "secret"})
    code, found, err = _run(capsys, "--config", str(path))
    assert (code, found) == (1, None)
    assert err == "Error [partial_source]: Missing credential keys in given.json: secret\n"


@pytest.mark.parametrize("prefix", ["AHD_", ""], ids=["AHD_ names", "plain names"])
@pytest.mark.parametrize("which", BELOW)
def test_the_variables_win_over_the_files(folder, monkeypatch, capsys, prefix, which):
    _variables(monkeypatch, A, prefix)
    _below(folder, which, B)
    assert _run(capsys)[:2] == (0, (A, "environment variables"))


def test_each_name_can_come_from_either_form(monkeypatch, capsys):
    _variables(monkeypatch, A, "AHD_", "secret", "scopes")
    _variables(monkeypatch, A, "", "org_id")
    assert _run(capsys)[:2] == (0, (A, "environment variables"))


def test_the_two_forms_with_different_values_stop_the_command(monkeypatch, capsys):
    _variables(monkeypatch, A)
    _variables(monkeypatch, {**A, "secret": B["secret"]}, "")
    code, found, err = _run(capsys)
    assert (code, found) == (1, None)
    assert err.startswith("Error [variable_forms_differ]: AHD_SECRET and SECRET are both set")
    assert A["secret"] not in err and B["secret"] not in err


@pytest.mark.parametrize("prefix", ["AHD_", ""], ids=["AHD_ names", "plain names"])
@pytest.mark.parametrize("which", BELOW)
def test_some_variables_stop_the_command(folder, monkeypatch, capsys, prefix, which):
    """The files below do not fill in the keys that the variables lack."""
    _variables(monkeypatch, A, prefix, "secret", "scopes")
    _below(folder, which, B)
    code, found, err = _run(capsys)
    assert (code, found) == (1, None)
    assert err == (
        "Error [partial_source]: Missing credential keys in environment variables: SECRET (or "
        "AHD_SECRET), SCOPES (or AHD_SCOPES)\n"
    )


@pytest.mark.parametrize("which", [".env", ".env and config.json"])
def test_the_dotenv_file_wins_over_the_config_file(folder, capsys, which):
    _dotenv(folder, A)
    if "config.json" in which:
        _file(folder / "config.json", B)
    assert _run(capsys)[:2] == (0, (A, "the .env file"))


def test_a_dotenv_file_without_a_key_stops_the_command(folder, capsys):
    _dotenv(folder, {k: v for k, v in A.items() if k != "org_id"})
    _file(folder / "config.json", B)
    code, found, err = _run(capsys)
    assert (code, found) == (1, None)
    assert err == "Error [partial_source]: Missing credential keys in the .env file: ORG_ID\n"


def test_the_config_file_alone_is_used(folder, capsys):
    _file(folder / "config.json", A)
    assert _run(capsys)[:2] == (0, (A, "config.json"))


def test_a_config_file_without_a_key_stops_the_command(folder, capsys):
    _file(folder / "config.json", {k: v for k, v in A.items() if k != "secret"})
    code, found, err = _run(capsys)
    assert (code, found) == (1, None)
    assert err == "Error [partial_source]: Missing credential keys in config.json: secret\n"


def test_a_config_file_that_is_not_json_stops_the_command(folder, capsys):
    (folder / "config.json").write_text("{", encoding="utf-8")
    code, found, err = _run(capsys)
    assert (code, found) == (1, None) and "is not valid UTF-8 JSON" in err


def test_a_config_file_that_is_not_json_is_not_read_when_a_source_above_it_is_used(
    folder, monkeypatch, capsys
):
    (folder / "config.json").write_text("{", encoding="utf-8")
    _variables(monkeypatch, A)
    assert _run(capsys)[:2] == (0, (A, "environment variables"))


def test_no_source_at_all_stops_the_command(capsys):
    code, found, err = _run(capsys)
    assert (code, found) == (1, None) and err.startswith(
        "Error [no_credential]: No credential was found."
    )
