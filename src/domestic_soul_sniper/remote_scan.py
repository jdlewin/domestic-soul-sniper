"""Remote (SSH) metadata-only inventory into the catalog.

Thin transport, not a second pipeline: the repo ships ``nas_scan.py``, pipes it
to the NAS on stdin over SSH (``ssh <host> python3 - <remote-root>``) and reads
stat-only JSONL back into the same ``files`` / ``scan_chunks`` / ``scan_runs``
tables GSD-292's local scanner uses.

Rows are keyed by ``(source, relative_path)`` where ``relative_path`` is
relative to the scanned share root, so an explicit ``--chunk 2021/2021-07``
subfolder pass and a later top-level pass converge on the same rows with no
duplicates.  Chunks are tracked in ``scan_chunks`` keyed by ``(source,
chunk_path)``: completed chunks are skipped on the next run, failed or
interrupted ones are retried and their rows upserted.  Nothing is read beyond
``stat``, and nothing is written on the NAS.

Machine independent: works from any Mac/Linux with a repo checkout plus SSH to
the NAS (host alias from config ``nas_host``, default ``lewinarchives``).
"""

from __future__ import annotations

import json
import shlex
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .catalog import connect, default_catalog_path, init_catalog
from .config import UserConfig, load_config
from .nas_scan import normalize_chunk
from .scanner import (
    abort_chunk,
    begin_chunk,
    close_scan_run,
    complete_chunk,
    empty_counts,
    import_file_row,
    is_excluded,
    open_scan_run,
)

#: The NAS-side script, shipped in the repo and sent over stdin.
NAS_SCAN_PATH = Path(__file__).with_name("nas_scan.py")

#: Default commit cadence while streaming rows (rows, not chunks).
COMMIT_EVERY = 2000

_SSH_OPTIONS = (
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
)


class RemoteScanError(Exception):
    """The remote (SSH) scan could not be started or completed."""


def _nas_script() -> str:
    return NAS_SCAN_PATH.read_text(encoding="utf-8")


def _ssh_command(
    host: str, remote_root: str, chunks: list[str], *, python: str = "python3"
) -> list[str]:
    """Build the ssh argv that runs the NAS-side scanner on stdin.

    The remote command is quoted per argument so chunk names with spaces
    (``Dad Scans``) survive the remote shell.
    """
    if not host:
        raise RemoteScanError("no NAS host configured (config nas_host or --host)")
    remote_parts = [python, "-", remote_root, *chunks]
    remote_command = " ".join(shlex.quote(part) for part in remote_parts)
    return ["ssh", *_SSH_OPTIONS, host, remote_command]


def normalize_remote_root(remote_root: str) -> str:
    text = remote_root.strip()
    if not text.startswith("/"):
        raise RemoteScanError(f"remote root must be an absolute NAS path: {remote_root!r}")
    if "\x00" in text:
        raise RemoteScanError("remote root must not contain NUL bytes")
    return text.rstrip("/") or "/"


def default_source_name(remote_root: str) -> str:
    """Logical source name: the scanned folder's basename."""
    return Path(normalize_remote_root(remote_root)).name or "root"


def resolve_host(host: str | None = None) -> str:
    if host:
        return host
    cfg = load_config() or UserConfig()
    return cfg.nas_host


def resolve_python(python: str | None = None) -> str:
    if python:
        return python
    cfg = load_config() or UserConfig()
    return cfg.nas_python


def _run_list(host: str, remote_root: str, python: str) -> list[str]:
    """Ask the NAS side for the top-level chunks (one cheap SSH round trip)."""
    cmd = _ssh_command(host, remote_root, ["--list"], python=python)
    try:
        proc = subprocess.run(
            cmd,
            input=_nas_script(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemoteScanError(f"ssh list failed: {type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit {proc.returncode}"
        raise RemoteScanError(f"remote chunk list failed on {host}:{remote_root}: {reason}")
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError as exc:
            raise RemoteScanError(f"bad JSON from NAS scanner: {line[:200]!r}") from exc
        if payload.get("event") == "chunks":
            return [normalize_chunk(str(name)) for name in payload.get("chunks", [])]
    raise RemoteScanError("NAS scanner returned no chunk list")


def _remote_chunk_result(chunk: str, status: str, counts: dict[str, int], skipped: list) -> dict[str, Any]:
    return {
        "chunk_path": chunk,
        "status": status,
        "files_seen": counts["files_seen"],
        "images": counts["images"],
        "videos": counts["videos"],
        "stubs": counts["stubs"],
        "other_files": counts["other_files"],
        "total_bytes": counts["total_bytes"],
        "video_bytes": counts["video_bytes"],
        "stub_bytes": counts["stub_bytes"],
        "skipped": skipped,
    }


def scan_remote(
    remote_root: str,
    db_path: str | Path | None = None,
    *,
    source: str | None = None,
    host: str | None = None,
    python: str | None = None,
    chunks: list[str] | None = None,
    commit_every: int = COMMIT_EVERY,
) -> dict[str, Any]:
    """Scan ``remote_root`` on the NAS (metadata only) into the catalog.

    ``chunks`` narrows the pass to explicit root-relative paths (for example
    ``["2021/2021-07"]``); with no chunks the top-level folders are walked.
    Completed chunks are skipped on re-run, so a run interrupted by sleep or an
    SSH drop resumes where it stopped without duplicate rows.
    """
    root = normalize_remote_root(remote_root)
    host_name = resolve_host(host)
    python_bin = resolve_python(python)
    db_file = Path(db_path).expanduser() if db_path is not None else default_catalog_path()
    init_catalog(db_file)
    source_name = source or default_source_name(root)

    if chunks:
        try:
            candidates = [normalize_chunk(chunk) for chunk in chunks]
        except ValueError as exc:
            raise RemoteScanError(str(exc)) from exc
        deduped: list[str] = []
        for chunk in candidates:
            if chunk not in deduped:
                deduped.append(chunk)
        candidates = deduped
    else:
        candidates = _run_list(host_name, root, python_bin)

    conn: sqlite3.Connection = connect(db_file)
    proc: subprocess.Popen[str] | None = None
    stderr_file: Any = None
    try:
        completed = {
            row["chunk_path"]
            for row in conn.execute(
                "SELECT chunk_path FROM scan_chunks WHERE source = ? AND status = 'completed'",
                (source_name,),
            )
        }
        results: list[dict[str, Any]] = []
        pending: list[str] = []
        skipped_count = 0
        for chunk in candidates:
            if chunk in completed:
                skipped_count += 1
                results.append(_remote_chunk_result(chunk, "skipped", empty_counts(), []))
            else:
                pending.append(chunk)

        if not pending:
            return {
                "source": source_name,
                "root": root,
                "host": host_name,
                "db": str(db_file),
                "scan_run_id": None,
                "status": "up_to_date",
                "chunks": results,
                "chunks_completed": 0,
                "chunks_skipped": skipped_count,
                "totals": empty_counts(),
            }

        run_id = open_scan_run(conn, source_name, root)
        cmd = _ssh_command(host_name, root, pending, python=python_bin)
        stderr_file = tempfile.TemporaryFile(mode="w+", encoding="utf-8")  # noqa: SIM115
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise RemoteScanError(f"could not start ssh: {type(exc).__name__}: {exc}") from exc
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(_nas_script())
        proc.stdin.close()

        totals = empty_counts()
        completed_now = 0
        current_chunk: str | None = None
        counters = empty_counts()
        skipped_entries: list[dict[str, Any]] = []
        rows_since_commit = 0
        last_error: str | None = None

        def _stderr_tail() -> str:
            if stderr_file is None:
                return ""
            stderr_file.flush()
            stderr_file.seek(0)
            text = stderr_file.read().strip().splitlines()
            return " | ".join(text[-3:]) if text else ""

        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except ValueError as exc:
                    raise RemoteScanError(f"bad JSON from NAS scanner: {line[:200]!r}") from exc

                event = payload.get("event")
                if event is None:
                    relative = payload.get("p")
                    if current_chunk is None or not isinstance(relative, str):
                        raise RemoteScanError(f"file row outside a chunk: {line[:200]!r}")
                    if is_excluded(relative):
                        continue
                    import_file_row(
                        conn,
                        source=source_name,
                        relative_path=relative,
                        size_bytes=int(payload.get("s", 0)),
                        mtime=float(payload.get("m", 0.0)),
                        run_id=run_id,
                        counters=counters,
                    )
                    rows_since_commit += 1
                    if rows_since_commit >= commit_every:
                        conn.commit()
                        rows_since_commit = 0
                elif event == "chunk_start":
                    chunk = normalize_chunk(str(payload.get("chunk", "")))
                    current_chunk = chunk
                    counters = empty_counts()
                    begin_chunk(
                        conn,
                        source=source_name,
                        chunk=chunk,
                        root_path=root,
                        run_id=run_id,
                    )
                elif event == "chunk_done":
                    chunk = normalize_chunk(str(payload.get("chunk", "")))
                    if current_chunk != chunk:
                        raise RemoteScanError(
                            f"chunk_done for {chunk} while importing {current_chunk}"
                        )
                    complete_chunk(conn, source=source_name, chunk=chunk, counters=counters)
                    for key in totals:
                        totals[key] += counters[key]
                    chunk_skipped = list(payload.get("skipped") or [])
                    skipped_entries.extend(chunk_skipped)
                    results.append(
                        _remote_chunk_result(chunk, "completed", counters, chunk_skipped)
                    )
                    completed_now += 1
                    current_chunk = None
                    counters = empty_counts()
                elif event == "chunk_error":
                    raw_chunk = payload.get("chunk")
                    chunk = (
                        normalize_chunk(str(raw_chunk)) if raw_chunk else (current_chunk or "?")
                    )
                    last_error = f"chunk {chunk}: {payload.get('error', 'unknown error')}"
                    raise RemoteScanError(last_error)
                elif event == "chunks":
                    continue
                else:
                    raise RemoteScanError(f"unknown event from NAS scanner: {event!r}")
        except KeyboardInterrupt:
            if current_chunk is not None:
                abort_chunk(
                    conn,
                    source=source_name,
                    chunk=current_chunk,
                    run_id=run_id,
                    error="interrupted (paused); rerun to resume",
                )
            else:
                conn.execute(
                    "UPDATE scan_runs SET status = 'cancelled', finished_at = "
                    "strftime('%Y-%m-%dT%H:%M:%SZ','now'), error = 'interrupted before finish' "
                    "WHERE id = ?",
                    (run_id,),
                )
                conn.commit()
            raise
        except RemoteScanError:
            # Keep rows already streamed for this chunk (upserts make a retry
            # idempotent) and mark the chunk failed so the next run retries it.
            if current_chunk is not None:
                abort_chunk(
                    conn,
                    source=source_name,
                    chunk=current_chunk,
                    run_id=run_id,
                    error=last_error or "stream failed",
                )
            raise

        returncode = proc.wait()
        if returncode != 0:
            detail = _stderr_tail()
            message = f"NAS scanner exited {returncode}" + (f": {detail}" if detail else "")
            if current_chunk is not None:
                abort_chunk(
                    conn,
                    source=source_name,
                    chunk=current_chunk,
                    run_id=run_id,
                    error=message,
                )
            else:
                conn.execute(
                    "UPDATE scan_runs SET status = 'failed', finished_at = "
                    "strftime('%Y-%m-%dT%H:%M:%SZ','now'), error = ? WHERE id = ?",
                    (message, run_id),
                )
                conn.commit()
            raise RemoteScanError(message)
        if current_chunk is not None:
            abort_chunk(
                conn,
                source=source_name,
                chunk=current_chunk,
                run_id=run_id,
                error="stream ended before chunk finished",
            )
            raise RemoteScanError(
                f"stream ended before chunk {current_chunk} finished; rerun to resume"
            )

        close_scan_run(conn, run_id, totals)

        return {
            "source": source_name,
            "root": root,
            "host": host_name,
            "db": str(db_file),
            "scan_run_id": run_id,
            "status": "completed",
            "chunks": results,
            "chunks_completed": completed_now,
            "chunks_skipped": skipped_count,
            "totals": totals,
            "skipped_entries": skipped_entries,
        }
    finally:
        if proc is not None:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if stderr_file is not None:
            stderr_file.close()
        conn.close()


def format_scan_remote_human(result: dict[str, Any]) -> str:
    lines = [
        f"catalog:  {result['db']}",
        (
            f"remote:   {result['host']}:{result['root']} -> source {result['source']} "
            f"{result['status']} run={result['scan_run_id']} "
            f"(completed={result['chunks_completed']} skipped={result['chunks_skipped']})"
        ),
    ]
    for chunk in result["chunks"]:
        if chunk["status"] == "skipped":
            lines.append(f"  chunk {chunk['chunk_path']}: skipped (already complete)")
            continue
        skipped = len(chunk.get("skipped") or [])
        extra = f" unreadable={skipped}" if skipped else ""
        lines.append(
            f"  chunk {chunk['chunk_path']}: files={chunk['files_seen']} "
            f"images={chunk['images']} videos={chunk['videos']} "
            f"stubs={chunk['stubs']} other={chunk['other_files']} "
            f"bytes={chunk['total_bytes']}{extra}"
        )
    totals = result["totals"]
    lines.append(
        f"  total: files={totals['files_seen']} images={totals['images']} "
        f"videos={totals['videos']} stubs={totals['stubs']} "
        f"other={totals['other_files']} bytes={totals['total_bytes']}"
    )
    return "\n".join(lines)

