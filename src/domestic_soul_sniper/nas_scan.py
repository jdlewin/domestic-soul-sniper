"""NAS-side metadata-only scanner, streamed over SSH as JSONL.

Shipped in the repo and piped to the NAS on stdin by
``photo catalog scan-remote`` (see ``remote_scan.py``).  Runs on the NAS
system python3 (3.8+, standard library only), walks one share root with
``os.scandir``, never opens file contents, never follows symlinks, and never
writes anything anywhere.

usage: python3 - ROOT [CHUNK ...]
       python3 - ROOT --list

With no CHUNK arguments, or with ``--list``, only the top-level chunk names
are reported.  Each stdout line is one JSON object:

    {"event": "chunks", "root": ROOT, "chunks": [...]}
    {"event": "chunk_start", "chunk": CHUNK}
    {"p": "<share-relative path>", "s": <bytes>, "m": <mtime float>}
    {"event": "chunk_done", "chunk": CHUNK, "files": N, "skipped": [...]}
    {"event": "chunk_error", "chunk": CHUNK, "error": "..."}

Exclusions match the catalog scanner: ``@eaDir*``/``#recycle`` directories,
``.DS_Store``/``Thumbs.db``, and ``*.@synoresource``/``*.@synoeastream``
Synology derivatives.
"""

import json
import os
import sys

EXCLUDED_DIR_NAMES = ("@eaDir", "#recycle")
EXCLUDED_FILE_NAMES = (".DS_Store", "Thumbs.db")
EXCLUDED_SUFFIX_TOKENS = ("@synoresource", "@synoeastream")

#: Chunk marker for files sitting directly in the scanned root.
ROOT_CHUNK = "."

_FLUSH_EVERY = 2000


def _dir_excluded(name):
    return name in EXCLUDED_DIR_NAMES or name.startswith("@eaDir")


def _file_excluded(name):
    if name in EXCLUDED_FILE_NAMES:
        return True
    lowered = name.lower()
    for token in EXCLUDED_SUFFIX_TOKENS:
        if lowered.endswith(token):
            return True
    return False


def normalize_chunk(chunk):
    """Normalise one chunk selector to a root-relative posix path.

    ``.`` (or an empty string) means files sitting directly in the root.
    Anything absolute or containing ``..`` is rejected.
    """
    text = chunk.replace("\\", "/").strip()
    if text.startswith("/"):
        raise ValueError(f"chunk path must be relative to the root: {chunk}")
    text = text.rstrip("/")
    if text in ("", "."):
        return ROOT_CHUNK
    parts = []
    for part in text.split("/"):
        if part == "":
            continue
        if part in (".", ".."):
            raise ValueError(f"chunk path must stay inside the root: {chunk}")
        parts.append(part)
    if not parts:
        return ROOT_CHUNK
    return "/".join(parts)


def _ordered_scandir(path):
    with os.scandir(path) as entries:
        return sorted(entries, key=lambda entry: entry.name)


def list_chunks(root):
    """Top-level subdirectories of ``root``, plus ``.`` for root-level files."""
    chunks = []
    has_root_files = False
    for entry in _ordered_scandir(root):
        if entry.is_symlink():
            continue
        if entry.is_dir(follow_symlinks=False):
            if _dir_excluded(entry.name):
                continue
            chunks.append(entry.name)
        elif not _file_excluded(entry.name):
            has_root_files = True
    if has_root_files:
        chunks.append(ROOT_CHUNK)
    return chunks


def _error_text(exc):
    return f"{type(exc).__name__}: {exc}"


def iter_chunk(root, chunk, skipped):
    """Yield ``(relative_path, size_bytes, mtime)`` for one chunk.

    Unreadable directories and files are appended to ``skipped`` and the walk
    continues; nothing is raised for a single permission-denied entry.
    """
    if chunk == ROOT_CHUNK:
        for entry in _ordered_scandir(root):
            if entry.is_symlink() or entry.is_dir(follow_symlinks=False):
                continue
            if _file_excluded(entry.name):
                continue
            try:
                stat = entry.stat(follow_symlinks=False)
            except OSError as exc:
                skipped.append({"path": entry.name, "error": _error_text(exc)})
                continue
            yield entry.name, stat.st_size, stat.st_mtime
        return

    base = os.path.join(root, chunk)
    if not os.path.isdir(base):
        raise OSError(f"not a directory: {chunk}")
    stack = [base]
    while stack:
        current = stack.pop()
        try:
            ordered = _ordered_scandir(current)
        except OSError as exc:
            skipped.append(
                {
                    "path": os.path.relpath(current, root).replace(os.sep, "/"),
                    "error": _error_text(exc),
                }
            )
            continue
        for entry in ordered:
            if entry.is_symlink():
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if _dir_excluded(entry.name):
                    continue
                stack.append(entry.path)
                continue
            if _file_excluded(entry.name):
                continue
            relative = os.path.relpath(entry.path, root).replace(os.sep, "/")
            try:
                stat = entry.stat(follow_symlinks=False)
            except OSError as exc:
                skipped.append({"path": relative, "error": _error_text(exc)})
                continue
            yield relative, stat.st_size, stat.st_mtime


def _emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def main(argv):
    if len(argv) < 2:
        sys.stderr.write("usage: nas_scan.py ROOT [CHUNK ...] | ROOT --list\n")
        return 2
    root = argv[1].rstrip("/") or "/"
    if not os.path.isdir(root):
        sys.stderr.write(f"not a directory: {root}\n")
        return 1

    chunks = []
    list_only = False
    requested = argv[2:]
    if not requested:
        list_only = True
    for value in requested:
        if value == "--list":
            list_only = True
            continue
        try:
            chunks.append(normalize_chunk(value))
        except ValueError as exc:
            sys.stderr.write(f"{exc}\n")
            return 2

    if list_only and not chunks:
        try:
            chunks = list_chunks(root)
        except OSError as exc:
            sys.stderr.write(f"cannot list {root}: {_error_text(exc)}\n")
            return 1
        _emit({"event": "chunks", "root": root, "chunks": chunks})
        sys.stdout.flush()
        return 0

    _emit({"event": "chunks", "root": root, "chunks": chunks})
    for chunk in chunks:
        _emit({"event": "chunk_start", "chunk": chunk})
        sys.stdout.flush()
        skipped = []
        count = 0
        try:
            for relative, size, mtime in iter_chunk(root, chunk, skipped):
                _emit({"p": relative, "s": int(size), "m": float(mtime)})
                count += 1
                if count % _FLUSH_EVERY == 0:
                    sys.stdout.flush()
        except OSError as exc:
            _emit({"event": "chunk_error", "chunk": chunk, "error": _error_text(exc)})
            sys.stdout.flush()
            return 1
        except Exception as exc:  # noqa: BLE001 - report, then stop the stream
            _emit({"event": "chunk_error", "chunk": chunk, "error": _error_text(exc)})
            sys.stdout.flush()
            return 1
        _emit(
            {
                "event": "chunk_done",
                "chunk": chunk,
                "files": count,
                "skipped": skipped,
            }
        )
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
