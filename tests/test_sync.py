"""GSD-303: round-trip tests for ``photo sync`` with a local NAS stand-in.

The NAS is stood in with a local folder via ``--root`` (the same trick
``photo catalog snapshot`` uses), so the whole round trip runs with no network.
A second test drives the SSH + rsync branch through a stand-in transport that
executes the shipped ``nas_sync.py`` script on this machine.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from domestic_soul_sniper import cli, sync
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.session import (
    Session,
    SessionStages,
    load_session,
    save_session,
)
from domestic_soul_sniper.status import build_status, to_json

REMOTE_ROOT_DEFAULT = "/volume1/Photo Archive/domestic-soul-sniper/sessions"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_session(
    root: Path, *, name: str = "2023-03-15-pilot", date: str = "2023-03-15"
) -> Path:
    sdir = root / date[:4] / name
    sdir.mkdir(parents=True, exist_ok=True)
    for sub in (
        "raw",
        "selects",
        "rejects",
        "proof/neutral",
        "graded",
        "export/print",
        "export/web",
        "logs",
    ):
        (sdir / sub).mkdir(parents=True, exist_ok=True)
    (sdir / "raw" / "DSCF1001.RAF").write_bytes(b"raw-one" * 100)
    (sdir / "raw" / "DSCF1002.RAF").write_bytes(b"raw-two" * 100)
    (sdir / "raw" / "DSCF1003.RAF").write_bytes(b"raw-three" * 100)
    (sdir / "selects" / "DSCF1001").write_text("pick\n")
    (sdir / "rejects" / "DSCF1002").write_text("no\n")
    (sdir / "export" / "print" / "DSCF1001.jpg").write_bytes(b"print-jpeg")
    (sdir / "export" / "web" / "DSCF1001.jpg").write_bytes(b"web-jpeg")
    (sdir / "graded" / "DSCF1001.jpg").write_bytes(b"graded-jpeg")
    (sdir / "proof" / "neutral" / "DSCF1001.jpg").write_bytes(b"proof-jpeg")
    (sdir / "tune.yaml").write_text("exposure: 0.2\n")
    sess = Session(
        name=name,
        date=date,
        path=str(sdir),
        stages=SessionStages(imported=True, proofed=True, graded=True, exported=True),
    )
    save_session(sess)
    return sdir


def _run(sdir: Path, mode: str = "push", **kwargs):
    session = load_session(sdir)
    return sync.sync_session(session, mode=mode, **kwargs)


# ---------------------------------------------------------------------------
# push
# ---------------------------------------------------------------------------


def test_push_sends_decision_files_and_finished_exports_only(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    result = _run(sdir, "push", root=nas)

    remote_dir = nas / "2023" / "2023-03-15-pilot"
    assert (remote_dir / "session.yaml").is_file()
    assert (remote_dir / "tune.yaml").is_file()
    assert (remote_dir / "selects" / "DSCF1001").is_file()
    assert (remote_dir / "rejects" / "DSCF1002").is_file()
    assert (remote_dir / "export" / "print" / "DSCF1001.jpg").is_file()
    assert (remote_dir / "export" / "web" / "DSCF1001.jpg").is_file()
    # Bulk RAWs never travel unless asked; drafts and logs stay home.
    assert not (remote_dir / "raw").exists()
    assert not (remote_dir / "graded").exists()
    assert not (remote_dir / "proof").exists()
    assert not (remote_dir / "logs").exists()

    assert result["ok"] is True
    assert result["verified"] == len(result["pushed"])
    assert set(result["pushed"]) == {
        "session.yaml",
        "tune.yaml",
        "selects/DSCF1001",
        "rejects/DSCF1002",
        "export/print/DSCF1001.jpg",
        "export/web/DSCF1001.jpg",
    }
    assert result["pushed"][-1] == "session.yaml"  # decision file goes last

    # The remote session.yaml is canonical: no local path, no sync block.
    remote_session = yaml.safe_load((remote_dir / "session.yaml").read_text())
    assert "path" not in remote_session
    assert "sync" not in remote_session
    assert remote_session["stages"]["exported"] is True

    # The local manifest recorded a fingerprint per pushed file.
    sess = load_session(sdir)
    manifest = sess.sync["manifest"]
    assert manifest["selects/DSCF1001"]["sha256"] == _sha(sdir / "selects" / "DSCF1001")
    assert manifest["selects/DSCF1001"]["size"] == (sdir / "selects" / "DSCF1001").stat().st_size
    assert sess.sync["last_direction"] == "push"
    assert sess.sync["remote_path"].endswith("/2023/2023-03-15-pilot")

    log_text = (sdir / "logs" / "sync.log").read_text()
    assert "pushed=6" in log_text and "errors=0" in log_text


def test_push_raws_flag_sends_raws_but_not_graded_or_proofs(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    result = _run(sdir, "push", root=nas, raws=True)
    remote_dir = nas / "2023" / "2023-03-15-pilot"
    for name in ("DSCF1001.RAF", "DSCF1002.RAF", "DSCF1003.RAF"):
        assert (remote_dir / "raw" / name).is_file()
        assert (remote_dir / "raw" / name).read_bytes() == (sdir / "raw" / name).read_bytes()
    assert not (remote_dir / "graded").exists()
    assert not (remote_dir / "proof").exists()
    assert result["ok"] is True


def test_second_push_skips_verified_identical_files(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    first = _run(sdir, "push", root=nas)
    second = _run(sdir, "push", root=nas)
    assert first["pushed"]
    assert second["pushed"] == []
    assert second["skipped"] == first["skipped"] + len(first["pushed"])
    assert second["ok"] is True


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    before = (sdir / "session.yaml").read_text()
    result = _run(sdir, "push", root=nas, dry_run=True)

    assert result["dry_run"] is True
    assert result["ok"] is True
    assert "selects/DSCF1001" in result["pushed"]
    assert not nas.exists()
    assert (sdir / "session.yaml").read_text() == before
    assert not (sdir / "logs" / "sync.log").exists()
    assert not load_session(sdir).sync


# ---------------------------------------------------------------------------
# pull
# ---------------------------------------------------------------------------


def test_pull_brings_decisions_and_only_selected_raws(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas, raws=True)

    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    bare = sync.local_session_for(fresh)
    result = sync.sync_session(bare, mode="pull", root=nas)

    assert result["ok"] is True
    assert (fresh / "session.yaml").is_file()
    assert load_session(fresh).name == "2023-03-15-pilot"
    assert (fresh / "tune.yaml").read_text() == "exposure: 0.2\n"
    assert (fresh / "selects" / "DSCF1001").is_file()
    assert (fresh / "rejects" / "DSCF1002").is_file()
    # Only the RAW the selects ask for comes down.
    assert (fresh / "raw" / "DSCF1001.RAF").read_bytes() == (
        sdir / "raw" / "DSCF1001.RAF"
    ).read_bytes()
    assert not (fresh / "raw" / "DSCF1002.RAF").exists()
    assert not (fresh / "raw" / "DSCF1003.RAF").exists()
    # Finished exports are push-side only.
    assert not (fresh / "export" / "print" / "DSCF1001.jpg").exists()
    # The pulled session kept its own path and the new manifest.
    sess = load_session(fresh)
    assert sess.path == str(fresh)
    assert "raw/DSCF1001.RAF" in sess.sync["manifest"]
    assert sess.sync["last_direction"] == "pull"


def test_pull_raws_flag_brings_every_raw(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas, raws=True)
    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    sync.sync_session(sync.local_session_for(fresh), mode="pull", root=nas, raws=True)
    for name in ("DSCF1001.RAF", "DSCF1002.RAF", "DSCF1003.RAF"):
        assert (fresh / "raw" / name).is_file()


def test_pull_into_cache_folder(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas, raws=True)
    cache = tmp_path / "cache"
    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    result = sync.sync_session(
        sync.local_session_for(fresh), mode="pull", root=nas, cache=cache
    )
    assert result["ok"] is True
    assert (cache / "raw" / "DSCF1001.RAF").is_file()
    assert (cache / "selects" / "DSCF1001").is_file()
    assert not (fresh / "raw").exists()
    assert (fresh / "session.yaml").is_file()


def test_pull_dry_run_writes_nothing(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas)
    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    result = sync.sync_session(
        sync.local_session_for(fresh), mode="pull", root=nas, dry_run=True
    )
    assert result["dry_run"] is True
    assert "selects/DSCF1001" in result["pulled"]
    assert list(fresh.rglob("*")) == []


# ---------------------------------------------------------------------------
# safety
# ---------------------------------------------------------------------------


def test_both_sides_changed_is_refused_and_reported(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas)
    remote_dir = nas / "2023" / "2023-03-15-pilot"

    (sdir / "selects" / "DSCF1001").write_text("local change\n")
    (remote_dir / "selects" / "DSCF1001").write_text("nas change\n")

    result = _run(sdir, "push", root=nas)
    assert result["conflicts"] == ["selects/DSCF1001"]
    assert result["ok"] is False
    assert "selects/DSCF1001" not in result["pushed"]
    assert (remote_dir / "selects" / "DSCF1001").read_text() == "nas change\n"
    assert (sdir / "selects" / "DSCF1001").read_text() == "local change\n"

    # The same divergence is refused from the pull side too.
    pulled = _run(sdir, "pull", root=nas)
    assert "selects/DSCF1001" in pulled["conflicts"]
    assert pulled["ok"] is False
    assert (sdir / "selects" / "DSCF1001").read_text() == "local change\n"
    assert (remote_dir / "selects" / "DSCF1001").read_text() == "nas change\n"


def test_conflict_stops_the_whole_run_before_anything_moves(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas)
    remote_dir = nas / "2023" / "2023-03-15-pilot"
    (sdir / "selects" / "DSCF1001").write_text("local change\n")
    (remote_dir / "selects" / "DSCF1001").write_text("nas change\n")
    (sdir / "rejects" / "DSCF1002").write_text("rejected-both\n")

    result = _run(sdir, "push", root=nas)
    assert result["ok"] is False
    assert result["conflicts"] == ["selects/DSCF1001"]
    assert result["pushed"] == []
    # The unrelated local edit was not sent either: the run stopped first.
    assert (remote_dir / "rejects" / "DSCF1002").read_text() == "no\n"
    # The refusal is on record in logs/.
    assert "conflicts=1" in (sdir / "logs" / "sync.log").read_text()


def test_one_sided_change_flows_without_conflict(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas)
    remote_dir = nas / "2023" / "2023-03-15-pilot"

    # Only local changed: push sends it.
    (sdir / "selects" / "DSCF1001").write_text("local change\n")
    result = _run(sdir, "push", root=nas)
    assert result["conflicts"] == []
    assert (remote_dir / "selects" / "DSCF1001").read_text() == "local change\n"

    # Only the other side changed: pull brings it down.
    (remote_dir / "tune.yaml").write_text("exposure: -0.3\n")
    result = _run(sdir, "pull", root=nas)
    assert result["conflicts"] == []
    assert (sdir / "tune.yaml").read_text() == "exposure: -0.3\n"
    assert "tune.yaml" in result["pulled"]


def test_decision_fields_round_trip_and_sync_block_never_conflicts(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas)
    # A second push with nothing changed must not see the sync block as a diff.
    second = _run(sdir, "push", root=nas)
    assert second["conflicts"] == [] and second["pushed"] == []

    # A real decision change on both sides is a conflict.
    local = load_session(sdir)
    local.keywords = ["local"]
    save_session(local)
    remote_dir = nas / "2023" / "2023-03-15-pilot"
    remote_data = yaml.safe_load((remote_dir / "session.yaml").read_text())
    remote_data["keywords"] = ["nas"]
    (remote_dir / "session.yaml").write_text(
        yaml.safe_dump(remote_data, sort_keys=False, allow_unicode=True)
    )

    result = _run(sdir, "push", root=nas)
    assert result["conflicts"] == ["session.yaml"]
    assert result["ok"] is False


def test_date_corrections_and_tune_travel_on_pull(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    sess = load_session(sdir)
    sess.frame_corrections = {"DSCF1001": {"corrected_dt": "2023-03-15T08:30:00", "source": "user-frame"}}
    sess.dt_offset_seconds = 3600
    save_session(sess)
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas)

    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    sync.sync_session(sync.local_session_for(fresh), mode="pull", root=nas)
    pulled = load_session(fresh)
    assert pulled.dt_offset_seconds == 3600
    assert pulled.frame_corrections["DSCF1001"]["source"] == "user-frame"


def test_deletes_never_propagate(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas)
    remote_dir = nas / "2023" / "2023-03-15-pilot"

    # Deleted locally: the NAS copy stays.
    (sdir / "rejects" / "DSCF1002").unlink()
    _run(sdir, "push", root=nas)
    assert (remote_dir / "rejects" / "DSCF1002").is_file()

    # Deleted on the NAS: pull restores it locally instead of deleting.
    (remote_dir / "tune.yaml").unlink()
    _run(sdir, "pull", root=nas)
    assert (sdir / "tune.yaml").is_file()


def test_checksum_mismatch_after_push_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    real_rsync = sync._rsync

    def corrupting_rsync(src: str, dest: str, *, extra=()) -> None:
        real_rsync(src, dest, extra=extra)
        if str(dest).endswith("tune.yaml"):
            Path(dest).write_text("corrupted\n")

    monkeypatch.setattr(sync, "_rsync", corrupting_rsync)
    result = _run(sdir, "push", root=nas)
    assert result["ok"] is False
    assert "tune.yaml" in result["pushed"]
    assert any(e["path"] == "tune.yaml" for e in result["errors"])
    assert "tune.yaml" not in load_session(sdir).sync["manifest"]


def test_checksum_mismatch_after_pull_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    _run(sdir, "push", root=nas)
    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    real_rsync = sync._rsync

    def corrupting_rsync(src: str, dest: str, *, extra=()) -> None:
        real_rsync(src, dest, extra=extra)
        if str(dest).endswith("tune.yaml"):
            Path(dest).write_text("corrupted\n")

    monkeypatch.setattr(sync, "_rsync", corrupting_rsync)
    result = sync.sync_session(sync.local_session_for(fresh), mode="pull", root=nas)
    assert result["ok"] is False
    assert any(e["path"] == "tune.yaml" for e in result["errors"])
    assert "tune.yaml" not in load_session(fresh).sync["manifest"]


def test_pull_with_no_remote_session_fails_cleanly(tmp_path: Path) -> None:
    nas = tmp_path / "nas"
    nas.mkdir()
    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    result = sync.sync_session(sync.local_session_for(fresh), mode="pull", root=nas)
    assert result["ok"] is True
    assert result["pulled"] == []
    # Nothing on the other side: no session.yaml is invented.
    assert not (fresh / "session.yaml").exists()


# ---------------------------------------------------------------------------
# SSH + rsync transport (the NAS path), driven through a local stand-in
# ---------------------------------------------------------------------------


def _nas_stand_in(
    monkeypatch: pytest.MonkeyPatch, nas: Path, host: str = "nas-test"
) -> list[list[str]]:
    """Swap the SSH/rsync helpers for a stand-in that runs them on this machine.

    The shipped ``nas_sync.py`` script runs for real; only the transport is
    faked, so the command strings ``photo sync`` builds are exercised as-is.
    """
    calls: list[list[str]] = []

    def _local(raw: str) -> Path:
        if raw.startswith(REMOTE_ROOT_DEFAULT):
            return nas / raw[len(REMOTE_ROOT_DEFAULT) :].lstrip("/")
        return Path(raw)

    def fake_ssh(
        host_: str, command: str, *, check: bool = True, input_text=None, timeout=None
    ):
        calls.append(["ssh", host_, command])
        parts = shlex.split(command)
        if parts[:2] == ["python3", "-"]:
            proc = subprocess.run(
                [sys.executable, "-", str(_local(parts[2])), *parts[3:]],
                input=input_text,
                capture_output=True,
                text=True,
                check=False,
            )
        elif parts[:2] == ["mkdir", "-p"]:
            for raw in parts[2:]:
                _local(raw).mkdir(parents=True, exist_ok=True)
            proc = subprocess.CompletedProcess(command, 0, "", "")
        elif parts[:1] == ["cat"]:
            path = _local(parts[1])
            proc = (
                subprocess.CompletedProcess(command, 0, path.read_text(), "")
                if path.is_file()
                else subprocess.CompletedProcess(command, 1, "", "missing")
            )
        else:
            raise AssertionError(f"unexpected remote command: {command}")
        if check and proc.returncode != 0:
            raise RuntimeError(f"ssh {host_}: {command} failed: {proc.stderr}")
        return proc

    def fake_rsync(src: str, dest: str, *, extra=()) -> None:
        calls.append(["rsync", src, dest, *extra])
        if src.startswith(f"{host}:"):
            source = _local(src.split(":", 1)[1])
            target = Path(dest)
        else:
            source = Path(src)
            assert dest.startswith(f"{host}:"), dest
            target = _local(dest.split(":", 1)[1])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    monkeypatch.setattr(sync, "_ssh_run", fake_ssh)
    monkeypatch.setattr(sync, "_rsync", fake_rsync)
    return calls


def test_remote_push_and_pull_go_over_ssh_and_rsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    calls = _nas_stand_in(monkeypatch, nas)
    cfg = UserConfig(nas_python="python3")

    result = sync.sync_session(
        load_session(sdir),
        mode="push",
        raws=True,
        host="nas-test",
        remote_root=REMOTE_ROOT_DEFAULT,
        cfg=cfg,
    )
    assert result["ok"] is True, result["errors"]
    remote_dir = nas / "2023" / "2023-03-15-pilot"
    assert (remote_dir / "session.yaml").is_file()
    assert (remote_dir / "export" / "print" / "DSCF1001.jpg").is_file()
    ssh_calls = [c for c in calls if c[0] == "ssh"]
    assert any("mkdir -p" in c[2] for c in ssh_calls)
    assert any(c[0] == "rsync" and c[2].startswith("nas-test:") for c in calls)
    # Every push is verified by hashing the far side after the copy.
    assert any("--hash" in c[2] for c in ssh_calls)

    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    pulled = sync.sync_session(
        sync.local_session_for(fresh),
        mode="pull",
        host="nas-test",
        remote_root=REMOTE_ROOT_DEFAULT,
        raws=True,
        cfg=cfg,
    )
    assert pulled["ok"] is True, pulled["errors"]
    assert (fresh / "selects" / "DSCF1001").is_file()
    assert (fresh / "raw" / "DSCF1001.RAF").is_file()
    assert any(c[0] == "rsync" and c[1].startswith("nas-test:") for c in calls)


def test_remote_paths_keep_the_space_in_the_nas_path() -> None:
    session_dir = f"{REMOTE_ROOT_DEFAULT}/2023/2023-03-15-pilot"
    spec = sync.Target(host="lewinarchives", root=REMOTE_ROOT_DEFAULT).display_path(session_dir)
    assert spec == f"lewinarchives:{session_dir}"
    from domestic_soul_sniper.snapshot import _rsync_remote_spec

    assert "Photo\\ Archive" in _rsync_remote_spec(spec)


def test_ssh_commands_quote_a_space_in_the_remote_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    calls = _nas_stand_in(monkeypatch, nas)

    result = sync.sync_session(
        load_session(sdir),
        mode="push",
        host="nas-test",
        remote_root=REMOTE_ROOT_DEFAULT,
        cfg=UserConfig(nas_python="python3"),
    )
    assert result["ok"] is True, result["errors"]
    listing = [c[2] for c in calls if c[0] == "ssh" and c[2].startswith("python3 - ")]
    assert listing
    # The remote root keeps its space inside one quoted argument.
    assert shlex.split(listing[0])[2] == f"{REMOTE_ROOT_DEFAULT}/2023/2023-03-15-pilot"


def test_shipped_nas_script_lists_and_hashes(tmp_path: Path) -> None:
    script = (Path(sync.__file__).with_name("nas_sync.py")).read_text()
    root = tmp_path / "sess"
    (root / "selects").mkdir(parents=True)
    (root / "selects" / "DSCF1001").write_text("pick\n")
    (root / "raw").mkdir()
    (root / "raw" / "DSCF1001.RAF").write_bytes(b"raw-one" * 100)

    listed = subprocess.run(
        [sys.executable, "-", str(root)], input=script, capture_output=True, text=True, check=False
    )
    assert listed.returncode == 0, listed.stderr
    rows = {json.loads(line)["p"]: json.loads(line) for line in listed.stdout.splitlines()}
    assert set(rows) == {"selects/DSCF1001", "raw/DSCF1001.RAF"}
    assert rows["raw/DSCF1001.RAF"]["s"] == 700

    hashed = subprocess.run(
        [sys.executable, "-", str(root), "--hash", "raw/DSCF1001.RAF", "missing.bin"],
        input=script,
        capture_output=True,
        text=True,
        check=False,
    )
    assert hashed.returncode == 0, hashed.stderr
    payload = {json.loads(line)["p"]: json.loads(line) for line in hashed.stdout.splitlines()}
    assert payload["raw/DSCF1001.RAF"]["sha256"] == _sha(root / "raw" / "DSCF1001.RAF")
    assert "error" in payload["missing.bin"]

    missing_root = subprocess.run(
        [sys.executable, "-", str(tmp_path / "nope")],
        input=script,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_root.returncode == 0 and missing_root.stdout == ""


# ---------------------------------------------------------------------------
# CLI wiring and status
# ---------------------------------------------------------------------------


def test_cli_sync_dry_run_push_pull_json_and_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    monkeypatch.setattr(cli, "require_config", lambda: UserConfig())

    rc = cli.main(["sync", str(sdir), "--push", "--root", str(nas), "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and "selects/DSCF1001" in out["pushed"]
    assert not nas.exists()

    rc = cli.main(["sync", str(sdir), "--push", "--root", str(nas), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["verified"] == len(out["pushed"])
    assert (nas / "2023" / "2023-03-15-pilot" / "session.yaml").is_file()

    rc = cli.main(["sync", str(sdir), "--push", "--root", str(nas)])
    assert rc == 0
    human = capsys.readouterr().out
    assert "pushed=0" in human and "skipped=" in human

    fresh = tmp_path / "laptop-b" / "2023-03-15-pilot"
    fresh.mkdir(parents=True)
    rc = cli.main(["sync", str(fresh), "--pull", "--root", str(nas)])
    assert rc == 0
    human = capsys.readouterr().out
    assert "pull" in human and "pulled=" in human
    assert (fresh / "session.yaml").is_file()


def test_cli_sync_conflict_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    monkeypatch.setattr(cli, "require_config", lambda: UserConfig())
    assert cli.main(["sync", str(sdir), "--push", "--root", str(nas)]) == 0
    capsys.readouterr()

    remote_dir = nas / "2023" / "2023-03-15-pilot"
    (sdir / "selects" / "DSCF1001").write_text("local change\n")
    (remote_dir / "selects" / "DSCF1001").write_text("nas change\n")
    rc = cli.main(["sync", str(sdir), "--push", "--root", str(nas)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "conflict" in (captured.err + captured.out).lower()
    assert "selects/DSCF1001" in captured.out


def test_status_json_gains_sync_state(tmp_path: Path) -> None:
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    assert build_status(load_session(sdir))["sync"]["configured"] is False

    _run(sdir, "push", root=nas)
    st = build_status(load_session(sdir))
    assert st["sync"]["configured"] is True
    assert st["sync"]["last_direction"] == "push"
    assert st["sync"]["last_sync"]
    assert st["sync"]["tracked_files"] == 6
    assert st["sync"]["last_result"]["pushed"] == 6
    assert st["sync"]["last_result"]["conflicts"] == []
    assert '"sync"' in to_json(st)


def test_rsync_is_asked_to_keep_a_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopped transfer must resume at file granularity: rsync gets --partial."""
    sdir = _make_session(tmp_path / "archive")
    nas = tmp_path / "nas"
    real_rsync = sync._rsync
    calls: list[tuple[str, ...]] = []

    def spy(src: str, dest: str, *, extra=()):
        calls.append(tuple(extra))
        real_rsync(src, dest, extra=extra)

    monkeypatch.setattr(sync, "_rsync", spy)

    result = _run(sdir, "push", root=nas)
    assert result["ok"] is True
    assert calls, "push must copy files through _rsync"
    assert all("--partial" in flags for flags in calls)

    calls.clear()
    fresh = tmp_path / "fresh" / "2023" / "2023-03-15-pilot"
    session = sync.local_session_for(fresh)
    result = sync.sync_session(session, mode="pull", root=nas)
    assert result["ok"] is True
    assert calls, "pull must copy files through _rsync"
    assert all("--partial" in flags for flags in calls)
