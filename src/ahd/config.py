"""Credential loading. Values are never logged, shown in errors, or included in repr.

The credential comes whole from the first of these sources that holds any credential value,
the order of the Adobe credentials standard, version 1, rule L3.1:

1. --profile (~/.aa/orgs/<name>/config.json, the file aa_auto_sdr uses) or --config. Both
   together are an error.
2. a profile from the AA_PROFILE variable
3. the environment variables ORG_ID, CLIENT_ID, SECRET and SCOPES, or their AHD_ forms, e.g.,
   AHD_SECRET. When both forms of a name are set with different values, the lookup stops.
4. a .env file in the working folder that holds those four names
5. a config.json file in the working folder

A source that holds only some of the four values stops the lookup, rule L3.2. The tool never
takes values from two sources.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ahd.text import inert

log = logging.getLogger(__name__)

_KEYS = ("org_id", "client_id", "secret", "scopes")
# Keys of a file that the tool knows. An Analytics tool accepts sandbox and does not use it.
_KNOWN_KEYS = (*_KEYS, "sandbox")
PROFILE_ENV = "AA_PROFILE"
# Letters, digits, dots, dashes and underscores, 64 characters or fewer.
_PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PLAIN_VARIABLES = "ORG_ID, CLIENT_ID, SECRET and SCOPES"
AHD_VARIABLES = "AHD_ORG_ID, AHD_CLIENT_ID, AHD_SECRET and AHD_SCOPES"
DOTENV = ".env"
MASK = "****"


NO_CREDENTIAL = (
    "No credential was found. Use --profile NAME or --config PATH, set the AA_PROFILE variable, "
    "set the variables ORG_ID, CLIENT_ID, SECRET and SCOPES, or put a .env file or a "
    "config.json file in this folder."
)

PROFILE_AND_CONFIG = "Use a profile or --config, not both. The profile {name!r} comes from {where}."


# The error codes of the Adobe credentials standard, version 1, in codes-v1.json.
ERRORS = (
    "no_credential",
    "partial_source",
    "profile_not_found",
    "file_unreadable",
    "invalid_profile_name",
    "profile_and_config_both_given",
    "variable_forms_differ",
)


class ConfigError(Exception):
    """Raised when configuration is missing or unreadable.

    code is the name of the problem in the Adobe credentials standard, e.g., no_credential.
    Only an error that stops the credential lookup has one. missing holds the credential keys
    that a source lacks.
    """

    def __init__(
        self, message: str, code: str | None = None, missing: tuple[str, ...] = ()
    ) -> None:
        super().__init__(message)
        self.code = code
        self.missing = missing


class OptionNameError(ConfigError):
    """A name in an option, e.g., --rsid or --company, matches nothing that the credential can
    see, or more than one thing. ahd check reports it as a usage error, as the live test of the
    Adobe credentials standard asks. Other commands report it as any other ConfigError."""

    def __init__(self, message: str):
        super().__init__(message, "usage_error")


def error_line(error: Exception) -> str | None:
    """The line "Error [code]: message" for an error that stops the credential lookup, as the
    section "Lines on stderr" of the Adobe credentials standard gives it, else None. A tool
    that runs ahd and hides its stderr can find the line by its start. The message holds no
    value, and inert() keeps it on one line."""
    code = getattr(error, "code", None)
    if not isinstance(error, ConfigError) or code not in ERRORS:
        return None
    return f"Error [{code}]: {inert(error)}"


def notice_line(notice: Message) -> str:
    """The line "Notice [code]: message" for a notice of the credential lookup, as the section
    "Lines on stderr" of the Adobe credentials standard gives it. The message holds no value,
    and inert() keeps it on one line, e.g., when it names a path."""
    return f"Notice [{notice.code}]: {inert(notice.text)}"


def mask_client_id(client_id: str) -> str:
    """The client ID as the tool shows it: its first 4 and last 4 characters around four
    stars, e.g., 1a2b****9y0z. A client ID of 8 characters or fewer shows as four stars only.
    Every place that shows a client ID uses this function."""
    if len(client_id) <= 8:
        return MASK
    return f"{client_id[:4]}{MASK}{client_id[-4:]}"


@dataclass(frozen=True)
class Credentials:
    org_id: str
    client_id: str
    secret: str
    scopes: str
    # A plain name for where the values came from, e.g. "profile prod". Never a value.
    source: str = field(default="config.json", compare=False)
    # The kind of the source in the Adobe credentials standard, e.g., flag_profile.
    kind: str = field(default="default_config", compare=False)

    def __repr__(self) -> str:
        return f"Credentials(org_id={self.org_id!r}, client_id={mask_client_id(self.client_id)!r})"


@dataclass(frozen=True)
class Source:
    """One place the lookup read that held a credential value. It never holds a value."""

    kind: str
    name: str
    fields: tuple[str, ...]
    path: Path | None = None
    used: bool = False
    # Why the source was not used: "partial", "lower_priority" or None.
    skipped: str | None = None
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class Message:
    """A notice or a warning: its code in the Adobe credentials standard and one line of text."""

    code: str
    text: str


@dataclass
class Lookup:
    """What find() found: the credential or the error, and how it got there."""

    credentials: Credentials | None = None
    error: ConfigError | None = None
    profile: str | None = None
    sources: list[Source] = field(default_factory=list)
    # A notice says that a later release will act differently. The lookup gives none now.
    notices: list[Message] = field(default_factory=list)
    warnings: list[Message] = field(default_factory=list)
    # The values that were found when a key is missing, for the config check. Never printed
    # whole: the secret shows as set or not set, and the client ID is masked.
    # They hold the secret, so they stay out of the text of repr().
    found: dict[str, str | None] = field(default_factory=dict, repr=False)


def profiles_base() -> Path:
    """The folder that holds the profiles, ~/.aa/orgs, as in aa_auto_sdr."""
    return Path(os.environ.get("HOME", "~")).expanduser() / ".aa" / "orgs"


def profile_dir(name: str) -> Path:
    """The folder of one profile. The name may not leave the profiles folder."""
    if not _PROFILE_NAME.fullmatch(name):
        raise ConfigError(
            f"Profile name {name!r} is not valid. Use letters, digits, dots, dashes and "
            "underscores, starting with a letter or digit, and 64 characters or fewer.",
            "invalid_profile_name",
        )
    return profiles_base() / name


def chosen_profile(flag: str | None) -> str | None:
    """The profile from the flag, else from AA_PROFILE, else None."""
    return flag or os.environ.get(PROFILE_ENV) or None


# The code of a file that the lookup reads and cannot use.
FILE_UNREADABLE = "file_unreadable"


def read_config_object(path: Path, label: str) -> dict:
    """Read a JSON file that must hold one object. Accepts a UTF-8 byte-order mark.

    A file that does not exist, cannot be read, is not JSON or holds no object raises a
    ConfigError with the code file_unreadable. The message names the file and the problem."""
    try:
        # utf-8-sig: Windows PowerShell 5 writes UTF-8 with a byte-order mark.
        with Path(path).open(encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"{label}: the file {path} was not found.", FILE_UNREADABLE) from None
    except OSError as e:
        raise ConfigError(
            f"{label}: could not read {path} ({e.strerror or type(e).__name__}).",
            FILE_UNREADABLE,
        ) from None
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        raise ConfigError(f"{label}: {path} is not valid UTF-8 JSON.", FILE_UNREADABLE) from None
    if not isinstance(data, dict):
        raise ConfigError(
            f"{label}: {path} must hold one JSON object, not a {type(data).__name__}.",
            FILE_UNREADABLE,
        )
    return data


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _variable(key: str) -> str:
    """The environment variable of a credential key, e.g., AHD_SECRET for secret."""
    return f"AHD_{key.upper()}"


def _missing(values: dict[str, str | None]) -> tuple[str, ...]:
    return tuple(k for k in _KEYS if not values.get(k))


# A value in quotes, with or without a comment after the closing quote.
_QUOTED = re.compile(r"""(['"])(.*?)\1\s*(?:#.*)?""")
# A comment in a value without quotes: a "#" at its start or after a space.
_COMMENT = re.compile(r"(?:^|\s)#")
# One line of a .env file: NAME=value, with or without "export" in front.
_DOTENV_LINE = re.compile(r"(?:export\s+)?(\w+)\s*=(.*)")


def _unquoted(value: str) -> str:
    """The value of a .env line without its quotes and without a comment after it."""
    quoted = _QUOTED.fullmatch(value)
    if quoted:
        return quoted.group(2)
    return _COMMENT.split(value, maxsplit=1)[0]


def read_dotenv(path: Path) -> dict[str, str | None]:
    """The four credential values of a .env file. A missing or unreadable file gives none.

    Only the lines for ORG_ID, CLIENT_ID, SECRET and SCOPES are read, as NAME=value, with or
    without quotes and with or without "export" in front. Nothing goes into the environment,
    so the file cannot set any other variable, e.g., AA_PROFILE.
    """
    try:
        return _read_dotenv(path)
    except ConfigError:
        return dict.fromkeys(_KEYS)


def _read_dotenv(path: Path) -> dict[str, str | None]:
    """read_dotenv, but a file that cannot be read raises a ConfigError with the code
    file_unreadable."""
    values: dict[str, str | None] = dict.fromkeys(_KEYS)
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as e:
        raise ConfigError(
            f"The {DOTENV} file: could not read {path} ({e.strerror or type(e).__name__}).",
            FILE_UNREADABLE,
        ) from None
    except ValueError:
        raise ConfigError(
            f"The {DOTENV} file: {path} is not valid UTF-8.", FILE_UNREADABLE
        ) from None
    names = {k.upper(): k for k in _KEYS}
    for line in text.splitlines():
        match = _DOTENV_LINE.fullmatch(line.strip())
        key = names.get(match.group(1)) if match else None
        if match and key:
            values[key] = _text(_unquoted(match.group(2).strip()))
    return values


def others_can_read(path: Path) -> bool:
    """True when the group or other users can read the file. A link is followed, so the file
    it points to is the one that is checked. Always false on Windows, where the mode of a file
    does not say who can read it."""
    if os.name == "nt":
        return False
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    return bool(stat.S_IMODE(mode) & 0o044)


def _fields(data: dict[str, Any]) -> tuple[str, ...]:
    """The known keys that a file holds a value for."""
    return tuple(k for k in _KNOWN_KEYS if _text(data.get(k)))


def _note_unknown_keys(data: dict[str, Any], label: str) -> None:
    for key in data:
        if key not in _KNOWN_KEYS:
            # Only the name of the key, never its value.
            log.debug("%s: the key %r is not known and was ignored (unknown_key).", label, key)


def _names(keys: tuple[str, ...] | list[str], prefix: str = "") -> str:
    """The variables of the keys, e.g., "AHD_SECRET, AHD_SCOPES" with the prefix AHD_."""
    return ", ".join(f"{prefix}{k.upper()}" for k in keys)


# The kinds of the sources below a profile, in the order of the lookup.
_LOWER = ("environment", "dotenv", "default_config")
ENVIRONMENT = "environment variables"


class _Finder:
    """One lookup. Each method reads one source and fills self.look."""

    def __init__(self, default_config: Path | None) -> None:
        self.look = Lookup()
        self.ahd = {k: _text(os.environ.get(_variable(k))) for k in _KEYS}
        self.plain = {k: _text(os.environ.get(k.upper())) for k in _KEYS}
        # Each key from either form of its variable. A key whose two forms differ is left out
        # here, and environment() stops on it.
        self.env = {k: self.ahd[k] or self.plain[k] for k in _KEYS}
        self.dotenv_path = Path(DOTENV)
        self.dotenv: dict[str, str | None] = dict.fromkeys(_KEYS)
        # A .env file that exists and cannot be read stops the lookup when the lookup gets to
        # it, as a config file does. It does not hand the lookup to ./config.json.
        self.dotenv_error: ConfigError | None = None
        if self.dotenv_path.is_file():
            try:
                self.dotenv = _read_dotenv(self.dotenv_path)
            except ConfigError as e:
                self.dotenv_error = e
        self.default_config = default_config
        # The files that were read and hold a credential value.
        self.files: list[Path] = []

    def _add(self, source: Source) -> None:
        self.look.sources.append(source)

    def holds(self, kind: str) -> bool:
        """True when a source below a profile holds any credential value."""
        if kind == "environment":
            return any(self.env.values())
        if kind == "dotenv":
            return any(self.dotenv.values())
        return self.default_config is not None

    def _use(self, values: dict[str, str | None], source: Source, name: str) -> None:
        """Use the values of a source, or stop when it lacks a key. The source is listed
        either way, with the keys it lacks when it is partial."""
        self.look.found = values
        missing = _missing(values)
        if source.fields:
            # A file that holds no credential key is listed as no source.
            self._add(
                Source(
                    source.kind,
                    source.name,
                    source.fields,
                    source.path,
                    used=not missing,
                    skipped="partial" if missing else None,
                    missing=missing,
                )
            )
        if missing:
            raise ConfigError(
                f"Missing credential keys in {name}: {_names_of(source.kind, missing)}",
                "partial_source",
                missing,
            )
        self.look.credentials = Credentials(
            **{k: values[k] or "" for k in _KEYS}, source=name, kind=source.kind
        )

    def rest(self, after: str | None) -> None:
        """List the sources below the one used that hold a value, as not used."""
        kinds = _LOWER if after is None else _LOWER[_LOWER.index(after) + 1 :]
        for kind in kinds:
            if not self.holds(kind):
                continue
            if kind == "environment":
                fields = tuple(k for k in _KEYS if self.env[k])
                self._add(Source(kind, ENVIRONMENT, fields, skipped="lower_priority"))
            elif kind == "dotenv":
                self.files.append(self.dotenv_path)
                fields = tuple(k for k in _KEYS if self.dotenv[k])
                path = self.dotenv_path.absolute()
                self._add(Source(kind, DOTENV, fields, path, skipped="lower_priority"))
            else:
                assert self.default_config is not None
                try:
                    data = read_config_object(self.default_config, "Config file")
                except ConfigError:
                    # A file below the source used is not read for the credential.
                    continue
                if _fields(data):
                    self.files.append(self.default_config)
                    self._add(
                        Source(
                            kind,
                            self.default_config.name,
                            _fields(data),
                            self.default_config.absolute(),
                            skipped="lower_priority",
                        )
                    )

    def _file(self, path: Path, kind: str, label: str, name: str) -> None:
        data = read_config_object(path, label)
        _note_unknown_keys(data, label)
        if _fields(data):
            self.files.append(path)
        values = {k: _text(data.get(k)) for k in _KEYS}
        self._use(values, Source(kind, name, _fields(data), path.absolute()), name)

    def profile(self, name: str, kind: str) -> None:
        self.look.profile = name
        path = profile_dir(name) / "config.json"
        missing_profile = ConfigError(
            f"Profile {name!r} was not found. Expected the file {path}. "
            "Create it with aa_auto_sdr --profile-add, or check the name.",
            "profile_not_found",
        )
        if not path.exists():
            raise missing_profile
        try:
            self._file(path, kind, f"Profile {name!r}", f"profile {name}")
        except ConfigError as e:
            if e.code == FILE_UNREADABLE and not path.exists():
                # The file went away after the check above.
                raise missing_profile from None
            raise
        finally:
            self.rest(None)

    def config(self, path: Path, kind: str) -> None:
        """A config file, from --config or the one in the working folder."""
        try:
            self._file(path, kind, "Config file", path.name)
        finally:
            if kind == "flag_config":
                self.rest(None)

    def environment(self) -> None:
        keys = [k for k in _KEYS if self.ahd[k] and self.plain[k] and self.ahd[k] != self.plain[k]]
        try:
            if keys:
                self.look.found = self.env
                self._add(
                    Source("environment", ENVIRONMENT, tuple(k for k in _KEYS if self.env[k]))
                )
                raise ConfigError(
                    f"{_names(keys, 'AHD_')} and {_names(keys)} are both set, with different "
                    "values. Unset one form of each, or give both the same value.",
                    "variable_forms_differ",
                )
            fields = tuple(k for k in _KEYS if self.env[k])
            self._use(self.env, Source("environment", ENVIRONMENT, fields), ENVIRONMENT)
        finally:
            self.rest("environment")

    def use_dotenv(self) -> None:
        self.files.append(self.dotenv_path)
        fields = tuple(k for k in _KEYS if self.dotenv[k])
        try:
            if self.dotenv_error is not None:
                raise self.dotenv_error
            self._use(
                self.dotenv,
                Source("dotenv", DOTENV, fields, self.dotenv_path.absolute()),
                f"the {DOTENV} file",
            )
        finally:
            self.rest("dotenv")


def _names_of(kind: str, keys: tuple[str, ...]) -> str:
    """The names of missing keys as the source spells them, e.g., SECRET (or AHD_SECRET) for
    the environment variables and SECRET for a .env file."""
    if kind == "environment":
        return ", ".join(f"{k.upper()} (or AHD_{k.upper()})" for k in keys)
    if kind == "dotenv":
        return _names(keys)
    return ", ".join(keys)


def _look_up(
    path: Path | None, profile: str | None, from_option: bool, profile_kind: str
) -> Lookup:
    finder = _Finder(None if from_option else path)
    look = finder.look
    try:
        if from_option:
            assert path is not None
            finder.config(Path(path), "flag_config")
        elif profile:
            finder.profile(profile, profile_kind)
        elif finder.holds("environment"):
            finder.environment()
        elif finder.dotenv_error is not None or finder.holds("dotenv"):
            finder.use_dotenv()
        elif path is not None:
            finder.config(Path(path), "default_config")
        else:
            raise ConfigError(NO_CREDENTIAL, "no_credential")
    except ConfigError as e:
        look.error = e
        look.credentials = None
    open_files = list(dict.fromkeys(str(p) for p in finder.files if others_can_read(p)))
    if open_files:
        look.warnings.append(
            Message(
                "file_readable_by_others",
                f"Other users of this computer can read {' and '.join(open_files)}. "
                f"Make the file private, e.g., with chmod 600 {open_files[0]}.",
            )
        )
    return look


def find(config: Path | None, profile_option: str | None = None) -> Lookup:
    """Look for the credential as a command does. It never raises for a credential problem:
    the result holds the credential or the error.

    config is the path of --config, and profile_option the name of --profile. --config wins
    over the AA_PROFILE variable. Without --config, the file ./config.json is the last source.
    """
    if config is not None and profile_option:
        return Lookup(
            profile=profile_option,
            error=ConfigError(
                PROFILE_AND_CONFIG.format(name=profile_option, where="--profile"),
                "profile_and_config_both_given",
            ),
        )
    if config is not None:
        return _look_up(config, None, True, "flag_config")
    name = chosen_profile(profile_option)
    path = Path("config.json") if Path("config.json").exists() else None
    kind = "flag_profile" if profile_option else "profile_variable"
    return _look_up(path, name, False, kind)


def load_credentials(
    path: Path | None, profile: str | None = None, *, from_option: bool = False
) -> Credentials:
    """The credential of the profile, else of the environment variables, else of the .env file
    in the working folder, else of the file at path. from_option is true when path came from
    --config, which then wins over every other source.
    """
    look = (
        _look_up(path, None, True, "flag_config")
        if from_option and path is not None
        else _look_up(path, profile, False, "flag_profile")
    )
    if look.error is not None:
        raise look.error
    assert look.credentials is not None
    return look.credentials


def load_profile(name: str) -> Credentials:
    """The credential of a profile. Kept for a program that imports it."""
    return load_credentials(None, name)


def check_report(look: Lookup, tool: str, version: str) -> dict[str, Any]:
    """The config check as data, in the shape adobe-credentials/v1/config-check. It holds no
    secret: the secret is true or false, and the client ID is masked."""
    creds = look.credentials
    found = (
        {k: getattr(creds, k) for k in _KEYS} if creds else {**dict.fromkeys(_KEYS), **look.found}
    )
    client_id = found["client_id"]
    problems = []
    if look.error is not None:
        problem: dict[str, Any] = {"code": look.error.code, "message": str(look.error)}
        if look.error.missing:
            problem["missing"] = list(look.error.missing)
        problems.append(problem)
    return {
        "schema": "adobe-credentials/v1/config-check",
        "tool": tool,
        "tool_version": version,
        "product": "aa",
        "ok": creds is not None,
        "profile": look.profile,
        "sources": [
            {
                "kind": s.kind,
                "name": s.name,
                "path": str(s.path) if s.path else None,
                "used": s.used,
                "fields": list(s.fields),
                "skipped": s.skipped,
                "missing": list(s.missing),
            }
            for s in look.sources
        ],
        "credential": {
            "org_id": found["org_id"],
            "client_id": mask_client_id(client_id) if client_id else None,
            "secret_set": bool(found["secret"]),
            "scopes": found["scopes"],
        },
        "problems": problems,
        "notices": [{"code": m.code, "message": m.text} for m in look.notices],
        "warnings": [{"code": m.code, "message": m.text} for m in look.warnings],
    }
