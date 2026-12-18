"""Catalog CLI skeleton tests: init, status --json, stats."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from domestic_soul_sniper import cli
from domestic_soul_sniper.catalog import SCHEMA_VERSION
from domestic_soul_sniper.config import UserConfig


def test_status_json_reports_zero_counts_on_fresh_catalog(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "catalog.db"
    assert cli.main(["catalog", "init", "--db", str(db)]) == 0

    capsys.readouterr()
    assert cli.main(["catalog", "status", "--db", str(db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["initialized"] is True
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["path"] == str(db)
    assert payload["last_scan"] is None
    counts = payload["counts"]
    assert counts == {
        "files": 0,
        "images": 0,
        "videos": 0,
        "stubs": 0,
        "other": 0,
        "bytes": 0,
        "video_bytes": 0,
        "hashed": 0,
        "sessions": 0,
        "scan_runs": 0,
    }


def test_cli_uses_config_catalog_path_without_db_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "configured.db"
    monkeypatch.setattr(cli, "load_config", lambda: UserConfig(catalog_path=str(db)))

    assert cli.main(["catalog", "init"]) == 0
    assert "Catalog ready" in capsys.readouterr().out
    assert db.is_file()

    assert cli.main(["catalog", "stats", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["path"] == str(db)
    assert stats["totals"]["images"] == 0


def test_cli_catalog_status_and_stats_human_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "catalog.db"
    assert cli.main(["catalog", "init", "--db", str(db)]) == 0
    capsys.readouterr()

    assert cli.main(["catalog", "status", "--db", str(db)]) == 0
    human = capsys.readouterr().out
    assert f"schema:   v{SCHEMA_VERSION} (initialized)" in human
    assert "images=0 videos=0 stubs=0 other=0" in human

    assert cli.main(["catalog", "stats", "--db", str(db)]) == 0
    stats_human = capsys.readouterr().out
    assert "images=0 videos=0 stubs=0 other=0 files=0 bytes=0" in stats_human
