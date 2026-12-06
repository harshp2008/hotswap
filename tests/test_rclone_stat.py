"""B25 (phase 6): real Drive allows two objects with one name in a folder and `rclone lsjson --stat` silently returns one
of them. The adapter must raise DuplicateName instead (as the fake Drive always did). A stub `rclone` replays the
listings that were measured on the real Drive, so this runs offline."""
import json
import os
import tempfile

import pytest

from hotswap.errors import DuplicateName
from hotswap.rclone import RcloneRemote
from tests.conftest import sandbox_root

STUB = '''#!/usr/bin/env python3
import json, sys
a = sys.argv[1:]
target = a[1] if len(a) > 1 else ""
listings = json.load(open(__file__ + ".json"))
if a[0] == "lsjson" and target in listings:
    print(json.dumps(listings[target]))
    sys.exit(0)
sys.stderr.write("directory not found\\n")
sys.exit(3)
'''


def entry(name, md5, size=7, is_dir=False, id_="x"):
    return {"Path": name, "Name": name, "Size": size, "ModTime": "2026-12-06T19:17:13.766Z", "IsDir": is_dir,
            "Hashes": {} if is_dir else {"md5": md5}, "ID": id_}


@pytest.fixture
def remote():
    d = tempfile.mkdtemp(prefix="stub-", dir=sandbox_root())
    exe = os.path.join(d, "rclone")
    open(exe, "w").write(STUB)
    os.chmod(exe, 0o755)
    json.dump({
        "fake:Base/dir": [entry("dup.txt", "aaa", id_="1"), entry("dup.txt", "bbb", 12, id_="2"), entry("one.txt", "ccc"),
                          entry("sub", "", is_dir=True)],
        "fake:Base": [entry("top.txt", "ddd")],
    }, open(exe + ".json", "w"))
    return RcloneRemote("fake:Base", binary=exe)


def test_duplicate_names_raise(remote):
    with pytest.raises(DuplicateName):
        remote.stat("dir/dup.txt")


def test_single_object_directory_and_missing_cases(remote):
    assert remote.stat("dir/one.txt").md5 == "ccc"
    assert remote.stat("top.txt").md5 == "ddd"
    assert remote.stat("dir/sub") is None, "a folder is not an object"
    assert remote.stat("dir/absent.txt") is None
    assert remote.stat("nosuchdir/x.txt") is None, "a missing parent folder is simply 'not there'"
