"""GSD-310: card watcher opens the pre-scanned sessionizer once per insert.

Uses fake mount folders and an in-process `photo web` server. Proves the card
tree is read-only, empty volumes no-op, repeat events dedupe, re-inserting
after unmount launches again, a down web server is started, and a missing
browser falls back to a one-line command with the exact URL.
"""

from __future__ import annotations

import hashlib
import json
import socket
import threading
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from domestic_soul_sniper import cli, import_card, watch_cards, web
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.watch_cards import watch_cards as handle_mount
from domestic_soul_sniper.watch_cards import watch_roots

CAPTURE_TIMES = {
    "DSCF8001.RAF": datetime(2026, 9, 1, 9, 0, 0),
    "DSCF8002.RAF": datetime(2026, 9, 1, 18, 0, 0),
}


@pytest.fixture()
def fake_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    def _batch(paths, exiftool):
        out = {}
        for p in paths:
            dt = CAPTURE_TIMES.get(Path(p).name)
            if dt is not None:
                out[str(p)] = {
                    "DateTimeOriginal": dt.strftime("%Y:%m:%d %H:%M:%S"),
                    "Model": "X-E3",
                }
        return out

    monkeypatch.setattr(import_card, "_exiftool_batch", _batch)


def _make_card(parent: Path) -> None:
    for name in CAPTURE_TIMES:
        p = parent / "DCIM" / "100FUJI" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fake-raf-" + name.encode() + b"-" + b"x" * 2048)
    (parent / "notes.txt").write_text("ignore me", encoding="utf-8")


def _tree_snapshot(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_file() and not p.is_symlink():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif p.is_dir():
            out[rel] = "<DIR>"
    return out


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _start_web(cfg: UserConfig, port: int, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        web, "_allowed_source", lambda p: Path(p).expanduser().resolve()
    )
    srv = web.make_server(cfg, port=port)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv


def _cfg(tmp_path: Path) -> UserConfig:
    return UserConfig(
        creator="t",
        copyright="",
        contact="",
        archive_root=str(tmp_path / "archive"),
        default_stock="acros",
        tools={"exiftool": "fake-exiftool"},
        catalog_path=str(tmp_path / "catalog.db"),
        proxy_root=str(tmp_path / "proxies"),
        raw_backup_enabled=False,
    )


def test_card_launches_once_and_url_serves_gap_proposals(
    fake_exiftool: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = tmp_path / "card"
    _make_card(card)
    state_dir = tmp_path / "state"
    port = _free_port()
    srv = _start_web(_cfg(tmp_path), port, monkeypatch)
    opened: list[str] = []

    def opener(url: str) -> bool:
        opened.append(url)
        return True

    before = _tree_snapshot(card)
    try:
        first = handle_mount(
            card, port=port, state_dir=state_dir, opener=opener
        )
        assert first["status"] == "launched"
        assert first["browser_opened"] is True
        assert first["server_started"] is False
        assert len(opened) == 1
        assert opened[0] == first["url"]
        assert "/?pane=sessionize&path=" in opened[0]

        # The opened URL is the GSD-300 page; its backend already has frames
        # and one gap proposal for this card.
        with urllib.request.urlopen(opened[0], timeout=5) as resp:
            assert resp.status == 200
            assert b"/api/sessionize" in resp.read()
        qs = urllib.parse.urlencode({"path": str(card.resolve())})
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/sessionize/frames?{qs}", timeout=5
        ) as resp:
            payload = json.loads(resp.read())
        assert payload["count"] == 2
        assert len(payload["proposals"]) == 1
        assert payload["proposals"][0]["split_index"] == 1
        assert payload["auto_split"] is False

        # A repeat event for the same mounted card does nothing.
        second = handle_mount(
            card, port=port, state_dir=state_dir, opener=opener
        )
        assert second["status"] == "duplicate"
        assert len(opened) == 1

        # State lives in the state folder, not on the card.
        state = json.loads((state_dir / "watched.json").read_text(encoding="utf-8"))
        assert len(state["active"]) == 1
        assert "card" not in {p.name for p in state_dir.iterdir()}
        assert _tree_snapshot(card) == before
    finally:
        srv.shutdown()
        srv.server_close()


def test_reinsert_after_unmount_launches_again(tmp_path: Path) -> None:
    card = tmp_path / "card"
    _make_card(card)
    state_dir = tmp_path / "state"
    opened: list[str] = []
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(watch_cards, "server_is_up", lambda port, timeout=0.75: True)
    try:
        first = handle_mount(
            card,
            state_dir=state_dir,
            opener=lambda u: opened.append(u) or True,
        )
        assert first["status"] == "launched"
        dup = handle_mount(
            card,
            state_dir=state_dir,
            opener=lambda u: opened.append(u) or True,
        )
        assert dup["status"] == "duplicate"

        # Unplug: mount disappears, then the same path comes back.
        for p in sorted(card.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        card.rmdir()
        watch_cards.prune_state(state_dir)
        _make_card(card)
        again = handle_mount(
            card,
            state_dir=state_dir,
            opener=lambda u: opened.append(u) or True,
        )
        assert again["status"] == "launched"
        assert len(opened) == 2
    finally:
        monkeypatch.undo()


def test_empty_or_missing_volume_is_a_quiet_noop(tmp_path: Path) -> None:
    empty = tmp_path / "phone"
    empty.mkdir()
    (empty / "DCIM" / "Camera").mkdir(parents=True)
    (empty / "DCIM" / "Camera" / "IMG_0001.HEIC").write_bytes(b"heic")
    (empty / "readme.txt").write_text("not a card", encoding="utf-8")
    state_dir = tmp_path / "state"
    opened: list[str] = []

    res = handle_mount(
        empty, state_dir=state_dir, opener=lambda u: opened.append(u) or True
    )
    assert res["status"] == "noop"
    assert res["reason"] == "no image files"
    assert res["message"] == ""
    assert opened == []
    assert not (state_dir / "watched.json").exists()

    missing = handle_mount(
        tmp_path / "gone",
        state_dir=state_dir,
        opener=lambda u: opened.append(u) or True,
    )
    assert missing["status"] == "noop"
    assert missing["reason"] == "not a directory"
    assert opened == []


def test_down_server_is_started_and_serves_the_page(
    fake_exiftool: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = tmp_path / "card"
    _make_card(card)
    state_dir = tmp_path / "state"
    port = _free_port()
    servers = []

    def fake_spawn(p: int, sd: Path | None = None) -> None:
        assert p == port
        servers.append(_start_web(_cfg(tmp_path), port, monkeypatch))

    monkeypatch.setattr(watch_cards, "spawn_web_server", fake_spawn)
    try:
        res = handle_mount(
            card,
            port=port,
            state_dir=state_dir,
            opener=lambda u: False,
        )
        assert res["status"] == "launched"
        assert res["server_started"] is True
        assert res["browser_opened"] is False
        assert res["url"] in res["message"]
        assert "open the sessionizer" in res["message"]
        with urllib.request.urlopen(res["url"], timeout=5) as resp:
            assert resp.status == 200
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()


def test_browser_failure_prints_exact_one_line_command(tmp_path: Path) -> None:
    card = tmp_path / "card"
    _make_card(card)
    state_dir = tmp_path / "state"
    port = _free_port()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(watch_cards, "server_is_up", lambda port, timeout=0.75: False)
    monkeypatch.setattr(
        watch_cards,
        "spawn_web_server",
        lambda port, state_dir=None: (_ for _ in ()).throw(OSError("no web here")),
    )
    try:
        res = handle_mount(
            card,
            port=port,
            state_dir=state_dir,
            opener=lambda u: False,
        )
        assert res["status"] == "launched"
        assert res["server_started"] is False
        assert "photo web --port" in res["message"]
        assert str(port) in res["message"]
        assert res["url"] in res["message"]
        assert "\n" not in res["message"]
    finally:
        monkeypatch.undo()


def test_watch_loop_scans_root_once_per_mount(tmp_path: Path) -> None:
    root = tmp_path / "Volumes"
    card = root / "CARD"
    empty = root / "PHONE"
    _make_card(card)
    empty.mkdir(parents=True)
    (empty / "note.txt").write_text("nothing", encoding="utf-8")
    state_dir = tmp_path / "state"
    opened: list[str] = []
    events: list[dict] = []

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(watch_cards, "server_is_up", lambda port, timeout=0.75: True)
    monkeypatch.setattr(watch_cards, "is_internal_volume", lambda mount: False)
    try:
        watch_roots(
            roots=[root],
            port=8123,
            state_dir=state_dir,
            open_browser=True,
            opener=lambda u: opened.append(u) or True,
            max_polls=3,
            sleep=lambda s: None,
            on_event=events.append,
            launch_existing=True,
        )
        assert len(opened) == 1
        assert len(events) == 1
        assert events[0]["status"] == "launched"
    finally:
        monkeypatch.undo()


def test_watch_loop_ignores_volumes_present_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Volumes"
    preexisting = root / "ALREADY"
    _make_card(preexisting)
    state_dir = tmp_path / "state"
    opened: list[str] = []
    monkeypatch.setattr(watch_cards, "server_is_up", lambda port, timeout=0.75: True)
    monkeypatch.setattr(watch_cards, "is_internal_volume", lambda mount: False)
    mounted = False

    def fake_sleep(seconds: float) -> None:
        nonlocal mounted
        if not mounted:
            mounted = True
            _make_card(root / "NEWCARD")

    watch_roots(
        roots=[root],
        port=8123,
        state_dir=state_dir,
        opener=lambda u: opened.append(u) or True,
        max_polls=3,
        sleep=fake_sleep,
    )
    assert len(opened) == 1
    assert "NEWCARD" in opened[0]
    assert all("ALREADY" not in url for url in opened)


def test_watch_loop_retries_mount_until_files_appear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Volumes"
    root.mkdir()
    state_dir = tmp_path / "state"
    opened: list[str] = []
    monkeypatch.setattr(watch_cards, "server_is_up", lambda port, timeout=0.75: True)
    monkeypatch.setattr(watch_cards, "is_internal_volume", lambda mount: False)
    step = {"n": 0}

    def fake_sleep(seconds: float) -> None:
        step["n"] += 1
        if step["n"] == 1:
            (root / "CARD" / "DCIM" / "100FUJI").mkdir(parents=True)
        elif step["n"] == 2:
            p = root / "CARD" / "DCIM" / "100FUJI" / "DSCF9001.RAF"
            p.write_bytes(b"fake-raf-" + b"x" * 2048)

    watch_roots(
        roots=[root],
        port=8123,
        state_dir=state_dir,
        opener=lambda u: opened.append(u) or True,
        max_polls=5,
        sleep=fake_sleep,
    )
    assert len(opened) == 1
    assert "CARD" in opened[0]


def test_cli_watch_cards_prints_url_without_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    card = tmp_path / "card"
    _make_card(card)
    state_dir = tmp_path / "state"
    monkeypatch.setattr(watch_cards, "server_is_up", lambda port, timeout=0.75: True)
    rc = cli.main([
        "watch-cards",
        str(card),
        "--port",
        "8124",
        "--state-dir",
        str(state_dir),
        "--no-open",
    ])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "http://127.0.0.1:8124/?pane=sessionize&path=" in out
    assert "\n" not in out
    assert "open " in out

    rc = cli.main([
        "watch-cards",
        str(card),
        "--port",
        "8124",
        "--state-dir",
        str(state_dir),
        "--no-open",
    ])
    assert rc == 0
    assert capsys.readouterr().out == ""
