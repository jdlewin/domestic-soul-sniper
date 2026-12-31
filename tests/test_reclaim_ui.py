"""Delete-queue UI endpoints: state, build, approve, gated delete wiring."""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import reclaim
from domestic_soul_sniper.catalog import init_catalog
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.dupes import mark_dupe
from domestic_soul_sniper.web import PAGE

SRC = "Unprocessed Photos"
SET_X = b"clip" * 5000
SHA_X = "ab" * 32
PATHS = ["2014/2014-03/a.MOV", "2015/2015-07/b.MOV", "2016/2016-01/c.MOV"]


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "share"
    db = tmp_path / "catalog.db"
    init_catalog(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO scan_runs (source, root_path, started_at, status) VALUES (?,?,?,'completed')",
        (SRC, str(root), "2026-12-31T00:00:00Z"),
    )
    for rel in PATHS:
        conn.execute(
            "INSERT INTO files (source, relative_path, filename, folder, folder_year,"
            " folder_month, folder_year_month, size_bytes, frame_class, is_stub, sha256)"
            " VALUES (?,?,?,?,?,?,?,?,'video',0,?)",
            (SRC, rel, Path(rel).name, str(Path(rel).parent), int(rel[:4]), rel[5:7],
             rel[:4] + "-" + rel[5:7], len(SET_X), SHA_X),
        )
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(SET_X)
    conn.commit()
    conn.close()
    mark_dupe(db, source=SRC, relative_path=PATHS[0], action="delete")
    mark_dupe(db, source=SRC, relative_path=PATHS[2], action="keep")
    ctrl = tmp_path / "manifests"
    monkeypatch.setattr(reclaim, "default_manifest_dir", lambda: ctrl)
    monkeypatch.setenv("DSS_RECLAIM_APPROVAL_KEY", str(tmp_path / "approval.key"))
    cfg = UserConfig(catalog_path=str(db), archive_root=str(tmp_path / "archive"),
                     nas_host="", tools={})
    srv = reclaim_web = None
    from domestic_soul_sniper import web

    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}", db, root, ctrl
    srv.shutdown()
    srv.server_close()


def _get(url):
    return json.loads(urllib.request.urlopen(url, timeout=20).read())


def _post(url, obj):
    req = urllib.request.Request(url, data=json.dumps(obj).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=20).read())


def test_state_reports_missing_list(env) -> None:
    base, *_ = env
    st = _get(f"{base}/api/reclaim/state")["status"]
    assert st["exists"] is False


def test_queue_endpoint_lists_marked_files_without_duplicate_filter(env) -> None:
    base, *_ = env
    queue = _get(f"{base}/api/dupe-export")
    assert queue["count"] == 1
    assert queue["reclaim_bytes"] == len(SET_X)
    assert queue["files"][0]["relative_path"] == PATHS[0]


def test_build_approve_and_delete_wiring(env, monkeypatch) -> None:
    base, db, root, ctrl = env
    built = _post(f"{base}/api/reclaim/manifest", {})
    st = built["status"]
    assert st["exists"] and st["approved"] is False and st["executed"] is False
    assert [e["relative_path"] for e in st["entries"]] == [PATHS[0]]
    assert st["entries"][0]["keeper"]["relative_path"] == PATHS[2]

    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(f"{base}/api/reclaim/delete", {"confirm": "DELETE"})
    assert exc.value.code == 400  # refused: not approved

    signed = _post(f"{base}/api/reclaim/approve", {"approver": "JD", "note": "ui test"})
    assert signed["status"]["approved"] is True

    calls = {}
    real = reclaim.delete_manifest

    def fake(manifest, **kw):
        calls.update(kw)
        return {
            "dry_run": False,
            "manifest_id": manifest.get("manifest_id"),
            "deleted": [PATHS[0]],
            "deleted_entries": [{"source": SRC, "relative_path": PATHS[0]}],
            "deleted_at": "2026-12-31T00:00:00Z",
            "errors": [],
            "files_deleted": 1,
            "bytes_freed": 20000,
        }

    monkeypatch.setattr(reclaim, "delete_manifest", fake)
    out = _post(f"{base}/api/reclaim/delete", {"confirm": "nope"})
    assert out["ok"] is True  # endpoint forwards the word; reclaim itself is the gate
    assert calls.get("confirm") == "nope"
    assert calls.get("expected_files") == 1
    assert calls.get("remote_root") == str(root)
    assert out["record"]["marked"] == 1
    assert out["record_error"] is None
    monkeypatch.setattr(reclaim, "delete_manifest", real)


def test_rebuild_archives_old_receipt(env) -> None:
    base, db, root, ctrl = env
    _post(f"{base}/api/reclaim/manifest", {})
    result = ctrl / "all-all-sources-owner-queue.result.json"
    result.write_text('{"files_deleted": 1}', encoding="utf-8")
    _post(f"{base}/api/reclaim/manifest", {})
    assert not result.exists()
    assert list(ctrl.glob("all-all-sources-owner-queue.result-*.json"))
    st = _get(f"{base}/api/reclaim/state")["status"]
    assert st["executed"] is False


def test_page_has_queue_chrome() -> None:
    for needle in ('id="dq-modal"', 'id="dq-build"', 'id="dq-approve"',
                   'id="dq-delete"', 'id="lib-delete-queue-panel"',
                   'id="lib-delete-queue-list"', 'id="lib-delete-queue-review"',
                   'id="lib-delete-queue-summary"', "refreshDeleteQueue", "openDq",
                   "/api/dupe-export", "/api/reclaim/state", "/api/reclaim/delete",
                   "cursor:not-allowed", "LIVE_DELETE_QUEUE", "build a fresh list",
                   "const complete=", "if(complete){", "review the result before closing"):
        assert needle in PAGE, needle
