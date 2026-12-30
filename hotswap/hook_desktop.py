"""Desktop entry text: render and parse `.desktop` files, and add or remove hotswap's own keys in one that
an installer wrote (B40)."""

from __future__ import annotations

import os

from .util import atomic_write

KEY = "X-Hotswap-Container"


# ---- desktop entry text --------------------------------------------------------------------------------------------------
def _exec_quote(path: str) -> str:
    """Desktop Entry spec: a quoted argument with " ` $ \\ escaped, and % doubled."""
    s = path.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    return f'"{s}"'


def _esc(s: str) -> str:
    """Desktop Entry spec, values of type string: backslash, newline, tab and carriage return are escaped, so a value
    can never end its line and start another key (B37). Applied to Exec AFTER the quoting rule, as the spec says."""
    return s.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")


def render_desktop(cid: str, name: str, spec: dict, container_path: str, *, lazy: bool = False, hotswap_bin: str = "hotswap") -> str:
    """The text of a desktop entry hotswap owns; `lazy` entries restore the container before starting."""
    exe = os.path.join(container_path, spec["exec"])
    cmd = _exec_quote(exe)
    if lazy:
        cmd = f"{_exec_quote(hotswap_bin)} run {_exec_quote(cid)} -- {cmd}"
    lines = ["[Desktop Entry]", "Type=Application", "Version=1.0", f"Name={_esc(name)}", f"Exec={_esc(cmd)}",
             f"Path={_esc(container_path)}", "Terminal=false"]
    if spec.get("icon"):
        lines.append("Icon=" + _esc(os.path.join(container_path, spec["icon"])))
    lines.append("Categories=" + (spec.get("categories") or "Game;"))
    lines += [f"{KEY}={cid}", f"X-Hotswap-Name={name}"]
    return "\n".join(lines) + "\n"


def parse_desktop(text: str) -> dict:
    """The [Desktop Entry] group as a dict (first value wins)."""
    out, ingroup = {}, False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            ingroup = line == "[Desktop Entry]"
            continue
        if ingroup and "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            out.setdefault(k.strip(), v.strip())
    return out


# ---- adopted launchers: the installer's file, edited only by adding and removing our keys (B40) ----------------------------
def _add_keys(data: bytes, keys: list[str]) -> bytes:
    """`keys` inserted after the [Desktop Entry] header, with its line ending; every other byte stays."""
    out = []
    for ln in data.splitlines(keepends=True):
        out.append(ln)
        if ln.strip() == b"[Desktop Entry]":
            eol = b"\r\n" if ln.endswith(b"\r\n") else b"\n"
            if not ln.endswith((b"\n", b"\r")):
                out[-1] = ln + eol
            out += [k.encode("utf-8") + eol for k in keys]
    return b"".join(out)


def _strip_keys(data: bytes) -> bytes:
    return b"".join(ln for ln in data.splitlines(keepends=True) if not ln.lstrip().startswith(b"X-Hotswap-"))


def _rewrite(path: str, data: bytes, mode: int) -> None:
    atomic_write(path, data, mode=mode)
    os.chmod(path, mode)                                  # the umask does not get to change an installer's permissions
