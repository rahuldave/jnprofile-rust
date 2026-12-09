---
title: The tools
---

Each tool of the profile brings its recipes. No tool adds a crate to `Cargo.toml`. The tools use `cargo`, `uv`, and the programs that the key `programs` of `profile.json` names. The installer installs each of those with rustup or cargo.

The recipes have no shebang line, so each line of a recipe runs through the shell of its module, `.agents/just/rust.just`. When that module sets `jlog` as its shell, the run log has each line. A `set shell` in the root Justfile does not reach the recipes of a module.

The steps run cargo with `--locked`, so a step never makes or changes `Cargo.lock`. Run `just setup` to make the file or to bring it up to date, and commit it. The steps also run with `--all-features`, so the code behind each feature counts. Code behind a feature that cannot be on together with another feature, or code for another platform, such as `#[cfg(windows)]` on macOS, does not count.

## The base

Every project of the profile gets the base, even a project with no tool.

| Recipe | What it does |
|---|---|
| `just setup` | Downloads every dependency with `cargo fetch`, and makes or updates `Cargo.lock` |
| `just build` | Builds every package of the workspace. Extra arguments go to cargo: `just build --release` |
| `just rust::quick` | Runs the quick checks of a fix round, with no coverage: `fmt-check`, `lint`, `typecheck`, and the unit tests with a plain `cargo test`. The tests take the same targets as `just test`, so a project with only a binary works. Each check runs only when its tool is installed, which means the module of the profile has its recipe. The installer copies every recipe file, so a file alone does not show a tool. The first check that fails stops the rest. Extra arguments go to `cargo test`. Arguments that choose packages or targets, such as `-p core` or `--test api`, take the place of the targets: `just rust::quick -p core`. The installer also gives the project `just quick`, which runs it in each profile that has it. It is not a step of `just check`, so run `just check` once on the final tree |
| `just install-bin [BIN...] [-- ARG...]` | Builds the release binaries with `cargo install --locked --force --path`. It puts them in the folder `bin` of `CARGO_INSTALL_ROOT`, else of `CARGO_HOME`, else of `~/.cargo`. It passes that folder to cargo as `--root`, so an `install.root` in the cargo config does not apply, and the binaries and their copies stay in one folder. Each `ARG` after `--` goes to `cargo install`. With no `BIN`, it takes every binary of the package of the root `Cargo.toml`, else of the only package with binaries. Before it replaces a binary, it copies the old one to `NAME-VERSION`, with the version that `cargo install` recorded. Once the build passes, it removes the copy that it made the time before, so one old binary stays. It lists its copies in `.jnprofile-rust-install-bin.json` in the install root, and it removes no other file. It makes no copy when the recorded version is that of `Cargo.toml`, when `cargo install` recorded no version, or when a file that it did not make has the name of the copy. A failed build keeps the binary and the old copy. It builds the working tree, warns when the tree has changes, and uses the release build in `target/` again. It is not a step of `just check` |
| `just version` | Prints the version of the project, `X.Y.Z`, from `[package]` or `[workspace.package]` of the root `Cargo.toml`, for the release tag. It prints nothing when there is none. It exits with 2 when the file cannot be read, or when the version is not semver. It is not a step of `just check` |

The base adds `/target/` and `*.profraw` to `.gitignore`, and `/target/` to `.worktreedisposable`. The leading `/` keeps a module folder such as `src/target/` in git. That file lists the ignored files that a command can make again. Every report of a step goes to `target/`, so a step leaves no file that git sees.

## toml

`toml` is not a default tool. Install it with `just install toml`. It needs `taplo` and `cargo-sort`, and the installer installs both with `cargo +stable install --locked`.

| Recipe | What it does |
|---|---|
| `just toml-fmt` | Sorts the tables of each `Cargo.toml` of the workspace with `cargo sort --workspace --no-format`, then formats the TOML files with `taplo fmt` |
| `just toml-check` | Checks both, and changes no file |

`toml-check` is not a step of the commit gates. So `just verify` runs it, and `just check` and the commit gate do not. A CI job that wants it runs `just rust toml-check`.

`cargo-sort` reads its config `tomlfmt.toml` from the top of the project. When that file is missing and `.config/tomlfmt.toml` exists, the recipe passes that file with `--config`. taplo gets only the TOML files that git tracks or does not ignore, so it never reads `target/`. cargo-sort only sorts, because its format of arrays differs from that of taplo.

## lint

| Recipe | What it does |
|---|---|
| `just fmt` | Formats the code of every package with `cargo fmt --all` |
| `just fmt-check` | Checks the format with `cargo fmt --all --check`, and changes no file |
| `just lint` | Runs `cargo clippy --workspace --all-targets --all-features --locked -- -D warnings`. Extra arguments go to cargo: `just lint -p app` |

## typecheck

| Recipe | What it does |
|---|---|
| `just typecheck` | Checks the types of the code and the tests with `cargo check --workspace --all-targets --all-features --locked` |

## test

| Recipe | What it does |
|---|---|
| `just test` | Runs the unit tests, those of the libraries and the binaries, with `cargo llvm-cov test`. It writes the coverage to `target/llvm-cov/test.lcov`. Extra arguments go to cargo llvm-cov test, so `just test parse` runs the unit tests whose names hold `parse` |
| `just coverage-check` | Fails on each changed line of code that no test runs. A line that `test` or `integration` runs passes. It runs each of them first, unless it wrote its report in the same run |
| `just test-paths [PATH...]` | Runs the tests of some files in the folder `tests`, with `cargo test` and without coverage |

`cargo llvm-cov` writes the coverage as an LCOV file, a text format that lists how often each line ran. `diff-cover` is a Python program that compares such a file with the diff of git.

`coverage-check` runs `diff-cover` against `HEAD`, with a limit of 100%. The diff holds the staged, the unstaged and the untracked changes.

In CI, a checkout has no such change, so against `HEAD` the step would check no line. When `CI` is set, the step counts the changes against a base commit. With the prose role, the base is that of `api-prose-check`, from `base_commit` of its `prose_gate.py`, so both steps check the same changes. That base covers each commit of a push to the default branch, and each commit of a branch. With no prose role, these rules hold:

- **On a pull request,** the base is the merge base of `HEAD` and `origin/GITHUB_BASE_REF`, the branch that the pull request targets. So only the lines of the pull request count.
- **On another event, such as a push,** the base is the first parent of `HEAD`. For a merge commit, the lines of the merged branch count once more. With no parent, `HEAD` is a first commit, and each line must run.
- **On `pull_request_target`,** the checkout is the base branch, so the step fails with exit code 2.

A shallow clone, or one that lacks the base, fails the step with exit code 2, so check out the history, as with `fetch-depth: 0` of `actions/checkout`. In CI, the step reads `coverage-exclude.txt` and `generated.txt` from the base, so a change cannot exempt its own code.

An untracked path that is not a file, such as a link to a folder, does not count. The jnterfaces installer makes such a link, `.claude/skills/rust-profile`. `diff-cover` cannot read it, so the step leaves it out.

Such a path whose name holds a `\` stops the step. `diff-cover` reads each `\` as a `/`, so to leave out that path it would leave out other files too. Rename it, remove it or add it to `.gitignore`.

The step merges the report of `test` and that of `integration` into one report, and gives it to `diff-cover`. A line that one of them runs passes. A line that one report measures and no report runs fails, also when the other report does not measure it, as for code under `#[cfg(not(test))]`. It reads each report only for the same run ID and the same worktree tree.

The build of the coverage run stays warm between checks. Cargo compiles again only what the change needs:

- Before each run, the step removes the `.profraw` files of the last run. So a count from an old run, such as that of a deleted test, never counts.
- The step cleans each workspace package that holds a changed Rust file, so the compiler runs on that file and gives its module evidence. It also cleans each workspace package that depends on such a package. A test binary holds the code of each package that it depends on. The step `test` does not build the integration tests again. Their old binaries would keep the old code, and `llvm-cov` could take their counts for the new lines. The dependencies come from the resolved graph of `cargo metadata`, so a path crate outside the workspace and a `[patch]` count too. The others stay as they are.
- A crate outside those packages may compile a changed file, through `#[path]` or `include!`. Its dep-info file, which `rustc` writes beside the build, then lists the file, and the step cleans the whole workspace. A changed file that is not Rust code, but that a dep-info file lists, cleans the whole workspace too. So does a failed `cargo metadata`.
- The step cleans the whole workspace on the first run, with no parent commit, and when the fingerprint of the build changes. The fingerprint holds these:
  - the versions of `rustc` and `cargo llvm-cov`;
  - each variable whose name starts with `CARGO` or `RUST`;
  - each `Cargo.toml` and `Cargo.lock`, `rust-toolchain` and the cargo config. A change of one can give each test binary a new name, and the old binary would stay beside the new one. Its lines would then count as lines that no test runs.
- A build may have a folder of its own, from `build.build-dir`, `CARGO_LLVM_COV_TARGET_DIR` or `CARGO_LLVM_COV_BUILD_DIR`. Then the step cleans the whole workspace on each run.
- A full clean also removes the builds of each workspace package in both layouts of cargo, `deps` and `build/PACKAGE/HASH`. cargo 1.95 puts a test binary in `deps`, and a newer cargo puts it in `build`. `cargo llvm-cov clean` cleans only its own layout, so after a change of the toolchain the old test binaries would stay. `llvm-cov` would read them too, and their lines, of an older build, would count as lines that no test runs, also lines that are now comments.
- The dependency builds stay in each case.

The step saves the fingerprint in `target/llvm-cov-target` after a run passes, with the commit of HEAD. A failed run leaves no fingerprint, and the next run cleans the whole workspace. So does a run with extra arguments, such as `--config`.

The changed files are those against the saved commit, not against HEAD. A cache of CI or a copy of `target/` in a new worktree may bring a build of an older commit. Then each package that a commit since then changed is cleaned too. A clone that does not have the saved commit, such as a shallow clone of CI, cleans the whole workspace.

On the first commit of a repository, `diff-cover` has no parent to compare with. Then the step checks each line of the merged report, and it names each line that no test runs.

The report of `integration` counts only when `integration` is in the steps of `just check`. The installer of jnterfaces writes those steps into the key `steps` of `.agents/stack.json`. The setup answer that runs `integration` only in `just verify` takes it out of that list. Then a line that only an integration test runs fails `coverage-check`. Give it a unit test, or exclude its file. With no `.agents/stack.json`, the report counts, as the spec says by default.

`diff-cover` runs from the top of the git repository, as the paths of `git diff` are relative to it. So a project in a subfolder of its repository is checked too. A changed file outside the project counts when the report holds it, as a file that a `#[path]` attribute pulls in from a sibling folder. The two lists cannot exempt such a file, since their paths are those of the project.

`diff-cover` counts only the files that are in the report. `cargo llvm-cov` leaves out a file that no test target compiles, such as a file that no `mod` line names, or a file in `examples/`. It also leaves out each file in a folder named `tests`, `examples` or `benches`, at any depth, for example `src/tests/mod.rs`.

So `coverage-check` also fails on each changed `.rs` file that is not in the report. The exceptions are the files in the folder `tests`, `benches` or `examples` of a package, the files of the two lists, and files that pass the declaration check below. An example is a program with a `main` that no test runs. `typecheck` and `lint` build it, and the code that it calls is in `src`, which counts. On the first commit, the step checks only the files in the reports. The build script `build.rs` is in the report.

The declaration check parses the whole current file with tree-sitter 0.25.2 and its Rust grammar 0.24.0. It accepts imports, modules and type declarations, including empty files. It rejects handwritten functions, impls, initializers, macros, syntax errors and unknown syntax or attributes. It accepts only the exact `#[cfg(test)]` marker on modules and imports, and `#[allow(unused_imports)]` on imports. Parser or file errors retain the missing-file failure.

The step also needs module evidence from a successful compiler call in the current test run. It records fresh compiler dependencies with source hashes. A module path from that compiler target must reach the file. The path may use plain module declarations or exact `#[cfg(test)]` module declarations when the compiler call has `--test`. Other conditional or attributed module paths and files read only as data do not qualify.

A pre-existing compiler wrapper still runs, but cannot supply module evidence because it may return cached output. The run, worktree and source hashes must still match. Each accepted absent file prints its category and module evidence; it has no authored executable source to measure. An LCOV record with a zero count still fails under the usual rules.

Known Clap derives (`Args`, `Subcommand`, `ValueEnum`, `Parser`) and built-in derives may qualify. The check resolves explicit Clap imports and rejects shadowed or unknown derives. Known helper attributes accept literals, named paths, literal lists and ranges; calls, closures, blocks and macros fail. A named parser callback keeps its own coverage obligation in its source file. Generated parser behavior still needs tests and macro review.

The known derives also include `serde::Deserialize`, `serde::Serialize` and `getset::Getters`, with unambiguous explicit imports or aliases. `#[serde(default)]` qualifies only on a struct with the known Deserialize derive; `#[get = "pub"]` qualifies only on a field of a struct with the known Getters derive. Other Serde and getset helpers, including configured callbacks, retain the failure. On an enum, the exact inert lint attribute `#[allow(clippy::enum_variant_names)]` qualifies. Unknown, shadowed or ambiguous names retain the failure, and generated serialization and getter behavior still needs tests.

LLVM counts the code of a `macro_rules!` macro at the line that calls the macro. So a branch of a macro that no test runs does not fail `coverage-check`, and the `test-review` target checks it.

## The run ID

The root Justfile of a project has the line `export JLOG_RUN := env("JLOG_RUN", uuid())`. So each run of `just`, such as `just check`, has one run ID, and each inner call of `just` gets the same ID. A module must not have the line, because a second line would make a second ID.

A full run of `just test`, with no arguments, takes the worktree tree before the tests run. The worktree tree is the tree hash of every file that git does not ignore, staged or not, without the folder `target`. When the tests pass and the tree has not changed, `test` saves `JLOG_RUN` and the tree in `target/llvm-cov/test.run.json`. A file that changed while the tests ran drops the run, because the report may come from the old code.

`coverage-check` reads a report only when both match the current run and the current tree. So in `just check`, which runs `test`, then `integration`, then `coverage-check`, the tests run once. Alone, `just coverage-check` runs the tests itself, and so does a run after `just test parse`. `integration` saves its run in the same way, in `target/llvm-cov/integration.run.json`.

## integration

| Recipe | What it does |
|---|---|
| `just integration` | Runs the integration tests with `cargo llvm-cov test`: each test target, and each example or bench that sets `test = true`. It writes the coverage to `target/llvm-cov/integration.lcov`. Extra arguments go to cargo llvm-cov test, as for `test` |
| `just integration-changed` | Runs, with no coverage, the test targets that the change of the tree may break, for a fix round. Extra arguments go to each `cargo test`. It is not a step of `just check`, so run `just check` once on the final tree |

An integration test is a test target, such as a file `tests/NAME.rs`, or a `[[test]]` of `Cargo.toml`. It uses the crate from outside, as a user does. A workspace with no test target runs no test, and its report is empty.

Each step reads the targets from `cargo metadata`, and names each target whose key `test` is true, with `--bin`, `--test`, `--example` or `--bench`. So a `[[test]]` with `test = false`, such as a slow suite, does not run, as with a plain `cargo test`. A library has no such name, so `test` gives `--lib`. cargo looks for a name in each package. So when a library sets `test = false`, or two packages have a target of the same name and only one tests it, each package runs in a `cargo llvm-cov` of its own, and the step merges the reports.

An extra argument that chooses targets or packages, such as `--test api` or `-p core`, takes the place of the choice of the step. The step adds `--workspace` only when the arguments choose no package. So `just integration --test slow` runs that suite, and `just test --test api` runs only `tests/api.rs`. An argument after `--` goes to the tests. The doctests, the tests in doc comments, run in neither step. `cargo llvm-cov test` leaves them out unless it gets `--doctests`, and that option needs nightly Rust.

### integration-changed

`integration-changed` builds the test targets with `cargo test --no-run`, with the examples and benches that set `test = true`. For each target it then reads the dep-info file that `rustc` writes. That file lists every file the target reads, by `mod`, `#[path]` or `include!`, and the files that `include_str!` reads. The changes are those against HEAD, staged, unstaged or untracked, of any file. A target runs in each of these cases:

- **One of its files changed,** such as `tests/support/db.rs` or a fixture.
- **It names a changed module of a library.** The match is by the first segment of the module path. So a change to `src/store.rs` or to its private submodule `src/store/disk.rs` runs each target that names `app::store`, in a path or in a `use` group. A change to `src/lib.rs` runs each target that names the crate. The name of the library is its crate name, an alias of `use app as a` or `extern crate app as a`, or the rename of a dependency in another package.
- **It runs a binary of a changed package.** A target that reads `env!("CARGO_BIN_EXE_NAME")` runs when the library or a binary of the package of that binary changed.
- **The `Cargo.toml` or `build.rs` of its package changed,** or `Cargo.lock`, or the `Cargo.toml` of a workspace that is no package.

A target that reaches a module only through a re-export, such as `app::Thing`, is not chosen, and neither is one that reads a fixture at run time. The recipe prints each target that it runs, with the reason, and each target that it skips. With no target to run, it passes. A target that does not build fails the recipe, and a stale `Cargo.lock` exits with 2. It runs the targets by name, and exits with the codes of `test-paths`.

### integration with nextest

`cargo test` runs the test binaries one after another. A project can run the `integration` step through cargo nextest instead. nextest runs the tests of every test binary at the same time, each test in a process of its own. Set `JNPROFILE_RUST_NEXTEST=1` in the shell, or in the `env` of the CI job, and install the runner with `cargo install cargo-nextest --locked`.

The step then runs `cargo llvm-cov nextest` with the same targets and the same report. A run with no test passes, as with `cargo test`. The `test` step keeps `cargo test`.

The step runs the tests that `cargo test` runs. A `default-filter` of `.config/nextest.toml` could leave a test or a whole test binary out, so the step passes `--ignore-default-filter`. The `retries` of the config could pass a test that failed once, so the step passes `--retries 0`. A user who gives one of these flags or `--no-tests` before `--` keeps it, as in `just integration --retries 2`.

Four things change with nextest:

- **A test runs in its own process.** Tests of one file that share a `static`, or a `OnceLock` set by the first test, each see a fresh one. A test that passes with `cargo test` and fails with nextest may depend on such state.
- **Filters are those of nextest.** A filter expression goes before `--`, as in `just integration -E 'test(api)'`. After `--`, a plain test name still filters.
- **A test target with `harness = false` must answer `--list`,** as one built on libtest-mimic does. nextest first asks each test binary for its tests, and a plain `main` that does not answer stops the step.
- **Tests that cannot share the machine need a name in `.config/nextest.toml`.** A test with a short timeout, or one that starts a program, may fail under the load of the others. nextest runs the tests of a test group one at a time. Each name in the filter must be one of the project. nextest fails on a `binary(...)` that matches no binary. A `test(...)` that matches no test passes in nextest, so the step fails on it, once the tests pass. The check reads each `filter` and `default-filter` of the file. The run sees only the tests of its targets, so a plain name also counts when a Rust file of the project holds it, as a unit test does. A regex or a glob counts only against the tests of the run. The check runs with no extra arguments, and not when `NEXTEST_STATUS_LEVEL` is set below `skip`:

```toml
[test-groups]
serial = { max-threads = 1 }

[[profile.default.overrides]]
filter = 'test(plan_cli_and_evidence) | binary(conformance)'
test-group = 'serial'
```

An ignored test stays out of the run, as with `cargo test`.

## test-paths

`test-paths` takes the files that the `test-parent` recipe of the tasker role gives it. `test-parent` gives it only the changed files that match the key `tests` of `profile.json`, `tests/**`. When no file matches, as in a change with unit tests only, `test-parent` does not call `test-paths`. A unit test lives in the file of its code, such as `src/lib.rs`, and a copy of that file in the parent commit would bring the new code too.

A file `tests/NAME.rs` runs as its test target. Any other file in the folder `tests`, such as `tests/common/mod.rs`, runs every test target of that folder. When called by hand with a file of code, `test-paths` skips the file and says so.

The exit code of `test-paths` tells `test-parent` what happened. Each profile gives the same four codes:

- **0** means the tests ran and passed.
- **1** means a test failed or did not build. A new test of new code often does not build on the parent, and that is a failure of the test.
- **5** means no test ran. The files may hold only code and no test file, the test targets may hold no test, or the folder `tests` may have no test target. A test with `#[ignore]` does not run, so it does not count. With no path, `test-paths` runs no test and exits with 5. pytest gives the same code when it collects no test.
- **2** means the run itself failed. cargo may fail, for example on a stale `Cargo.lock` or on a path that it cannot run. Or a test may end the run, as with `std::process::exit` in a test, before its binary gives a result.

`test-paths` runs the tests of each package, and then gives one code. A failed test in any package gives 1, even when another package's run ended early.

A dependency whose build script fails for an outside reason, such as a missing system library, gives 1, not 2. cargo prints the same lines as for a test that does not build. The spec lists this as a limit of the Rust profile.

cargo exits with 101 both when a test fails or does not build and when it fails itself. So `test-paths` reads the error lines of cargo to tell them apart.

`test-paths` reads the output of cargo to count the tests that ran. So it runs cargo with no colors and with neither quiet nor verbose output, whatever the settings of `CARGO_TERM_COLOR`, `CARGO_TERM_QUIET` and `CARGO_TERM_VERBOSE`. A target with `harness = false` prints no count, so its run counts as a test that ran.

`test-paths` reads the name of each test target from `cargo metadata`. So a `[[test]]` with a name other than its file still runs. A file in `tests` that is no test target, as with `autotests = false`, does not run, and `test-paths` says so.

A test binary that names its tests and then stops with no result ends the run early. That happens on `std::process::exit(0)` or `std::process::exit(1)` in a test. `test-paths` then gives 2, as the spec says for every language, and not 1. A test that libtest names as failed before the stop still gives 1. A stop also ends the rest of the run of its package, so a test that would fail in a later binary of that package does not run.

The key `tests` of `profile.json` names `tests/**`, the folder `tests` at the top of the project. A glob cannot name only the folder `tests` of each package of a workspace, because `**/tests/**` also takes a module such as `src/x/tests/mod.rs`, whose new code would reach the parent. So the tests of a member package are not copied to the parent, and `test-review` judges them from the diff.

## docstring

| Recipe | What it does |
|---|---|
| `just docstring-check` | Fails on each item with no doc comment, public or private, and names its file and line |

The step runs `cargo clippy` with the lints `missing_docs` and `clippy::missing_docs_in_private_items`, with every feature. It checks the code of the libraries and the binaries, and not the tests. As the spec says, the step gives the two lints with `-W`, not `-D`, and reads the JSON messages of clippy. It has two reasons. An error in a library stops clippy from checking the binaries that use it, and a generated file must not fail the step.

The step also passes `--cap-lints warn`. So a crate that sets `#![deny(missing_docs)]` still gets the list of items, and a generated file in such a crate still passes. An item in a file that git ignores, such as code that `build.rs` writes into `target/`, counts as generated. An `#[allow(missing_docs)]` in the code wins over the lints of the command line, so it hides its items from the step. The `review` target checks each new `#[allow]`. Each line of its output has the form `src/lib.rs:18:4: missing documentation for a function`.

## api

| Recipe | What it does |
|---|---|
| `just api-check` | Fails on each public item, parameter and return with no comment for the API pages, then runs `api-prose-check` |
| `just api-prose-check [--base REF]` | Checks the API page of each changed file with the checker of nossaifd |

The recipes have the names and the form of the `api` tools of the Python and TypeScript profiles. The step `docs-check` of the docs role runs `api-check`, and so does `just verify`.

`api-check` runs `smalldocs api check` of smalldocs 0.5.13 with `uv`. smalldocs reads the API with `cargo +nightly-2026-11-12 rustdoc`, which writes the JSON format 61. smalldocs reads only the formats 57 and 61, so the profile pins the date. The program `nightly` of the tool installs that toolchain with `rustup toolchain install nightly-2026-11-12 --profile minimal`. Its check is `rustup run nightly-2026-11-12 rustc --version`, which never downloads a toolchain. `rustup toolchain list` and `rustup show active-toolchain` would install a missing pin of the project.

The step fails on three things:

- A public item with no doc comment.
- A parameter with no comment after it on its line, and no line in an `# Arguments` section.
- A return other than `()` with no `# Returns` section.

When `docs/_smalldocs.yml` has the key `api` with a section that says `language: rust`, the step checks only those sections. A section with no `toolchain` gets the pin. Otherwise the step checks each package of the workspace that has a library or a binary. A crate with only a binary gets the pages of its private items, as smalldocs does.

`api-prose-check` builds the API pages into a temporary folder, outside the project. It then runs the checker of nossaifd on the page of each changed API file and on the module comment of that file, the `//!` lines at its top. A changed file changed since `HEAD`. In CI, or with `--base REF`, it changed since the base that `check-changed` of nossaifd takes. Without the prose role, which installs the checker, the step passes. A run that passed is not run again in the same run of `just`, on the same tree and with the same base.

The run files of `api-prose-check` go into `.jnprofile-rust/`, as those of the Python and TypeScript profiles go into `.jnprofile-python/` and `.jnprofile-typescript/`. The tool adds the folder to `.gitignore` and `.worktreedisposable`.

`.agents/just/rust/api_rule.py` holds the rule of the commit gate for the API files. Its function `is_api(path)` is true for a file that rustdoc reads for the pages. It is false in a project without the tool `api` or without the docs role, as `.agents/stack.json` records them. When the rule cannot read the api settings, such as a key `api` written on one line, it is true for each Rust file outside the folders of the tools and `.agents/generated.txt`. So the gate stays on, as with the rules of the Python and TypeScript profiles.

With the key `api` in `docs/_smalldocs.yml`, the crates are those of its Rust sections. A `manifest` names a crate from `docs/`, and a section with no `manifest` takes the `Cargo.toml` of its root, as smalldocs does. Without the key, the crate of a file is the nearest folder above it with a `Cargo.toml`.

In a crate with a library, the files are `src/lib.rs` and the modules under `src/`. In a crate with only a binary, they are `src/main.rs` and its modules. The binaries in `src/bin/`, the tests, the examples, `build.rs` and the files of `.agents/generated.txt` are not API files. The rule reads no TOML, so a library at another path, with `path` in `[lib]`, does not count. `api-prose-check` takes its changed files by the same rule, without the check of the tool and the role.

## Lines that no test can run

Stable Rust has no pragma that leaves out one line from the coverage. So the profile reads two lists of files:

- **`.agents/coverage-exclude.txt`** lists the files that `coverage-check` leaves out.
- **`.agents/generated.txt`** lists the generated files. Both `coverage-check` and `docstring-check` leave them out.

Each line of a list is a path or a glob, with the rules of git pathspecs. A `*` does not match a `/`, `**` matches any number of folders, and a path that ends with `/` names a folder. A line that starts with `#` is a comment. Write the reason for each entry in a comment above it.

The steps read both lists from the parent commit, with `git show HEAD:./PATH`, which names the path from the top of the project. So a new entry counts only after it is in a commit of its own, and a commit cannot exempt its own code. With no parent, or when the parent has no such file, the list is empty. The `test-review` target judges each new entry.

## The helper script

The recipes of `coverage-check`, `docstring-check`, `test-paths` and `api-check` run `.agents/just/rust/steps.py` with `uv`. The script needs Python 3.11 or later. The installed recipes resolve the pinned tree-sitter runtime and Rust grammar with `uv run --with`; the parser helper ships beside `steps.py`. The package test command uses the same pins.

The api commands run it again under smalldocs, whose PyYAML reads `docs/_smalldocs.yml`. It reads the lists from the parent commit, and it leaves the excluded files out of a copy of the coverage report, in `target/jnprofile-rust/`. It also reads the JSON messages of clippy, and prints each item with no doc. `coverage-check` runs `diff-cover` 11.0.1 with `uv run --with`.


## Builds shared between worktrees

A worktree is a second checkout of the same repository in another folder. Each worktree builds into its own `target/` folder, so a build of one never touches another.

**Never point `CARGO_TARGET_DIR` at one folder for several worktrees.** cargo keeps one record of each crate, and two worktrees of the same package write the same record. cargo calls a crate up to date when its files are older than the build in the record. On Gossil, a project that used the profile, clippy then reported a pass for code it never read. The record held the build of the other worktree. The steps of the profile trust the record of cargo, so a shared folder can pass a check that a clean build fails.

**sccache is optional and safe.** sccache is a cache of compiler outputs, keyed by the source, the flags and the compiler. A changed file or flag gives a new key. To use it, set these variables in the shell:

| Variable | Value | Why |
|---|---|---|
| `RUSTC_WRAPPER` | `sccache` | cargo runs each `rustc` call through sccache |
| `CC` | `sccache cc` | the C code of build scripts, such as that of a `-sys` crate, goes through sccache too |
| `SCCACHE_IDLE_TIMEOUT` | `0` | the sccache server stays up between checks, so the next check finds it warm |

What it shares, in our measurement with sccache 0.19:

- **Dependencies.** A crate from the registry or from git has the same path in each worktree, so it gets the same key. A new worktree, or a clean build, takes those dependencies from the cache.
- **Not the crates of the workspace.** Their path differs in each worktree, so each worktree gets keys of its own. `SCCACHE_BASEDIRS`, a list of folders joined by `:` that sccache drops from paths, shared no crate of the workspace and no C file in our measurement, so the profile leaves it out.
- **Not an incremental build.** sccache does not cache a crate that cargo builds incrementally. The dev and test profiles of cargo build each local crate that way, which means each crate of the workspace and each path dependency.

The cache has one cost for `coverage-check`. A changed `.rs` file with only declarations passes only with module evidence from a `rustc` that ran. A wrapper may return a cached output instead. So with `RUSTC_WRAPPER` or `RUSTC_WORKSPACE_WRAPPER` set, the step takes no module evidence, and such a file fails.

Run `RUSTC_WRAPPER= just coverage-check` for that commit, where an empty value counts as unset. The build fingerprint holds the value of `RUSTC_WRAPPER`, so the workaround costs two full cleans of the workspace. One is this run, and the other is the next run with sccache. The dependencies stay built in both.

## Cleanup

The base has two cleanup recipes for the build folder `target/`. Both print a plan and remove nothing. Add `--apply` to remove the items of the plan. Add `--json` to get one JSON object for each item, with `part`, `path`, `action`, `reason` and `result`.

```bash
just clean                      # the shared cleanup of jnterfaces, then clean-cache
just rust::clean-cache          # the routine part alone
just rust::clean-build          # the explicit part
```

### clean-cache

`clean-cache` is the routine part, and `just clean` of jnterfaces runs it. It costs no build time, because it removes only a build that no later build can use. A build here is one compiled crate in `target/`, with its record. The recipe has four proofs:

- **The compiler is gone.** Each `.rmeta` file and each incremental session names the compiler that wrote it. A build is dead when that compiler is no longer installed. The installed compilers are the active toolchain, every toolchain of rustup, and the compiler that the variable `RUSTC` names. A project can build with more than one of them, such as `cargo +1.95.0 test` for the oldest version that it supports. A compiler that built in the folder in the last 14 days also counts, because rustup does not know a compiler in a container. Without rustup, this proof removes nothing.
- **The version is gone.** The dep-info file of a build, its `.d` file, names the folder of its sources. For a crate of the registry, that folder holds the version. A build is dead when no `Cargo.lock` of the project has that version. A workspace in a subfolder, with a lock file of its own, can build into the same folder, so each lock file counts. So does the lock file of each copy that `cargo package` makes in `target/package`. Only a source in the home folder of cargo, `CARGO_HOME`, is a crate of the registry.
- **It was made against a dead build.** The record of a build names the fingerprint of each build that it used. cargo gives a build a new hash when one of those changes, so the old build is dead too.
- **It is the incremental data of dead builds.** rustc makes each object file of an incremental folder a hard link of an object file of a build. The folder is dead when all its object files are links of dead builds. Linux keeps no object files with its default debug info, so this proof removes nothing there.

The recipe also removes two kinds of loose file, once they are two hours old:

- The `.profraw` files outside `target/` that git ignores and that have the name `default_N_N_N.profraw`. A binary built with `-C instrument-coverage` gives that name when nothing names the file, and no step of the profile reads such a file. A file with another name stays, such as one of a profile-guided build.
- The scratch index files of an interrupted step, in `target/jnprofile-rust/`.

A dead build must also be two hours old, and it goes whole, with its record, its files and its build folder. The recipe reads both layouts of cargo, the old one and the layout of cargo 1.100, and a build folder of its own from `build.build-dir`.

### clean-build

`clean-build` is the explicit part. No other recipe runs it, and each item names what it costs to build again. With no option, it removes two things:

- An incremental folder that a newer folder of the same crate replaced. No build must have written it in the 14 days before the newest build of its profile folder. `--idle-days N` changes the 14. The time counts from the newest build and not from today, so a project at rest keeps its builds.
- The entries of `target/tmp` that are two hours old.

Each option adds one folder:

| Option | What it removes | The cost |
|---|---|---|
| `--coverage` | `target/llvm-cov-target` | The next `just test` builds every crate again with coverage. |
| `--release` | `target/release` | The next release build compiles every crate again. |
| `--doc` | `target/doc` and `.jnprofile-rust/` | `cargo doc` and `just api-check` make them again. |
| `--package` | `target/package` | `cargo package` makes it again. |
| `--all` | Everything, with `cargo clean` | The next build compiles every crate again. |

### What stays

Both recipes keep everything that has no proof against it. They keep the builds of an installed compiler and of the lock files, the coverage reports in `target/llvm-cov`, and the binaries. A file whose header does not parse keeps its build.

The recipes search only the folders that the profile knows. The profile knows the profile folders of `target/`, such as `debug`, and those of a cross target. It also knows the same two kinds of folder in `target/llvm-cov-target`. Each other folder stays whole, such as the folder of `cargo check --target-dir target/tool`.

The recipes change nothing in these cases:

- **The build folder is outside the project**, or behind a symbolic link. Another project can share it. The same holds when only one of the folders of `build.build-dir` and `target-dir` is outside.
- **git tracks a file in the folder**, or the folder has no `CACHEDIR.TAG` of cargo.
- **cargo builds in the folder.** The recipes take the lock of cargo on each profile folder without a wait, and hold it while they remove. `clean-cache` leaves a folder whose lock cargo holds, and cleans the others. `clean-build` then removes nothing, because `cargo doc` and `cargo package` write in folders with no lock of their own.

Do not run `clean-build --apply` beside a cargo command. cargo holds no lock while it runs tests, or while it packs and unpacks the files of `cargo package`, so the recipe cannot see such a command, and the command can fail.
- **A build holds a symbolic link**, or a folder of builds is one, such as `target/debug/deps`. The recipes keep such a build or folder, and clean the rest.

The proofs have four limits. A build that ignores `Cargo.lock` compiles the removed versions again. Examples are `cargo install --path .` without `--locked`, and a tool that puts another lock file in place for a run. A compiler that rustup does not have loses its builds when it has not built in the folder for 14 days. After a change of branch, the builds for the lock file of the other branch are dead once they are two hours old. And a project outside this one that builds into this `target/` loses the builds of the versions that only its lock file has.

## Recommendations

Prefer tests for reachable Rust code. Run `just coverage-check`, inspect each declaration category, and keep tests for generated parsers and named callbacks.
