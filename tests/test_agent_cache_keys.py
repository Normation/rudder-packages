"""
Regression tests for the build cache keys of rudder-agent/SOURCES/Makefile.in

The real configure and Makefile.in run against:
- a stub build-caching that records its arguments and simulates hits or misses
- a minimal fake rudder-sources tree whose Makefile "builds" binaries by touching them

No network, cargo or cache directory is needed: only make, openssl and a POSIX shell.
Issue numbers refer to past caching bugs each test guards against.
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

AGENT_SOURCES = os.path.join(REPO, "rudder-agent", "SOURCES")
RUST_TARGET = "rudder-sources/rudder/target/release"
VERSION = "9.1.5"

# cache entry name -> binaries stored in it
RUST_ENTRIES = {
    "rudder-agent-system-updates": ["rudder-module-system-updates"],
    "rudder-agent-template": ["rudder-module-template"],
    "rudder-agent-inventory": ["rudder-module-inventory"],
    "rudder-agent-commands": ["rudder-module-commands"],
    "rudder-agent-scheduler": ["rudder-module-scheduler"],
    "rudder-agent-augeas": ["rudder-module-augeas", "raugtool"],
}
BINARIES = sorted(b for bins in RUST_ENTRIES.values() for b in bins)

FAKE_SOURCES = {
    "Cargo.toml": "[workspace]\n",
    "Cargo.lock": '[[package]]\nname = "rudder-module-commands"\nversion = "0.0.0-dev"\n',
    "rust-toolchain.toml": '[toolchain]\nchannel = "1.93.0"\n',
    "cargo.mk": "# cargo.mk\n",
    "Makefile": "cargo-release:\n"
                "\t@if [ \"$(BIN)\" = \"$$FAIL_BIN\" ]; then echo \"FAIL $(BIN)\"; exit 1; fi\n"
                "\t@echo BUILD $(BIN) FEATURES=$(FEATURES)\n"
                "\t@touch target/release/$(BIN)\n",
    "policies/module-types/commands/Cargo.toml": '[package]\nname = "rudder-module-commands"\nversion = "0.0.0-dev"\n',
    "policies/module-types/commands/src/main.rs": "fn main() {}\n",
    "policies/module-types/scheduler/src/main.rs": "fn main() {}\n",
}


class Run:
    def __init__(self, returncode, calls, output):
        self.returncode = returncode
        self.calls = calls
        self.output = output
        self.built = re.findall(r"^BUILD (\S+)", output, re.M)

    def rust(self, command="get"):
        """Rust cache calls by entry name"""
        result = {}
        for call in self.calls:
            if call.command == command and call.path.startswith(RUST_TARGET):
                result.setdefault(call.keys.get("name"), []).append(call)
        return result

    def rust_keys(self):
        """Cache key of each Rust entry (from its get)"""
        return {name: calls[0].keys for name, calls in self.rust().items()}

    def cache(self, name):
        """Keys of the get of a C/Perl cache: dependencies, cfengine or fusion"""
        for call in self.calls:
            if call.command != "get":
                continue
            if name == "cfengine" and call.keys.get("name") == "dependencies" and "cfengine" in call.keys:
                return call.keys
            if name == "dependencies" and call.keys.get("name") == name and "cfengine" not in call.keys:
                return call.keys
            if name == "fusion" and call.keys.get("name") == name:
                return call.keys
        raise AssertionError("no get for %s in %s" % (name, self.calls))


@unittest.skipIf(missing_tools("make", "openssl", "sh"), "missing tools")
class AgentCacheKeysTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cache-keys-")
        self.addCleanup(shutil.rmtree, self.tmp)
        # Makefile.in calls ../../build-caching
        self.sources = os.path.join(self.tmp, "a", "b", "SOURCES")
        os.makedirs(self.sources)
        for name in ("Makefile.in", "configure", "config.guess"):
            shutil.copy2(os.path.join(AGENT_SOURCES, name), self.sources)
        shutil.copytree(os.path.join(AGENT_SOURCES, "patches"), os.path.join(self.sources, "patches"))
        write_stub(os.path.join(self.tmp, "a", "build-caching"))
        self.write(os.path.join(self.tmp, "noop.mk"), "cache-keys-noop:\n\t@:\n")

        self.store = os.path.join(self.tmp, "store")
        self.rudder = os.path.join(self.sources, "rudder-sources", "rudder")
        os.makedirs(os.path.join(self.rudder, "target", "release"))
        for path, content in FAKE_SOURCES.items():
            self.write(os.path.join(self.rudder, path), content)
        self.configure()

    @staticmethod
    def write(path, content, mode="w"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode) as fd:
            fd.write(content)

    def configure(self, *args):
        subprocess.run(["sh", "./configure"] + list(args), cwd=self.sources, env=make_env(TMPDIR=self.tmp),
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def make(self, hit=False, version=VERSION, check=True, keys_only=False, **env):
        """Build the agent binaries (or only evaluate the parse time cache gets)"""
        log = os.path.join(self.tmp, "calls.log")
        if os.path.exists(log):
            os.remove(log)
        stamp = os.path.join(self.sources, "build-agent")
        if os.path.exists(stamp):
            os.remove(stamp)
        env = make_env(CACHE_LOG=log, CACHE_STORE=self.store, **env)
        if hit:
            env["CACHE_HIT"] = "1"
        if keys_only:
            target = ["-f", "Makefile", "-f", os.path.join(self.tmp, "noop.mk"), "cache-keys-noop"]
        else:
            # rudder-sources and build-augeas are provided by setUp, never rebuild them
            target = ["-o", "rudder-sources", "-o", "build-augeas", "build-agent"]
        proc = subprocess.run(["make"] + target + ["RUDDER_VERSION_TO_PACKAGE=" + version],
                              cwd=self.sources, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stdout)
        return Run(proc.returncode, read_calls(log), proc.stdout)

    def makefile_variables(self, suffix):
        with open(os.path.join(self.sources, "Makefile")) as fd:
            return dict(re.findall(r"^(\w+)" + suffix + r"\s*=\s*(\S+)\s*$", fd.read(), re.M))

    # --- Rust modules (#30367) ---

    def test_miss_builds_and_stores_every_module_with_a_full_key(self):
        run = self.make()
        gets, puts = run.rust("get"), run.rust("put")
        self.assertEqual(set(gets), set(RUST_ENTRIES))
        self.assertEqual(sorted(run.built), BINARIES)

        sources = set()
        for name, binaries in RUST_ENTRIES.items():
            key = gets[name][0].keys
            self.assertRegex(key.get("source", ""), SHA256, "%s: %s" % (name, key))
            self.assertRegex(key.get("recipe", ""), SHA256, "%s: %s" % (name, key))
            sources.add(key["source"])
            # each built binary is stored under the very key it was looked up with
            stored = sorted(os.path.basename(c.path) for c in puts[name])
            self.assertEqual(stored, sorted(binaries), name)
            for put in puts[name]:
                self.assertEqual(put.keys, key, name)
        # all modules are built from the same workspace
        self.assertEqual(len(sources), 1, sources)

    def test_keys_are_stable(self):
        self.assertEqual(self.make().rust_keys(), self.make().rust_keys())

    def test_hit_skips_build(self):
        self.make()
        run = self.make(hit=True)
        self.assertEqual(run.built, [])
        self.assertEqual(run.rust("put"), {})
        self.assertEqual(set(run.rust("get")), set(RUST_ENTRIES))

    def test_hit_on_a_fresh_source_tree_skips_build(self):
        # target/ does not exist until something is built
        self.make()
        shutil.rmtree(os.path.join(self.rudder, "target"))
        run = self.make(hit=True)
        self.assertEqual(run.built, [])
        self.assertEqual(sorted(os.listdir(os.path.join(self.rudder, "target", "release"))), BINARIES)

    def test_any_rust_input_change_invalidates_every_module(self):
        for path in ("policies/module-types/commands/src/main.rs",
                     "policies/module-types/scheduler/src/main.rs",
                     "policies/module-types/commands/Cargo.toml",
                     "Cargo.lock", "Cargo.toml", "rust-toolchain.toml", "cargo.mk", "Makefile"):
            with self.subTest(path=path):
                before = self.make().rust_keys()
                self.write(os.path.join(self.rudder, path), "# changed\n", mode="a")
                after = self.make().rust_keys()
                for name in RUST_ENTRIES:
                    self.assertNotEqual(before[name]["source"], after[name]["source"], name)

    def test_new_policies_file_invalidates_modules(self):
        before = self.make().rust_keys()
        self.write(os.path.join(self.rudder, "policies/rudder-module-type/src/lib.rs"), "\n")
        after = self.make().rust_keys()
        for name in RUST_ENTRIES:
            self.assertNotEqual(before[name]["source"], after[name]["source"], name)

    def test_rust_keys_do_not_depend_on_version_string(self):
        self.assertEqual(self.make(version="9.1.5").rust_keys(), self.make(version="9.2.0").rust_keys())

    def source_key(self, version, extra=""):
        """Source key when the sources are published with this version in Cargo.toml and Cargo.lock"""
        for path in ("Cargo.lock", "policies/module-types/commands/Cargo.toml"):
            content = FAKE_SOURCES[path].replace("0.0.0-dev", version)
            self.assertIn(version, content)
            self.write(os.path.join(self.rudder, path), content + extra)
        sources = set(key["source"] for key in self.make().rust_keys().values())
        self.assertEqual(len(sources), 1, sources)
        return sources.pop()

    def test_nightly_timestamp_in_sources_keeps_rust_keys(self):
        for nightly in ("9.2.0~git%s", "9.2.0-beta2-git%s"):
            with self.subTest(nightly=nightly):
                before = self.source_key(nightly % "202612110000")
                self.assertEqual(before, self.source_key(nightly % "202612120000"))
                # anything else in the manifests still counts
                self.assertNotEqual(before, self.source_key(nightly % "202612120000", "# changed\n"))

    def test_other_versions_in_sources_change_rust_keys(self):
        # binaries embed their version: releases, branches and nightlies must not share them
        versions = ("9.2.0", "9.2.1", "9.2.0~git202612110000", "9.2.1~git202612110000")
        self.assertEqual(len(set(self.source_key(v) for v in versions)), len(versions))

    def release(self, name):
        return os.path.join(self.rudder, "target", "release", name)

    def read_release(self, name):
        with open(self.release(name)) as fd:
            return fd.read()

    def test_incomplete_augeas_entry_is_rebuilt(self):
        # binaries from a previous build are still in target/release: they must not hide
        # what is missing from the entry
        binaries = RUST_ENTRIES["rudder-agent-augeas"]
        for missing in binaries:
            with self.subTest(missing=missing):
                self.make()
                os.remove(os.path.join(self.store, "rudder-agent-augeas", missing))
                for name in binaries:
                    self.assertTrue(os.path.isfile(self.release(name)))
                run = self.make(hit=True)
                self.assertEqual(sorted(run.built), sorted(binaries))
                # the rebuild completes the entry
                self.assertEqual(self.make(hit=True).built, [])

    def test_augeas_hit_replaces_both_binaries(self):
        binaries = RUST_ENTRIES["rudder-agent-augeas"]
        self.make()
        for name in binaries:
            self.write(os.path.join(self.store, "rudder-agent-augeas", name), "cached")
            self.write(self.release(name), "stale")
        run = self.make(hit=True)
        self.assertEqual(run.built, [])
        for name in binaries:
            self.assertEqual(self.read_release(name), "cached", name)

    # --- build-caching usage ---

    def test_every_call_is_valid_for_build_caching(self):
        # #9921 (argument order), #25209 (quoting), #25257 (bare value instead of key=value)
        check_cli(self, self.make().calls)

    def test_cache_paths(self):
        # #25210 (put from the wrong directory), #27565/#27571 (what is stored), #27569 (missing slash)
        run = self.make()
        for call in run.calls:
            self.assertEqual(os.path.realpath(call.cwd), os.path.realpath(self.sources), call)
        for name, calls in run.rust("get").items():
            self.assertEqual([c.path for c in calls], [RUST_TARGET], name)
        for name, calls in run.rust("put").items():
            for call in calls:
                self.assertEqual(os.path.dirname(call.path), RUST_TARGET, call)
                self.assertTrue(os.path.isfile(os.path.join(self.sources, call.path)), call)

    def test_failed_build_fails_and_is_not_cached(self):
        # #25211: a failing cargo build must stop the build and never be stored
        for binary in ("rudder-module-commands", "raugtool"):
            with self.subTest(binary=binary):
                run = self.make(check=False, FAIL_BIN=binary)
                self.assertNotEqual(run.returncode, 0, run.output)
                stored = [os.path.basename(c.path) for calls in run.rust("put").values() for c in calls]
                self.assertNotIn(binary, stored)

    def test_unavailable_cache_does_not_break_build(self):
        # #25206: builders without cache (get exits 9) or failing to store must still build
        for env in ({"CACHE_MISS_EXIT": "9"}, {"CACHE_PUT_EXIT": "3"}):
            with self.subTest(env=env):
                run = self.make(**env)
                self.assertEqual(sorted(run.built), BINARIES)

    # --- C dependencies, cfengine and fusion ---

    def test_every_downloaded_source_is_in_a_cache_key(self):
        # #18657: augeas was embedded but missing from the dependencies key
        checksums = self.makefile_variables("_SHA256")
        self.assertIn("augeas", checksums)
        values = set(v for call in self.make(keys_only=True).calls for v in call.keys.values())
        for name, checksum in checksums.items():
            self.assertIn(checksum, values, "%s checksum is not part of any cache key" % name)

    def test_patch_content_changes_keys(self):
        # #15881: the patches hash only covered file names
        caches = {"augeas": ["dependencies", "cfengine"], "cfengine": ["cfengine"], "fusioninventory": ["fusion"]}
        for directory, names in caches.items():
            with self.subTest(patches=directory):
                patch_dir = os.path.join(self.sources, "patches", directory)
                patch = os.path.join(patch_dir, sorted(os.listdir(patch_dir))[0])
                before = self.make(keys_only=True)
                self.write(patch, "\n", mode="a")
                after = self.make(keys_only=True)
                for name in names:
                    self.assertNotEqual(before.cache(name), after.cache(name), name)

    def test_augeas_patches_invalidate_augeas_caches(self):
        before = self.make()
        self.write(os.path.join(self.sources, "patches/augeas/99999-new.patch"), "patch\n")
        after = self.make()
        self.assertNotEqual(before.rust_keys()["rudder-agent-augeas"], after.rust_keys()["rudder-agent-augeas"])
        self.assertNotEqual(before.cache("dependencies"), after.cache("dependencies"))
        self.assertNotEqual(before.cache("cfengine"), after.cache("cfengine"))
        # modules that do not link augeas are unaffected
        self.assertEqual(before.rust_keys()["rudder-agent-commands"], after.rust_keys()["rudder-agent-commands"])

    def test_recipe_change_invalidates_all_caches(self):
        # #28934
        before = self.make()
        self.write(os.path.join(self.sources, "Makefile"), "# changed\n", mode="a")
        after = self.make()
        for name in RUST_ENTRIES:
            self.assertNotEqual(before.rust_keys()[name]["recipe"], after.rust_keys()[name]["recipe"], name)
        for name in ("dependencies", "cfengine", "fusion"):
            self.assertNotEqual(before.cache(name)["recipe"], after.cache(name)["recipe"], name)

    def test_recipe_is_the_makefile_hash_whatever_the_invocation(self):
        # the recipe hash must cover the Makefile only, not other makefiles read by make
        # (extra -f files, MAKEFILES from the environment)
        expected = recipe_hash(os.path.join(self.sources, "Makefile"))
        env_makefile = os.path.join(self.tmp, "env.mk")
        self.write(env_makefile, "# from MAKEFILES\n")
        runs = {
            "build": self.make(),
            "extra -f": self.make(keys_only=True),
            "MAKEFILES": self.make(MAKEFILES=env_makefile),
        }
        for invocation, run in runs.items():
            recipes = [c.keys["recipe"] for c in run.calls if "recipe" in c.keys]
            self.assertTrue(recipes, invocation)
            self.assertEqual(set(recipes), {expected}, invocation)

    def test_version_written_in_the_makefile_keeps_every_key(self):
        # packages are built with the version set in the file, with a timestamp for nightlies
        keys = []
        for version in ("9.1.5~git202612110000", "9.1.5~git202612120000"):
            set_version(os.path.join(self.sources, "Makefile"), version)
            run = self.make(version=version)
            keys.append([run.rust_keys()] + [run.cache(name) for name in ("dependencies", "cfengine", "fusion")])
        self.assertEqual(keys[0], keys[1])

    def test_configure_arguments_change_keys(self):
        # #23533: embedding different dependencies must not share a cache
        before = self.make()
        self.configure("--with-openssl", "--disable-apt3")
        after = self.make()
        for name in ("dependencies", "cfengine"):
            self.assertNotEqual(before.cache(name)["configure"], after.cache(name)["configure"], name)
        self.assertNotEqual(before.rust_keys(), after.rust_keys())
        self.assertEqual(before.rust_keys()["rudder-agent-system-updates"]["features"], "apt")
        self.assertEqual(after.rust_keys()["rudder-agent-system-updates"]["features"], "apt-compat")

    def test_cross_compilation_has_its_own_cache(self):
        # #24932
        self.assertEqual(self.make(keys_only=True).cache("dependencies").get("cross"), "no")
        self.configure("--win64")
        self.assertEqual(self.make(keys_only=True).cache("dependencies").get("cross"), "win64")

    def test_fusion_key_follows_cpan_mirror(self):
        base = self.make(keys_only=True, version="9.1.5").cache("fusion")
        self.assertRegex(base.get("modules", ""), SHA256)
        # same major version, same CPAN mirror
        self.assertEqual(base, self.make(keys_only=True, version="9.1.6").cache("fusion"))
        self.assertNotEqual(base["modules"], self.make(keys_only=True, version="9.2.0").cache("fusion")["modules"])


if __name__ == "__main__":
    unittest.main()
