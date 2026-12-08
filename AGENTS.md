# AGENTS.md

This file tells coding agents how to work on this repository. People can read it too. The README explains what the tool does for a user. This file explains how to change it safely.

## The project

`ahd` checks the health of an Adobe Analytics report suite. It reads data from the Adobe Analytics 2.0 API, stores each run in a local DuckDB file, and writes one self-contained HTML report. It is an unofficial alternative to Adobe's Excel workbook "Analytics Health Dashboard". It may differ from the workbook when that gives a better design, but the counts must stay correct.

The repository is public, and the tool is on PyPI as `aa-health-duckdb`. The command and the Python package are both `ahd`. Until version 1.0.0, a minor release may change the database layout or the command options. A patch release holds fixes and additions that break nothing, e.g., a new command. Record each change for users in `CHANGELOG.md`. Do not change the version, tag or publish a release unless the maintainer asks. "Release a new version" in `docs/development.md` gives the steps.

## Commands

Set up the environment once:

```
uv sync
```

Run the same checks as GitHub Actions before every commit:

```
uv run pytest --cov=ahd --cov-branch
uv run ruff check
uv run ruff format --check
uv run mypy
uv lock --check
```

The tests must pass on Python 3.12, 3.13 and 3.14 on Linux, and on Python 3.14 on Windows and macOS. Branch coverage must stay at 95 percent or more. Run `uv lock` after you change `pyproject.toml`, so that `uv lock --check` passes.

## Where things are

| Path | What it does |
|---|---|
| `src/ahd/cli.py` | The `ahd` command: `check`, `config`, `suites`, `segments`, `run`, `individual`, `render`, `alerts`, `runs`, `prune`, `export`, `import` |
| `src/ahd/config.py` | Reads the credential from the first source in the order of the Adobe credentials standard: `--profile` or `--config`, `AA_PROFILE`, the variables, a `.env` file, `./config.json`. `find()` also gives the sources, the notices and the warning for a file that others can read. `mask_client_id()` is the only way to show a client ID. `error_line()` gives the line `Error [code]: message` for an error that stops the lookup, and `tests/test_error_line.py` checks it. `notice_line()` gives the line `Notice [code]: message` for a notice, and `tests/test_notice_line.py` checks it |
| `src/ahd/api/auth.py` | OAuth Server-to-Server sign-in, with a plain message for each way it can fail |
| `src/ahd/api/client.py` | The only HTTP client for Adobe: retries, backoff, and one sign-in renewal across threads |
| `src/ahd/api/reports.py` | Builds report request bodies and parses responses |
| `src/ahd/dates.py` | Every date a run uses: today, yesterday, the week, the baseline and the 92 days of trends |
| `src/ahd/catalog.py`, `src/ahd/data/` | Decides which components a run checks and how each is counted |
| `src/ahd/fetch.py` | One run: catalog, anomaly probe, batched trends, and Individual Component Summary pairs |
| `src/ahd/lookup.py` | Lists suites and segments, and turns names into IDs |
| `src/ahd/store.py`, `src/ahd/sql/views.sql` | The DuckDB tables, views and the `alerts`, `suite_events` and `anomaly_days` table macros |
| `src/ahd/transfer.py` | `ahd export` and `ahd import`: copies runs between files by column name, also from an older layout |
| `src/ahd/summary.py` | Turns a stored run into the data the page shows. Every number is computed in SQL |
| `src/ahd/alerts.py` | `ahd alerts`: picks the runs and prints the rows of the `alerts` macro as text, JSON or CSV |
| `src/ahd/text.py` | `inert()`, which makes a name from Adobe safe to print in a terminal. Every command that prints a name or ID from Adobe uses it |
| `src/ahd/render/` | The Jinja template, CSS and JavaScript of the HTML report |
| `tests/fakes.py` | A fake Adobe client. Tests use it instead of the network |
| `tests/standard_cases/`, `tests/test_standard_cases.py`, `known-differences.json` | The shared cases of the Adobe credentials standard, version 1, and the test that runs them. `known-differences.json` lists the cases that the tool does not meet yet. Never edit the copied cases. `docs/development.md` says how to copy them again |
| `tests/test_lookup_pinned.py` | Which credential each combination of sources gives from 0.2.0. A change to any of these results needs a minor release |
| `tests/chrome.py`, `tests/test_report_js.py` | Run `report.js` in headless Chrome and read the results back |
| `scripts/make_showcase.py` | Builds the README slideshow from synthetic data |
| `scripts/make_demo.py` | Builds the example report for GitHub Pages: one whole page from the synthetic data of `make_showcase.py`. `.github/workflows/pages.yml` runs it with the latest release. Its tests are in `tests/test_demo.py` |
| `scripts/check_wheel.py` | The release workflow runs it with the built wheel. It checks that the wheel has its SQL, template and page files |
| `scripts/check_version_sync.py` | The release and lint workflows run it. It checks that `known-differences.json` and `uv.lock` hold the version in `pyproject.toml`. It uses only the standard library. Its tests are in `tests/test_check_version_sync.py` |
| `scripts/live_check.py` | Runs `ahd run` on one suite into a temporary folder, prints the order of its GET requests, and checks key columns for NULL. Run it by hand with the maintainer's consent. It never runs in CI. Its tests are in `tests/test_live_check.py` and use the fake client |
| `docs/` | The user documentation. The README is a short landing page that links to it. Update the matching page when behavior changes |
| `tests/test_docs.py` | Checks the docs: every link and heading link, every option in `docs/usage.md`, and the messages that `docs/troubleshooting.md` quotes |
| `docs/duckdb.md` | SQL recipes for the database, including alert emails. `docs/email-alerts.md` and `docs/slack-alerts.md` document the two example alert scripts |
| `docs/examples/send_alerts.py` | The example alert email script. It gets its alerts from `ahd alerts --format json`. Its tests are in `tests/test_examples.py`. They also run every SQL example in `docs/duckdb.md` |
| `docs/examples/send_slack.py` | The example Slack script, documented in `docs/slack-alerts.md`. It gets its alerts from `ahd alerts --format json` and posts with an incoming webhook. Its tests are in `tests/test_slack_example.py` and never post |
| `.github/workflows/` | Tests, lint, the type check, actionlint, the lockfile check, CodeQL, the release from a `v*.*.*` tag, and the example report on GitHub Pages after each release |

## Rules

### Adobe and credentials

- The tool only reads from Adobe. The only request with a body is `POST /reports`, and it only reads data. Never add a request that changes anything in Adobe.
- Never print, log or store a credential value or a token. Messages may name where a credential came from, e.g., "profile prod", but never a value. Exceptions carry only the exception type when the message could hold a URL. The one exception is `ahd config`, which shows the organization ID, the scopes and the client ID through `mask_client_id()`. No command ever shows any part of the secret, or its length.
- A change that changes which credential the tool uses in a setup that works needs a minor release, and `CHANGELOG.md` must say so. Where a new rule of the Adobe credentials standard asks for another result, first add a notice in `config.py` and keep the result for one release.
- Never send usage data or telemetry anywhere.
- Live checks use a credential that lives outside this repository. Ask the maintainer before you make live API calls. Keep any database or report you make for a check outside the repository.

### Live behavior

- A fix of how the tool reads Adobe needs a live check of the reported symptom, before and after the fix. Ask the maintainer first, as for any live call. Run the command that the report names, e.g., `ahd run`, on one suite, and look at the stored data as the report did. `scripts/live_check.py` does this. Before the fix, the check must show the symptom. After the fix, it must not.
- A report from outside, e.g., from another repository, is taken as correct about its symptom until a check with the same command shows otherwise. The cause that a report gives can be wrong while its symptom is right. Check the symptom first, then the cause. If the check before the fix does not show the symptom, say so in the pull request, and do not call the report wrong for that reason alone.
- Make the end-to-end check before any hand-made request to the same suite. Adobe can keep an answer for a suite for a while and give it to later requests. E.g., after a request to `/dimensions` without an expansion, a request for `allowedForReporting` alone got no `allowedForReporting`.
- To probe one request, make it through the tool's own code, e.g., `fetch_catalog` with a client from `AdobeClient.connect`. First make the requests that come before it in a real run. `scripts/live_check.py` prints that order.
- When a live check shows that an answer depends on an earlier request, add a fake answer to `tests/fakes.py` that does the same, with the date of the check, as `adobe_dimensions()` does. Add a test that runs the whole command against it.
- The repository is public. Put the result of a live check in a pull request as words and counts, e.g., "no NULL in allowed_for_reporting for 412 components". Never paste a suite ID, a component name or a company ID.

### Tests

- Tests never use the network. `tests/conftest.py` blocks it and fails any test that tries. Use `tests/fakes.py` and the saved responses in `tests/fixtures/`.
- `tests/conftest.py` also hides the maintainer's own `AA_PROFILE`, `AHD_*` variables, the variables `ORG_ID`, `CLIENT_ID`, `SECRET` and `SCOPES`, and `~/.aa` profiles from every test. It keeps only `AHD_CHROME`. A new `AHD_*` variable is hidden without a change there. Each test starts in an empty working folder, so a `config.json` or `.env` file in the repository folder never reaches a test. Each file that a test makes is private, so a test of the warning for a file that others can read sets the mode itself.
- Add or update a test for every change in behavior.
- `tests/test_report_js.py` runs `report.js` in headless Chrome. It skips without Chrome, and fails without Chrome when `CI` is set. Set `AHD_CHROME` to choose the Chrome program. Add a test there for every change to what the page does.
- A test that waits for another thread or process must wait for a signal, e.g., a `threading.Event`, and never for a fixed time.

### The database

- The tables are in `store.py`. When you change a table, raise `SCHEMA_VERSION`. The tool refuses a file with another version and tells the user to start a new file. There is no upgrade code for tables, on purpose. Users keep their runs with `ahd import`, which copies the runs of the old file into the new one by column name.
- A table change that only adds or removes columns needs no change to `ahd import`. Any other change, e.g., a renamed column or a column whose meaning changed, needs a conversion in `transfer.py` with a test. If the old runs cannot be converted, raise `IMPORT_FROM_VERSION` in `store.py` and say so in `CHANGELOG.md`. Add a test like `test_runs_of_an_older_layout_are_imported_by_column_name` in `tests/test_transfer.py` for every new layout.
- The views and the three table macros, `alerts`, `suite_events` and `anomaly_days`, are in `sql/views.sql`. When you change them, raise `VIEWS_VERSION` in `store.py` and put the new version and hash in `test_views_version_is_raised_when_views_sql_changes` in `tests/test_store.py`. The test fails until you do. When the tool opens a file for writing, it replaces the views and the macros of a file with another views version. The views in a file then follow the same rules as the version of the tool that last wrote to it, also after going back to an older version.
- Every statement in `views.sql` must use `CREATE OR REPLACE`. To remove a view or a macro, add a `DROP ... IF EXISTS` statement for it.
- `ahd alerts` opens a file read-only and does not replace its views. `Store.use_current_views()` makes the views and the macros of `views.sql` as temporary ones for its session instead, and DuckDB uses those first. So the command follows the rules of the running version on a file of any views version, also while a reader has the file open. `temporary_views()` in `store.py` turns each `CREATE OR REPLACE` into `CREATE OR REPLACE TEMP` and leaves out each `DROP`. `test_the_current_views_are_made_for_the_session_only` in `tests/test_alerts.py` fails when a statement does not fit.
- A view must only use columns the tables already have. If it needs a new column, that is a table change and needs a new `SCHEMA_VERSION`.
- Every row carries its `run_id`. A run's data never changes after the run, except that `ahd individual` may add a pair.
- Only the calling thread writes to the store. Worker threads only call the API.
- The tool targets DuckDB 2.0 or newer. Use its features freely.

### Alert rules live in three places

The rules for unusual values, large drops, large spikes, zero values and components that never collected data appear in:

1. `src/ahd/render/static/report.js`, which applies them in the page with the two sliders
2. `src/ahd/summary.py`, which selects the candidate rows for the page
3. `src/ahd/sql/views.sql`, which holds the `alerts` macro for your own SQL

Change all three together. `ahd alerts`, `docs/examples/send_alerts.py` and `docs/examples/send_slack.py` print the rows of the `alerts` macro and hold no rule of their own. `test_alert_lists_match_the_alerts_macro` and `test_tiles_match_the_alerts_macro` in `tests/test_report_js.py` fail when the page and the macro disagree. `test_alerts_macro` in `tests/test_summary.py` checks the macro on its own.

The same three places say since when each alert has held: the columns `since`, `days`, `at_least` and `is_new` of the `alerts` macro, the fields `since_days`, `since_open` and `changes` that `summary.py` gives the page, and `sinceOf` in `report.js`, which counts the days of a large drop or spike for the slider. An alert follows one condition: a value of 0, else the direction of its flag, else a change past the threshold. Change the streak in all three together. `test_alerts_macro_says_since_when_each_alert_held` and the tests after it in `tests/test_summary.py` check the macro with hand-computed streaks. `test_page_and_macro_agree_on_since` checks the page data against the macro for every method and sensitivity and several slider settings. In `tests/test_report_js.py`, `test_alert_lists_match_the_alerts_macro` and `test_tiles_match_the_alerts_macro` also compare the Since column, the order and the counts of new alerts, and `test_alert_lists_say_since_when` moves the slider.

The suite-wide events group the alerts of a day. An event is a group of alerts of the same condition, the one the streak follows, with at least `EVENT_MIN` alerts and at least `EVENT_SHARE` of the components that collected data in the run. The rule lives in two places, because the sliders change the drops and spikes in the page: the `event` column of the `alerts` macro with the `suite_events` macro in `src/ahd/sql/views.sql`, and `suiteEvents` in `report.js`, which reads the two numbers from the page data. `EVENT_SHARE` and `EVENT_MIN` are in `src/ahd/summary.py`, and the SQL writes the numbers itself. Change both copies together. `ahd alerts` and `send_alerts.py` read the macros and hold no rule of their own. `tests/test_events.py` checks the macros at the limits for each condition, and `test_the_limits_are_half_and_10` fails when the constants change without the SQL. `test_page_events_match_the_suite_events_macro` in `tests/test_report_js.py` compares the events and the lists of the page with the macros for every method, every day of the page and several slider settings.

The anomaly methods, which give the expected value, the range and the flag of each day, live in two places. One is the `anomaly_days` macro in `src/ahd/sql/views.sql`. The other is `_local_dv` with the `_METHODS` table in `src/ahd/summary.py`. `report.js` and the template hold no rule or text of their own for a method. They read the key, the label, the rule text and the name of the sample from the page data. To add a method, add one branch to the `CASE` in each of the two SQL copies, add its name to the names that `anomaly_days` accepts, and add one entry to `_METHODS`, with tests and docs. The guards are shared by every method, so a branch only gives the size of its sample `n`, the lowest value of the sample, the expected value and the range. A method whose sample needs a value that a window cannot give directly, e.g., the level of `weekday-trend`, adds a column to the CTE before the `CASE`, as `level` does. The minimum sample of guard 1 is `MIN_SAMPLE` in `summary.py` and a written number in `anomaly_days`, because the SQL file cannot read the Python constant. Change both together. `test_a_range_needs_8_earlier_values` fails when they differ. `test_page_alerts_match_the_alerts_macro` and `test_page_and_macro_agree_on_every_day` in `tests/test_summary.py` fail when the two copies disagree. The two tests in `tests/test_report_js.py` above run for every method.

The sensitivity, `low`, `normal` or `high`, scales the width factor of each local method: `low` is 4/3 of the factor of `normal` and `high` is 2/3 of it. The factors live in the same two places. In `summary.py`, each entry of `_METHODS` holds them in `factors`. `_factor_sql` turns them into a `CASE` on `$sensitivity` in the branch of the method, and the rule text names the factor in use. In `anomaly_days`, each branch writes the same `CASE` on `sensitivity` with the numbers. Change both together. The `CASE` stands where the number stood before, e.g., `3 * 1.4826 * mad(...)`, so `normal` gives the results of 0.1.8 to the last digit. Keep that order of the operations, and never compute a factor such as `3 * (4.0 / 3)`. `test_the_sensitivity_scales_the_range` and `test_weekday_trend_scales_its_range_by_the_sensitivity` check hand-computed ranges for each level. `test_normal_is_the_default_sensitivity` checks the default. The agreement tests above and the two tests in `tests/test_report_js.py` run for every method and every level. The sensitivity does not apply to `adobe`: the command line and `build_view` refuse a level other than `normal`, and the macros accept it and change nothing.

### The HTML report

- The report is one file. It loads nothing from the internet, and its Content Security Policy blocks any attempt. Do not add external scripts, fonts or images.
- Write the JavaScript in the same plain ES5 style as the rest of `report.js`.
- Colors are tokens on `:root`, with light and dark versions. Check both themes and a narrow phone width after a layout change.
- Build page text with DOM methods and `textContent`, never with HTML strings from data. Component names and values come from Adobe and must stay inert.

### Writing

All prose in this repository uses a plain style. This covers the README, docs, messages, page text, commit messages and PR descriptions:

- Use simple, everyday words and complete sentences.
- Do not use dashes to join clauses. Use a colon only to introduce a list.
- Do not use jargon. If a technical term is needed, explain it once in plain words.
- Do not use analogies, filler or empty emphasis words.
- Give each idea its own sentence or bullet, and give one example with "e.g." when an example helps.

### Git

- Make each change on its own branch, not on `main`. `main` accepts changes only through a pull request whose checks pass, and nobody can push to it directly. Squash the commits of a pull request into one commit on `main`, e.g., `gh pr merge --squash`.
- Do not merge or push unless the maintainer asks.
- Never add AI attribution of any kind to commits, tags or pull requests, e.g., no `Co-Authored-By` trailer for an AI tool and no "Generated with" line.
- Never commit credentials, database files, reports or the Adobe workbooks. `.gitignore` covers them.
