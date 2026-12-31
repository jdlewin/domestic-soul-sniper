"""GSD-320: catalog cull marks, library view, On This Day inside the cull UI.

Marks live on the catalog row (``cull_state``, ``cull_marked_at``,
``cull_mark_source``) and ride through snapshots and restore.  The library
endpoint pages 60 rows at a time with filters and a header count line.  On
This Day is a mode of the cull page, not a second page.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import snapshot, thumbs, web
from domestic_soul_sniper.catalog import (
    SCHEMA_VERSION,
    apply_frame_correction,
    catalog_library,
    catalog_months,
    catalog_on_this_day,
    init_catalog,
    neighbor_strip,
    set_cull_mark,
)
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import scan_local
from domestic_soul_sniper.snapshot import (
    create_snapshot,
    merge_file_rows,
    restore_snapshot,
)

SOURCE = "Family Photos"

FIXTURE_PATHS = (
    "2021/2021-09/2021-09-19T12-00-00_a.jpg",
    "2021/2021-09/2021-09-19T12-05-00_b.RAF",
    "2021/2021-09/2021-09-20T09-00-00_c.jpg",
    "2020/2020-09/2020-09-19T08-00-00_d.heic",
    "2020/2020-01/2020-01-05T08-00-00_e.png",
)
JPG_REL = FIXTURE_PATHS[0]
RAW_REL = FIXTURE_PATHS[1]
MULTI_DAY = FIXTURE_PATHS[3]


def _fixture(tmp_path: Path) -> dict:
    root = tmp_path / "nas" / SOURCE
    for index, rel in enumerate(FIXTURE_PATHS):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8" + b"x" * (200 + index))
    db = tmp_path / "catalog.db"
    init_catalog(db)
    scan_local(root, db, source=SOURCE)
    cfg = UserConfig(
        catalog_path=str(db),
        archive_root=str(tmp_path / "archive"),
        nas_host="lewinarchives",
        tools={},
    )
    return {"root": root, "db": db, "cfg": cfg}


def _mark(db: Path, rel: str, state: str, **kwargs) -> dict:
    return set_cull_mark(
        db, source=SOURCE, relative_path=rel, state=state, **kwargs
    )


def _row(db: Path, rel: str) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT cull_state, cull_marked_at, cull_mark_source FROM files "
            "WHERE source = ? AND relative_path = ?",
            (SOURCE, rel),
        ).fetchone()
    finally:
        conn.close()
    return dict(row)


def _serve(cfg: UserConfig):
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


def _get_json(url: str) -> dict:
    return json.loads(urllib.request.urlopen(url).read())


def _post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    return json.loads(urllib.request.urlopen(request).read())


# ---------------------------------------------------------------------------
# Marks on the catalog row
# ---------------------------------------------------------------------------


def test_mark_writes_state_stamp_and_source(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]

    kept = _mark(
        db, JPG_REL, "keep", mark_source="library", marked_at="2026-12-19T20:00:00Z"
    )
    assert kept["cull_state"] == "keep"
    assert kept["cull_mark_source"] == "library"
    assert _row(db, JPG_REL) == {
        "cull_state": "keep",
        "cull_marked_at": "2026-12-19T20:00:00Z",
        "cull_mark_source": "library",
    }
    assert _row(db, RAW_REL)["cull_state"] is None

    cleared = _mark(
        db, JPG_REL, "clear", mark_source="onthisday", marked_at="2026-12-19T20:05:00Z"
    )
    assert cleared["cull_state"] is None
    row = _row(db, JPG_REL)
    assert row["cull_state"] is None
    # A clear still stamps the time so an older mark cannot come back on merge.
    assert row["cull_marked_at"] == "2026-12-19T20:05:00Z"
    assert row["cull_mark_source"] == "onthisday"


def test_mark_rejects_unknown_rows_paths_and_bad_states(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    for bad in ("../secret.jpg", "/etc/passwd", "2021/09/../../x.jpg", ""):
        with pytest.raises(ValueError, match="bad catalog path"):
            _mark(db, bad, "keep")
    with pytest.raises(ValueError, match="not a catalog row"):
        _mark(db, "2021/2021-09/not-in-catalog.jpg", "keep")
    with pytest.raises(ValueError, match="not a catalog row"):
        set_cull_mark(db, source="no such source", relative_path=JPG_REL, state="keep")
    with pytest.raises(ValueError, match="keep, reject or clear"):
        _mark(db, JPG_REL, "maybe")


def test_rescan_and_date_fix_keep_marks(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    _mark(db, JPG_REL, "keep", mark_source="library")
    _mark(db, RAW_REL, "reject", mark_source="library")

    scan_local(fixture["root"], db, source=SOURCE)
    assert _row(db, JPG_REL)["cull_state"] == "keep"
    assert _row(db, RAW_REL)["cull_state"] == "reject"

    apply_frame_correction(
        db,
        frame=JPG_REL,
        corrected_dt="2021-09-19 12:30:00",
        source=SOURCE,
    )
    assert _row(db, JPG_REL)["cull_state"] == "keep"
    assert _row(db, JPG_REL)["cull_mark_source"] == "library"


# ---------------------------------------------------------------------------
# Snapshot round-trip and merge rules
# ---------------------------------------------------------------------------


def test_marks_round_trip_through_snapshot_restore(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    _mark(db, JPG_REL, "keep", mark_source="library", marked_at="2026-12-19T20:00:00Z")
    _mark(db, RAW_REL, "reject", mark_source="onthisday", marked_at="2026-12-19T20:01:00Z")

    snap = tmp_path / "snap"
    create_snapshot(db, snap, snapshot_id="20261219T201000Z")
    manifest = snapshot.load_manifest(snap)
    assert manifest["schema_version"] == SCHEMA_VERSION

    restored = tmp_path / "restored.db"
    restore_snapshot(snap, restored)
    assert _row(restored, JPG_REL) == {
        "cull_state": "keep",
        "cull_marked_at": "2026-12-19T20:00:00Z",
        "cull_mark_source": "library",
    }
    assert _row(restored, RAW_REL) == {
        "cull_state": "reject",
        "cull_marked_at": "2026-12-19T20:01:00Z",
        "cull_mark_source": "onthisday",
    }
    assert _row(restored, MULTI_DAY)["cull_state"] is None


def _merge_row(**overrides) -> dict:
    row = {
        "source": SOURCE,
        "relative_path": JPG_REL,
        "updated_at": "2026-12-19T20:00:00Z",
        "cull_state": None,
        "cull_marked_at": None,
        "cull_mark_source": None,
    }
    row.update(overrides)
    return row


def test_merge_newest_mark_wins() -> None:
    older = _merge_row(
        cull_state="keep",
        cull_marked_at="2026-12-19T20:00:00Z",
        cull_mark_source="library",
    )
    newer = _merge_row(
        cull_state="reject",
        cull_marked_at="2026-12-19T20:10:00Z",
        cull_mark_source="onthisday",
        updated_at="2026-12-18T00:00:00Z",
    )
    for pair in ((older, newer), (newer, older)):
        (merged,) = merge_file_rows(pair)
        assert merged["cull_state"] == "reject"
        assert merged["cull_marked_at"] == "2026-12-19T20:10:00Z"
        assert merged["cull_mark_source"] == "onthisday"


def test_merge_newer_clear_beats_older_mark() -> None:
    older_keep = _merge_row(
        cull_state="keep",
        cull_marked_at="2026-12-19T20:00:00Z",
        cull_mark_source="library",
    )
    newer_clear = _merge_row(
        cull_state=None,
        cull_marked_at="2026-12-19T20:30:00Z",
        cull_mark_source="library",
    )
    for pair in ((older_keep, newer_clear), (newer_clear, older_keep)):
        (merged,) = merge_file_rows(pair)
        assert merged["cull_state"] is None
        assert merged["cull_marked_at"] == "2026-12-19T20:30:00Z"

    # A row that was never marked cannot beat a stamped mark.
    marked = _merge_row(
        cull_state="keep",
        cull_marked_at="2026-12-19T19:00:00Z",
        cull_mark_source="library",
    )
    never = _merge_row(updated_at="2026-12-19T23:00:00Z")
    (merged,) = merge_file_rows((never, marked))
    assert merged["cull_state"] == "keep"
    assert merged["cull_marked_at"] == "2026-12-19T19:00:00Z"

    # Two unmarked rows stay unmarked.
    (merged,) = merge_file_rows((_merge_row(), _merge_row()))
    assert merged["cull_state"] is None and merged["cull_marked_at"] is None


def test_merge_keeps_a_reclaim_tombstone_sticky() -> None:
    gone = _merge_row(
        updated_at="2026-12-19T19:00:00Z",
        gone_at="2026-12-20T01:00:00Z",
        gone_reason="gsd345-2014-03",
    )
    live = _merge_row(updated_at="2026-12-21T00:00:00Z")
    for pair in ((live, gone), (gone, live)):
        (merged,) = merge_file_rows(pair)
        assert merged["gone_at"] == "2026-12-20T01:00:00Z"
        assert merged["gone_reason"] == "gsd345-2014-03"
    # Two tombstones keep the earliest stamp.
    later = _merge_row(gone_at="2026-12-22T00:00:00Z", gone_reason="later")
    (merged,) = merge_file_rows((later, gone))
    assert merged["gone_at"] == "2026-12-20T01:00:00Z"
    assert merged["gone_reason"] == "gsd345-2014-03"
    # No tombstone on either side stays live.
    (merged,) = merge_file_rows((_merge_row(), _merge_row()))
    assert merged["gone_at"] is None and merged["gone_reason"] is None


# ---------------------------------------------------------------------------
# Library query: filters, counts, paging
# ---------------------------------------------------------------------------


def test_library_filters_and_header_counts(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    _mark(db, JPG_REL, "keep", mark_source="library")
    _mark(db, RAW_REL, "reject", mark_source="library")

    everything = catalog_library(db)
    assert everything["total"] == len(FIXTURE_PATHS)
    assert everything["counts"] == {"unmarked": 3, "keep": 1, "reject": 1}
    assert everything["page_size"] == 60
    assert everything["page"] == 1
    assert everything["pages"] == 1
    assert everything["has_more"] is False

    month = catalog_library(db, month="2021-09")
    assert month["total"] == 3
    assert month["counts"] == {"unmarked": 1, "keep": 1, "reject": 1}
    assert {f["relative_path"] for f in month["frames"]} == set(FIXTURE_PATHS[:3])
    # Header total matches `photo catalog months` for that folder month.
    months = {m["folder_month"]: m for m in catalog_months(db)["months"]}
    assert month["total"] == months["2021-09"]["files"]

    across_years = catalog_library(db, month_day="09-19")
    assert across_years["total"] == 3
    assert {f["dt"][:4] for f in across_years["frames"]} == {"2020", "2021"}

    assert catalog_library(db, frame_class="raw")["total"] == 1
    assert catalog_library(db, frame_class="jpeg")["total"] == 2
    assert catalog_library(db, frame_class="heic")["total"] == 1

    by_name = catalog_library(db, filename="_b.")
    assert [f["relative_path"] for f in by_name["frames"]] == [RAW_REL]
    # LIKE wildcards in the filter text are literal, not match-everything.
    assert catalog_library(db, filename="%")["total"] == 0
    assert catalog_library(db, filename="_a.")["total"] == 1

    kept = catalog_library(db, state="keep")
    assert [f["relative_path"] for f in kept["frames"]] == [JPG_REL]
    assert kept["total"] == 5  # header totals ignore the state selector
    assert kept["has_more"] is False
    rejected = catalog_library(db, state="reject")
    assert [f["relative_path"] for f in rejected["frames"]] == [RAW_REL]
    unmarked = catalog_library(db, state="unmarked")
    assert unmarked["total"] == 5
    assert len(unmarked["frames"]) == 3

    frame = month["frames"][0]
    assert frame["cull_state"] in (None, "keep", "reject")
    assert "date_label" in frame and "size_bytes" in frame


def test_library_paging_and_validation(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]

    first = catalog_library(db, page=1, page_size=2)
    second = catalog_library(db, page=2, page_size=2)
    third = catalog_library(db, page=3, page_size=2)
    assert first["pages"] == 3
    assert first["has_more"] and second["has_more"] and not third["has_more"]
    seen = [
        f["relative_path"]
        for page in (first, second, third)
        for f in page["frames"]
    ]
    assert len(seen) == len(set(seen)) == len(FIXTURE_PATHS)
    # The same filter always sorts the same way.
    assert seen == [f["relative_path"] for f in catalog_library(db)["frames"]]

    for kwargs in (
        {"page": 0},
        {"page_size": 0},
        {"page_size": 500},
        {"month": "2021"},
        {"month_day": "nope"},
        {"state": "maybe"},
        {"frame_class": "gif2"},
    ):
        with pytest.raises(ValueError):
            catalog_library(db, **kwargs)


def test_strip_and_on_this_day_frames_carry_marks(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    db = fixture["db"]
    _mark(db, JPG_REL, "keep", mark_source="library")
    _mark(db, RAW_REL, "reject", mark_source="onthisday")

    strip = neighbor_strip(db, day="2021-09-19")
    frames = {f["relative_path"]: f for day in strip["days"] for f in day["frames"]}
    assert frames[JPG_REL]["cull_state"] == "keep"
    assert frames[RAW_REL]["cull_state"] == "reject"

    otd = catalog_on_this_day(db, month_day="09-19")
    otd_frames = {f["relative_path"]: f for g in otd["groups"] for f in g["frames"]}
    assert otd_frames[JPG_REL]["cull_state"] == "keep"
    assert otd_frames[RAW_REL]["cull_mark_source"] == "onthisday"


# ---------------------------------------------------------------------------
# Web: /api/library, /api/cull-mark, cull-page modes, /today redirect
# ---------------------------------------------------------------------------


def test_web_library_and_cull_mark_routes(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    srv, base = _serve(fixture["cfg"])
    try:
        page = _get_json(f"{base}/api/library?month=2021-09&page_size=2")
        assert page["total"] == 3
        assert page["counts"] == {"unmarked": 3, "keep": 0, "reject": 0}
        assert len(page["frames"]) == 2
        assert page["has_more"] is True
        frame = page["frames"][0]
        assert frame["thumb"].startswith("/api/thumb?")
        assert frame["thumb_large"].endswith(f"edge={thumbs.LARGE_EDGE}")
        assert "source=Family+Photos" in frame["thumb"] or "source=Family%20Photos" in frame["thumb"]

        marked = _post_json(
            f"{base}/api/cull-mark",
            {
                "source": SOURCE,
                "path": JPG_REL,
                "state": "keep",
                "mark_source": "library",
            },
        )
        assert marked["ok"] is True
        assert marked["cull_state"] == "keep"
        assert marked["cull_marked_at"]

        after = _get_json(f"{base}/api/library?month=2021-09&state=keep")
        assert after["counts"] == {"unmarked": 2, "keep": 1, "reject": 0}
        assert [f["relative_path"] for f in after["frames"]] == [JPG_REL]
        assert after["frames"][0]["cull_state"] == "keep"

        cleared = _post_json(
            f"{base}/api/cull-mark",
            {"source": SOURCE, "path": JPG_REL, "state": "clear"},
        )
        assert cleared["cull_state"] is None
        assert _get_json(f"{base}/api/library?month=2021-09&state=keep")["frames"] == []

        # Marks show up on On This Day and the strip payloads too.
        _post_json(
            f"{base}/api/cull-mark", {"source": SOURCE, "path": RAW_REL, "state": "reject"}
        )
        otd = _get_json(f"{base}/api/on-this-day?month_day=09-19")
        otd_frames = {f["relative_path"]: f for y in otd["years"] for f in y["frames"]}
        assert otd_frames[RAW_REL]["cull_state"] == "reject"
        strip = _get_json(f"{base}/api/strip?day=2021-09-19")
        strip_frames = {f["relative_path"]: f for d in strip["days"] for f in d["frames"]}
        assert strip_frames[RAW_REL]["cull_state"] == "reject"

        # Bad marks and bad library filters are 400s, never writes.
        for bad in (
            {"source": SOURCE, "path": "../x.jpg", "state": "keep"},
            {"source": SOURCE, "path": "nope.jpg", "state": "keep"},
            {"source": SOURCE, "path": JPG_REL, "state": "maybe"},
        ):
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                _post_json(f"{base}/api/cull-mark", bad)
            assert excinfo.value.code == 400
        for query in ("month=2021", "state=maybe", "page=0", "page_size=999"):
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                urllib.request.urlopen(f"{base}/api/library?{query}")
            assert excinfo.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_web_cull_mark_survives_restore_into_fresh_db(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    srv, base = _serve(fixture["cfg"])
    try:
        _post_json(
            f"{base}/api/cull-mark",
            {"source": SOURCE, "path": JPG_REL, "state": "keep", "mark_source": "onthisday"},
        )
    finally:
        srv.shutdown()
        srv.server_close()

    snap = tmp_path / "snap"
    create_snapshot(fixture["db"], snap, snapshot_id="20261219T203000Z")
    fresh = tmp_path / "scratch.db"
    restore_snapshot(snap, fresh)
    assert _row(fresh, JPG_REL)["cull_state"] == "keep"
    assert _row(fresh, JPG_REL)["cull_mark_source"] == "onthisday"
    assert catalog_library(fresh, state="keep")["total"] == 5
    assert [f["relative_path"] for f in catalog_library(fresh, state="keep")["frames"]] == [
        JPG_REL
    ]


def test_cull_page_has_library_and_on_this_day_modes(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    srv, base = _serve(fixture["cfg"])
    try:
        html = urllib.request.urlopen(f"{base}/").read().decode()
        assert 'data-pane="cull"' in html
        assert 'data-pane="calendar"' in html
        assert 'id="lib-month"' in html and 'id="lib-state"' in html
        assert "/api/library" in html
        assert "/api/cull-mark" in html
        assert "/api/on-this-day" in html
        assert "On This Day" in html
        assert 'loading="lazy"' in html
        assert f"edge={thumbs.LARGE_EDGE}" in html
        assert "/api/thumb" in html

        strip_page = urllib.request.urlopen(f"{base}/strip").read().decode()
        assert "/api/thumb" in strip_page and 'loading="lazy"' in strip_page

        # /today is now a redirect into the cull page's On This Day mode.
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        opener = urllib.request.build_opener(_NoRedirect)
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            opener.open(f"{base}/today?month_day=09-19")
        assert excinfo.value.code == 302
        location = excinfo.value.headers["Location"]
        assert location.startswith("/?")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
        assert query["mode"] == ["onthisday"]
        assert query["month_day"] == ["09-19"]

        # Following the redirect lands on the cull page with the same script.
        followed = urllib.request.urlopen(f"{base}/today").read().decode()
        assert "On This Day" in followed and "/api/cull-mark" in followed
    finally:
        srv.shutdown()
        srv.server_close()
