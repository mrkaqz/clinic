"""Container entrypoint: make DATA_DIR writable, then drop root and exec the command.

Docker creates a missing bind-mount folder (e.g. ./data) owned by root, which the unprivileged
app user cannot write to. When started as root we create/chown DATA_DIR to PUID:PGID
(default 10001, the image's appuser) and then switch to that user. When the container is
already started as a non-root user (compose `user:`), we just exec the command.
"""
from __future__ import annotations

import os
import sys


def _chown_tree(path: str, uid: int, gid: int) -> None:
    for root, dirs, files in os.walk(path):
        for name in [root, *(os.path.join(root, d) for d in dirs), *(os.path.join(root, f) for f in files)]:
            try:
                st = os.lstat(name)
                if st.st_uid != uid or st.st_gid != gid:
                    os.lchown(name, uid, gid)
            except OSError as exc:  # pragma: no cover - best effort
                print(f"entrypoint: cannot chown {name}: {exc}", file=sys.stderr)


def main(argv: list[str]) -> None:
    if not argv:
        print("entrypoint: no command given", file=sys.stderr)
        sys.exit(2)
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0:
        uid = int(os.environ.get("PUID", "10001"))
        gid = int(os.environ.get("PGID", str(uid)))
        data_dir = os.environ.get("DATA_DIR", "/data")
        os.makedirs(data_dir, exist_ok=True)
        _chown_tree(data_dir, uid, gid)
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
        os.environ["HOME"] = "/home/appuser" if uid == 10001 else data_dir
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    main(sys.argv[1:])
