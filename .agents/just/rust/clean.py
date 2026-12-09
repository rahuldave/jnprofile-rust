"""The cleanup of the rust profile: what cargo wrote for this project and no build can use again.

    python clean.py cache [--apply] [--json]
    python clean.py build [--apply] [--json] [--idle-days N] [--coverage] [--release] [--doc] [--package] [--all]

Both print a plan and remove nothing. --apply removes. --json prints one JSON object for each item, with part, path,
action, reason and result. An item to remove also has bytes, the space that it takes.

cache is the routine part, which just clean runs. It costs no build time, because it removes only what is proved
dead:

- a build of a compiler that is no longer installed. Each .rmeta file and each incremental session names the
  compiler that wrote it. The compilers that count are the active toolchain, every toolchain of rustup, the
  compiler of the variable RUSTC, and each compiler that built in this folder in the last 14 days;
- a build of a version of a registry crate that no Cargo.lock of the project has. The dep-info file of the build
  names the folder of its sources, which holds the version. The steps of the profile build with --locked;
- a build that was made against a dead build. The record of a build names the fingerprint of each build that it
  used, and cargo gives a build another hash when one of those changes, so no build uses the old one again;
- an incremental folder whose object files are hard links of the object files of dead builds only. A platform
  whose builds keep no object files, such as Linux with its default debug info, has no such links;
- the .profraw files outside the target folder that git ignores and that have the name that an instrumented binary
  gives with no setting, default_N_N_N.profraw. No step of the profile reads them;
- the scratch index files of an interrupted step in target/jnprofile-rust.

build is the explicit part, and each item names its cost. With no option it removes the incremental folders that a
newer one of the same crate has replaced and that no build wrote for --idle-days days of builds, and the old files
of target/tmp. --coverage, --release, --doc and --package remove those folders, and --all runs cargo clean.

A build is removed whole: its fingerprint, its files in deps and its build folder. Everything else stays: the
builds of an installed compiler and of the lock files, the coverage reports, the binaries, each folder that the
profile does not know, and each file whose header does not parse. The profile knows the profile folders of the
target folder, such as debug, and those of a cross target and of the coverage build.

Nothing is removed from a target folder outside the project, from one that git tracks a file in, through a symbolic
link, or while cargo holds the lock of the folder. Each item is decided and removed while the cleanup holds that
lock, so no build starts between the two.

Three limits. A build that ignores Cargo.lock, such as cargo install --path without --locked, or a tool that puts
another lock file in place for a run, can still use a version that no lock file has, and builds it again after a
cleanup. After a change of branch, the builds of the versions of the other branch count as dead once they are two
hours old. And a compiler that rustup does not have, such as one in a container, loses its builds when it has not
built here for 14 days.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import tomllib

# The work folder of the api tool, in the project.
API_WORK = Path('.jnprofile-rust')
# The seconds that a file must be idle before the routine cleanup removes it: the waiting time of just clean.
IDLE = 2 * 3600
# The days that every build of a compiler must be idle before the builds go for their compiler. rustup does not
# know each compiler: one in a container, or one of another package manager, can build into the same folder.
GONE_DAYS = 14
# A name that ends with the hash of a build, as cargo writes it: NAME-HASH and NAME-HASH.EXTENSION.
HASHED = re.compile(r'^(.+)-([0-9a-f]{16})(\..*)?$')
HASH = re.compile(r'^[0-9a-f]{16}$')
# The folder of the sources of a registry crate, NAME-VERSION, in a path of a dep-info file, after the home folder
# of cargo. A project can have folders registry/src of its own, so the home folder must come first.
REGISTRY = re.compile(r'/registry/src/[^/]+/([^/]+)/')
# The name that a binary built with -C instrument-coverage gives its coverage file when nothing names the file.
LOOSE = re.compile(r'^default_\d+_\d+_\d+\.profraw$')
# The folders of a target folder that hold no build of a profile, so the search for builds skips them.
NOT_BUILDS = {'doc', 'package', 'tmp', 'llvm-cov', 'jnprofile-rust', 'cargo-timings'}
# The entries of a target folder that the profile knows. Each other entry is named as kept.
KNOWN = NOT_BUILDS | {'debug', 'release', 'llvm-cov-target', 'CACHEDIR.TAG', '.rustc_info.json',
                      '.rustdoc_fingerprint.json'}


def size(path, seen=None):
    """The bytes on disk of PATH, a file or a folder, without following a symbolic link.

    SEEN is a set of the files with hard links that were counted, so that each counts once.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    if seen is not None and info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode):
        if (info.st_dev, info.st_ino) in seen:
            return 0
        seen.add((info.st_dev, info.st_ino))
    total = info.st_blocks * 512
    if stat.S_ISDIR(info.st_mode):
        try:
            with os.scandir(path) as entries:
                total += sum(size(entry.path, seen) for entry in entries)
        except OSError:
            pass
    return total


def inode(path):
    """The device and the number of the file PATH, which its hard links share, or None."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISREG(info.st_mode) else None


def newest(path):
    """The latest change time of PATH and of the entries in it, one level down, or 0 when it cannot be read."""
    try:
        times = [os.lstat(path).st_mtime]
        if os.path.isdir(path) and not os.path.islink(path):
            with os.scandir(path) as entries:
                times += [entry.stat(follow_symlinks=False).st_mtime for entry in entries]
        return max(times)
    except OSError:
        return 0.0


def real_dir(path):
    """True when PATH is a folder and not a symbolic link."""
    return os.path.isdir(path) and not os.path.islink(path)


def children(path):
    """The names in the folder PATH, sorted, or none when it cannot be read."""
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def entries(*parts):
    """The names in the folder of PARTS, joined, or none when it is not a real folder: nothing is read, and so
    nothing is removed, through a symbolic link."""
    path = os.path.join(*parts)
    return children(path) if real_dir(path) else []


def rmeta_compiler(path):
    """The compiler that wrote the .rmeta file PATH, as rustc -V prints it, or None when the header does not parse.

    The file starts with rust and a version of the format. Then come positions and, from rustc 1.100, a hash, so
    the place of the name differs by compiler. The name follows its length in one byte, and it is the first text
    rustc and a version number in the header.
    """
    try:
        with open(path, 'rb') as handle:
            head = handle.read(256)
    except OSError:
        return None
    at = head.find(b'rustc ')
    if not head.startswith(b'rust\0\0\0') or not 9 <= at <= 96:
        return None
    text = header_text(head[at:at + head[at - 1]], head[at - 1])
    return text if text and re.match(r'rustc \d+\.\d+\.\d+', text) else None


def session_compiler(path):
    """The compiler that wrote the file PATH of an incremental session, as rustc -V prints it, or None.

    The file starts with RSIC and two bytes of the format. Then comes the length of the version in one byte, and the
    version, which is the output of rustc -V without the word rustc.
    """
    try:
        with open(path, 'rb') as handle:
            head = handle.read(160)
    except OSError:
        return None
    if not head.startswith(b'RSIC') or len(head) < 8:
        return None
    text = header_text(head[7:7 + head[6]], head[6])
    return f'rustc {text}' if text and re.match(r'\d+\.\d+\.\d+', text) else None


def header_text(raw, length):
    """The bytes RAW of a header as text, or None when they are not LENGTH printable ASCII characters."""
    if length < 5 or len(raw) != length or any(byte < 32 or byte > 126 for byte in raw):
        return None
    return raw.decode('ascii')


def registry_folder(path):
    """The folder NAME-VERSION of the registry crate that the dep-info file PATH was built from, or None.

    Every source of the first rule must be in the same folder of the registry. A build of the project that includes
    a file of a registry crate has sources of its own too, so it gives None.
    """
    try:
        lines = Path(path).read_text(errors='replace').splitlines()
    except OSError:
        return None
    rule = next((line for line in lines if line.strip() and not line.startswith('#')), '')
    _, colon, sources = rule.partition(': ')
    names = re.split(r'(?<!\\) ', sources.strip()) if colon else []
    found = set()
    for name in names:
        home = next((home for home in cargo_homes() if name.startswith(home + os.sep)), None)
        match = REGISTRY.match(name[len(home):]) if home else None
        found.add(match.group(1) if match else None)
    return found.pop() if len(found) == 1 and None not in found else None


def cargo_homes():
    """The home folder of cargo, as it is named and as it is on disk: CARGO_HOME, else .cargo of the home folder."""
    home = os.environ.get('CARGO_HOME') or os.path.join(os.path.expanduser('~'), '.cargo')
    return {os.path.abspath(home), os.path.realpath(home)}


def locked_crates(root, skip=()):
    """The folders NAME-VERSION of the registry crates of every Cargo.lock in ROOT, or None when one does not parse.

    A workspace inside the project, with a lock file of its own, can build into the same target folder. So a
    version counts when any lock file of the project has it. The folders of SKIP, the target folders, are not read,
    and nor is a folder behind a symbolic link. But cargo package builds each package with the lock file of its
    copy in the folder package of a target folder, so those lock files count too.
    """
    found = set()
    files = [os.path.join(path, 'package', name, 'Cargo.lock') for path in skip
             for name in entries(path, 'package')]
    files = [file for file in files if os.path.isfile(file)]
    skip = {os.path.realpath(path) for path in skip}
    for folder, names, here in os.walk(root):
        names[:] = [name for name in names if name != '.git' and os.path.realpath(os.path.join(folder, name))
                    not in skip]
        if 'Cargo.lock' in here:
            files.append(os.path.join(folder, 'Cargo.lock'))
    if not os.path.isfile(os.path.join(root, 'Cargo.lock')):
        return None
    for file in files:
        try:
            lock = tomllib.loads(Path(file).read_text())
            found |= {f'{package["name"]}-{package["version"]}' for package in lock.get('package', [])
                      if str(package.get('source', '')).startswith(('registry+', 'sparse+'))}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
    return found


def compilers_in_use():
    """The compilers that can build this project, as rustc -V prints them, or none when they cannot all be named.

    They are the active toolchain of the folder and every toolchain that rustup has. A project can build with more
    than its active toolchain, such as cargo +1.95.0 test for the oldest version that it supports, so only a
    compiler that is no longer installed is gone. Without rustup, or when a toolchain gives no version, the set is
    empty, and no build is dead for its compiler.
    """
    def run(command):
        try:
            done = subprocess.run(command, capture_output=True, text=True, errors='replace')
        except OSError:
            return None
        return done.stdout if done.returncode == 0 else None

    def version(command):
        line = (run(command) or '').strip().splitlines()[:1]
        return line[0] if line and line[0].startswith('rustc ') else None

    listed = run(['rustup', 'toolchain', 'list'])
    names = [line.split()[0] for line in (listed or '').splitlines() if line.split()]
    found = [version(['rustc', '-V'])] + [version(['rustup', 'run', name, 'rustc', '-V']) for name in names]
    # The compiler that the variable RUSTC names builds too, with cargo.
    found += [version([os.environ['RUSTC'], '-V'])] if os.environ.get('RUSTC') else []
    return set() if listed is None or not names or None in found else set(found)


def triples():
    """The names of the targets of rustc, such as x86_64-unknown-linux-gnu: the folders of a cross build."""
    try:
        done = subprocess.run(['rustc', '--print', 'target-list'], capture_output=True, text=True, errors='replace')
    except OSError:
        return set()
    return set(done.stdout.split()) if done.returncode == 0 else set()


class Unit:
    """One build of cargo in a profile folder: a hash, and every file and folder that carries it."""

    def __init__(self, name, digest):
        self.name, self.digest = name, digest
        self.paths, self.records, self.rmetas, self.dep_infos = [], [], [], []
        self.stamp = None

    def add(self, path):
        """Add the file or folder PATH of the old layout, and note the files that prove something."""
        self.paths.append(path)
        if path.endswith('.rmeta'):
            self.rmetas.append(path)
        elif path.endswith('.d'):
            self.dep_infos.append(path)

    def add_folder(self, path, fingerprint=None):
        """Add the folder PATH. FINGERPRINT is the folder of its records, and files of PATH can be the proofs."""
        self.paths.append(path)
        if fingerprint:
            self.stamp = fingerprint
            self.records += [os.path.join(fingerprint, name) for name in entries(fingerprint)
                             if name.endswith('.json')]

    def compiler_ids(self):
        """The values of the key rustc of the records: the hash that cargo gives the compiler of the build."""
        found = set()
        for record in self.records:
            try:
                found.add(json.loads(Path(record).read_text())['rustc'])
            except (OSError, ValueError, KeyError, TypeError):
                found.add(None)
        return found

    def fingerprints(self):
        """The fingerprints of the unit: the text of the file beside each record, X for X.json."""
        found = set()
        for record in self.records:
            try:
                text = Path(record[:-len('.json')]).read_text().strip()
            except OSError:
                continue
            if HASH.match(text):
                found.add(text)
        return found

    def used(self):
        """The builds that the unit was made against: the name and the fingerprint of each, as its file has it.

        A record has the key deps, a list of lists. The second entry is the name, and the fourth is the fingerprint
        as a number, which cargo writes to the file as the hex of its bytes, the lowest first.
        """
        found = set()
        for record in self.records:
            try:
                deps = json.loads(Path(record).read_text()).get('deps', [])
            except (OSError, ValueError, AttributeError):
                continue
            for dep in deps if isinstance(deps, list) else []:
                if (isinstance(dep, list) and len(dep) >= 4 and isinstance(dep[3], int)
                        and not isinstance(dep[3], bool) and 0 <= dep[3] < 2 ** 64):
                    found.add((str(dep[1]), dep[3].to_bytes(8, 'little').hex()))
        return found

    def objects(self):
        """The object files of the unit, in deps or in its folder out."""
        found = [path for path in self.paths if path.endswith('.o')]
        for path in self.paths:
            out = os.path.join(path, 'out')
            found += [os.path.join(out, name) for name in entries(out) if name.endswith('.o')]
        return found

    def linked(self):
        """True when a path of the unit, or an entry of one of its folders, is a symbolic link."""
        return any(has_link(path) for path in self.paths)


def units_of(profile):
    """The builds in the profile folder PROFILE, in both layouts of cargo, by hash.

    The old layout has .fingerprint/NAME-HASH, deps/NAME-HASH.*, examples/NAME-HASH.* and build/NAME-HASH. The
    layout of cargo 1.100 has one folder for a build, build/PACKAGE/HASH, with the folders fingerprint, out and
    run. One profile folder can hold both.
    """
    units = {}

    def unit(name, digest):
        return units.setdefault(digest, Unit(name, digest))

    for name in entries(profile, '.fingerprint'):
        match, path = HASHED.match(name), os.path.join(profile, '.fingerprint', name)
        if match and not match.group(3) and real_dir(path):
            unit(match.group(1), match.group(2)).add_folder(path, path)
    for folder in ('deps', 'examples'):
        for name in entries(profile, folder):
            match = HASHED.match(name)
            if match:
                unit(match.group(1), match.group(2)).add(os.path.join(profile, folder, name))
    for name in entries(profile, 'build'):
        path = os.path.join(profile, 'build', name)
        inner = children(path)
        if not real_dir(path):
            continue
        if inner and all(HASH.match(digest) and real_dir(os.path.join(path, digest)) for digest in inner):
            for digest in inner:
                folder = os.path.join(path, digest)
                found = unit(name, digest)
                found.add_folder(folder, os.path.join(folder, 'fingerprint'))
                for file in entries(folder, 'out'):
                    if file.endswith('.rmeta'):
                        found.rmetas.append(os.path.join(folder, 'out', file))
                    elif file.endswith('.d'):
                        found.dep_infos.append(os.path.join(folder, 'out', file))
            continue
        match = HASHED.match(name)
        if match and not match.group(3):
            found = unit(match.group(1), match.group(2))
            found.add_folder(path)
            found.dep_infos += [os.path.join(path, file) for file in inner if file.endswith('.d')]
    return units


def profiles_of(root, cross):
    """The profile folders of the target folder ROOT that the profile knows, each with a lock file of cargo.

    They are the folders of ROOT, such as debug, those of a cross target of CROSS, the names of the targets of
    rustc, and the same two kinds in llvm-cov-target, the build of coverage. A build folder of its own has only the
    lock file .cargo-build-lock. Another folder with builds, such as that of cargo --target-dir target/tool, belongs
    to a tool that the profile does not know, so it is not searched.
    """
    def profile(path):
        return real_dir(path) and any(os.path.isfile(os.path.join(path, name))
                                      for name in ('.cargo-lock', '.cargo-build-lock'))

    found = []
    for base in (root, os.path.join(root, 'llvm-cov-target')):
        for name in children(base) if real_dir(base) else []:
            path = os.path.join(base, name)
            if name in NOT_BUILDS or name == 'llvm-cov-target':
                continue
            if profile(path):
                found.append(path)
            elif name in cross and real_dir(path):
                found += [os.path.join(path, inner) for inner in children(path)
                          if profile(os.path.join(path, inner))]
    return found


class Lock:
    """The locks of cargo on a profile folder, taken without waiting. held is False while cargo builds there."""

    def __init__(self, profile):
        self.handles, self.held = [], True
        for name in ('.cargo-lock', '.cargo-build-lock'):
            path = os.path.join(profile, name)
            if not os.path.isfile(path) or os.path.islink(path):
                continue
            try:
                handle = open(path, 'rb')
                self.handles.append(handle)
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.held = False
                break
        if not self.held:
            self.release()

    def release(self):
        """Give the locks back."""
        for handle in self.handles:
            handle.close()
        self.handles = []


class Plan:
    """The items of a cleanup, each printed as it is decided, and removed at once with --apply."""

    def __init__(self, args):
        self.args, self.failed, self.count, self.bytes, self.seen = args, False, 0, 0, set()
        self.cwd = os.path.realpath('.')

    def shown(self, path):
        """PATH from the project folder when it is inside, else whole."""
        try:
            return os.path.relpath(path, self.cwd) if os.path.commonpath([self.cwd, os.path.realpath(
                os.path.dirname(path))]) == self.cwd else str(path)
        except ValueError:
            return str(path)

    def emit(self, item):
        """Print ITEM as a JSON line, or as RESULT PATH: REASON."""
        if self.args.json:
            print(json.dumps(item, ensure_ascii=True), flush=True)
        else:
            print(f'{item["result"]} {item["path"]}: {item["reason"]}', flush=True)

    def keep(self, path, reason):
        """Name PATH as kept, with the REASON."""
        self.emit({'part': 'rust', 'path': self.shown(path), 'action': 'keep', 'reason': reason, 'result': 'kept'})

    def remove(self, paths, reason, shown=None, command=None):
        """Plan the removal of PATHS as one item, and remove them with --apply. COMMAND removes them when given."""
        item = {'part': 'rust', 'path': shown or self.shown(paths[0]), 'action': 'remove', 'reason': reason,
                'bytes': sum(size(path, self.seen) for path in paths), 'result': 'planned'}
        if self.args.apply:
            item['result'] = 'removed'
            try:
                if command:
                    if subprocess.run(command, stdout=sys.stderr).returncode:
                        raise OSError(f'{" ".join(command)} failed')
                for path in [] if command else paths:
                    if os.path.islink(path) or not os.path.isdir(path):
                        os.unlink(path)
                    else:
                        shutil.rmtree(path)
            except FileNotFoundError:
                pass
            except OSError as error:
                item['result'], item['reason'], self.failed = 'failed', f'{reason}; {error}', True
        if item['result'] != 'failed':
            self.count, self.bytes = self.count + 1, self.bytes + item['bytes']
        self.emit(item)


def tracked(path):
    """True when git tracks a file in PATH, or when git cannot say."""
    try:
        done = subprocess.run(['git', 'ls-files', '-z', '--', str(path)], capture_output=True)
    except OSError:
        return False
    if done.returncode:
        # Outside a git repository nothing is tracked. Another failure gives no answer, so the folder stays.
        return b'not a git repository' not in done.stderr
    return bool(done.stdout)


def target_roots(plan, meta):
    """The target folder and the build folder of the metadata META that the cleanup may work in.

    Each must be a folder that cargo made, inside the project, not a symbolic link, with no file that git tracks.
    Another project can share a folder outside the project, and the cleanup of this one would cool its build.
    """
    project = os.path.realpath(meta['workspace_root'])
    roots, seen = [], []
    for key in ('target_directory', 'build_directory'):
        path = meta.get(key)
        if not path or path in seen or not os.path.lexists(path):
            continue
        seen.append(path)
        real = os.path.realpath(path)
        inside = os.path.commonpath([project, real]) == project and real != project
        if os.path.islink(path) or not inside:
            plan.keep(path, 'the target folder is outside the project or behind a symbolic link, and another '
                            'project can share it')
        elif not os.path.isfile(os.path.join(path, 'CACHEDIR.TAG')):
            plan.keep(path, 'no CACHEDIR.TAG, so cargo did not make this folder')
        elif tracked(path):
            plan.keep(path, 'git tracks a file in this folder')
        else:
            roots.append(path)
    return roots, seen


def makers(unit, compiler_of):
    """The compilers that built UNIT, from its .rmeta files, else from its records. None stands for an unknown one."""
    return {rmeta_compiler(path) for path in unit.rmetas} or {compiler_of.get(value)
                                                              for value in unit.compiler_ids()}


def dead_reason(unit, compiler_of, in_use, locked):
    """Why no build can use UNIT again, or None when that is not proved."""
    made_by = makers(unit, compiler_of)
    if in_use and made_by and None not in made_by and not made_by & in_use:
        return f'built by {", ".join(sorted(made_by))}, which is no longer installed'
    crates = {registry_folder(path) for path in unit.dep_infos}
    if locked is not None and len(crates) == 1 and None not in crates and not crates & locked:
        return f'{crates.pop()} is in no Cargo.lock of the project'
    return None


def clean_units(plan, roots, in_use, locked):
    """Remove the dead builds and the dead incremental folders of each profile folder of ROOTS.

    The locks of every profile folder are held from the first read to the last removal, because a build of one
    folder can use a build of another: a cross build uses the build scripts of the host folder.
    """
    cross = triples()
    profiles = [profile for root in roots for profile in profiles_of(root, cross)]
    locks = {profile: Lock(profile) for profile in profiles}
    try:
        for profile in profiles:
            if not locks[profile].held:
                plan.keep(profile, 'cargo is building in this folder')
        # A folder where cargo builds is not read, and it can hold the newest builds of a compiler. So with such a
        # folder, no build goes for its compiler.
        if not all(lock.held for lock in locks.values()):
            in_use = set()
        profiles = [profile for profile in profiles if locks[profile].held]
        units = {profile: units_of(profile) for profile in profiles}
        every = [unit for profile in profiles for unit in units[profile].values()]
        # The hash that cargo gives a compiler, from each build that has both a record and a .rmeta file.
        seen = {}
        for unit in every:
            for value in unit.compiler_ids() - {None}:
                seen.setdefault(value, set()).update(rmeta_compiler(path) for path in unit.rmetas)
        compiler_of = {value: next(iter(names)) for value, names in seen.items()
                       if len(names) == 1 and None not in names}
        # A compiler that built in the last GONE_DAYS days is in use, also when rustup does not have it.
        now = time.time()
        sessions = [(session_compiler(os.path.join(session, 'dep-graph.bin')), newest(session))
                    for profile in profiles for _, _, found in incremental(profile) for session in found]
        builds = [(name, newest(unit.stamp) if unit.stamp else 0) for unit in every
                  for name in makers(unit, compiler_of)]
        in_use = in_use and in_use | {name for name, when in sessions + builds
                                      if name and now - when < GONE_DAYS * 86400}
        dead = {}
        for unit in every:
            reason = dead_reason(unit, compiler_of, in_use, locked)
            if reason:
                dead[id(unit)] = reason
        # A build that was made against a dead build is dead too. A fingerprint that a live build also has proves
        # nothing.
        owners = {}
        for unit in every:
            for fingerprint in unit.fingerprints():
                owners.setdefault(fingerprint, []).append(unit)
        used = {id(unit): unit.used() for unit in every}
        found = True
        while found:
            found = False
            for unit in every:
                if id(unit) in dead:
                    continue
                for name, fingerprint in sorted(used[id(unit)]):
                    made = owners.get(fingerprint, [])
                    if made and all(id(other) in dead for other in made):
                        dead[id(unit)] = f'built against a dead build of {name} ({dead[id(made[0])]})'
                        found = True
                        break
        for profile in profiles:
            kept = 0
            objects = {}
            for unit in units[profile].values():
                for path in unit.objects():
                    objects.setdefault(inode(path), set()).add(id(unit))
            objects.pop(None, None)
            for unit in sorted(units[profile].values(), key=lambda unit: (unit.name, unit.digest)):
                idle = now - max([newest(unit.stamp)] if unit.stamp else [newest(path) for path in unit.paths])
                if id(unit) in dead and idle >= IDLE and not unit.linked():
                    plan.remove(unit.paths, f'{unit.name}: {dead[id(unit)]}. No build reads it again')
                else:
                    kept += 1
            for folder, name, sessions in incremental(profile):
                made_by = {session_compiler(os.path.join(session, 'dep-graph.bin')) for session in sessions}
                builds = set()
                for session in sessions:
                    for file in children(session):
                        if file.endswith('.o'):
                            builds |= objects.get(inode(os.path.join(session, file)), {None})
                if now - max(newest(session) for session in sessions) < IDLE or has_link(folder):
                    kept += 1
                elif in_use and made_by and None not in made_by and not made_by & in_use:
                    plan.remove([folder], f'{name}: incremental build of {", ".join(sorted(made_by))}, which is '
                                          'no longer installed. No build reads it again')
                elif builds and all(build in dead for build in builds):
                    plan.remove([folder], f'{name}: the incremental data of dead builds only. No build reads it '
                                          'again')
                else:
                    kept += 1
            plan.keep(profile, f'{kept} builds of an installed compiler and of the lock files, or with no proof '
                               'against them')
    finally:
        for lock in locks.values():
            lock.release()


def has_link(folder):
    """True when FOLDER or an entry in it, at any depth, is a symbolic link."""
    return os.path.islink(folder) or any(
        os.path.islink(os.path.join(at, name)) for at, names, files in os.walk(folder) for name in names + files)


def incremental(profile):
    """Each incremental folder of PROFILE with a session: its path, the name of its crate, and its session folders."""
    found = []
    base = os.path.join(profile, 'incremental')
    for name in entries(base):
        folder = os.path.join(base, name)
        sessions = [os.path.join(folder, session) for session in children(folder)
                    if session.startswith('s-') and real_dir(os.path.join(folder, session))]
        if real_dir(folder) and sessions and '-' in name:
            found.append((folder, name.rpartition('-')[0], sessions))
    return found


def clean_loose(plan, roots, folders_of_cargo):
    """Remove the idle .profraw files outside the target folders that git ignores, by folder, and the scratch index
    files of an interrupted step.

    Only a file named default_N_N_N.profraw goes: the name that a binary built with -C instrument-coverage gives
    when nothing names the file. A file with another name, such as one of a profile-guided build, belongs to the
    user. FOLDERS_OF_CARGO are the target and build folders, also those that the cleanup may not work in.
    """
    now = time.time()
    try:
        done = subprocess.run(['git', 'ls-files', '-z', '--others', '--ignored', '--exclude-standard', '--',
                               ':(glob)**/*.profraw'], capture_output=True)
        names = done.stdout.decode(errors='surrogateescape').split('\0') if done.returncode == 0 else []
    except OSError:
        names = []
    inside = [os.path.realpath(root) + os.sep for root in folders_of_cargo]
    folders = {}
    for name in filter(None, names):
        try:
            info = os.lstat(name)
        except OSError:
            continue
        full = os.path.join(os.path.realpath(os.path.dirname(name) or '.'), os.path.basename(name))
        if (stat.S_ISREG(info.st_mode) and now - info.st_mtime >= IDLE and full.startswith(plan.cwd + os.sep)
                and LOOSE.match(os.path.basename(name))
                and not any(full.startswith(root) for root in inside)
                and os.sep + 'target' + os.sep not in full[len(plan.cwd):]):
            folders.setdefault(os.path.dirname(name), []).append(name)
    for folder, files in sorted(folders.items()):
        plan.remove(files, f'{len(files)} coverage files that an instrumented binary left, and no step reads',
                    shown=os.path.join(folder, '*.profraw'))
    for root in roots:
        work = os.path.join(root, 'jnprofile-rust')
        for name in children(work) if real_dir(work) else []:
            path = os.path.join(work, name)
            if name.endswith('.index') and os.path.isfile(path) and not os.path.islink(path) \
                    and now - newest(path) >= IDLE:
                plan.remove([path], 'the scratch index of a step that was interrupted')


def clean_superseded(plan, profiles, days):
    """Remove each incremental folder of PROFILES that a newer one of the same crate replaced, and that no build
    wrote in the DAYS days before the newest build of its profile folder. The caller holds the locks of cargo."""
    for profile in profiles:
        found = [(folder, name, max(newest(session) for session in sessions))
                 for folder, name, sessions in incremental(profile)]
        latest = {}
        for _, name, when in found:
            latest[name] = max(latest.get(name, 0), when)
        last_build = max(latest.values(), default=0)
        for folder, name, when in found:
            if when < latest[name] and when < last_build - days * 86400 and not has_link(folder):
                plan.remove([folder], f'{name}: a newer incremental build replaced it, and no build wrote it in '
                                      f'{days:g} days of builds. If a build still wants it, that one build of '
                                      f'{name} is slower')


def clean_folder(plan, root, name, reason, entries=False):
    """Remove the folder NAME of the target folder ROOT, or with ENTRIES its idle entries. The caller holds the
    locks of cargo."""
    path = os.path.join(root, name)
    if not real_dir(path):
        return
    if entries:
        for entry in children(path):
            if time.time() - newest(os.path.join(path, entry)) >= IDLE:
                plan.remove([os.path.join(path, entry)], reason)
    else:
        plan.remove([path], reason)


def clean_build(plan, args, roots, whole):
    """Run the part build: the removals that ARGS asks for in the target folders ROOTS.

    It holds the lock of cargo on every profile folder from the first read to the last removal. cargo doc and the
    build of cargo package write in folders with no lock of their own, under the lock of a profile folder. So while
    cargo holds one lock, the part changes nothing. cargo holds no lock while tests run, or while cargo package
    packs and unpacks its files, so the part cannot see those.
    """
    cross = triples()
    profiles = [profile for root in roots for profile in profiles_of(root, cross)]
    locks = [Lock(profile) for profile in profiles]
    try:
        busy = [profile for profile, lock in zip(profiles, locks) if not lock.held]
        for profile in busy:
            plan.keep(profile, 'cargo is building in this folder, so nothing is removed')
        if busy or not whole:
            return
        if args.all:
            # cargo clean removes the target folder and the build folder, so both must have passed.
            if roots:
                plan.remove(roots, 'every build of the project. The next build compiles every crate again',
                            command=['cargo', 'clean'])
            return
        clean_superseded(plan, profiles, args.idle_days)
        for root in roots:
            clean_folder(plan, root, 'tmp', 'a file that a test left in the scratch folder of cargo', entries=True)
            if args.coverage:
                clean_folder(plan, root, 'llvm-cov-target',
                             'the coverage build. The next just test builds every crate again with coverage')
            if args.release:
                clean_folder(plan, root, 'release',
                             'the release build and its binaries. The next cargo build --release builds every '
                             'crate again')
            if args.doc:
                clean_folder(plan, root, 'doc', 'the built docs. cargo doc builds them again')
            if args.package:
                clean_folder(plan, root, 'package', 'the files of cargo package. cargo package makes them again')
            for name in children(root):
                path = os.path.join(root, name)
                if name not in KNOWN and path not in profiles and not (name in cross and real_dir(path)):
                    plan.keep(path, 'not a folder that the profile knows')
        if args.doc and real_dir(API_WORK) and ignored(API_WORK):
            plan.remove([str(API_WORK)], 'the files of api-check. The next just api-check makes them again')
    finally:
        for lock in locks:
            lock.release()


def ignored(path):
    """True when git ignores PATH and tracks no file in it."""
    try:
        return subprocess.run(['git', 'check-ignore', '-q', '--', str(path)]).returncode == 0 and not tracked(path)
    except OSError:
        return False


def main(argv):
    """Run the part cache or build of ARGV, and return 0, or 1 when a removal failed, or 2 on a setup error."""
    parser = argparse.ArgumentParser(prog='clean.py', description='The cleanup of the rust profile.')
    parts = parser.add_subparsers(dest='part', required=True)
    for name in ('cache', 'build'):
        part = parts.add_parser(name)
        part.add_argument('--apply', action='store_true', help='remove the items; without it, print the plan')
        part.add_argument('--json', action='store_true', help='print one JSON object for each item')
        if name == 'build':
            part.add_argument('--idle-days', type=float, default=14, metavar='N',
                              help='the days of builds that a replaced incremental folder must be idle (14)')
            part.add_argument('--coverage', action='store_true', help='remove the coverage build')
            part.add_argument('--release', action='store_true', help='remove the release build and its binaries')
            part.add_argument('--doc', action='store_true', help='remove the built docs and the files of api-check')
            part.add_argument('--package', action='store_true', help='remove the files of cargo package')
            part.add_argument('--all', action='store_true', help='run cargo clean')
    args = parser.parse_args(argv)
    if args.part == 'build' and (args.idle_days != args.idle_days or args.idle_days < 0):
        parser.error('--idle-days takes a number of days, 0 or more')
    try:
        done = subprocess.run(['cargo', 'metadata', '--no-deps', '--format-version', '1'], capture_output=True,
                              text=True)
    except OSError as error:
        print(f'clean: cannot run cargo: {error}', file=sys.stderr)
        return 2
    if done.returncode:
        sys.stderr.write(done.stderr)
        return 2
    meta = json.loads(done.stdout)
    plan = Plan(args)
    roots, seen = target_roots(plan, meta)
    whole = len(roots) == len(seen)
    if args.part == 'cache':
        # With a target or build folder that the cleanup may not work in, it changes nothing: the builds of one
        # folder use those of the other.
        if whole:
            clean_units(plan, roots, compilers_in_use(), locked_crates(meta['workspace_root'], seen))
            clean_loose(plan, roots, seen)
    else:
        clean_build(plan, args, roots, whole)
    if not args.json:
        verb = 'Removed' if args.apply else 'Would remove'
        print(f'{verb} {plan.count} items, {plan.bytes / 2 ** 20:.1f} MiB.' if plan.count
              else 'Nothing to remove.')
    return int(plan.failed)


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
