"""
Regression tests for the openldap build cache key of rudder-server/SOURCES/Makefile

The cache key is evaluated when make parses the Makefile: a no-op target is run against a
stub build-caching that records its arguments. Issue numbers refer to past caching bugs.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cache_test_helpers import (REPO, SHA256, check_cli, make_env, missing_tools, read_calls, recipe_hash,  # noqa: E402
                                set_version, write_stub)

SERVER_SOURCES = os.path.join(REPO, "rudder-server", "SOURCES")


@unittest.skipIf(missing_tools("make", "openssl", "bash", "sha256sum"), "missing tools")
class ServerCacheKeysTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="server-cache-keys-")
        self.addCleanup(shutil.rmtree, self.tmp)
        # the Makefile calls ../../build-caching
        self.sources = os.path.join(self.tmp, "a", "b", "SOURCES")
        os.makedirs(self.sources)
        shutil.copy2(os.path.join(SERVER_SOURCES, "Makefile"), self.sources)
        write_stub(os.path.join(self.tmp, "a", "build-caching"))
        self.noop = os.path.join(self.tmp, "noop.mk")
        with open(self.noop, "w") as fd:
            fd.write("cache-keys-noop:\n\t@:\n")

    def write(self, path, content, mode="w"):
        path = os.path.join(self.sources, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode) as fd:
            fd.write(content)

    def calls(self, version="9.1.5", **env):
        log = os.path.join(self.tmp, "calls.log")
        if os.path.exists(log):
            os.remove(log)
        proc = subprocess.run(
            ["make", "-f", "Makefile", "-f", self.noop, "cache-keys-noop", "RUDDER_VERSION_TO_PACKAGE=" + version],
            cwd=self.sources, env=make_env(CACHE_LOG=log, TMPDIR=self.tmp, **env),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        return read_calls(log)

    def key(self, version="9.1.5", **env):
        gets = [c for c in self.calls(version, **env) if c.command == "get" and c.keys.get("name") == "openldap"]
        self.assertEqual(len(gets), 1, gets)
        self.assertEqual(gets[0].path, "openldap-source/")
        return gets[0].keys

    def test_every_call_is_valid_for_build_caching(self):
        check_cli(self, self.calls())

    def test_key_content(self):
        with open(os.path.join(self.sources, "Makefile")) as fd:
            ldap = re.search(r"^OPENLDAP_SHA256\s*=\s*(\S+)", fd.read(), re.M).group(1)
        key = self.key()
        self.assertEqual(key["ldap"], ldap)
        self.assertRegex(key["recipe"], SHA256)
        self.assertRegex(key["patches"], SHA256)

    def test_nightly_and_release_are_separate(self):
        # #20315
        self.assertEqual(self.key("9.1.5")["release_type"], "release")
        self.assertEqual(self.key("9.2.0~alpha1~git202612110000")["release_type"], "nightly")

    def test_build_path_is_part_of_the_key(self):
        # #22850: openldap embeds its build path, builds of different versions must not share it
        self.assertEqual(os.path.realpath(self.key()["build_path"]), os.path.realpath(self.sources))

    def test_recipe_change_invalidates_cache(self):
        # #28934
        before = self.key()
        self.write("Makefile", "# changed\n", mode="a")
        self.assertNotEqual(before["recipe"], self.key()["recipe"])

    def test_version_written_in_the_makefile_keeps_the_key(self):
        # packages are built with the version set in the file, with a timestamp for nightlies
        keys = []
        for version in ("9.2.0~git202612110000", "9.2.0~git202612120000"):
            set_version(os.path.join(self.sources, "Makefile"), version)
            keys.append(self.key(version))
        self.assertEqual(keys[0], keys[1])

    def test_recipe_is_the_makefile_hash_whatever_the_invocation(self):
        # extra -f files (used by these tests) and MAKEFILES must not be part of the hash
        expected = recipe_hash(os.path.join(self.sources, "Makefile"))
        env_makefile = os.path.join(self.tmp, "env.mk")
        with open(env_makefile, "w") as fd:
            fd.write("# from MAKEFILES\n")
        self.assertEqual(self.key()["recipe"], expected)
        self.assertEqual(self.key(MAKEFILES=env_makefile)["recipe"], expected)

    def test_patches_change_key(self):
        # #15881: both new patches and patch content changes must change the key
        before = self.key()["patches"]
        self.write("patches/0001-test.patch", "patch\n")
        added = self.key()["patches"]
        self.assertNotEqual(before, added)
        self.write("patches/0001-test.patch", "changed\n", mode="a")
        self.assertNotEqual(added, self.key()["patches"])


if __name__ == "__main__":
    unittest.main()
