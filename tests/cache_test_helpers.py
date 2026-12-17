"""
Shared helpers for the build caching tests (standard library only)
"""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD_CACHING = os.path.join(REPO, "build-caching")
SHA256 = re.compile(r"^[0-9a-f]{64}$")

# Records every call, then behaves like the real build-caching would:
# put succeeds, get succeeds only on a cache hit (exit 1 on a miss, 9 without cache)
# With CACHE_STORE, files are stored by entry name (whatever the other keys) and restored on a hit
STUB = """#!{python}
import json, os, shutil, sys
with open(os.environ["CACHE_LOG"], "a") as fd:
    fd.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd()}}) + "\\n")
path = sys.argv[2]
names = [a[5:] for a in sys.argv if a.startswith("name=")]
entry = os.path.join(os.environ["CACHE_STORE"], names[0]) if names and "CACHE_STORE" in os.environ else None
if sys.argv[1] == "put":
    code = int(os.environ.get("CACHE_PUT_EXIT", "0"))
    if code == 0 and entry and os.path.isfile(path):
        os.makedirs(entry, exist_ok=True)
        shutil.copy2(path, entry)
    sys.exit(code)
if os.environ.get("CACHE_HIT"):
    if entry and os.path.isdir(entry):
        if not os.path.isdir(path):
            os.mkdir(path)  # like rsync, only creates the last level
        for name in os.listdir(entry):
            shutil.copy2(os.path.join(entry, name), path)
    sys.exit(0)
sys.exit(int(os.environ.get("CACHE_MISS_EXIT", "1")))
"""


def write_stub(path):
    with open(path, "w") as fd:
        fd.write(STUB.format(python=sys.executable))
    os.chmod(path, 0o755)


def recipe_hash(makefile):
    """Expected recipe key: hash of the Makefile without the version to package"""
    with open(makefile, "rb") as fd:
        lines = [line for line in fd if not line.startswith(b"RUDDER_VERSION_TO_PACKAGE")]
    return hashlib.sha256(b"".join(lines)).hexdigest()


def set_version(makefile, version):
    """Write the version to package in the Makefile, as done before building packages"""
    with open(makefile) as fd:
        content = fd.read()
    content, count = re.subn(r"^RUDDER_VERSION_TO_PACKAGE =.*$", "RUDDER_VERSION_TO_PACKAGE = " + version,
                             content, flags=re.M)
    assert count == 1, "cannot set the version in %s" % makefile
    with open(makefile, "w") as fd:
        fd.write(content)


def missing_tools(*tools):
    return [t for t in tools if shutil.which(t) is None]


def make_env(**extra):
    """Environment for a nested make, not polluted by an outer one"""
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}
    env["LC_ALL"] = "C"
    env.update(extra)
    return env


def load_build_caching():
    """Load the Python program embedded in build-caching, without running its main"""
    with open(BUILD_CACHING) as fd:
        content = fd.read()
    match = re.search(r"<<'EOF'\n(.*)\nEOF\n", content, re.S)
    assert match, "cannot find the embedded Python program in build-caching"
    # vendored docopt.py
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    namespace = {"__name__": "build_caching"}
    exec(compile(match.group(1), BUILD_CACHING, "exec"), namespace)
    return namespace


class Call:
    """One recorded build-caching invocation"""

    def __init__(self, record):
        self.argv = record["argv"]
        self.cwd = record["cwd"]
        self.command = self.argv[0]
        self.path = self.argv[1]
        self.flags = [a for a in self.argv[2:] if a.startswith("--")]
        self.keys = dict(a.split("=", 1) for a in self.argv[2:] if "=" in a and not a.startswith("--"))

    def __repr__(self):
        return "Call(%s)" % " ".join(self.argv)


def read_calls(log):
    if not os.path.exists(log):
        return []
    with open(log) as fd:
        return [Call(json.loads(line)) for line in fd]


def check_cli(testcase, calls):
    """Every call must be accepted by the real build-caching command line (#9921, #25209, #25257)"""
    bc = load_build_caching()
    for call in calls:
        with testcase.subTest(call=call):
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    arguments = bc["docopt"].docopt(bc["__doc__"], argv=call.argv)
                    metadata = bc["parse_metadata"](arguments)
            except SystemExit as e:
                testcase.fail("rejected by build-caching (%s): %s" % (e, call))
            # every cache is specific to the builder OS and architecture (#18759, #18767)
            testcase.assertIn("--with-env", call.flags)
            testcase.assertNotIn("", metadata)
            for key, value in call.keys.items():
                testcase.assertRegex(key, r"^[a-z][a-z0-9_]*$")
                # unexpanded variables or stray quoting, like the "${CACHE_SHA}}" typo (#30367)
                testcase.assertNotRegex(value, r"[${}\"']", key)
