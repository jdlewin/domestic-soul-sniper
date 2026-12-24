"""GSD-337: sessionize library frames that live in the catalog on a NAS.

The library panel sends catalog source + folder; the server pulls those
originals read-only over the same SSH link as thumbnails into a local work
folder, checks each file against its catalog sha256, and then runs the normal
session merge on that folder.  Direct filesystem paths keep the old allowed
root check.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from domestic_soul_sniper import backup, import_card, sessionize, thumbs, web
from domestic_soul_sniper.catalog import init_catalog, set_cull_mark
from domestic_soul_sniper.config import UserConfig
from domestic_soul_sniper.scanner import scan_local
from domestic_soul_sniper.session import load_session
from domestic_soul_sniper.web import PAGE, SESSIONIZE_PAGE

SOURCE = "Family Photos"
NAS_ROOT = "/volume1/Family Photos"
REL_4614 = "2020/03/DSCF4614.RAF"
REL_4615 = "2020/03/DSCF4615.RAF"
REL_5000 = "2020/04/DSCF5000.RAF"
EXIF_TIMES = {
    "DSCF4614.RAF": "2020:03:14 09:00:00",
    "DSCF4615.RAF": "2020:03:14 09:05:00",
    "DSCF5000.RAF": "2020:04:02 12:00:00",
}


@pytest.fixture()
def fake_exiftool(monkeypatch):
    def _batch(paths, exiftool):
        out = {}
        for p in paths:
            stamp = EXIF_TIMES.get(Path(p).name)
            if stamp:
                out[str(p)] = {"DateTimeOriginal": stamp, "Model": "X-E3"}
        return out

    monkeypatch.setattr(import_card, "_exiftool_batch", _batch)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, bytes] | None = None,
) -> dict:
    local_root = tmp_path / "nas" / SOURCE
    payloads = {
        REL_4614: b"fake-raf-4614-" + b"a" * 2000,
        REL_4615: b"fake-raf-4615-" + b"b" * 2000,
        REL_5000: b"fake-raf-5000-" + b"c" * 2000,
    }
    payloads.update(extra or {})
    for rel, data in payloads.items():
        p = local_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    db = tmp_path / "catalog.db"
    init_catalog(db)
    scan_local(local_root, db, source=SOURCE)
    # Make the catalog point at a NAS path this machine does not mount, and
    # store the checksum the hash pass would have written.
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "UPDATE scan_runs SET root_path = ? WHERE source = ?",
            (NAS_ROOT, SOURCE),
        )
        for rel, data in payloads.items():
            conn.execute(
                "UPDATE files SET sha256 = ?, hashed_at = '2026-12-23T22:00:00Z' "
                "WHERE source = ? AND relative_path = ?",
                (_sha(data), SOURCE, rel),
            )
        conn.commit()
    finally:
        conn.close()
    cfg = UserConfig(
        catalog_path=str(db),
        archive_root=str(tmp_path / "archive"),
        nas_host="lewinarchives",
        tools={"exiftool": "fake-exiftool"},
        raw_backup_enabled=False,
    )
    work_root = tmp_path / "sessionize-work"
    monkeypatch.setattr(sessionize, "DEFAULT_SESSIONIZE_WORK", work_root)
    pulled: list[tuple[str, str, Path]] = []

    def _fake_fetch(host: str, remote_path: str, dest: Path, timeout: float = 45.0) -> None:
        pulled.append((host, remote_path, Path(dest)))
        rel = remote_path[len(NAS_ROOT) + 1 :]
        Path(dest).write_bytes((local_root / rel).read_bytes())

    monkeypatch.setattr(thumbs, "_remote_fetch", _fake_fetch)
    return {
        "local_root": local_root,
        "db": db,
        "cfg": cfg,
        "pulled": pulled,
        "payloads": payloads,
    }


def _serve(cfg: UserConfig):
    srv = web.make_server(cfg, 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}"


def _get(base: str, path: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(base + path, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _post(base: str, path: str, payload: dict) -> tuple[int, bytes]:
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _wait_job(base: str, job_key: str) -> dict:
    job: dict = {}
    deadline = time.time() + 10
    while time.time() < deadline:
        status, body = _get(
            base, "/api/job?" + urllib.parse.urlencode({"path": job_key})
        )
        assert status == 200
        job = json.loads(body)
        if job.get("state") in ("done", "error"):
            break
        time.sleep(0.05)
    return job


def test_catalog_load_pulls_originals_and_lists_ranges(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _fixture(tmp_path, monkeypatch)
    srv, base = _serve(fx["cfg"])
    try:
        qs = urllib.parse.urlencode({"source": SOURCE, "prefix": "2020/03"})
        status, body = _get(base, "/api/sessionize?" + qs)
        assert status == 200, body
        payload = json.loads(body)
        assert payload["count"] == 2
        assert [f["name"] for f in payload["frames"]] == [
            "DSCF4614.RAF",
            "DSCF4615.RAF",
        ]
        assert [r["name"] for r in payload["proposed"]] == ["alpha"]
        assert payload["catalog"]["source"] == SOURCE
        assert payload["catalog"]["prefix"] == "2020/03"
        assert payload["display_path"] == f"{NAS_ROOT}/2020/03"
        for frame in payload["frames"]:
            assert frame["catalog_source"] == SOURCE
            assert frame["catalog_relative_path"].startswith("2020/03/")
            expected = _sha(fx["payloads"][frame["catalog_relative_path"]])
            assert frame["catalog_sha256"] == expected
        # Pulled over the SSH seam, not from a local mount.
        assert [p[:2] for p in fx["pulled"]] == [
            ("lewinarchives", f"{NAS_ROOT}/{REL_4614}"),
            ("lewinarchives", f"{NAS_ROOT}/{REL_4615}"),
        ]
        work = sessionize.catalog_work_parent(SOURCE, "2020/03")
        assert (work / "DSCF4614.RAF").is_file()
        assert _sha((work / "DSCF4614.RAF").read_bytes()) == _sha(
            fx["payloads"][REL_4614]
        )

        # Second load verifies the cached copy and does not pull again.
        status, body = _get(base, "/api/sessionize?" + qs)
        assert status == 200
        assert len(fx["pulled"]) == 2
    finally:
        srv.shutdown()
        srv.server_close()


def test_referenced_catalog_session_records_nas_provenance_and_marks(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _fixture(tmp_path, monkeypatch)
    set_cull_mark(
        fx["db"], source=SOURCE, relative_path=REL_4614, state="keep"
    )
    srv, base = _serve(fx["cfg"])
    try:
        status, body = _post(
            base,
            "/api/sessionize",
            {
                "source": SOURCE,
                "prefix": "2020/03",
                "mode": "referenced",
                "ranges": [{"start": 0, "end": 1, "name": "Skateboard"}],
            },
        )
        assert status == 200, body
        job_key = json.loads(body)["job"]
        assert job_key == f"sessionize:catalog:{SOURCE}:2020/03"
        job = _wait_job(base, job_key)
        assert job["state"] == "done", job
        made = job["sessions"][0]
        assert made["source_mode"] == "referenced"
        assert made["count"] == 2
        session = load_session(made["path"])
        assert session.source_mode == "referenced"
        assert session.source == f"{NAS_ROOT}/2020/03"
        assert session.source_paths == {
            "DSCF4614": f"{NAS_ROOT}/{REL_4614}",
            "DSCF4615": f"{NAS_ROOT}/{REL_4615}",
        }
        assert set(session.catalog_provenance) == {REL_4614, REL_4615}
        assert session.catalog_provenance[REL_4614]["sha256"] == _sha(
            fx["payloads"][REL_4614]
        )
        assert session.catalog_provenance[REL_4614]["nas_path"] == (
            f"{NAS_ROOT}/{REL_4614}"
        )
        # GSD-321 marks seeded through the catalog key, not a local root.
        assert {p.name for p in session.selects_dir().iterdir()} == {"DSCF4614"}
        # Referenced mode copies nothing into the session raw folder.
        assert list(session.raw_dir().iterdir()) == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_copied_catalog_session_copies_and_runs_nas_backup(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _fixture(tmp_path, monkeypatch)
    fx["cfg"].raw_backup_enabled = True
    backed: list[str] = []

    def _fake_backup(session, *, cfg=None, **kwargs):
        backed.append(session.name)
        session.raw_backup = {"status": "verified", "verified": True, "files": 2}
        from domestic_soul_sniper.session import save_session

        save_session(session)
        return {"status": "verified", "verified": 2}

    monkeypatch.setattr(backup, "backup_raws", _fake_backup)
    srv, base = _serve(fx["cfg"])
    try:
        status, body = _post(
            base,
            "/api/sessionize",
            {
                "source": SOURCE,
                "prefix": "2020/03",
                "mode": "copied",
                "ranges": [{"start": 0, "end": 1, "name": "Copied Shoot"}],
            },
        )
        assert status == 200, body
        job = _wait_job(base, json.loads(body)["job"])
        assert job["state"] == "done", job
        session = load_session(job["sessions"][0]["path"])
        assert session.source_mode == "copied"
        assert backed == [session.name]
        assert session.raw_backup["status"] == "verified"
        raws = sorted(session.raw_dir().glob("*.RAF"))
        assert len(raws) == 2
        got = sorted(_sha(p.read_bytes()) for p in raws)
        want = sorted(
            [_sha(fx["payloads"][REL_4614]), _sha(fx["payloads"][REL_4615])]
        )
        assert got == want
        assert len(session.catalog_provenance) == 2
    finally:
        srv.shutdown()
        srv.server_close()


def test_catalog_sha_mismatch_is_refused(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _fixture(tmp_path, monkeypatch)
    conn = sqlite3.connect(fx["db"])
    conn.execute(
        "UPDATE files SET sha256 = ? WHERE source = ? AND relative_path = ?",
        ("0" * 64, SOURCE, REL_4614),
    )
    conn.commit()
    conn.close()
    srv, base = _serve(fx["cfg"])
    try:
        qs = urllib.parse.urlencode({"source": SOURCE, "prefix": "2020/03"})
        status, body = _get(base, "/api/sessionize?" + qs)
        assert status == 400
        assert "mismatch" in body.decode()
        work = sessionize.catalog_work_parent(SOURCE, "2020/03")
        assert not (work / "DSCF4614.RAF").exists()

        status, body = _post(
            base,
            "/api/sessionize",
            {
                "source": SOURCE,
                "prefix": "2020/03",
                "mode": "referenced",
                "ranges": [{"start": 0, "end": 1, "name": "Nope"}],
            },
        )
        assert status == 400
        assert not (fx["cfg"].archive_path()).exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_catalog_missing_sha_is_refused(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _fixture(tmp_path, monkeypatch)
    conn = sqlite3.connect(fx["db"])
    conn.execute(
        "UPDATE files SET sha256 = NULL WHERE source = ? AND relative_path = ?",
        (SOURCE, REL_4614),
    )
    conn.commit()
    conn.close()
    srv, base = _serve(fx["cfg"])
    try:
        qs = urllib.parse.urlencode({"source": SOURCE, "prefix": "2020/03"})
        status, body = _get(base, "/api/sessionize?" + qs)
        assert status == 400
        assert "no sha256" in body.decode()
    finally:
        srv.shutdown()
        srv.server_close()


def test_traversal_and_raw_paths_stay_rejected(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _fixture(tmp_path, monkeypatch)
    srv, base = _serve(fx["cfg"])
    try:
        # Direct local paths still go through _allowed_source.
        for raw in ("/etc", str(tmp_path)):
            qs = urllib.parse.urlencode({"path": raw})
            status, _ = _get(base, "/api/sessionize?" + qs)
            assert status == 400
            status, _ = _post(
                base,
                "/api/sessionize",
                {"path": raw, "mode": "referenced", "ranges": []},
            )
            assert status == 400

        # Catalog mode only accepts a clean folder prefix under a real source.
        for bad_prefix in ("../secret", "/etc", "2020/../2020", "2020//03"):
            qs = urllib.parse.urlencode({"source": SOURCE, "prefix": bad_prefix})
            status, body = _get(base, "/api/sessionize?" + qs)
            assert status == 400, (bad_prefix, status, body)
        qs = urllib.parse.urlencode({"source": "no such source", "prefix": "2020/03"})
        status, _ = _get(base, "/api/sessionize?" + qs)
        assert status == 400
    finally:
        srv.shutdown()
        srv.server_close()


_SHIM = r"""
function makeEl(id){
  return {id, textContent:'', innerHTML:'', value:'', checked:false, dataset:{},
    style:{}, children:[], classList:{_s:new Set(), add(...c){c.forEach(x=>this._s.add(x))}, remove(...c){c.forEach(x=>this._s.delete(x))},
      toggle(c,f){f?this._s.add(c):this._s.delete(c)}, contains(c){return this._s.has(c)}},
    appendChild(){}, addEventListener(){}, click(){}, focus(){}, remove(){},
    querySelectorAll(){return []}, querySelector(){return null},
    getAttribute(){return null}, setAttribute(){}, insertAdjacentHTML(){},
    scrollIntoView(){}, getBoundingClientRect(){return {top:0,left:0,width:0,height:0}},
    closest(){return null}};
}
const els={};
function getEl(id){ if(!els[id]) els[id]=makeEl(id); return els[id]; }
global.document={getElementById:getEl, createElement:(t)=>makeEl(t), querySelectorAll:()=>[],
  querySelector:()=>null, addEventListener(){}, body:makeEl('body'), documentElement:makeEl('html'), cookie:''};
global.window={addEventListener(){}, location:{search:'',href:'http://x/'},
  localStorage:{getItem(){return null},setItem(){}}, history:{replaceState(){}},
  setInterval:()=>0, clearInterval(){}, setTimeout:()=>0, clearTimeout:()=>0};
global.location=global.window.location; global.localStorage=global.window.localStorage;
global.history=global.window.history; global.navigator={userAgent:'node'};
global.fetch=()=>new Promise(()=>{});
global.requestAnimationFrame=()=>0;
const RealDate=Date, PIN_MS=new RealDate(2026,11,23,12,0,0).getTime();
class PinnedDate extends RealDate{
  constructor(...a){ if(a.length===0) super(PIN_MS); else super(...a); }
  static now(){ return PIN_MS; }
}
global.Date=PinnedDate;
const vm=require('vm'), fs=require('fs');
vm.runInThisContext(fs.readFileSync(process.argv[2],'utf8'),{filename:'page.js'});
const pick=(t)=>t&&({source:t.source,prefix:t.prefix,parent:t.parent,error:t.error});
const out={
  single: pick(commonLibraryParent([
    {source:'Family Photos',relative_path:'2020/03/DSCF4614.RAF'},
    {source:'Family Photos',relative_path:'2020/03/DSCF4615.RAF'}])),
  mixed: pick(commonLibraryParent([
    {source:'Family Photos',relative_path:'2021/09/a.jpg'},
    {source:'Family Photos',relative_path:'2021/10/b.jpg'}])),
  boundary: pick(commonLibraryParent([
    {source:'Family Photos',relative_path:'2021/09/a.jpg'},
    {source:'Family Photos',relative_path:'2021/09extra/b.jpg'}])),
  multi: pick(commonLibraryParent([
    {source:'A',relative_path:'2020/03/a.RAF'},
    {source:'B',relative_path:'2020/03/b.RAF'}])),
  root: pick(commonLibraryParent([
    {source:'Family Photos',relative_path:'a.RAF'}])),
};
process.stdout.write(JSON.stringify(out));
"""


def test_catalog_parent_resolution_in_library_panel(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    script = re.search(r"<script>(.*)</script>", PAGE, re.DOTALL).group(1)
    (tmp_path / "page.js").write_text(script)
    (tmp_path / "shim.js").write_text(_SHIM)
    result = subprocess.run(
        [node, str(tmp_path / "shim.js"), str(tmp_path / "page.js")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["single"] == {
        "source": SOURCE,
        "prefix": "2020/03",
        "parent": f"{SOURCE}/2020/03",
    }
    assert out["mixed"]["source"] == SOURCE
    assert out["mixed"]["prefix"] == "2021"
    assert out["boundary"]["prefix"] == "2021"
    assert out["root"]["prefix"] == ""
    assert "error" in out["multi"] and "multiple sources" in out["multi"]["error"]


def test_sessionize_page_scripts_are_valid_javascript(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    script = re.search(r"<script>(.*)</script>", SESSIONIZE_PAGE, re.DOTALL).group(1)
    path = tmp_path / "page.js"
    path.write_text(script)
    result = subprocess.run(
        [node, "--check", str(path)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "CATALOG" in script and "source=" in script and "prefix=" in script


def test_materialize_only_pulls_the_named_catalog_row(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview asks for one catalog row and pulls only that row (GSD-337)."""
    fx = _fixture(tmp_path, monkeypatch)
    got = sessionize.materialize_catalog_folder(
        fx["cfg"], SOURCE, "2020/03", only=["DSCF4614.RAF"]
    )
    assert list(got["rows"]) == ["DSCF4614.RAF"]
    assert [p[1] for p in fx["pulled"]] == [f"{NAS_ROOT}/{REL_4614}"]
    work = sessionize.catalog_work_parent(SOURCE, "2020/03")
    assert (work / "DSCF4614.RAF").is_file()
    assert not (work / "DSCF4615.RAF").exists()

    # The full catalog path works too, and the cached copy is reused.
    again = sessionize.materialize_catalog_folder(
        fx["cfg"], SOURCE, "2020/03", only=[REL_4614]
    )
    assert list(again["rows"]) == ["DSCF4614.RAF"]
    assert len(fx["pulled"]) == 1


def test_materialize_only_refuses_anything_that_is_not_a_catalog_row(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _fixture(tmp_path, monkeypatch)
    bad = [
        "DSCF9999.RAF",            # no such file
        "../../etc/passwd",        # traversal
        "/etc/passwd",             # raw absolute path
        "2020/04/DSCF5000.RAF",    # a row in another folder
    ]
    for want in bad:
        with pytest.raises(ValueError):
            sessionize.materialize_catalog_folder(
                fx["cfg"], SOURCE, "2020/03", only=[want]
            )
    with pytest.raises(ValueError):
        sessionize.materialize_catalog_folder(fx["cfg"], SOURCE, "2020/03", only=[""])
    assert fx["pulled"] == []


def test_catalog_keeps_raf_rows_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A catalog JPG next to the RAFs is not pulled or listed (GSD-337 review)."""
    jpg = "2020/03/DSCF4614.JPG"
    fx = _fixture(
        tmp_path, monkeypatch, extra={jpg: b"\xff\xd8fake-jpg-" + b"z" * 500}
    )
    got = sessionize.materialize_catalog_folder(fx["cfg"], SOURCE, "2020/03")
    assert sorted(got["rows"]) == ["DSCF4614.RAF", "DSCF4615.RAF"]
    assert [p[1] for p in fx["pulled"]] == [
        f"{NAS_ROOT}/{REL_4614}",
        f"{NAS_ROOT}/{REL_4615}",
    ]
    assert not (Path(got["path"]) / "DSCF4614.JPG").exists()


def test_catalog_thumb_route_pulls_one_row_and_rejects_unknown(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _fixture(tmp_path, monkeypatch)
    srv, base = _serve(fx["cfg"])
    try:
        qs = urllib.parse.urlencode(
            {"source": SOURCE, "prefix": "2020/03", "rel": "DSCF4614.RAF"}
        )
        _get(base, "/api/sessionize/thumb?" + qs)
        assert [p[1] for p in fx["pulled"]] == [f"{NAS_ROOT}/{REL_4614}"]
        work = sessionize.catalog_work_parent(SOURCE, "2020/03")
        assert (work / "DSCF4614.RAF").is_file()
        assert not (work / "DSCF4615.RAF").exists()

        for bad in ("nowhere.RAF", "../DSCF4614.RAF", "/etc/passwd"):
            qs = urllib.parse.urlencode(
                {"source": SOURCE, "prefix": "2020/03", "rel": bad}
            )
            status, _ = _get(base, "/api/sessionize/thumb?" + qs)
            assert status == 404, (bad, status)
        # Raw path mode still refuses folders outside the allowed roots.
        qs = urllib.parse.urlencode({"path": "/etc", "rel": "passwd"})
        status, _ = _get(base, "/api/sessionize/thumb?" + qs)
        assert status == 404
        assert len(fx["pulled"]) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_cold_pulls_in_one_process_do_not_share_a_holding_file(
    fake_exiftool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests in one process pull at once without clobbering (GSD-337)."""
    fx = _fixture(tmp_path, monkeypatch)
    barrier = threading.Barrier(2, timeout=10)
    errors: list[BaseException] = []

    def _slow_fetch(host: str, remote_path: str, dest: Path, timeout: float = 45.0) -> None:
        try:
            barrier.wait()          # both pulls are inside their write now
        except threading.BrokenBarrierError:
            pass
        rel = remote_path[len(NAS_ROOT) + 1 :]
        Path(dest).write_bytes((fx["local_root"] / rel).read_bytes())

    monkeypatch.setattr(thumbs, "_remote_fetch", _slow_fetch)

    def _run() -> None:
        try:
            sessionize.materialize_catalog_folder(
                fx["cfg"], SOURCE, "2020/03", only=["DSCF4614.RAF"]
            )
        except BaseException as exc:  # noqa: BLE001 - the test records it
            errors.append(exc)

    threads = [threading.Thread(target=_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert errors == []
    work = sessionize.catalog_work_parent(SOURCE, "2020/03")
    assert _sha((work / "DSCF4614.RAF").read_bytes()) == _sha(
        fx["payloads"][REL_4614]
    )
    assert sorted(p.name for p in work.iterdir()) == ["DSCF4614.RAF"]


_STANDALONE_SHIM = r"""
function makeEl(id){
  return {id, textContent:'', innerHTML:'', value:'', checked:false, dataset:{}, disabled:false,
    style:{}, children:[],
    classList:{_s:new Set(), add(...c){c.forEach(x=>this._s.add(x))}, remove(...c){c.forEach(x=>this._s.delete(x))},
      toggle(c,f){f?this._s.add(c):this._s.delete(c)}, contains(c){return this._s.has(c)}},
    querySelectorAll(){return []}, querySelector(){return null},
    addEventListener(){}, click(){}, focus(){}, remove(){},
    getAttribute(){return null}, setAttribute(){}, closest(){return null}};
}
const els={};
function getEl(id){ if(!els[id]) els[id]=makeEl(id); return els[id]; }
global.document={
  getElementById:getEl,
  createElement:(t)=>makeEl(t),
  querySelectorAll:()=>[],
  querySelector:()=>null,
  addEventListener(){},
  body:makeEl('body'), documentElement:makeEl('html'), cookie:''};
const FETCHED=[];
global.window={addEventListener(){}, location:{search:'',href:'http://x/'},
  localStorage:{getItem(){return null},setItem(){}}, history:{replaceState(){}},
  setInterval:()=>0, clearInterval(){}, setTimeout:()=>0, clearTimeout:()=>0};
global.location=global.window.location; global.localStorage=global.window.localStorage;
global.history=global.window.history;
const RESPONSES={
  path:{path:'/Users/lawrence/Pictures/sony-card', frames:[
    {relative_path:'DSCF0001.RAF', name:'DSCF0001.RAF', dt:'2020-03-14T09:00:00'}],
    proposed:[{start:0, name:'alpha'}]},
  source:{path:'/tmp/work/abc', display_path:'/volume1/Family Photos/2020/03',
    catalog:{source:'Family Photos', prefix:'2020/03'},
    frames:[{relative_path:'DSCF4614.RAF', name:'DSCF4614.RAF', dt:'2020-03-14T09:00:00',
      catalog_source:'Family Photos', catalog_relative_path:'2020/03/DSCF4614.RAF'}],
    proposed:[{start:0, name:'alpha'}]},
};
global.fetch=(url)=>{
  FETCHED.push(String(url));
  const body=String(url).includes('source=')?RESPONSES.source:RESPONSES.path;
  return Promise.resolve({ok:true, json:()=>Promise.resolve(body), text:()=>Promise.resolve('')});
};
global.navigator={userAgent:'node'};
const vm=require('vm'), fs=require('fs');
vm.runInThisContext(fs.readFileSync(process.argv[2],'utf8'),{filename:'page.js'});
(async () => {
  document.getElementById('parent').value='/Users/lawrence/Pictures/sony-card';
  await load();
  const localUrl=FETCHED[FETCHED.length-1];
  const localThumb=thumbUrl({relative_path:'DSCF0001.RAF'});
  const localNameCount=Object.keys(NAMES||{}).length;
  await load('Family Photos','2020/03');
  const catUrl=FETCHED[FETCHED.length-1];
  const catThumb=thumbUrl({relative_path:'DSCF4614.RAF'});
  const out={localUrl, localThumb, localNameCount, catUrl, catThumb,
    fetched:FETCHED.slice()};
  process.stdout.write(JSON.stringify(out));
})().catch(e=>{ process.stderr.write(String(e&&e.stack||e)); process.exit(1); });
"""


def test_standalone_sessionize_page_local_and_catalog_loads(tmp_path: Path) -> None:
    """The /sessionize page keeps local folders and adds catalog mode (GSD-337)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed on this box")
    script = re.search(r"<script>(.*)</script>", SESSIONIZE_PAGE, re.DOTALL).group(1)
    (tmp_path / "page.js").write_text(script)
    (tmp_path / "shim.js").write_text(_STANDALONE_SHIM)
    result = subprocess.run(
        [node, str(tmp_path / "shim.js"), str(tmp_path / "page.js")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    local = "/Users/lawrence/Pictures/sony-card"
    # Local folder regression: the old path query and path-based previews stay.
    assert out["localUrl"] == "/api/sessionize?path=" + urllib.parse.quote(local, safe="")
    assert out["localThumb"] == (
        "/api/sessionize/thumb?path=" + urllib.parse.quote(local, safe="")
        + "&rel=DSCF0001.RAF"
    )
    assert out["localNameCount"] == 1
    # Catalog mode: no raw folder path is sent; previews name a catalog row.
    assert out["catUrl"] == (
        "/api/sessionize?source=Family%20Photos&prefix=2020%2F03"
    )
    assert out["catThumb"] == (
        "/api/sessionize/thumb?source=Family%20Photos&prefix=2020%2F03"
        "&rel=DSCF4614.RAF"
    )
    assert "/volume1" not in out["catThumb"] and "/volume1" not in out["catUrl"]
