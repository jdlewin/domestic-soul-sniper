"""NAS-side helper for ``photo sync`` (GSD-303). Stdlib only, old Python safe.

Shipped in the repo and piped to the NAS over SSH, the same way
``nas_scan.py`` is:

    ssh <host> python3 - <session-root>              # list files: {p, s, m}
    ssh <host> python3 - <session-root> --hash A B   # sha256: {p, sha256}

Runs nothing else, reads nothing outside the given root, and writes nothing.
A missing root prints nothing and exits 0 so a first push is not an error.
"""

import hashlib
import json
import os
import sys


def _walk(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            try:
                st = os.stat(full)
            except OSError:
                continue
            print(json.dumps({"p": rel, "s": st.st_size, "m": round(st.st_mtime, 3)}))


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash(root, rels):
    for rel in rels:
        full = os.path.join(root, rel)
        try:
            print(json.dumps({"p": rel, "sha256": _sha256(full)}))
        except OSError as exc:
            print(json.dumps({"p": rel, "error": str(exc)}))


def main(argv):
    if len(argv) < 2:
        sys.stderr.write("usage: nas_sync.py <root> [--hash REL ...]\n")
        return 2
    root = argv[1]
    if not os.path.isdir(root):
        return 0
    if argv[2:3] == ["--hash"]:
        _hash(root, argv[3:])
    else:
        _walk(root)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
