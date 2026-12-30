"""The hook form: what `form.json` may say, how it is checked, and the scripts generated from it."""

from __future__ import annotations

import hashlib
import re
import shlex

from .errors import Refused
from .safepath import UnsafePath, split_rel

EVENTS = ("onboard", "offboard")
SCRIPTS = {"onboard": "onboard.sh", "offboard": "offboard.sh"}
FORM = "form.json"
ON_OFFLOAD = ("remove", "park", "restore_on_launch")
MAX_ENTRIES = 20


def sha256_bytes(b: bytes) -> str:
    """SHA-256 of a script, the thing that is approved."""
    return hashlib.sha256(b).hexdigest()


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "entry"


def _rel_ok(rel: str, what: str) -> str:
    if not isinstance(rel, str) or not rel.strip():
        raise Refused(f"{what} is required", code="bad_request")
    try:
        split_rel(rel)
    except UnsafePath:
        raise Refused(f"{what} must be a path inside the container (no '..', not absolute): {rel!r}", code="bad_request")
    return rel


def _text_ok(s: str, what: str, limit: int = 100) -> str:
    if not isinstance(s, str) or not s.strip() or len(s) > limit or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in s):
        raise Refused(f"{what} must be 1 to {limit} printable characters", code="bad_request")
    return s


# ---- the form -> script generator ----------------------------------------------------------------------------------------
def validate_form(form) -> dict:
    """Check a `form.json` and return it in canonical form."""
    if not isinstance(form, dict):
        raise Refused("the form must be a JSON object", code="bad_request")
    unknown = set(form) - {"version", "desktop_entries", "bin_links"}
    if unknown:
        raise Refused(f"unknown form keys: {sorted(unknown)}", code="bad_request")
    out = {"version": 1, "desktop_entries": [], "bin_links": []}
    for e in form.get("desktop_entries", []) or []:
        if not isinstance(e, dict) or set(e) - {"name", "exec", "icon", "categories", "on_offload"}:
            raise Refused("a desktop entry has name, exec, icon, categories, on_offload", code="bad_request")
        on = e.get("on_offload", "remove")
        if on not in ON_OFFLOAD:
            raise Refused(f"on_offload must be one of {ON_OFFLOAD}", code="bad_request")
        d = {"name": _text_ok(e.get("name", ""), "entry name"), "exec": _rel_ok(e.get("exec", ""), "exec"), "on_offload": on}
        if e.get("icon"):
            d["icon"] = _rel_ok(e["icon"], "icon")
        if e.get("categories"):
            d["categories"] = _text_ok(e["categories"], "categories")
        out["desktop_entries"].append(d)
    for b in form.get("bin_links", []) or []:
        if not isinstance(b, dict) or set(b) - {"name", "target"}:
            raise Refused("a bin link has name and target", code="bad_request")
        name = _text_ok(b.get("name", ""), "link name")
        if "/" in name or name.startswith("."):
            raise Refused("a link name is a plain file name", code="bad_request")
        out["bin_links"].append({"name": name, "target": _rel_ok(b.get("target", ""), "target")})
    if len(out["desktop_entries"]) + len(out["bin_links"]) > MAX_ENTRIES:
        raise Refused(f"at most {MAX_ENTRIES} entries per container", code="bad_request")
    return out


def check_new_form(form: dict) -> None:
    """B43: refused when a form is SAVED. Not part of validate_form: a form.json saved before must stay readable."""
    for e in form["desktop_entries"] + form["bin_links"]:
        if e["name"].startswith("-"):
            raise Refused(f"the name {e['name']!r} starts with '-': the generated command would read it as an option",
                          code="bad_request")
    seen: dict[str, str] = {}
    for e in form["desktop_entries"]:
        s = _slug(e["name"])
        if s in seen:
            raise Refused(f"the entries {seen[s]!r} and {e['name']!r} would share one launcher file (…-{s}.desktop): "
                          "make the names differ in more than capitals, spaces, punctuation and non-ASCII letters",
                          code="bad_request")
        seen[s] = e["name"]
    names = [b["name"] for b in form["bin_links"]]
    for n in names:
        if names.count(n) > 1:
            raise Refused(f"there are two links named {n!r}", code="bad_request")


def generate_scripts(form: dict) -> dict:
    """form -> {'onboard': text, 'offboard': text}. Plain bash, no markers inside."""
    head = "#!/usr/bin/env bash\nset -euo pipefail\n"
    on, off = [], []
    for e in form.get("desktop_entries", []):
        a = ["hotswap hook desktop-entry ensure", "--name", shlex.quote(e["name"]), "--exec", shlex.quote(e["exec"])]
        if e.get("icon"):
            a += ["--icon", shlex.quote(e["icon"])]
        if e.get("categories"):
            a += ["--categories", shlex.quote(e["categories"])]
        a += ["--on-offload", e.get("on_offload", "remove")]
        on.append(" ".join(a))
        off.append(f"hotswap hook desktop-entry remove --name {shlex.quote(e['name'])}")
    for b in form.get("bin_links", []):
        on.append(f"hotswap hook bin-link ensure --name {shlex.quote(b['name'])} --target {shlex.quote(b['target'])}")
        off.append(f"hotswap hook bin-link remove --name {shlex.quote(b['name'])}")
    return {"onboard": head + "".join(x + "\n" for x in on), "offboard": head + "".join(x + "\n" for x in reversed(off))}
