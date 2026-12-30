"""Switch one piece of a fix off in a throwaway copy of the package and run its tests there: they must fail.

usage:  python3 -m tests.harness.mutate <folder> <cases.json> [group]
Each case is {"group", "file", "old", "new", "tests"}. One copy per case goes into <folder>, which the caller makes and removes;
the working tree is only read. All cases run at the same time. Exit 0 when every mutation was caught.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def one(base: str, n: int, case: dict) -> tuple[bool, str]:
    """Apply one mutation to a copy of the repo and see whether its tests catch it."""
    dst = os.path.join(base, f"copy{n}")
    os.mkdir(dst)
    for d in ("hotswap", "tests", "packaging", "scripts"):
        shutil.copytree(os.path.join(ROOT, d), os.path.join(dst, d), ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(os.path.join(ROOT, "pyproject.toml"), dst)
    p = os.path.join(dst, case["file"])
    text = open(p).read()
    head = f"{n}. {case['file']}: {case['old'].strip()[:130]!r}\n   -> {case['new'].strip()[:130]!r}\n   "
    if text.count(case["old"]) != 1:
        return False, head + f"NOT APPLIED ({text.count(case['old'])} matches)"
    with open(p, "w") as fh:
        fh.write(text.replace(case["old"], case["new"]))
    r = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=no", *case["tests"]], cwd=dst,
                       env=dict(os.environ, PYTHONPATH=dst), capture_output=True, text=True)
    failed = re.findall(r"^(?:FAILED|ERROR) (\S+)", r.stdout, re.M)
    ran = len(re.findall(r"[.FEs]", "".join(re.findall(r"^([.FEs]+)\s+\[", r.stdout, re.M))))
    return bool(failed), head + f"{'CAUGHT' if failed else 'SURVIVED'}: {len(failed)} of {ran} tests fail (pytest exit " \
                                f"{r.returncode})" + "".join(f"\n     {f}" for f in failed[:3])


def main() -> int:
    """Run every mutation of a cases file, optionally one group."""
    base, cases, *group = sys.argv[1:]
    todo = [c for c in json.load(open(cases)) if not group or c["group"] == group[0]]
    with ThreadPoolExecutor(len(todo)) as pool:
        res = list(pool.map(lambda x: one(base, *x), enumerate(todo, 1)))
    for _ok, text in res:
        print(text)
    print(f"{sum(ok for ok, _t in res)} of {len(res)} mutations caught")
    return 0 if all(ok for ok, _t in res) else 1


if __name__ == "__main__":
    sys.exit(main())
