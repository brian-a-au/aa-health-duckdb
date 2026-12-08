"""Make the example report for GitHub Pages: one whole report from synthetic data.

The report is the real page of the installed ahd, with the synthetic runs of
scripts/make_showcase.py. No Adobe API, credential or customer data is used. It needs no
Chrome and no FFmpeg. The pages workflow runs it with the latest release.

Run: uv run python scripts/make_demo.py --out site
"""

from __future__ import annotations

import argparse
import importlib.util
import tempfile
from pathlib import Path

from ahd.fetch import _tool_version as tool_version
from ahd.render.html import render_html
from ahd.summary import build_view

NAME = "Example Retail (synthetic data)"


def _showcase():
    """scripts/make_showcase.py, which makes the synthetic runs."""
    path = Path(__file__).resolve().parent / "make_showcase.py"
    spec = importlib.util.spec_from_file_location("make_showcase", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make(out_dir: Path) -> Path:
    """Write index.html with the report, and .nojekyll, into out_dir. Gives the page."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ahd-demo-") as tmp:
        store, rid = _showcase().build_store(Path(tmp) / "demo.duckdb", NAME, tool_version())
        try:
            html = render_html(build_view(store, rid))
        finally:
            store.con.close()
    page = out_dir / "index.html"
    page.write_text(html, encoding="utf-8")
    # GitHub Pages serves the files as they are, without Jekyll.
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    return page


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("site"))
    page = make(parser.parse_args().out)
    print(f"Wrote {page}")


if __name__ == "__main__":
    main()
