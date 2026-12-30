"""Filesystem side: walking a container, disposable folders, the registration preflight, nesting rules, and the
scan that compares a container with the database (NEW / DIRTY / USER_DELETED, mass-delete guard)."""
from __future__ import annotations

import fnmatch
import json
import os
import stat
import tomllib
import unicodedata
from dataclasses import dataclass, field

from .journal import MISSING_ON_DRIVE, Journal
from .util import Clock, gb, is_sparse, read_xattrs

ID_MARKER = ".hotswap-id"
KEEP_MARKER = ".hotswap-keep"
SKIP_MARKER = ".hotswap-skip"
LOCAL_CFG = ".hotswap.toml"
MAX_DEPTH = 100
GIT_LOCKS = ("index.lock", "HEAD.lock", "config.lock", "shallow.lock", "packed-refs.lock")
REQ_FILES = ("pyproject.toml", "uv.lock", "poetry.lock")


# ---- per-container settings ------------------------------------------------------------------------------------

@dataclass
class LocalCfg:
    """A container's own `.hotswap.toml` settings."""
    keep: bool = False
    skip: list = field(default_factory=list)
    disposable: list = field(default_factory=list)
    idle_days: float | None = None
    warnings: list = field(default_factory=list)


def read_local_cfg(root: str, global_idle_days: float = 30) -> LocalCfg:
    """Read them; problems become warnings."""
    lc = LocalCfg()
    p = os.path.join(root, LOCAL_CFG)
    try:
        with open(p, "rb") as fh:
            d = tomllib.loads(fh.read().decode("utf-8", "replace"))
    except FileNotFoundError:
        return lc
    except (OSError, tomllib.TOMLDecodeError) as e:
        lc.warnings.append(f"{LOCAL_CFG} ignored: {e}")
        return lc
    lc.keep = bool(d.get("keep", False))
    lc.skip = [x for x in d.get("skip", []) if isinstance(x, str)]
    lc.disposable = [x for x in d.get("disposable", []) if isinstance(x, str)]
    v = d.get("idle_days")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if v < global_idle_days:
            lc.warnings.append(f"idle_days = {v} in {LOCAL_CFG} is below the global {global_idle_days:g}; ignored")
        else:
            lc.idle_days = float(v)
    return lc


def _match_patterns(rel: str, is_dir: bool, patterns: list) -> bool:
    for pat in patterns:
        if pat.endswith("/"):
            if is_dir and (fnmatch.fnmatch(rel, pat[:-1]) or fnmatch.fnmatch(os.path.basename(rel), pat[:-1])):
                return True
        elif fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
            return True
    return False


def disposable_kind(name: str, siblings: set) -> tuple[bool, str]:
    """(is_disposable, warning). Default list from DESIGN.md 'Disposable folders'."""
    if name == "target":
        return ("Cargo.toml" in siblings), ""
    if name in ("node_modules", "__pycache__", ".gradle"):
        return True, ""
    if name in (".venv", "venv"):
        if any(s.startswith("requirements") and s.endswith(".txt") for s in siblings) or siblings & set(REQ_FILES):
            return True, ""
        return False, f"{name}/ has no requirements file next to it: it is synced like normal data"
    return False, ""


# ---- walking ---------------------------------------------------------------------------------------------------

@dataclass
class Entry:
    """One file or symlink found by a walk."""
    rel: str
    type: str                # file | symlink
    size: int
    mtime_ns: int
    inode: int
    mode: int
    nlink: int = 1
    target: str | None = None
    xattrs: str | None = None    # JSON {name: hex} of the kept namespaces (Stage 2), None when there are none
    sparse: bool = False


@dataclass
class Walk:
    """Everything a walk of a container found."""
    files: list = field(default_factory=list)
    dirs: list = field(default_factory=list)            # (rel, mode, mtime_ns, xattrs JSON or None)
    disposables: list = field(default_factory=list)     # (rel, bytes)
    problems: dict = field(default_factory=dict)        # kind -> [detail]
    warnings: list = field(default_factory=list)
    newest_mtime_ns: int = 0
    git_mtime_ns: int = 0
    git_locked: bool = False
    total_bytes: int = 0
    unseen: list = field(default_factory=list)          # rels whose content could not be read (B36): not "deleted"

    def problem(self, kind: str, detail: str) -> None:
        """Record something that stops files from being handled."""
        self.problems.setdefault(kind, []).append(detail)


def _dir_bytes(path: str) -> int:
    total = 0
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


RCLONE_QUOTE = "\u201b"          # rclone's own escape character in file names


def has_bad_name(name: str) -> bool:
    """Names rclone/Drive cannot store under the same name: invalid UTF-8 and control characters (measured on real
    Drive, phase 6: a newline or tab comes back as a picture character, so the upload can never be verified), and
    U+201B, rclone's escape character: a name holding it is silently skipped by a batch and refused by `copyto`
    (measured locally and on real Drive, review2, B35)."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return RCLONE_QUOTE in name or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in name)


def name_problem(name: str) -> str | None:
    """Why `name` is a bad name, in words, or None."""
    if not has_bad_name(name):
        return None
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return "invalid UTF-8"
    for ch, words in (("\n", "a newline"), ("\r", "a carriage return"), ("\t", "a tab"), (RCLONE_QUOTE, "the character U+201B")):
        if ch in name:
            return words
    return "a control character"


def _xattrs_of(w: "Walk", rel: str, path: str) -> str | None:
    """The kept extended attributes of one entry as JSON (None when there are none); a namespace that cannot be set
    back on restore is a problem ("xattr"), never silently dropped."""
    try:
        keep, bad = read_xattrs(path)
    except OSError as err:
        w.problem("unreadable", f"{rel}: extended attributes: {err.strerror}")
        return None
    for n in bad:
        w.problem("xattr", f"{rel} ({n})")
    return json.dumps(keep, sort_keys=True) if keep else None


def walk_container(root: str, lc: LocalCfg | None = None, *, count_problems: bool = True) -> Walk:
    """List a container's files, folders and disposables without following symlinks."""
    w = Walk()
    lc = lc or read_local_cfg(root)
    root_dev = os.lstat(root).st_dev
    w.warnings += lc.warnings
    stack = [("", 0)]
    while stack:
        rel_dir, depth = stack.pop()
        abs_dir = os.path.join(root, rel_dir) if rel_dir else root
        try:
            entries = sorted(os.scandir(abs_dir), key=lambda e: e.name)
        except OSError as e:
            w.problem("unreadable", f"{rel_dir or '.'}: {e.strerror}")
            w.unseen.append(rel_dir)
            continue
        names = {e.name for e in entries}
        lower: dict[str, str] = {}
        nfc: dict[str, str] = {}
        for e in entries:
            rel = os.path.join(rel_dir, e.name) if rel_dir else e.name
            if has_bad_name(e.name):
                w.problem("bad_name", repr(rel))
                continue
            # B35: two names that differ only by Unicode normal form are one name to rclone ("duplicate object found in
            # source - ignoring", exit 0): one of them never reaches Drive. Reported always, not only at registration;
            # both stay in the walk, so neither looks deleted to the scan.
            nk = unicodedata.normalize("NFC", e.name)
            if nk in nfc and nfc[nk] != e.name:
                w.problem("bad_name", f"{rel!r} and {nfc[nk]!r} differ only by Unicode normal form")
            nfc.setdefault(nk, e.name)
            if count_problems:
                lk = e.name.lower()
                if lk in lower and lower[lk] != e.name:
                    w.problem("case", f"{rel} / {lower[lk]}")
                lower[lk] = e.name
            if depth + 1 > MAX_DEPTH:
                w.problem("depth", rel)
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError as err:
                w.problem("unreadable", f"{rel}: {err.strerror}")
                w.unseen.append(rel)
                continue
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                if _match_patterns(rel, False, lc.skip):
                    continue
                try:
                    tgt = os.readlink(e.path)
                except OSError:
                    tgt = ""
                w.files.append(Entry(rel, "symlink", 0, st.st_mtime_ns, st.st_ino, mode, 1, tgt))
                continue
            if stat.S_ISDIR(st.st_mode):
                if st.st_dev != root_dev:
                    w.problem("mountpoint", rel)
                    continue
                if _match_patterns(rel, True, lc.skip):
                    continue
                is_disp, warn = disposable_kind(e.name, names)
                if warn:
                    w.warnings.append(warn)
                if is_disp or _match_patterns(rel, True, lc.disposable):
                    w.disposables.append((rel, _dir_bytes(e.path)))
                    continue
                if os.path.exists(os.path.join(e.path, ID_MARKER)):
                    w.problem("nested_marker", rel)
                dx = _xattrs_of(w, rel, e.path)
                w.dirs.append((rel, mode, st.st_mtime_ns, dx))
                if not os.access(e.path, os.R_OK | os.X_OK):
                    w.problem("unreadable", f"{rel}/ (mode {mode:o})")
                    w.unseen.append(rel)
                    continue
                stack.append((rel, depth + 1))
                continue
            if stat.S_ISREG(st.st_mode):
                if _match_patterns(rel, False, lc.skip):
                    continue
                if st.st_nlink > 1:                 # Stage 2: also a link made after registration (never offloaded)
                    w.problem("hardlink", f"{rel} ({st.st_nlink} links)")
                if count_problems and not os.access(e.path, os.R_OK):
                    w.problem("unreadable", f"{rel} (not readable by the daemon)")
                    continue
                w.files.append(Entry(rel, "file", st.st_size, st.st_mtime_ns, st.st_ino, mode, st.st_nlink,
                                     None, _xattrs_of(w, rel, e.path), is_sparse(st)))
                w.total_bytes += st.st_size
                w.newest_mtime_ns = max(w.newest_mtime_ns, st.st_mtime_ns)
                continue
            w.problem("special", f"{rel} ({'socket' if stat.S_ISSOCK(st.st_mode) else 'fifo' if stat.S_ISFIFO(st.st_mode) else 'device'})")
    # git activity and locks
    gdir = os.path.join(root, ".git")
    if os.path.isdir(gdir):
        for f in (".git/HEAD", ".git/index", ".git/logs/HEAD"):
            try:
                w.git_mtime_ns = max(w.git_mtime_ns, os.lstat(os.path.join(root, f)).st_mtime_ns)
            except OSError:
                pass
        w.git_locked = any(os.path.exists(os.path.join(gdir, n)) for n in GIT_LOCKS)
    elif os.path.isfile(gdir):
        try:
            first = open(gdir, "r", errors="replace").readline().strip()
            if first.startswith("gitdir:"):
                target = first.split(":", 1)[1].strip()
                tgt = os.path.realpath(os.path.join(root, target))
                if not (tgt == os.path.realpath(root) or tgt.startswith(os.path.realpath(root) + os.sep)):
                    w.warnings.append(f"git worktree: .git points outside this container ({target}); restoring one "
                                      "container can break another")
        except OSError:
            pass
    return w


# ---- nesting rules -----------------------------------------------------------------------------------------------

def _is_under(child: str, parent: str) -> bool:
    return child != parent and child.startswith(parent.rstrip(os.sep) + os.sep)


def nesting_errors(db, mount: str, path: str, kind: str, *, ignore_id: str | None = None) -> list:
    """kind: 'collection' | 'container'. Containers never nest; a collection root never sits inside a container
    or another collection."""
    errs = []
    path = os.path.realpath(path)
    mount = os.path.realpath(mount)
    if path == mount or not _is_under(path, mount):
        errs.append("path is not inside the area" if path != mount else "the area root itself cannot be registered")
        return errs
    cols = db.q("SELECT name, path FROM collections WHERE active=1")
    conts = db.q("SELECT id, name, path FROM containers WHERE managed=1")
    for c in conts:
        if ignore_id and c["id"] == ignore_id:
            continue
        cp = c["path"]
        if path == cp:
            errs.append(f"already a container ({c['name']})")
        elif _is_under(path, cp):
            errs.append(f"is inside the container '{c['name']}' (containers never nest)")
        elif _is_under(cp, path):
            errs.append(f"contains the container '{c['name']}' (containers never nest)")
    for col in cols:
        cp = col["path"]
        if kind == "collection":
            if path == cp:
                errs.append(f"already registered as collection '{col['name']}'")
            elif _is_under(path, cp):
                errs.append(f"is inside collection '{col['name']}' (a collection cannot sit inside another)")
            elif _is_under(cp, path):
                errs.append(f"contains collection '{col['name']}'")
        else:
            if path == cp:
                errs.append(f"is a collection root ('{col['name']}'), not a container")
            elif _is_under(cp, path):
                errs.append(f"contains collection '{col['name']}'")
            elif _is_under(path, cp) and os.path.dirname(path) != cp:
                errs.append(f"is nested below a direct child of collection '{col['name']}' (that child is the container)")
    if kind == "collection":
        if os.path.isfile(os.path.join(path, ID_MARKER)):
            errs.append("a .hotswap-id marker sits in this folder: it is a container, not a collection")
    # a marker inside an ancestor (unregistered container) also blocks
    cur = os.path.dirname(path)
    while _is_under(cur, mount):
        if os.path.exists(os.path.join(cur, ID_MARKER)):
            errs.append(f"is inside {cur}, which carries a .hotswap-id marker")
            break
        cur = os.path.dirname(cur)
    return errs


# ---- preflight -------------------------------------------------------------------------------------------------------

@dataclass
class Preflight:
    """Why a path can or cannot be registered."""
    path: str
    kind: str
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    size_bytes: int = 0
    file_count: int = 0
    symlinks: list = field(default_factory=list)
    details: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """No errors?"""
        return not self.errors

    def to_dict(self) -> dict:
        """The result as an API reply."""
        return {"path": self.path, "kind": self.kind, "ok": self.ok, "errors": self.errors, "warnings": self.warnings,
                "size_bytes": self.size_bytes, "file_count": self.file_count, "symlinks": len(self.symlinks),
                "details": self.details}


PROBLEM_TEXT = {
    "special": "device files, sockets or FIFOs cannot go to Drive",
    "mountpoint": "a mount point inside the container",
    "hardlink": "hardlinked files (Drive stores no hardlinks; v1 refuses them)",
    "xattr": "extended attributes that an unprivileged daemon cannot set back (only user.* and POSIX ACLs are kept)",
    "case": "file names that differ only by case",
    "bad_name": "file names that are not valid UTF-8, contain control characters or U+201B, or differ from another only by "
                "Unicode normal form (rclone/Drive cannot keep them as they are)",
    "depth": f"paths deeper than {MAX_DEPTH} levels (Drive limit)",
    "unreadable": "files or folders the daemon cannot read (root-owned?)",
    "nested_marker": "a nested .hotswap-id marker (another container inside this one)",
}


def preflight(path: str, kind: str, cfg, db, *, drive_dupes=None, mode: str = "dir") -> Preflight:
    """kind: 'container' | 'collection'. Every error refuses the registration."""
    pf = Preflight(os.path.abspath(path), kind)
    real = os.path.realpath(path)
    if not os.path.lexists(path):
        pf.errors.append("path does not exist")
        return pf
    if os.path.islink(path):
        pf.errors.append("path is a symlink")
        return pf
    if os.path.isfile(os.path.join(real, SKIP_MARKER)):
        pf.errors.append(".hotswap-skip is present: this folder is ignored completely")
    if os.path.basename(real).startswith("."):
        pf.errors.append("names starting with '.' are never containers")
    if has_bad_name(os.path.basename(real)):     # B37: the own name is part of every Drive path of this container
        pf.errors.append(f"{PROBLEM_TEXT['bad_name']}: the folder's own name {os.path.basename(real)!r}")
    pf.errors += nesting_errors(db, cfg.area.mount, real, kind)
    if kind == "collection":
        if not os.path.isdir(real):
            pf.errors.append("a collection must be a folder")
        return pf
    if os.path.isfile(real) and mode == "file":
        st = os.lstat(real)
        pf.size_bytes, pf.file_count = st.st_size, 1
        if st.st_nlink > 1:
            pf.errors.append("hardlinked file (v1 refuses hardlinks)")
    elif os.path.isdir(real):
        lc = read_local_cfg(real, cfg.eviction.idle_days)
        w = walk_container(real, lc)
        pf.size_bytes = w.total_bytes
        pf.file_count = len(w.files)
        pf.symlinks = [f.rel for f in w.files if f.type == "symlink"]
        for kindname, items in w.problems.items():
            pf.errors.append(f"{PROBLEM_TEXT.get(kindname, kindname)}: {', '.join(items[:5])}"
                             + (f" (+{len(items) - 5} more)" if len(items) > 5 else ""))
            pf.details[kindname] = items
        pf.warnings += w.warnings
        if pf.symlinks:
            pf.warnings.append(f"{len(pf.symlinks)} symlink(s) are recorded in the manifest and recreated on restore")
        if w.disposables:
            pf.details["disposables"] = [d[0] for d in w.disposables]
    else:
        pf.errors.append("a directory-mode container must be a folder" if mode == "dir" else "not a regular file")
        return pf
    e = cfg.eviction
    if pf.size_bytes > gb(e.max_container_gb):
        pf.errors.append(f"size {pf.size_bytes} bytes is above max_container_gb = {e.max_container_gb:g}")
    if pf.size_bytes > gb(cfg.area.size_gb - e.target_free_gb):
        pf.errors.append("can never fit: larger than the area minus target_free_gb")
    if drive_dupes:
        dup = drive_dupes()
        if dup:
            pf.errors.append(f"duplicate names already exist on Drive under this container: {', '.join(dup[:5])}")
    return pf


# ---- discovery of containers in a collection -------------------------------------------------------------------------

def discover_children(col_path: str, mode: str) -> tuple[list, list]:
    """(candidates, loose). dir mode: direct child folders; file mode: direct child files."""
    cands, loose = [], []
    try:
        entries = sorted(os.scandir(col_path), key=lambda e: e.name)
    except OSError:
        return cands, loose
    for e in entries:
        if e.name.startswith("."):
            continue
        try:
            is_dir = e.is_dir(follow_symlinks=False)
            is_reg = e.is_file(follow_symlinks=False)
        except OSError:
            continue
        if mode == "dir":
            if is_dir:
                if os.path.exists(os.path.join(e.path, SKIP_MARKER)):
                    continue
                cands.append(e.path)
            else:
                loose.append(e.path)
        else:
            if is_reg:
                cands.append(e.path)
            else:
                loose.append(e.path)
    return cands, loose


# ---- scan: container vs database --------------------------------------------------------------------------------------

@dataclass
class ScanResult:
    """What a scan changed in the database."""
    new: int = 0
    changed: int = 0
    vanished: int = 0
    reappeared: int = 0
    mass_delete: bool = False
    root_missing: bool = False
    problems: dict = field(default_factory=dict)
    skipped_locked: bool = False
    git_locked: bool = False

    @property
    def changes(self) -> int:
        """How many files changed in any way."""
        return self.new + self.changed + self.vanished + self.reappeared

    def to_dict(self) -> dict:
        """The result as an API reply."""
        return {k: getattr(self, k) for k in ("new", "changed", "vanished", "reappeared", "mass_delete",
                                              "root_missing", "problems", "skipped_locked", "git_locked")}


def _sig(e: Entry):
    return (e.size, e.mtime_ns, e.inode)


def identity_ok(c) -> bool | None:
    """B13: is the folder at c['path'] really this container? True / False, or None when nothing is there.

    Same (dev, inode) as recorded, or (when it can be read) a `.hotswap-id` holding this id. A locked (0000) folder
    with another inode is not opened to look. File-mode containers have no marker and get a new inode on restore,
    so for them only existence is checked."""
    try:
        st = os.lstat(c["path"])
    except FileNotFoundError:
        return None
    except OSError:
        return False
    if c["kind"] != "dir":
        return True
    if not stat.S_ISDIR(st.st_mode):
        return False
    if c["inode"] is None or (st.st_dev, st.st_ino) == (c["dev"], c["inode"]):
        return True
    if stat.S_IMODE(st.st_mode) == 0:
        return False
    try:
        with open(os.path.join(c["path"], ID_MARKER), "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip() == c["id"]
    except OSError:
        return False


def scan_container(db, jr: Journal, cfg, clock: Clock, c) -> ScanResult:
    """Compare one container with the database and record NEW / DIRTY / USER_DELETED. Never touches a locked one.

    Mass-delete guard (DESIGN.md 'Your own deletions'): more than max_user_delete_pct of the container or more
    than max_user_delete_files vanishing at once, or the whole root disappearing, sets ATTENTION and nothing is
    propagated."""
    res = ScanResult()
    cid, root, now = c["id"], c["path"], clock.now()
    is_file = c["kind"] == "file"
    if c["state"] in ("PARTIAL", "OFFLOADED", "RESTORING"):
        res.skipped_locked = True
        return res
    ident = identity_ok(c)
    if not ident:                            # missing, or another folder now sits at this path (B13)
        res.root_missing = True
        return res
    if not is_file and (os.lstat(root).st_dev, os.lstat(root).st_ino) != (c["dev"], c["inode"]):
        st0 = os.lstat(root)                 # same marker, new inode (copied back): follow the new inode
        db.update("containers", "id", cid, dev=st0.st_dev, inode=st0.st_ino)
    if os.path.isdir(root) and not is_file and stat.S_IMODE(os.lstat(root).st_mode) == 0:
        res.skipped_locked = True            # a LOCAL container at 0000: lock reconciliation deals with it
        return res
    lc = read_local_cfg(root, cfg.eviction.idle_days) if not is_file else LocalCfg()
    if is_file:
        st = os.lstat(root)
        w = Walk(files=[Entry(c["name"], "file", st.st_size, st.st_mtime_ns, st.st_ino, stat.S_IMODE(st.st_mode))],
                 total_bytes=st.st_size, newest_mtime_ns=st.st_mtime_ns)
    else:
        w = walk_container(root, lc, count_problems=False)
    res.problems = w.problems
    res.git_locked = w.git_locked
    live = {e.rel: e for e in w.files}
    rows = {r["rel"]: r for r in db.q("SELECT * FROM files WHERE container_id=?", (cid,))}
    # B36: what lies under a folder that could not be read is unknown, not deleted
    unseen = tuple(w.unseen)
    hidden = (lambda rel: any(u == "" or rel == u or rel.startswith(u + "/") for u in unseen)) if unseen else (lambda rel: False)
    gone = [r for rel, r in rows.items() if rel not in live and r["state"] in ("SYNCED", "DIRTY", "NEW") and not hidden(rel)]
    tracked = sum(1 for r in rows.values() if r["state"] in ("SYNCED", "DIRTY", "NEW", "USER_DELETED"))
    mass = bool(gone) and (len(gone) > cfg.sync.max_user_delete_files or
                           (tracked > 0 and len(gone) * 100.0 / tracked > cfg.sync.max_user_delete_pct))
    changed_manifest = False
    with db.tx():
        for rel, e in live.items():
            r = rows.get(rel)
            cols = dict(type=e.type, size=e.size, mtime_ns=e.mtime_ns, inode=e.inode, mode=e.mode, link_target=e.target,
                        xattrs=e.xattrs, sparse=int(e.sparse))
            if r is None:
                db.exec("INSERT INTO files(container_id,rel,state,type,size,mtime_ns,inode,mode,link_target,xattrs,sparse) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, rel, "NEW", e.type, e.size, e.mtime_ns, e.inode, e.mode, e.target, e.xattrs, int(e.sparse)))
                res.new += 1
                changed_manifest = True
                continue
            st = r["state"]
            same = (r["size"], r["mtime_ns"], r["inode"]) == _sig(e) and r["type"] == e.type and \
                (e.type != "symlink" or r["link_target"] == e.target) and r["mode"] == e.mode
            meta_same = (r["xattrs"], r["sparse"]) == (e.xattrs, int(e.sparse))
            if st == "SYNCED":
                if not same:
                    jr.set_file_state(r["id"], "DIRTY", **cols)
                    res.changed += 1
                    changed_manifest = True
                elif r["error"] == MISSING_ON_DRIVE and e.type == "file":
                    # D72: an offload of the locked container found its Drive copy missing. Open again: uploaded now
                    # (or recognised, if it is there after all). Not an edit: last_change_seen stays.
                    jr.set_file_state(r["id"], "DIRTY", **cols)
                    changed_manifest = True
                elif not meta_same:                 # only xattrs or sparseness: same bytes, a new manifest is enough
                    db.update("files", "id", r["id"], xattrs=e.xattrs, sparse=int(e.sparse))
                    changed_manifest = True
            elif st in ("NEW", "DIRTY"):
                if not same or not meta_same:
                    db.update("files", "id", r["id"], **cols)
                    res.changed += 1
                    changed_manifest = True
            elif st == "USER_DELETED":
                # it came back: identical -> SYNCED again, otherwise DIRTY
                prev_same = (r["size"], r["mtime_ns"], r["inode"]) == _sig(e)
                jr.set_file_state(r["id"], "SYNCED" if prev_same else "DIRTY", deleted_at=None, **cols)
                res.reappeared += 1
                changed_manifest = True
            elif st == "LOST":
                jr.set_file_state(r["id"], "DIRTY", **cols)          # a local copy exists again: re-upload it
                res.reappeared += 1
                changed_manifest = True
            # EVICTING / EVICTED / RESTORING: owned by transactions and recovery
        for r in gone:
            res.vanished += 1
            changed_manifest = True
            if r["state"] == "NEW":
                db.exec("DELETE FROM files WHERE id=?", (r["id"],))        # never uploaded, nothing to protect
            else:
                jr.set_file_state(r["id"], "USER_DELETED", deleted_at=now)
        if mass:
            res.mass_delete = True
            db.update("containers", "id", cid, attention="mass_delete")
        dirs_json = json.dumps(sorted(w.dirs))
        upd = dict(disp_bytes=sum(b for _r, b in w.disposables), disp_json=json.dumps(w.disposables),
                   scanned_at=now, local_cfg_json=json.dumps({"keep": lc.keep, "skip": lc.skip,
                                                             "disposable": lc.disposable, "idle_days": lc.idle_days}))
        if dirs_json != c["dirs_json"]:
            upd["dirs_json"] = dirs_json
            changed_manifest = True
        if not is_file:
            try:
                rm = os.lstat(root).st_mtime_ns
            except OSError:
                rm = None
            if rm is not None and rm != c["root_mtime_ns"]:
                upd["root_mtime_ns"] = rm
                changed_manifest = True
        if w.newest_mtime_ns:
            upd["last_edit"] = w.newest_mtime_ns / 1e9
        if w.git_mtime_ns:
            upd["last_git"] = w.git_mtime_ns / 1e9
        if lc.idle_days is not None:
            upd["idle_override_days"] = lc.idle_days
        elif c["idle_override_days"] is not None and not is_file:
            upd["idle_override_days"] = None
        if res.changes:
            upd["last_change_seen"] = now
        if changed_manifest:
            upd["generation"] = c["generation"] + 1
        db.update("containers", "id", cid, **upd)
        jr.recompute_container_state(cid)
    return res
