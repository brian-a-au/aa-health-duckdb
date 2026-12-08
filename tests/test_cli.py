import errno
import io
import json
import os
import re
import shlex
import subprocess
import sys

import duckdb
import pytest
from fakes import (
    ApiError,
    adobe_dimensions,
    fake_for,
    is_anomaly_trend,
    is_trend,
    restricted_dimensions,
    restricted_metrics,
)

from ahd import cli
from ahd.cli import EXIT_CODES, STOPPED, main
from ahd.store import Store

CONFIG = {
    "org_id": "o@AdobeOrg",
    "client_id": "cid-12345",
    "secret": "sec-67890",
    "scopes": "openid",
}


def events(n):
    # Occurrences is the default metric for the Individual Component Summary.
    return [{"id": f"metrics/event{i}", "name": f"Event {i}"} for i in range(1, n + 1)] + [
        {"id": "metrics/occurrences", "name": "Occurrences", "type": "int"}
    ]


def custom_dims():
    return [
        {"id": "variables/prop1", "name": "Prop 1", "allowedForReporting": True},
        {"id": "variables/page", "name": "Page", "allowedForReporting": True},
    ]


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps(CONFIG), encoding="utf-8")
    return p


def _quoted(path):
    """A path as the hint to run ahd render writes it, for the shell of this system."""
    if os.name == "nt":
        return subprocess.list2cmdline([str(path)])
    return shlex.quote(str(path))


def args(tmp_path, cfg, *rest):
    return [rest[0], "--config", str(cfg), "--db", str(tmp_path / "t.duckdb"), *rest[1:]]


def test_run_writes_html_and_exit_code(tmp_path, cfg, capsys):
    fake = fake_for("rs1", events(3), custom_dims())
    out = tmp_path / "out"
    code = main(
        args(tmp_path, cfg, "run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(out)),
        client_factory=lambda creds, company_id=None: fake,
    )
    assert code == 0
    files = list(out.glob("*.html"))
    assert len(files) == 1
    assert str(files[0]) in capsys.readouterr().out


def test_run_stores_allowed_for_reporting_of_dimensions(tmp_path, cfg):
    # ahd run asks /dimensions for Page without an expansion before it builds the catalog.
    # Adobe then leaves allowedForReporting out of the next answer, unless the expansion also
    # holds attributionModel.
    dims = [
        {"id": "variables/prop1", "name": "Prop 1", "allowedForReporting": True},
        {"id": "variables/prop2", "name": "Prop 2", "allowedForReporting": False},
        {"id": "variables/page", "name": "Page", "allowedForReporting": True},
    ]
    fake = fake_for("rs1", events(1), [])
    fake.gets["/dimensions"] = adobe_dimensions(dims)
    out = tmp_path / "out"
    code = main(
        args(tmp_path, cfg, "run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(out)),
        client_factory=lambda creds, company_id=None: fake,
    )
    assert code == 0
    store = Store.open(tmp_path / "t.duckdb")
    stored = dict(
        store.con.execute(
            "SELECT component_id, allowed_for_reporting FROM components"
            " WHERE component_id LIKE 'variables/%'"
        ).fetchall()
    )
    assert stored == {"variables/prop1": True, "variables/prop2": False, "variables/page": True}


def test_the_fake_dimensions_answer_hides_the_field_as_adobe_does():
    answer = adobe_dimensions([{"id": "variables/prop1", "allowedForReporting": True}])
    assert answer({"rsid": "a"}) == [{"id": "variables/prop1"}]
    assert answer({"rsid": "a", "expansion": "allowedForReporting"}) == [{"id": "variables/prop1"}]
    both = {"rsid": "a", "expansion": "allowedForReporting,attributionModel"}
    assert answer(both)[0]["allowedForReporting"] is True
    assert answer({"rsid": "b", "expansion": "allowedForReporting"})[0]["allowedForReporting"]
    assert answer(None) == [{"id": "variables/prop1"}]


def test_run_failed_exit_code(tmp_path, cfg):
    fake = fake_for(
        "rs1", events(3), custom_dims(), posts=[(is_trend, ApiError(403, "no", "invalid_access"))]
    )
    code = main(
        args(
            tmp_path,
            cfg,
            "run",
            "--rsid",
            "rs1",
            "--date",
            "2026-11-07",
            "--out",
            str(tmp_path / "o"),
        ),
        client_factory=lambda creds, company_id=None: fake,
    )
    assert code == 1  # every request failed: no values


def test_run_partial_exit_code(tmp_path, cfg):
    fake = fake_for(
        "rs1",
        events(3),
        custom_dims(),
        posts=[(is_anomaly_trend, ApiError(403, "no", "invalid_access"))],
    )
    out = tmp_path / "o"
    code = main(
        args(tmp_path, cfg, "run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(out)),
        client_factory=lambda creds, company_id=None: fake,
    )
    assert code == 3
    assert len(list(out.glob("*.html"))) == 1


def test_a_report_that_cannot_be_written_is_a_plain_error(tmp_path, cfg, capsys):
    # --out names a file, so the folder for the report cannot be made.
    taken = tmp_path / "taken"
    taken.write_text("not a folder", encoding="utf-8")
    fake = fake_for("rs1", events(3), custom_dims())
    code = main(
        args(tmp_path, cfg, "run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(taken)),
        client_factory=lambda creds, company_id=None: fake,
    )
    assert code == 1
    err = capsys.readouterr().err
    assert f"\nError: The report could not be written to {taken} (" in err
    db = _quoted(tmp_path / "t.duckdb")
    assert f"Run 1 is stored. Then run ahd render --run 1 --db {db} to write the report." in err
    assert "Traceback" not in err
    store = Store.open(tmp_path / "t.duckdb", read_only=True)
    assert [r["status"] for r in store.list_runs()] == ["ok"]
    store.con.close()
    code = main(["render", "--run", "1", "--db", str(tmp_path / "t.duckdb"), "--out", str(taken)])
    assert code == 1
    assert "Error: The report could not be written to" in capsys.readouterr().err


def test_render_needs_no_client(tmp_path, cfg, capsys):
    fake = fake_for("rs1", events(3), custom_dims())
    main(
        args(
            tmp_path,
            cfg,
            "run",
            "--rsid",
            "rs1",
            "--date",
            "2026-11-07",
            "--out",
            str(tmp_path / "o1"),
        ),
        client_factory=lambda creds, company_id=None: fake,
    )
    capsys.readouterr()

    def boom(*a, **k):
        raise AssertionError("client must not be created")

    out = tmp_path / "o2"
    code = main(
        ["render", "--run", "1", "--db", str(tmp_path / "t.duckdb"), "--out", str(out)],
        client_factory=boom,
    )
    assert code == 0
    assert len(list(out.glob("*.html"))) == 1


def test_runs_lists_runs(tmp_path, cfg, capsys):
    fake = fake_for("rs1", events(3), custom_dims())
    main(
        args(
            tmp_path,
            cfg,
            "run",
            "--rsid",
            "rs1",
            "--date",
            "2026-11-07",
            "--out",
            str(tmp_path / "o"),
        ),
        client_factory=lambda creds, company_id=None: fake,
    )
    capsys.readouterr()
    assert main(["runs", "--db", str(tmp_path / "t.duckdb")]) == 0
    out = capsys.readouterr().out
    assert "rs1" in out and "ok" in out


def test_check_without_rsid(tmp_path, cfg, capsys):
    fake = fake_for("rs1", [], [])
    fake.gets["/reportsuites/collections/suites"] = {"content": [{"rsid": "a"}, {"rsid": "b"}]}
    code = main(["check", "--config", str(cfg)], client_factory=lambda c, company_id=None: fake)
    out = capsys.readouterr().out
    assert code == 0 and "testco" in out and "2" in out


def test_check_counts_the_suites_of_every_page(cfg, capsys):
    """A company with more suites than one page holds is counted in full."""
    pages = [[{"rsid": "a"}, {"rsid": "b"}], [{"rsid": "c"}]]
    fake = fake_for("rs1", [], [])
    fake.gets["/reportsuites/collections/suites"] = lambda params: {
        "content": pages[params["page"]],
        "totalPages": len(pages),
        "lastPage": params["page"] == len(pages) - 1,
    }
    code = main(["check", "--config", str(cfg)], client_factory=lambda c, company_id=None: fake)
    assert code == 0 and "Report suites visible: 3" in capsys.readouterr().out


def test_run_names_a_database_folder_that_cannot_be_made(tmp_path, cfg, capsys):
    """A folder path that runs through a file is a plain error, not an error trace."""
    (tmp_path / "file").write_text("x")
    code = main(
        [
            "run",
            "--config",
            str(cfg),
            "--rsid",
            "rs1",
            "--db",
            str(tmp_path / "file" / "sub" / "a.duckdb"),
        ],
        client_factory=lambda c, company_id=None: pytest.fail("must not sign in"),
    )
    err = capsys.readouterr().err
    assert code == 1 and "could not be made" in err and "--db" in err and "Traceback" not in err


def test_check_reports_restricted_profile(tmp_path, cfg, capsys):
    fake = fake_for("rs1", restricted_metrics(), restricted_dimensions())
    code = main(
        ["check", "--config", str(cfg), "--rsid", "rs1"],
        client_factory=lambda c, company_id=None: fake,
    )
    assert code == 5
    assert "product profile" in capsys.readouterr().out


def _uses_page(body):
    return "variables/page" in json.dumps(body)


def test_run_without_the_default_pair_in_the_suite_still_checks_the_components(
    tmp_path, cfg, capsys
):
    # The suite does not list Page. Without --dimension, the run asks for Page by Occurrences
    # anyway. The pair fails and the run records it, and the components are still checked.
    fake = fake_for(
        "rs1",
        restricted_metrics(),
        restricted_dimensions(),
        posts=[(_uses_page, ApiError(400, "no such dimension", "invalid_dimension"))],
    )
    argv = args(tmp_path, cfg, "run", "--rsid", "rs1", "--date", "2026-11-07")
    code = main([*argv, "--out", str(tmp_path / "o")], client_factory=lambda c: fake)
    assert code == EXIT_CODES["partial"], capsys.readouterr().err
    store = Store.open(tmp_path / "t.duckdb")
    pairs = store.list_pairs(1)
    assert [(p["dimension"], p["dimension_name"]) for p in pairs] == [("variables/page", "Page")]
    assert [(p["metric"], p["metric_name"]) for p in pairs] == [
        ("metrics/occurrences", "occurrences")
    ]
    codes = store.con.execute(
        "select distinct code from issues where run_id = 1 and component_id = 'individual/1'"
    ).fetchall()
    assert codes == [("invalid_dimension",)]
    assert store.get_run(1)["status"] == "partial"


def test_run_refuses_a_dimension_that_was_given_and_is_not_listed(tmp_path, cfg, capsys):
    fake = fake_for("rs1", restricted_metrics(), restricted_dimensions())
    argv = args(tmp_path, cfg, "run", "--rsid", "rs1", "--dimension", "page")
    assert main(argv, client_factory=lambda c: fake) == 1
    err = capsys.readouterr().err
    assert "No dimension in report suite rs1 has the ID or name 'page'" in err


def test_check_ok(tmp_path, cfg, capsys):
    fake = fake_for("rs1", events(3), custom_dims())
    code = main(
        ["check", "--config", str(cfg), "--rsid", "rs1"],
        client_factory=lambda c, company_id=None: fake,
    )
    out = capsys.readouterr().out
    assert code == 0 and "3" in out


def test_check_anomaly_denied(tmp_path, cfg, capsys):
    fake = fake_for(
        "rs1", events(3), custom_dims(), posts=[(is_trend, ApiError(403, "no", "invalid_access"))]
    )
    code = main(
        ["check", "--config", str(cfg), "--rsid", "rs1"],
        client_factory=lambda c, company_id=None: fake,
    )
    assert code == 5
    assert "Anomaly Detection" in capsys.readouterr().out


def test_missing_config_is_one_line(tmp_path, capsys, monkeypatch):
    for k in ("ORG_ID", "CLIENT_ID", "SECRET", "SCOPES"):
        monkeypatch.delenv(f"AHD_{k}", raising=False)
    monkeypatch.chdir(tmp_path)
    code = main(["check", "--config", str(tmp_path / "nope.json")])
    err = capsys.readouterr().err
    assert code == 1
    assert err.count("\n") == 1 and "Traceback" not in err


def test_ctrl_c_is_one_line(tmp_path, cfg, capsys):
    def stop(creds, company_id=None):
        raise KeyboardInterrupt

    code = main(args(tmp_path, cfg, "run", "--rsid", "rs1"), client_factory=stop)
    err = capsys.readouterr().err
    assert code == 130
    assert err.startswith("Stopped by Ctrl-C. A run that ahd run had started is marked failed.")


def test_a_closed_pipe_ends_quietly(tmp_path):
    """e.g. ahd runs | head -1: the reader closes the pipe before ahd writes."""
    db = tmp_path / "t.duckdb"
    Store.open(db).con.close()
    # The child waits for a line on its input, so the parent closes the pipe first.
    script = (
        "import sys; sys.stdin.readline(); from ahd.cli import main; "
        "sys.exit(main(['runs', '--db', sys.argv[1]]))"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, str(db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        child.stdout.close()
        child.stdin.write(b"go\n")
        child.stdin.close()
        err = child.stderr.read().decode()
        code = child.wait()
    assert err == ""
    assert code == 141


# A child that runs main with a command whose end the test chooses. The command waits for a line
# on its input, so that the parent can close a pipe first. Then it prints 3 lines to stdout,
# which stay in the buffer, and ends as its argument says.
CHILD = """
import sys
from ahd import cli
from ahd.config import ConfigError

def command(args, client_factory):
    sys.stdin.readline()
    for i in range(3):
        print(f"line {i}")
    end = sys.argv[1]
    if end == "error":
        raise ConfigError("The settings are wrong.")
    if end == "ctrl-c":
        raise KeyboardInterrupt
    if end == "stderr":
        print("A line of progress.", file=sys.stderr)
        print("line 3")
        return 0
    return int(end)

cli._command = command
sys.exit(cli.main(["runs", "--db", "unused.duckdb"]))
"""


@pytest.mark.parametrize(
    ("end", "code", "err"),
    [
        ("error", 1, "Error: The settings are wrong.\n"),
        ("ctrl-c", 130, STOPPED + "\n"),
        ("0", 141, ""),
        ("3", 3, ""),
        ("4", 4, ""),
    ],
)
def test_a_closed_pipe_keeps_the_code_that_the_command_chose(tmp_path, end, code, err):
    """e.g. ahd run ... | head -1 after an error: the output is still in the buffer."""
    with subprocess.Popen(
        [sys.executable, "-c", CHILD, end],
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        child.stdout.close()
        child.stdin.write(b"go\n")
        child.stdin.close()
        found = child.stderr.read().decode()
        assert child.wait() == code
    # No "Exception ignored while flushing sys.stdout", and the message of the error is there.
    assert found.replace("\r\n", "\n") == err


def test_a_closed_stderr_is_not_a_closed_pipe_of_the_output(tmp_path):
    """e.g. ahd alerts ... 2>&1 >out.txt | head -1: stdout is a file that still works."""
    out = tmp_path / "out.txt"
    with (
        out.open("wb") as f,
        subprocess.Popen(
            [sys.executable, "-c", CHILD, "stderr"],
            cwd=tmp_path,
            stdin=subprocess.PIPE,
            stdout=f,
            stderr=subprocess.PIPE,
        ) as child,
    ):
        child.stderr.close()
        child.stdin.write(b"go\n")
        child.stdin.close()
        code = child.wait()
    # The error of stderr stops the command as before, but fd 1 is not sent to os.devnull. So
    # every line that the command printed before it is in the file.
    assert out.read_text().splitlines() == ["line 0", "line 1", "line 2"]
    assert code not in (0, cli.EXIT_PIPE_CLOSED)


def test_a_closed_output_at_start_keeps_the_code_of_the_command(tmp_path, monkeypatch):
    """e.g. ahd runs >&-, or pythonw: sys.stdout is None, and the command still works."""
    db = tmp_path / "t.duckdb"
    Store.open(db).con.close()
    monkeypatch.setattr(sys, "stdout", None)
    assert main(["runs", "--db", str(db)]) == 0
    assert sys.stdout is None
    written = []

    def command(args, client_factory):
        written.append(sys.stdout.write("text that goes nowhere\n"))
        sys.stdout.flush()
        return 3

    monkeypatch.setattr(cli, "_command", command)
    assert main(["runs", "--db", str(db)]) == 3
    assert written == [23]
    assert sys.stdout is None


@pytest.mark.parametrize(
    ("error", "platform", "closed"),
    [
        (BrokenPipeError(errno.EPIPE, "Broken pipe"), "linux", True),
        (BrokenPipeError(errno.EPIPE, "Broken pipe"), "win32", True),
        # On Windows, a write to a closed pipe can fail with EINVAL instead.
        (OSError(errno.EINVAL, "Invalid argument"), "win32", True),
        # Elsewhere, EINVAL is another error.
        (OSError(errno.EINVAL, "Invalid argument"), "linux", False),
        (OSError(errno.EIO, "Input/output error"), "win32", False),
    ],
)
def test_a_closed_pipe_while_writing_ends_quietly(
    tmp_path, monkeypatch, capsys, error, platform, closed
):
    from ahd import cli

    db = tmp_path / "t.duckdb"
    Store.open(db).con.close()

    class ClosedPipe:
        def __init__(self, fd):
            self.fd = fd

        def write(self, text):
            raise error

        def flush(self):
            raise error

        def fileno(self):
            return self.fd

    monkeypatch.setattr(sys, "platform", platform)
    with (tmp_path / "out.txt").open("w") as f:
        pipe = ClosedPipe(f.fileno())
        monkeypatch.setattr(sys, "stdout", pipe)
        if closed:
            assert main(["runs", "--db", str(db)]) == cli.EXIT_PIPE_CLOSED
        else:
            with pytest.raises(OSError) as raised:
                main(["runs", "--db", str(db)])
            assert raised.value is error
        # main puts the output back as it found it.
        assert sys.stdout is pipe
    assert capsys.readouterr().err == ""


def test_an_einval_that_does_not_come_from_the_output_is_not_a_closed_pipe(
    tmp_path, monkeypatch, capsys
):
    from ahd import cli

    error = OSError(errno.EINVAL, "Invalid argument")

    def fail(args):
        raise error

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cli, "_runs", fail)
    with pytest.raises(OSError) as raised:
        main(["runs", "--db", str(tmp_path / "t.duckdb")])
    assert raised.value is error
    assert capsys.readouterr().err == ""


def test_the_windows_output_passes_everything_else_to_the_stream(monkeypatch):
    from ahd.cli import _Stdout

    stream = io.StringIO()
    out = _Stdout(stream)
    out.writelines(["a\n", "b\n"])
    out.flush()
    assert stream.getvalue() == "a\nb\n"
    assert out.isatty() is False and out.getvalue() == "a\nb\n"


@pytest.mark.parametrize("company", [None, "co2"])
def test_says_which_login_company_it_used(tmp_path, cfg, capsys, company):
    fake = fake_for("rs1", events(1), custom_dims(), company_id=company or "co1")
    fake.companies, fake.company_name = 2, "Name co1"
    argv = ["suites", "--config", str(cfg)] + (["--company", company] if company else [])
    assert main(argv, client_factory=lambda c, company_id=None: fake) == 0
    out = capsys.readouterr().out
    note = "This credential sees 2 login companies. Using Name co1 (co1). Choose another"
    assert (note in out) == (company is None)


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--batch-size", "0"),
        ("--batch-size", "-5"),
        ("--batch-size", "101"),
        ("--batch-size", "ten"),
        ("--workers", "0"),
        ("--workers", "17"),
    ],
)
def test_batch_size_and_workers_must_be_in_range(tmp_path, cfg, capsys, option, value):
    with pytest.raises(SystemExit) as e:
        main(args(tmp_path, cfg, "run", "--rsid", "rs1", option, value))
    assert e.value.code == 2
    assert "is not a whole number from 1 to" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value",
    ["0001-01-01", "0001-03-31", "9999-12-31", "20261107", "2026-W45-1", "2026-11-7", "2026-02-30"],
)
def test_date_must_be_a_plain_date_that_has_its_trend_days(tmp_path, cfg, capsys, value):
    with pytest.raises(SystemExit) as e:
        main(args(tmp_path, cfg, "run", "--rsid", "rs1", "--date", value))
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert (
        f"{value!r} is not a date in the form YYYY-MM-DD" in err or "too early or too late" in err
    )
    assert "Traceback" not in err


def test_run_defaults_to_8_workers_and_batches_of_20():
    from ahd.cli import _parser
    from ahd.fetch import RunOptions

    parsed = _parser().parse_args(["run", "--rsid", "rs1"])
    assert (parsed.workers, parsed.batch_size) == (8, 20)
    defaults = RunOptions(rsid="rs1", segment_id=None, today=None)
    assert (defaults.workers, defaults.batch_size) == (8, 20)


def test_api_error_is_one_line(tmp_path, cfg, capsys):
    def factory(creds, company_id=None):
        raise ApiError(401, "bad sign in", "unauthorized")

    code = main(["check", "--config", str(cfg)], client_factory=factory)
    err = capsys.readouterr().err
    assert code == 1 and err.count("\n") == 1 and "sec-67890" not in err


@pytest.mark.parametrize("failure", ["api500", "timeout"])
def test_check_probe_failure_does_not_crash(tmp_path, cfg, capsys, failure):
    import requests

    def raise_timeout(body):
        raise requests.Timeout("slow")

    responder = ApiError(500, "down", None) if failure == "api500" else raise_timeout
    fake = fake_for("rs1", events(3), custom_dims(), posts=[(is_anomaly_trend, responder)])
    code = main(
        ["check", "--config", str(cfg), "--rsid", "rs1"],
        client_factory=lambda c, company_id=None: fake,
    )
    out = capsys.readouterr().out
    name = "ApiError" if failure == "api500" else "Timeout"
    assert f"Anomaly detection: could not be tested ({name})" in out
    assert "All checks passed." not in out
    assert code == 5


def test_newer_database_is_one_line_error(tmp_path, cfg, capsys):
    import duckdb

    from ahd.store import Store

    db = tmp_path / "t.duckdb"
    Store.open(db).con.close()
    con = duckdb.connect(str(db))
    con.execute("update schema_version set version = 99")
    con.close()
    code = main(["runs", "--db", str(db)])
    err = capsys.readouterr().err
    assert (
        code == 1 and err.count("\n") == 1 and "different version" in err and "Traceback" not in err
    )


def test_locked_database_is_one_line_error(tmp_path, cfg, capsys):
    import subprocess
    import sys

    from ahd.store import Store

    db = tmp_path / "t.duckdb"
    Store.open(db).con.close()
    # Another process holds the file open for writing, as ahd run does.
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import duckdb, sys; c = duckdb.connect({str(db)!r}); "
                "print('ready', flush=True); sys.stdin.readline()"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        try:
            assert holder.stdout.readline().strip() == "ready"
            called = []

            def sign_in(creds, company_id=None):
                called.append(1)

            for argv in (["runs", "--db", str(db)], args(tmp_path, cfg, "run", "--rsid", "rs1")):
                code = main(argv, client_factory=sign_in)
                err = capsys.readouterr().err
                assert code == 1 and err.count("\n") == 1 and "Traceback" not in err
                assert "is in use by another program" in err
                assert not called  # ahd run stops before it signs in
        finally:
            holder.kill()


def test_file_that_is_not_a_database_is_one_line_error(tmp_path, capsys):
    db = tmp_path / "notes.duckdb"
    db.write_text("not a database", encoding="utf-8")
    assert main(["runs", "--db", str(db)]) == 1
    assert "is not a DuckDB database" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["sqlite", "empty"])
def test_a_sqlite_or_an_empty_file_gets_the_plain_refusal(tmp_path, capsys, kind):
    # DuckDB would load its SQLite extension for this file, and download it first. ahd turns
    # that off, so the file is refused with the plain message. A file of 0 bytes gets the same
    # message from every command.
    import sqlite3

    db = tmp_path / "app.db"
    if kind == "sqlite":
        with sqlite3.connect(db) as lite:
            lite.execute("CREATE TABLE t (a)")
        lite.close()
    else:
        db.write_bytes(b"")
    refused = f"Error: The file {db} is not a DuckDB database. Choose another file with --db.\n"
    for argv in (
        ["runs", "--db", str(db)],
        ["render", "--db", str(db), "--run", "1"],
        ["prune", "--db", str(db), "--run", "1", "--yes"],
        ["alerts", "--db", str(db), "--run", "1"],
    ):
        assert main(argv) == 1
        assert capsys.readouterr().err == refused
    assert main(["import", str(db), "--db", str(tmp_path / "new.duckdb")]) == 1
    assert capsys.readouterr().err == (
        f"Error: The file {db} is not a DuckDB database. Choose another file to import.\n"
    )
    assert main(["export", "--db", str(db), "--out", str(tmp_path / "out")]) == 1
    assert capsys.readouterr().err == refused


def test_runs_and_render_do_not_create_a_database(tmp_path, capsys):
    db = tmp_path / "new" / "t.duckdb"
    assert main(["runs", "--db", str(db)]) == 1
    assert main(["render", "--run", "1", "--db", str(db)]) == 1
    assert "There is no database at" in capsys.readouterr().err
    assert not db.parent.exists()


def test_runs_reads_a_database_that_a_reader_has_open(tmp_path, cfg, capsys):
    from ahd.store import Store, connect

    db = tmp_path / "t.duckdb"
    Store.open(db).con.close()
    # In one program, DuckDB refuses a second connection to the file with other settings, so
    # the reader uses the settings of ahd.
    reader = connect(db, read_only=True)
    try:
        assert main(["runs", "--db", str(db)]) == 0
    finally:
        reader.close()


def test_prune_and_individual_do_not_create_a_database(tmp_path, cfg, capsys):
    db = tmp_path / "new" / "t.duckdb"
    assert main(["prune", "--run", "1", "--yes", "--db", str(db)]) == 1
    argv = args(tmp_path, cfg, "individual", "--run", "1", "--dimension", "page", "--metric", "x")
    argv[argv.index("--db") + 1] = str(db)
    assert main(argv, client_factory=lambda c, company_id=None: pytest.fail("signed in")) == 1
    assert "There is no database at" in capsys.readouterr().err
    assert not db.parent.exists()


@pytest.mark.parametrize(
    "message",
    [
        'Could not set lock on file "t.duckdb": Conflicting lock is held in python (PID 7)',
        "File is already open in \nC:\\Python\\python.exe (PID 7)",
        (
            'Cannot open file "t.duckdb": The process cannot access the file because it is being '
            "used by another process."
        ),
    ],
)
def test_each_systems_lock_message_is_called_locked(tmp_path, monkeypatch, message):
    import duckdb

    from ahd.store import Store, StoreError

    def locked(path, read_only=False, config=None):
        raise duckdb.IOException(message)

    monkeypatch.setattr(duckdb, "connect", locked)
    with pytest.raises(StoreError, match="is in use by another program"):
        Store.open(tmp_path / "t.duckdb")


def test_a_damaged_file_is_not_called_locked(tmp_path, monkeypatch):
    import duckdb

    from ahd.store import Store, StoreError

    def broken(path, read_only=False, config=None):
        raise duckdb.IOException("Corrupt database file: block 7 is invalid")

    monkeypatch.setattr(duckdb, "connect", broken)
    with pytest.raises(StoreError, match="Could not open the database"):
        Store.open(tmp_path / "t.duckdb")


def test_empty_duckdb_file_is_not_an_ahd_database(tmp_path, capsys):
    import duckdb

    db = tmp_path / "other.duckdb"
    duckdb.connect(str(db)).close()
    assert main(["runs", "--db", str(db)]) == 1
    assert "holds no ahd runs" in capsys.readouterr().err


# ---- profiles ----------------------------------------------------------------


def _profile(name="prod"):
    from ahd.config import profile_dir

    folder = profile_dir(name)
    folder.mkdir(parents=True)
    (folder / "config.json").write_text(json.dumps(CONFIG), encoding="utf-8")
    return folder


def _run_args(*rest):
    return ["run", "--rsid", "rs1", "--date", "2026-11-07", *rest]


def test_run_with_profile_uses_profile_db_and_says_so(tmp_path, capsys):
    folder = _profile()
    seen = []

    def factory(creds, company_id=None):
        seen.append(creds)
        return fake_for("rs1", events(3), custom_dims())

    code = main(
        _run_args("--profile", "prod", "--out", str(tmp_path / "o")), client_factory=factory
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "Signed in using profile prod" in out
    assert "sec-67890" not in out and "cid-12345" not in out
    assert seen[0].client_id == "cid-12345"
    assert (folder / "ahd.duckdb").exists()
    code = main(["--profile", "prod", "runs"])
    assert code == 0 and "rs1" in capsys.readouterr().out


def test_aa_profile_variable_picks_profile(tmp_path, capsys, monkeypatch):
    folder = _profile("stage")
    monkeypatch.setenv("AA_PROFILE", "stage")
    fake = fake_for("rs1", events(3), custom_dims())
    code = main(
        _run_args("--out", str(tmp_path / "o")), client_factory=lambda c, company_id=None: fake
    )
    assert code == 0 and "profile stage" in capsys.readouterr().out
    assert (folder / "ahd.duckdb").exists()


@pytest.mark.parametrize("where", ["before", "after"])
def test_profile_and_config_options_together_are_a_wrong_option(tmp_path, cfg, capsys, where):
    _profile("prod")
    argv = ["suites", "--config", str(cfg)]
    argv = ["--profile", "prod", *argv] if where == "before" else [*argv, "--profile", "prod"]
    with pytest.raises(SystemExit) as stop:
        main(argv, client_factory=lambda c, company_id=None: pytest.fail("signed in"))
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "usage: ahd suites" in err
    assert err.endswith(
        "error: Use a profile or --config, not both. The profile 'prod' comes from --profile.\n"
    )


def test_the_config_option_wins_over_the_profile_variable(tmp_path, cfg, capsys, monkeypatch):
    """--config comes before AA_PROFILE in the lookup order, so the credential and the database
    are those of --config, and the profile folder stays untouched."""
    folder = _profile("prod")
    monkeypatch.setenv("AA_PROFILE", "prod")
    monkeypatch.chdir(tmp_path)
    fake = fake_for("rs1", events(3), custom_dims())
    seen = []

    def factory(creds, company_id=None):
        seen.append(creds.source)
        return fake

    code = main(
        _run_args("--config", str(cfg), "--out", str(tmp_path / "o")), client_factory=factory
    )
    assert code == 0 and seen == [cfg.name]
    assert not (folder / "ahd.duckdb").exists() and (tmp_path / "data" / "ahd.duckdb").exists()


def test_db_flag_wins_over_profile(tmp_path, capsys):
    folder = _profile()
    fake = fake_for("rs1", events(3), custom_dims())
    db = tmp_path / "mine.duckdb"
    code = main(
        _run_args("--profile", "prod", "--db", str(db), "--out", str(tmp_path / "o")),
        client_factory=lambda c, company_id=None: fake,
    )
    assert code == 0 and db.exists() and not (folder / "ahd.duckdb").exists()


def test_without_profile_default_db_is_data_folder(tmp_path, cfg, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fake = fake_for("rs1", events(3), custom_dims())
    code = main(
        _run_args("--config", str(cfg), "--out", str(tmp_path / "o")),
        client_factory=lambda c, company_id=None: fake,
    )
    assert code == 0 and (tmp_path / "data" / "ahd.duckdb").exists()


def test_missing_profile_folder_is_not_created(tmp_path, capsys):
    from ahd.config import profiles_base

    code = main(["runs", "--profile", "typo"])
    err = capsys.readouterr().err
    assert code == 1 and "Profile 'typo' was not found" in err
    assert not (profiles_base() / "typo").exists()


def test_check_prints_source_and_explains_no_suites(tmp_path, cfg, capsys):
    from fakes import FakeClient

    fake = FakeClient(gets={"/reportsuites/collections/suites": {"content": []}})
    code = main(["check", "--config", str(cfg)], client_factory=lambda c, company_id=None: fake)
    out = capsys.readouterr().out
    assert code == 5
    assert "Signed in using config.json" in out
    assert "sees no report suites" in out and "Admin Console" in out


def test_sign_in_error_is_one_line(tmp_path, cfg, capsys):
    from ahd.api.auth import WRONG_SECRET, SignInError

    def factory(creds, company_id=None):
        raise SignInError(WRONG_SECRET)

    code = main(["check", "--config", str(cfg)], client_factory=factory)
    err = capsys.readouterr().err
    assert code == 1 and err == f"Error: {WRONG_SECRET}\n" and "sec-67890" not in err


def test_run_warns_when_components_drop(tmp_path, cfg, capsys):
    db_args = ["--config", str(cfg), "--db", str(tmp_path / "t.duckdb")]
    for n in (10, 5):
        fake = fake_for("rs1", events(n), custom_dims())
        main(
            _run_args(*db_args, "--out", str(tmp_path / "o")),
            client_factory=lambda c, company_id=None, fake=fake: fake,
        )
    out = capsys.readouterr().out
    assert out.count("Warning: this run sees fewer components") == 1
    assert "This run sees 5 custom events. Run 1 for the same report suite saw 10." in out
    assert "product profile" in out


# ---- prune -------------------------------------------------------------------


@pytest.fixture
def three_runs(tmp_path, cfg):
    from ahd.store import Store

    db = tmp_path / "t.duckdb"
    for _ in range(3):
        fake = fake_for("rs1", events(2), custom_dims())
        main(
            _run_args("--config", str(cfg), "--db", str(db), "--out", str(tmp_path / "o")),
            client_factory=lambda c, company_id=None, fake=fake: fake,
        )
    s = Store.open(db)
    s.con.execute("UPDATE runs SET today = DATE '2026-09-30' WHERE run_id = 1")
    s.con.execute("UPDATE runs SET status = 'running' WHERE run_id = 2")
    s.con.close()
    return db


def _stored(db):
    from ahd.store import Store

    s = Store.open(db)
    try:
        return [r["run_id"] for r in s.list_runs()]
    finally:
        s.con.close()


def _answer(monkeypatch, reply):
    def fake_input(question):
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr("builtins.input", fake_input)


@pytest.mark.parametrize(
    "command",
    [
        ["render", "--run", "3", "--out", "OUT"],
        ["render", "--run", "99", "--out", "OUT"],
        ["runs"],
        ["prune", "--run", "3", "--yes"],
        ["prune", "--run", "99", "--yes"],
        ["individual", "--run", "99", "--dimension", "page", "--metric", "x", "--out", "OUT"],
    ],
)
def test_each_command_closes_the_database(three_runs, tmp_path, monkeypatch, capsys, command):
    # Also when it stops with an error, e.g., for a run that is not stored. An open file stays
    # locked on Windows.
    opened = []
    real_open = Store.open

    def record(*a, **kw):
        store = real_open(*a, **kw)
        opened.append(store)
        return store

    monkeypatch.setattr(Store, "open", record)
    main([*(str(tmp_path / "out") if c == "OUT" else c for c in command), "--db", str(three_runs)])
    capsys.readouterr()
    assert opened
    for store in opened:
        with pytest.raises(duckdb.ConnectionException):
            store.con.execute("SELECT 1")


def test_prune_needs_a_selection(three_runs, capsys):
    with pytest.raises(SystemExit) as stop:
        main(["prune", "--db", str(three_runs)])
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "usage: ahd prune" in err
    assert err.endswith("error: Say which runs to delete with --run N or --before YYYY-MM-DD.\n")


@pytest.mark.parametrize("value", ["tomorrow", "20261001", "2026-W40-4", "2026-02-30"])
def test_prune_before_takes_only_a_date_as_yyyy_mm_dd(three_runs, capsys, value):
    with pytest.raises(SystemExit):
        main(["prune", "--db", str(three_runs), "--before", value, "--yes"])
    assert f"{value!r} is not a date in the form YYYY-MM-DD." in capsys.readouterr().err
    runs = Store.open(three_runs, read_only=True).list_runs()
    assert len(runs) == 3


def test_prune_asks_then_deletes(three_runs, capsys, monkeypatch):
    _answer(monkeypatch, "y")
    code = main(["prune", "--db", str(three_runs), "--run", "3", "--before", "2026-10-01"])
    out = capsys.readouterr().out
    assert code == 0
    assert "These 2 runs will be deleted:" in out and "Deleted 2 runs." in out
    assert _stored(three_runs) == [2]


@pytest.mark.parametrize("reply", ["n", "", EOFError()])
def test_prune_keeps_runs_unless_confirmed(three_runs, capsys, monkeypatch, reply):
    _answer(monkeypatch, reply)
    assert main(["prune", "--db", str(three_runs), "--run", "1"]) == 1
    out = capsys.readouterr().out
    assert "This run will be deleted:" in out and "No runs were deleted." in out
    assert _stored(three_runs) == [3, 2, 1]


def test_prune_yes_skips_question(three_runs, capsys, monkeypatch):
    _answer(monkeypatch, AssertionError("must not ask"))
    assert main(["prune", "--db", str(three_runs), "--run", "1", "--yes"]) == 0
    assert "Deleted 1 run." in capsys.readouterr().out
    assert _stored(three_runs) == [3, 2]


def test_prune_keeps_running_runs_without_force(three_runs, capsys):
    code = main(["prune", "--db", str(three_runs), "--run", "2", "--yes"])
    out = capsys.readouterr().out
    assert code == 0
    assert 'Run 2 is still marked "running", so it is kept. Add --force' in out
    assert "No runs were deleted." in out
    assert _stored(three_runs) == [3, 2, 1]
    assert main(["prune", "--db", str(three_runs), "--run", "2", "--yes", "--force"]) == 0
    assert _stored(three_runs) == [3, 1]


def test_change_alert_option(tmp_path, cfg):
    fake = fake_for("rs1", events(3), custom_dims())
    out = tmp_path / "o"
    code = main(
        args(
            tmp_path,
            cfg,
            "run",
            "--rsid",
            "rs1",
            "--date",
            "2026-11-07",
            "--out",
            str(out),
            "--change-alert",
            "45",
        ),
        client_factory=lambda creds, company_id=None: fake,
    )
    assert code == 0
    assert 'value="-45"' in next(out.glob("*.html")).read_text(encoding="utf-8")
    out2 = tmp_path / "o2"
    main(["render", "--run", "1", "--db", str(tmp_path / "t.duckdb"), "--out", str(out2)])
    assert 'value="-30"' in next(out2.glob("*.html")).read_text(encoding="utf-8")
    # The spike slider starts at +50%, or where --spike-alert says.
    assert 'id="spike-alert" min="10" max="200" step="10" value="50"' in (
        next(out2.glob("*.html")).read_text(encoding="utf-8")
    )
    out3 = tmp_path / "o3"
    main(
        ["render", "--run", "1", "--db", str(tmp_path / "t.duckdb"), "--out", str(out3)]
        + ["--spike-alert", "120"]
    )
    page = next(out3.glob("*.html")).read_text(encoding="utf-8")
    assert 'step="10" value="120"' in page and ">+120%</output>" in page


@pytest.mark.parametrize("bad", ["5", "33", "105"])
def test_change_alert_must_be_a_slider_step(tmp_path, bad):
    with pytest.raises(SystemExit):
        main(["render", "--run", "1", "--db", str(tmp_path / "t.duckdb"), "--change-alert", bad])


@pytest.mark.parametrize("bad", ["0", "55", "210"])
def test_spike_alert_must_be_a_slider_step(tmp_path, bad):
    with pytest.raises(SystemExit):
        main(["render", "--run", "1", "--db", str(tmp_path / "t.duckdb"), "--spike-alert", bad])


def test_anomaly_method_option_reaches_the_report_and_the_alert_line(
    tmp_path, cfg, capsys, monkeypatch
):
    from ahd.cli import _alert_line as real_line
    from ahd.cli import build_view as real_view

    seen = []

    def view(*a, **k):
        seen.append(("view", k.get("method", "adobe")))
        return real_view(*a, **k)

    def line(*a, **k):
        seen.append(("line", k.get("method", "adobe")))
        return real_line(*a, **k)

    monkeypatch.setattr("ahd.cli.build_view", view)
    monkeypatch.setattr("ahd.cli._alert_line", line)
    fake = fake_for("rs1", events(2), custom_dims())
    fake.gets["/dimensions"] = custom_dims() + [{"id": "variables/evar17", "name": "Term"}]
    out = tmp_path / "o"
    run = ["run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(out)]
    assert main(args(tmp_path, cfg, *run), client_factory=lambda c, company_id=None: fake) == 0
    assert seen == [("view", "adobe"), ("line", "adobe")]
    page = next(out.glob("*.html")).read_text(encoding="utf-8")
    assert "<dt>Anomaly detection</dt><dd>Adobe</dd>" in page

    seen.clear()
    main(
        args(tmp_path, cfg, *run, "--anomaly-method", "weekday-median"),
        client_factory=lambda c, company_id=None: fake,
    )
    assert seen == [("view", "weekday-median"), ("line", "weekday-median")]

    seen.clear()
    individual = ["individual", "--run", "1", "--dimension", "evar17", "--metric", "event1"]
    main(
        args(tmp_path, cfg, *individual, "--out", str(out), "--anomaly-method", "weekday-iqr"),
        client_factory=lambda c, company_id=None: fake,
    )
    assert seen == [("view", "weekday-iqr")]

    seen.clear()
    out2 = tmp_path / "o2"
    db = ["--db", str(tmp_path / "t.duckdb"), "--out", str(out2)]
    assert main(["render", "--run", "1", *db, "--anomaly-method", "weekday-median"]) == 0
    assert seen == [("view", "weekday-median")]
    page = next(out2.glob("*.html")).read_text(encoding="utf-8")
    assert "<dt>Anomaly detection</dt><dd>Weekday median <span" in page


def test_anomaly_sensitivity_option_reaches_the_report_and_the_alert_line(
    tmp_path, cfg, capsys, monkeypatch
):
    from ahd.cli import _alert_line as real_line
    from ahd.cli import build_view as real_view

    seen = []

    def view(*a, **k):
        seen.append(("view", k.get("method", "adobe"), k.get("sensitivity", "normal")))
        return real_view(*a, **k)

    def line(*a, **k):
        seen.append(("line", k.get("method", "adobe"), k.get("sensitivity", "normal")))
        return real_line(*a, **k)

    monkeypatch.setattr("ahd.cli.build_view", view)
    monkeypatch.setattr("ahd.cli._alert_line", line)
    fake = fake_for("rs1", events(2), custom_dims())
    fake.gets["/dimensions"] = custom_dims() + [{"id": "variables/evar17", "name": "Term"}]
    out = tmp_path / "o"
    run = ["run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(out)]
    local = ["--anomaly-method", "weekday-median"]
    assert (
        main(args(tmp_path, cfg, *run, *local), client_factory=lambda c, company_id=None: fake) == 0
    )
    assert seen == [("view", "weekday-median", "normal"), ("line", "weekday-median", "normal")]

    seen.clear()
    main(
        args(tmp_path, cfg, *run, *local, "--anomaly-sensitivity", "high"),
        client_factory=lambda c, company_id=None: fake,
    )
    assert seen == [("view", "weekday-median", "high"), ("line", "weekday-median", "high")]

    seen.clear()
    individual = ["individual", "--run", "1", "--dimension", "evar17", "--metric", "event1"]
    main(
        args(
            tmp_path,
            cfg,
            *individual,
            "--out",
            str(out),
            "--anomaly-method",
            "weekday-iqr",
            "--anomaly-sensitivity",
            "low",
        ),
        client_factory=lambda c, company_id=None: fake,
    )
    assert seen == [("view", "weekday-iqr", "low")]

    seen.clear()
    out2 = tmp_path / "o2"
    db = ["--db", str(tmp_path / "t.duckdb"), "--out", str(out2)]
    code = main(["render", "--run", "1", *db, *local, "--anomaly-sensitivity", "high"])
    assert code == 0
    assert seen == [("view", "weekday-median", "high")]
    page = next(out2.glob("*.html")).read_text(encoding="utf-8")
    assert "<dt>Anomaly detection</dt><dd>Weekday median, high sensitivity <span" in page


SENSITIVITY_COMMANDS = [
    ["run", "--rsid", "rs1"],
    ["individual", "--run", "1", "--dimension", "page", "--metric", "event1"],
    ["render", "--run", "1"],
    ["alerts", "--run", "1"],
]
# The commands of SENSITIVITY_COMMANDS that sign in, and so take --config.
SIGNS_IN = ("run", "individual")


@pytest.mark.parametrize("command", SENSITIVITY_COMMANDS, ids=lambda c: c[0])
@pytest.mark.parametrize("sensitivity", ["low", "high"])
@pytest.mark.parametrize("method", [[], ["--anomaly-method", "adobe"]], ids=["default", "adobe"])
def test_anomaly_sensitivity_needs_a_local_method(
    tmp_path, cfg, capsys, command, sensitivity, method
):
    def no_sign_in(*a, **k):
        raise AssertionError("The command should stop before it signs in.")

    db = tmp_path / "t.duckdb"
    rest = [*method, "--anomaly-sensitivity", sensitivity]
    code = main(
        [command[0], "--config", str(cfg), "--db", str(db), *command[1:], *rest]
        if command[0] in SIGNS_IN
        else [*command, "--db", str(db), *rest],
        client_factory=no_sign_in,
    )
    assert code == 1
    assert capsys.readouterr().err == (
        "Error: --anomaly-sensitivity works only with a local anomaly method, e.g., "
        "--anomaly-method weekday-median. The adobe method uses the expected range that Adobe "
        "returned, which ahd does not change.\n"
    )
    # It stops before it opens or makes the database.
    assert not db.exists()


@pytest.mark.parametrize("command", SENSITIVITY_COMMANDS, ids=lambda c: c[0])
def test_anomaly_sensitivity_normal_works_with_adobe(tmp_path, capsys, command):
    # normal is the default, so it may be given with adobe. The command then goes on, and here
    # stops later because there is no stored run.
    from ahd.cli import _choose_anomaly, _parser

    parsed = _parser().parse_args(command)
    _choose_anomaly(parsed)
    assert (parsed.anomaly_method, parsed.anomaly_sensitivity) == ("adobe", "normal")
    db = ["--db", str(tmp_path / "t.duckdb")]
    rest = [*db, "--anomaly-method", "adobe", "--anomaly-sensitivity", "normal"]
    argv = [command[0], *rest, *command[1:]]
    assert main(argv, client_factory=lambda *a, **k: None) == 1
    err = capsys.readouterr().err
    # The run stops at the lookup of the credential, or later where there is no stored run.
    assert "--anomaly-sensitivity" not in err and err.startswith(("Error: ", "Error ["))


@pytest.mark.parametrize("command", SENSITIVITY_COMMANDS, ids=lambda c: c[0])
@pytest.mark.parametrize("bad", ["nope", "Normal", "medium"])
def test_anomaly_sensitivity_must_be_a_known_level(tmp_path, capsys, command, bad):
    with pytest.raises(SystemExit) as stop:
        main([*command, "--db", str(tmp_path / "t.duckdb"), "--anomaly-sensitivity", bad])
    assert stop.value.code == 2
    assert "--anomaly-sensitivity: invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("command", SENSITIVITY_COMMANDS, ids=lambda c: c[0])
@pytest.mark.parametrize("bad", ["nope", "Adobe", "weekday_median"])
def test_anomaly_method_must_be_a_known_method(tmp_path, capsys, command, bad):
    with pytest.raises(SystemExit) as stop:
        main([*command, "--db", str(tmp_path / "t.duckdb"), "--anomaly-method", bad])
    assert stop.value.code == 2
    assert "--anomaly-method: invalid choice" in capsys.readouterr().err


def _record_anomaly_choices(monkeypatch):
    """The method and sensitivity that each report and alert line gets, as a list."""
    from ahd.cli import _alert_line as real_line
    from ahd.cli import build_view as real_view

    seen = []

    def view(*a, **k):
        seen.append(("view", k.get("method", "adobe"), k.get("sensitivity", "normal")))
        return real_view(*a, **k)

    def line(*a, **k):
        seen.append(("line", k.get("method", "adobe"), k.get("sensitivity", "normal")))
        return real_line(*a, **k)

    monkeypatch.setattr("ahd.cli.build_view", view)
    monkeypatch.setattr("ahd.cli._alert_line", line)
    return seen


def test_the_anomaly_variables_set_the_method_and_the_sensitivity(
    tmp_path, cfg, capsys, monkeypatch
):
    # One place for a scheduled job: ahd run and send_alerts.py read the same two variables.
    seen = _record_anomaly_choices(monkeypatch)
    monkeypatch.setenv("AHD_ANOMALY_METHOD", "weekday-median")
    monkeypatch.setenv("AHD_ANOMALY_SENSITIVITY", "high")
    fake = fake_for("rs1", events(2), custom_dims())
    fake.gets["/dimensions"] = custom_dims() + [{"id": "variables/evar17", "name": "Term"}]
    out = tmp_path / "o"
    run = ["run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(out)]
    assert main(args(tmp_path, cfg, *run), client_factory=lambda c, company_id=None: fake) == 0
    assert seen == [("view", "weekday-median", "high"), ("line", "weekday-median", "high")]
    page = next(out.glob("*.html")).read_text(encoding="utf-8")
    assert "<dt>Anomaly detection</dt><dd>Weekday median, high sensitivity <span" in page
    assert "Alerts for 2026-11-06: " in capsys.readouterr().out

    seen.clear()
    individual = ["individual", "--run", "1", "--dimension", "evar17", "--metric", "event1"]
    code = main(
        args(tmp_path, cfg, *individual, "--out", str(tmp_path / "o1")),
        client_factory=lambda c, company_id=None: fake,
    )
    assert code == 0
    assert seen == [("view", "weekday-median", "high")]

    seen.clear()
    out2 = tmp_path / "o2"
    db = ["--db", str(tmp_path / "t.duckdb"), "--out", str(out2)]
    assert main(["render", "--run", "1", *db]) == 0
    assert seen == [("view", "weekday-median", "high")]
    page = next(out2.glob("*.html")).read_text(encoding="utf-8")
    assert "<dt>Anomaly detection</dt><dd>Weekday median, high sensitivity <span" in page


@pytest.mark.parametrize(
    ("variables", "options", "want"),
    [
        # An option on the command line wins over the variable.
        (
            {"AHD_ANOMALY_METHOD": "weekday-median", "AHD_ANOMALY_SENSITIVITY": "high"},
            ["--anomaly-method", "weekday-iqr", "--anomaly-sensitivity", "low"],
            ("weekday-iqr", "low"),
        ),
        (
            {"AHD_ANOMALY_METHOD": "weekday-median", "AHD_ANOMALY_SENSITIVITY": "high"},
            ["--anomaly-sensitivity", "normal"],
            ("weekday-median", "normal"),
        ),
        # The option of one and the variable of the other work together.
        (
            {"AHD_ANOMALY_SENSITIVITY": "low"},
            ["--anomaly-method", "weekday-trend"],
            ("weekday-trend", "low"),
        ),
        (
            {"AHD_ANOMALY_METHOD": "weekday-iqr"},
            ["--anomaly-sensitivity", "high"],
            ("weekday-iqr", "high"),
        ),
        # adobe with normal from the variables is the same as the defaults.
        (
            {"AHD_ANOMALY_METHOD": "adobe", "AHD_ANOMALY_SENSITIVITY": "normal"},
            [],
            ("adobe", "normal"),
        ),
        # A variable that is empty, or holds only spaces, is not set.
        ({"AHD_ANOMALY_METHOD": "", "AHD_ANOMALY_SENSITIVITY": " "}, [], ("adobe", "normal")),
        (
            {"AHD_ANOMALY_METHOD": " weekday-median ", "AHD_ANOMALY_SENSITIVITY": ""},
            [],
            ("weekday-median", "normal"),
        ),
        # Without either, the defaults stay.
        ({}, [], ("adobe", "normal")),
    ],
)
@pytest.mark.parametrize("command", SENSITIVITY_COMMANDS, ids=lambda c: c[0])
def test_an_anomaly_option_wins_over_its_variable(monkeypatch, command, variables, options, want):
    from ahd.cli import _choose_anomaly, _parser

    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    parsed = _parser().parse_args([*command, *options])
    _choose_anomaly(parsed)
    assert (parsed.anomaly_method, parsed.anomaly_sensitivity) == want


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        (
            "AHD_ANOMALY_METHOD",
            "weekday_median",
            (
                "Error: The AHD_ANOMALY_METHOD variable is set to 'weekday_median', which is not an "
                "anomaly method. Use adobe, weekday-median, weekday-iqr or weekday-trend, or unset "
                "the variable.\n"
            ),
        ),
        (
            "AHD_ANOMALY_SENSITIVITY",
            "Medium",
            (
                "Error: The AHD_ANOMALY_SENSITIVITY variable is set to 'Medium', which is not an "
                "anomaly sensitivity. Use low, normal or high, or unset the variable.\n"
            ),
        ),
    ],
)
@pytest.mark.parametrize("command", SENSITIVITY_COMMANDS, ids=lambda c: c[0])
def test_an_unknown_value_in_an_anomaly_variable_is_a_plain_error(
    tmp_path, cfg, capsys, monkeypatch, command, name, value, message
):
    def no_sign_in(*a, **k):
        raise AssertionError("The command should stop before it signs in.")

    monkeypatch.setenv(name, value)
    db = tmp_path / "t.duckdb"
    argv = (
        [command[0], "--config", str(cfg), "--db", str(db), *command[1:]]
        if command[0] in SIGNS_IN
        else [*command, "--db", str(db)]
    )
    # Exit code 1 and no usage, because the user typed no wrong option.
    assert main(argv, client_factory=no_sign_in) == 1
    assert capsys.readouterr().err == message
    assert not db.exists()
    # An option on the command line wins, so the variable is not read.
    from ahd.cli import _choose_anomaly, _parser

    option = "--anomaly-method" if name == "AHD_ANOMALY_METHOD" else "--anomaly-sensitivity"
    chosen = "weekday-median" if name == "AHD_ANOMALY_METHOD" else "normal"
    parsed = _parser().parse_args([*command, option, chosen])
    _choose_anomaly(parsed)
    assert value not in (parsed.anomaly_method, parsed.anomaly_sensitivity)


def test_the_anomaly_variables_do_not_matter_to_other_commands(tmp_path, cfg, capsys, monkeypatch):
    db = tmp_path / "t.duckdb"
    Store.open(db).con.close()
    monkeypatch.setenv("AHD_ANOMALY_METHOD", "nope")
    monkeypatch.setenv("AHD_ANOMALY_SENSITIVITY", "nope")
    assert main(["runs", "--db", str(db)]) == 0
    assert "AHD_ANOMALY" not in capsys.readouterr().err


NEEDS_LOCAL = (
    "works only with a local anomaly method, e.g., --anomaly-method weekday-median or "
    "AHD_ANOMALY_METHOD=weekday-median. The adobe method uses the expected range that Adobe "
    "returned, which ahd does not change."
)


@pytest.mark.parametrize(
    ("variables", "options", "message"),
    [
        (
            {"AHD_ANOMALY_SENSITIVITY": "high"},
            [],
            (
                "The anomaly sensitivity high from the AHD_ANOMALY_SENSITIVITY variable "
                f"{NEEDS_LOCAL} To use adobe, unset AHD_ANOMALY_SENSITIVITY or set it to normal."
            ),
        ),
        (
            {"AHD_ANOMALY_SENSITIVITY": "low"},
            ["--anomaly-method", "adobe"],
            (
                "The anomaly sensitivity low from the AHD_ANOMALY_SENSITIVITY variable "
                f"{NEEDS_LOCAL} To use adobe, unset AHD_ANOMALY_SENSITIVITY or set it to normal."
            ),
        ),
        (
            {"AHD_ANOMALY_METHOD": "adobe"},
            ["--anomaly-sensitivity", "high"],
            (
                f"--anomaly-sensitivity {NEEDS_LOCAL} The method adobe comes from the "
                "AHD_ANOMALY_METHOD variable."
            ),
        ),
        (
            {"AHD_ANOMALY_METHOD": "adobe", "AHD_ANOMALY_SENSITIVITY": "high"},
            [],
            (
                "The anomaly sensitivity high from the AHD_ANOMALY_SENSITIVITY variable "
                f"{NEEDS_LOCAL} The method adobe comes from the AHD_ANOMALY_METHOD variable. To use "
                "adobe, unset AHD_ANOMALY_SENSITIVITY or set it to normal."
            ),
        ),
    ],
)
@pytest.mark.parametrize("command", SENSITIVITY_COMMANDS, ids=lambda c: c[0])
def test_a_sensitivity_from_a_variable_needs_a_local_method(
    tmp_path, cfg, capsys, monkeypatch, command, variables, options, message
):
    def no_sign_in(*a, **k):
        raise AssertionError("The command should stop before it signs in.")

    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    db = tmp_path / "t.duckdb"
    argv = (
        [command[0], "--config", str(cfg), "--db", str(db), *command[1:]]
        if command[0] in SIGNS_IN
        else [*command, "--db", str(db)]
    )
    assert main([*argv, *options], client_factory=no_sign_in) == 1
    assert capsys.readouterr().err == f"Error: {message}\n"
    assert not db.exists()


def test_the_alert_line_counts_by_the_chosen_method(tmp_path):
    from datetime import date, timedelta

    from ahd.api.reports import Column, DailyValue
    from ahd.catalog import Component
    from ahd.cli import _alert_line

    store = Store.open(tmp_path / "a.duckdb")
    rid = store.create_run("rs1", "S", None, date(2026, 11, 7), "UTC", "0")
    cid = "metrics/event1"
    store.add_components(
        rid, [Component(cid, "E1", "metric", "custom_events", 1, Column(cid, cid), True)]
    )
    values, day = [], date(2026, 8, 8)
    while day <= date(2026, 11, 7):
        # 100 on every Friday, and 50 on the last one: a large drop, and below a local range.
        v = 50.0 if day == date(2026, 11, 6) else 100.0 if day.weekday() == 4 else 0.0
        values.append(DailyValue(cid, day, v, None, None, None, None))
        day += timedelta(days=1)
    store.add_daily_values(rid, values)
    store.finish_run(rid, "ok")
    assert _alert_line(store, rid, 0.3, 0.5) == (
        "Alerts for 2026-11-06: 0 unusual values, 1 large drop, 0 large spikes, 0 drops to zero"
    )
    assert _alert_line(store, rid, 0.3, 0.5, method="weekday-median") == (
        "Alerts for 2026-11-06: 1 unusual value, 0 large drops, 0 large spikes, 0 drops to zero"
    )
    # A second run: the Fridays vary around 100, and the last one is 125. That is inside the
    # range of normal, 66.6 to 133.4, and above the range of high, 77.8 to 122.2.
    rid = store.create_run("rs1", "S", None, date(2026, 11, 7), "UTC", "0")
    store.add_components(
        rid, [Component(cid, "E1", "metric", "custom_events", 1, Column(cid, cid), True)]
    )
    fridays = iter([100.0, 110.0, 90.0, 100.0, 120.0, 80.0, 100.0, 105.0, 95.0, 100.0, 130.0, 70.0])
    values, day = [], date(2026, 8, 8)
    while day <= date(2026, 11, 7):
        v = 125.0 if day == date(2026, 11, 6) else next(fridays) if day.weekday() == 4 else 0.0
        values.append(DailyValue(cid, day, v, None, None, None, None))
        day += timedelta(days=1)
    store.add_daily_values(rid, values)
    store.finish_run(rid, "ok")
    counts = {
        s: _alert_line(store, rid, 0.3, 0.5, method="weekday-median", sensitivity=s)
        for s in ("low", "normal", "high")
    }
    assert counts == {
        "low": "Alerts for 2026-11-06: 0 unusual values, 0 large drops, 0 large spikes, 0 drops to zero",
        "normal": (
            "Alerts for 2026-11-06: 0 unusual values, 0 large drops, 0 large spikes, 0 drops to zero"
        ),
        "high": "Alerts for 2026-11-06: 1 unusual value, 0 large drops, 0 large spikes, 0 drops to zero",
    }
    store.con.close()


# ---- suites, segments, names, company, progress --------------------------------


def test_suites_and_segments_commands(cfg, capsys):
    fake = fake_for("rs1", events(1), custom_dims())
    assert main(["suites", "--config", str(cfg)], client_factory=lambda c: fake) == 0
    out = capsys.readouterr().out
    assert "rs1  Test Suite" in out
    code = main(
        ["segments", "--config", str(cfg), "--rsid", "test suite"], client_factory=lambda c: fake
    )
    out = capsys.readouterr().out
    assert code == 0 and "s300_abc  Mobile visits" in out


EVIL = "Evil\x1b[2J\u202eseg"
SAFE = "Evil?[2J?seg"


def test_suites_and_segments_print_names_that_cannot_change_the_terminal(cfg, capsys):
    fake = fake_for("rs1", events(1), custom_dims())
    fake.gets["/reportsuites/collections/suites"] = {
        "content": [{"rsid": "rs\x1b1", "name": EVIL}],
        "lastPage": True,
    }
    fake.gets["/segments"] = {"content": [{"id": "s300_\u202e", "name": EVIL}], "lastPage": True}
    assert main(["suites", "--config", str(cfg)], client_factory=lambda c: fake) == 0
    out = capsys.readouterr().out
    assert f"rs?1  {SAFE}" in out and "\x1b" not in out
    fake.gets["/reportsuites/collections/suites"] = {
        "content": [{"rsid": "rs1", "name": "Test Suite"}],
        "lastPage": True,
    }
    code = main(["segments", "--config", str(cfg), "--rsid", "rs1"], client_factory=lambda c: fake)
    out = capsys.readouterr().out
    assert code == 0 and f"s300_?  {SAFE}" in out
    assert "\x1b" not in out and "\u202e" not in out


def test_the_login_company_line_cannot_change_the_terminal(cfg, capsys):
    fake = fake_for("rs1", events(1), custom_dims(), company_id="co\x1b1")
    fake.companies, fake.company_name = 2, EVIL
    assert main(["suites", "--config", str(cfg)], client_factory=lambda c: fake) == 0
    out = capsys.readouterr().out
    assert f"Using {SAFE} (co?1)." in out and "\x1b" not in out


def test_check_prints_a_suite_name_that_cannot_change_the_terminal(cfg, capsys):
    fake = fake_for("rs1", events(3), custom_dims())
    fake.gets["/reportsuites/collections/suites/rs1"]["name"] = EVIL
    code = main(["check", "--config", str(cfg), "--rsid", "rs1"], client_factory=lambda c: fake)
    out = capsys.readouterr().out
    assert code == 0 and f"Report suite: {SAFE}" in out and "\x1b" not in out


def test_names_that_the_output_encoding_cannot_show_do_not_crash(cfg, monkeypatch):
    # On Windows, output sent to a file or a pipe uses an older code page, e.g., cp1252.
    import io

    from fakes import FakeClient

    fake = FakeClient(
        gets={
            "/reportsuites/collections/suites": {
                "content": [{"rsid": "jp1", "name": "日本サイト"}],
                "lastPage": True,
            }
        }
    )
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    assert main(["suites", "--config", str(cfg)], client_factory=lambda c: fake) == 0
    out.flush()
    assert "jp1  ?????" in out.buffer.getvalue().decode("cp1252")


def test_output_without_reconfigure_is_left_as_it_is(monkeypatch):
    import io

    from ahd.cli import _replace_unknown_characters

    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    _replace_unknown_characters()
    print("日本サイト")
    assert out.getvalue() == "日本サイト\n"


def test_suites_none_visible(cfg, capsys):
    from fakes import FakeClient

    fake = FakeClient(gets={"/reportsuites/collections/suites": {"content": []}})
    assert main(["suites", "--config", str(cfg)], client_factory=lambda c: fake) == 5
    assert "sees no report suites" in capsys.readouterr().out


@pytest.mark.parametrize(
    "options",
    [
        ["check", "--format", "xml"],
        ["check", "--rsid"],
        ["check", "--no-such-option"],
        ["suites", "--no-such-option"],
        ["suites", "--rsid", "rs1"],
    ],
    ids=[
        "check-format",
        "check-rsid-without-value",
        "check-unknown",
        "suites-unknown",
        "suites-rsid",
    ],
)
def test_a_wrong_option_of_check_or_suites_still_exits_with_2(cfg, capsys, options):
    """2 is a usage error. The results of check and suites that are not usage errors give 5."""
    with pytest.raises(SystemExit) as e:
        main([*options, "--config", str(cfg)], client_factory=lambda c: pytest.fail("signed in"))
    out, err = capsys.readouterr()
    assert e.value.code == 2 and out == ""
    assert err.startswith("usage: ahd ") and "error: " in err


def test_the_exit_code_of_limited_access_is_its_own():
    """A script must tell limited access apart from every other exit code of the tool."""
    from ahd import cli

    others = {0, 1, 2, *cli.EXIT_CODES.values(), cli.EXIT_NO_ALERTS, cli.EXIT_STOPPED}
    others.add(cli.EXIT_PIPE_CLOSED)
    assert cli.EXIT_LIMITED_ACCESS == 5 and cli.EXIT_LIMITED_ACCESS not in others
    assert set(cli.ACCESS_EXIT.values()) == {0, cli.EXIT_LIMITED_ACCESS}


def test_segments_none(cfg, capsys):
    fake = fake_for("rs1", events(1), custom_dims())
    fake.gets["/segments"] = {"content": []}
    assert (
        main(["segments", "--config", str(cfg), "--rsid", "rs1"], client_factory=lambda c: fake)
        == 0
    )
    assert "No segments are available" in capsys.readouterr().out


def test_run_by_names_and_company(tmp_path, cfg, capsys):
    from ahd.store import Store

    fake = fake_for("rs1", events(3), custom_dims())
    seen = {}

    def factory(creds, company_id=None):
        seen["company"] = company_id
        return fake

    code = main(
        args(
            tmp_path,
            cfg,
            "run",
            "--rsid",
            "Test Suite",
            "--segment",
            "mobile visits",
            "--date",
            "2026-11-07",
            "--out",
            str(tmp_path / "o"),
            "--company",
            "Luma",
        ),
        client_factory=factory,
    )
    assert code == 0 and seen["company"] == "Luma"
    run = Store.open(tmp_path / "t.duckdb").get_run(1)
    assert run["rsid"] == "rs1" and run["segment_id"] == "s300_abc"
    for body in fake.posted():
        assert {"type": "segment", "segmentId": "s300_abc"} in body["globalFilters"]
    err = capsys.readouterr().err
    assert "Found " in err and "Daily trends: 1 of 1 requests done." in err
    assert "Individual Component Summary: 5 of 5 requests done." in err


def test_check_by_suite_name(cfg, capsys):
    fake = fake_for("rs1", events(3), custom_dims())
    code = main(
        ["check", "--config", str(cfg), "--rsid", "TEST SUITE"],
        client_factory=lambda c, company_id=None: fake,
    )
    assert code == 0 and "Report suite: Test Suite" in capsys.readouterr().out


def _twin_suites():
    """Two report suites with the same name."""
    fake = fake_for("rs1", events(3), custom_dims())
    fake.gets["/reportsuites/collections/suites"] = {
        "content": [{"rsid": "rs1", "name": "Twin"}, {"rsid": "rs2", "name": "Twin"}],
        "lastPage": True,
    }
    return fake


@pytest.mark.parametrize(
    ("name", "error"),
    [
        ("nope", "No report suite has the ID or name 'nope'. Run ahd suites to list them."),
        ("twin", "More than one report suite is named 'twin': rs1, rs2. Use the ID instead."),
    ],
)
@pytest.mark.parametrize("form", ["text", "json"])
def test_check_with_a_suite_name_that_matches_none_or_two_is_a_usage_error(
    cfg, capsys, name, error, form
):
    """A name in an option is not a result of the live test, so there is no JSON."""
    fake = _twin_suites()
    with pytest.raises(SystemExit) as e:
        main(
            ["check", "--config", str(cfg), "--rsid", name, "--format", form],
            client_factory=lambda c: fake,
        )
    out, err = capsys.readouterr()
    assert e.value.code == 2
    assert out == ("" if form == "json" else "Signed in using config.json\n")
    assert err.startswith("usage: ahd check ") and err.endswith(f"ahd check: error: {error}\n")


@pytest.mark.parametrize("form", ["text", "json"])
def test_check_with_a_login_company_that_the_credential_cannot_see_is_a_usage_error(
    cfg, capsys, form
):
    from ahd.api import auth

    company = {"globalCompanyId": "co1", "companyName": "One"}
    discovery = {"imsOrgs": [{"imsOrgId": CONFIG["org_id"], "companies": [company]}]}

    class Answer:
        status_code = 200
        headers = None

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    class Session:
        def post(self, url, data=None, timeout=None):
            return Answer({"access_token": "stub-token"})

        def get(self, url, headers=None, timeout=None):
            return Answer(discovery)

    def connect(creds, company_id=None):
        auth.sign_in(Session(), creds, company_id)

    with pytest.raises(SystemExit) as e:
        main(
            ["check", "--config", str(cfg), "--company", "co3", "--format", form],
            client_factory=connect,
        )
    out, err = capsys.readouterr()
    assert e.value.code == 2 and out == ""
    assert err.endswith(
        "ahd check: error: This credential cannot see the login company 'co3'. It can see: "
        "One (co1).\n"
    )
    # Other commands report it as before, with exit code 1.
    assert main(["suites", "--config", str(cfg), "--company", "co3"], client_factory=connect) == 1
    assert "Error: This credential cannot see the login company 'co3'" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv", [["suites"], ["check"], ["check", "--format", "json"]], ids=" ".join
)
def test_a_company_name_that_two_companies_have_is_a_usage_error(cfg, capsys, monkeypatch, argv):
    """--company with a name that more than one login company has is an error in the option, as
    rule L2.5 of the Adobe credentials standard asks. ahd check exits with the code of a usage
    error and prints no JSON. The global company ID still chooses one."""
    twins = [{"globalCompanyId": c, "companyName": "Twin"} for c in ("co1", "co2")]
    discovery = {"imsOrgs": [{"imsOrgId": CONFIG["org_id"], "companies": twins}]}

    class Answer:
        def __init__(self, body):
            self.status_code = 200
            self.headers = {}
            self.body = body

        def json(self):
            return self.body

    class Session:
        def mount(self, *args, **kwargs):
            pass

        def post(self, url, data=None, timeout=None):
            return Answer({"access_token": "stub-token"})

        def get(self, url, headers=None, timeout=None):
            return Answer(discovery)

        def request(self, method, url, **kwargs):
            return Answer({"content": [{"rsid": "rs1", "name": "One"}], "lastPage": True})

    monkeypatch.setattr("ahd.api.client.requests.Session", Session)
    capsys.readouterr()
    by_id = main([*argv, "--config", str(cfg), "--company", "co1"])
    out_by_id, err_by_id = capsys.readouterr()
    assert by_id == 0 and err_by_id == "" and "Signed in using" in out_by_id
    message = (
        "--company 'twin' matches 2 login companies: Twin (co1), Twin (co2). Give the global "
        "company ID to choose one."
    )
    if argv[0] == "check":
        with pytest.raises(SystemExit) as stop:
            main([*argv, "--config", str(cfg), "--company", "twin"])
        assert stop.value.code == 2
        out, err = capsys.readouterr()
        assert out == "" or argv == ["check"]
        assert err.endswith(f"error: {message}\n")
    else:
        assert main([*argv, "--config", str(cfg), "--company", "twin"]) == 1
        out, err = capsys.readouterr()
        assert out == "" and err == f"Error: {message}\n"


def test_runs_shows_duration(tmp_path, cfg, capsys):
    fake = fake_for("rs1", events(3), custom_dims())
    main(
        args(
            tmp_path,
            cfg,
            "run",
            "--rsid",
            "rs1",
            "--date",
            "2026-11-07",
            "--out",
            str(tmp_path / "o"),
        ),
        client_factory=lambda c, company_id=None: fake,
    )
    capsys.readouterr()
    main(["runs", "--db", str(tmp_path / "t.duckdb")])
    out = capsys.readouterr().out
    assert "took" in out.splitlines()[0] and out.splitlines()[1].rstrip().endswith(" s")


def test_progress_on_a_terminal_rewrites_one_line():
    import io

    from ahd.cli import _Progress

    class Tty(io.StringIO):
        def isatty(self):
            return True

    t = Tty()
    p = _Progress(t)
    p("Long first message")
    p("Short")
    p.done()
    assert t.getvalue() == (
        "\rLong first message"
        + "\rShort".ljust(len("Long first message") + 1)
        + "\r"
        + " " * 5
        + "\r"
    )
    plain = io.StringIO()
    q = _Progress(plain)
    q("one")
    q.done()
    assert plain.getvalue() == "one\n"


# ---- individual pairs ---------------------------------------------------------


def test_individual_adds_a_pair_and_rewrites_the_report(tmp_path, cfg, capsys):
    from ahd.store import Store

    fake = fake_for("rs1", events(2), custom_dims())
    fake.gets["/dimensions"] = custom_dims() + [
        {"id": "variables/evar17", "name": "Internal Search Term"}
    ]
    fake.gets["/metrics"] = events(2) + [
        {"id": "metrics/cartadditions", "name": "Cart Additions", "type": "int"}
    ]
    out = tmp_path / "o"
    main(
        args(tmp_path, cfg, "run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(out)),
        client_factory=lambda c, company_id=None: fake,
    )
    capsys.readouterr()
    code = main(
        [
            "individual",
            "--config",
            str(cfg),
            "--db",
            str(tmp_path / "t.duckdb"),
            "--run",
            "1",
            "--dimension",
            "internal search term",
            "--metric",
            "cartadditions",
            "--out",
            str(out),
        ],
        client_factory=lambda c, company_id=None: fake,
    )
    stdout = capsys.readouterr().out
    assert code == 0
    assert "Added Internal Search Term by Cart Additions to run 1." in stdout
    html = next(out.glob("*.html")).read_text(encoding="utf-8")
    assert "Page by Occurrences, and 1 more pair" in html
    pairs = Store.open(tmp_path / "t.duckdb").list_pairs(1)
    assert [(p["dimension"], p["metric"]) for p in pairs] == [
        ("variables/page", "metrics/occurrences"),
        ("variables/evar17", "metrics/cartadditions"),
    ]


def test_individual_prints_names_that_cannot_change_the_terminal(tmp_path, cfg, capsys):
    fake = fake_for("rs1", events(2), custom_dims())
    fake.gets["/dimensions"] = custom_dims() + [{"id": "variables/evar17", "name": EVIL}]
    fake.gets["/metrics"] = events(2) + [
        {"id": "metrics/cartadditions", "name": "Cart\u2028Additions", "type": "int"}
    ]
    out = tmp_path / "o"
    main(
        args(tmp_path, cfg, "run", "--rsid", "rs1", "--date", "2026-11-07", "--out", str(out)),
        client_factory=lambda c, company_id=None: fake,
    )
    capsys.readouterr()
    code = main(
        [
            "individual",
            "--config",
            str(cfg),
            "--db",
            str(tmp_path / "t.duckdb"),
            "--run",
            "1",
            "--dimension",
            "variables/evar17",
            "--metric",
            "metrics/cartadditions",
            "--out",
            str(out),
        ],
        client_factory=lambda c, company_id=None: fake,
    )
    stdout = capsys.readouterr().out
    assert code == 0 and f"Added {SAFE} by Cart?Additions to run 1." in stdout
    # The same pair again is refused, and the error names it the same way.
    code = main(
        [
            "individual",
            "--config",
            str(cfg),
            "--db",
            str(tmp_path / "t.duckdb"),
            "--run",
            "1",
            "--dimension",
            "variables/evar17",
            "--metric",
            "metrics/cartadditions",
            "--out",
            str(out),
        ],
        client_factory=lambda c, company_id=None: fake,
    )
    err = capsys.readouterr().err
    assert code == 1
    assert err == f"Error: Run 1 already holds {SAFE} by Cart?Additions.\n"


def test_an_error_from_adobe_cannot_change_the_terminal(cfg, capsys):
    fake = fake_for("rs1", events(1), custom_dims())
    fake.gets["/reportsuites/collections/suites"] = ApiError(400, EVIL + "\nfake", "bad\x1b[2J")
    assert main(["suites", "--config", str(cfg)], client_factory=lambda c: fake) == 1
    err = capsys.readouterr().err
    assert err == f"Error: Adobe API error 400 [bad?[2J]: {SAFE}?fake\n"


def test_individual_with_problems_exits_3(tmp_path, cfg, capsys):
    fake = fake_for("rs1", events(2), custom_dims())
    main(
        args(
            tmp_path,
            cfg,
            "run",
            "--rsid",
            "rs1",
            "--date",
            "2026-11-07",
            "--out",
            str(tmp_path / "o"),
        ),
        client_factory=lambda c, company_id=None: fake,
    )
    fake.posts = [
        (
            lambda b: "variables/prop1" in str(b) and "metrics/event1" in str(b),
            ApiError(400, "bad", "invalid"),
        )
    ]
    code = main(
        [
            "individual",
            "--config",
            str(cfg),
            "--db",
            str(tmp_path / "t.duckdb"),
            "--run",
            "1",
            "--dimension",
            "prop1",
            "--metric",
            "event1",
            "--out",
            str(tmp_path / "o"),
        ],
        client_factory=lambda c, company_id=None: fake,
    )
    assert code == 3 and "5 of its requests had problems" in capsys.readouterr().out


def test_individual_unknown_run(tmp_path, cfg, capsys):
    from ahd.store import Store

    Store.open(tmp_path / "t.duckdb").con.close()

    def boom(*a, **k):
        raise AssertionError("must not sign in")

    code = main(
        [
            "individual",
            "--config",
            str(cfg),
            "--db",
            str(tmp_path / "t.duckdb"),
            "--run",
            "9",
            "--dimension",
            "page",
            "--metric",
            "occurrences",
        ],
        client_factory=boom,
    )
    assert code == 1 and "There is no stored run 9." in capsys.readouterr().err


def test_an_answer_in_another_form_is_one_line_for_each_command(tmp_path, cfg, capsys):
    """No command ends with an error trace when Adobe sends a list where an object belongs."""
    for command, path, answer in (
        (["suites"], "/reportsuites/collections/suites", [{"rsid": "rs1"}]),
        (["segments", "--rsid", "rs1"], "/segments", [{"id": "s1"}]),
        (["check"], "/reportsuites/collections/suites", {"content": 5}),
        (["check", "--rsid", "rs1"], "/metrics", {"content": []}),
        (["check", "--rsid", "rs1"], "/reportsuites/collections/suites/rs1", [1]),
    ):
        fake = fake_for("rs1", events(1), custom_dims())
        fake.gets[path] = answer
        code = main(
            [command[0], "--config", str(cfg), *command[1:]],
            client_factory=lambda creds, company_id=None, fake=fake: fake,
        )
        err = capsys.readouterr().err
        assert code == 1, command
        assert err.startswith("Error: ") and len(err.splitlines()) == 1, command
        assert "invalid_response" in err and "could not read" in err


def test_ids_and_names_of_another_type_do_not_stop_the_lists(cfg, capsys):
    fake = fake_for("rs1", events(1), custom_dims())
    fake.gets["/reportsuites/collections/suites"] = {
        "content": [{"rsid": 5, "name": "a"}, {"rsid": "rs1", "name": 7}]
    }
    fake.gets["/segments"] = {"content": [{"id": 5, "name": "a"}, {"id": "s1", "name": "Seg"}]}
    factory = lambda creds, company_id=None: fake
    assert main(["suites", "--config", str(cfg)], client_factory=factory) == 0
    assert capsys.readouterr().out.splitlines()[-1].split() == ["rs1"]
    assert main(["segments", "--config", str(cfg), "--rsid", "rs1"], client_factory=factory) == 0
    assert capsys.readouterr().out.splitlines()[-1].split() == ["s1", "Seg"]


# ---- the hint to run ahd render ------------------------------------------------------


def _unwritable_report(tmp_path, *options):
    """Run ahd run with an --out that names a file, and give its exit code."""
    taken = tmp_path / "taken"
    taken.write_text("not a folder", encoding="utf-8")
    fake = fake_for("rs1", events(3), custom_dims())
    return main(
        _run_args(*options, "--out", str(taken)), client_factory=lambda c, company_id=None: fake
    )


def test_the_render_hint_names_the_database_that_was_given(tmp_path, cfg, capsys):
    db = tmp_path / "my data" / "t.duckdb"
    assert _unwritable_report(tmp_path, "--config", str(cfg), "--db", str(db)) == 1
    err = capsys.readouterr().err
    hint = f"ahd render --run 1 --db {_quoted(db)}"
    assert f"Run 1 is stored. Then run {hint} to write the report." in err
    if os.name != "nt":
        # The shell gives the path with its space back as one word.
        command = shlex.split(hint)
        assert command[-1] == str(db)
        assert main([*command[1:], "--out", str(tmp_path / "r")]) == 0


@pytest.mark.parametrize("how", ["flag", "variable", "none"])
def test_the_render_hint_names_the_profile_that_chose_the_database(
    tmp_path, cfg, capsys, monkeypatch, how
):
    monkeypatch.chdir(tmp_path)
    options = []
    if how == "flag":
        _profile()
        options = ["--profile", "prod"]
    elif how == "variable":
        _profile()
        monkeypatch.setenv("AA_PROFILE", "prod")
    else:
        options = ["--config", str(cfg)]
    assert _unwritable_report(tmp_path, *options) == 1
    words = "" if how == "none" else " --profile prod"
    assert f"Then run ahd render --run 1{words} to write the report." in capsys.readouterr().err


@pytest.mark.parametrize("how", ["db", "flag", "variable", "none", "config and variable"])
def test_the_page_suggests_a_render_command_for_the_same_database(tmp_path, cfg, monkeypatch, how):
    # A run without Adobe's anomaly detection: the Alerts tab suggests ahd render with a local
    # method, and names the same database as the hint on the terminal.
    import html

    monkeypatch.chdir(tmp_path)
    db = tmp_path / "my data" / "t.duckdb"
    options = {
        "db": ["--config", str(cfg), "--db", str(db)],
        "flag": ["--profile", "prod"],
        "variable": [],
        "none": ["--config", str(cfg)],
        # --config wins over AA_PROFILE, and ahd render has no --config, so it names the file.
        "config and variable": ["--config", str(cfg)],
    }[how]
    if how in ("flag", "variable", "config and variable"):
        _profile()
    if how in ("variable", "config and variable"):
        monkeypatch.setenv("AA_PROFILE", "prod")
    fake = fake_for(
        "rs1",
        events(3),
        custom_dims(),
        posts=[(is_anomaly_trend, ApiError(403, "no", "invalid_access"))],
    )
    out = tmp_path / "o"
    main(_run_args(*options, "--out", str(out)), client_factory=lambda c, company_id=None: fake)
    [page] = out.glob("*.html")
    words = {
        "db": f" --db {_quoted(db)}",
        "flag": " --profile prod",
        "variable": " --profile prod",
        "none": "",
        "config and variable": " --db ./data/ahd.duckdb",
    }[how]
    command = f"ahd render --run 1{words} --anomaly-method weekday-median"
    [found] = re.findall(r'data-render-command="([^"]*)"', page.read_text(encoding="utf-8"))
    assert html.unescape(found) == command


# ---- the credential variables and --config -------------------------------------------


def _all_credential_variables(monkeypatch, value=None):
    for k, v in CONFIG.items():
        monkeypatch.setenv(f"AHD_{k.upper()}", value or v)


def test_the_config_option_wins_over_every_credential_variable(tmp_path, cfg, capsys, monkeypatch):
    _all_credential_variables(monkeypatch, "from-env")
    seen = []

    def factory(creds, company_id=None):
        seen.append(creds)
        return fake_for("rs1", events(1), custom_dims())

    assert main(["suites", "--config", str(cfg)], client_factory=factory) == 0
    assert f"Signed in using {cfg.name}" in capsys.readouterr().out
    assert seen[0].secret == CONFIG["secret"]


def test_the_credential_variables_win_over_a_config_json_in_the_folder(
    tmp_path, cfg, capsys, monkeypatch
):
    monkeypatch.chdir(cfg.parent)
    _all_credential_variables(monkeypatch, "from-env")
    seen = []

    def factory(creds, company_id=None):
        seen.append(creds)
        return fake_for("rs1", events(1), custom_dims())

    assert main(["suites"], client_factory=factory) == 0
    assert "Signed in using environment variables" in capsys.readouterr().out
    assert seen[0].secret == "from-env"


# ---- prune of a run that is not stored ------------------------------------------------


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--run", "9"], "There is no stored run 9."),
        (["--run", "1", "--run", "9"], "There is no stored run 9."),
        (["--run", "9", "--before", "2026-10-01"], "There is no stored run 9."),
        (["--run", "9", "--run", "3", "--run", "8"], "There are no stored runs 8 and 9."),
        (["--run", "9", "--run", "7", "--run", "8"], "There are no stored runs 7, 8 and 9."),
        # A number past the 32-bit limit is a run that is not stored, not a read error.
        (["--run", "99999999999"], "There is no stored run 99999999999."),
        # So is a number past the 64-bit limit, on its own or next to a stored run.
        (["--run", "99999999999999999999"], "There is no stored run 99999999999999999999."),
        (
            ["--run", "1", "--run", "-99999999999999999999"],
            "There is no stored run -99999999999999999999.",
        ),
    ],
)
def test_prune_of_a_run_that_is_not_stored_deletes_nothing(three_runs, capsys, options, message):
    code = main(["prune", "--db", str(three_runs), *options, "--yes", "--force"])
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Error: {message} No runs were deleted.\n"
    assert _stored(three_runs) == [3, 2, 1]


@pytest.mark.parametrize("number", ["1" + "0" * 50, "-" + "9" * 20, str(2**63), "9"])
@pytest.mark.parametrize(
    "command",
    [
        ["render"],
        ["alerts"],
        ["individual", "--dimension", "page", "--metric", "event1"],
    ],
)
def test_a_run_number_that_is_not_stored_is_a_plain_error(three_runs, capsys, command, number):
    # A number past the 64-bit limit is a run that is not stored, not a read error.
    called = []

    def factory(*a, **kw):
        called.append(True)

    code = main([*command, "--db", str(three_runs), "--run", number], client_factory=factory)
    assert code == 1
    assert capsys.readouterr().err == f"Error: There is no stored run {number}.\n"
    assert not called


# ---- a run that stores nothing leaves no new file -------------------------------------


@pytest.mark.parametrize("failure", ["sign-in", "ctrl-c", "suite"])
def test_a_run_that_stores_no_run_leaves_no_new_database(tmp_path, cfg, capsys, failure):
    from ahd.api.auth import WRONG_SECRET, SignInError

    def factory(creds, company_id=None):
        if failure == "sign-in":
            raise SignInError(WRONG_SECRET)
        if failure == "ctrl-c":
            raise KeyboardInterrupt
        return fake_for("rs1", events(1), custom_dims())

    kept = tmp_path / "kept"
    kept.mkdir()
    for db in (tmp_path / "new" / "sub" / "t.duckdb", kept / "t.duckdb"):
        argv = ["run", "--config", str(cfg), "--db", str(db), "--rsid", "typo"]
        assert main(argv, client_factory=factory) == (130 if failure == "ctrl-c" else 1)
    assert not (tmp_path / "new").exists()
    assert kept.is_dir() and list(kept.iterdir()) == []


def test_a_failed_sign_in_keeps_a_database_that_was_there(tmp_path, cfg, capsys):
    from ahd.api.auth import WRONG_SECRET, SignInError

    def factory(creds, company_id=None):
        raise SignInError(WRONG_SECRET)

    db = tmp_path / "t.duckdb"
    Store.open(db).con.close()
    assert main(["run", "--config", str(cfg), "--db", str(db), "--rsid", "rs1"], factory) == 1
    assert db.exists()
    runs = Store.open(db, read_only=True).list_runs()
    assert runs == []


def test_a_failed_run_keeps_the_new_database_with_its_run(tmp_path, cfg):
    fake = fake_for(
        "rs1", events(3), custom_dims(), posts=[(is_trend, ApiError(403, "no", "invalid_access"))]
    )
    db = tmp_path / "new" / "t.duckdb"
    argv = _run_args("--config", str(cfg), "--db", str(db), "--out", str(tmp_path / "o"))
    assert main(argv, client_factory=lambda c, company_id=None: fake) == 1
    runs = Store.open(db, read_only=True).list_runs()
    assert [r["status"] for r in runs] == ["failed"]


def test_a_failed_sign_in_keeps_the_profile_folder(tmp_path, capsys):
    from ahd.api.auth import WRONG_SECRET, SignInError

    def factory(creds, company_id=None):
        raise SignInError(WRONG_SECRET)

    folder = _profile()
    assert main(_run_args("--profile", "prod"), client_factory=factory) == 1
    assert [p.name for p in folder.iterdir()] == ["config.json"]


# ---- options that do not go together -------------------------------------------------


def test_segment_with_run_in_alerts_is_a_wrong_option(tmp_path, capsys):
    db = tmp_path / "t.duckdb"
    with pytest.raises(SystemExit) as stop:
        main(["alerts", "--db", str(db), "--run", "1", "--segment", "s1"])
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "usage: ahd alerts" in err
    assert err.endswith(
        "error: --segment works only with --rsid or --all-suites. The run that --run names "
        "already has its segment.\n"
    )
    assert not db.exists()


# ---- a ~ in a path ---------------------------------------------------------------------


def test_a_tilde_in_a_path_option_means_the_home_folder(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows reads this one
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    (home / "config.json").write_text(json.dumps(CONFIG), encoding="utf-8")
    fake = fake_for("rs1", events(2), custom_dims())

    def factory(creds, company_id=None):
        return fake

    db = ["--db", "~/data/t.duckdb"]
    signin = ["--config", "~/config.json", *db]
    assert main(_run_args(*signin, "--out", "~/reports"), client_factory=factory) == 0
    assert (home / "data" / "t.duckdb").exists()
    assert len(list((home / "reports").glob("*.html"))) == 1
    pair = ["--run", "1", "--dimension", "prop1", "--metric", "event1", "--out", "~/pair"]
    assert main(["individual", *signin, *pair], client_factory=factory) == 0
    assert main(["runs", *db]) == 0
    assert main(["render", "--run", "1", *db, "--out", "~/again"]) == 0
    assert main(["alerts", "--run", "1", *db]) in (0, 4)
    assert main(["export", *db, "--out", "~/backup"]) == 0
    assert main(["import", "~/backup", "--db", "~/copy.duckdb"]) == 0
    assert main(["prune", "--run", "1", "--yes", "--db", "~/copy.duckdb"]) == 0
    for folder in ("pair", "again", "backup"):
        assert any((home / folder).iterdir()), folder
    assert list(work.iterdir()) == []


# ---- the help of --profile --------------------------------------------------------------


def _profile_help(command):
    from ahd.cli import _parser

    parser = _parser()
    [commands] = [a for a in parser._actions if a.dest == "command"]
    [action] = [a for a in commands.choices[command]._actions if "--profile" in a.option_strings]
    return action.help


@pytest.mark.parametrize("command", ["render", "alerts", "runs", "prune", "export", "import"])
def test_the_profile_help_of_a_command_that_does_not_sign_in_names_only_the_database(command):
    text = _profile_help(command)
    assert "credential" not in text and "~/.aa/orgs/NAME/ahd.duckdb" in text
    assert "--db wins over it" in text


@pytest.mark.parametrize("command", ["check", "suites", "segments"])
def test_the_profile_help_of_a_command_without_a_database_names_only_the_credential(command):
    text = _profile_help(command)
    assert "~/.aa/orgs/NAME/config.json" in text and "database" not in text


@pytest.mark.parametrize("command", ["run", "individual"])
def test_the_profile_help_of_run_and_individual_names_the_credential_and_the_database(command):
    text = _profile_help(command)
    assert "~/.aa/orgs/NAME/config.json" in text and "ahd.duckdb" in text


# ---- --version -------------------------------------------------------------------------


def _version(capsys, *argv):
    with pytest.raises(SystemExit) as stop:
        main(
            [*argv, "--version"], client_factory=lambda c, company_id=None: pytest.fail("signed in")
        )
    out, err = capsys.readouterr()
    return stop.value.code, out, err


def test_version_prints_the_name_and_the_version_and_exits_with_0(capsys):
    from importlib import metadata

    code, out, err = _version(capsys)
    assert code == 0
    assert out == f"ahd {metadata.version('aa-health-duckdb')}\n"
    assert err == ""


def test_version_is_the_version_of_the_package(capsys):
    import tomllib
    from pathlib import Path

    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    want = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert _version(capsys)[1] == f"ahd {want}\n"


def test_version_reads_no_credential_and_makes_no_file(tmp_path, capsys, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows reads this one
    monkeypatch.chdir(work)
    # A credential is there in every form, so a look would find one.
    monkeypatch.setenv("AA_PROFILE", "prod")
    for key, value in CONFIG.items():
        monkeypatch.setenv(f"AHD_{key.upper()}", value)

    def looked(*args, **kwargs):
        pytest.fail("--version looked for a credential")

    for name in ("find", "load_credentials", "load_profile", "read_config_object", "read_dotenv"):
        monkeypatch.setattr(f"ahd.config.{name}", looked)
    monkeypatch.setattr("ahd.cli.find", looked)
    code, out, err = _version(capsys)
    assert (code, err) == (0, "")
    assert out.startswith("ahd ")
    assert list(work.iterdir()) == [] and list(home.iterdir()) == []


def test_version_is_in_the_help_and_ahd_alone_still_asks_for_a_command(capsys):
    with pytest.raises(SystemExit) as stop:
        main(["--help"])
    assert stop.value.code == 0
    assert "--version" in capsys.readouterr().out
    with pytest.raises(SystemExit) as stop:
        main([])
    assert stop.value.code == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("usage: ahd [-h] [--verbose] [--profile NAME]\n")
    assert "--version" not in err
    assert "the following arguments are required: command" in err
