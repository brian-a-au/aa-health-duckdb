import json
from pathlib import Path

import pytest

from ahd.config import (
    ConfigError,
    Credentials,
    chosen_profile,
    load_credentials,
    profile_dir,
    read_config_object,
)

KEYS = {
    "org_id": "ORG@AdobeOrg",
    "client_id": "abcd1234efgh",
    "secret": "s3cr3t",
    "scopes": "openid",
}


def _write(tmp_path, data):
    p = tmp_path / "config.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def test_loads_file(tmp_path):
    c = load_credentials(_write(tmp_path, KEYS))
    assert (c.org_id, c.client_id, c.secret, c.scopes) == tuple(KEYS.values())


def test_env_overrides_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AHD_SECRET", "from-env")
    assert load_credentials(_write(tmp_path, KEYS)).secret == "from-env"


def test_env_only_without_file(monkeypatch):
    for k, v in KEYS.items():
        monkeypatch.setenv(f"AHD_{k.upper()}", v)
    assert load_credentials(None).client_id == "abcd1234efgh"


def test_missing_keys_named(tmp_path):
    data = {k: v for k, v in KEYS.items() if k != "secret"}
    with pytest.raises(ConfigError, match="secret") as e:
        load_credentials(_write(tmp_path, data))
    assert "abcd1234efgh" not in str(e.value)


def test_repr_hides_secret():
    c = Credentials("ORG@AdobeOrg", "abcd1234efgh", "s3cr3t-value", "openid")
    assert "s3cr3t-value" not in repr(c) and "1234efgh" not in repr(c)
    assert "ORG@AdobeOrg" in repr(c) and "abcd" in repr(c)


def _profile(name, data, raw=None):
    folder = profile_dir(name)
    folder.mkdir(parents=True)
    path = folder / "config.json"
    if raw is not None:
        path.write_bytes(raw)
    else:
        path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_profile_is_read_from_the_aa_folder(tmp_path):
    path = _profile("prod", KEYS)
    assert path.parent.parent.parent.name == ".aa"
    c = load_credentials(None, "prod")
    assert c.client_id == "abcd1234efgh" and c.source == "profile prod"


def test_profile_wins_over_env_and_file(tmp_path, monkeypatch):
    _profile("prod", KEYS)
    for k in KEYS:
        monkeypatch.setenv(f"AHD_{k.upper()}", "from-env")
    other = _write(tmp_path, {k: "from-file" for k in KEYS})
    assert load_credentials(other, "prod").secret == "s3cr3t"


def test_profile_accepts_byte_order_mark():
    _profile("bom", None, raw=b"\xef\xbb\xbf" + json.dumps(KEYS).encode())
    assert load_credentials(None, "bom").org_id == "ORG@AdobeOrg"


def test_profile_missing_names_the_path():
    with pytest.raises(ConfigError, match="Profile 'nope' was not found") as e:
        load_credentials(None, "nope")
    assert str(Path(".aa", "orgs", "nope", "config.json")) in str(e.value)


@pytest.mark.parametrize(
    ("raw", "match"),
    [(b"{not json", "not valid UTF-8 JSON"), (b"[1, 2]", "one JSON object, not a list")],
)
def test_profile_bad_file(raw, match):
    _profile("bad", None, raw=raw)
    with pytest.raises(ConfigError, match=match):
        load_credentials(None, "bad")


def test_profile_not_utf8():
    _profile("latin", None, raw=b'{"org_id": "\xff"}')
    with pytest.raises(ConfigError, match="not valid UTF-8 JSON"):
        load_credentials(None, "latin")


def test_profile_missing_key_names_source():
    _profile("half", {k: v for k, v in KEYS.items() if k != "scopes"})
    with pytest.raises(ConfigError, match="profile half: scopes"):
        load_credentials(None, "half")


def test_profile_null_value_is_missing():
    _profile("nulls", {**KEYS, "secret": None})
    with pytest.raises(ConfigError, match="secret"):
        load_credentials(None, "nulls")


@pytest.mark.parametrize("name", ["../x", "a/b", ".hidden", ""])
def test_profile_name_cannot_leave_the_folder(name):
    with pytest.raises(ConfigError, match="not valid"):
        profile_dir(name)


def test_chosen_profile_flag_then_env(monkeypatch):
    assert chosen_profile(None) is None
    monkeypatch.setenv("AA_PROFILE", "fromenv")
    assert chosen_profile(None) == "fromenv"
    assert chosen_profile("flag") == "flag"


def test_sources(tmp_path, monkeypatch):
    path = _write(tmp_path, KEYS)
    assert load_credentials(path).source == "config.json"
    monkeypatch.setenv("AHD_SECRET", "x")
    assert load_credentials(path).source == "config.json and environment variables"
    for k, v in KEYS.items():
        monkeypatch.setenv(f"AHD_{k.upper()}", v)
    assert load_credentials(path).source == "environment variables"


def test_no_file_and_no_env():
    with pytest.raises(ConfigError, match="No credential was found. Use --profile NAME"):
        load_credentials(None)


def test_no_file_and_some_env(monkeypatch):
    monkeypatch.setenv("AHD_ORG_ID", "o@AdobeOrg")
    with pytest.raises(
        ConfigError, match="environment variables: AHD_CLIENT_ID, AHD_SECRET, AHD_SCOPES$"
    ):
        load_credentials(None)


def test_incomplete_variables_are_named_as_variables(monkeypatch):
    monkeypatch.setenv("AHD_ORG_ID", "o@AdobeOrg")
    monkeypatch.setenv("AHD_CLIENT_ID", "c")
    with pytest.raises(ConfigError) as e:
        load_credentials(None)
    assert (
        str(e.value) == "Missing credential keys in environment variables: AHD_SECRET, AHD_SCOPES"
    )


def test_a_config_file_names_the_missing_keys(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"org_id": "o@AdobeOrg", "client_id": "c"}))
    with pytest.raises(ConfigError) as e:
        load_credentials(path)
    assert str(e.value) == "Missing credential keys in config.json: secret, scopes"


def test_file_not_found(tmp_path):
    with pytest.raises(ConfigError, match="was not found"):
        load_credentials(tmp_path / "nope.json")


def test_unreadable_file(tmp_path):
    with pytest.raises(ConfigError, match="could not read") as e:
        read_config_object(tmp_path, "Config file")  # a folder, not a file
    assert e.value.code == "file_unreadable"


def test_profiles_folder_without_home(monkeypatch):
    # Windows does not set HOME. The profiles are then under the user's own folder.
    from ahd.config import profiles_base

    monkeypatch.delenv("HOME", raising=False)
    assert profiles_base() == Path.home() / ".aa" / "orgs"
    assert profiles_base().is_absolute()


def test_config_option_and_every_credential_variable_is_an_error(tmp_path, monkeypatch):
    path = _write(tmp_path, KEYS)
    for k, v in KEYS.items():
        monkeypatch.setenv(f"AHD_{k.upper()}", v)
    with pytest.raises(ConfigError) as e:
        load_credentials(path, from_option=True)
    assert str(e.value) == (
        "Use --config or the four variables AHD_ORG_ID, AHD_CLIENT_ID, AHD_SECRET and "
        "AHD_SCOPES, not both. To use the file, unset the variables."
    )
    assert "s3cr3t" not in str(e.value)
    # The file ./config.json that the tool finds by itself still gives way to the variables.
    assert load_credentials(path).source == "environment variables"


def test_config_option_with_some_credential_variables_still_works(tmp_path, monkeypatch):
    monkeypatch.setenv("AHD_SECRET", "from-env")
    c = load_credentials(_write(tmp_path, KEYS), from_option=True)
    assert c.secret == "from-env" and c.source == "config.json and environment variables"
