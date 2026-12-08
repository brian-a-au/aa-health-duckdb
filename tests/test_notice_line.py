"""The line "Notice [code]: message" on stderr for each notice of the credential lookup.

The section "Lines on stderr" of the Adobe credentials standard, version 1, gives this form, so
that a tool that runs ahd and hides its stderr can find the line and show it. The code is a
notice code of codes-v1.json. The line holds no character of the secret and no terminal control
character, and the tool prints it once per run. Warnings keep their form, because the standard
gives none for them.

From 0.2.0 ahd follows the Level 3 rules of the standard, so its own lookup gives no notice.
The tests here give the commands a lookup with a notice, so that the form stays checked for a
notice that a later rule adds. Every credential here is made up.
"""

import json
import os
import re
from pathlib import Path

import pytest
from fakes import FakeClient

from ahd import cli
from ahd.cli import main
from ahd.config import Credentials, Lookup, Message, notice_line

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
not_windows = pytest.mark.skipif(os.name == "nt", reason="Not on Windows")
TEXT = "The variables ORG_ID, CLIENT_ID, SECRET and SCOPES are set."


def _file(path: Path, values: dict) -> Path:
    path.write_text(json.dumps(values), encoding="utf-8")
    path.chmod(0o600)
    return path


def _set(monkeypatch, values: dict, prefix: str = "") -> None:
    for key, value in values.items():
        monkeypatch.setenv(f"{prefix}{key.upper()}", value)


def _client(creds):
    return FakeClient(gets={"/reportsuites/collections/suites": {"content": [{"rsid": "one"}]}})


def _with_notices(monkeypatch, *notices: Message, warnings: tuple[Message, ...] = ()) -> None:
    """Make every command find credential A with these notices and warnings."""
    look = Lookup(
        credentials=Credentials(**A, source="config.json"),
        notices=list(notices),
        warnings=list(warnings),
    )
    monkeypatch.setattr(cli, "find", lambda config, profile=None: look)


def _one_line(err: str, code: str) -> str:
    """The one notice line of a run: its form, its code, and no secret or control character."""
    [line] = [line for line in err.splitlines() if line.startswith("Notice")]
    match = LINE.fullmatch(line)
    assert match, line
    assert match.group(1) == code
    assert code in CODES["notices"]
    assert A["secret"] not in err
    assert not UNSAFE.search(line)
    return match.group(2)


@pytest.mark.parametrize("command", [["suites"], ["check"], ["check", "--format", "json"]])
def test_a_notice_is_one_line_in_the_form_of_the_standard(command, monkeypatch, capsys):
    _with_notices(monkeypatch, Message("plain_variables_not_used", TEXT))
    assert main(command, client_factory=_client) == 0
    out, err = capsys.readouterr()
    assert _one_line(err, "plain_variables_not_used") == TEXT
    # The line is the only line on stderr, and nothing of it reaches stdout.
    assert err == f"Notice [plain_variables_not_used]: {TEXT}\n"
    assert "Notice" not in out


def test_the_notice_line_does_not_wrap_in_a_narrow_terminal(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "20")
    _with_notices(monkeypatch, Message("plain_variables_not_used", TEXT))
    assert main(["suites"], client_factory=_client) == 0
    err = capsys.readouterr().err
    assert len(_one_line(err, "plain_variables_not_used")) > 20
    assert err.count("\n") == 1


def test_the_notice_line_has_no_control_character():
    line = notice_line(Message("mixed_sources", "From bad\x1b[31mname\u202e.json."))
    assert line == "Notice [mixed_sources]: From bad?[31mname?.json."


def test_each_notice_has_its_own_line_and_warnings_keep_their_form(monkeypatch, capsys):
    """The standard gives no form for a warning, so a warning keeps "Warning (code): message"."""
    _with_notices(
        monkeypatch,
        Message("mixed_sources", "One."),
        Message("plain_variables_not_used", TEXT),
        warnings=(Message("file_readable_by_others", "Others can read it."),),
    )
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
    _with_notices(monkeypatch, Message("plain_variables_not_used", TEXT))
    assert main(["config"]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert f"Notice (plain_variables_not_used): {TEXT}" in out


@pytest.mark.parametrize(
    "setup",
    [
        "plain variables and config.json",
        "AHD_ variables and config.json",
        "some AHD_ variables and --config",
        ".env and config.json",
        "both forms with the same values",
        "AA_PROFILE and --config",
    ],
)
def test_the_lookup_gives_no_notice(setup, monkeypatch, capsys, tmp_path):
    """Each of these gave a notice before 0.2.0. The lookup now follows the order of the
    standard, so none of them gives one."""
    _file(Path("config.json"), A)
    options = []
    if setup.startswith("plain"):
        _set(monkeypatch, B)
    elif setup.startswith("AHD_"):
        _set(monkeypatch, B, "AHD_")
    elif setup.startswith("some AHD_"):
        _set(monkeypatch, {"org_id": B["org_id"]}, "AHD_")
        options = ["--config", "config.json"]
    elif setup.startswith(".env"):
        Path(".env").write_text(
            "".join(f"{k.upper()}={v}\n" for k, v in B.items()), encoding="utf-8"
        )
    elif setup.startswith("both forms"):
        _set(monkeypatch, B)
        _set(monkeypatch, B, "AHD_")
    else:
        monkeypatch.setenv("AA_PROFILE", "prod")
        options = ["--config", "config.json"]
    assert main(["suites", *options], client_factory=_client) == 0
    assert "Notice" not in capsys.readouterr().err
    assert main(["config", "--format", "json", *options]) == 0
    assert json.loads(capsys.readouterr().out)["notices"] == []
