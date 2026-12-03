"""The line "Notice [code]: message" on stderr for each notice of the credential lookup.

The section "Lines on stderr" of the Adobe credentials standard, version 1, gives this form, so
that a tool that runs ahd and hides its stderr can find the line and show it. The code is a
notice code of codes-v1.json. The line holds no character of the secret and no terminal control
character, and the tool prints it once per run. Warnings keep their form, because the standard
gives none for them. Every credential here is made up.
"""

import json
import os
import re
from pathlib import Path

import pytest
from fakes import FakeClient

from ahd.cli import main

CODES = json.loads(
    (Path(__file__).parent / "standard_cases" / "codes-v1.json").read_text(encoding="utf-8")
)
A = {
    "org_id": "A1B2C3D4E5F6A7B8C9D0E1F2@AdobeOrg",
    "client_id": "aaaa1111bbbb2222cccc3333dddd4444",
    "secret": "fake-secret-A-not-a-credential-0001",
    "scopes": "openid,AdobeID,additional_info.projectedProductContext",
}
B = {
    "org_id": "B1B2C3D4E5F6A7B8C9D0E1F2@AdobeOrg",
    "client_id": "bbbb1111bbbb2222cccc3333dddd5555",
    "secret": "fake-secret-B-not-a-credential-0002",
    "scopes": "openid,AdobeID",
}
LINE = re.compile(r"Notice \[([a-z_]+)\]: (\S.*)")
# A control character or a mark that changes the direction of text.
UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]")
# Windows has no file modes, so no warning for a file that others can read, and it refuses a
# file name with a control character.
not_windows = pytest.mark.skipif(os.name == "nt", reason="Not on Windows")
PLAIN = (
    "The variables ORG_ID, CLIENT_ID, SECRET and SCOPES are set. This release does not read "
    "them and uses config.json."
)


def _file(path: Path, values: dict) -> Path:
    path.write_text(json.dumps(values), encoding="utf-8")
    path.chmod(0o600)
    return path


def _set(monkeypatch, values: dict, prefix: str = "") -> None:
    for key, value in values.items():
        monkeypatch.setenv(f"{prefix}{key.upper()}", value)


def _client(creds):
    return FakeClient(gets={"/reportsuites/collections/suites": {"content": [{"rsid": "one"}]}})


def _notice_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("Notice")]


def _one_line(err: str, code: str) -> str:
    """The one notice line of a run: its form, its code, and no secret or control character."""
    [line] = _notice_lines(err)
    match = LINE.fullmatch(line)
    assert match, line
    assert match.group(1) == code
    assert code in CODES["notices"]
    for values in (A, B):
        assert values["secret"] not in err
        assert values["secret"][:4] + values["secret"][-4:] not in err.replace("\n", "")
    assert not UNSAFE.search(line)
    return match.group(2)


@pytest.mark.parametrize("command", [["suites"], ["check"], ["check", "--format", "json"]])
def test_a_notice_is_one_line_in_the_form_of_the_standard(command, monkeypatch, capsys):
    _file(Path("config.json"), A)
    _set(monkeypatch, B)
    assert main(command, client_factory=_client) == 0
    out, err = capsys.readouterr()
    message = _one_line(err, "plain_variables_not_used")
    assert message.startswith(PLAIN)
    # The line is the only line on stderr, and nothing of it reaches stdout.
    assert err == f"Notice [plain_variables_not_used]: {message}\n"
    assert "Notice" not in out


def test_the_notice_line_does_not_wrap_in_a_narrow_terminal(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "20")
    _file(Path("config.json"), A)
    _set(monkeypatch, B)
    assert main(["suites"], client_factory=_client) == 0
    err = capsys.readouterr().err
    message = _one_line(err, "plain_variables_not_used")
    assert len(message) > 20
    assert err.count("\n") == 1


@not_windows
def test_the_notice_line_has_no_control_character_from_a_path(monkeypatch, capsys):
    name = "bad\x1b[31mname\u202e.json"
    _file(Path(name), A)
    _set(monkeypatch, {"org_id": B["org_id"]}, "AHD_")
    assert main(["suites", "--config", name], client_factory=_client) == 0
    message = _one_line(capsys.readouterr().err, "mixed_sources")
    assert "bad?[31mname?.json" in message


@not_windows
def test_each_notice_has_its_own_line_and_warnings_keep_their_form(monkeypatch, capsys):
    """The standard gives no form for a warning, so a warning keeps "Warning (code): message"."""
    _file(Path("config.json"), A).chmod(0o644)
    _set(monkeypatch, B)
    _set(monkeypatch, {"org_id": B["org_id"]}, "AHD_")
    assert main(["suites"], client_factory=_client) == 0
    lines = capsys.readouterr().err.splitlines()
    assert [line.split(":")[0] for line in lines] == [
        "Warning (file_readable_by_others)",
        "Notice [mixed_sources]",
        "Notice [plain_variables_not_used]",
    ]
    assert all(LINE.fullmatch(line) for line in lines[1:])


def test_config_keeps_its_notices_on_stdout_in_their_form(monkeypatch, capsys):
    """ahd config reports its notices on stdout, as before, and prints none on stderr."""
    _file(Path("config.json"), A)
    _set(monkeypatch, B)
    assert main(["config"]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert f"Notice (plain_variables_not_used): {PLAIN}" in out
