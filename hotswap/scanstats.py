"""`hotswap scan-stats <path>`: the shape of a tree, to tell whether a plain mirror suits it.

Read-only: it lists and lstats, opens no file, follows no symlink below the given path and needs no daemon.
Sizes are binary, like everywhere in hotswap (D2): 1 KB = 1024 bytes.
"""
from __future__ import annotations

import os
import stat
import statistics

from .util import human

MIB = 1 << 20

BUCKETS = (("<4 KB", 4 << 10), ("<64 KB", 64 << 10), ("<1 MB", 1 << 20), ("<16 MB", 16 << 20), ("<256 MB", 256 << 20),
           ("larger", None))
PLAIN, PACKED = "plain mirror is fine", "many small files: consider packed mode"


def collect(path: str) -> dict:
    """Every regular file under `path` (or `path` itself if it is a file). Raises OSError if `path` cannot be read."""
    root = os.path.realpath(path)
    st = os.stat(root)
    sizes: list[int] = []
    symlinks = other = unreadable = 0
    longest = ""

    def seen(rel: str, st) -> None:
        nonlocal symlinks, other, longest
        if len(rel) > len(longest):
            longest = rel
        if stat.S_ISREG(st.st_mode):
            sizes.append(st.st_size)
        elif stat.S_ISLNK(st.st_mode):
            symlinks += 1
        else:
            other += 1

    if not stat.S_ISDIR(st.st_mode):
        seen(os.path.basename(root), st)
    else:
        os.scandir(root).close()                        # an unreadable top folder is an error, not an empty tree
        todo = [""]
        while todo:
            rel_dir = todo.pop()
            try:
                with os.scandir(os.path.join(root, rel_dir)) as it:
                    entries = list(it)
            except OSError:
                unreadable += 1
                continue
            for e in entries:
                rel = os.path.join(rel_dir, e.name)
                try:
                    est = e.stat(follow_symlinks=False)
                except OSError:
                    unreadable += 1
                    continue
                if stat.S_ISDIR(est.st_mode):
                    todo.append(rel)
                else:
                    seen(rel, est)

    histogram = {name: 0 for name, _ in BUCKETS}
    for n in sizes:
        histogram[next(name for name, top in BUCKETS if top is None or n < top)] += 1
    return {"path": root, "files": len(sizes), "total_bytes": sum(sizes), "histogram": histogram,
            "median_bytes": statistics.median(sizes) if sizes else 0, "empty_files": sizes.count(0),
            "symlinks": symlinks, "other_entries": other, "unreadable": unreadable,
            "longest_path": longest, "longest_path_chars": len(longest)}


def recommend(stats: dict, many_files: int, small_median_mb: float) -> str:
    """Packed mode is worth considering only for MORE than `many_files` files whose median is UNDER the limit."""
    return PACKED if stats["files"] > many_files and stats["median_bytes"] < small_median_mb * MIB else PLAIN


def _shown(name: str) -> str:
    """A name that is safe to print: control characters and invalid UTF-8 become escapes."""
    return name if name.isprintable() else repr(name)


def report(stats: dict) -> str:
    """The `scan-stats` numbers as text."""
    lines = [f"{_shown(stats['path'])}",
             f"files             {stats['files']}",
             f"total size        {human(stats['total_bytes'])}",
             f"median file size  {human(stats['median_bytes'])}",
             f"empty files       {stats['empty_files']}",
             f"symlinks          {stats['symlinks']} (not followed)",
             f"longest path      {stats['longest_path_chars']} characters: {_shown(stats['longest_path'])}",
             "size histogram"]
    lines += [f"  {name:<8} {n}" for name, n in stats["histogram"].items()]
    if stats["other_entries"]:
        lines.append(f"{stats['other_entries']} other entries (sockets, pipes, devices) are not counted")
    if stats["unreadable"]:
        lines.append(f"{stats['unreadable']} folder(s) or entries could not be read: the figures leave them out")
    lines.append(stats["recommendation"])
    return "\n".join(lines)
