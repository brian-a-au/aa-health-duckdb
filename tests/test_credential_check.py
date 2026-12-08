"""ahd config, ahd check --format json, the plain variables, the .env file, the lookup order
of the Adobe credentials standard and the warning for a credential file that others can
read."""

import json
import logging
import os
from pathlib import Path

import pytest
import requests
from fakes import ApiError, FakeClient, fake_for

from ahd import config
from ahd.api.auth import (
    AFTER_TOKEN,
    NOT_FROM_ADOBE,
    WRONG_SECRET,
    SignInError,
    SignInUnavailable,
    failed_step,
)
from ahd.api.client import SIGN_IN_AGAIN, AdobeClient
from ahd.cli import ACCESS_FIX, main
from ahd.config import (
    NO_CREDENTIAL,
    Credentials,
    find,
    load_credentials,
    mask_client_id,
    others_can_read,
    profile_dir,
    read_dotenv,
)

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
FIELDS = ("org_id", "client_id", "secret", "scopes")
not_windows = pytest.mark.skipif(os.name == "nt", reason="Windows has no file modes")


def _file(name: str, values: dict, mode: int = 0o600) -> Path:
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values), encoding="utf-8")
    path.chmod(mode)
    return path


def _dotenv(values: dict, mode: int = 0o600) -> None:
    Path(".env").write_text(
        "".join(f"{k.upper()}={v}\n" for k, v in values.items()), encoding="utf-8"
    )
    Path(".env").chmod(mode)


def _set(monkeypatch, values: dict, prefix: str = "", leave_out: tuple = ()) -> None:
    for key, value in values.items():
        if key not in leave_out:
            monkeypatch.setenv(f"{prefix}{key.upper()}", value)


def _values(creds: Credentials) -> dict:
    return {k: getattr(creds, k) for k in FIELDS}


def _codes(look) -> list[str]:
    return [n.code for n in look.notices]


def _suites(*rows):
    content = [{"rsid": r, "name": r.upper()} for r in rows]
    return FakeClient(gets={"/reportsuites/collections/suites": {"content": content}})


# ---- the masks ---------------------------------------------------------------


def test_the_repr_of_a_credential_masks_the_client_id_and_leaves_out_the_secret():
    text = repr(Credentials(**A))
    assert "aaaa****4444" in text and A["client_id"] not in text and A["secret"] not in text
    assert mask_client_id("12345678") == "****" and mask_client_id("") == "****"


# ---- the plain variables and the .env file -----------------------------------


def test_the_plain_variables_win_over_the_dotenv_file(monkeypatch):
    _set(monkeypatch, A)
    _dotenv(B)
    look = find(None)
    assert _values(look.credentials) == A and look.credentials.kind == "environment"
    assert look.credentials.source == "environment variables"
    assert [(s.kind, s.used, s.skipped) for s in look.sources] == [
        ("environment", True, None),
        ("dotenv", False, "lower_priority"),
    ]


def test_the_dotenv_file_is_used_after_the_variables(monkeypatch):
    _dotenv(A)
    look = find(None)
    assert _values(look.credentials) == A
    assert (look.credentials.source, look.credentials.kind) == ("the .env file", "dotenv")
    assert look.notices == []
    assert load_credentials(None).source == "the .env file"


def test_a_partial_set_of_plain_variables_is_not_mixed_with_the_dotenv_file(monkeypatch):
    _set(monkeypatch, B, leave_out=("secret",))
    _dotenv(A)
    look = find(None)
    assert look.credentials is None and look.error.code == "partial_source"
    assert look.error.missing == ("secret",)
    assert str(look.error) == (
        "Missing credential keys in environment variables: SECRET (or AHD_SECRET)"
    )
    [plain, dotenv] = look.sources
    assert (plain.kind, plain.skipped, plain.missing) == ("environment", "partial", ("secret",))
    assert (dotenv.kind, dotenv.used, dotenv.skipped) == ("dotenv", False, "lower_priority")


def test_a_partial_dotenv_file_stops_the_lookup():
    _dotenv({"org_id": A["org_id"]})
    _file("config.json", B)
    look = find(None)
    assert look.credentials is None and look.error.code == "partial_source"
    assert str(look.error) == (
        "Missing credential keys in the .env file: CLIENT_ID, SECRET, SCOPES"
    )
    assert [(s.kind, s.skipped) for s in look.sources] == [
        ("dotenv", "partial"),
        ("default_config", "lower_priority"),
    ]
    assert A["org_id"] not in str(look.error)


def test_a_dotenv_file_is_read_line_by_line_for_the_four_names_only(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# a comment\n"
        "export ORG_ID='o@AdobeOrg'\n"
        'CLIENT_ID = "the client"\n'
        "SECRET=s3 # the secret\n"
        "SCOPES=\n"
        "AHD_SECRET=other\n"
        "not a line\n",
        encoding="utf-8",
    )
    assert read_dotenv(path) == {
        "org_id": "o@AdobeOrg",
        "client_id": "the client",
        "secret": "s3",
        "scopes": None,
    }


@pytest.mark.parametrize(
    "line, value",
    [
        ('SECRET="s3" # the secret', "s3"),
        ("SECRET='s3'#the secret", "s3"),
        ('SECRET="s3 # kept"', "s3 # kept"),
        ("SECRET=s3#kept", "s3#kept"),
        ("SECRET= # only a comment", None),
        ("SECRET=#only a comment", None),
        ("export\tSECRET=s3", "s3"),
        ("  export   SECRET = s3  ", "s3"),
        ('SECRET="s3', '"s3'),
        ("SECRET=a=b", "a=b"),
        ("exportSECRET=s3", None),
        ("MY_SECRET=s3", None),
        ("secret=s3", None),
    ],
)
def test_a_dotenv_line_gives_its_value_without_quotes_or_a_comment(tmp_path, line, value):
    path = tmp_path / ".env"
    path.write_text(line + "\n", encoding="utf-8")
    assert read_dotenv(path)["secret"] == value


def test_a_dotenv_file_of_windows_is_read(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes(b"\xef\xbb\xbfORG_ID=o\r\nSECRET='s3'\r\n")
    assert read_dotenv(path) == {"org_id": "o", "client_id": None, "secret": "s3", "scopes": None}


def test_the_text_of_a_lookup_holds_no_secret():
    _file("config.json", A)
    assert A["secret"] not in repr(find(None)) and A["client_id"] not in repr(find(None))
    _file("config.json", {k: v for k, v in A.items() if k != "scopes"})
    look = find(None)
    assert look.error is not None and look.found["secret"] == A["secret"]
    assert A["secret"] not in repr(look)


def test_a_dotenv_file_that_cannot_be_read_gives_nothing(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes(b"SECRET=\xff\xfe\n")
    assert not any(read_dotenv(path).values())
    assert not any(read_dotenv(tmp_path / "missing").values())


def test_a_dotenv_file_that_cannot_be_read_stops_the_lookup(monkeypatch, capsys):
    """The .env file comes before ./config.json, so a broken one does not hand the lookup to
    the config file."""
    _file("config.json", A)
    Path(".env").write_bytes(b"SECRET=\xff\xfe\n")
    look = find(None)
    assert look.credentials is None and look.error.code == "file_unreadable"
    assert str(look.error) == "The .env file: .env is not valid UTF-8."
    assert [(s.kind, s.skipped) for s in look.sources] == [("default_config", "lower_priority")]
    assert main(["suites"], client_factory=lambda creds: pytest.fail("signed in")) == 1
    assert (
        capsys.readouterr().err
        == "Error [file_unreadable]: The .env file: .env is not valid UTF-8.\n"
    )
    # A source before the .env file is still used.
    _set(monkeypatch, B)
    assert _values(find(None).credentials) == B


@not_windows
def test_a_dotenv_file_without_read_permission_stops_the_lookup():
    _file("config.json", A)
    _dotenv(B, 0o000)
    try:
        look = find(None)
    finally:
        Path(".env").chmod(0o600)
    if os.geteuid() == 0:
        pytest.skip("root can read any file")
    assert look.error.code == "file_unreadable" and "could not read .env" in str(look.error)


def test_a_dotenv_file_does_not_reach_the_environment(monkeypatch):
    _dotenv(A)
    Path(".env").write_text(
        Path(".env").read_text(encoding="utf-8") + "AA_PROFILE=other\n", encoding="utf-8"
    )
    before = dict(os.environ)
    assert find(None).credentials.kind == "dotenv"
    assert dict(os.environ) == before


# ---- the order of the standard -------------------------------------------------


def test_the_plain_variables_win_over_a_config_file(monkeypatch):
    _file("config.json", A)
    _set(monkeypatch, B)
    look = find(None)
    assert _values(look.credentials) == B and look.notices == []
    assert [(s.kind, s.used) for s in look.sources] == [
        ("environment", True),
        ("default_config", False),
    ]


def test_some_variables_stop_the_lookup_and_the_config_file_is_listed(monkeypatch):
    """Known fault 1 of the standard: the partial source is listed with what it lacks, beside
    the problem partial_source, so that cases check-004 and partial-002 both pass."""
    _file("config.json", A)
    _set(monkeypatch, B, "AHD_", leave_out=("secret", "scopes"))
    look = find(None)
    assert look.error.code == "partial_source" and look.error.missing == ("secret", "scopes")
    assert [(s.kind, s.skipped, s.missing) for s in look.sources] == [
        ("environment", "partial", ("secret", "scopes")),
        ("default_config", "lower_priority", ()),
    ]


def test_the_config_option_wins_over_the_variables_and_the_dotenv_file(monkeypatch):
    path = _file("given.json", A)
    _set(monkeypatch, B)
    _set(monkeypatch, B, "AHD_", leave_out=("secret",))
    _dotenv(B)
    look = find(path)
    assert _values(look.credentials) == A and look.notices == []
    assert [(s.kind, s.used, s.skipped) for s in look.sources] == [
        ("flag_config", True, None),
        ("environment", False, "lower_priority"),
        ("dotenv", False, "lower_priority"),
    ]


def test_the_config_option_wins_over_the_profile_variable(monkeypatch):
    _file(str(profile_dir("prod") / "config.json"), B)
    monkeypatch.setenv("AA_PROFILE", "prod")
    look = find(_file("given.json", A))
    assert _values(look.credentials) == A and look.profile is None


def test_a_profile_lists_the_sources_below_it(monkeypatch):
    _file(str(profile_dir("prod") / "config.json"), A)
    _set(monkeypatch, B)
    _set(monkeypatch, B, "AHD_", leave_out=("secret",))
    _dotenv(B)
    look = find(None, "prod")
    assert _values(look.credentials) == A and look.notices == [] and look.profile == "prod"
    assert [(s.kind, s.skipped) for s in look.sources] == [
        ("flag_profile", None),
        ("environment", "lower_priority"),
        ("dotenv", "lower_priority"),
    ]


def test_the_two_forms_of_the_variables_with_different_values_stop_the_lookup(monkeypatch):
    _set(monkeypatch, A, "AHD_")
    _set(monkeypatch, {**A, "secret": B["secret"]})
    look = find(None)
    assert look.credentials is None and look.error.code == "variable_forms_differ"
    assert str(look.error) == (
        "AHD_SECRET and SECRET are both set, with different values. Unset one form of each, or "
        "give both the same value."
    )
    assert [(s.kind, s.used) for s in look.sources] == [("environment", False)]


def test_the_two_forms_with_the_same_values_give_the_credential(monkeypatch):
    _set(monkeypatch, A, "AHD_")
    _set(monkeypatch, A)
    look = find(None)
    assert _values(look.credentials) == A and look.error is None


def test_the_two_forms_below_the_source_used_do_not_stop_the_lookup(monkeypatch):
    _file(str(profile_dir("prod") / "config.json"), A)
    _set(monkeypatch, A, "AHD_")
    _set(monkeypatch, B)
    assert _values(find(None, "prod").credentials) == A


def test_a_dotenv_file_wins_over_a_config_file():
    _file("config.json", A)
    _dotenv(B)
    look = find(None)
    assert _values(look.credentials) == B and look.notices == []
    assert [(s.kind, s.skipped) for s in look.sources] == [
        ("dotenv", None),
        ("default_config", "lower_priority"),
    ]


def test_a_config_file_below_the_source_used_that_cannot_be_read_is_not_listed():
    Path("config.json").write_text("{", encoding="utf-8")
    _dotenv(A)
    look = find(None)
    assert _values(look.credentials) == A
    assert [s.kind for s in look.sources] == ["dotenv"]


def test_an_error_has_no_notice(monkeypatch):
    _file("config.json", {k: v for k, v in A.items() if k != "secret"})
    look = find(None)
    assert look.error.code == "partial_source" and look.error.missing == ("secret",)
    assert look.notices == [] and look.credentials is None


def test_a_file_without_any_key_is_no_source(monkeypatch):
    _file("config.json", {}, 0o644)
    _file(str(profile_dir("prod") / "config.json"), {}, 0o644)
    for look in (find(None), find(None, "prod")):
        assert look.error.code == "partial_source" and look.error.missing == FIELDS
        assert look.sources == [] and look.warnings == []


# ---- names, keys and file modes ----------------------------------------------


def test_a_profile_name_of_more_than_64_characters_is_not_valid():
    assert profile_dir("a" * 64).name == "a" * 64
    for name in ("a" * 65, "prod\n"):
        look = find(None, name)
        assert look.error.code == "invalid_profile_name"
        assert "64 characters or fewer" in str(look.error)


def test_an_unknown_key_of_a_file_is_named_in_the_debug_log(caplog):
    _file("config.json", {**A, "note": "private text", "sandbox": "dev"})
    _file(str(profile_dir("prod") / "config.json"), {**A, "extra": 1})
    with caplog.at_level(logging.DEBUG, logger="ahd.config"):
        assert find(None).error is None and find(None, "prod").error is None
    assert caplog.messages == [
        "Config file: the key 'note' is not known and was ignored (unknown_key).",
        "Profile 'prod': the key 'extra' is not known and was ignored (unknown_key).",
    ]
    assert "sandbox" in find(None).sources[0].fields


@not_windows
def test_one_warning_names_every_credential_file_that_others_can_read():
    _file("config.json", A, 0o644)
    _dotenv(B, 0o640)
    look = find(None)
    [warning] = look.warnings
    assert warning.code == "file_readable_by_others"
    assert ".env and config.json" in warning.text and "chmod 600 .env" in warning.text
    Path("config.json").chmod(0o600)
    Path(".env").chmod(0o600)
    assert find(None).warnings == []


@not_windows
def test_a_file_that_others_can_read_is_named_also_when_it_lacks_a_key():
    _file("config.json", {"org_id": A["org_id"]}, 0o604)
    look = find(None)
    assert look.error.code == "partial_source" and len(look.warnings) == 1


def test_the_file_mode_is_not_checked_on_windows_or_for_a_missing_file(tmp_path, monkeypatch):
    path = _file(str(tmp_path / "open.json"), A, 0o644)
    assert not others_can_read(tmp_path / "missing.json")
    monkeypatch.setattr(config.os, "name", "nt")
    assert not others_can_read(path)


# ---- ahd config --------------------------------------------------------------


def test_config_prints_the_credential_without_the_secret(capsys):
    _file(str(profile_dir("prod") / "config.json"), A)
    code = main(["config", "--profile", "prod"])
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "Credential: found",
        "Source: profile prod",
        "Profile: prod",
        f"File: {profile_dir('prod') / 'config.json'}",
        f"Organization ID: {A['org_id']}",
        "Client ID: aaaa****4444",
        "Secret: ****",
        f"Scopes: {A['scopes']}",
    ]


def test_config_lists_the_sources_that_were_not_used(monkeypatch, capsys):
    _file("config.json", A)
    _dotenv(B)
    _set(monkeypatch, B)
    code = main(["config"])
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert "Source: environment variables\n" in out and "Sources that were not used:\n" in out
    assert f"  .env ({Path('.env').absolute()}): another source is used first." in out
    assert f"  config.json ({Path('config.json').absolute()}): another source is used first." in out
    assert "Notice" not in out
    assert B["secret"] not in out and A["secret"] not in out


def test_config_reports_no_credential_as_a_problem(capsys):
    code = main(["config"])
    out, err = capsys.readouterr()
    assert code == 1 and err == f"Error [no_credential]: {NO_CREDENTIAL}\n"
    assert out.splitlines() == [
        "Credential: not found",
        "Organization ID: not set",
        "Client ID: not set",
        "Secret: not set",
        "Scopes: not set",
        f"Problem (no_credential): {NO_CREDENTIAL}",
    ]


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (None, "was not found"),
        ('{"org_id": ', "is not valid UTF-8 JSON"),
        ("[]", "must hold one JSON object, not a list"),
    ],
    ids=["missing", "not_json", "not_an_object"],
)
@pytest.mark.parametrize("where", ["option", "default", "profile"])
def test_config_reports_a_file_that_cannot_be_used_as_file_unreadable(
    monkeypatch, capsys, text, problem, where
):
    """The lookup stops at the file and does not use the variables of a lower source."""
    if where != "option" and text is None:
        pytest.skip("Only --config names a file that must exist.")
    path = {
        "option": Path("given.json"),
        "default": Path("config.json"),
        "profile": profile_dir("prod") / "config.json",
    }[where]
    if text is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if where != "default":
        # A config file in the folder is the last source, so no variable is set for it.
        _set(monkeypatch, B)
    options = {"option": ["--config", str(path)], "default": [], "profile": ["--profile", "prod"]}
    code = main(["config", "--format", "json", *options[where]])
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["ok"] is False
    [entry] = report["problems"]
    assert entry["code"] == "file_unreadable"
    assert str(path) in entry["message"] and problem in entry["message"]
    assert report["credential"]["org_id"] is None
    code = main(["config", *options[where]])
    out = capsys.readouterr().out
    assert code == 1 and "Problem (file_unreadable): " in out
    assert main(["suites", *options[where]], client_factory=lambda creds: _suites("one")) == 1
    assert capsys.readouterr().err.startswith("Error [file_unreadable]: ")


def test_config_shows_what_a_partial_file_holds(capsys):
    _file("config.json", {k: v for k, v in A.items() if k != "secret"})
    code = main(["config", "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["ok"] is False
    assert report["credential"] == {
        "org_id": A["org_id"],
        "client_id": "aaaa****4444",
        "secret_set": False,
        "scopes": A["scopes"],
    }
    [problem] = report["problems"]
    assert (problem["code"], problem["missing"]) == ("partial_source", ["secret"])
    [source] = report["sources"]
    assert (source["used"], source["skipped"], source["missing"]) == (False, "partial", ["secret"])


def test_config_reports_a_profile_with_a_config_option_as_a_problem(capsys):
    path = _file("given.json", A)
    code = main(["config", "--format", "json", "--config", str(path), "--profile", "prod"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["profile"] == "prod"
    [problem] = report["problems"]
    assert problem["code"] == "profile_and_config_both_given"
    assert "--profile" in problem["message"]


def test_config_lists_the_variables_below_a_config_option(monkeypatch, capsys):
    path = _file("given.json", A)
    _set(monkeypatch, B, "AHD_")
    code = main(["config", "--config", str(path)])
    out = capsys.readouterr().out
    assert code == 0 and "Source: given.json\n" in out
    assert "  environment variables: another source is used first." in out


@not_windows
def test_config_prints_the_warning_for_a_file_that_others_can_read(capsys):
    _file("config.json", A, 0o644)
    code = main(["config"])
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.count("Warning (file_readable_by_others): Other users of this computer") == 1


# ---- the notices and the warning of the other commands -----------------------


@not_windows
def test_a_command_prints_the_warning_once_on_stderr(monkeypatch, capsys):
    _file("config.json", A, 0o644)
    code = main(["suites"], client_factory=lambda creds: _suites("one", "two"))
    out, err = capsys.readouterr()
    assert code == 0
    assert out.splitlines()[0] == "Signed in using config.json"
    assert "Warning" not in out
    [warning] = err.splitlines()
    assert warning.startswith("Warning (file_readable_by_others): Other users of this computer")
    assert A["secret"] not in err


def test_a_command_uses_the_plain_variables(monkeypatch, capsys):
    _set(monkeypatch, A)
    _file("config.json", B)
    seen = []
    code = main(["suites"], client_factory=lambda creds: seen.append(creds) or _suites("one"))
    out, err = capsys.readouterr()
    assert code == 0 and err == "" and _values(seen[0]) == A
    assert "Signed in using environment variables\n" in out


# ---- ahd check --format json -------------------------------------------------


def _check(capsys, factory, *options):
    code = main(["check", "--format", "json", *options], client_factory=factory)
    out, err = capsys.readouterr()
    return code, json.loads(out), err


def test_check_as_json_holds_the_two_results_and_the_lines_of_the_text(monkeypatch, capsys):
    _set(monkeypatch, A, "AHD_")
    code, report, err = _check(capsys, lambda creds: _suites("one", "two"))
    assert code == 0 and err == ""
    assert report == {
        "schema": "adobe-credentials/v1/live-test",
        "tool": "aa-health-duckdb",
        "tool_version": report["tool_version"],
        "product": "aa",
        "ok": True,
        "source": {"kind": "environment", "name": "environment variables"},
        "sign_in": {"ok": True, "code": None, "message": None},
        "product_access": {"ok": True, "code": None, "message": None},
        "details": [
            "Signed in using environment variables",
            "Company ID: testco",
            "Report suites visible: 2",
        ],
    }


def test_check_as_json_keeps_the_exit_code_of_the_text_format(monkeypatch, capsys):
    _file("config.json", A)
    code, report, _err = _check(capsys, lambda creds: _suites())
    assert code == 5 and report["ok"] is False
    assert report["source"] == {"kind": "default_config", "name": "config.json"}
    assert report["details"][-1].startswith("This credential signs in but sees no report suites")
    assert report["sign_in"]["ok"] is True
    access = report["product_access"]
    assert access["ok"] is False and access["code"] == "no_product_access"
    assert access["message"] == report["details"][-1]


def test_check_as_json_checks_a_suite(monkeypatch, capsys):
    _file("config.json", A)
    metrics = [{"id": "metrics/event1", "name": "Event 1"}]
    fake = fake_for("rs1", metrics, [{"id": "variables/prop1", "name": "Prop 1"}])
    fake.companies, fake.company_name = 2, "First"
    code, report, _err = _check(capsys, lambda creds: fake, "--rsid", "rs1")
    assert code == 0 and report["ok"] is True
    assert report["details"][1].startswith("This credential sees 2 login companies. Using First")
    assert report["details"][-1] == "All checks passed."


@pytest.mark.parametrize(
    "probe, found",
    [
        (None, "No custom events, eVars or props are visible to this credential."),
        (ApiError(403, "no", "invalid_access"), "Anomaly detection: not allowed"),
    ],
    ids=["no-custom-components", "no-anomaly-detection"],
)
def test_check_as_json_of_a_suite_with_limited_access_exits_with_5(capsys, probe, found):
    """Limited access is a result of the check, not a wrong option, so it is not 2."""
    _file("config.json", A)
    if probe is None:
        fake = fake_for("rs1", [], [])
    else:
        fake = _suite_with_one_event(probe)
    code, report, _err = _check(capsys, lambda creds: fake, "--rsid", "rs1")
    assert code == 5 and report["ok"] is False
    assert found in report["details"]
    assert report["product_access"] == {
        "ok": False,
        "code": "no_product_access",
        "message": ACCESS_FIX,
    }


def test_check_as_json_reports_an_error_after_the_sign_in_in_the_details(monkeypatch, capsys):
    _file("config.json", A)
    fake = FakeClient(gets={"/reportsuites/collections/suites": ApiError(500, "down", None)})
    code, report, err = _check(capsys, lambda creds: fake)
    assert code == 1 and err == "" and report["ok"] is False
    assert report["details"] == [
        "Signed in using config.json",
        "Error: Adobe API error 500: down",
    ]
    assert report["sign_in"]["ok"] is True
    assert report["product_access"] == {
        "ok": False,
        "code": "product_check_failed",
        "message": "Adobe API error 500: down",
    }


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ApiError(403, "forbidden", None), "no_product_access"),
        (ApiError(401, "expired", None), "no_product_access"),
        (ApiError(404, "gone", None), "product_check_failed"),
        (ApiError(200, "not JSON", "invalid_response"), "product_check_failed"),
    ],
)
def test_check_as_json_names_an_answer_of_a_later_check_by_its_status(capsys, error, code):
    _file("config.json", A)
    fake = FakeClient(gets={"/reportsuites/collections/suites": error})
    exit_code, report, _err = _check(capsys, lambda creds: fake)
    assert exit_code == 1 and report["ok"] is False and report["sign_in"]["ok"] is True
    access = report["product_access"]
    assert access["ok"] is False and access["code"] == code
    assert access["message"].startswith(f"Adobe API error {error.status}")
    if code == "no_product_access":
        # The fix of rule L2.6 of the credentials standard for Analytics.
        assert access["message"].endswith(ACCESS_FIX)
        assert "technical account to an Adobe Analytics product profile" in access["message"]


def test_check_as_json_names_a_network_error_of_a_later_check_as_unreachable(capsys):
    _file("config.json", A)

    def no_answer(params):
        raise requests.ConnectionError("https://example.invalid/x")

    fake = FakeClient(gets={"/reportsuites/collections/suites": no_answer})
    _code, report, _err = _check(capsys, lambda creds: fake)
    assert report["product_access"] == {
        "ok": False,
        "code": "unreachable",
        "message": "the request failed with a network error (ConnectionError).",
    }


def _suite_with_one_event(probe):
    metrics = [{"id": "metrics/event1", "name": "Event 1"}]
    return fake_for("rs1", metrics, [], posts=[(lambda body: True, probe)])


def test_check_as_json_names_an_anomaly_test_that_adobe_answered_with_an_error(capsys):
    _file("config.json", A)
    fake = _suite_with_one_event(ApiError(503, "busy", None))
    code, report, _err = _check(capsys, lambda creds: fake, "--rsid", "rs1")
    assert code == 5 and report["ok"] is False
    assert "Anomaly detection: could not be tested (ApiError)" in report["details"]
    assert report["product_access"] == {
        "ok": False,
        "code": "product_check_failed",
        "message": "Anomaly detection could not be tested, because Analytics answered HTTP "
        "503. Not every check could be run. Wait a little and run this check again.",
    }


def test_check_as_json_names_an_anomaly_test_without_an_answer_as_unreachable(capsys):
    _file("config.json", A)

    def no_answer(body):
        raise requests.Timeout("https://example.invalid/x")

    fake = _suite_with_one_event(no_answer)
    code, report, _err = _check(capsys, lambda creds: fake, "--rsid", "rs1")
    assert code == 5 and report["ok"] is False
    assert report["product_access"] == {
        "ok": False,
        "code": "unreachable",
        "message": "Not every check could be run. Wait a little and run this check again.",
    }


class _Unauthorized:
    """Analytics answers HTTP 401 to every request, so the client signs in again."""

    def __init__(self):
        self.calls = 0

    def request(self, method, url, **kwargs):
        self.calls += 1
        return _Answer(401, {"error_code": "401013", "message": "Oauth token is not valid"})


def _signs_in_again(failure):
    """A factory whose client gets HTTP 401 from Analytics, and whose new sign-in fails."""

    def relogin():
        raise failure

    def factory(creds):
        return AdobeClient._from_parts(
            _Unauthorized(), {"Authorization": "Bearer stub"}, "co1", relogin, sleep=lambda s: None
        )

    return factory


def test_check_as_json_cuts_the_text_of_analytics_to_200_characters(capsys):
    """The tool's own words around the text of Analytics do not count toward the limit."""
    _file("config.json", A)
    said = "x" * 150 + " stub-token " + A["client_id"] + " " + "y" * 300

    class Session:
        def request(self, method, url, **kwargs):
            return _Answer(400, {"errorCode": "bad_request", "errorDescription": said})

    def factory(creds):
        header = {"Authorization": "Bearer stub-token", "x-api-key": A["client_id"]}
        return AdobeClient._from_parts(Session(), header, "co1", dict, sleep=lambda s: None)

    _code, report, _err = _check(capsys, factory)
    access = report["product_access"]
    adobe = "x" * 150 + " **** aaaa****4444 " + "y" * 31
    assert len(adobe) == 200
    assert access == {
        "ok": False,
        "code": "product_check_failed",
        "message": f"Adobe API error 400 [bad_request]: {adobe}",
    }


@pytest.mark.parametrize(
    ("failure", "code", "reason"),
    [
        (SignInError(WRONG_SECRET, "bad_secret"), "product_check_failed", WRONG_SECRET),
        (
            SignInUnavailable("Sign-in failed: Adobe's sign-in service answered HTTP 503 3 times."),
            "product_check_failed",
            "Sign-in failed: Adobe's sign-in service answered HTTP 503 3 times.",
        ),
        (SignInError(NOT_FROM_ADOBE, "unreachable"), "unreachable", NOT_FROM_ADOBE),
        (
            requests.ConnectionError("https://example.invalid/x"),
            "unreachable",
            "The request failed with a network error (ConnectionError).",
        ),
    ],
    ids=["bad_secret", "outage", "not_from_adobe", "no_answer"],
)
@pytest.mark.parametrize("rsid", [False, True], ids=["suites", "suite"])
def test_check_as_json_names_a_failed_second_sign_in_in_the_product_step(
    capsys, failure, code, reason, rsid
):
    """The first sign-in worked, so a failed second one does not show missing access. It is
    unreachable only when the sign-in step would say so for the same answer."""
    _file("config.json", A)
    options = ["--rsid", "rs1"] if rsid else []
    exit_code, report, _err = _check(capsys, _signs_in_again(failure), *options)
    assert exit_code == 1 and report["ok"] is False
    assert report["sign_in"] == {"ok": True, "code": None, "message": None}
    assert report["product_access"] == {
        "ok": False,
        "code": code,
        "message": f"The tool could not sign in again during the checks. {reason}",
    }


def test_check_as_json_names_a_second_sign_in_that_fails_in_the_anomaly_test(capsys):
    """An outage of the sign-in service in the anomaly test leaves that test untested."""
    _file("config.json", A)
    failure = SignInUnavailable("Sign-in failed: Adobe's sign-in service answered HTTP 503.")
    failure.add_note(SIGN_IN_AGAIN)

    def probe(body):
        raise failure

    code, report, _err = _check(capsys, lambda creds: _suite_with_one_event(probe), "--rsid", "rs1")
    assert code == 5 and report["ok"] is False
    assert "Anomaly detection: could not be tested (SignInUnavailable)" in report["details"]
    assert report["product_access"] == {
        "ok": False,
        "code": "product_check_failed",
        "message": "The tool could not sign in again during the checks. Sign-in failed: "
        "Adobe's sign-in service answered HTTP 503.",
    }


class _Answer:
    def __init__(self, status, body):
        self.status_code = status
        self.headers = None
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body


@pytest.mark.parametrize(
    ("status", "body", "code", "text"),
    [
        (401, {"error": "x"}, "no_product_access", "Adobe Analytics product profile"),
        (403, {"error": "x"}, "no_product_access", "Adobe Analytics product profile"),
        (404, {"error": "x"}, "product_check_failed", "answered HTTP 404."),
        (429, {"error": "x"}, "product_check_failed", "answered HTTP 429 3 times"),
        (503, None, "product_check_failed", "answered HTTP 503 3 times"),
        (200, None, "product_check_failed", "could not read the answer"),
        (200, [1], "product_check_failed", "could not read the answer"),
        (200, {"imsOrgs": []}, "no_product_access", "sees no Adobe Analytics company"),
    ],
)
def test_check_as_json_names_each_answer_of_the_discovery_call(
    monkeypatch, capsys, status, body, code, text
):
    from ahd.api import auth

    _file("config.json", A)
    monkeypatch.setattr(auth, "_sleep", lambda seconds: None)

    class Session:
        def post(self, url, data=None, timeout=None):
            return _Answer(200, {"access_token": "stub-token", "expires_in": 86399})

        def get(self, url, headers=None, timeout=None):
            return _Answer(status, body)

    def factory(creds):
        auth.sign_in(Session(), creds)

    exit_code, report, _err = _check(capsys, factory)
    assert exit_code == 1 and report["ok"] is False
    assert report["sign_in"] == {"ok": True, "code": None, "message": None}
    access = report["product_access"]
    assert access["ok"] is False and access["code"] == code and text in access["message"]


def test_check_as_json_names_a_wrong_secret_without_any_part_of_it(monkeypatch, capsys):
    _file("config.json", A)

    def factory(creds):
        raise SignInError(WRONG_SECRET, "bad_secret")

    code, report, err = _check(capsys, factory)
    assert code == 1 and err == "" and report["ok"] is False
    assert report["sign_in"] == {"ok": False, "code": "bad_secret", "message": WRONG_SECRET}
    assert report["product_access"] == {"ok": None, "code": None, "message": None}
    assert report["details"] == []


def test_check_as_json_tells_a_network_error_of_the_second_step(monkeypatch, capsys):
    _file("config.json", A)

    def factory(creds):
        error = requests.ConnectionError("https://example.invalid/secret-in-a-url")
        error.add_note(AFTER_TOKEN)
        raise error

    code, report, _err = _check(capsys, factory)
    assert code == 1 and report["sign_in"]["ok"] is True
    assert report["product_access"] == {
        "ok": False,
        "code": "unreachable",
        "message": "The request failed with a network error (ConnectionError).",
    }
    assert failed_step(requests.Timeout()) == "sign_in"


def test_check_as_json_stops_without_json_when_there_is_no_credential(capsys):
    code = main(["check", "--format", "json"])
    out, err = capsys.readouterr()
    assert code == 1 and out == "" and err == f"Error [no_credential]: {NO_CREDENTIAL}\n"


@not_windows
def test_check_as_json_keeps_the_warning_out_of_the_json(monkeypatch, capsys):
    _file("config.json", A, 0o644)
    code, report, err = _check(capsys, lambda creds: _suites("one"))
    assert code == 0 and report["ok"] is True
    assert [line.split(":")[0] for line in err.splitlines()] == [
        "Warning (file_readable_by_others)",
    ]


@pytest.mark.parametrize("status", [429, 503])
def test_check_names_an_outage_of_the_sign_in_service_as_sign_in_failed(
    monkeypatch, capsys, status
):
    """The exit code and the text format stay as they were. Only the code in the JSON changes."""
    from ahd.api import auth

    _file("config.json", A)
    monkeypatch.setattr(auth, "_sleep", lambda seconds: None)

    class Answer:
        status_code = status
        headers = None

        def json(self):
            return {"error": "server_error", "error_description": "Service temporarily unavailable"}

    class Session:
        def post(self, url, data=None, timeout=None):
            return Answer()

    def factory(creds):
        auth.sign_in(Session(), creds)

    code, report, _err = _check(capsys, factory)
    assert code == 1 and report["ok"] is False
    message = report["sign_in"]["message"]
    assert report["sign_in"]["code"] == "sign_in_failed"
    assert f"HTTP {status}, error server_error 3 times" in message
    assert "The cause can be at Adobe, so the credential may be right" in message
    assert "Adobe's message: Service temporarily unavailable." in message
    assert report["product_access"] == {"ok": None, "code": None, "message": None}
    code = main(["check"], client_factory=factory)
    out, err = capsys.readouterr()
    assert code == 1 and out == "" and err == f"Error: {message}\n"


def test_check_names_the_status_of_a_sign_in_failure_that_the_tool_has_no_name_for(capsys):
    """The JSON message gives the HTTP status before Adobe's own text. The text format, the
    code and the exit code stay as they were."""
    from ahd.api import auth

    _file("config.json", A)

    class Answer:
        status_code = 400
        headers = None

        def json(self):
            return {
                "error": "unauthorized_client",
                "error_description": "The client is not allowed to use this grant",
            }

    class Session:
        def post(self, url, data=None, timeout=None):
            return Answer()

    def factory(creds):
        auth.sign_in(Session(), creds)

    code, report, _err = _check(capsys, factory)
    assert code == 1 and report["sign_in"]["code"] == "sign_in_failed"
    assert report["sign_in"]["message"] == (
        "Adobe answered HTTP 400: The client is not allowed to use this grant"
    )
    code = main(["check"], client_factory=factory)
    out, err = capsys.readouterr()
    assert code == 1 and out == ""
    assert err == (
        "Error: Sign-in failed: Adobe answered HTTP 400, error unauthorized_client. Check the "
        "credential in the Adobe Developer Console, then try again.\n"
    )


def test_a_partial_config_file_lists_what_it_lacks(capsys):
    _file("config.json", {"org_id": A["org_id"]})
    look = find(None)
    [source] = look.sources
    assert (source.kind, source.skipped) == ("default_config", "partial")
    assert source.missing == ("client_id", "secret", "scopes")
    assert look.error is not None and look.error.missing == ("client_id", "secret", "scopes")
    assert main(["config"]) == 1
    out = capsys.readouterr().out
    assert "it lacks client_id, secret, scopes. It holds org_id." in out


def test_config_says_that_the_lookup_stopped_before_a_lower_source(monkeypatch, capsys):
    _file("config.json", A)
    _set(monkeypatch, {"secret": B["secret"]})
    assert main(["config"]) == 1
    out = capsys.readouterr().out
    assert "  environment variables: it lacks org_id, client_id, scopes. It holds secret.\n" in out
    assert (
        f"  config.json ({Path('config.json').absolute()}): the lookup stopped at a source "
        "before it. It holds org_id, client_id, secret, scopes.\n"
    ) in out


def test_a_profile_file_that_goes_away_before_it_is_read_is_not_found(monkeypatch):
    path = _file(str(profile_dir("prod") / "config.json"), A)
    read = config.read_config_object

    def gone(file, label):
        path.unlink()
        return read(file, label)

    monkeypatch.setattr(config, "read_config_object", gone)
    look = find(None, "prod")
    assert look.error is not None and look.error.code == "profile_not_found"
    assert "Profile 'prod' was not found" in str(look.error)


def test_load_profile_still_gives_the_credential_of_a_profile():
    _file(str(profile_dir("prod") / "config.json"), A)
    creds = config.load_profile("prod")
    assert _values(creds) == A and creds.source == "profile prod"
