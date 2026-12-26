"""GSD-302: On This Day home view over the catalog."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, web
from domestic_soul_sniper.catalog import init_catalog
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.home import (
    FRAME_STATES,
    build_on_this_day_home,
    catalog_coverage,
    default_month_day,
)
from domestic_soul_sniper.scanner import scan_local
from domestic_soul_sniper.session import Session, save_session

SOURCE = "Family Photos"

#: Synthetic frames spread across years and states.  Every entry is
#: (share-relative path, state the home view should report).
FIXTURE_PATHS = (
    "1970/1970-01/1970-01-02T05-00-00_epoch.jpg",
    "2004/2004-01/2004-01-02T07-44-45_fin.jpg",
    "2004/2004-01/2004-01-02T08-00-00_sess.jpg",
    "2004/2004-01/2004-01-02T09-00-00_back.jpg",
    "2007/2007-03/2007-03-15T10-00-00_mar.jpg",
    "2011/2011-01/2011-01-05T10-00-00_jan.jpg",
    "2011/2011-01/unlabeled.jpg",
)

JPEG_BYTES = b"\xff\xd8\xff\xd9 fake jpeg for tests"


def _write(path: Path, payload: bytes = JPEG_BYTES) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _build_fixture(tmp_path: Path) -> dict:
    """Catalog + archive sessions + proxy cache shared by the tests."""
    root = tmp_path / SOURCE
    for rel in FIXTURE_PATHS:
        _write(root / rel, b"x" * 64)
    db = tmp_path / "catalog.db"
    init_catalog(db)
    scan_local(root, db, source=SOURCE)

    archive_root = tmp_path / "archive"
    session_dir = archive_root / "2004" / "2004-01-02-roll"
    session = Session(name="roll", date="2004-01-02", path=str(session_dir))
    session.ensure_dirs()
    save_session(session)
    # Finished frame: its export web JPEG sits in the session.
    _write(session.export_web_dir() / "2004-01-02T07-44-45_fin_web.jpg")
    # In-session frame: proof only, no export yet.
    _write(session.proof_neutral_dir() / "2004-01-02T08-00-00_sess.jpg")

    proxy_root = tmp_path / "proxies"
    _write(
        proxy_root
        / SOURCE
        / "2004"
        / "2004-01"
        / "2004-01-02T09-00-00_back.jpg"
    )

    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE files SET session_ref = ? WHERE filename IN (?, ?)",
        (
            str(session_dir),
            "2004-01-02T07-44-45_fin.jpg",
            "2004-01-02T08-00-00_sess.jpg",
        ),
    )
    conn.commit()
    conn.close()

    return {
        "root": root,
        "db": db,
        "archive_root": archive_root,
        "proxy_root": proxy_root,
        "session_dir": session_dir,
    }


def _home(fixture: dict, month_day: str = "01-02") -> dict:
    return build_on_this_day_home(
        fixture["db"],
        month_day=month_day,
        archive_root=fixture["archive_root"],
        proxy_root=fixture["proxy_root"],
    )


def _frames_by_name(payload: dict) -> dict[str, dict]:
    return {
        frame["filename"]: frame
        for year in payload["years"]
        for frame in year["frames"]
    }


# ---------------------------------------------------------------------------
# Query: states, fallback labels, previews, click-through
# ---------------------------------------------------------------------------


def test_home_lists_frames_across_multiple_years(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    home = _home(fixture)
    assert home["initialized"] is True
    assert home["month_day"] == "01-02"
    assert home["total"] == 4
    years_with_frames = [y["year"] for y in home["years"] if y["frames"]]
    assert years_with_frames == [1970, 2004]
    assert {f["dt"][:10] for f in home["frames"]} == {"1970-01-02", "2004-01-02"}


def test_frame_states_are_correct(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    home = _home(fixture)
    frames = _frames_by_name(home)
    assert frames["2004-01-02T07-44-45_fin.jpg"]["state"] == "finished"
    assert frames["2004-01-02T08-00-00_sess.jpg"]["state"] == "in_session"
    assert frames["2004-01-02T09-00-00_back.jpg"]["state"] == "backlog"
    assert frames["1970-01-02T05-00-00_epoch.jpg"]["state"] == "needs_date_fix"
    assert home["state_counts"] == {
        "finished": 1,
        "in_session": 1,
        "needs_date_fix": 1,
        "backlog": 1,
    }
    assert set(home["state_counts"]) == set(FRAME_STATES)


def test_dual_variant_export_subfolders_count_as_finished(tmp_path: Path) -> None:
    """GSD-308: dual sessions export to export/{print,web}/{mono,color}."""
    fixture = _build_fixture(tmp_path)
    session = Session(
        name="dual",
        date="2004-01-02",
        path=str(fixture["archive_root"] / "2004" / "2004-01-02-dual"),
        color_stock="pro-neg-hi",
    )
    session.ensure_dirs()
    save_session(session)
    # One frame exported only to a color web folder, one only to a mono print
    # folder: both must still read as finished, with no flat export anywhere.
    color_web = _write(
        session.export_web_variant_dir("color") / "2004-01-02T08-00-00_sess_web.jpg"
    )
    mono_print = _write(
        session.export_print_variant_dir("mono")
        / "2004-01-02T07-44-45_fin_print.jpg"
    )
    conn = sqlite3.connect(fixture["db"])
    conn.execute(
        "UPDATE files SET session_ref = ? WHERE filename IN (?, ?)",
        (
            str(session.root()),
            "2004-01-02T07-44-45_fin.jpg",
            "2004-01-02T08-00-00_sess.jpg",
        ),
    )
    conn.commit()
    conn.close()

    home = _home(fixture)
    frames = _frames_by_name(home)
    fin = frames["2004-01-02T07-44-45_fin.jpg"]
    sess = frames["2004-01-02T08-00-00_sess.jpg"]
    assert fin["state"] == "finished"
    assert sess["state"] == "finished"
    assert fin["export_path"] == str(mono_print.resolve())
    assert sess["export_path"] == str(color_web.resolve())
    assert sess["preview"]["kind"] == "export"
    assert home["state_counts"]["finished"] == 2
    assert home["state_counts"]["in_session"] == 0


def test_preview_availability_reports_local_vs_nas_pull(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    frames = _frames_by_name(_home(fixture))

    finished = frames["2004-01-02T07-44-45_fin.jpg"]
    assert finished["preview"]["available"] is True
    assert finished["preview"]["kind"] == "export"
    assert finished["preview"]["path"].endswith("2004-01-02T07-44-45_fin_web.jpg")
    assert finished["export_path"] == finished["preview"]["path"]

    in_session = frames["2004-01-02T08-00-00_sess.jpg"]
    assert in_session["preview"]["kind"] == "session_proof"
    assert in_session["preview"]["available"] is True

    backlog = frames["2004-01-02T09-00-00_back.jpg"]
    assert backlog["preview"]["kind"] == "local_proxy"
    assert backlog["preview"]["available"] is True
    assert "proxies" in backlog["preview"]["path"]

    epoch = frames["1970-01-02T05-00-00_epoch.jpg"]
    assert epoch["preview"]["available"] is False
    assert epoch["preview"]["kind"] == "nas_pull"
    assert epoch["preview"]["label"] == "pull from NAS"
    assert epoch["preview"]["path"] is None


def test_fallback_date_is_labelled_as_a_guess(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)

    # Folder-only date (no date in filename): labelled as a guess.
    jan_first = _frames_by_name(_home(fixture, "01-01"))
    guess = jan_first["unlabeled.jpg"]
    assert guess["date_source"] == "folder"
    assert guess["date_label"] == "folder month (guess)"
    assert guess["date_fallback"] is True
    assert guess["date_trusted"] is False
    assert guess["state"] == "needs_date_fix"

    # Epoch-looking filename year: low confidence, labelled fallback too.
    epoch = _frames_by_name(_home(fixture, "01-02"))["1970-01-02T05-00-00_epoch.jpg"]
    assert epoch["date_fallback"] is True
    assert epoch["confidence_label"] == "low"

    # Trusted filename date: no fallback flag.
    fin = _frames_by_name(_home(fixture, "01-02"))["2004-01-02T07-44-45_fin.jpg"]
    assert fin["date_source"] == "filename"
    assert fin["date_label"] == "filename date"
    assert fin["date_fallback"] is False
    assert fin["date_trusted"] is True


def test_click_through_never_dead_ends(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    home = _home(fixture)
    frames = _frames_by_name(home)
    session_dir = fixture["session_dir"]

    finished = frames["2004-01-02T07-44-45_fin.jpg"]
    assert finished["links"]["export"] is not None
    assert finished["links"]["export"].startswith("/preview?")
    assert finished["links"]["session"] == (
        "/?session=" + urllib.parse.quote(str(session_dir))
    )

    in_session = frames["2004-01-02T08-00-00_sess.jpg"]
    assert in_session["links"]["session"] is not None
    assert in_session["links"]["export"] is None
    assert in_session["links"]["strip"].startswith("/strip?day=2004-01-02")

    backlog = frames["2004-01-02T09-00-00_back.jpg"]
    assert backlog["links"]["session"] is None
    assert backlog["links"]["strip"] == (
        "/strip?day=2004-01-02&frame="
        + urllib.parse.quote("2004/2004-01/2004-01-02T09-00-00_back.jpg")
    )
    assert backlog["links"]["preview"].startswith("/preview?")

    epoch = frames["1970-01-02T05-00-00_epoch.jpg"]
    assert epoch["links"]["preview"] is None
    assert epoch["links"]["export"] is None
    assert epoch["links"]["strip"].startswith("/strip?day=1970-01-02")


# ---------------------------------------------------------------------------
# Coverage: gaps stay visible
# ---------------------------------------------------------------------------


def test_years_list_keeps_empty_years_and_gaps_visible(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    home = _home(fixture)
    statuses = {y["year"]: y["status"] for y in home["years"]}

    assert statuses[1970] == "frames"
    assert statuses[2004] == "frames"
    # 2007 was scanned, but only March: January is a coverage gap.
    assert statuses[2007] == "month_not_scanned"
    assert home["years"][[y["year"] for y in home["years"]].index(2007)][
        "files_in_month"
    ] == 0
    # 2011 has January scanned, just no captures on the 2nd: an honest empty year.
    assert statuses[2011] == "no_frames"
    assert home["years"][[y["year"] for y in home["years"]].index(2011)][
        "month_scanned"
    ] is True
    # Years between coverage with no catalog rows are gaps, not silence.
    assert statuses[1990] == "year_not_in_catalog"
    assert statuses[2005] == "year_not_in_catalog"

    gap_map = {gap["year"]: gap["reason"] for gap in home["gaps"]}
    assert gap_map[2007] == "month_not_scanned"
    assert gap_map[2005] == "year_not_in_catalog"
    assert 2011 not in gap_map  # scanned month, just no frames


def test_coverage_reports_percentages_and_partial_flag(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    coverage = catalog_coverage(fixture["db"], source=SOURCE)
    assert coverage["catalog_files"] == 7
    assert coverage["dated_files"] == 7
    assert coverage["dated_pct"] == 100.0
    # The epoch frame and the folder-only frame are not trusted dates.
    assert coverage["trusted_date_files"] == 5
    assert coverage["trusted_date_pct"] == pytest.approx(71.4)
    assert coverage["chunks_total"] == 4  # 1970, 2004, 2007, 2011
    assert coverage["chunks_completed"] == 4
    assert coverage["chunks_pct"] == 100.0
    assert coverage["partial"] is True
    assert (coverage["year_min"], coverage["year_max"]) == (1970, 2011)

    home = _home(fixture)
    assert home["coverage"]["trusted_date_pct"] == pytest.approx(71.4)
    assert home["coverage"]["partial"] is True


def test_uninitialized_catalog_is_honest(tmp_path: Path) -> None:
    home = build_on_this_day_home(tmp_path / "missing.db", month_day="01-02")
    assert home["initialized"] is False
    assert home["years"] == []
    assert home["frames"] == []
    assert home["coverage"]["initialized"] is False
    assert home["state_counts"] == {state: 0 for state in FRAME_STATES}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_on_this_day_day_flag_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _build_fixture(tmp_path)
    cfg = UserConfig(
        catalog_path=str(fixture["db"]),
        archive_root=str(fixture["archive_root"]),
        proxy_root=str(fixture["proxy_root"]),
    )
    monkeypatch.setattr(cli, "load_config", lambda: cfg)

    code = cli.main(["catalog", "on-this-day", "--day", "01-02", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["month_day"] == "01-02"
    assert payload["total"] == 4
    assert payload["state_counts"]["finished"] == 1
    assert payload["state_counts"]["in_session"] == 1
    assert payload["state_counts"]["backlog"] == 1
    assert payload["state_counts"]["needs_date_fix"] == 1
    assert "coverage" in payload and "years" in payload

    # Positional day still works, human output carries coverage and states.
    assert cli.main(["catalog", "on-this-day", "01-02"]) == 0
    human = capsys.readouterr().out
    assert "day:      01-02" in human
    assert "coverage:" in human
    assert "(partial coverage)" in human
    assert "[finished]" in human

    # No day given: defaults to today's month-day.
    assert cli.main(["catalog", "on-this-day", "--json"]) == 0
    today_payload = json.loads(capsys.readouterr().out)
    assert today_payload["month_day"] == default_month_day()

    # Bad day is a clean error, not a traceback.
    assert cli.main(["catalog", "on-this-day", "13-40"]) == 2
    assert "error:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Web: /today landing page, /api/on-this-day, /preview, click-through targets
# ---------------------------------------------------------------------------


def test_web_today_view_and_preview(tmp_path: Path) -> None:
    fixture = _build_fixture(tmp_path)
    cfg = UserConfig(
        catalog_path=str(fixture["db"]),
        archive_root=str(fixture["archive_root"]),
        proxy_root=str(fixture["proxy_root"]),
    )
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        page = urllib.request.urlopen(f"{base}/today").read().decode()
        assert "On This Day" in page
        assert "/api/on-this-day" in page

        # The cull UI accepts a session click-through and the strip page a day.
        cull = urllib.request.urlopen(f"{base}/").read().decode()
        assert "WANT_SESSION" in cull
        # On This Day lives in the calendar pane (sidebar redesign dropped
        # the mode tabs and the duplicate link).
        assert 'data-pane="calendar"' in cull
        assert '<a href="/today"' not in cull
        strip_page = urllib.request.urlopen(f"{base}/strip").read().decode()
        assert "QDAY" in strip_page

        payload = json.loads(
            urllib.request.urlopen(
                f"{base}/api/on-this-day?month_day=01-02"
            ).read().decode()
        )
        assert payload["total"] == 4
        assert payload["state_counts"]["finished"] == 1
        assert payload["coverage"]["partial"] is True
        frames = _frames_by_name(payload)

        # Today's day is the default when no day is passed.
        default_payload = json.loads(
            urllib.request.urlopen(f"{base}/api/on-this-day").read().decode()
        )
        assert default_payload["month_day"] == default_month_day()

        backlog = frames["2004-01-02T09-00-00_back.jpg"]
        proxy_query = urllib.parse.parse_qs(
            urllib.parse.urlparse(backlog["links"]["preview"]).query
        )
        assert proxy_query["source"] == [SOURCE]
        served = urllib.request.urlopen(
            f"{base}{backlog['links']['preview']}"
        ).read()
        assert served == JPEG_BYTES

        # Finished frame export is served from the session export directory.
        finished = frames["2004-01-02T07-44-45_fin.jpg"]
        assert urllib.request.urlopen(f"{base}{finished['links']['export']}").read() == JPEG_BYTES

        # Root cause of a NAS pull: no local image, clean 404.
        epoch = frames["1970-01-02T05-00-00_epoch.jpg"]
        query = urllib.parse.urlencode(
            {"source": epoch["source"], "path": epoch["relative_path"]}
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/preview?{query}")
        assert excinfo.value.code == 404

        # A backlog frame opens the neighbour-day strip (cull context), not a dead end.
        strip_url = f"{base}{backlog['links']['strip']}"
        strip_html = urllib.request.urlopen(strip_url).read().decode()
        assert "photo date strip" in strip_html
        strip_data = json.loads(
            urllib.request.urlopen(f"{base}/api/strip?day=2004-01-02").read().decode()
        )
        assert strip_data["selected_day"] == "2004-01-02"
        selected = next(d for d in strip_data["days"] if d["role"] == "selected")
        assert any(
            f["relative_path"] == backlog["relative_path"] for f in selected["frames"]
        )

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/on-this-day?month_day=13-40")
        assert excinfo.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_preview_lookup_reuses_one_session_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each /preview request must not rescan every session folder."""
    fixture = _build_fixture(tmp_path)
    from domestic_soul_sniper import home as home_mod

    home_mod.clear_session_index_cache()
    calls = {"n": 0}
    real_build = home_mod.build_session_index

    def counting(archive_root):
        calls["n"] += 1
        return real_build(archive_root)

    monkeypatch.setattr(home_mod, "build_session_index", counting)
    try:
        first = home_mod.resolve_preview_file(
            fixture["db"],
            source=SOURCE,
            relative_path="2004/2004-01/2004-01-02T07-44-45_fin.jpg",
            archive_root=fixture["archive_root"],
            proxy_root=fixture["proxy_root"],
        )
        second = home_mod.resolve_preview_file(
            fixture["db"],
            source=SOURCE,
            relative_path="2004/2004-01/2004-01-02T07-44-45_fin.jpg",
            archive_root=fixture["archive_root"],
            proxy_root=fixture["proxy_root"],
        )
        assert first == second and first is not None and first.is_file()
        assert calls["n"] == 1

        # The cached index expires, so a new session is seen after the TTL.
        home_mod.cached_session_index(fixture["archive_root"], ttl=0, now=10**9)
        assert calls["n"] == 2
    finally:
        home_mod.clear_session_index_cache()
