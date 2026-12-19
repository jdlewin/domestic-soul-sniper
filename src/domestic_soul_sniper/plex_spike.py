"""Plex layout spike for finished JPEGs and kept RAWs (GSD-304).

Read-mostly experiment helpers.  Everything this module writes on the NAS
stays under a throwaway test root.  Two roots are allowed: the control folder
tree

    /volume1/Photo Archive/domestic-soul-sniper/plex-test/

and the Plex-readable Scratch tree (the default, since Plex service users
can traverse and read /volume1/Media/Scratch):

    /volume1/Media/Scratch/gsd-304-plex-test/

Two throwaway trees are built there from a handful of read-only sample RAFs
on the NAS:

    A/  finished JPEGs only, in YYYY/YYYY-MM-DD-slug folders
    B/  the same shoot folders with each JPEG beside its RAW

Then two throwaway Plex photo libraries ("GSD-304 Test A" and
"GSD-304 Test B") point at those trees.  ``observe`` records what Plex
indexed and shows; ``cleanup`` deletes both test libraries and the whole
test tree and lists exactly what went away.

The sample source RAFs are only ever read.  No production folder is
touched.  Nothing here rewrites EXIF outside the throwaway copies.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONTROL_ROOT = "/volume1/Photo Archive/domestic-soul-sniper"
CONTROL_SPIKE_ROOT = CONTROL_ROOT + "/plex-test"
SCRATCH_ROOT = "/volume1/Media/Scratch"
SCRATCH_SPIKE_ROOT = SCRATCH_ROOT + "/gsd-304-plex-test"
ALLOWED_SPIKE_ROOTS = (CONTROL_SPIKE_ROOT, SCRATCH_SPIKE_ROOT)
DEFAULT_SPIKE_ROOT = SCRATCH_SPIKE_ROOT
DEFAULT_PLEX_URL = "http://lewinarchives.local:32400"
LIB_A_TITLE = "GSD-304 Test A"
LIB_B_TITLE = "GSD-304 Test B"
LIB_TITLES = (LIB_A_TITLE, LIB_B_TITLE)

SAMPLE_ROOT = "/volume1/Family Photos/Unprocessed Photos"
SAMPLE_SOURCES = {
    "dscf4614": SAMPLE_ROOT + "/2020/03/DSCF4614.RAF",
    "dscf4618": SAMPLE_ROOT + "/2020/03/DSCF4618.RAF",
    "dscf4619": SAMPLE_ROOT + "/2020/03/DSCF4619.RAF",
    "dscf4625": SAMPLE_ROOT + "/2020/03/DSCF4625.RAF",
    "dscf4626": SAMPLE_ROOT + "/2020/03/DSCF4626.RAF",
    "dscf4025": SAMPLE_ROOT + "/2021/April/DSCF4025.RAF",
}

WRONG_EXIF_DT = "1999:01:01 00:00:00"


@dataclass(frozen=True)
class Sample:
    key: str
    source_raf: str
    folder: str
    stem: str
    variant: str  # normal | wrong-exif | no-date | name-clash

    @property
    def jpeg_name(self) -> str:
        return f"{self.stem}_print.jpg"

    @property
    def raw_name(self) -> str:
        return f"{self.stem}.RAF"

    @property
    def folder_rel(self) -> str:
        return f"{self.folder}/{self.jpeg_name}"

    @property
    def raw_rel(self) -> str:
        return f"{self.folder}/{self.raw_name}"


# Six real RAFs read from the read-only share.  Five normal / date-edge
# JPEGs come from their embedded previews; the name-clash file keeps the
# camera date in EXIF but gets a June 2020 folder and filename date.
SAMPLES: tuple[Sample, ...] = (
    Sample(
        key="dscf4614",
        source_raf=SAMPLE_SOURCES["dscf4614"],
        folder="2020/2020-03-26-downtown-walk",
        stem="20200326_133338_X-E3_DSCF4614",
        variant="normal",
    ),
    Sample(
        key="dscf4618",
        source_raf=SAMPLE_SOURCES["dscf4618"],
        folder="2020/2020-03-26-downtown-walk",
        stem="20200326_133528_X-E3_DSCF4618",
        variant="normal",
    ),
    Sample(
        key="dscf4025",
        source_raf=SAMPLE_SOURCES["dscf4025"],
        folder="2021/2021-04-10-river",
        stem="20210410_162601_X-E3_DSCF4025",
        variant="normal",
    ),
    Sample(
        key="dscf4619",
        source_raf=SAMPLE_SOURCES["dscf4619"],
        folder="2020/2020-03-26-downtown-walk",
        stem="20200326_134409_X-E3_DSCF4619",
        variant="wrong-exif",
    ),
    Sample(
        key="dscf4625",
        source_raf=SAMPLE_SOURCES["dscf4625"],
        folder="2020/2020-03-26-downtown-walk",
        stem="20200326_134928_X-E3_DSCF4625",
        variant="no-date",
    ),
    Sample(
        key="dscf4626",
        source_raf=SAMPLE_SOURCES["dscf4626"],
        folder="2020/2020-06-01-name-clash",
        stem="20200601_090000_X-E3_DSCF4626",
        variant="name-clash",
    ),
)


class PlexSpikeError(Exception):
    """The Plex layout spike refused to continue or could not finish."""


def validate_spike_root(root: str) -> str:
    """Return a cleaned root, or refuse anything outside the allowed test roots."""
    if not root:
        raise PlexSpikeError("spike root is empty")
    if ".." in root.split("/"):
        raise PlexSpikeError(f"spike root must not climb with '..': {root!r}")
    norm = posixpath.normpath(root.strip())
    if norm in ("", "/", ".") or not any(
        norm == allowed or norm.startswith(allowed + "/")
        for allowed in ALLOWED_SPIKE_ROOTS
    ):
        raise PlexSpikeError(
            f"spike root must live under one of {ALLOWED_SPIKE_ROOTS!r}, got {root!r}"
        )
    return norm


def library_root_for(spike_root: str, label: str) -> str:
    if label not in ("A", "B"):
        raise PlexSpikeError(f"unknown tree label {label!r}")
    return f"{validate_spike_root(spike_root)}/{label}"


def tree_files(label: str) -> list[dict[str, Any]]:
    """Planned files for tree A (JPEGs only) or B (JPEGs + RAWs)."""
    if label not in ("A", "B"):
        raise PlexSpikeError(f"unknown tree label {label!r}")
    files: list[dict[str, Any]] = []
    for sample in SAMPLES:
        files.append(
            {
                "path": sample.folder_rel,
                "kind": "jpeg",
                "sample": sample.key,
                "variant": sample.variant,
            }
        )
        if label == "B":
            files.append(
                {
                    "path": sample.raw_rel,
                    "kind": "raw",
                    "sample": sample.key,
                    "variant": sample.variant,
                }
            )
    return files


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ssh(host: str, command: str, *, input_bytes: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, command],
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise PlexSpikeError(f"ssh {host} failed ({proc.returncode}): {err or command}")
    return proc.stdout


def _grant_plex_read_acl(host: str, root: str) -> dict[str, Any]:
    """Give the Plex service users read on the throwaway tree.

    Stays inside the spike root.  Synology's ACL often blocks package users
    even when POSIX mode is 777.  Missing synoacltool (or a refused entry) is
    recorded, not fatal.
    """
    quoted_root = shlex.quote(root)
    command = (
        f"test -x /usr/syno/bin/synoacltool || exit 0; "
        f"find {quoted_root} -mindepth 0 -print0 | while IFS= read -r -d '' p; do "
        f"for u in PlexMediaServer plex; do "
        f"/usr/syno/bin/synoacltool -add \"$p\" "
        f"\"user:$u:allow:r-x---a-R-c--:fd--\" >/dev/null 2>&1 && echo \"$u\" || true; "
        f"done; done"
    )
    out = _ssh(host, "sh -c " + shlex.quote(command)).decode("utf-8", "replace")
    counts = {"PlexMediaServer": 0, "plex": 0}
    for line in out.splitlines():
        if line in counts:
            counts[line] += 1
    return counts


def probe_plex_readability(host: str, root: str) -> dict[str, Any]:
    """Read-only look at modes and ACLs along the control-folder path."""
    ancestors: list[str] = []
    parts = [p for p in root.split("/") if p]
    current = ""
    for part in parts:
        current += "/" + part
        ancestors.append(current)
    rows: list[dict[str, Any]] = []
    for path in ancestors:
        q = shlex.quote(path)
        out = _ssh(
            host,
            f"stat -c '%a %U %G' {q} 2>/dev/null || true; "
            f"/usr/syno/bin/synoacltool -get {q} 2>/dev/null | grep -E "
            f"'user:(PlexMediaServer|plex):|Owner:' || true",
        ).decode("utf-8", "replace").splitlines()
        rows.append(
            {
                "path": path,
                "stat": out[0] if out else "",
                "acl_lines": out[1:],
                "has_plex_media_server": any("PlexMediaServer" in line for line in out[1:]),
                "has_plex": any("user:plex:" in line for line in out[1:]),
            }
        )
    return {"host": host, "path": rows}


def _exiftool(args: list[str]) -> subprocess.CompletedProcess:
    exe = os.environ.get("EXIFTOOL") or "exiftool"
    return subprocess.run([exe, *args], capture_output=True, check=False)


def _exif_summary(path: Path) -> dict[str, Any]:
    proc = _exiftool(
        [
            "-json",
            "-Model",
            "-DateTimeOriginal",
            "-CreateDate",
            "-ModifyDate",
            "-FileName",
            str(path),
        ]
    )
    if proc.returncode != 0:
        return {"error": proc.stderr.decode("utf-8", "replace").strip()}
    try:
        rows = json.loads(proc.stdout.decode("utf-8"))
    except ValueError:
        return {}
    return rows[0] if rows else {}


def prepare_jpeg(sample: Sample, raf_path: Path, out_jpg: Path) -> None:
    """Extract the embedded JPEG preview from the copied RAF and mutate it."""
    proc = _exiftool(["-b", "-PreviewImage", str(raf_path)])
    if proc.returncode != 0 or not proc.stdout.startswith(b"\xff\xd8"):
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise PlexSpikeError(
            f"could not extract JPEG preview from {sample.source_raf}: {err}"
        )
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    out_jpg.write_bytes(proc.stdout)
    if sample.variant == "wrong-exif":
        res = _exiftool(
            [
                "-overwrite_original",
                "-P",
                f"-DateTimeOriginal={WRONG_EXIF_DT}",
                f"-CreateDate={WRONG_EXIF_DT}",
                f"-ModifyDate={WRONG_EXIF_DT}",
                str(out_jpg),
            ]
        )
        if res.returncode != 0:
            raise PlexSpikeError(
                f"failed to set wrong EXIF date: "
                f"{res.stderr.decode('utf-8', 'replace').strip()}"
            )
    elif sample.variant == "no-date":
        res = _exiftool(
            [
                "-overwrite_original",
                "-P",
                "-time:all=",
                str(out_jpg),
            ]
        )
        if res.returncode != 0:
            raise PlexSpikeError(
                f"failed to strip dates: "
                f"{res.stderr.decode('utf-8', 'replace').strip()}"
            )
    elif sample.variant == "name-clash":
        # Filename and folder say 2020-06-01; EXIF keeps the camera date.
        pass


def setup_tree(
    *,
    host: str,
    spike_root: str = DEFAULT_SPIKE_ROOT,
    stage_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Build both throwaway trees on the NAS from read-only sample RAFs.

    Returns a manifest describing every file created and its checksum.
    """
    root = validate_spike_root(spike_root)
    if _ssh(host, f"test -e {shlex.quote(root)} && echo exists || true").strip():
        raise PlexSpikeError(
            f"spike root already exists on {host}: {root} (run cleanup first)"
        )

    _ssh(host, f"mkdir -p {shlex.quote(root + '/A')} {shlex.quote(root + '/B')}")

    manifest: dict[str, Any] = {
        "host": host,
        "spike_root": root,
        "trees": {"A": library_root_for(root, "A"), "B": library_root_for(root, "B")},
        "samples": [],
        "files": [],
    }

    with tempfile.TemporaryDirectory(prefix="gsd304-plex-") as tmp:
        stage = Path(stage_dir).expanduser() if stage_dir else Path(tmp)
        stage.mkdir(parents=True, exist_ok=True)
        for sample in SAMPLES:
            raf_local = stage / f"{sample.key}.RAF"
            jpg_local = stage / f"{sample.key}.jpg"
            raw_bytes = _ssh(host, f"cat {shlex.quote(sample.source_raf)}")
            raf_local.write_bytes(raw_bytes)
            prepare_jpeg(sample, raf_local, jpg_local)
            info = {
                "key": sample.key,
                "source_raf": sample.source_raf,
                "folder": sample.folder,
                "stem": sample.stem,
                "variant": sample.variant,
                "jpeg_name": sample.jpeg_name,
                "raw_name": sample.raw_name,
                "jpeg_exif": _exif_summary(jpg_local),
                "raw_exif": _exif_summary(raf_local),
                "jpeg_sha256": _sha256_file(jpg_local),
                "raw_sha256": _sha256_file(raf_local),
            }
            manifest["samples"].append(info)

            dirs = [
                f"{root}/A/{sample.folder}",
                f"{root}/B/{sample.folder}",
            ]
            _ssh(host, "mkdir -p " + " ".join(shlex.quote(d) for d in dirs))
            targets = [
                ("A", "jpeg", f"{root}/A/{sample.folder_rel}", jpg_local),
                ("B", "jpeg", f"{root}/B/{sample.folder_rel}", jpg_local),
                ("B", "raw", f"{root}/B/{sample.raw_rel}", raf_local),
            ]
            for tree, kind, remote, local in targets:
                _ssh(
                    host,
                    f"cat > {shlex.quote(remote)}",
                    input_bytes=local.read_bytes(),
                )
                manifest["files"].append(
                    {
                        "tree": tree,
                        "kind": kind,
                        "sample": sample.key,
                        "path": remote,
                        "relative_path": remote.split(f"/{tree}/", 1)[1],
                        "size_bytes": local.stat().st_size,
                        "sha256": _sha256_file(local),
                    }
                )

    manifest["tree_files"] = {
        "A": tree_files("A"),
        "B": tree_files("B"),
    }
    manifest["acl"] = _grant_plex_read_acl(host, root)
    manifest["permission_probe"] = probe_plex_readability(host, root)
    return manifest


class PlexClient:
    """Tiny stdlib Plex XML client.  Token goes in a header, never a URL."""

    def __init__(
        self,
        url: str = DEFAULT_PLEX_URL,
        token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.url = url.rstrip("/")
        resolved = token or os.environ.get("PLEX_TOKEN")
        if not resolved:
            raise PlexSpikeError(
                "PLEX_TOKEN is not set (read it from ~/.hermes/.env, never print it)"
            )
        self.token: str = resolved
        self.timeout = timeout

    def request(
        self,
        path: str,
        *,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        ignore_disconnect: bool = False,
        retries: int = 3,
    ) -> tuple[int, bytes]:
        query = urllib.parse.urlencode(params or {})
        url = f"{self.url}{path}"
        if query:
            url += "?" + query
        last_exc: Exception | None = None
        for attempt in range(max(1, retries)):
            req = urllib.request.Request(url, method=method)
            req.add_header("X-Plex-Token", self.token)
            req.add_header("Accept", "application/xml")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return int(resp.status), resp.read()
            except urllib.error.HTTPError as exc:
                if ignore_disconnect and exc.code in (404, 500):
                    return int(exc.code), exc.read()
                body = exc.read().decode("utf-8", "replace")[:300]
                raise PlexSpikeError(
                    f"Plex {method} {path} failed: HTTP {exc.code} {body}"
                ) from exc
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last_exc = exc
                if ignore_disconnect:
                    return 0, b""
                if method == "GET" and attempt + 1 < retries:
                    time.sleep(1.0)
                    continue
        raise PlexSpikeError(f"Plex {method} {path} failed: {last_exc}")

    def sections(self) -> list[dict[str, Any]]:
        _, body = self.request("/library/sections")
        return parse_sections(body)

    def section(self, key: str) -> dict[str, Any] | None:
        _, body = self.request("/library/sections")
        for section in parse_sections(body):
            if str(section.get("key")) == str(key):
                return section
        return None

    def create_photo_section(self, title: str, location: str) -> str:
        params = {
            "name": title,
            "type": "photo",
            "agent": "tv.plex.agents.none",
            "scanner": "Plex Photo Scanner",
            "language": "en-US",
            "location": location,
        }
        _, body = self.request("/library/sections", method="POST", params=params)
        root = ET.fromstring(body)
        directory = root.find("Directory")
        if directory is None or not directory.attrib.get("key"):
            raise PlexSpikeError(f"Plex did not return a new section key for {title!r}")
        return str(directory.attrib["key"])

    def delete_section(self, key: str) -> None:
        self.request(
            f"/library/sections/{key}",
            method="DELETE",
            ignore_disconnect=True,
        )

    def refresh_section(self, key: str, *, force: bool = True) -> None:
        params = {"force": 1} if force else None
        self.request(f"/library/sections/{key}/refresh", params=params)

    def raw(self, path: str, params: dict[str, Any] | None = None) -> str:
        _, body = self.request(path, params=params)
        return body.decode("utf-8", "replace")


def parse_sections(xml_text: bytes | str) -> list[dict[str, Any]]:
    text = xml_text.decode("utf-8", "replace") if isinstance(xml_text, bytes) else xml_text
    root = ET.fromstring(text)
    out: list[dict[str, Any]] = []
    for directory in root.findall("Directory"):
        item: dict[str, Any] = dict(directory.attrib)
        item["locations"] = [
            loc.attrib.get("path", "") for loc in directory.findall("Location")
        ]
        out.append(item)
    return out


def _node_summary(element: ET.Element) -> dict[str, Any]:
    out: dict[str, Any] = {
        "tag": element.tag,
        "attrs": dict(element.attrib),
        "children": [_node_summary(child) for child in element],
    }
    return out


def _find_sections_by_title(sections: Iterable[dict[str, Any]], title: str) -> list[dict[str, Any]]:
    return [s for s in sections if s.get("title") == title]


def ensure_library(
    client: PlexClient,
    title: str,
    location: str,
) -> dict[str, Any]:
    matches = _find_sections_by_title(client.sections(), title)
    if len(matches) > 1:
        raise PlexSpikeError(f"multiple Plex sections named {title!r}")
    if matches:
        section = matches[0]
        if location not in (section.get("locations") or []):
            raise PlexSpikeError(
                f"section {title!r} exists but points at "
                f"{section.get('locations')}, not {location!r}"
            )
        return {"section": section, "created": False}
    key = client.create_photo_section(title, location)
    section = client.section(key) or {"key": key, "title": title, "locations": [location]}
    return {"section": section, "created": True}


def wait_for_scan(
    client: PlexClient,
    keys: Iterable[str],
    *,
    timeout: float = 120.0,
    interval: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """Wait until every section is idle and its item count stops moving."""
    keys = [str(k) for k in keys]
    deadline = monotonic() + timeout
    stable = {k: 0 for k in keys}
    last_counts: dict[str, int] = {k: -1 for k in keys}
    history: list[dict[str, Any]] = []
    while True:
        sections = {str(s.get("key")): s for s in client.sections()}
        snapshot = []
        done = True
        for key in keys:
            sec = sections.get(key, {})
            refreshing = str(sec.get("refreshing", "0"))
            try:
                all_xml = client.raw(f"/library/sections/{key}/all")
                count = int(ET.fromstring(all_xml).attrib.get("size", "0"))
            except (PlexSpikeError, ET.ParseError, ValueError):
                # A failed count read means "not settled", never zero items.
                count = -1
            snapshot.append(
                {
                    "key": key,
                    "refreshing": refreshing,
                    "count": count,
                    "scanned_at": sec.get("scannedAt"),
                }
            )
            if refreshing != "0" or count != last_counts[key]:
                done = False
                stable[key] = 0
            else:
                stable[key] += 1
                if stable[key] < 2:
                    done = False
            last_counts[key] = count
        history.append({"at": round(monotonic(), 3), "sections": snapshot})
        if done:
            return history
        if monotonic() >= deadline:
            raise PlexSpikeError(
                f"Plex scan did not settle within {timeout:.0f}s: {snapshot}"
            )
        sleep(interval)


def _collect_metadata_tree(
    client: PlexClient,
    rating_key: str,
    *,
    depth: int = 0,
    max_depth: int = 4,
) -> list[dict[str, Any]]:
    """Fetch /library/metadata/<key>/children and recurse into folders."""
    path = f"/library/metadata/{rating_key}/children"
    try:
        raw = client.raw(path)
    except PlexSpikeError:
        return []
    root = ET.fromstring(raw)
    nodes: list[dict[str, Any]] = []
    for child in root:
        node = _node_summary(child)
        node["source"] = path
        if depth + 1 < max_depth and child.tag in ("Directory", "PhotoAlbum"):
            key = child.attrib.get("ratingKey") or child.attrib.get("key")
            if key:
                node["children"] = _collect_metadata_tree(
                    client, str(key), depth=depth + 1, max_depth=max_depth
                )
        nodes.append(node)
    return nodes


def collect_evidence(
    client: PlexClient,
    *,
    spike_root: str = DEFAULT_SPIKE_ROOT,
) -> dict[str, Any]:
    sections = _find_sections_by_title(client.sections(), LIB_A_TITLE) + _find_sections_by_title(
        client.sections(), LIB_B_TITLE
    )
    if not sections:
        raise PlexSpikeError(
            f"no Plex test libraries found ({LIB_A_TITLE!r}, {LIB_B_TITLE!r})"
        )
    evidence: dict[str, Any] = {
        "spike_root": spike_root,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sections": [],
    }
    for section in sections:
        key = str(section["key"])
        title = str(section.get("title"))
        raw_all = client.raw(f"/library/sections/{key}/all")
        parsed_all = ET.fromstring(raw_all)
        nodes: list[dict[str, Any]] = []
        for child in parsed_all:
            node = _node_summary(child)
            node["source"] = f"/library/sections/{key}/all"
            rating_key = child.attrib.get("ratingKey")
            if rating_key and child.tag in ("Directory", "PhotoAlbum"):
                node["children"] = _collect_metadata_tree(client, str(rating_key))
            nodes.append(node)
        entry = {
            "title": title,
            "section": section,
            "endpoints": {
                "all": {
                    "path": f"/library/sections/{key}/all",
                    "status": 200,
                    "root_attrs": dict(parsed_all.attrib),
                    "raw_xml": raw_all,
                },
            },
            "tree": nodes,
        }
        # Optional folder view endpoint: record whether Plex exposes it.
        try:
            folder_xml = client.raw(f"/library/sections/{key}/folders")
            entry["endpoints"]["folders"] = {
                "path": f"/library/sections/{key}/folders",
                "status": 200,
                "raw_xml": folder_xml,
            }
        except PlexSpikeError as exc:
            entry["endpoints"]["folders"] = {
                "path": f"/library/sections/{key}/folders",
                "status": 404,
                "error": str(exc),
            }
        evidence["sections"].append(entry)
    evidence["summary"] = summarize_evidence(evidence)
    return evidence


def _walk_nodes(nodes: Iterable[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    for node in nodes:
        yield node
        yield from _walk_nodes(node.get("children") or [])


def _node_file(node: dict[str, Any]) -> str | None:
    for child in _walk_nodes(node.get("children") or []):
        if child.get("tag") == "Part":
            return child.get("attrs", {}).get("file")
    return None


def _photo_rows(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for node in _walk_nodes(tree):
        if node.get("tag") != "Photo":
            continue
        attrs = node.get("attrs", {})
        rows.append(
            {
                "title": attrs.get("title"),
                "year": attrs.get("year"),
                "originally_available_at": attrs.get("originallyAvailableAt"),
                "rating_key": attrs.get("ratingKey"),
                "file": _node_file(node),
            }
        )
    return rows


def _album_rows(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for node in tree:
        if node.get("tag") in ("Directory", "PhotoAlbum"):
            attrs = node.get("attrs", {})
            rows.append(
                {
                    "title": attrs.get("title"),
                    "rating_key": attrs.get("ratingKey"),
                    "type": attrs.get("type"),
                    "index": attrs.get("index"),
                    "year": attrs.get("year"),
                }
            )
    return rows


def summarize_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Pull the decisions out of the raw Plex evidence tree."""
    summary: dict[str, Any] = {"sections": {}}
    for entry in evidence.get("sections", []):
        title = entry.get("title", "")
        tree = entry.get("tree") or []
        photos = _photo_rows(tree)
        albums = _album_rows(tree)
        files = [p["file"] for p in photos if p.get("file")]
        raws = [f for f in files if f.lower().endswith((".raf", ".cr2", ".nef", ".arw", ".dng"))]
        duplicates: dict[str, int] = {}
        for f in files:
            duplicates[f] = duplicates.get(f, 0) + 1
        dup_files = {f: n for f, n in duplicates.items() if n > 1}
        summary["sections"][title] = {
            "section_key": str((entry.get("section") or {}).get("key")),
            "location": (entry.get("section") or {}).get("locations"),
            "photos": len(photos),
            "albums": albums,
            "raw_items": raws,
            "duplicate_files": dup_files,
            "photo_rows": photos,
        }
    return summary


def format_evidence_human(evidence: dict[str, Any]) -> str:
    summary = evidence.get("summary") or summarize_evidence(evidence)
    lines: list[str] = []
    if evidence.get("blocked"):
        lines.append(f"BLOCKED: {evidence['blocked'].get('reason')}")
        lines.append(f"  likely cause: {evidence['blocked'].get('likely_cause')}")
    for title, sec in (summary.get("sections") or {}).items():
        lines.append(f"{title} (key {sec.get('section_key')}):")
        lines.append(f"  location: {sec.get('location')}")
        lines.append(f"  albums/folders: {len(sec.get('albums') or [])}")
        for album in sec.get("albums") or []:
            lines.append(f"    - {album.get('title')!r} (type={album.get('type')})")
        lines.append(f"  photos indexed: {sec.get('photos')}")
        for row in sec.get("photo_rows") or []:
            file_part = row.get("file") or ""
            name = file_part.split("/")[-1] if file_part else "(no file)"
            lines.append(
                f"    - {row.get('title')!r} date={row.get('originally_available_at')!r} "
                f"year={row.get('year')!r} file={name}"
            )
        lines.append(f"  RAW items indexed: {len(sec.get('raw_items') or [])}")
        lines.append(f"  duplicate file paths: {len(sec.get('duplicate_files') or {})}")
    return "\n".join(lines)


def _remote_file_list(host: str, root: str) -> list[dict[str, Any]]:
    if not _ssh(host, f"test -d {shlex.quote(root)} && echo yes || true").strip():
        return []
    out = _ssh(
        host,
        f"find {shlex.quote(root)} -type f -printf '%P\\t%s\\n' 2>/dev/null | sort",
    )
    rows = []
    for line in out.decode("utf-8", "replace").splitlines():
        if "\t" not in line:
            continue
        rel, size = line.rsplit("\t", 1)
        rows.append({"relative_path": rel, "size_bytes": int(size)})
    return rows


def _remote_dir_list(host: str, root: str) -> list[str]:
    if not _ssh(host, f"test -d {shlex.quote(root)} && echo yes || true").strip():
        return []
    out = _ssh(
        host,
        f"find {shlex.quote(root)} -type d -printf '%P\\n' 2>/dev/null | sort",
    )
    return [line for line in out.decode("utf-8", "replace").splitlines() if line]


def observe(
    *,
    host: str,
    plex_url: str = DEFAULT_PLEX_URL,
    token: str | None = None,
    spike_root: str = DEFAULT_SPIKE_ROOT,
    create: bool = True,
    timeout: float = 120.0,
    interval: float = 3.0,
    out_path: str | Path | None = None,
    reuse: bool = False,
) -> dict[str, Any]:
    """Create/scan the two throwaway libraries and capture evidence."""
    root = validate_spike_root(spike_root)
    client = PlexClient(plex_url, token)
    created: list[dict[str, Any]] = []
    sections: list[dict[str, Any]] = []
    for title, label in ((LIB_A_TITLE, "A"), (LIB_B_TITLE, "B")):
        location = library_root_for(root, label)
        matches = _find_sections_by_title(client.sections(), title)
        if matches and not reuse and not create:
            sections.append(matches[0])
            continue
        if matches and not reuse:
            raise PlexSpikeError(
                f"Plex section {title!r} already exists; pass --reuse to scan it"
            )
        if not create:
            raise PlexSpikeError(f"Plex section {title!r} is missing")
        result = ensure_library(client, title, location)
        sections.append(result["section"])
        if result["created"]:
            created.append({"title": title, "key": str(result["section"].get("key")), "location": location})
    keys = [str(s.get("key")) for s in sections if s.get("key")]
    for key in keys:
        client.refresh_section(key)
    history = wait_for_scan(client, keys, timeout=timeout, interval=interval)
    evidence = collect_evidence(client, spike_root=root)
    evidence["scan_history"] = history
    evidence["created_sections"] = created
    evidence["host"] = host
    evidence["permission_probe"] = probe_plex_readability(host, root)
    total_photos = sum(
        int(sec.get("photos") or 0)
        for sec in (evidence.get("summary") or {}).get("sections", {}).values()
    )
    if total_photos == 0:
        evidence["blocked"] = {
            "reason": "Plex indexed 0 photos in both test libraries",
            "likely_cause": (
                "Plex service users lack read permission on the control folder "
                "or its parent share"
            ),
        }
    if out_path:
        dest = Path(out_path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(evidence, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return evidence


def cleanup(
    *,
    host: str,
    plex_url: str = DEFAULT_PLEX_URL,
    token: str | None = None,
    spike_root: str = DEFAULT_SPIKE_ROOT,
    report_path: str | Path | None = None,
) -> dict[str, Any]:
    """Delete both test libraries and the test tree; list everything removed."""
    root = validate_spike_root(spike_root)
    client = PlexClient(plex_url, token)
    removed_sections: list[dict[str, Any]] = []
    for title in LIB_TITLES:
        while True:
            matches = _find_sections_by_title(client.sections(), title)
            if not matches:
                break
            for section in matches:
                key = str(section.get("key"))
                client.delete_section(key)
                removed_sections.append(
                    {
                        "title": title,
                        "key": key,
                        "locations": section.get("locations"),
                    }
                )
                time.sleep(0.5)
    remaining_sections = [
        s
        for s in client.sections()
        if s.get("title") in LIB_TITLES
    ]

    dirs = _remote_dir_list(host, root)
    files = _remote_file_list(host, root)
    removed_tree = False
    if _ssh(host, f"test -e {shlex.quote(root)} && echo yes || true").strip():
        # Only our own guarded spike root can ever reach this rm.
        _ssh(host, f"rm -rf -- {shlex.quote(root)}")
        removed_tree = True
    still_there = bool(
        _ssh(host, f"test -e {shlex.quote(root)} && echo yes || true").strip()
    )
    if still_there:
        raise PlexSpikeError(f"spike root still exists after cleanup: {root}")
    if remaining_sections:
        raise PlexSpikeError(
            f"test Plex libraries still exist after cleanup: {remaining_sections}"
        )
    report = {
        "host": host,
        "spike_root": root,
        "removed_sections": removed_sections,
        "removed_tree": removed_tree,
        "removed_directories": dirs,
        "removed_files": files,
        "remaining_test_sections": remaining_sections,
        "root_exists_after": still_there,
    }
    if report_path:
        dest = Path(report_path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(report, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return report


def format_setup_human(manifest: dict[str, Any]) -> str:
    files = manifest.get("files") or []
    jpeg = sum(1 for f in files if f.get("kind") == "jpeg")
    raw = sum(1 for f in files if f.get("kind") == "raw")
    lines = [
        f"Built test trees on {manifest.get('host')}: {manifest.get('spike_root')}",
        f"  files: {len(files)} (jpeg={jpeg}, raw={raw})",
    ]
    for sample in manifest.get("samples") or []:
        exif = sample.get("jpeg_exif") or {}
        lines.append(
            f"  - {sample.get('key')} [{sample.get('variant')}] "
            f"folder={sample.get('folder')} "
            f"exif_date={exif.get('DateTimeOriginal', '(none)')}"
        )
    return "\n".join(lines)


def format_cleanup_human(report: dict[str, Any]) -> str:
    lines = [
        f"Removed Plex libraries: {len(report.get('removed_sections') or [])}",
    ]
    for sec in report.get("removed_sections") or []:
        lines.append(
            f"  - {sec.get('title')!r} key={sec.get('key')} locations={sec.get('locations')}"
        )
    lines.append(
        f"Removed NAS tree: {report.get('spike_root')} "
        f"(dirs={len(report.get('removed_directories') or [])}, "
        f"files={len(report.get('removed_files') or [])})"
    )
    for row in report.get("removed_files") or []:
        lines.append(f"  - {row.get('relative_path')} ({row.get('size_bytes')} bytes)")
    lines.append(f"Root exists after cleanup: {report.get('root_exists_after')}")
    return "\n".join(lines)
