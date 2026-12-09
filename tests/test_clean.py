"""Tests of the cleanup script .agents/just/rust/clean.py, on target folders that the tests write."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / '.agents/just/rust'))
import clean  # noqa: E402
import steps  # noqa: E402

NOW = 'rustc 1.95.0 (59807616e 2026-04-14)'
OLD = 'rustc 1.90.0 (1159e78c4 2025-09-14)'
DOCS = 'rustc 1.102.0-nightly (3ef0c22cd 2026-11-11)'
# Three weeks in hours: more than the days in which a compiler that built counts as in use.
WEEKS = 21 * 24
# The hash that cargo gives each compiler in the records of the tests.
IDS = {NOW: 11, OLD: 22, DOCS: 33}

STAND_IN_CARGO = """#!/bin/sh
if [ "$1" = metadata ]; then cat "$META"; exit "${META_CODE:-0}"; fi
printf '%s\\n' "$*" >> "$CARGO_LOG"
exit "${CARGO_CODE:-0}"
"""
STAND_IN_RUSTC = """#!/bin/sh
if [ "$1" = --print ]; then printf 'aarch64-apple-darwin\\nx86_64-unknown-linux-gnu\\n'; exit 0; fi
[ -n "$RUSTC_V" ] || exit 1
echo "$RUSTC_V"
"""
# rustup toolchain list prints the names of the files of the folder TOOLCHAINS. rustup run NAME rustc -V prints the
# line of the file NAME, and fails with no such file or an empty one.
STAND_IN_RUSTUP = """#!/bin/sh
if [ "$1" = toolchain ]; then
  for file in "$TOOLCHAINS"/*; do echo "$(basename "$file")-aarch64-apple-darwin (active)"; done
  exit "${RUSTUP_CODE:-0}"
fi
name=${2%-aarch64-apple-darwin}
[ -s "$TOOLCHAINS/$name" ] && cat "$TOOLCHAINS/$name"
"""


def rmeta(compiler, recent=False):
    """The start of a .rmeta file that COMPILER wrote, in the format of rustc 1.95, or with RECENT of rustc 1.100,
    which puts a hash before the name."""
    start = b'rust\0\0\0\x0c' + bytes(16) + bytes(range(200, 216)) if recent else b'rust\0\0\0\x0a' + bytes(8)
    return start + bytes([len(compiler)]) + compiler.encode() + b'\xc1\x02rest'


def record(compiler, uses=()):
    """The text of a record of a build of COMPILER that was made against each build of USES, a name and a
    fingerprint."""
    return json.dumps({'rustc': IDS[compiler], 'features': '[]',
                       'deps': [[7, name, False, int.from_bytes(bytes.fromhex(used), 'little')]
                                for name, used in uses]})


def session(compiler):
    """The start of a file of an incremental session that COMPILER wrote."""
    version = compiler.removeprefix('rustc ')
    return b'RSIC\0\0' + bytes([len(version)]) + version.encode() + b'w25+rest'


class Project(unittest.TestCase):
    """A scratch project in git with stand-ins for cargo, rustc and rustup, and helpers that write builds."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name)) / 'project'
        self.bin = self.root.parent / 'bin'
        self.toolchains = self.root.parent / 'toolchains'
        for folder in (self.root, self.bin, self.toolchains):
            folder.mkdir()
        for name, text in (('cargo', STAND_IN_CARGO), ('rustc', STAND_IN_RUSTC), ('rustup', STAND_IN_RUSTUP)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (self.toolchains / 'stable').write_text(NOW + '\n')
        (self.toolchains / 'nightly-2026-11-12').write_text(DOCS + '\n')
        self.target = self.root / 'target'
        self.debug = self.target / 'debug'
        self.debug.mkdir(parents=True)
        (self.target / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
        (self.debug / '.cargo-lock').write_text('')
        self.meta = {'workspace_root': str(self.root), 'target_directory': str(self.target),
                     'build_directory': str(self.target)}
        (self.root / 'Cargo.lock').write_text(
            'version = 4\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n\n[[package]]\nname = "regex"\n'
            'version = "1.13.1"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\n')
        (self.root / '.gitignore').write_text('/target/\n*.profraw\n.jnprofile-rust/\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith(('GIT_', 'CARGO', 'RUST'))}
        env.update(PATH=f'{self.bin}:{os.environ["PATH"]}', META=str(self.root.parent / 'meta.json'),
                   CARGO_HOME='/home/.cargo',
                   CARGO_LOG=str(self.root.parent / 'cargo.log'), RUSTC_V=NOW, TOOLCHAINS=str(self.toolchains))
        patched = mock.patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        subprocess.run(['git', 'init', '-q', '.'], check=True)
        subprocess.run(['git', 'add', '.gitignore', 'Cargo.lock'], check=True)

    def age(self, path, hours=3):
        """Set the change time of PATH, and of everything in it, to HOURS hours ago."""
        when = time.time() - hours * 3600
        for folder, names, files in os.walk(path):
            for name in names + files:
                os.utime(os.path.join(folder, name), (when, when), follow_symlinks=False)
        os.utime(path, (when, when))

    def old_unit(self, name, digest, compiler=NOW, crate=None, lib=True, hours=None, profile=None, uses=()):
        """Write a build in the old layout, and return its paths: the fingerprint folder and the files in deps.

        Its fingerprint is its hash, turned around, and USES names the builds that it was made against. It is three
        hours old, or three weeks for the compiler OLD, which no toolchain of the tests has.
        """
        hours = hours or (WEEKS if compiler == OLD else 3)
        profile = profile or self.debug
        fingerprint = profile / '.fingerprint' / f'{name}-{digest}'
        fingerprint.mkdir(parents=True)
        (fingerprint / f'lib-{name}.json').write_text(record(compiler, uses))
        (fingerprint / f'lib-{name}').write_text(digest[::-1])
        (fingerprint / 'invoked.timestamp').write_text('')
        (profile / 'deps').mkdir(exist_ok=True)
        source = f'/home/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/{crate}/src/lib.rs' if crate \
            else 'src/lib.rs'
        paths = [fingerprint]
        files = {f'{name}-{digest}.d': f'{profile}/deps/lib{name}-{digest}.rmeta: {source}\n\n{source}:\n'.encode(),
                 f'{name}-{digest}.x.rcgu.o': b'object'}
        if lib:
            files[f'lib{name}-{digest}.rmeta'] = rmeta(compiler)
            files[f'lib{name}-{digest}.rlib'] = b'archive'
        else:
            files[f'{name}-{digest}'] = b'binary'
        for file, data in files.items():
            (profile / 'deps' / file).write_bytes(data)
            paths.append(profile / 'deps' / file)
        for path in paths:
            self.age(path, hours) if path.is_dir() else os.utime(path, (time.time() - hours * 3600,) * 2)
        return paths

    def new_unit(self, name, digest, compiler=NOW, crate=None, lib=True, hours=None, uses=()):
        """Write a build in the layout of cargo 1.100, and return its folder. Its age is that of old_unit."""
        hours = hours or (WEEKS if compiler == OLD else 3)
        folder = self.debug / 'build' / name / digest
        (folder / 'fingerprint').mkdir(parents=True)
        (folder / 'out').mkdir()
        (folder / 'fingerprint' / f'lib-{name}.json').write_text(record(compiler, uses))
        (folder / 'fingerprint' / f'lib-{name}').write_text(digest[::-1])
        (folder / 'out' / f'{name}-{digest}.x.rcgu.o').write_bytes(b'object')
        source = f'/home/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/{crate}/src/lib.rs' if crate \
            else 'src/lib.rs'
        (folder / 'out' / f'{name}-{digest}.d').write_text(f'{folder}/out/x: {source}\n')
        if lib:
            (folder / 'out' / f'lib{name}-{digest}.rmeta').write_bytes(rmeta(compiler))
        self.age(folder, hours)
        return folder

    def incremental(self, name, compiler=NOW, hours=None, objects=()):
        """Write an incremental folder NAME with one session of COMPILER, last written HOURS hours ago. Each file
        of OBJECTS gets a hard link in the session, as rustc makes for the object files of a build."""
        hours = hours or (WEEKS if compiler == OLD else 3)
        folder = self.debug / 'incremental' / name / 's-hf1gyj1bcl-0nipx4r-9k2m'
        folder.mkdir(parents=True)
        for file in ('dep-graph.bin', 'query-cache.bin', 'work-products.bin'):
            (folder / file).write_bytes(session(compiler))
        for number, path in enumerate(objects):
            os.link(path, folder / f'cgu{number}.o')
        self.age(folder.parent, hours)
        return folder.parent

    def run_clean(self, *argv, code=0):
        """Run clean.py with ARGV and --json, check its exit code, and return its items."""
        (self.root.parent / 'meta.json').write_text(json.dumps(self.meta))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(clean.main([*argv, '--json']), code, out.getvalue())
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def removed(self, *argv):
        """The paths of the items that the run of clean.py with ARGV plans to remove, or removed."""
        return sorted(item['path'] for item in self.run_clean(*argv) if item['action'] == 'remove')


class Headers(unittest.TestCase):
    def test_the_headers_of_real_files_give_the_output_of_rustc_v(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'x'
            path.write_bytes(rmeta(NOW))
            self.assertEqual(clean.rmeta_compiler(path), NOW)
            path.write_bytes(rmeta(DOCS, recent=True))
            self.assertEqual(clean.rmeta_compiler(path), DOCS)
            path.write_bytes(session(DOCS))
            self.assertEqual(clean.session_compiler(path), DOCS)

    def test_a_header_that_does_not_parse_gives_none(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'x'
            for data in (b'', b'rust', b'elf\0' + rmeta(NOW), rmeta(NOW)[:30], rmeta(NOW).replace(b'(', b'\n'),
                         b'rust\0\0\0\x0a' + bytes(140) + b'rustc 1.95.0',
                         b'rust\0\0\0\x0a' + bytes(8) + b'\x09rustc abc'):
                path.write_bytes(data)
                self.assertIsNone(clean.rmeta_compiler(path), data)
            for data in (b'', b'RSIC', b'RSID' + session(NOW)[4:], session(NOW)[:20], b'RSIC\0\0\x05hello'):
                path.write_bytes(data)
                self.assertIsNone(clean.session_compiler(path), data)
            self.assertIsNone(clean.rmeta_compiler(Path(temp) / 'none'))

    def test_the_work_folder_of_the_api_tool_is_that_of_the_steps(self):
        self.assertEqual(clean.API_WORK, steps.API_WORK)


class DepInfo(unittest.TestCase):
    def folder(self, text):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {'CARGO_HOME': '/h/.cargo'}):
            (Path(temp) / 'x.d').write_text(text)
            return clean.registry_folder(Path(temp) / 'x.d')

    def test_every_source_in_one_folder_of_the_registry_gives_the_folder(self):
        home = '/h/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f'
        self.assertEqual(self.folder(f'/t/libregex-1.rmeta: {home}/regex-1.12.3/src/lib.rs '
                                     f'{home}/regex-1.12.3/src/a\\ b.rs\n\n{home}/regex-1.12.3/src/lib.rs:\n'),
                         'regex-1.12.3')

    def test_a_source_elsewhere_or_in_two_crates_gives_none(self):
        home = '/h/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f'
        self.assertIsNone(self.folder(f'/t/x: src/lib.rs {home}/regex-1.12.3/README.md\n'))
        self.assertIsNone(self.folder(f'/t/x: {home}/regex-1.12.3/src/lib.rs {home}/memchr-2.0.0/src/lib.rs\n'))
        self.assertIsNone(self.folder('/t/x: registry/src/index/regex-1.12.3/src/lib.rs\n'))
        self.assertIsNone(self.folder('/t/x: /work/registry/src/index/regex-1.12.3/src/lib.rs\n'))
        self.assertIsNone(self.folder('/t/x: /h/.cargo/git/registry/src/index/regex-1.12.3/src/lib.rs\n'))
        self.assertIsNone(self.folder('/t/x:\n'))
        self.assertIsNone(self.folder(''))


class Cache(Project):
    def test_a_build_of_a_compiler_that_is_gone_goes_whole_and_a_current_one_stays(self):
        dead = self.old_unit('serde', 'a' * 16, OLD)
        live = self.old_unit('serde', 'b' * 16, NOW)
        docs = self.old_unit('serde', 'c' * 16, DOCS)
        self.assertEqual(self.removed('cache'), ['target/debug/.fingerprint/serde-' + 'a' * 16])
        self.assertTrue(all(path.exists() for path in dead), 'a preview removes nothing')
        items = self.run_clean('cache', '--apply')
        self.assertEqual([item['result'] for item in items if item['action'] == 'remove'], ['removed'])
        self.assertIn(OLD, items[0]['reason'])
        self.assertGreater(items[0]['bytes'], 0)
        self.assertFalse(any(path.exists() for path in dead))
        self.assertTrue(all(path.exists() for path in live + docs))

    def test_a_binary_with_no_rmeta_takes_the_compiler_of_the_builds_with_the_same_record(self):
        self.old_unit('serde', 'a' * 16, OLD)
        tool = self.old_unit('tool', 'b' * 16, OLD, lib=False)
        self.old_unit('tool', 'c' * 16, NOW, lib=False)
        self.old_unit('serde', 'd' * 16, NOW)
        self.run_clean('cache', '--apply')
        self.assertFalse(any(path.exists() for path in tool))
        self.assertTrue((self.debug / 'deps' / ('tool-' + 'c' * 16)).exists())

    def test_a_binary_whose_compiler_no_build_names_stays(self):
        tool = self.old_unit('tool', 'b' * 16, OLD, lib=False)
        self.assertEqual(self.removed('cache', '--apply'), [])
        self.assertTrue(all(path.exists() for path in tool))

    def test_a_record_that_two_compilers_share_proves_nothing(self):
        self.old_unit('serde', 'a' * 16, OLD)
        self.old_unit('tool', 'b' * 16, OLD, lib=False)
        odd = self.old_unit('odd', 'c' * 16, NOW)
        (odd[0] / 'lib-odd.json').write_text(json.dumps({'rustc': IDS[OLD]}))
        self.age(odd[0])
        self.assertEqual(self.removed('cache'), ['target/debug/.fingerprint/serde-' + 'a' * 16])

    def test_a_header_that_does_not_parse_keeps_the_build(self):
        dead = self.old_unit('serde', 'a' * 16, OLD)
        next(path for path in dead if path.name.endswith('.rmeta')).write_bytes(b'not a header')
        self.age(self.debug, WEEKS)
        self.assertEqual(self.removed('cache', '--apply'), [])

    def test_with_no_active_compiler_no_build_goes_for_its_compiler(self):
        self.old_unit('serde', 'a' * 16, OLD)
        self.incremental('app-0abc', OLD)
        with mock.patch.dict(os.environ, {'RUSTC_V': ''}):
            self.assertEqual(self.removed('cache', '--apply'), [])

    def test_a_build_of_an_installed_toolchain_that_is_not_the_active_one_stays(self):
        # The reviewer ran cargo +1.95.0 build under a pin of 1.100.0, and the cleanup removed that warm build.
        kept = self.old_unit('serde', 'a' * 16, OLD)
        self.incremental('app-0abc', OLD)
        (self.toolchains / '1.90.0').write_text(OLD + '\n')
        self.assertEqual(self.removed('cache', '--apply'), [])
        self.assertTrue(all(path.exists() for path in kept))

    def test_without_rustup_or_with_a_toolchain_that_gives_no_version_no_build_goes_for_its_compiler(self):
        self.old_unit('serde', 'a' * 16, OLD)
        with mock.patch.dict(os.environ, {'RUSTUP_CODE': '1'}):
            self.assertEqual(self.removed('cache', '--apply'), [])
        (self.toolchains / 'broken').write_text('')
        self.assertEqual(self.removed('cache', '--apply'), [])
        (self.toolchains / 'broken').unlink()
        (self.bin / 'rustup').unlink()
        with mock.patch.dict(os.environ, {'PATH': f'{self.bin}:/usr/bin:/bin'}):
            self.assertEqual(self.removed('cache', '--apply'), [])

    def test_a_version_that_the_lock_file_lacks_goes_and_the_locked_one_stays(self):
        dead = self.old_unit('regex', 'a' * 16, crate='regex-1.12.3')
        live = self.old_unit('regex', 'b' * 16, crate='regex-1.13.1')
        mine = self.old_unit('app', 'c' * 16)
        items = self.run_clean('cache', '--apply')
        self.assertIn('regex-1.12.3 is in no Cargo.lock of the project', items[0]['reason'])
        self.assertFalse(any(path.exists() for path in dead))
        self.assertTrue(all(path.exists() for path in live + mine))

    def test_a_build_made_against_a_dead_build_goes_and_so_does_what_was_made_against_it(self):
        dead, live = 'a' * 16, 'b' * 16
        self.old_unit('regex', dead, crate='regex-1.12.3')
        self.old_unit('regex', live, crate='regex-1.13.1')
        old_lib = self.old_unit('core', 'c' * 16, uses=[('regex', dead[::-1])])
        old_app = self.new_unit('app', 'd' * 16, lib=False, uses=[('core', ('c' * 16)[::-1]), ('std', '9' * 16)])
        new_lib = self.old_unit('core', 'e' * 16, uses=[('regex', live[::-1])])
        new_app = self.new_unit('app', 'f' * 16, lib=False, uses=[('core', ('e' * 16)[::-1])])
        items = [item for item in self.run_clean('cache', '--apply') if item['action'] == 'remove']
        self.assertEqual(len(items), 3)
        self.assertIn('app: built against a dead build of core (built against a dead build of regex '
                      '(regex-1.12.3 is in no Cargo.lock of the project))', items[0]['reason'])
        self.assertFalse(any(path.exists() for path in old_lib) or old_app.exists())
        self.assertTrue(all(path.exists() for path in new_lib) and new_app.exists())

    def test_a_fingerprint_that_a_live_build_also_has_or_that_no_build_has_proves_nothing(self):
        dead = self.old_unit('regex', 'a' * 16, crate='regex-1.12.3')
        twin = self.old_unit('regex', 'b' * 16, crate='regex-1.13.1')
        (twin[0] / 'lib-regex').write_text(('a' * 16)[::-1])
        self.age(twin[0])
        app = self.old_unit('app', 'c' * 16, uses=[('regex', ('a' * 16)[::-1]), ('gone', '1' * 16)])
        odd = self.old_unit('odd', 'd' * 16)
        (odd[0] / 'lib-odd.json').write_text('{"rustc": 11, "deps": [["x"], 5, [1, "regex", false, -3], '
                                             '[1, "regex", false, "aaaa"]]}')
        self.age(odd[0])
        self.assertEqual(self.removed('cache', '--apply'), ['target/debug/.fingerprint/regex-' + 'a' * 16])
        self.assertTrue(all(path.exists() for path in app + odd) and not dead[0].exists())

    def test_an_incremental_folder_goes_when_its_objects_are_links_of_dead_builds_only(self):
        dead = self.old_unit('app', 'a' * 16, OLD)
        live = self.old_unit('app', 'b' * 16, NOW)

        def obj(paths):
            return [path for path in paths if path.name.endswith('.o')]

        gone = self.incremental('app-0abc', objects=obj(dead))
        mixed = self.incremental('app-1def', objects=obj(dead) + obj(live))
        loose = self.incremental('app-2ghi', objects=obj(dead))
        (loose / 's-hf1gyj1bcl-0nipx4r-9k2m' / 'own.o').write_bytes(b'object')
        self.age(loose)
        bare = self.incremental('app-3jkl')
        items = [item for item in self.run_clean('cache', '--apply') if item['action'] == 'remove']
        self.assertEqual([item['path'] for item in items],
                         ['target/debug/.fingerprint/app-' + 'a' * 16, 'target/debug/incremental/app-0abc'])
        self.assertFalse(gone.exists())
        self.assertTrue(mixed.exists() and loose.exists() and bare.exists())

    def test_a_file_with_hard_links_counts_once_in_the_bytes(self):
        dead = self.new_unit('app', 'a' * 16, OLD)
        big = dead / 'out' / ('app-' + 'a' * 16 + '.x.rcgu.o')
        big.write_bytes(b'x' * 300000)
        self.age(dead, WEEKS)
        self.incremental('app-0abc', objects=[big])
        items = [item for item in self.run_clean('cache') if item['action'] == 'remove']
        self.assertEqual(len(items), 2)
        self.assertGreater(items[0]['bytes'], 290000)
        self.assertLess(items[1]['bytes'], 100000)

    def test_a_version_in_the_lock_file_of_a_workspace_inside_the_project_stays(self):
        # The reviewer built a workspace of its own in a subfolder into the same target folder.
        kept = self.old_unit('regex', 'a' * 16, crate='regex-1.12.3')
        app = self.old_unit('demo', 'b' * 16, uses=[('regex', ('a' * 16)[::-1])])
        (self.root / 'tools/demo').mkdir(parents=True)
        (self.root / 'tools/demo/Cargo.lock').write_text(
            '[[package]]\nname = "regex"\nversion = "1.12.3"\n'
            'source = "registry+https://github.com/rust-lang/crates.io-index"\n')
        self.assertEqual(self.removed('cache', '--apply'), [])
        self.assertTrue(all(path.exists() for path in kept + app))
        # A lock file in the target folder, such as that of cargo package, does not count, and a broken one
        # anywhere else proves nothing.
        (self.root / 'tools/demo/Cargo.lock').rename(self.target / 'Cargo.lock')
        self.assertEqual(len(self.removed('cache')), 2)
        (self.root / 'tools/demo/Cargo.lock').write_text('not toml [')
        self.assertEqual(self.removed('cache', '--apply'), [])

    def test_a_path_with_registry_src_outside_the_home_of_cargo_names_no_registry_crate(self):
        # The reviewer kept a project in a folder named registry, with a path dependency in registry/src/libs.
        kept = self.old_unit('common', 'a' * 16)
        (self.debug / 'deps' / ('common-' + 'a' * 16 + '.d')).write_text(
            '/t/x: /work/registry/src/libs/common/src/lib.rs\n')
        self.age(self.debug)
        self.assertEqual(self.removed('cache', '--apply'), [])
        self.assertTrue(all(path.exists() for path in kept))

    def test_a_version_in_the_lock_file_of_a_copy_of_cargo_package_stays(self):
        # cargo package builds its copy in target/package into the same folder, with the lock file of the copy.
        self.old_unit('regex', 'a' * 16, crate='regex-1.12.3')
        (self.target / 'package/app-0.1.0').mkdir(parents=True)
        (self.target / 'package/app-0.1.0/Cargo.lock').write_text(
            '[[package]]\nname = "regex"\nversion = "1.12.3"\n'
            'source = "registry+https://github.com/rust-lang/crates.io-index"\n')
        self.assertEqual(self.removed('cache', '--apply'), [])

    def test_with_no_lock_file_or_a_broken_one_no_build_goes_for_its_version(self):
        self.old_unit('regex', 'a' * 16, crate='regex-1.12.3')
        (self.root / 'Cargo.lock').write_text('not toml [')
        self.assertEqual(self.removed('cache', '--apply'), [])
        (self.root / 'Cargo.lock').unlink()
        self.assertEqual(self.removed('cache', '--apply'), [])

    def test_the_layout_of_cargo_1_100_goes_by_the_folder_of_the_build(self):
        dead = self.new_unit('serde', 'a' * 16, OLD)
        stale = self.new_unit('regex', 'b' * 16, crate='regex-1.12.3')
        live = self.new_unit('regex', 'c' * 16, crate='regex-1.13.1')
        run = self.new_unit('serde', 'd' * 16, OLD, lib=False)
        self.assertEqual(self.removed('cache', '--apply'),
                         ['target/debug/build/regex/' + 'b' * 16, 'target/debug/build/serde/' + 'a' * 16,
                          'target/debug/build/serde/' + 'd' * 16])
        self.assertFalse(dead.exists() or stale.exists() or run.exists())
        self.assertTrue(live.exists())

    def test_both_layouts_in_one_folder_each_keep_their_builds(self):
        self.old_unit('serde', 'a' * 16, OLD)
        script = self.debug / 'build' / ('serde-' + 'a' * 16)
        script.mkdir(parents=True)
        (script / 'out').mkdir()
        self.age(script, WEEKS)
        live = self.new_unit('serde', 'b' * 16, NOW)
        self.run_clean('cache', '--apply')
        self.assertFalse(script.exists())
        self.assertTrue(live.exists())

    def test_a_build_written_in_the_last_two_hours_stays(self):
        self.new_unit('regex', 'b' * 16, crate='regex-1.12.3', hours=1)
        self.assertEqual(self.removed('cache', '--apply'), [])

    def test_a_compiler_that_built_in_the_last_two_weeks_is_in_use_though_rustup_lacks_it(self):
        # The reviewer hid a toolchain from rustup, as a compiler in a container is, and its live builds went.
        self.old_unit('serde', 'a' * 16, OLD)
        self.incremental('app-0abc', OLD)
        self.assertEqual(len(self.removed('cache')), 2)
        recent = self.old_unit('tool', 'b' * 16, OLD, lib=False, hours=13 * 24)
        self.assertEqual(self.removed('cache', '--apply'), [])
        for path in recent:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        self.incremental('app-1def', OLD, hours=13 * 24)
        self.assertEqual(self.removed('cache', '--apply'), [])

    def test_the_compiler_of_the_variable_rustc_is_in_use(self):
        self.old_unit('serde', 'a' * 16, OLD)
        other = self.bin / 'other-rustc'
        other.write_text(f'#!/bin/sh\necho "{OLD}"\n')
        other.chmod(0o755)
        with mock.patch.dict(os.environ, {'RUSTC': str(other)}):
            self.assertEqual(self.removed('cache', '--apply'), [])
        with mock.patch.dict(os.environ, {'RUSTC': str(self.bin / 'none')}):
            self.assertEqual(self.removed('cache', '--apply'), [])

    def test_nothing_is_read_or_removed_through_a_linked_folder_of_a_profile_folder(self):
        # The reviewer moved deps, .fingerprint and incremental out of the project and linked them back.
        self.old_unit('serde', 'a' * 16, OLD)
        self.new_unit('serde', 'b' * 16, OLD)
        self.incremental('app-0abc', OLD)
        outside = self.root.parent / 'outside'
        outside.mkdir()
        for name in ('.fingerprint', 'deps', 'build', 'incremental'):
            shutil.move(self.debug / name, outside / name)
            (self.debug / name).symlink_to(outside / name)
        before = sorted(str(path) for path in outside.rglob('*'))
        self.assertEqual(self.removed('cache', '--apply'), [])
        self.assertEqual(self.removed('build', '--idle-days', '0', '--apply'), [])
        self.assertEqual(sorted(str(path) for path in outside.rglob('*')), before)

    def test_a_build_with_a_symbolic_link_stays(self):
        dead = self.new_unit('serde', 'a' * 16, OLD)
        (self.root / 'keep.txt').write_text('mine')
        (dead / 'out' / 'link').symlink_to(self.root / 'keep.txt')
        self.age(dead, WEEKS)
        self.assertEqual(self.removed('cache', '--apply'), [])
        self.assertTrue((self.root / 'keep.txt').exists())

    def test_an_incremental_folder_of_a_compiler_that_is_gone_goes(self):
        dead = self.incremental('app-0abc', OLD)
        live = self.incremental('app-1def', NOW)
        odd = self.incremental('app-2ghi', OLD)
        (odd / 's-hf1gyj1bcl-0nipx4r-9k2m' / 'dep-graph.bin').write_bytes(b'RSIC')
        self.age(odd, WEEKS)
        self.assertEqual(self.removed('cache', '--apply'), ['target/debug/incremental/app-0abc'])
        self.assertFalse(dead.exists())
        self.assertTrue(live.exists() and odd.exists())

    def test_nothing_goes_while_cargo_holds_the_lock_of_the_folder(self):
        dead = self.old_unit('serde', 'a' * 16, OLD)
        with open(self.debug / '.cargo-lock') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            items = self.run_clean('cache', '--apply')
        self.assertEqual([(item['action'], item['path']) for item in items], [('keep', 'target/debug')])
        self.assertIn('cargo is building', items[0]['reason'])
        self.assertTrue(all(path.exists() for path in dead))

    def test_with_a_folder_where_cargo_builds_no_build_of_another_folder_goes_for_its_compiler(self):
        # The reviewer held the lock of debug, which had the builds of the last days of a compiler that rustup
        # lacks. The cleanup then removed the builds of that compiler in release.
        release = self.target / 'release'
        release.mkdir()
        (release / '.cargo-lock').write_text('')
        old = self.old_unit('serde', 'a' * 16, OLD, profile=release)
        gone = self.old_unit('regex', 'b' * 16, crate='regex-1.12.3', profile=release)
        self.old_unit('serde', 'c' * 16, OLD, hours=3)
        with open(self.debug / '.cargo-lock') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertEqual(self.removed('cache', '--apply'), ['target/release/.fingerprint/regex-' + 'b' * 16])
        self.assertTrue(all(path.exists() for path in old) and not gone[0].exists())

    def test_the_cleanup_holds_the_lock_of_cargo_while_it_removes(self):
        self.old_unit('serde', 'a' * 16, OLD)
        held = []

        def check(path):
            with open(self.debug / '.cargo-lock') as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except OSError:
                    held.append(True)
            return rmtree(path)

        rmtree = shutil.rmtree
        with mock.patch.object(shutil, 'rmtree', check):
            self.run_clean('cache', '--apply')
        self.assertEqual(held, [True])

    def test_the_builds_of_a_cross_target_and_of_coverage_are_found(self):
        cross = self.target / 'x86_64-unknown-linux-gnu' / 'debug'
        cover = self.target / 'llvm-cov-target' / 'debug'
        for profile in (cross, cover):
            profile.mkdir(parents=True)
            (profile / '.cargo-lock').write_text('')
            self.old_unit('serde', 'a' * 16, OLD, profile=profile)
        # The reviewer ran cargo check --target-dir target/mytool: a folder of a tool that the profile does not know.
        for staged in (self.target / 'package' / 'app-0.1.0' / 'target' / 'debug', self.target / 'mytool' / 'debug',
                       self.target / 'llvm-cov-target' / 'mytool' / 'debug'):
            staged.mkdir(parents=True)
            (staged / '.cargo-lock').write_text('')
            self.old_unit('serde', 'a' * 16, OLD, profile=staged)
        self.assertEqual(self.removed('cache'), [
            'target/llvm-cov-target/debug/.fingerprint/serde-' + 'a' * 16,
            'target/x86_64-unknown-linux-gnu/debug/.fingerprint/serde-' + 'a' * 16])

    def test_a_target_folder_outside_the_project_stays(self):
        outside = self.root.parent / 'shared'
        shutil.move(self.target, outside)
        self.debug = outside / 'debug'
        dead = self.old_unit('serde', 'a' * 16, OLD)
        self.meta.update(target_directory=str(outside), build_directory=str(outside))
        items = self.run_clean('cache', '--apply')
        self.assertEqual([item['action'] for item in items], ['keep'])
        self.assertIn('outside the project', items[0]['reason'])
        self.target.symlink_to(outside)
        self.meta.update(target_directory=str(self.target), build_directory=str(self.target))
        self.assertEqual([item['action'] for item in self.run_clean('cache', '--apply')], ['keep'])
        self.assertTrue(all(path.exists() for path in dead))

    def test_a_folder_that_cargo_did_not_make_or_that_git_tracks_stays(self):
        dead = self.old_unit('serde', 'a' * 16, OLD)
        (self.target / 'CACHEDIR.TAG').unlink()
        self.assertIn('CACHEDIR.TAG', self.run_clean('cache', '--apply')[0]['reason'])
        (self.target / 'CACHEDIR.TAG').write_text('x')
        (self.target / 'data.txt').write_text('kept in git')
        subprocess.run(['git', 'add', '-f', 'target/data.txt'], check=True)
        self.assertIn('git tracks', self.run_clean('cache', '--apply')[0]['reason'])
        self.assertTrue(all(path.exists() for path in dead))

    def test_a_build_folder_of_its_own_is_cleaned_too(self):
        build = self.root / 'build-dir'
        (build / 'debug').mkdir(parents=True)
        (build / 'CACHEDIR.TAG').write_text('x')
        # cargo 1.100 keeps .cargo-lock in the target folder, and only this lock file in the build folder.
        (build / 'debug' / '.cargo-build-lock').write_text('')
        (self.root / '.gitignore').write_text('/target/\n/build-dir/\n')
        self.meta['build_directory'] = str(build)
        self.debug = build / 'debug'
        dead = self.new_unit('serde', 'a' * 16, OLD)
        self.assertEqual(self.removed('cache', '--apply'), ['build-dir/debug/build/serde/' + 'a' * 16])
        self.assertFalse(dead.exists())

    def test_idle_profraw_files_that_git_ignores_go_and_the_rest_stay(self):
        (self.root / 'crates/a/src/target').mkdir(parents=True)
        (self.target / 'llvm-cov-target').mkdir()
        old = [self.root / 'default_1_0_1.profraw', self.root / 'default_1_0_2.profraw',
               self.root / 'crates/a/default_2_0_1.profraw']
        (self.root / 'pgo').mkdir()
        kept = [self.target / 'llvm-cov-target/default_3_0_1.profraw', self.root / 'pgo/run1.profraw',
                self.root / 'crates/a/src/target/default_4_0_1.profraw', self.root / 'default_5_0_1.profraw',
                self.root / 'default_6_0_1.profraw', self.root / 'default_7.profraw']
        for path in old + kept:
            path.write_bytes(b'raw')
            os.utime(path, (time.time() - 3 * 3600,) * 2)
        os.utime(self.root / 'default_5_0_1.profraw')
        subprocess.run(['git', 'add', '-f', 'default_6_0_1.profraw'], check=True)
        (self.root / 'default_8_0_1.profraw').symlink_to(self.root / 'Cargo.lock')
        items = [item for item in self.run_clean('cache', '--apply') if item['action'] == 'remove']
        self.assertEqual([item['path'] for item in items], ['*.profraw', 'crates/a/*.profraw'])
        self.assertIn('2 coverage files', items[0]['reason'])
        self.assertFalse(any(path.exists() for path in old))
        self.assertTrue(all(path.exists() for path in kept) and (self.root / 'Cargo.lock').exists())

    def test_a_profraw_file_that_git_does_not_ignore_stays(self):
        (self.root / '.gitignore').write_text('/target/\n')
        (self.root / 'default_1_0_1.profraw').write_bytes(b'raw')
        os.utime(self.root / 'default_1_0_1.profraw', (0, 0))
        self.assertEqual(self.removed('cache', '--apply'), [])

    def test_with_a_build_folder_outside_the_project_no_profraw_file_goes(self):
        # The docs say that the recipes then change nothing, and the reviewer saw the files in the plan.
        (self.root / 'default_1_0_1.profraw').write_bytes(b'raw')
        os.utime(self.root / 'default_1_0_1.profraw', (0, 0))
        self.old_unit('serde', 'a' * 16, OLD)
        self.incremental('app-0abc', hours=40 * 24)
        self.incremental('app-1def', hours=1 * 24)
        (self.root.parent / 'shared').mkdir()
        self.meta['build_directory'] = str(self.root.parent / 'shared')
        self.assertEqual(self.removed('cache', '--apply'), [])
        self.assertEqual(self.removed('build', '--apply'), [])
        self.assertTrue((self.root / 'default_1_0_1.profraw').exists())

    def test_the_scratch_index_of_an_interrupted_step_goes_and_the_saved_report_stays(self):
        work = self.target / 'jnprofile-rust'
        work.mkdir()
        for name in ('tmp1.index', 'tmp2.index', 'lcov.info'):
            (work / name).write_text('x')
            os.utime(work / name, (time.time() - 3 * 3600,) * 2)
        os.utime(work / 'tmp2.index')
        self.assertEqual(self.removed('cache', '--apply'), ['target/jnprofile-rust/tmp1.index'])
        self.assertEqual(sorted(os.listdir(work)), ['lcov.info', 'tmp2.index'])

    def test_the_plan_names_what_stays_and_the_text_ends_with_the_total(self):
        self.old_unit('serde', 'a' * 16, OLD)
        self.old_unit('serde', 'b' * 16, NOW)
        self.incremental('app-1def', NOW)
        kept = [item for item in self.run_clean('cache') if item['action'] == 'keep']
        self.assertEqual([(item['path'], item['result']) for item in kept], [('target/debug', 'kept')])
        self.assertTrue(kept[0]['reason'].startswith('2 builds'))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            clean.main(['cache'])
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith('planned target/debug/.fingerprint/serde-'))
        self.assertRegex(lines[-1], r'^Would remove 1 items, \d+\.\d MiB\.$')

    def test_a_removal_that_fails_is_reported_and_gives_the_code_1(self):
        self.old_unit('serde', 'a' * 16, OLD)
        with mock.patch.object(shutil, 'rmtree', side_effect=PermissionError('denied')):
            items = self.run_clean('cache', '--apply', code=1)
        self.assertEqual(items[0]['result'], 'failed')
        self.assertIn('denied', items[0]['reason'])

    def test_a_failure_of_cargo_metadata_gives_the_code_2(self):
        with mock.patch.dict(os.environ, {'META_CODE': '101'}):
            self.run_clean('cache', code=2)


class Build(Project):
    def test_a_replaced_incremental_folder_that_no_build_wrote_for_two_weeks_goes(self):
        day = 24
        dead = self.incremental('app-0abc', hours=40 * day)
        recent = self.incremental('app-1def', hours=10 * day)
        newest = self.incremental('app-2ghi', hours=5 * day)
        alone = self.incremental('other-0abc', hours=40 * day)
        self.assertEqual(self.removed('build'), ['target/debug/incremental/app-0abc'])
        self.assertTrue(dead.exists())
        items = self.run_clean('build', '--apply')
        self.assertIn('slower', items[0]['reason'])
        self.assertFalse(dead.exists())
        self.assertTrue(recent.exists() and newest.exists() and alone.exists())

    def test_the_idle_time_counts_from_the_newest_build_so_a_project_at_rest_keeps_its_builds(self):
        day = 24
        self.incremental('app-0abc', hours=100 * day)
        self.incremental('app-1def', hours=90 * day)
        self.assertEqual(self.removed('build', '--apply'), [])
        self.assertEqual(self.removed('build', '--idle-days', '5'), ['target/debug/incremental/app-0abc'])

    def test_the_routine_part_leaves_a_replaced_incremental_folder(self):
        self.incremental('app-0abc', hours=40 * 24)
        self.incremental('app-1def', hours=1 * 24)
        self.assertEqual(self.removed('cache', '--apply'), [])

    def test_each_option_removes_its_folder_and_no_other(self):
        for name in ('llvm-cov-target/debug', 'release', 'doc', 'package', 'llvm-cov', 'dist-stage',
                     'aarch64-apple-darwin/release'):
            (self.target / name).mkdir(parents=True)
            (self.target / name / 'file').write_text('x')
        for name in ('llvm-cov-target/debug', 'release', 'aarch64-apple-darwin/release'):
            (self.target / name / '.cargo-lock').write_text('')
        (self.root / '.jnprofile-rust').mkdir()
        (self.root / '.jnprofile-rust/api.json').write_text('{}')
        self.assertEqual(self.removed('build', '--apply'), [])
        kept = [item['path'] for item in self.run_clean('build') if item['action'] == 'keep']
        self.assertEqual(kept, ['target/dist-stage'])
        self.assertEqual(self.removed('build', '--coverage'), ['target/llvm-cov-target'])
        self.assertEqual(self.removed('build', '--release'), ['target/release'])
        self.assertEqual(self.removed('build', '--doc'), ['.jnprofile-rust', 'target/doc'])
        self.assertEqual(self.removed('build', '--package'), ['target/package'])
        self.run_clean('build', '--coverage', '--release', '--doc', '--package', '--apply')
        self.assertEqual(sorted(os.listdir(self.target)),
                         ['CACHEDIR.TAG', 'aarch64-apple-darwin', 'debug', 'dist-stage', 'llvm-cov'])
        self.assertFalse((self.root / '.jnprofile-rust').exists())

    def test_a_work_folder_of_the_api_tool_that_git_tracks_stays(self):
        (self.root / '.jnprofile-rust').mkdir()
        (self.root / '.jnprofile-rust/api.json').write_text('{}')
        subprocess.run(['git', 'add', '-f', '.jnprofile-rust/api.json'], check=True)
        self.assertEqual(self.removed('build', '--doc', '--apply'), [])

    def test_the_coverage_build_stays_while_cargo_builds_in_it(self):
        cover = self.target / 'llvm-cov-target' / 'debug'
        cover.mkdir(parents=True)
        (cover / '.cargo-lock').write_text('')
        with open(cover / '.cargo-lock') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            items = self.run_clean('build', '--coverage', '--apply')
        self.assertEqual([(item['action'], item['path']) for item in items],
                         [('keep', 'target/llvm-cov-target/debug')])
        self.assertTrue(cover.exists())

    def test_while_cargo_holds_one_lock_no_option_removes_anything(self):
        # The reviewer ran cargo doc, cargo package and a build, which hold the lock of debug, and --doc, --package
        # and --all removed the folders under them. Those folders have no lock of their own.
        for name in ('doc', 'package', 'release', 'tmp/old'):
            (self.target / name).mkdir(parents=True)
        self.age(self.target / 'tmp')
        self.incremental('app-0abc', hours=40 * 24)
        self.incremental('app-1def', hours=1 * 24)
        (self.root / '.jnprofile-rust').mkdir()
        log = self.root.parent / 'cargo.log'
        with open(self.debug / '.cargo-lock') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            for options in (['--doc', '--package', '--release', '--coverage'], ['--all'], []):
                items = self.run_clean('build', *options, '--apply')
                self.assertEqual([(item['action'], item['path']) for item in items], [('keep', 'target/debug')])
        self.assertFalse(log.exists())
        self.assertEqual(sorted(os.listdir(self.target)), ['CACHEDIR.TAG', 'debug', 'doc', 'package', 'release',
                                                           'tmp'])
        self.assertTrue((self.root / '.jnprofile-rust').exists() and (self.target / 'tmp/old').exists())
        self.assertEqual(len(self.removed('build', '--doc', '--package', '--release')), 6)

    def test_the_cleanup_holds_the_locks_of_cargo_while_cargo_clean_runs(self):
        (self.bin / 'cargo').write_text(STAND_IN_CARGO.replace(
            'printf', 'python3 -c "import fcntl,sys; fcntl.flock(open(sys.argv[1]), fcntl.LOCK_EX | '
            'fcntl.LOCK_NB)" target/debug/.cargo-lock 2>/dev/null && exit 9\nprintf'))
        self.assertEqual(self.run_clean('build', '--all', '--apply')[0]['result'], 'removed')

    def test_the_old_files_of_the_scratch_folder_of_cargo_go(self):
        (self.target / 'tmp/old').mkdir(parents=True)
        (self.target / 'tmp/new').write_text('x')
        self.age(self.target / 'tmp/old')
        os.utime(self.target / 'tmp/old', (time.time() - 3 * 3600,) * 2)
        self.assertEqual(self.removed('build', '--apply'), ['target/tmp/old'])
        self.assertEqual(os.listdir(self.target / 'tmp'), ['new'])

    def test_all_runs_cargo_clean_only_with_apply_and_never_on_a_folder_outside(self):
        log = self.root.parent / 'cargo.log'
        self.assertEqual(self.removed('build', '--all'), ['target'])
        self.assertFalse(log.exists())
        self.assertEqual(self.run_clean('build', '--all', '--apply')[0]['result'], 'removed')
        self.assertEqual(log.read_text(), 'clean\n')
        with mock.patch.dict(os.environ, {'CARGO_CODE': '101'}):
            self.assertEqual(self.run_clean('build', '--all', '--apply', code=1)[0]['result'], 'failed')
        log.unlink()
        self.meta['build_directory'] = str(self.root.parent / 'shared')
        (self.root.parent / 'shared').mkdir()
        self.assertEqual(self.removed('build', '--all', '--apply'), [])
        self.assertFalse(log.exists())

    def test_a_bad_option_is_an_error_and_removes_nothing(self):
        for argv in (['cache', '--coverage'], ['build', '--idle-days', '-1'], ['build', '--idle-days', 'nan'],
                     ['sweep']):
            with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
                clean.main(argv)
            self.assertEqual(raised.exception.code, 2)


@unittest.skipUnless(shutil.which('cargo') and shutil.which('rustc'), 'needs cargo and rustc')
class RealCargo(unittest.TestCase):
    """A build of the real cargo: the cleanup reads its files, removes none of them, and the build stays warm."""

    def test_a_fresh_build_loses_nothing_and_its_files_read_as_the_script_expects(self):
        # Each release toolchain of rustup, because the header of a .rmeta file and the layout of the build folder
        # change with the compiler: the reviewer found that the header of rustc 1.100 did not parse.
        listed = subprocess.run(['rustup', 'toolchain', 'list'], capture_output=True, text=True).stdout.split('\n') \
            if shutil.which('rustup') else []
        names = sorted({line.split()[0] for line in listed if re.match(r'(stable|\d+\.\d+)', line)})
        for name in names or [None]:
            with self.subTest(toolchain=name):
                self.build(name)

    def build(self, toolchain):
        """Build a workspace with TOOLCHAIN, or with the active one for None, and check what the script reads."""
        script = str(REPO / '.agents/just/rust/clean.py')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(os.path.realpath(temp)) / 'app'
            env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
            # CI turns incremental builds off, and the test reads the incremental folders.
            env['CARGO_INCREMENTAL'] = '1'
            if toolchain:
                env['RUSTUP_TOOLCHAIN'] = toolchain
            run = dict(cwd=root, env=env, capture_output=True, text=True)
            subprocess.run(['cargo', 'new', '--quiet', '--vcs', 'git', str(root)], check=True, env=env)
            subprocess.run(['cargo', 'new', '--quiet', '--lib', '--vcs', 'none', str(root / 'core')], check=True,
                           env=env)
            with open(root / 'Cargo.toml', 'a') as handle:
                handle.write('core = { path = "core", package = "core" }\n\n[workspace]\nmembers = ["core"]\n')
            (root / 'core/Cargo.toml').write_text((root / 'core/Cargo.toml').read_text().replace(
                'name = "core"', 'name = "corelib"'))
            (root / 'Cargo.toml').write_text((root / 'Cargo.toml').read_text().replace(
                'package = "core"', 'package = "corelib"'))
            (root / 'src/main.rs').write_text('fn main() {\n    println!("{}", core::add(1, 2));\n}\n')
            built = subprocess.run(['cargo', 'build', '--quiet'], **run)
            self.assertEqual(built.returncode, 0, built.stderr)
            profile = root / 'target/debug'
            units = clean.units_of(str(profile))
            self.assertTrue(units)
            compiler = subprocess.run(['rustc', '-V'], **run).stdout.strip()
            self.assertEqual({clean.rmeta_compiler(path) for unit in units.values() for path in unit.rmetas},
                             {compiler})
            # The record of the binary names the fingerprint of the library that it was made against.
            lib = next(unit for unit in units.values() if unit.rmetas)
            self.assertEqual(len(lib.fingerprints()), 1)
            self.assertTrue(any(lib.fingerprints() <= {fingerprint for _, fingerprint in unit.used()}
                                for unit in units.values() if unit is not lib))
            found = clean.incremental(str(profile))
            self.assertTrue(found)
            self.assertEqual({clean.session_compiler(os.path.join(session, 'dep-graph.bin'))
                              for _, _, sessions in found for session in sessions}, {compiler})
            # The objects of an incremental session are hard links of the objects of one build. A platform whose
            # builds keep no object files, such as Linux with its default debug info, has no such links.
            objects = {clean.inode(path): unit.digest for unit in units.values() for path in unit.objects()}
            for _, _, sessions in found if objects else []:
                linked = {objects.get(clean.inode(os.path.join(session, name)))
                          for session in sessions for name in os.listdir(session) if name.endswith('.o')}
                self.assertEqual(len(linked), 1)
                self.assertNotIn(None, linked)
            # Age every file past the waiting time, so that only the proofs keep the build. The sources age too,
            # so that the build stays newer than them for cargo.
            when = time.time() - 3 * 3600
            for folder, names, files in os.walk(root):
                for name in names + files:
                    os.utime(os.path.join(folder, name), (when, when), follow_symlinks=False)
            before = sorted(str(path) for path in (root / 'target').rglob('*'))
            done = subprocess.run([sys.executable, script, 'cache', '--apply', '--json'], **run)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual([json.loads(line)['action'] for line in done.stdout.splitlines()], ['keep'])
            self.assertEqual(sorted(str(path) for path in (root / 'target').rglob('*')), before)
            again = subprocess.run(['cargo', 'build'], **run)
            self.assertNotIn('Compiling', again.stderr)


if __name__ == '__main__':
    unittest.main()
