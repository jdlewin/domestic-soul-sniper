"""GSD-304: Plex layout spike helpers (guards, plan, evidence summaries)."""

from __future__ import annotations

from pathlib import Path

import pytest

from domestic_soul_sniper import plex_spike
from domestic_soul_sniper.plex_spike import (
    CONTROL_SPIKE_ROOT,
    DEFAULT_SPIKE_ROOT,
    LIB_A_TITLE,
    LIB_B_TITLE,
    SAMPLES,
    SCRATCH_SPIKE_ROOT,
    PlexClient,
    PlexSpikeError,
    format_cleanup_human,
    format_evidence_human,
    format_setup_human,
    library_root_for,
    parse_sections,
    summarize_evidence,
    tree_files,
    validate_spike_root,
    wait_for_scan,
)


def test_sample_set_has_the_planned_variants() -> None:
    variants = [s.variant for s in SAMPLES]
    assert len(SAMPLES) == 6
    assert variants.count("normal") == 3
    assert {"wrong-exif", "no-date", "name-clash"} <= set(variants)
    assert all(s.source_raf.startswith(plex_spike.SAMPLE_ROOT) for s in SAMPLES)
    assert len({s.source_raf for s in SAMPLES}) == 6


def test_tree_files_a_is_jpeg_only_and_b_adds_raw_alongside() -> None:
    a = tree_files("A")
    b = tree_files("B")
    assert len(a) == 6
    assert len(b) == 12
    assert all(row["kind"] == "jpeg" for row in a)
    assert sum(1 for row in b if row["kind"] == "raw") == 6
    jpeg_paths = {row["path"] for row in b if row["kind"] == "jpeg"}
    raw_paths = {row["path"] for row in b if row["kind"] == "raw"}
    assert jpeg_paths == {row["path"] for row in a}
    assert all(path.endswith(".RAF") for path in raw_paths)
    for sample in SAMPLES:
        assert sample.folder_rel in jpeg_paths
        raw = sample.raw_rel
        assert raw in raw_paths
        assert raw.rsplit("/", 1)[0] == sample.folder_rel.rsplit("/", 1)[0]
    with pytest.raises(PlexSpikeError):
        tree_files("C")


def test_validate_spike_root_accepts_both_test_roots() -> None:
    assert DEFAULT_SPIKE_ROOT == SCRATCH_SPIKE_ROOT
    for root in (SCRATCH_SPIKE_ROOT, CONTROL_SPIKE_ROOT):
        assert validate_spike_root(root) == root
        assert validate_spike_root(root + "/") == root
        assert validate_spike_root(root + "/A") == root + "/A"
        assert validate_spike_root(root + "//A/") == root + "/A"
    assert validate_spike_root(SCRATCH_SPIKE_ROOT) == DEFAULT_SPIKE_ROOT
    assert library_root_for(DEFAULT_SPIKE_ROOT, "A") == DEFAULT_SPIKE_ROOT + "/A"


def test_validate_spike_root_only_allows_the_test_tree() -> None:
    for bad in (
        "",
        "/",
        "/volume1/Photo Archive",
        "/volume1/Photo Archive/domestic-soul-sniper",
        "/volume1/Photo Archive/domestic-soul-sniper/catalog",
        "/volume1/Media/Scratch",
        "/volume1/Media/Scratch/something-else",
        "/volume1/Media/Photos/gsd-304-plex-test",
        "/volume1/Family Photos/Unprocessed Photos",
        "/tmp/plex-test",
    ):
        with pytest.raises(PlexSpikeError):
            validate_spike_root(bad)


def test_validate_spike_root_refuses_dot_dot_paths() -> None:
    for root in (SCRATCH_SPIKE_ROOT, CONTROL_SPIKE_ROOT):
        for bad in (
            root + "/..",
            root + "/../..",
            root + "/A/../..",
            root + "/A/../../Photo Archive/domestic-soul-sniper/plex-test",
            root + "/../../../volume1/Family Photos/Unprocessed Photos",
            root + "/../../..",
            root + "/A/../B",
        ):
            with pytest.raises(PlexSpikeError):
                validate_spike_root(bad)
    # A path that uses dot-dot to reach an allowed root from outside is refused too.
    with pytest.raises(PlexSpikeError):
        validate_spike_root(
            "/volume1/Media/Scratch/other/../../" + SCRATCH_SPIKE_ROOT.lstrip("/")
        )
    assert validate_spike_root(SCRATCH_SPIKE_ROOT + "/A/") == SCRATCH_SPIKE_ROOT + "/A"


def test_library_root_rejects_unknown_label() -> None:
    with pytest.raises(PlexSpikeError):
        library_root_for(DEFAULT_SPIKE_ROOT, "X")


def test_parse_sections_keeps_locations() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<MediaContainer size="2">
  <Directory key="7" type="photo" title="GSD-304 Test A" agent="tv.plex.agents.none">
    <Location id="11" path="/volume1/Media/Scratch/gsd-304-plex-test/A" />
  </Directory>
  <Directory key="8" type="photo" title="GSD-304 Test B" refreshing="1">
    <Location id="12" path="/volume1/Media/Scratch/gsd-304-plex-test/B" />
  </Directory>
</MediaContainer>"""
    sections = parse_sections(xml)
    assert [s["key"] for s in sections] == ["7", "8"]
    assert sections[0]["locations"] == [DEFAULT_SPIKE_ROOT + "/A"]
    assert sections[1]["title"] == LIB_B_TITLE
    assert sections[1]["refreshing"] == "1"


def _photo(key: str, title: str, file: str, *, year: str = "2020", date: str = "2020-03-26") -> dict:
    return {
        "tag": "Photo",
        "attrs": {
            "ratingKey": key,
            "title": title,
            "year": year,
            "originallyAvailableAt": date,
        },
        "children": [
            {
                "tag": "Media",
                "attrs": {},
                "children": [{"tag": "Part", "attrs": {"file": file}, "children": []}],
            }
        ],
    }


def _album(key: str, title: str, children: list[dict]) -> dict:
    return {
        "tag": "Directory",
        "attrs": {"ratingKey": key, "title": title, "type": "photo"},
        "children": children,
    }


def test_summarize_evidence_counts_photos_raws_and_duplicate_files() -> None:
    evidence = {
        "sections": [
            {
                "title": LIB_A_TITLE,
                "section": {"key": "7", "locations": [DEFAULT_SPIKE_ROOT + "/A"]},
                "tree": [
                    _album(
                        "100",
                        "2020-03-26-downtown-walk",
                        [
                            _photo("101", "a", "/nas/A/2020/2020-03-26-walk/a.jpg"),
                            _photo("102", "b", "/nas/A/2020/2020-03-26-walk/b.jpg"),
                            _photo("103", "a-again", "/nas/A/2020/2020-03-26-walk/a.jpg"),
                        ],
                    )
                ],
            },
            {
                "title": LIB_B_TITLE,
                "section": {"key": "8", "locations": [DEFAULT_SPIKE_ROOT + "/B"]},
                "tree": [
                    _album(
                        "200",
                        "2020-03-26-downtown-walk",
                        [
                            _photo("201", "a", "/nas/B/2020/2020-03-26-walk/a_print.jpg"),
                            _photo("202", "a", "/nas/B/2020/2020-03-26-walk/a.RAF"),
                        ],
                    )
                ],
            },
        ]
    }
    summary = summarize_evidence(evidence)
    a = summary["sections"][LIB_A_TITLE]
    b = summary["sections"][LIB_B_TITLE]
    assert a["photos"] == 3
    assert a["albums"] == [{"title": "2020-03-26-downtown-walk", "rating_key": "100", "type": "photo", "index": None, "year": None}]
    assert a["duplicate_files"] == {"/nas/A/2020/2020-03-26-walk/a.jpg": 2}
    assert a["photo_rows"][0]["originally_available_at"] == "2020-03-26"
    assert b["photos"] == 2
    assert b["raw_items"] == ["/nas/B/2020/2020-03-26-walk/a.RAF"]
    assert b["duplicate_files"] == {}


def test_format_evidence_human_names_sections_and_blocker() -> None:
    evidence = {
        "blocked": {"reason": "Plex indexed 0 photos", "likely_cause": "ACL"},
        "summary": {
            "sections": {
                LIB_A_TITLE: {
                    "section_key": "7",
                    "location": [DEFAULT_SPIKE_ROOT + "/A"],
                    "albums": [],
                    "photos": 0,
                    "photo_rows": [],
                    "raw_items": [],
                    "duplicate_files": {},
                }
            }
        },
    }
    text = format_evidence_human(evidence)
    assert "BLOCKED: Plex indexed 0 photos" in text
    assert "likely cause: ACL" in text
    assert LIB_A_TITLE in text
    assert "photos indexed: 0" in text


def test_format_setup_and_cleanup_human() -> None:
    manifest = {
        "host": "lewinarchives",
        "spike_root": DEFAULT_SPIKE_ROOT,
        "files": [
            {"kind": "jpeg"},
            {"kind": "jpeg"},
            {"kind": "raw"},
            {"kind": "raw"},
        ],
        "samples": [
            {
                "key": "dscf4614",
                "variant": "normal",
                "folder": "2020/2020-03-26-downtown-walk",
                "jpeg_exif": {"DateTimeOriginal": "2020:03:26 13:33:38"},
            }
        ],
    }
    setup_text = format_setup_human(manifest)
    assert "files: 4 (jpeg=2, raw=2)" in setup_text
    assert "dscf4614 [normal]" in setup_text
    assert "exif_date=2020:03:26 13:33:38" in setup_text

    report = {
        "spike_root": DEFAULT_SPIKE_ROOT,
        "removed_sections": [
            {"title": LIB_A_TITLE, "key": "7", "locations": [DEFAULT_SPIKE_ROOT + "/A"]}
        ],
        "removed_directories": [""],
        "removed_files": [{"relative_path": "A/x.jpg", "size_bytes": 12}],
        "root_exists_after": False,
    }
    cleanup_text = format_cleanup_human(report)
    assert "Removed Plex libraries: 1" in cleanup_text
    assert LIB_A_TITLE in cleanup_text
    assert "removed_files" not in cleanup_text
    assert "A/x.jpg (12 bytes)" in cleanup_text
    assert "Root exists after cleanup: False" in cleanup_text


class _FakeClient:
    def __init__(self, responses):
        self._sections = iter(responses["sections"])
        self._counts = iter(responses["counts"])
        self.calls = 0

    def sections(self):
        self.calls += 1
        return next(self._sections)

    def raw(self, path):
        count = next(self._counts)
        return f'<MediaContainer size="{count}"></MediaContainer>'


def test_wait_for_scan_waits_for_idle_and_stable_counts() -> None:
    idle = [{"key": "7", "refreshing": "0", "scannedAt": "1"}]
    busy = [{"key": "7", "refreshing": "1", "scannedAt": "1"}]
    client = _FakeClient(
        {
            "sections": [busy, idle, idle, idle],
            "counts": [0, 3, 3, 3],
        }
    )
    ticks = iter(range(1000))
    history = wait_for_scan(
        client,
        ["7"],
        timeout=10.0,
        interval=0.0,
        sleep=lambda _: None,
        monotonic=lambda: float(next(ticks)),
    )
    assert len(history) == 4
    assert history[-1]["sections"][0]["count"] == 3
    assert history[-1]["sections"][0]["refreshing"] == "0"


def test_wait_for_scan_times_out_when_never_settles() -> None:
    busy = [{"key": "7", "refreshing": "1", "scannedAt": "1"}]
    client = _FakeClient({"sections": [busy] * 5, "counts": [0] * 5})
    calls = {"n": 0}

    def tick() -> float:
        calls["n"] += 1
        return 0.0 if calls["n"] == 1 else 999.0

    with pytest.raises(PlexSpikeError):
        wait_for_scan(
            client,
            ["7"],
            timeout=1.0,
            interval=0.0,
            sleep=lambda _: None,
            monotonic=tick,
        )


def test_plex_client_requires_token(monkeypatch) -> None:
    monkeypatch.delenv("PLEX_TOKEN", raising=False)
    with pytest.raises(PlexSpikeError):
        PlexClient()


def test_no_secret_is_written_in_evidence_shape() -> None:
    # The evidence collector carries only paths, dates and XML, never tokens.
    src = Path(plex_spike.__file__).read_text(encoding="utf-8")
    assert "X-Plex-Token" in src  # header name is fine
    assert "PLEX_TOKEN=" not in src
