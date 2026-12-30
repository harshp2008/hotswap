"""A fingerprint of the places phase 5b could touch in the REAL home (never written by any test): the launcher folder,
~/.local/bin and the daemon's data folder. `python3 -m tests.harness.realhome` prints it; the suite compares it before
and after (conftest) and scripts/check_real_home_untouched.sh does the same around a run."""
import hashlib
import os
import pwd
import sys


def real_home() -> str:
    """The user's real home folder, whatever `HOME` says."""
    return pwd.getpwuid(os.getuid()).pw_dir            # not $HOME: tests redirect that to the sandbox


def places() -> list[str]:
    """The real folders that no test may change."""
    h = real_home()
    return [os.path.join(h, ".local", "share", "applications"), os.path.join(h, ".local", "bin"),
            os.path.join(h, ".local", "share", "hotswap"), os.path.join(h, ".local", "state", "hotswap"),
            os.path.join(h, ".config", "hotswap")]


def listing() -> str:
    """Every entry under them with mode, size and time."""
    lines = []
    for base in places():
        if not os.path.isdir(base):
            lines.append(f"{base}: absent")
            continue
        for dp, dn, fs in sorted(os.walk(base)):
            dn.sort()
            for n in sorted(fs + dn):
                p = os.path.join(dp, n)
                try:
                    st = os.lstat(p)
                    lines.append(f"{p} {st.st_mode:o} {st.st_size} {st.st_mtime_ns}")
                except OSError:
                    lines.append(f"{p} ?")
    return "\n".join(lines)


def fingerprint() -> str:
    """A hash of that listing."""
    return hashlib.sha256(listing().encode()).hexdigest()


if __name__ == "__main__":
    print(listing() if "--list" in sys.argv else fingerprint())
