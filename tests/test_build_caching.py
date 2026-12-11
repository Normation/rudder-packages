"""
Unit tests for build-caching

build-caching is a shell wrapper around an embedded Python program: the Python part is
extracted and loaded as a module, with its paths redirected to a temporary cache, and the
shell wrapper is run with a controlled PATH.
Only the standard library and the vendored docopt.py are needed (rsync for get/put).
Issue numbers refer to past caching bugs each test guards against.
"""

import contextlib
import io
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_test_helpers import BUILD_CACHING, REPO, load_build_caching  # noqa: E402


class BuildCachingBase:
    """Fresh module and empty cache for each test"""

    def setUp(self):
        # build-caching logs to stderr
        quiet = contextlib.redirect_stderr(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.bc = load_build_caching()
        self.tmp = tempfile.mkdtemp(prefix="build-caching-")
        self.addCleanup(shutil.rmtree, self.tmp)
        cache = os.path.join(self.tmp, "cache")
        os.makedirs(cache)
        self.bc.update(
            CACHE_PATH=cache,
            DB_FILE=cache + "/index.json",
            LOCK_FILE=cache + "/index.json.lock",
            TMP_FILE=cache + "/index.json.tmp",
            DB=[],
        )
        self.bc["db_load"]()
        self.addCleanup(self.unlock)

    def unlock(self):
        lock = self.bc.get("_lock_fd")
        if lock is not None and not lock.closed:
            lock.close()

    def metadata(self, *argv):
        """Parse a command line like the real program does"""
        arguments = self.bc["docopt"].docopt(self.bc["__doc__"], argv=list(argv))
        return self.bc["parse_metadata"](arguments)

    def file(self, path, content):
        path = os.path.join(self.tmp, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fd:
            fd.write(content)
        return path

    def read(self, path):
        with open(os.path.join(self.tmp, path)) as fd:
            return fd.read()

    def reload(self):
        self.bc["DB"] = []
        self.bc["db_load"]()


class KeysTest(BuildCachingBase, unittest.TestCase):
    # --- command line ---

    def test_parse_key_values(self):
        meta = self.metadata("get", "dest/", "name=mod", "url=https://x/?a=b", "features=")
        self.assertEqual(meta, {"name": "mod", "url": "https://x/?a=b", "features": ""})

    def test_options_after_positional_arguments(self):
        # #9921: options come after the source/destination in the Makefiles
        for argv in (["get", "dest/", "--force-config", "name=mod"],
                     ["put", "src/", "--with-env", "--move", "name=mod"],
                     ["get", "dest/", "name=mod", "--with-env"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.metadata(*argv)["name"], "mod")

    def test_bad_key_value_is_rejected(self):
        # #25257: a bare value instead of key=value
        with self.assertRaises(SystemExit) as ctx:
            self.metadata("get", "dest/", "--with-env", "name=mod", "0123abc}")
        self.assertEqual(ctx.exception.code, 2)

    def test_with_env_identifies_the_builder(self):
        # #18759, #18767: caches must not be shared between architectures
        meta = self.metadata("get", "dest/", "--with-env", "name=mod")
        self.assertEqual(meta["name"], "mod")
        self.assertRegex(meta["env"], r"^[0-9a-f]{32}$")
        self.assertEqual(meta["arch"], platform.architecture()[0])
        self.assertEqual(meta["machine"], platform.machine())
        self.assertEqual(meta["platform"], platform.platform())

    # --- matching ---

    def test_match_requires_exactly_the_same_keys(self):
        # #28786: a query matching a subset of the stored keys returned the wrong entry
        match = self.bc["db_match"]
        stored = {"name": "mod", "source": "a", "path": "/x"}
        self.assertTrue(match(stored, {"name": "mod", "source": "a"}))
        self.assertFalse(match(stored, {"name": "mod", "source": "b"}))
        # a subset or superset of the keys never matches: adding a key to a cache key
        # invalidates every existing entry
        self.assertFalse(match(stored, {"name": "mod"}))
        self.assertFalse(match(stored, {"name": "mod", "source": "a", "recipe": "r"}))
        # the stored entry is not modified
        self.assertIn("path", stored)

    def test_other_architecture_does_not_match(self):
        # #18767
        match = self.bc["db_match"]
        stored = {"name": "mod", "machine": "x86_64", "path": "/x"}
        self.assertFalse(match(stored, {"name": "mod", "machine": "aarch64"}))

    def test_empty_value_is_a_distinct_key(self):
        # #30367: an empty source hash must not match a real one
        match = self.bc["db_match"]
        self.assertFalse(match({"source": "", "path": "/x"}, {"source": "abc"}))


@unittest.skipIf(shutil.which("rsync") is None, "rsync is not installed")
class StorageTest(BuildCachingBase, unittest.TestCase):
    def test_put_then_get(self):
        src = self.file("build/bin/module", "v1")
        self.bc["put"]({"name": "mod", "source": "a"}, src, False)
        dest = os.path.join(self.tmp, "restore") + "/"
        self.bc["get"]({"name": "mod", "source": "a"}, dest)
        self.assertEqual(self.read("restore/module"), "v1")

    def test_restore_single_file_keeps_other_files(self):
        # #27565, #27571, #28930: modules are stored one file per entry and restored into
        # the shared target directory (no trailing slash), next to the other binaries
        self.bc["put"]({"name": "a"}, self.file("build/module-a", "a"), False)
        self.bc["put"]({"name": "b"}, self.file("build/module-b", "b"), False)
        target = os.path.join(self.tmp, "target", "release")
        self.file("target/release/other", "other")
        self.bc["get"]({"name": "a"}, target)
        self.bc["get"]({"name": "b"}, target)
        self.assertEqual(sorted(os.listdir(target)), ["module-a", "module-b", "other"])
        self.assertEqual(self.read("target/release/module-a"), "a")

    def test_index_is_persisted(self):
        src = self.file("build/module", "v1")
        self.bc["put"]({"name": "mod", "source": "a"}, src, False)
        self.reload()
        self.assertEqual(len(self.bc["DB"]), 1)
        self.assertIsNotNone(self.bc["db_get_entry"]({"name": "mod", "source": "a"}))

    def test_get_miss_exits_1(self):
        self.bc["put"]({"name": "mod", "source": "a"}, self.file("build/module", "v1"), False)
        for query in ({"name": "mod", "source": "b"}, {"name": "mod"}, {"name": "other", "source": "a"}):
            with self.subTest(query=query), self.assertRaises(SystemExit) as ctx:
                self.bc["get"](query, os.path.join(self.tmp, "restore") + "/")
            self.assertEqual(ctx.exception.code, 1)

    def test_different_sources_are_different_entries(self):
        self.bc["put"]({"name": "mod", "source": "a"}, self.file("a/module", "from a"), False)
        self.bc["put"]({"name": "mod", "source": "b"}, self.file("b/module", "from b"), False)
        self.assertEqual(len(self.bc["DB"]), 2)
        for source in ("a", "b"):
            dest = os.path.join(self.tmp, "restore-" + source) + "/"
            self.bc["get"]({"name": "mod", "source": source}, dest)
            self.assertEqual(self.read("restore-%s/module" % source), "from " + source)

    def test_put_same_key_reuses_entry(self):
        # #15911: the same thing was cached twice
        key = {"name": "mod", "source": "a"}
        self.bc["put"](dict(key), self.file("build/module", "v1"), False)
        path = self.bc["DB"][0]["path"]
        # different size: rsync skips files with the same size and mtime
        self.bc["put"](dict(key), self.file("build/module", "v2 rebuilt"), False)
        self.reload()
        self.assertEqual(len(self.bc["DB"]), 1)
        self.assertEqual(self.bc["DB"][0]["path"], path)
        with open(os.path.join(path, "module")) as fd:
            self.assertEqual(fd.read(), "v2 rebuilt")

    def test_entry_holds_several_files(self):
        # how the augeas entry stores rudder-module-augeas and raugtool
        key = {"name": "augeas", "source": "a"}
        self.bc["put"](dict(key), self.file("build/rudder-module-augeas", "module"), False)
        self.bc["put"](dict(key), self.file("build/raugtool", "tool"), False)
        dest = os.path.join(self.tmp, "restore") + "/"
        self.bc["get"](key, dest)
        self.assertEqual(sorted(os.listdir(dest)), ["raugtool", "rudder-module-augeas"])

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_concurrent_puts_keep_every_entry(self):
        # #28929: parallel builds on the same builder overwrote each other's index updates
        self.unlock()
        src = self.file("build/module", "v1")
        children = []
        for i in range(16):
            pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    self.bc["DB"] = []
                    self.bc["db_load"]()
                    self.bc["put"]({"name": "mod", "source": str(i)}, src, False)
                    code = 0
                finally:
                    os._exit(code)
            children.append(pid)
        for pid in children:
            _, status = os.waitpid(pid, 0)
            self.assertEqual(status, 0)
        self.reload()
        self.assertEqual(sorted(int(e["source"]) for e in self.bc["DB"]), list(range(16)))


class WrapperTest(unittest.TestCase):
    """The shell wrapper must never break a build: without a usable cache, get exits 9
    (so the Makefile builds) and put exits 0 (so the build goes on)"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="build-caching-wrapper-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        os.symlink(shutil.which("grep"), os.path.join(self.bin, "grep"))
        # build-caching looks for docopt in .. and ../.. of the current directory
        self.cwd = os.path.join(self.tmp, "a", "b")
        os.makedirs(self.cwd)

    def fake_python(self, script):
        path = os.path.join(self.bin, "python")
        with open(path, "w") as fd:
            fd.write("#!/bin/sh\n" + script + "\n")
        os.chmod(path, 0o755)

    def isolated_python(self):
        # -I: no user site or PYTHONPATH, only what build-caching adds itself
        self.fake_python('exec "%s" -I "$@"' % sys.executable)

    def assert_cache_disabled(self, reason):
        env = {"PATH": self.bin, "HOME": self.tmp}
        for command, expected in (("get", 9), ("put", 0)):
            with self.subTest(command=command):
                proc = subprocess.run(["/bin/sh", BUILD_CACHING, command, "somewhere/", "name=mod"],
                                      cwd=self.cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      universal_newlines=True)
                self.assertEqual(proc.returncode, expected, proc.stdout)
                self.assertIn(reason, proc.stdout)

    def test_no_python(self):
        # #15886
        self.assert_cache_disabled("No python")

    def test_python_too_old(self):
        # #14676, #14681, #14682, #14686 (python 2.6 is supported since #14971)
        for version in ("Python 2.4.3", "Python 2.5.2"):
            with self.subTest(version=version):
                self.fake_python('echo "%s" >&2' % version)
                self.assert_cache_disabled("Python too old")

    def test_missing_docopt(self):
        check = subprocess.run([sys.executable, "-I", "-c", "import docopt"], cwd=self.cwd,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if check.returncode == 0:
            self.skipTest("docopt is installed system-wide")
        self.isolated_python()
        self.assert_cache_disabled("Missing dependency docopt")

    @unittest.skipIf(os.path.isdir("/srv/cache/build"), "this host has a build cache")
    def test_no_cache_directory(self):
        shutil.copy(os.path.join(REPO, "docopt.py"), os.path.join(self.tmp, "a"))
        self.isolated_python()
        self.assert_cache_disabled("without CACHE_PATH is disabled")


if __name__ == "__main__":
    unittest.main()
