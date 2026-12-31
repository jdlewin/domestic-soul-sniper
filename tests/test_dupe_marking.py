"""GSD-346: duplicate marking — per-copy verdicts, reject ripple, twins, manifest."""

from __future__ import annotations

import re
import sqlite3
import threading
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper.catalog import (
    SCHEMA_VERSION,
    catalog_library,
    init_catalog,
    set_cull_mark,
)
from domestic_soul_sniper.dupes import (
    delete_manifest,
    dupe_twins,
    mark_dupe,
    manifest_csv,
    twin_counts,
)
from domestic_soul_sniper.snapshot import _merge_pair
from domestic_soul_sniper.web import PAGE

SHA = "ab" * 32
COPY_A = "2014/2014-03/a.jpg"
COPY_B = "2016/2016-10/b.jpg"
COPY_C = "2014/2014-03/z.jpg"
SIZE = 5_000_000


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    for rel in (COPY_A, COPY_B, COPY_C):
        conn.execute(
            "INSERT INTO files (source, relative_path, filename, folder, folder_year,"
            " folder_month, folder_year_month, size_bytes, frame_class, sha256)"
            " VALUES ('Unprocessed Photos', ?, ?, ?, ?, ?, ?, ?, 'jpeg', ?)",
            (
                rel, rel.split("/")[-1], str(Path(rel).parent),
                int(rel[:4]), rel[5:7], rel[:4] + "-" + rel[5:7], SIZE, SHA,
            ),
        )
    conn.commit()
    conn.close()
    return db


def test_schema_v8_has_dupe_and_tombstone_columns(tmp_path: Path) -> None:
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    conn.close()
    assert SCHEMA_VERSION == 8
    assert {"dupe_action", "dupe_marked_at"} <= cols
    assert {"gone_at", "gone_reason"} <= cols


def test_mark_dupe_roundtrip(tmp_path: Path) -> None:
    db = _db(tmp_path)
    out = mark_dupe(db, source="Unprocessed Photos", relative_path=COPY_B, action="delete")
    assert out["dupe_action"] == "delete"
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT dupe_action, dupe_marked_at FROM files WHERE relative_path = ?", (COPY_B,)
    ).fetchone()
    conn.close()
    assert row == ("delete", out["dupe_marked_at"])

    cleared = mark_dupe(db, source="Unprocessed Photos", relative_path=COPY_B, action="clear")
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT dupe_action, dupe_marked_at FROM files WHERE relative_path = ?", (COPY_B,)
    ).fetchone()
    conn.close()
    assert row[0] is None
    assert row[1] == cleared["dupe_marked_at"]

    with pytest.raises(ValueError):
        mark_dupe(db, source="Unprocessed Photos", relative_path="nope.jpg", action="keep")


def test_clear_saves_stamp_so_sync_keeps_it(tmp_path: Path) -> None:
    db = _db(tmp_path)
    first = mark_dupe(
        db, source="Unprocessed Photos", relative_path=COPY_B, action="delete",
        marked_at="2026-12-30T12:00:00Z",
    )
    cleared = mark_dupe(
        db, source="Unprocessed Photos", relative_path=COPY_B, action="clear",
        marked_at="2026-12-30T13:00:00Z",
    )
    assert cleared["dupe_marked_at"] == "2026-12-30T13:00:00Z"
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT dupe_action, dupe_marked_at FROM files WHERE relative_path = ?", (COPY_B,)
    ).fetchone()
    conn.close()
    assert row == (None, "2026-12-30T13:00:00Z")

    # The other machine still holds the older delete until the next sync.
    base = {
        "source": "Unprocessed Photos", "relative_path": COPY_B, "sha256": SHA,
        "size_bytes": SIZE, "cull_state": None, "cull_marked_at": None,
    }
    other = dict(base, dupe_action="delete", dupe_marked_at=first["dupe_marked_at"])
    here = dict(base, dupe_action=None, dupe_marked_at=cleared["dupe_marked_at"])
    merged = _merge_pair(other, here)
    assert merged["dupe_action"] is None
    assert merged["dupe_marked_at"] == "2026-12-30T13:00:00Z"


def test_twins_and_keeper_suggestion(tmp_path: Path) -> None:
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    # COPY_C is session-referenced: it outranks everything by rule 1.
    conn.execute(
        "UPDATE files SET session_ref='/archive/x' WHERE relative_path = ?", (COPY_C,)
    )
    conn.commit()
    conn.close()

    out = dupe_twins(db, source="Unprocessed Photos", relative_path=COPY_A)
    assert out["twin_count"] == 3
    keepers = [t for t in out["twins"] if t["suggested_keeper"]]
    assert [k["relative_path"] for k in keepers] == [COPY_C]
    assert out["reclaimable_bytes"] == SIZE * 2
    assert [t["is_query_file"] for t in out["twins"]].count(True) == 1


def test_reject_ripples_to_twins(tmp_path: Path) -> None:
    db = _db(tmp_path)
    out = set_cull_mark(
        db, source="Unprocessed Photos", relative_path=COPY_A, state="reject"
    )
    assert out["rippled_twins"] == 2
    conn = sqlite3.connect(db)
    states = conn.execute(
        "SELECT relative_path, cull_state FROM files ORDER BY relative_path"
    ).fetchall()
    conn.close()
    assert all(s == "reject" for _, s in states)

    # A clear does not ripple: clearing COPY_A leaves the twins rejected.
    set_cull_mark(db, source="Unprocessed Photos", relative_path=COPY_A, state="clear")
    conn = sqlite3.connect(db)
    states = dict(conn.execute(
        "SELECT relative_path, cull_state FROM files"
    ).fetchall())
    conn.close()
    assert states[COPY_A] is None
    assert states[COPY_B] == "reject"


def test_library_dupes_filter_and_queue(tmp_path: Path) -> None:
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO files (source, relative_path, filename, folder, size_bytes,"
        " frame_class) VALUES ('Unprocessed Photos','2020/01/only.jpg','only.jpg',"
        "'2020/01',999999,'jpeg')"
    )
    conn.commit()
    conn.close()

    # Before any decision, the duplicates switch shows the whole undecided set.
    dupes = catalog_library(db, dupes_only=True)
    paths = {f["relative_path"] for f in dupes["frames"]}
    assert paths == {COPY_A, COPY_B, COPY_C}
    assert dupes["dupe_queue"]["files"] == 3

    # Once a copy is queued for deletion the set is decided: the whole group
    # (keeper included) leaves the review grid.
    mark_dupe(db, source="Unprocessed Photos", relative_path=COPY_B, action="delete")
    after = catalog_library(db, dupes_only=True)
    assert [f["relative_path"] for f in after["frames"]] == []
    assert after["dupe_queue"]["files"] == 0

    # The explicit filters still surface the decided set for review.
    queue = catalog_library(db, dupe_state="delete")
    assert [f["relative_path"] for f in queue["frames"]] == [COPY_B]
    assert queue["dupe_queue"] == {"files": 1, "bytes": SIZE}
    keep_view = catalog_library(db, dupes_only=True, dupe_state="unmarked")
    assert {f["relative_path"] for f in keep_view["frames"]} == {COPY_A, COPY_C}

    counts = twin_counts(db, shas=[SHA, "ff" * 32])
    assert counts[SHA] == 3


def test_library_sort_by_size_groups_sets_first(tmp_path: Path) -> None:
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO files (source, relative_path, filename, folder, size_bytes,"
        " frame_class) VALUES ('Unprocessed Photos','2020/01/only.jpg','only.jpg',"
        "'2020/01',999999,'jpeg')"
    )
    conn.execute(
        "INSERT INTO files (source, relative_path, filename, folder, size_bytes,"
        " frame_class, sha256) VALUES ('Unprocessed Photos','2019/2019-05/big.mov',"
        "'big.mov','2019/2019-05',60000000,'video',?)",
        ("cd" * 32,),
    )
    conn.commit()
    conn.close()

    out = catalog_library(db, sort="size")
    sizes = [f["size_bytes"] for f in out["frames"]]
    assert sizes == sorted(sizes, reverse=True)  # biggest first (video leads)
    assert out["frames"][0]["relative_path"] == "2019/2019-05/big.mov"
    # the three same-size copies are contiguous right after the video
    paths = [f["relative_path"] for f in out["frames"]]
    assert set(paths[1:4]) == {COPY_A, COPY_B, COPY_C}
    assert paths[4] == "2020/01/only.jpg"


def test_library_sort_bogus_rejected(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="size"):
        catalog_library(db, sort="random")


def test_manifest_and_csv(tmp_path: Path) -> None:
    db = _db(tmp_path)
    mark_dupe(db, source="Unprocessed Photos", relative_path=COPY_B, action="delete")
    mark_dupe(db, source="Unprocessed Photos", relative_path=COPY_C, action="delete")

    m = delete_manifest(db)
    assert m["count"] == 2
    assert m["reclaim_bytes"] == SIZE * 2

    csv_text = manifest_csv(m)
    assert csv_text.splitlines()[0].startswith("source,relative_path")
    assert "b.jpg" in csv_text and "z.jpg" in csv_text and "a.jpg" not in csv_text


def test_merge_pair_newest_dupe_mark_wins() -> None:
    base = {
        "source": "s", "relative_path": "a", "sha256": SHA, "size_bytes": 1,
        "dupe_action": "delete", "dupe_marked_at": "2026-12-30T00:00:00Z",
        "cull_state": None, "cull_marked_at": None,
    }
    other = dict(base, dupe_action=None, dupe_marked_at="2026-12-31T00:00:00Z")
    merged = _merge_pair(base, other)
    assert merged["dupe_action"] is None  # newer clear wins
    merged2 = _merge_pair(base, dict(base, dupe_marked_at="2026-12-29T00:00:00Z"))
    assert merged2["dupe_action"] == "delete"


def test_http_dupe_routes(tmp_path: Path) -> None:
    from domestic_soul_sniper import web
    from domestic_soul_sniper.config import UserConfig

    db = _db(tmp_path)
    cfg = UserConfig(
        catalog_path=str(db),
        archive_root=str(tmp_path / "archive"),
        nas_host="",
        tools={},
    )
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        def get(path):
            return json_loads(urllib.request.urlopen(base + path).read())

        def post(path, obj):
            req = urllib.request.Request(
                base + path,
                data=__import__("json").dumps(obj).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            return json_loads(urllib.request.urlopen(req).read())

        lib = get("/api/library?dupes=1")
        assert {f["relative_path"] for f in lib["frames"]} == {COPY_A, COPY_B, COPY_C}
        assert all(f["dupes"] == 3 for f in lib["frames"])

        tw = get(
            "/api/dupes-of?source=" + urllib.parse.quote("Unprocessed Photos")
            + "&path=" + urllib.parse.quote(COPY_A)
        )
        assert tw["twin_count"] == 3

        out = post("/api/dupe-mark", {
            "source": "Unprocessed Photos", "path": COPY_B, "action": "delete",
        })
        assert out["dupe_action"] == "delete"

        q = get("/api/library?dupe_state=delete")
        assert [f["relative_path"] for f in q["frames"]] == [COPY_B]
        assert q["dupe_queue"]["files"] == 1

        csv_body = urllib.request.urlopen(
            f"{base}/api/dupe-export?format=csv"
        ).read().decode()
        assert "b.jpg" in csv_body

        bad = post  # action validation
        import json as _json
        req = urllib.request.Request(
            f"{base}/api/dupe-mark",
            data=_json.dumps(
                {"source": "Unprocessed Photos", "path": COPY_A, "action": "burn"}
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        import urllib.error as _e
        with pytest.raises(_e.HTTPError) as excinfo:
            urllib.request.urlopen(req)
        assert excinfo.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()


def json_loads(raw):
    import json

    return json.loads(raw)


def test_page_has_dupe_marking_chrome() -> None:
    for needle in (
        'id="lib-dupes"',
        'id="lib-dupe-state"',
        'id="lib-dupe-export"',
        'id="dupe-modal"',
        "openDupes",
        "dupeMark",
        "/api/dupes-of",
        "/api/dupe-mark",
        "/api/dupe-export",
    ):
        assert needle in PAGE, needle


def test_page_script_valid_javascript(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = re.search(r"<script>(.*)</script>", PAGE, re.DOTALL).group(1)
    path = tmp_path / "page.js"
    path.write_text(script)
    result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
