"""The `ahd` command line."""

from __future__ import annotations

import argparse
import errno
import io
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from contextlib import redirect_stdout, suppress
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO, cast

import duckdb
import requests

from ahd.alerts import (
    FORMATS,
    Rules,
    alerts_day,
    choose_runs,
    counts_line,
    only_new,
    read_alerts,
    run_age,
    write,
)
from ahd.api.auth import (
    NO_REPORT_SUITES,
    PRODUCT_ACCESS,
    SIGN_IN,
    SignInError,
    SignInUnavailable,
    failed_step,
)
from ahd.api.client import SIGN_IN_AGAIN, AdobeClient, ApiError
from ahd.catalog import CUSTOM_GROUPS
from ahd.config import (
    MASK,
    PROFILE_AND_CONFIG,
    ConfigError,
    Credentials,
    Lookup,
    OptionNameError,
    check_report,
    chosen_profile,
    error_line,
    find,
    notice_line,
    profile_dir,
)
from ahd.dates import RunWindow, today_in_zone
from ahd.fetch import (
    DEFAULT_WORKERS,
    DIST_NAME,
    RunOptions,
    add_pair,
    fetch_catalog,
    probe_anomaly,
    run_fetch,
    suite_name,
    suite_zone,
)
from ahd.fetch import _tool_version as tool_version
from ahd.lookup import (
    list_segments,
    list_suites,
    resolve_component,
    resolve_segment,
    resolve_suite,
)
from ahd.render.html import write_report
from ahd.store import SchemaVersionError, Store, StoreError
from ahd.summary import (
    ANOMALY_METHODS,
    DEFAULT_ANOMALY_METHOD,
    DEFAULT_CHANGE_ALERT,
    DEFAULT_SENSITIVITY,
    DEFAULT_SPIKE_ALERT,
    DROP_CAUSE,
    SENSITIVITIES,
    build_view,
    component_drops,
    duration_text,
)
from ahd.text import inert
from ahd.transfer import export_runs, import_runs

DEFAULT_DB = "./data/ahd.duckdb"
PROFILE_DB = "ahd.duckdb"
DEFAULT_OUT = "./reports/"
EXIT_CODES = {"ok": 0, "failed": 1, "partial": 3}
# The usual exit code after Ctrl-C: 128 plus the signal number of SIGINT.
EXIT_STOPPED = 130
# The program that reads the output closed it early, e.g., head. 128 plus the signal number of
# SIGPIPE, as a shell gives a program that this signal stops.
EXIT_PIPE_CLOSED = 141
# ahd alerts found no alerts. It exits with 0 when it printed alerts, so that a scheduled job can
# send them with "ahd alerts ... && send". 1 is an error and 2 a wrong option, as for every
# command, and 3 is a partial run.
EXIT_NO_ALERTS = 4
# ahd check found limited access or could not run a check, or ahd check or ahd suites found no
# report suites. These are results, not wrong options, so they do not use 2, which argparse and
# the Adobe credentials standard use for a usage error. Version 0.1.22 used 2 for them.
EXIT_LIMITED_ACCESS = 5
STOPPED = (
    "Stopped by Ctrl-C. A run that ahd run had started is marked failed. A pair that ahd "
    "individual was adding is removed."
)

OUT_HELP = f"The folder for the HTML report (default {DEFAULT_OUT})."
RSID_HELP = "A report suite ID or name. Run ahd suites to list them."
DIMENSION_HELP = (
    "The dimension for the Individual Component Summary: a full ID (variables/evar17), a "
    "short ID (evar17) or a name (Internal Search Term)."
)
METRIC_HELP = (
    "The metric for the Individual Component Summary: a full ID (metrics/cartadditions), a "
    "short ID (cartadditions) or a name (Cart Additions)."
)

# The help of --profile. Commands that sign in use the credential of the profile, and commands
# that read or write runs use its database. run and individual use both.
PROFILE_HELP = (
    "The profile in ~/.aa/orgs/NAME, the one aa_auto_sdr uses. A command that signs in uses "
    "its credential, config.json. A command that reads or writes runs uses its database, "
    "ahd.duckdb, unless --db names another. Defaults to the AA_PROFILE variable."
)
PROFILE_CREDENTIAL_HELP = (
    "Use the credential in ~/.aa/orgs/NAME/config.json, the profile aa_auto_sdr uses. "
    "Defaults to the AA_PROFILE variable."
)
PROFILE_BOTH_HELP = (
    "Use the credential in ~/.aa/orgs/NAME/config.json, the profile aa_auto_sdr uses, and "
    "the database ahd.duckdb in the same folder. --db wins over the database. Defaults to the "
    "AA_PROFILE variable."
)
PROFILE_DATABASE_HELP = (
    "Use the database of this profile, ~/.aa/orgs/NAME/ahd.duckdb. --db wins over it. "
    "Defaults to the AA_PROFILE variable."
)

# The formats of ahd config and ahd check.
CHECK_FORMATS = ("text", "json")
CHECK_FORMAT_HELP = "text for a person (default), or json for a program."

SEGMENT_WITH_RUN = (
    "--segment works only with --rsid or --all-suites. The run that --run names already has "
    "its segment."
)
NO_SELECTION = "Say which runs to delete with --run N or --before YYYY-MM-DD."

# The start of the message of the product access result after a failed second sign-in.
SIGN_IN_AGAIN_FAILED = "The tool could not sign in again during the checks."

ACCESS_FIX = (
    "Fix: in the Adobe Admin Console, add the OAuth Server-to-Server credential's technical "
    "account to an Adobe Analytics product profile that includes this report suite's metrics "
    'and dimensions and the Report Suite Tools item "Anomaly Detection". Changes in the Admin '
    "Console can take a while to reach Analytics, so wait a little and run this check again."
)

SENSITIVITY_NEEDS_LOCAL = (
    "--anomaly-sensitivity works only with a local anomaly method, e.g., --anomaly-method "
    "weekday-median. The adobe method uses the expected range that Adobe returned, which ahd "
    "does not change."
)

# The variables that set --anomaly-method and --anomaly-sensitivity when the option is not
# given, so that a scheduled job sets them once for ahd run and for send_alerts.py.
METHOD_ENV = "AHD_ANOMALY_METHOD"
SENSITIVITY_ENV = "AHD_ANOMALY_SENSITIVITY"


def _path(text: str) -> Path:
    """An argparse type for a path. A ~ at the start is the home folder, also when the shell
    did not expand it, e.g., in quotes or in a scheduled job."""
    return Path(text).expanduser()


def _day(text: str) -> date:
    """An argparse type for a date as YYYY-MM-DD. date.fromisoformat alone also takes other
    forms, e.g., 20261101 and 2026-W45-1."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise argparse.ArgumentTypeError(f"{text!r} is not a date in the form YYYY-MM-DD.")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a date in the form YYYY-MM-DD."
        ) from None


def _run_date(text: str) -> date:
    """An argparse type for --date: a date as YYYY-MM-DD whose 92 trend days are real dates."""
    day = _day(text)
    try:
        RunWindow.for_today(day)
    except OverflowError:
        raise argparse.ArgumentTypeError(
            f"{text!r} is too early or too late. A run reads the 91 days before the date."
        ) from None
    return day


def _percent_share(high: int) -> Callable[[str], float]:
    """An argparse type for a percent above 0 and up to high, e.g., 30 or 27.5. It gives the
    share, e.g., 0.275, as the float that the share written as a decimal gives, so a percent
    from a share that the email script got is exactly that share again."""

    def parse(text: str) -> float:
        if re.fullmatch(r"\d+(\.\d+)?", text) and 0 < Decimal(text) <= high:
            return float(f"{text}e-2")
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a percent above 0 and up to {high}, e.g., 30 or 27.5."
        )

    return parse


def _whole_number(low: int, high: int) -> Callable[[str], int]:
    """An argparse type for a whole number from low to high."""

    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            value = low - 1
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(
                f"{text!r} is not a whole number from {low} to {high}."
            )
        return value

    return parse


class _UsageWithoutVersion(argparse.HelpFormatter):
    """The help of ahd. Its usage line leaves out --version, so the usage that ahd prints, e.g.,
    after ahd with no command, stays as it was before the option. The help lists --version.
    """

    def add_usage(self, usage, actions, groups, prefix=None):
        shown = [a for a in actions if "--version" not in a.option_strings]
        super().add_usage(usage, shown, groups, prefix)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ahd",
        description="Analytics Health Dashboard as one HTML file.",
        formatter_class=_UsageWithoutVersion,
    )
    p.add_argument("--verbose", action="store_true", help="Log debug detail to stderr.")
    p.add_argument("--profile", dest="top_profile", metavar="NAME", help=PROFILE_HELP)
    p.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {tool_version()}",
        help="Print the version of ahd and exit.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    def common(
        sp: argparse.ArgumentParser,
        config: bool = True,
        db: bool = True,
        profile_help: str = PROFILE_DATABASE_HELP,
    ) -> None:
        sp.add_argument("--profile", metavar="NAME", help=profile_help)
        if config:
            sp.add_argument(
                "--config", type=_path, help="Path to config.json (default ./config.json)."
            )
        if db:
            sp.add_argument(
                "--db",
                type=_path,
                help=f"DuckDB file (default {DEFAULT_DB}, or ahd.duckdb in the profile folder).",
            )

    def signin(sp: argparse.ArgumentParser, profile_help: str = PROFILE_CREDENTIAL_HELP) -> None:
        common(sp, db=False, profile_help=profile_help)
        sp.add_argument(
            "--company",
            metavar="ID_OR_NAME",
            help="The login company to use, by global company ID or name. Needed only when "
            "the credential sees more than one.",
        )

    def change_alert(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--change-alert",
            type=int,
            default=round(DEFAULT_CHANGE_ALERT * 100),
            choices=range(10, 101, 5),
            metavar="PERCENT",
            help="Start the report's drop slider here: flag drops larger than this percent "
            "below the usual value, and show down arrows for them. 10 to 100, in steps of 5 "
            "(default 30).",
        )
        sp.add_argument(
            "--spike-alert",
            type=int,
            default=round(DEFAULT_SPIKE_ALERT * 100),
            choices=range(10, 201, 10),
            metavar="PERCENT",
            help="Start the report's spike slider here: flag rises larger than this percent "
            "above the usual value, and show up arrows for them. 10 to 200, in steps of 10 "
            "(default 50).",
        )
        anomaly(sp)

    def anomaly(sp: argparse.ArgumentParser) -> None:
        # No default here, so that _choose_anomaly can tell an option from a variable.
        sp.add_argument(
            "--anomaly-method",
            choices=ANOMALY_METHODS,
            help="How the report finds unusual values. adobe uses the expected range that "
            "Adobe's anomaly detection returned. The other methods compute the range from the "
            f"run's own daily values. Defaults to the {METHOD_ENV} variable, else "
            f"{DEFAULT_ANOMALY_METHOD}.",
        )
        sp.add_argument(
            "--anomaly-sensitivity",
            choices=SENSITIVITIES,
            help="How wide the expected range of a local anomaly method is. low widens it, so "
            "fewer values are flagged, and high narrows it, so more values are flagged. It does "
            f"not apply to adobe. Defaults to the {SENSITIVITY_ENV} variable, else "
            f"{DEFAULT_SENSITIVITY}.",
        )

    check = sub.add_parser("check", help="Sign in and check what this credential can see.")
    signin(check)
    check.add_argument("--rsid", help=RSID_HELP)
    check.add_argument(
        "--format",
        choices=CHECK_FORMATS,
        default="text",
        help=CHECK_FORMAT_HELP + " The JSON holds the result of the sign-in and the result of "
        "the call to Analytics, each with its own code.",
    )

    config = sub.add_parser(
        "config",
        help="Show where the credential comes from, and what is wrong with it. No API calls.",
    )
    common(config, db=False, profile_help=PROFILE_CREDENTIAL_HELP)
    config.add_argument("--format", choices=CHECK_FORMATS, default="text", help=CHECK_FORMAT_HELP)

    suites = sub.add_parser("suites", help="List the report suites this credential can see.")
    signin(suites)

    segments = sub.add_parser("segments", help="List the segments you can use with a suite.")
    signin(segments)
    segments.add_argument("--rsid", required=True, help=RSID_HELP)

    run = sub.add_parser("run", help="Fetch data and write the HTML report.")
    signin(run, PROFILE_BOTH_HELP)
    run.add_argument(
        "--db",
        type=_path,
        help=f"DuckDB file (default {DEFAULT_DB}, or ahd.duckdb in the profile folder).",
    )
    which = run.add_mutually_exclusive_group(required=True)
    which.add_argument(
        "--rsid",
        action="append",
        help=RSID_HELP + " Give it more than once to check several suites.",
    )
    which.add_argument(
        "--all-suites",
        action="store_true",
        help="Check every report suite this credential can see.",
    )
    run.add_argument("--segment", help="A segment ID or name, to filter every request.")
    run.add_argument(
        "--date",
        type=_run_date,
        help="Use this date as today (YYYY-MM-DD). It cannot be after today in the suite's time zone.",
    )
    # None says the option was not given, so _pair_component may fall back to the default.
    run.add_argument("--dimension", help=DIMENSION_HELP + " Default: Page.")
    run.add_argument("--metric", help=METRIC_HELP + " Default: Occurrences.")
    run.add_argument(
        "--batch-size",
        type=_whole_number(1, 100),
        default=20,
        help="Columns per trend request, 1 to 100 (default 20).",
    )
    run.add_argument(
        "--workers",
        type=_whole_number(1, 16),
        default=DEFAULT_WORKERS,
        help=f"Requests that run at the same time, 1 to 16 (default {DEFAULT_WORKERS}).",
    )
    run.add_argument("--out", type=_path, default=Path(DEFAULT_OUT), help=OUT_HELP)
    change_alert(run)

    individual = sub.add_parser(
        "individual",
        help="Add a dimension by metric pair to a stored run's Individual Component Summary.",
    )
    signin(individual, PROFILE_BOTH_HELP)
    individual.add_argument(
        "--db",
        type=_path,
        help=f"DuckDB file (default {DEFAULT_DB}, or ahd.duckdb in the profile folder).",
    )
    individual.add_argument("--run", type=int, required=True, help="The stored run to add to.")
    individual.add_argument("--dimension", required=True, help=DIMENSION_HELP)
    individual.add_argument("--metric", required=True, help=METRIC_HELP)
    individual.add_argument("--out", type=_path, default=Path(DEFAULT_OUT), help=OUT_HELP)
    change_alert(individual)

    render = sub.add_parser("render", help="Write the HTML from a stored run. No API calls.")
    common(render, config=False)
    render.add_argument("--run", type=int, required=True, help="The stored run to rebuild.")
    render.add_argument("--out", type=_path, default=Path(DEFAULT_OUT), help=OUT_HELP)
    change_alert(render)

    alerts = sub.add_parser(
        "alerts",
        help="Print the alerts of stored runs as text, JSON or CSV. No API calls.",
    )
    common(alerts, config=False)
    pick = alerts.add_mutually_exclusive_group(required=True)
    pick.add_argument("--run", type=int, help="The stored run whose alerts to print.")
    pick.add_argument(
        "--rsid",
        action="append",
        metavar="RSID",
        help="A report suite ID, as ahd runs lists it. Prints the alerts of its latest run that "
        "ended ok or partial. Give it more than once for several suites.",
    )
    pick.add_argument(
        "--all-suites",
        action="store_true",
        help="The latest run that ended ok or partial of every suite in the database.",
    )
    alerts.add_argument(
        "--segment",
        metavar="ID",
        help="With --rsid or --all-suites: use the latest runs with this segment ID. Without "
        "it, the runs without a segment.",
    )
    alerts.add_argument(
        "--format",
        choices=FORMATS,
        default="text",
        help="text for a person or an email (default), json or csv for a program.",
    )
    alerts.add_argument(
        "--every-alert",
        action="store_true",
        help="In the text, list every alert of a suite-wide event, not only its first 5. JSON "
        "and CSV always hold every alert.",
    )
    alerts.add_argument(
        "--change-alert",
        dest="threshold",
        type=_percent_share(100),
        default=DEFAULT_CHANGE_ALERT,
        metavar="PERCENT",
        help="A large drop is more than this percent below the weekday average. Above 0 and up "
        "to 100, e.g., 30 or 27.5 (default 30).",
    )
    alerts.add_argument(
        "--spike-alert",
        dest="spike_threshold",
        type=_percent_share(200),
        default=DEFAULT_SPIKE_ALERT,
        metavar="PERCENT",
        help="A large spike is more than this percent above the weekday average. Above 0 and "
        "up to 200 (default 50).",
    )
    alerts.add_argument(
        "--new-only",
        action="store_true",
        help="List only the alerts that are new on the day. Each suite-wide event keeps its line.",
    )
    alerts.add_argument(
        "--date",
        type=_day,
        help="Check the runs as if today were this date (YYYY-MM-DD) in the time zone of each "
        "suite. A run is old when its alerts are for a day before yesterday. Default: today.",
    )
    anomaly(alerts)

    runs = sub.add_parser("runs", help="List stored runs.")
    common(runs, config=False)

    prune = sub.add_parser("prune", help="Delete stored runs from the DuckDB file.")
    common(prune, config=False)
    prune.add_argument(
        "--run", type=int, action="append", default=[], metavar="N", help="A run number to delete."
    )
    prune.add_argument(
        "--before", type=_day, metavar="YYYY-MM-DD", help="Delete runs dated before."
    )
    prune.add_argument("--yes", action="store_true", help="Delete without asking first.")
    prune.add_argument(
        "--force", action="store_true", help='Also delete runs still marked "running".'
    )

    export = sub.add_parser(
        "export", help="Write the stored runs to a folder of Parquet files, e.g., as a backup."
    )
    common(export, config=False)
    export.add_argument(
        "--out", type=_path, required=True, help="A new or an empty folder for the files."
    )

    imp = sub.add_parser(
        "import",
        help="Copy the runs of another ahd database, or of an export folder, into this one.",
    )
    common(imp, config=False)
    imp.add_argument(
        "source", type=_path, help="An ahd DuckDB file, or a folder that ahd export wrote."
    )
    for sp in sub.choices.values():
        # A wrong combination of options stops with exit code 2 and the usage of the command,
        # as argparse does for a wrong option. See _check_options.
        sp.set_defaults(usage_error=sp.error)
    return p


def _profile(args: argparse.Namespace) -> str | None:
    return chosen_profile(getattr(args, "profile", None) or args.top_profile)


def _db_path(args: argparse.Namespace) -> Path:
    """--db wins. Else ahd.duckdb in the profile folder, else ./data/ahd.duckdb."""
    if args.db is not None:
        return args.db
    name = _profile(args)
    if not name:
        return Path(DEFAULT_DB)
    folder = profile_dir(name)
    if not folder.is_dir():
        # Never create a folder that aa_auto_sdr would then list as a profile.
        raise ConfigError(
            f"Profile {name!r} was not found. Expected the folder {folder}.", "profile_not_found"
        )
    return folder / PROFILE_DB


def _check_options(args: argparse.Namespace) -> None:
    """Stop with exit code 2 and the usage of the command when its options do not go together.
    Only the command line counts here. A conflict with a variable, e.g., AA_PROFILE, is found
    later and exits with 1, as other configuration problems do."""
    profile = getattr(args, "profile", None) or args.top_profile
    if getattr(args, "config", None) is not None and profile and args.command != "config":
        # A profile always wins, so --config would be ignored without a word. ahd config
        # reports the two options as a problem instead, as it does for every other problem.
        message = PROFILE_AND_CONFIG.format(name=profile, where="--profile")
        _print_error_line(ConfigError(message, "profile_and_config_both_given"))
        args.usage_error(message)
    if args.command == "alerts" and args.run is not None and args.segment is not None:
        args.usage_error(SEGMENT_WITH_RUN)
    if args.command == "prune" and not args.run and args.before is None:
        args.usage_error(NO_SELECTION)


def _print_error_line(error: ConfigError) -> None:
    """Print "Error [code]: message" on stderr for an error that stops the credential lookup."""
    print(error_line(error), file=sys.stderr)


def _find(args: argparse.Namespace) -> Lookup:
    """Look for the credential of the command."""
    return find(args.config, getattr(args, "profile", None) or args.top_profile)


def _credentials(args: argparse.Namespace) -> Credentials:
    """The credential of the command. Each notice and warning of the lookup is one line on
    stderr, so that it never mixes with the output of the command."""
    look = _find(args)
    if look.error is not None:
        # _check_options already stopped --profile with --config, so a profile here that came
        # with --config is from AA_PROFILE.
        raise look.error
    # The standard gives the form "Notice [code]: message" and none for a warning, so a
    # warning keeps its form.
    for warning in look.warnings:
        print(f"Warning ({warning.code}): {warning.text}", file=sys.stderr)
    for notice in look.notices:
        print(notice_line(notice), file=sys.stderr)
    assert look.credentials is not None
    return look.credentials


def _connect(
    args: argparse.Namespace,
    factory: Callable[..., Any],
    creds: Credentials | None = None,
    say: Callable[[str], None] = print,
) -> Any:
    """Sign in. say prints the lines for a person, which ahd check --format json keeps."""
    creds = creds or _credentials(args)
    company = getattr(args, "company", None)
    client = factory(creds, company_id=company) if company else factory(creds)
    # Only the name of the source, never a value from it.
    say(f"Signed in using {creds.source}")
    matches = getattr(client, "company_matches", 1)
    if company and matches > 1:
        # The standard asks for a usage error here. Until 0.2.0 the first match is used, as
        # before, so the warning goes to stderr and changes neither the output nor the code.
        used = getattr(client, "company_name", "") or "(no name)"
        print(
            f"Warning: --company {inert(company)!r} matches {matches} login companies. Using "
            f"{inert(used)} ({inert(client.company_id)}). Give the global company ID to choose "
            "another.",
            file=sys.stderr,
        )
    count = getattr(client, "companies", 1)
    if count > 1 and not company:
        name = getattr(client, "company_name", "") or "(no name)"
        say(
            f"This credential sees {count} login companies. Using {inert(name)} "
            f"({inert(client.company_id)}). Choose another with --company."
        )
    return client


def _config(args: argparse.Namespace) -> int:
    """Print how the tool finds the credential. It makes no call to Adobe."""
    look = _find(args)
    report = check_report(look, DIST_NAME, tool_version())
    if look.error is not None:
        # The output reports the problem too. The line on stderr is for a program that runs ahd
        # and reads only its stderr.
        _print_error_line(look.error)
    if args.format == "json":
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
    found = report["credential"]
    used = [s for s in look.sources if s.used]
    print(f"Credential: {'found' if report['ok'] else 'not found'}")
    if look.credentials is not None:
        print(f"Source: {look.credentials.source}")
    if look.profile:
        print(f"Profile: {look.profile}")
    for source in used:
        if source.path:
            print(f"File: {source.path}")
    print(f"Organization ID: {found['org_id'] or 'not set'}")
    print(f"Client ID: {found['client_id'] or 'not set'}")
    print(f"Secret: {MASK if found['secret_set'] else 'not set'}")
    print(f"Scopes: {found['scopes'] or 'not set'}")
    skipped = [s for s in look.sources if not s.used]
    if skipped:
        print("Sources that were not used:")
    for source in skipped:
        where = f" ({source.path})" if source.path else ""
        if source.skipped == "partial":
            why = f"it lacks {', '.join(source.missing)}"
        else:
            why = "another source is used first"
        print(f"  {source.name}{where}: {why}. It holds {', '.join(source.fields)}.")
    for label, entries in (
        ("Problem", report["problems"]),
        ("Warning", report["warnings"]),
        ("Notice", report["notices"]),
    ):
        for entry in entries:
            print(f"{label} ({entry['code']}): {entry['message']}")
    return 0 if report["ok"] else 1


def _print_table(rows: list[dict], empty: str) -> None:
    if not rows:
        print(empty)
        return
    # Names and IDs come from Adobe, so each passes through inert() before it is printed.
    table = [(inert(r["id"]), inert(r["name"])) for r in rows]
    width = max(len(i) for i, _name in table)
    print(f"{'ID':<{width}}  Name")
    for i, name in table:
        print(f"{i:<{width}}  {name}")


def _suites(args: argparse.Namespace, factory: Callable[..., Any]) -> int:
    client = _connect(args, factory)
    rows = list_suites(client)
    _print_table(rows, NO_REPORT_SUITES)
    return 0 if rows else EXIT_LIMITED_ACCESS


def _segments(args: argparse.Namespace, factory: Callable[..., Any]) -> int:
    client = _connect(args, factory)
    rsid = resolve_suite(client, args.rsid)
    _print_table(list_segments(client, rsid), "No segments are available for this report suite.")
    return 0


class _Progress:
    """Status lines on stderr. On a terminal each line replaces the one before."""

    def __init__(self, stream: Any = None) -> None:
        self.stream = stream or sys.stderr
        self.live = bool(getattr(self.stream, "isatty", lambda: False)())
        self.width = 0

    def __call__(self, message: str) -> None:
        if self.live:
            self.stream.write("\r" + message.ljust(self.width))
            self.width = len(message)
        else:
            self.stream.write(message + "\n")
        self.stream.flush()

    def done(self) -> None:
        if self.live and self.width:
            self.stream.write("\r" + " " * self.width + "\r")
            self.stream.flush()


def _step(ok: bool | None, code: str | None = None, message: str | None = None) -> dict:
    """One result of the live test. ok is None when the step did not run."""
    return {"ok": ok, "code": code, "message": message}


def _check_json(args: argparse.Namespace, factory: Callable[..., Any]) -> int:
    """ahd check as JSON, in the shape adobe-credentials/v1/live-test.

    The sign-in and the call to Analytics that finds the login company are two results, because
    one can work while the other fails. details holds the lines that the text format prints
    after the sign-in. The exit code is that of the text format, and "ok" is true only when the
    exit code is 0. When a later check fails, the product access result says so:

    - no_product_access when the credential sees too little, e.g., no report suites, or when
      Analytics answered HTTP 401 or 403
    - product_check_failed when Analytics answered with another error, see _product_code
    - unreachable when no answer came, e.g., after a network error

    When the client signs in again during the checks and that sign-in fails, the message says
    so and gives the reason.
    """
    creds = _credentials(args)
    lines: list[str] = []
    steps = {SIGN_IN: _step(None), PRODUCT_ACCESS: _step(None)}
    code = 1
    try:
        client = _connect(args, factory, creds, lines.append)
    except (SignInError, requests.RequestException) as e:
        failed = failed_step(e)
        if failed == PRODUCT_ACCESS:
            steps[SIGN_IN] = _step(True)
        if isinstance(e, SignInError):
            # Adobe's own words only for a failure that the tool has no name for, after the
            # HTTP status of the answer.
            text = str(e)
            if e.code == "sign_in_failed" and e.adobe_text:
                text = e.adobe_text
                if e.status is not None:
                    text = f"Adobe answered HTTP {e.status}: {text}"
            steps[failed] = _step(False, e.code, text)
        else:
            text = _error_text(e)
            steps[failed] = _step(False, "unreachable", text[0].upper() + text[1:])
    else:
        steps = {SIGN_IN: _step(True), PRODUCT_ACCESS: _step(True)}
        out = io.StringIO()
        access = ACCESS_UNTESTED
        # The error that stopped the checks, or the error of a check that could not run.
        errors: list[BaseException] = []
        stopped = False
        try:
            with redirect_stdout(out):
                access = _access(args, client, errors)
        except OptionNameError:
            raise
        except (ConfigError, ApiError, SignInError, requests.RequestException) as e:
            out.write(f"Error: {_error_text(e)}\n")
            errors.append(e)
            stopped = True
        else:
            code = ACCESS_EXIT[access]
        lines += out.getvalue().splitlines()
        if access != ACCESS_OK:
            # The last line says what is wrong: the fix, or the error.
            message = lines[-1].removeprefix("Error: ")
            if access == ACCESS_MISSING:
                failed_code = "no_product_access"
            else:
                # The checks stopped at an error, or a check could not run and left an error.
                error = errors[-1]
                failed_code = _product_code(error)
                if not stopped and isinstance(error, ApiError):
                    # The line of the anomaly test names only the type of the error.
                    message = (
                        "Anomaly detection could not be tested, because Analytics answered HTTP "
                        f"{error.status}. {message}"
                    )
                if failed_code == "no_product_access":
                    message = f"{message} {ACCESS_FIX}"
                if SIGN_IN_AGAIN in getattr(error, "__notes__", ()):
                    reason = _error_text(error)
                    message = f"{SIGN_IN_AGAIN_FAILED} {reason[0].upper()}{reason[1:]}"
            steps[PRODUCT_ACCESS] = _step(False, failed_code, message)
    report = {
        "schema": "adobe-credentials/v1/live-test",
        "tool": DIST_NAME,
        "tool_version": tool_version(),
        "product": "aa",
        "ok": all(step["ok"] for step in steps.values()),
        "source": {"kind": creds.kind, "name": creds.source},
        **steps,
        "details": lines,
    }
    print(json.dumps(report, indent=2))
    return code


def _check(args: argparse.Namespace, factory: Callable[..., Any]) -> int:
    """ahd check. A name in --rsid or --company that matches nothing that the credential can
    see, or more than one thing, is a usage error with exit code 2. It is not a result of the
    live test, so ahd check --format json prints no JSON for it. Limited access, a check that
    could not run and no report suites are results, with EXIT_LIMITED_ACCESS."""
    try:
        if args.format == "json":
            return _check_json(args, factory)
        return _check_access(args, _connect(args, factory))
    except OptionNameError as e:
        # usage_error prints the usage of the command and the message, and exits with 2.
        return args.usage_error(str(e))


# What _access found: every check passed, the credential sees too little, or a check did not run.
ACCESS_OK = "ok"
ACCESS_MISSING = "missing"
ACCESS_UNTESTED = "untested"
ACCESS_EXIT = {
    ACCESS_OK: 0,
    ACCESS_MISSING: EXIT_LIMITED_ACCESS,
    ACCESS_UNTESTED: EXIT_LIMITED_ACCESS,
}


def _product_code(error: BaseException) -> str:
    """The code of the product access result for an error of a check after the sign-in.

    An answer of Analytics with HTTP 401 or 403 means that the credential has no access. Any
    other error answer, e.g., HTTP 503 after the tries of the client or an answer that the tool
    could not read, shows neither access nor missing access. Without an answer, e.g., after a
    network error, Analytics was not reached.

    A SignInError here comes from a sign-in that the client made again, e.g., after HTTP 401.
    The first sign-in worked, so it does not show missing access. It is unreachable when the
    sign-in step would say so for the same answer, e.g., one that did not come from Adobe.
    """
    if isinstance(error, ApiError):
        return "no_product_access" if error.status in (401, 403) else "product_check_failed"
    if isinstance(error, SignInError):
        return "unreachable" if error.code == "unreachable" else "product_check_failed"
    return "unreachable"


def _check_access(args: argparse.Namespace, client: Any) -> int:
    """The exit code of ahd check after the sign-in."""
    return ACCESS_EXIT[_access(args, client)]


def _access(
    args: argparse.Namespace, client: Any, errors: list[BaseException] | None = None
) -> str:
    """What the credential can see, after the sign-in. Prints one line for each finding.

    errors gets the error of each check that could not run.
    """
    if args.rsid:
        args.rsid = resolve_suite(client, args.rsid)
    if not args.rsid:
        # list_suites reads every page, so a company with over 1,000 suites is counted in full.
        count = len(list_suites(client))
        print(f"Company ID: {inert(client.company_id)}")
        print(f"Report suites visible: {count}")
        if count == 0:
            print(NO_REPORT_SUITES)
            return ACCESS_MISSING
        return ACCESS_OK
    catalog, suite = fetch_catalog(client, args.rsid)
    counts = {g: sum(1 for c in catalog if c.group == g) for g in CUSTOM_GROUPS}
    print(f"Report suite: {inert(suite_name(suite, args.rsid))}")
    print(f"Custom events: {counts['custom_events']}")
    print(f"Custom eVars: {counts['custom_evars']}")
    print(f"Custom props: {counts['custom_props']}")
    ok = True
    untested = False
    if not any(counts.values()):
        ok = False
        print("No custom events, eVars or props are visible to this credential.")
    window = RunWindow.for_today(today_in_zone(suite_zone(suite), datetime.now(UTC)))
    if catalog:
        try:
            allowed = probe_anomaly(client, args.rsid, window, catalog[0].column)
        except (ApiError, SignInUnavailable, requests.RequestException) as e:
            # Only the exception type: messages can carry URLs.
            print(f"Anomaly detection: could not be tested ({type(e).__name__})")
            untested = True
            if errors is not None:
                errors.append(e)
        else:
            print(f"Anomaly detection: {'allowed' if allowed else 'not allowed'}")
            if not allowed:
                ok = False
    else:
        print("Anomaly detection: not tested (no components to test with)")
    if not ok:
        print(ACCESS_FIX)
        return ACCESS_MISSING
    if untested:
        print("Not every check could be run. Wait a little and run this check again.")
        return ACCESS_UNTESTED
    print("All checks passed.")
    return ACCESS_OK


# The order of the statuses from best to worst, for the exit code of a run of several suites.
WORST_LAST = ("ok", "partial", "failed")


def _suites_to_run(args: argparse.Namespace, client: Any) -> list[str]:
    """The suite IDs to check, in the order given, each once."""
    suites = list_suites(client)
    if args.all_suites:
        if not suites:
            raise ConfigError(NO_REPORT_SUITES)
        return [r["id"] for r in suites]
    out: list[str] = []
    for value in args.rsid:
        rsid = resolve_suite(client, value, suites)
        if rsid not in out:
            out.append(rsid)
    return out


def _error_text(e: BaseException) -> str:
    """The one line that ahd prints for an error. A network error shows only its type."""
    if isinstance(e, requests.RequestException):
        return f"the request failed with a network error ({type(e).__name__})."
    if isinstance(e, duckdb.Error):
        # DuckDB's own first line says what went wrong, e.g., that the disk is full.
        first = (str(e).splitlines() or [""])[0]
        return f"the database could not be read or written ({type(e).__name__}). {first}".strip()
    return str(e)


def _alert_line(
    store: Store,
    run_id: int,
    threshold: float,
    spike: float,
    method: str = DEFAULT_ANOMALY_METHOD,
    sensitivity: str = DEFAULT_SENSITIVITY,
) -> str:
    """For example "Alerts for 2026-11-07: 2 unusual values, 1 large drop, 0 large spikes,
    0 drops to zero". method is the anomaly method that finds the unusual values, and
    sensitivity sets the width of its range."""
    counts = dict(
        store.con.execute(
            "SELECT alert, count(*) FROM alerts(?, threshold := ?, spike_threshold := ?, "
            "method := ?, sensitivity := ?) GROUP BY alert",
            [run_id, threshold, spike, method, sensitivity],
        ).fetchall()
    )
    return counts_line(alerts_day(store.get_run(run_id)), counts)


def _shell_word(text: str) -> str:
    """The text as one word for the shell of this system, quoted only when it needs it."""
    if os.name == "nt":
        return subprocess.list2cmdline([text])
    return shlex.quote(text)


def _render_command(args: argparse.Namespace, run_id: int) -> str:
    """The ahd render command for the run, with the --db or the profile that chose the file, so
    that it reads the same database."""
    words = ["ahd", "render", "--run", str(run_id)]
    if args.db is not None:
        words += ["--db", _shell_word(str(args.db))]
    elif profile := _profile(args):
        words += ["--profile", _shell_word(profile)]
    return " ".join(words)


def _write(view: dict[str, Any], args: argparse.Namespace) -> Path:
    """Write the report to --out. A file system error becomes a plain ConfigError that names the
    fix."""
    out = args.out
    run_id = view["run"]["id"]
    try:
        # The page suggests the same command to write the report with a local method.
        return write_report(view, out, _render_command(args, run_id))
    except OSError as e:
        raise ConfigError(
            f"The report could not be written to {out} ({e.strerror or type(e).__name__}). "
            "Choose another folder with --out, or fix this one. "
            f"Run {run_id} is stored. Then run {_render_command(args, run_id)} to write the "
            "report."
        ) from None


# The first pair of ahd run when --dimension or --metric is not given: Page by Occurrences.
# The value is looked up first. The component is used when the suite does not list it.
DEFAULT_PAIR: dict[str, tuple[str, dict[str, str | None]]] = {
    "dimension": ("page", {"id": "variables/page", "name": "Page", "type": None}),
    "metric": ("occurrences", {"id": "metrics/occurrences", "name": "Occurrences", "type": "int"}),
}


def _pair_component(client: Any, rsid: str, kind: str, value: str | None) -> dict:
    """The dimension or metric of the first pair of ahd run.

    A value the user gave must be in the suite. Without one, the default is used also when the
    suite does not list it, e.g., for a credential that cannot see Page. The pair then records an
    issue, and the components are still checked.
    """
    if value is not None:
        return resolve_component(client, rsid, kind, value)
    default, component = DEFAULT_PAIR[kind]
    try:
        return resolve_component(client, rsid, kind, default)
    except ConfigError:
        return dict(component)


def _run_suite(args: argparse.Namespace, client: Any, store: Store, rsid: str) -> str:
    """Check one suite, write its report and print its result. Returns the run's status."""
    segment = resolve_segment(client, rsid, args.segment) if args.segment else None
    dim = _pair_component(client, rsid, "dimension", args.dimension)
    met = _pair_component(client, rsid, "metric", args.metric)
    opts = RunOptions(
        rsid=rsid,
        segment_id=segment,
        today=args.date,
        dimension=dim["id"],
        metric=met["id"],
        dimension_name=dim["name"],
        metric_name=met["name"],
        metric_type=met["type"],
        batch_size=args.batch_size,
        workers=args.workers,
    )
    progress = _Progress()
    try:
        run_id = run_fetch(client, store, opts, progress=progress)
    finally:
        progress.done()
    status = store.get_run(run_id)["status"]
    threshold = args.change_alert / 100
    spike = args.spike_alert / 100
    anomaly = {"method": args.anomaly_method, "sensitivity": args.anomaly_sensitivity}
    path = _write(build_view(store, run_id, threshold, spike, **anomaly), args)
    print(path)
    print(f"Run {run_id} for {inert(rsid)} finished with status: {status}")
    if status != "failed":
        print(_alert_line(store, run_id, threshold, spike, **anomaly))
    drops = component_drops(store, run_id)
    if drops:
        print("Warning: this run sees fewer components than the run before it.")
        for d in drops:
            print(f"  {d['message']}")
        print(DROP_CAUSE)
    return status


def _new_parts(path: Path) -> list[Path]:
    """The file and the folders above it that do not exist yet, the file first."""
    parts: list[Path] = []
    for part in (path, *path.parents):
        if part.exists():
            break
        parts.append(part)
    return parts


def _remove_new(parts: list[Path]) -> None:
    """Remove the file that the command made, and the folders it made for it."""
    file, *folders = parts
    for leftover in (file, file.with_name(file.name + ".wal")):
        leftover.unlink(missing_ok=True)
    for folder in folders:
        # A folder that now holds something else stays.
        with suppress(OSError):
            folder.rmdir()


def _run(args: argparse.Namespace, factory: Callable[..., Any]) -> int:
    path = _db_path(args)
    new = _new_parts(path)
    # Open the file first, so a locked file stops the run before any call to Adobe.
    store = Store.open(path)
    stored = True
    try:
        return _run_suites(args, factory, store)
    finally:
        if new:
            # A new file that holds no run, e.g., after a failed sign-in, is not left behind.
            with suppress(duckdb.Error):
                stored = bool(store.list_runs())
        store.con.close()
        if not stored:
            _remove_new(new)


def _run_suites(args: argparse.Namespace, factory: Callable[..., Any], store: Store) -> int:
    client = _connect(args, factory)
    rsids = _suites_to_run(args, client)
    if len(rsids) == 1:
        return EXIT_CODES.get(_run_suite(args, client, store, rsids[0]), 1)
    # Several suites: a suite that fails does not stop the others.
    statuses: dict[str, str] = {}
    for i, rsid in enumerate(rsids, start=1):
        print(f"Report suite {i} of {len(rsids)}: {inert(rsid)}")
        try:
            status = _run_suite(args, client, store, rsid)
            statuses[rsid] = status if status in WORST_LAST else "failed"
        except (
            ConfigError,
            ApiError,
            SignInUnavailable,
            requests.RequestException,
            duckdb.Error,
        ) as e:
            # A wrong credential (any other SignInError) stops every suite, as each would fail.
            print(f"Error for {inert(rsid)}: {_error_text(e)}", file=sys.stderr)
            statuses[rsid] = "failed"
    counts = {s: sum(1 for v in statuses.values() if v == s) for s in WORST_LAST}
    print(
        f"Checked {len(rsids)} report suites: {counts['ok']} ok, {counts['partial']} partial, "
        f"{counts['failed']} failed."
    )
    worst = max(statuses.values(), key=WORST_LAST.index)
    return EXIT_CODES[worst]


def _individual(args: argparse.Namespace, factory: Callable[..., Any]) -> int:
    store = Store.open(_db_path(args), create=False)
    try:
        try:
            run = store.get_run(args.run)
        except KeyError:
            raise ConfigError(f"There is no stored run {args.run}.") from None
        client = _connect(args, factory)
        dim = resolve_component(client, run["rsid"], "dimension", args.dimension)
        met = resolve_component(client, run["rsid"], "metric", args.metric)
        progress = _Progress()
        try:
            _pair, problems = add_pair(
                client,
                store,
                args.run,
                dim["id"],
                met["id"],
                dim["name"],
                met["name"],
                met["type"],
                progress=progress,
            )
        finally:
            progress.done()
        print(
            _write(
                build_view(
                    store,
                    args.run,
                    args.change_alert / 100,
                    args.spike_alert / 100,
                    method=args.anomaly_method,
                    sensitivity=args.anomaly_sensitivity,
                ),
                args,
            )
        )
        print(f"Added {inert(dim['name'])} by {inert(met['name'])} to run {args.run}.")
        if problems:
            print(
                f"{problems} of its requests had problems. The report's status section lists them."
            )
            return EXIT_CODES["partial"]
        return 0
    finally:
        store.con.close()


def _render(args: argparse.Namespace) -> int:
    store = Store.open(_db_path(args), read_only=True)
    try:
        try:
            store.get_run(args.run)
        except KeyError:
            raise ConfigError(f"There is no stored run {args.run}.") from None
        print(
            _write(
                build_view(
                    store,
                    args.run,
                    args.change_alert / 100,
                    args.spike_alert / 100,
                    method=args.anomaly_method,
                    sensitivity=args.anomaly_sensitivity,
                ),
                args,
            )
        )
        return 0
    finally:
        store.con.close()


def _alerts(args: argparse.Namespace) -> int:
    """Print the alerts of the chosen runs. Exit with 0 when there are any, EXIT_NO_ALERTS when
    there are none, and 1 when a suite has no finished run. The others are still printed."""
    path = _db_path(args)
    rules = Rules(
        args.threshold, args.spike_threshold, args.anomaly_method, args.anomaly_sensitivity
    )
    # Read-only, so a DuckDB session that reads the file does not stop it. The current views
    # are made for this session only, so the file keeps its own.
    store = Store.open(path, read_only=True)
    try:
        store.use_current_views()
        runs, missing = choose_runs(store, path, args.run, args.rsid, args.all_suites, args.segment)
        now = datetime.now(UTC)
        results = [
            read_alerts(
                store, run, rules, run_age(store, run, now, args.date, args.run is not None)
            )
            for run in runs
        ]
    finally:
        store.con.close()
    for message in missing:
        print(f"Error: {message}", file=sys.stderr)
    if args.new_only:
        results = [only_new(r) for r in results]
    write(results, rules, args.format, sys.stdout, args.every_alert, args.new_only)
    if missing:
        return 1
    return 0 if any(r.alerts for r in results) else EXIT_NO_ALERTS


def _one_of(values: tuple[str, ...]) -> str:
    """The values as a list in words, e.g., "low, normal or high"."""
    return f"{', '.join(values[:-1])} or {values[-1]}"


def _from_env(name: str, allowed: tuple[str, ...], what: str) -> str | None:
    """The value of the variable, or None when it is not set or empty. An unknown value stops
    the command with a message that names the variable."""
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    if value not in allowed:
        raise ConfigError(
            f"The {name} variable is set to {value!r}, which is not an anomaly {what}. "
            f"Use {_one_of(allowed)}, or unset the variable."
        )
    return value


def _sensitivity_needs_local(method_from_env: bool, sensitivity: str | None) -> str:
    """The message for a sensitivity other than normal with the adobe method. sensitivity is
    the value of the variable when the sensitivity came from it, else None."""
    if not method_from_env and sensitivity is None:
        return SENSITIVITY_NEEDS_LOCAL
    parts = [
        "--anomaly-sensitivity"
        if sensitivity is None
        else f"The anomaly sensitivity {sensitivity} from the {SENSITIVITY_ENV} variable",
        (
            "works only with a local anomaly method, e.g., --anomaly-method weekday-median or "
            f"{METHOD_ENV}=weekday-median. The adobe method uses the expected range that Adobe "
            "returned, which ahd does not change."
        ),
    ]
    if method_from_env:
        parts.append(f"The method adobe comes from the {METHOD_ENV} variable.")
    if sensitivity is not None:
        parts.append(f"To use adobe, unset {SENSITIVITY_ENV} or set it to normal.")
    return " ".join(parts)


def _choose_anomaly(args: argparse.Namespace) -> None:
    """Set the anomaly method and sensitivity of a command that takes them.

    An option wins. Without it, the variable METHOD_ENV or SENSITIVITY_ENV gives the value, and
    without that the default does. The variables are read here, when the command runs. Stop
    before any other work when the sensitivity cannot apply to the method.
    """
    if not hasattr(args, "anomaly_method"):
        return
    method_from_env = sensitivity_from_env = False
    if args.anomaly_method is None:
        found = _from_env(METHOD_ENV, ANOMALY_METHODS, "method")
        method_from_env = found is not None
        args.anomaly_method = found or DEFAULT_ANOMALY_METHOD
    if args.anomaly_sensitivity is None:
        found = _from_env(SENSITIVITY_ENV, SENSITIVITIES, "sensitivity")
        sensitivity_from_env = found is not None
        args.anomaly_sensitivity = found or DEFAULT_SENSITIVITY
    if (
        args.anomaly_sensitivity != DEFAULT_SENSITIVITY
        and args.anomaly_method == DEFAULT_ANOMALY_METHOD
    ):
        raise ConfigError(
            _sensitivity_needs_local(
                method_from_env, args.anomaly_sensitivity if sensitivity_from_env else None
            )
        )


def _print_runs(rows: list[dict]) -> None:
    print(f"{'run':>4}  {'report suite':<24} {'date':<10}  {'status':<8}  took")
    for r in rows:
        took = duration_text(r["started_at"], r["finished_at"]) or ""
        print(
            f"{r['run_id']:>4}  {inert(r['rsid']):<24} {r['today']!s:<10}  {r['status']:<8}  {took}"
        )


def _confirm(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _no_stored_runs(numbers: list[int]) -> str:
    """For example "There is no stored run 9." or "There are no stored runs 7, 8 and 9."."""
    if len(numbers) == 1:
        return f"There is no stored run {numbers[0]}."
    words = [str(n) for n in numbers]
    return f"There are no stored runs {', '.join(words[:-1])} and {words[-1]}."


def _prune(args: argparse.Namespace) -> int:
    store = Store.open(_db_path(args), create=False)
    try:
        found = store.runs_to_prune(args.run, args.before)
        missing = sorted(set(args.run) - {r["run_id"] for r in found})
        if missing:
            # A wrong number may be a typo for another run, so nothing is deleted.
            raise ConfigError(f"{_no_stored_runs(missing)} No runs were deleted.")
        running = [r for r in found if r["status"] == "running"]
        if running and not args.force:
            for r in running:
                print(
                    f'Run {r["run_id"]} is still marked "running", so it is kept. '
                    "Add --force to delete it."
                )
            found = [r for r in found if r["status"] != "running"]
        if not found:
            print("No runs were deleted.")
            return 0
        print(
            f"These {len(found)} runs will be deleted:"
            if len(found) > 1
            else "This run will be deleted:"
        )
        _print_runs(found)
        if not args.yes and not _confirm(
            f"Delete {'them' if len(found) > 1 else 'it'}? Type y to confirm: "
        ):
            print("No runs were deleted.")
            return 1
        store.delete_runs([r["run_id"] for r in found])
        print(f"Deleted {len(found)} run{'s' if len(found) > 1 else ''}.")
        return 0
    finally:
        store.con.close()


def _count(n: int, one: str) -> str:
    return f"{n} {one}" if n == 1 else f"{n} {one}s"


def _export(args: argparse.Namespace) -> int:
    counts = export_runs(_db_path(args), args.out)
    print(f"Wrote {_count(counts.get('runs', 0), 'run')} to {args.out}.")
    return 0


def _import(args: argparse.Namespace) -> int:
    path = _db_path(args)
    if not args.source.exists():
        # Checked before the database is opened, so a wrong name leaves no new empty file.
        raise StoreError(f"There is nothing at {args.source} to import.")
    made = _new_parts(path)
    store = Store.open(path)
    try:
        result = import_runs(store, args.source)
    except BaseException:
        store.con.close()
        if made:
            # The import made this file, and maybe its folders, and put nothing into it.
            # Do not leave them behind.
            _remove_new(made)
        raise
    store.con.close()
    print(f"Imported {_count(len(result.numbers), 'run')} from {args.source}.")
    if result.already_there:
        print(f"Left out {_count(result.already_there, 'run')} that this database already holds.")
    if result.renumbered:
        print("Some run numbers were taken in this database, so the imported runs got new ones:")
        for old, new in result.renumbered:
            print(f"  Run {old} is now run {new}.")
    if result.left_out:
        print(
            "These columns of the older layout are no longer stored and were left out: "
            + ", ".join(result.left_out)
            + "."
        )
    return 0


def _runs(args: argparse.Namespace) -> int:
    store = Store.open(_db_path(args), read_only=True)
    try:
        _print_runs(store.list_runs())
    finally:
        store.con.close()
    return 0


def _replace_unknown_characters() -> None:
    """Print a character that the output cannot show as "?" instead of stopping with an error.

    On Windows, output sent to a file or a pipe uses an older code page, e.g., cp1252, which
    cannot show names such as "日本サイト".
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def _command(args: argparse.Namespace, client_factory: Callable[..., Any]) -> int:
    _choose_anomaly(args)
    if args.command == "check":
        return _check(args, client_factory)
    if args.command == "config":
        return _config(args)
    if args.command == "run":
        return _run(args, client_factory)
    if args.command == "render":
        return _render(args)
    if args.command == "alerts":
        return _alerts(args)
    if args.command == "prune":
        return _prune(args)
    if args.command == "export":
        return _export(args)
    if args.command == "import":
        return _import(args)
    if args.command == "individual":
        return _individual(args, client_factory)
    if args.command == "suites":
        return _suites(args, client_factory)
    if args.command == "segments":
        return _segments(args, client_factory)
    return _runs(args)


def _drop_output() -> None:
    """Send what is left of the output to os.devnull, after the reader closed the pipe.

    Python writes the rest of stdout when it exits, and would fail again with a second error.
    This is the recipe of the Python documentation for SIGPIPE.
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    with suppress(OSError, ValueError):
        os.dup2(devnull, sys.stdout.fileno())
    os.close(devnull)


class _OutputClosed(BrokenPipeError):
    """The program that reads stdout closed the pipe. Only _Stdout raises it."""


class _Stdout:
    """sys.stdout while a command runs, so that a closed pipe is known to come from stdout.

    A write to stderr can fail with a BrokenPipeError too, e.g., in ahd alerts 2>&1 >out.txt |
    head -1. So each BrokenPipeError of a write or a flush to stdout becomes an _OutputClosed,
    and only that counts as a closed pipe. On Windows, a write to a pipe that the reader closed
    can fail with EINVAL instead, and Python 3.12 and 3.13 then drop the text of a large write,
    so that a second try works. There, each EINVAL of stdout becomes an _OutputClosed too.
    Everything else, e.g., fileno, isatty and reconfigure, goes to the stream itself.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        try:
            return self._stream.write(text)
        except OSError as e:
            raise _closed_pipe(e) from None

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        try:
            self._stream.flush()
        except OSError as e:
            raise _closed_pipe(e) from None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _closed_pipe(e: OSError) -> OSError:
    """The error of a write to stdout. A broken pipe, and EINVAL on Windows, mean a closed pipe."""
    if isinstance(e, BrokenPipeError) or (sys.platform == "win32" and e.errno == errno.EINVAL):
        return _OutputClosed(errno.EPIPE, e.strerror)
    return e


def main(argv: list[str] | None = None, client_factory=AdobeClient.connect) -> int:
    stdout = sys.stdout
    if stdout is None:
        # The output was closed before the command started, e.g., ahd runs >&-, or under
        # pythonw. The command then writes to os.devnull.
        with open(os.devnull, "w", encoding="utf-8") as devnull:
            return _wrapped(devnull, None, argv, client_factory)
    return _wrapped(stdout, stdout, argv, client_factory)


def _wrapped(
    stream: TextIO,
    stdout: TextIO | None,
    argv: list[str] | None,
    client_factory: Callable[..., Any],
) -> int:
    """Run the command with sys.stdout wrapped around stream, and put back stdout after it."""
    out = _Stdout(stream)
    sys.stdout = cast(TextIO, out)
    try:
        return _flushed(out, _main(argv, client_factory))
    finally:
        sys.stdout = stdout


def _flushed(out: _Stdout, code: int) -> int:
    """The exit code after the rest of the output is written.

    The output is written now, so that a closed pipe is found here and not when Python exits.
    The command keeps the code it chose, e.g., 1 after an error or 130 after Ctrl-C. Only a
    command that worked gets the code of a closed pipe.
    """
    try:
        out.flush()
    except _OutputClosed:
        _drop_output()
        return EXIT_PIPE_CLOSED if code == 0 else code
    return code


def _main(argv: list[str] | None, client_factory: Callable[..., Any]) -> int:
    _replace_unknown_characters()
    args = _parser().parse_args(argv)
    _check_options(args)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )
    try:
        return _command(args, client_factory)
    except (ConfigError, ApiError, SignInError, SchemaVersionError, StoreError) as e:
        # An error that stops the credential lookup has a code of the Adobe credentials standard.
        print(error_line(e) or f"Error: {e}", file=sys.stderr)
    except (requests.RequestException, duckdb.Error) as e:
        print(f"Error: {_error_text(e)}", file=sys.stderr)
    except _OutputClosed:
        # Any other BrokenPipeError, e.g., of stderr, goes up, and stdout stays as it is.
        _drop_output()
        return EXIT_PIPE_CLOSED
    except KeyboardInterrupt:
        print(STOPPED, file=sys.stderr)
        return EXIT_STOPPED
    return 1


if __name__ == "__main__":
    sys.exit(main())
