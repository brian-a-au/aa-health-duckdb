"""The line "Error [code]: message" on stderr when the credential lookup stops.

The section "Lines on stderr" of the Adobe credentials standard, version 1, gives this form, so
that a tool that runs ahd and hides its stderr can find the line and show it. The code is an
error code of codes-v1.json. The line holds no character of the secret and no terminal control
character, and the tool prints it once per run. Every credential here is made up.
"""

import json
import re
from pathlib import Path

import pytest
from fakes import FakeClient

from ahd.cli import main
from ahd.config import ERRORS, ConfigError, profile_dir

CODES = json.loads(
    (Path(__file__).parent / "standard_cases" / "codes-v1.json").read_text(encoding="utf-8")
)
A = {
    "org_id": "A1B2C3D4E5F6A7B8C9D0E1F2@AdobeOrg",
    "client_id": "aaaa1111bbbb2222cccc3333dddd4444",
    "secret": "fake-secret-A-not-a-credential-0001",
    "scopes": "openid,AdobeID,additional_info.projectedProductContext",
}
LINE = re.compile(r"Error \[([a-z_]+)\]: (\S.*)")
# A control character or a mark that changes the direction of text.
UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _file(path: Path, values: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values), encoding="utf-8")
    path.chmod(0o600)
    return path


def _no_client(creds):
    raise AssertionError("The lookup should have stopped before the sign-in.")


def _error_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("Error")]


def _one_line(err: str, code: str) -> str:
    """The one error line of a run: its form, its code, and no secret or control character."""
    [line] = _error_lines(err)
    match = LINE.fullmatch(line)
    assert match, line
    assert match.group(1) == code
    assert code in CODES["errors"]
    assert A["secret"] not in err
    assert not UNSAFE.search(line)
    return match.group(2)


def _no_credential(monkeypatch):
    return ["suites"]


def _partial_file(monkeypatch):
    _file(Path("config.json"), {k: v for k, v in A.items() if k != "scopes"})
    return ["suites"]


def _partial_profile(monkeypatch):
    _file(profile_dir("prod") / "config.json", {k: v for k, v in A.items() if k != "org_id"})
    return ["suites", "--profile", "prod"]


def _partial_variables(monkeypatch):
    monkeypatch.setenv("AHD_SECRET", A["secret"])
    return ["suites"]


def _missing_profile(monkeypatch):
    return ["suites", "--profile", "missing"]


def _missing_profile_folder(monkeypatch):
    # ahd run looks for the database in the profile folder before the credential.
    return ["run", "--profile", "missing", "--rsid", "one"]


def _missing_config(monkeypatch):
    return ["suites", "--config", "nothere.json"]


def _broken_config(monkeypatch):
    Path("config.json").write_text("{not json", encoding="utf-8")
    return ["suites"]


def _bad_profile_name(monkeypatch):
    return ["suites", "--profile", "../other"]


def _bad_profile_name_for_run(monkeypatch):
    return ["run", "--profile", "../other", "--rsid", "one"]


def _partial_plain_variables(monkeypatch):
    _file(Path("config.json"), A)
    monkeypatch.setenv("ORG_ID", A["org_id"])
    return ["suites"]


def _partial_dotenv(monkeypatch):
    _file(Path("config.json"), A)
    Path(".env").write_text(f"ORG_ID={A['org_id']}\n", encoding="utf-8")
    return ["suites"]


def _variable_forms_differ(monkeypatch):
    for key, value in A.items():
        monkeypatch.setenv(f"AHD_{key.upper()}", value)
        monkeypatch.setenv(key.upper(), value)
    monkeypatch.setenv("CLIENT_ID", "another-client-id")
    return ["suites"]


CASES = {
    "no credential": (_no_credential, "no_credential"),
    "partial config file": (_partial_file, "partial_source"),
    "partial profile": (_partial_profile, "partial_source"),
    "partial AHD_ variables": (_partial_variables, "partial_source"),
    "missing profile": (_missing_profile, "profile_not_found"),
    "missing profile folder": (_missing_profile_folder, "profile_not_found"),
    "missing config file": (_missing_config, "file_unreadable"),
    "config file that is not JSON": (_broken_config, "file_unreadable"),
    "invalid profile name": (_bad_profile_name, "invalid_profile_name"),
    "invalid profile name for run": (_bad_profile_name_for_run, "invalid_profile_name"),
    "partial plain variables beside a config file": (_partial_plain_variables, "partial_source"),
    "partial .env beside a config file": (_partial_dotenv, "partial_source"),
    "AHD_ and plain names that differ": (_variable_forms_differ, "variable_forms_differ"),
}
# ahd config takes no --rsid and opens no database.
CONFIG_CASES = [
    case
    for case in CASES
    if CASES[case][0] not in (_missing_profile_folder, _bad_profile_name_for_run)
]


@pytest.mark.parametrize("case", CASES)
def test_a_lookup_that_stops_prints_one_error_line(case, monkeypatch, capsys):
    setup, code = CASES[case]
    argv = setup(monkeypatch)
    assert main(argv, client_factory=_no_client) == 1
    _out, err = capsys.readouterr()
    message = _one_line(err, code)
    # The line is the only line on stderr, and the message is the one the tool gave before.
    assert err == f"Error [{code}]: {message}\n"


@pytest.mark.parametrize("case", CONFIG_CASES)
@pytest.mark.parametrize("form", [[], ["--format", "json"]])
def test_config_prints_the_error_line_on_stderr(case, form, monkeypatch, capsys):
    """ahd config reports the problem on stdout, as before, and also prints the error line on
    stderr, so that a program that reads only stderr sees it."""
    setup, code = CASES[case]
    argv = setup(monkeypatch)
    assert main(["config", *argv[1:], *form]) == 1
    out, err = capsys.readouterr()
    message = _one_line(err, code)
    if form:
        [problem] = json.loads(out)["problems"]
        assert (problem["code"], problem["message"]) == (code, message)
    else:
        assert f"Problem ({code}): {message}" in out


def test_check_as_json_prints_the_error_line_and_no_json(capsys):
    assert main(["check", "--format", "json"], client_factory=_no_client) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert _one_line(err, "no_credential").startswith("No credential was found.")


def test_profile_and_config_options_print_the_error_line_before_the_usage(capsys):
    _file(profile_dir("prod") / "config.json", A)
    _file(Path("other.json"), A)
    with pytest.raises(SystemExit) as stop:
        main(["suites", "--profile", "prod", "--config", "other.json"])
    assert stop.value.code == 2
    err = capsys.readouterr().err
    message = _one_line(err, "profile_and_config_both_given")
    assert err.startswith(f"Error [profile_and_config_both_given]: {message}\n")
    assert "usage: ahd suites" in err


def test_the_error_line_has_no_control_character_from_a_path(capsys):
    name = "bad\x1b[31mname\u202e.json"
    assert main(["suites", "--config", name], client_factory=_no_client) == 1
    message = _one_line(capsys.readouterr().err, "file_unreadable")
    assert "bad?[31mname?.json" in message


def test_the_error_line_holds_no_part_of_the_secret(capsys):
    _file(Path("config.json"), {k: v for k, v in A.items() if k in ("secret", "client_id")})
    assert main(["suites"], client_factory=_no_client) == 1
    err = capsys.readouterr().err
    _one_line(err, "partial_source")
    for part in (A["secret"][:4], A["secret"][-4:], A["client_id"]):
        assert part not in err


def test_a_credential_that_works_prints_no_error_line(capsys):
    _file(Path("config.json"), A)
    client = FakeClient(gets={"/reportsuites/collections/suites": {"content": [{"rsid": "one"}]}})
    assert main(["suites"], client_factory=lambda creds: client) == 0
    assert _error_lines(capsys.readouterr().err) == []


def test_another_error_keeps_its_plain_form(monkeypatch, capsys):
    """An error that does not stop the credential lookup has no code of the standard."""
    from ahd import cli

    def command(args, client_factory):
        raise ConfigError("There is no stored run 7.")

    monkeypatch.setattr(cli, "_command", command)
    assert main(["runs", "--db", "unused.duckdb"]) == 1
    assert capsys.readouterr().err == "Error: There is no stored run 7.\n"


def test_the_codes_are_the_error_codes_of_the_standard():
    assert sorted(ERRORS) == sorted(CODES["errors"])
