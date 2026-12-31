"""GSD-297: the generated scoreboard snapshot report (Markdown, byte for byte).

Every catalog here is synthetic and built inside the test.  Nothing in the
render path touches the network or needs Linear credentials.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from domestic_soul_sniper import cli
from domestic_soul_sniper.catalog import classify_path, init_catalog
from domestic_soul_sniper.dupes import duplicate_report
from domestic_soul_sniper.scoreboard import (
    ScoreboardError,
    append_history,
    build_snapshot,
    default_history_path,
    load_history,
    render_markdown,
    write_report,
)

SOURCE = "Unprocessed Photos"

EXPECTED_MARKDOWN = """# Library master list — NAS inventory and cleanup

A generated snapshot of the photo catalog.
Regenerate it with `photo catalog report --out report.md`; do not edit it by hand.

Scope: whole catalog (all sources).

## Snapshot history

Append-only: one row per published snapshot, newest first. 'Hashed this batch' is the increase since the previous row; '% of total library' is confirmed duplicate GB ÷ total library GB.

| snapshot | hashed this batch | hashed candidates | duplicate GB confirmed | % of total library | GB freed |
| --- | ---: | ---: | ---: | ---: | ---: |
| (no rows yet) | — | — | — | — | — |

## Totals

| measure | value |
| --- | ---: |
| files | 4 |
| GB | 3.00 |
| GB freed so far | 0.00 |
| images | 4 |
| videos | 0 |
| other files | 0 |
| folder-months | 2 |

### By format

All 2 formats by size.

| format | files | GB |
| --- | ---: | ---: |
| raf | 2 | 2.00 |
| jpg | 2 | 1.00 |

## Top 20 folder-months by size

Duplicate-reclaimable GB counts confirmed sha256 matches only (2 of 4 candidate files hashed so far), so treat it as a floor.

| folder-month | source | folder | files | images | GB | duplicate-reclaimable GB |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| 2003-03 | Unprocessed Photos | 2003/2003-03 | 2 | 2 | 2.00 | 1.00 |
| 2004-05 | Unprocessed Photos | 2004/2004-05 | 2 | 2 | 1.00 | 0.00 |

## Top 20 folder-months by image count

| folder-month | source | folder | files | images | GB | duplicate-reclaimable GB |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| 2003-03 | Unprocessed Photos | 2003/2003-03 | 2 | 2 | 2.00 | 1.00 |
| 2004-05 | Unprocessed Photos | 2004/2004-05 | 2 | 2 | 1.00 | 0.00 |

## Progress

- [ ] Inventoried — 4 files in the catalog, 2 of 3 scan chunks completed.
- [ ] Hashed — 2 of 4 duplicate-candidate files have a fingerprint (1 exact duplicate group found).
- [ ] Sessionized — 0 files linked to a session.
- [ ] Culled — not tracked in the catalog yet.
- [ ] Exported — not tracked in the catalog yet.
- [ ] Purged — not tracked in the catalog yet; nothing has been deleted.

Nothing in this report moves, renames, tags or deletes an original.
"""




def _insert(
    conn: sqlite3.Connection,
    relative_path: str,
    *,
    size_bytes: int,
    sha256: str | None = None,
    session_ref: str | None = None,
    source: str = SOURCE,
) -> None:
    frame_class, container, is_stub = classify_path(relative_path)
    path = Path(relative_path)
    parts = path.parts
    year = next((int(p) for p in parts if len(p) == 4 and p.isdigit()), None)
    folder_name = next(
        (
            p
            for p in parts
            if len(p) == 7 and p[4] == "-" and p[:4].isdigit() and p[5:].isdigit()
        ),
        "",
    )
    month = int(folder_name[5:7]) if folder_name else None
    folder_ym = f"{year:04d}-{month:02d}" if year and month else None
    conn.execute(
        """
        INSERT INTO files (
            source, relative_path, folder, filename, extension, container,
            frame_class, is_stub, size_bytes, mtime,
            folder_year, folder_month, folder_year_month,
            sha256, hashed_at, session_ref
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source,
            relative_path,
            str(path.parent),
            path.name,
            path.suffix.lower().lstrip("."),
            container,
            frame_class,
            1 if is_stub else 0,
            size_bytes,
            1_700_000_000.0,
            year,
            month,
            folder_ym,
            sha256,
            "2026-12-18T00:00:00Z" if sha256 else None,
            session_ref,
        ),
    )


@pytest.fixture
def fake_catalog(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    try:
        # One confirmed duplicate pair (same size, same sha256) and one unhashed
        # same-size pair still waiting for its fingerprint.
        _insert(conn, "2003/2003-03/a.raf", size_bytes=1_000_000_000, sha256="d1")
        _insert(conn, "2003/2003-03/b.raf", size_bytes=1_000_000_000, sha256="d1")
        _insert(conn, "2004/2004-05/c.jpg", size_bytes=500_000_000)
        _insert(conn, "2004/2004-05/e.jpg", size_bytes=500_000_000)
        conn.executemany(
            "INSERT INTO scan_chunks (source, chunk_path, root_path, status) VALUES (?, ?, ?, ?)",
            [
                (SOURCE, "2003", "/volume1/Family Photos/Unprocessed Photos", "completed"),
                (SOURCE, "2004", "/volume1/Family Photos/Unprocessed Photos", "completed"),
                (SOURCE, "2005", "/volume1/Family Photos/Unprocessed Photos", "pending"),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return db


def test_report_matches_golden_markdown_byte_for_byte(fake_catalog: Path) -> None:
    snapshot = build_snapshot(fake_catalog, history_path=None)
    assert render_markdown(snapshot) == EXPECTED_MARKDOWN


def test_report_is_deterministic_across_runs(fake_catalog: Path, tmp_path: Path) -> None:
    history = tmp_path / "history.jsonl"
    first = write_report(fake_catalog, tmp_path / "one.md", history_path=history)
    second = write_report(fake_catalog, tmp_path / "two.md", history_path=history)

    assert first["markdown"] == second["markdown"]
    assert (tmp_path / "one.md").read_bytes() == (tmp_path / "two.md").read_bytes()
    assert (tmp_path / "one.md").read_text(encoding="utf-8") == EXPECTED_MARKDOWN


def test_snapshot_counts_match_the_catalog(fake_catalog: Path) -> None:
    snapshot = build_snapshot(fake_catalog, history_path=None)

    assert snapshot["totals"]["files"] == 4
    assert snapshot["totals"]["bytes"] == 3_000_000_000
    assert snapshot["totals"]["images"] == 4
    assert snapshot["totals"]["folder_months"] == 2
    assert snapshot["chunks"] == {"completed": 2, "total": 3}
    assert snapshot["dupes"] == {
        "candidate_files": 4,
        "candidates_hashed": 2,
        "exact_groups": 1,
        "reclaimable_bytes": 1_000_000_000,
    }
    assert [row["extension"] for row in snapshot["by_format"]] == ["raf", "jpg"]
    assert snapshot["by_format_rest"] is None
    assert snapshot["top_by_bytes"][0]["folder_month"] == "2003-03"


def test_history_row_appends_and_shows_in_report(
    fake_catalog: Path, tmp_path: Path
) -> None:
    history = tmp_path / "docs" / "history.jsonl"
    result = write_report(
        fake_catalog,
        tmp_path / "report.md",
        history_path=history,
        append_history_day="2026-12-18",
    )

    assert result["history_rows"] == 1
    rows = load_history(history)
    assert rows == [
        {
            "date": "2026-12-18",
            "inventoried_pct": 66.7,
            "hashed_candidates": 2,
            "candidate_files": 4,
            "duplicate_gb": None,
            "duplicate_partial_gb": 1.0,
            "gb_freed": 0.0,
            "files": 4,
            "library_gb": 3.0,
        }
    ]
    markdown = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "| 2026-12-18 | 2 | 2 / 4 | 1.00 GB so far | 33.33% | 0.00 GB |" in markdown
    assert "(no rows yet)" not in markdown


def test_history_shows_full_duplicate_gb_once_every_candidate_is_hashed(
    fake_catalog: Path, tmp_path: Path
) -> None:
    conn = sqlite3.connect(fake_catalog)
    try:
        conn.execute("UPDATE files SET sha256 = 'd2' WHERE relative_path LIKE '2004%c.jpg'")
        conn.execute("UPDATE files SET sha256 = 'd2' WHERE relative_path LIKE '2004%e.jpg'")
        conn.commit()
    finally:
        conn.close()
    history = tmp_path / "history.jsonl"
    result = write_report(
        fake_catalog,
        tmp_path / "report.md",
        history_path=history,
        append_history_day="2026-12-19",
    )

    row = load_history(history)[0]
    assert row["duplicate_gb"] == 1.5
    assert result["appended"] is not None
    markdown = result["markdown"]
    assert "| 2026-12-19 | 4 | 4 / 4 | 1.50 GB | 50.00% | 0.00 GB |" in markdown
    assert "- [x] Hashed" in markdown
    assert "(all 4 candidate files hashed)" in markdown


def test_history_table_lists_newest_row_first(fake_catalog: Path, tmp_path: Path) -> None:
    history = tmp_path / "history.jsonl"
    out = tmp_path / "report.md"
    write_report(
        fake_catalog,
        out,
        history_path=history,
        append_history_day="2026-12-18",
    )
    conn = sqlite3.connect(fake_catalog)
    try:
        conn.execute("UPDATE files SET sha256 = 'h1' WHERE relative_path LIKE '2003%a.jpg'")
        conn.execute("UPDATE files SET sha256 = 'h1' WHERE relative_path LIKE '2003%b.jpg'")
        conn.commit()
    finally:
        conn.close()
    write_report(
        fake_catalog,
        out,
        history_path=history,
        append_history_day="2026-12-19",
    )

    assert [row["date"] for row in load_history(history)] == ["2026-12-18", "2026-12-19"]
    markdown = out.read_text(encoding="utf-8")
    table_start = markdown.index("## Snapshot history")
    table_end = markdown.index("## Totals")
    table = markdown[table_start:table_end]
    assert table.index("| 2026-12-19 |") < table.index("| 2026-12-18 |")
    lines = [line for line in table.splitlines() if line.startswith("| 2026-")]
    assert lines[0].startswith("| 2026-12-19 |")
    assert lines[1].startswith("| 2026-12-18 |")
    assert lines[0].split("|")[2].strip() == str(
        load_history(history)[1]["hashed_candidates"]
        - load_history(history)[0]["hashed_candidates"]
    )


def test_history_is_append_only_and_rejects_older_dates(tmp_path: Path) -> None:
    history = tmp_path / "history.jsonl"
    append_history(history, {"date": "2026-12-18", "inventoried_pct": 100.0})
    append_history(history, {"date": "2026-12-20", "inventoried_pct": 100.0})

    with pytest.raises(ScoreboardError, match="earlier than the last history row"):
        append_history(history, {"date": "2026-12-19", "inventoried_pct": 100.0})

    assert [row["date"] for row in load_history(history)] == ["2026-12-18", "2026-12-20"]


def test_bad_history_file_fails_loudly(tmp_path: Path) -> None:
    history = tmp_path / "history.jsonl"
    history.write_text("not json\n", encoding="utf-8")
    with pytest.raises(ScoreboardError, match="not valid JSON"):
        load_history(history)

    history.write_text('{"inventoried_pct": 100}\n', encoding="utf-8")
    with pytest.raises(ScoreboardError, match="date field"):
        load_history(history)


def test_cli_report_out_writes_report_without_linear_credentials(
    fake_catalog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    for name in ("LINEAR_API_TOKEN", "LINEAR_API_KEY", "MCP_LINEAR_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    out = tmp_path / "report.md"
    history = tmp_path / "history.jsonl"

    code = cli.main(
        [
            "catalog",
            "report",
            "--db",
            str(fake_catalog),
            "--out",
            str(out),
            "--history",
            str(history),
        ]
    )

    assert code == 0
    assert out.read_text(encoding="utf-8") == EXPECTED_MARKDOWN
    assert capsys.readouterr().out == EXPECTED_MARKDOWN
    assert not history.exists()


def test_cli_report_out_json_summary(
    fake_catalog: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "report.md"
    code = cli.main(
        [
            "catalog",
            "report",
            "--db",
            str(fake_catalog),
            "--out",
            str(out),
            "--history",
            str(tmp_path / "history.jsonl"),
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["out"] == str(out)
    assert payload["bytes"] == len(EXPECTED_MARKDOWN.encode("utf-8"))
    assert payload["totals"]["files"] == 4
    assert payload["appended"] is None


def test_cli_append_history_rewrites_report_and_keeps_order(
    fake_catalog: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "report.md"
    history = tmp_path / "history.jsonl"
    base = [
        "catalog",
        "report",
        "--db",
        str(fake_catalog),
        "--out",
        str(out),
        "--history",
        str(history),
        "--append-history",
    ]

    assert cli.main(base + ["--history-date", "2026-12-18"]) == 0
    capsys.readouterr()
    assert cli.main(base + ["--history-date", "2026-12-19"]) == 0
    capsys.readouterr()

    rows = load_history(history)
    assert [row["date"] for row in rows] == ["2026-12-18", "2026-12-19"]
    markdown = out.read_text(encoding="utf-8")
    assert markdown.index("| 2026-12-19 |") < markdown.index("| 2026-12-18 |")

    assert cli.main(base + ["--history-date", "2026-12-01"]) == 1
    capsys.readouterr()
    assert [row["date"] for row in load_history(history)] == [
        "2026-12-18",
        "2026-12-19",
    ]


def test_cli_rejects_chunk_with_out_and_append_without_out(
    fake_catalog: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "report.md"
    history = tmp_path / "history.jsonl"

    assert (
        cli.main(
            [
                "catalog",
                "report",
                "--db",
                str(fake_catalog),
                "--out",
                str(out),
                "--history",
                str(history),
                "--chunk",
                "2003",
            ]
        )
        == 2
    )
    assert "--chunk is not supported" in capsys.readouterr().err

    assert (
        cli.main(
            [
                "catalog",
                "report",
                "--db",
                str(fake_catalog),
                "--history",
                str(history),
                "--append-history",
            ]
        )
        == 2
    )
    assert "needs --out PATH" in capsys.readouterr().err
    assert not out.exists()
    assert not history.exists()


def test_cli_plain_report_still_prints_folder_totals(
    fake_catalog: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["catalog", "report", "--db", str(fake_catalog)]) == 0
    output = capsys.readouterr().out
    assert "scope:" in output
    assert "Library master list" not in output


def test_report_requires_an_initialized_catalog(tmp_path: Path) -> None:
    missing = tmp_path / "nope.db"
    with pytest.raises(ScoreboardError, match="not initialized"):
        build_snapshot(missing, history_path=None)

    assert (
        cli.main(
            ["catalog", "report", "--db", str(missing), "--out", str(tmp_path / "r.md")]
        )
        == 1
    )


def test_reclaimable_credited_by_folder_not_just_month_label(tmp_path: Path) -> None:
    """Two folders can share a month label; only the one that holds the extra copy is credited."""
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    try:
        _insert(conn, "2014/2014-03/a.jpg", size_bytes=1_000_000_000, sha256="s1")
        _insert(conn, "2014/2004/2004-03/b.jpg", size_bytes=1_000_000_000, sha256="s1")
        conn.commit()
    finally:
        conn.close()

    snapshot = build_snapshot(db, history_path=None)
    rows = {row["folder"]: row for row in snapshot["top_by_bytes"]}

    assert rows["2014/2014-03"]["folder_month"] == "2014-03"
    assert rows["2014/2004/2004-03"]["folder_month"] == "2014-03"
    assert rows["2014/2014-03"]["reclaimable_bytes"] == 0  # keeper lives here
    assert rows["2014/2004/2004-03"]["reclaimable_bytes"] == 1_000_000_000

    report = duplicate_report(db)
    by_folder = {
        (m["source"], m["folder"], m["folder_month"]): m["reclaimable_bytes"]
        for m in report["months"]
    }
    assert by_folder[(SOURCE, "2014/2014-03", "2014-03")] == 0
    assert by_folder[(SOURCE, "2014/2004/2004-03", "2014-03")] == 1_000_000_000


def test_reclaimable_on_folder_without_a_month_label(tmp_path: Path) -> None:
    """A duplicate pair in a folder with no month label still shows its reclaimable GB."""
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    try:
        _insert(conn, "Flickr Backup/a.jpg", size_bytes=500, sha256="s2")
        _insert(conn, "Flickr Backup/b.jpg", size_bytes=500, sha256="s2")
        conn.commit()
    finally:
        conn.close()

    snapshot = build_snapshot(db, history_path=None)
    rows = {row["folder"]: row for row in snapshot["top_by_bytes"]}

    assert rows["Flickr Backup"]["folder_month"] is None
    assert rows["Flickr Backup"]["reclaimable_bytes"] == 500


def test_source_scope_filters_chunk_and_session_counts(fake_catalog: Path) -> None:
    conn = sqlite3.connect(fake_catalog)
    try:
        conn.execute(
            "UPDATE files SET session_ref = 'sess-1' WHERE relative_path IN "
            "('2003/2003-03/a.raf', '2003/2003-03/b.raf')"
        )
        _insert(
            conn,
            "2005/2005-01/t.raf",
            size_bytes=100,
            sha256="tt",
            session_ref="sess-2",
            source="tommy",
        )
        conn.execute(
            "INSERT INTO scan_chunks (source, chunk_path, root_path, status) VALUES (?, ?, ?, ?)",
            ("tommy", "2005", "/volume1/Family Photos/tommy", "completed"),
        )
        conn.commit()
    finally:
        conn.close()

    scoped = build_snapshot(fake_catalog, source="tommy", history_path=None)
    assert scoped["chunks"] == {"completed": 1, "total": 1}
    assert scoped["counts"] == {"hashed_files": 1, "session_files": 1}

    whole = build_snapshot(fake_catalog, history_path=None)
    assert whole["chunks"] == {"completed": 3, "total": 4}
    assert whole["counts"] == {"hashed_files": 3, "session_files": 3}


def test_default_history_path_points_at_the_repo_docs_file() -> None:
    path = default_history_path()
    assert path is not None
    assert path.as_posix().endswith("docs/scoreboard-history.jsonl")
