# Roadie

Roadie is a build tool. It wires up multi-language, incremental builds in a few lines of Python. Roadie drives the native tools (cargo, pnpm, uv) instead of replacing them.

## Key Features

- Incremental -- only rebuild what needs to be rebuilt.
- Build pipeline is specified in plain Python; the work is done by native tools, if possible.
- Customization is done in plain Python: straightforward and testable.

## Document Conventions
- A message quoted in `code` is exact; `<…>` marks a part filled in.
- Planned work is in separate document: [todo/backlog.md](todo/backlog.md);

## Concepts

### Steps and values

A **step** is a unit of work. **Building** a step produces its **value**;
**tearing it down** releases or cleans up the value, if the value is temporary (as in running server or temporary directory). A step's **attributes** are what it
builds from: other steps, its **dependencies**, which build before it;
**inputs**, such as files, which the step reads but Roadie does not build;
and plain values. Each step has a **base directory**, the directory it runs
programs in and resolves its paths from.

### Kinds of step

Roadie provides these kinds of step: a **file step** builds a file; a file
that belongs in the source tree, such as committed generated code, is a
**generated file**; a **binary step**
builds an executable; a **directory step** builds a directory; a **service**
starts a process that runs until the step is torn down; a **test step**
builds test results; a **group** stands for several steps. **Step writers**
add kinds of step and input in Python.

### Build files and settings

A **build file**, `<directory>/build.py`, is a Python file that constructs steps and
binds them to module variables that can be accessed by name. A
build file can include other build files. Its **settings** set the base
directory of the steps it constructs; the root build file's settings also
name the run's **environment files**, files of environment variables for the
run.

### Fingerprints and records

A step's **fingerprint** is a digest of everything its build reads,
including its inputs, its plain values, and each dependency's **output
fingerprint**, a digest of what that dependency built. A step's build reads nothing else, except the process environment and the tools it runs. A build file's **record** keeps, for each of its steps, the fingerprint and value of its last success. A step whose result is recorded can be reused instead of building, if fingerprints match. This is the core of **incremental builds**.

### Plans and runs

The **plan** of a result is the result and the steps it depends on, directly
or indirectly. A **run** builds or reuses a step once every step it takes is
done, several steps at once, and tears each step down after every step that
takes it has finished. The `roadie` command loads the **root build file** and
runs the plan of one of its results.

### Project root

The **project root** of a run is where Roadie keeps its state: the records,
the **artifacts** (the files steps build) and the run lock, under
`target/roadie/`. Paths inside it are fingerprinted relative to it, so a
moved checkout keeps its records. It is the git top level of the root build
file's directory, or that directory when it is not in a git work tree, so
every build file in a repository shares one state. When git cannot be
started, the run fails with `cannot run git to find the project root:
<reason>`.

## Command line

```
roadie [--list | -l] [--dry-run | --dry] [--locked] [--clean] [--enforce] [--jobs N] [--report PATH] [--summary PATH] [--base-dir DIR] [--env FILE]... [-f PATH] [name=value]... [result [name=value]...]...
roadie [--pid N] [-f PATH] --restart NAME
```

`-f PATH`, `--file PATH` names the root build file. A file is that build
file; a directory means the `build.py` inside it. The default is `.`. A path
that does not exist fails with `build file does not exist: <path>`.

A word containing `=` is a parameter: the name is the text before the first
`=`, and the value is the rest, which may be empty. A name that is not an
identifier fails with `parameter name must be an identifier: <word>`. The
same name given twice in one place fails with `parameter <name> is given
twice`. A parameter before every result is run-wide. A parameter after a
result belongs to that result, overrides a run-wide value for that step
only, and does not reach the result's dependencies. Before any step builds,
including under `--dry`, a run-wide name no step takes fails with `unknown
parameter <name>; the plan takes: <names>`, or `the plan takes no parameters`
when nothing in the plan takes one. A result's own name that result does not
take fails with `<result> takes no parameter <name>; it takes: <names>`, or
`<result> takes no parameters`. A required parameter a step does not receive
fails with `<step> needs parameter <name>`. See [Parameters](#parameters).

Each other word names a result. The run builds each, in the order given,
over the union of their plans, and a step shared by two plans is built once.
A requested result whose class sets `once_per_run` waits until every step
that does not depend on it has finished, so a result that keeps the terminal
is last. With no word, `roadie` runs the default result. `default_step(step)`
returns `step` and marks it as that result; only the root build file's mark
counts, and an included file's mark is ignored. Marking two results fails
with `<path> marks more than one default result: <a>, <b>`. Marking a step
that no variable of the file holds fails with `<path>: the default result is
not bound to a variable`. Calling it outside a loading build file fails with
`default_step() works only in a build.py that Roadie loads`. Without a mark,
`roadie` runs the result constructed last. (Note: that is not the last name
assigned: reassigning a name does not move the step it held).

`setup(step)` returns `step` and marks it so every run builds it, after its
own plan and before any other step, whichever results the run builds, also
under `--dry`. A build file marks at most one, and the step is bound to a
variable. A second mark fails with `<path> marks more than one setup step:
<names>`. A step no variable holds fails with `<path>: the setup step is not
bound to a variable`. Calling it outside a loading build file fails with
`setup() works only in a build.py that Roadie loads`. A mark in an included
file counts, and a file's setup step builds after the setup steps of the
files it includes. A failed setup step stops the run before any other step
builds. Reuse is unchanged.

A word that
names no result and is an existing directory fails with `<path> has no result
named '<word>'; to use the build file in <word>, pass -f <word>`. Naming any
other missing result is an error that lists the file's results.

A step class sets `once_per_run = True` when it may be requested once per
run. `Service` sets it. Requesting two such results fails with `<a> and <b>
can each be requested only once per run; request one of them`.

- `--base-dir DIR`: the base directory of every step whose build file's
  settings do not set one. `--base_dir` is the same option and is omitted
  from `--help`.
- `--locked`: fail instead of changing a generated file that git tracks.
- `--clean`: take the lock, delete everything under `<root>/target/roadie/`
  except `run.lock` and `serving/`, and exit without building. It exits before a dry run.
  When another run holds the lock, it waits as in
  [One run at a time](#one-run-at-a-time), and nothing is deleted until this
  run holds the lock.
- `--restart NAME`: ask a serving run in the project to restart `NAME`.
  Print `asked run <pid> to restart <name>` and exit without loading the build
  file or taking the run lock. The serving run prints the outcome. With
  `--pid N`, select that run. Otherwise prefer the run named by
  `ROADIE_RUN_PID` if it is serving. If there is no serving run, the command
  fails. With several candidates, it fails and lists their PIDs. An unknown
  service fails and lists the selected run's service names.
- `--list`, `-l`: print the name of each result of the build file, one per
  line, and exit without building. The default result, the one a run with no
  result named builds, is followed by `  # default`. Combined with a result,
  a parameter, or any option other than `--file` and `--base-dir` it fails
  with `--list takes only --file and --base-dir`.
- `--env FILE`: an environment file for every step; may be repeated.
- `--jobs N`, `-j N`: run up to N steps at once. The default is the number
  of CPUs Roadie may use, or 1 when that count is unavailable; see
  [Parallel steps](#parallel-steps). A value below 1 fails with `--jobs must
  be at least 1`. Output is prefixed when N is above 1, as described there.
- `--report PATH`: append one JSON object per line to `PATH`, relative to
  the working directory, as the run goes. See [Run report](#run-report).
  With `--dry` it fails with `--report does not apply to --dry`, and with
  `--clean` it fails with `--report does not apply to --clean`, before
  anything runs.
- `--summary PATH`: print the Markdown for the last run in `PATH` and exit
  without loading a build file. Combined with a result, a parameter, or
  another option it fails with `--summary takes only a report path`. See
  [Run report](#run-report).
- `--enforce`: build every step, reusing none, tracing each program a
  step runs through `_cmd` or `Command.run`, and fail on files a step
  reads but does not declare. See [Enforcing declared inputs](#enforcing-declared-inputs).
  With `--dry` it fails with `--enforce does not apply to --dry`, and
  with `--clean` it fails with `--enforce does not apply to --clean`,
  before anything runs. Before the lock is taken it fails with
  `--enforce needs Linux` on another platform, and with `--enforce
  needs strace: cannot run strace: <reason>` when `strace -V` cannot
  start or exits non-zero.
- `--dry-run`, `--dry`: walk the plan through the same scheduler as a run:
  environment files, fingerprints, record matching, and deferred steps. It
  marks each step the way that run reports it: `# reuse` where the run
  prints `reused <name>`, `# not started` where it prints `not started
  <name>`, and `# run` otherwise. Where the run would build a step or start
  a deferred one, the dry run keeps a placeholder output fingerprint
  instead. It takes the lock like a run, writes no records, and does not
  publish, serve, sweep, or tear down. See [One run at a time](#one-run-at-a-time).

There is no version option. `roadie --help` prints usage.

## Build files

### Loading a build file

Roadie runs a build file with `runpy.run_path`; the file's directory is not on
`sys.path`. A build file usually starts with `from roadie.build import *`. The
`roadie.build` package holds everything a build file can use, from the
directives `config` and `include` to the step kinds and inputs; its `__all__`
is the complete list.

Loading a build file constructs its steps. An exception in a build file stops execution. 

### Results

A build file that binds no step fails with `<path> defines no results`.

A result's name is the name of the **variable** the result is assigned to. When used in messages, the name is prefixed with `<directory>:` if the build file is not the root build file. If relative file paths used in the build file (most cases), they are resolved relative to the build file in which they are resolved.

A step that no variable holds takes a derived name from the first variable
that reaches it. The build file's variables are walked in the order it binds
them, depth-first in the order of the arguments `--dry` shows. Positional
argument `i` adds `[i]`, keyword argument `k` adds `.k`, and element `i` of
a tuple keyword argument adds `.k[i]`. A nested step adds a segment per
level (`copy.source.source`). A dependency the arguments do not show is
reached by its attribute name the same way. A later variable leaves the
name the first one gave. A step in an included file keeps the name that
file gave it, including the `<directory>:` prefix. A derived name is not an
identifier, so it never equals a variable. The step's record and artifacts
live with the build file whose variable names it, and a derived name counts
as one of that file's entries when a record drops entries the file no
longer defines.

### Including build files

`include(path)` loads a build file and returns a step that stands for that
file's default result, as a group of that one step. A file is that build
file; a directory means the `build.py` inside it. The file's results are
attributes of the step (`lib.test`) and are not its dependencies, so
`Group(lib, app)` runs each file's default, and `roadie lib` runs `lib`'s.
A file is loaded once per load, however many files include it, and naming
the file or its directory loads it once.
A plan that holds the step fails, before any step builds, with `<path> marks
no default result` when the file has no `default_step` mark. A result named
like a member of `Step` fails at include with `<path>: result <name> is
reserved by Roadie in an included file`.

Circular includes of build files are an error. `include` outside a build file that Roadie loads is an error.

### Settings

`config(base_dir=..., env=[...])` sets settings in the build file that
makes it:

- `base_dir`: the base directory, relative to the build file's directory. By
  default a step's base directory is its build file's directory, or the
  directory given to `--base-dir`; `config` overrides both for the steps
  constructed after the call in that file.
- `env`: one environment file, or several, relative to the build file's
  directory. It names the run's environment files, so it works only in the
  root build file — the build file Roadie loads first. In any other build
  file it fails while that file loads with `config env works only in the
  root build file: <path>`. A later `config(env=...)` call in the root file
  replaces an earlier one, whatever steps come between. The run puts the
  values in `os.environ` (see Environment files), which every step and
  program in the process shares, so a file's environment cannot stay with
  that file's steps; merging the files of several build files would make
  one file's values depend on which other files a run loads.

`base_dir` does not leak to other build files, and both settings are
released after the file loads. An unknown setting fails with `unknown config
settings: <names>; known settings: base_dir, env`; a `base_dir` that is not
a path fails with `base_dir must be a directory path`, and an `env` value
of the wrong kind fails with `config env takes paths: got <type>`. `config`
outside a loading build file fails with `config() works only in a build.py
that Roadie loads`.

### Environment files

An environment file holds `KEY=VALUE` lines in python-dotenv syntax; keys
without a value are ignored. One set of files belongs to the run: the root
build file's `config(env=...)` files, then the `--env` files; later files
win. A relative `--env` path is relative to the working directory.
`run.env` holds the values the run reads from those files, and every step's
fingerprint hashes `run.env`.

After the files are read and before planning, the run puts those values
into `os.environ` for its lifetime: it sets each file key that
`os.environ` lacks, so the process environment wins, and `build`,
`publish`, `report` and `serve`, a step's Python code and the programs
they run all see the same values. When the run ends it removes exactly
the keys it added — on success, on failure, on interrupt, after a dry
run, and after a failure before any step starts. It does not restore a
value a step changed or deleted; it only removes the keys it added.

A file that does not exist fails the run with `environment file does not
exist: <path>` before any step builds, also under `--dry`.

## Inputs

### Files input

`Files(*paths)` names files and directories, relative to the step's base
directory. In a git work tree, a directory stands for the files
`git ls-files --cached --others --exclude-standard` lists under it. Outside
a work tree, a directory stands for every file under it, recursively, and
empty directories do not count. Symbolic links are not followed: a link is
recorded by its target text, so retargeting it changes the fingerprint, and
a link to a directory is not descended. A file named explicitly counts
even when it is ignored. A directory inside a git work tree that git
ignores fails with `Files(<path>): <path> is ignored by git; take the step
that builds it`. A directory or a file that cannot be read fails
with `cannot read <path>: <reason>`; under git, `<reason>` for a directory
is the warning `git ls-files` prints, because git skips an unreadable
directory and exits 0. The fingerprint covers each file's path, relative to
the project root when inside it, and the SHA-256 of its content, or the
link's target text when the path is a symbolic link. A path that does not
exist counts as missing, so creating it changes the fingerprint.

### Cargo packages

`CargoPackage(name)` names a Cargo package of the workspace found from the
step's base directory with `cargo metadata`. Its fingerprint covers:

- the output of `rustc --version`;
- the `RUSTFLAGS`, `RUSTDOCFLAGS`, `CARGO_ENCODED_RUSTFLAGS`,
  `CARGO_PROFILE_*` and `CARGO_BUILD_*` variables of the process environment;
- the content of every file git lists, tracked or untracked and not ignored,
  under the package and under the workspace packages it depends on, directly
  or indirectly, using the same listing as a `Files` directory; an
  unreadable directory fails with `cannot read <path>: <reason>`;
- the content of the workspace's `Cargo.toml`, `Cargo.lock`,
  `rust-toolchain.toml` and `.cargo/config.toml`, where they exist.

Changes to unrelated packages, and to `CARGO_TARGET_DIR`, do not change it.
A package the workspace does not contain fails with `cargo package '<name>'
is not in the workspace`. Within one run, `cargo metadata` and
`rustc --version` run once per workspace. One that cannot start fails
with `cannot run <program>: <reason>`; one that exits non-zero fails with
`<command> failed: <standard error>`, such as `cargo metadata failed: ...`
or `rustc --version failed: ...`.

### Python environment

`PythonEnv()` fingerprints the version of the interpreter running Roadie and
the name and version of every distribution installed in its environment.

### Node environment

`NodeEnv()` fingerprints the Node and pnpm environment of the workspace found
from the step's base directory. The workspace root is the nearest directory at
or above the base directory that holds `pnpm-workspace.yaml`; without one, the
nearest that holds `package.json`, a single-package project. Neither fails
with `no package.json at or above <base directory>`. A workspace's projects
are what `pnpm ls -r --json --depth -1` lists at the root; a single-package
project is its root alone. The fingerprint covers:

- the output of `node --version` and `pnpm --version`;
- the `NODE_ENV` and `NODE_OPTIONS` variables of the process environment;
- the content of each project's `package.json`;
- the content of the root's `pnpm-lock.yaml`, `pnpm-workspace.yaml`, `.npmrc`
  and `node_modules/.pnpm/lock.yaml`, where they exist.

User and global pnpm and npm configuration, and files at the root outside
every project, are not covered; a step takes those as `Files`. On Windows,
`node` and `pnpm` are found as `_cmd` finds a program (Step helpers). Within
one run, these programs run once per workspace. One that cannot start fails
with `cannot run <program>: <reason>`; one that exits non-zero fails with
`<command> failed: <standard error>`, such as `pnpm ls failed: ...`.

### Pnpm packages

`PnpmPackage(name)` names a project of the pnpm workspace `NodeEnv()` finds
by its `package.json` name. Its fingerprint covers what
`NodeEnv()` does, and the content of every file git lists, tracked or
untracked and not ignored, under the project and under the workspace projects
it depends on, directly or indirectly, using the same listing as a `Files`
directory. A project depends on another when a key of its `dependencies`,
`devDependencies`, `optionalDependencies` or `peerDependencies` names it.
Changes to unrelated projects do not change it. A name the workspace does not
hold fails with `pnpm package '<name>' is not in the workspace`.

### Environment variables

`Env(*names)` fingerprints the value of each named process environment
variable, in the order given. An unset variable differs from an empty one.
No names fails with `Env takes at least one variable name`. A name that is
not a string fails with `Env takes variable names: got <type>`.

### Parameters

`Param(name, default=...)` is an input. `name` must be an identifier;
otherwise construction fails with `Param takes an identifier: got <repr>`.
`default`, when given, is a string or `None`; another kind fails with
`Param default takes a string or None: got <type>`. Without `default` the
parameter is required.

A step's value of a `Param` is its own parameter, when the command gave that
result one, else the run-wide value, else that `Param`'s default. Each
`Param` keeps its own default. Inside `build`, `self.<attr>.value` is that
string, or `None` when an optional parameter was not set. The value lasts
for the run. Outside a run, reading it fails with `parameter <name> has no
value outside a run`. The step's fingerprint covers each of its parameters'
values. An unset optional parameter differs from an empty one.

### Cargo workspace queries

`cargo_rust_packages(directory)` returns the workspace root and
its packages: each with its name, its directory relative to the root, and the
workspace packages it depends on.
`select_rust_packages(packages, changed_paths)` returns the names
of the packages that contain a changed path, and of every package that
depends on them; a change to the root `Cargo.toml` or `Cargo.lock` selects
all.

## Steps

### Step kinds

Roadie's step kinds are the step classes of `roadie.build`. Each
class's docstring specifies its kind: its value, how it is recorded and
reused, and its output fingerprint.

### Generated files

A file step with `copy_to` publishes its built file after it builds: the
destination is `copy_to` resolved from the step's base directory, and the
step's value becomes the destination. A destination whose content already
equals the built file is left alone. A tracked destination also counts as
unchanged when `git hash-object --path=<destination>` of the destination and
of the built file agree, so line-ending conversion from `core.autocrlf` does
not make it look stale. An untracked destination keeps the byte comparison.
Otherwise Roadie writes it and prints `updated <destination>`, creating its
directories. A reused step does not publish.

Under `--locked`, a destination that git tracks and that would change is left
unwritten: Roadie prints a unified diff and fails with `generated file is
stale: <destination>`. An untracked destination is written. If git cannot say
whether the destination is tracked, the step fails with `cannot check
whether <destination> is tracked: <git's message>`.

### Directory step

A directory step's value is the path of the directory it built. The record
keeps that path, relative to the project root when inside it, and every
file under the directory. A regular file is recorded by its path relative
to the directory and the SHA-256 of its content. A symbolic link is recorded
by its target text and is not followed, so a link to a directory is not
descended and a retargeted link changes the record. Ignored files count;
empty directories do not. The step is reused only while the directory still
holds exactly that content. A file that cannot be read fails with `cannot
read <path>: <reason>`. A build that returns a path that is not a directory
fails with `<step> built <path>, which is not a directory`. The output
fingerprint is a SHA-256 of that file record, so a rebuild with identical
content leaves its consumers reusable.

With `copy_to`, the built directory is published to `copy_to` resolved from
the step's base directory, and the step's value becomes the destination.
Each file is compared as a generated file is, so `core.autocrlf` does not
make a tracked file look stale. An identical file is left alone. Otherwise
Roadie writes it and prints `updated <path>`. A tracked file the build no
longer produces is removed. An untracked file in the destination is left
alone. A reused step does not publish.

Under `--locked`, a tracked file that would change, including one that
would be removed, is left unwritten: Roadie prints one line per changed
path and fails with `generated directory is stale: <destination>`. Nothing
else in the destination is written. An untracked file is written, as is a
file outside a git work tree.

### Deferred steps

A step of a deferred kind, such as a service, is built late. One that is not
the requested result is built just before the first step that takes it and
must build, so a plan whose consumers are all reused does not build it; it
then prints `not started <name>: no step that takes it runs`. Its output
fingerprint is its own fingerprint, and its dependencies stay live until its
last consumer.

## Running a plan

### Plan order

A plan holds each step once, each after the steps it depends on, in the order
of the attributes that name them, and ends with the requested result. Steps
that depend on each other fail with `steps depend on each other: <a> -> <b>
-> <a>`.

### Parallel steps

A run builds up to `--jobs` steps at once. `--jobs` defaults to the number of
CPUs Roadie may use (`os.process_cpu_count()`), or 1 when that count is
unavailable. With `--jobs` above 1, each line a step prints, and each line of
output from the programs its `_cmd` and `_start_cmd` run, is printed as it
arrives, prefixed with `[<name>] `, where `<name>` is the step's name, and lines of
different steps are not mixed. A line longer than 65,536 characters is
printed in pieces of at most that many characters, each with the same step
prefix. Captured command output keeps the original text. With `--jobs` 1,
output is unprefixed.

### Teardown

A step is torn down after every step that takes it has finished. A step that
no step takes is torn down right after it. Steps due at the same point are
torn down in reverse build order. A reused step is torn down with its
restored value.

When a step fails, or the run is interrupted by Ctrl-C or SIGTERM, every step
still live is torn down in reverse build order. On Ctrl-C or SIGTERM, Roadie
prints `interrupted: stopping <names>` once, unprefixed, before stopping
anything. `<names>` are the running steps in plan order, then the live
services not among them. With none, it prints `interrupted`. Ctrl-C and
SIGTERM stop the programs the steps are running, then wait for those steps
to finish. On Windows a program is stopped with `taskkill /T /PID <pid>`,
and when that fails, as it does for a console program, with `taskkill /T /F
/PID <pid>` at once. A
teardown that fails does not stop the others from being torn down. The first teardown failure fails
the run with `<name> failed: teardown: <reason>` and the others are printed
to standard error; when the run is already failing, all are printed and the
original failure stands.

### Failures

An exception raised while Roadie fingerprints, builds, publishes, reports,
records or serves a step fails the run with `<name> failed: <reason>`, where
`<name>` is the step's name, and `<reason>` is the exception's message, or
its class name when the message is empty. A string passed to `SystemExit` is its own reason.
An interrupt is not a failure. When a step fails, no new step starts. Roadie
lets the steps still running finish, then fails the run with the first
failure. When any are still running it prints `waiting for <names>` once,
naming them. Later failures are printed to standard error. Steps that finish
are recorded. The command prints a `RoadieError` message to standard error
and exits with status 1.

### One run at a time

A run takes an operating-system lock on `<root>/target/roadie/run.lock`
and writes its PID and start time into that file. A run, a dry run, or
`--clean` that finds the lock held prints `waiting for another roadie run:
<lock> (pid <n>, started <time>)` once, without the parenthesis when the
file cannot be read yet, and blocks until the holder releases it. The
operating system releases the lock when the holder exits, including when it
is killed. Releasing the lock unlocks the file and leaves it in place.
A run sets `ROADIE_RUN_PID` to its PID in the environment of the programs
its steps run. A run that finds the lock held by that PID fails at once
with `<lock> is held by the roadie run that started this one (pid <n>)`
instead of waiting.
`--clean` deletes everything under `target/roadie/` except `run.lock` and `serving/`. The
lock is released before a requested result is served, so a running dev server
does not block builds.

### Requested result

The requested result is built in plan order, even when deferred. After it
builds or is reused, its kind may serve it before the run tears it down; a
service, for one, waits on its process. A run may request several results.
It builds the union of their plans, each shared step once, and serves each
requested result whose kind serves. A class that sets `once_per_run`, as
`Service` does, may be requested once in that run.

While a requested service serves, Roadie watches every live service that has
a process. The watch begins after the build has finished. When a service
without `restart_on_save` exits, Roadie tears down the others. Status 0 prints
`<name> exited` and succeeds. Any other status fails with `<name> failed:
exited with status <n>`. A requested service that exits with status 0 also
ends the run. For other exits of a service with `restart_on_save`, Roadie
prints `<name> is down: exited with status <n>; waiting for changes` and
continues serving. A change that affects the stopped service or an explicit
restart can start it again.

When Roadie owns the foreground terminal, it reads one command per line.
`r` restarts the other services and also the requested service when it is
down or alone. `r <name>` restarts that service. `s` shows whether each service is
up or down and its URL, `q` stops the run as Ctrl-C does, and `h` lists the
commands. Other lines print `unknown command: <line> (h for help)`. End of
input stops reading commands.

A restart takes the run lock, fingerprints and builds the selected services'
non-service prerequisites, and releases the lock. If a build fails, the stack
continues running. If a loaded Python file changed, `r`, `r <name>` and
`--restart` print `<files> changed; restarting the stack` and prepare the
whole stack in a fresh Roadie process while the old one serves. Preparation
uses the same run arguments and null standard input. It takes the run lock
and builds reusable steps whose dependencies can also be prepared. Services
and their consumers build after the swap. Preparation rebuilds these steps
with the newly loaded Python code so the replacement can reuse their records.
If preparation fails, Roadie prints the failure and `stack not restarted`.
If it succeeds, Roadie tears down the old run and replaces itself, keeping
the PID, terminal and process group. Services use their preferred ports when
they are free. With `--enforce`, the replacement builds every step again.
Ctrl-C and SIGTERM stop both the preparation and the old stack. With
`--report`, the preparation and replacement each record their own run.
If the replacement fails before the stack is up, Roadie prints the failure
and, with a terminal, `stack is down (r to try again, q to stop)`. Each `r`
tries a fresh process. If the old stack watched for changes, a save to a
watched or loaded file also retries, even without a terminal. `q`, Ctrl-C
and SIGTERM end the wait. With neither terminal nor watched files, a failed
replacement exits 1. A failed first start exits immediately.

A service that keeps the default `restart` and whose deployment holds no
command from `_start_cmd` prints `<name> not restarted: its deployment has no
saved command` and is not stopped. Otherwise Roadie stops each selected service and calls
`Service.restart(run, value)`. For a `RunningProcess`, Roadie calls
`stop_process()` during restart and calls `stop()` at teardown. A subclass
can override `stop()` to release resources when the run ends.
The default restart relaunches the command with its
original environment, port and readiness check. A service whose launch
fails stays down and can be restarted again. Rebuilds emit step events in
the serving run's report.

A service can set `restart_on_save = True` to watch its declared files and
those of its prerequisites up to other services. The requested service's
line then ends with `(watching for changes, h for help, Ctrl-C to stop)`.
Watching works with or without a terminal. Roadie also watches the Python
files the run loaded. Twice a second it checks file size, modification time
and inode, and checks the containing directories up to the step's base
directory. It relists declared files when one of these statuses changes.
Changes settle when two checks agree. Roadie prints `changed: <path>` or
`changed: <path> and <n> more`. A file saved while the stack was starting counts
as changed once it serves.

Roadie rebuilds the affected services' prerequisites and restarts only
services that are down or whose fingerprint changed since they last started. Saving unchanged
content leaves their processes up. A failed rebuild leaves the old processes
up, prints the failure and `waiting for changes`, and waits for another
change. A save during a rebuild is observed after it. An explicit restart
still relaunches the selected services when their fingerprints match.

A serving run holds an operating-system lock on
`target/roadie/serving/<pid>.json`, which lists its services. It checks for
request files beside it once a second. An unlocked registration belongs to
a finished run and is removed with its requests.

### Run report

`--report PATH` opens `PATH` for appending and writes one JSON object per
line, flushed as each event happens, so a later run adds to the same file.
Roadie never truncates the file. A run holds the open file and nothing else
for the report, and releases it when the run ends.

Every event has `event`, `time` (UTC, ISO 8601, milliseconds,
`YYYY-MM-DDTHH:MM:SS.sssZ`) and `free` (bytes free on the filesystem holding the
project root, from `shutil.disk_usage`):

- `run-start`: `total` bytes on that filesystem, `results` (the requested
  names, in the order given) and `jobs`;
- `step-start`: `step` (its name);
- `step-end`: `step`, `outcome` (`built`, `reused`, `failed` or
  `interrupted`) and `elapsed` (seconds);
- `run-end`: `outcome` (`succeeded`, `failed` or `interrupted`) and
  `elapsed`.

The steps reported are those that print a `build` or `reused` line. A
deferred step's end is the end of its start. An interrupt is `interrupted`,
not `failed`.

A report that cannot be opened or written prints `cannot write report
<path>: <reason>; continuing without it` once to standard error, writes no
further events, and leaves the run's result and exit status unchanged.

`roadie --summary PATH` prints the Markdown for the last run in the file,
from its last `run-start` through the events after it, and exits without
loading a build file. Combined with a result, a parameter, or another
option it fails with `--summary takes only a report path`. A missing file
fails with `report does not exist: <path>`. A line that is not an event
fails with `<path> line <n> is not a report event`, counting from 1 over
the whole file. A file with no `run-start` fails with `report has no run:
<path>`. A report that cannot be read fails with `cannot read report <path>:
<reason>`.

```
# Run

Free space was <start> GiB at the start, <lowest> GiB at the lowest, and <end> GiB at the end.

<built> built, <reused> reused, <failed> failed, <interrupted> interrupted.

## Slowest

- `<step>` <m:ss>

## Disk growth

Growth includes the steps running alongside.

- `<step>` <growth> GiB
```

`<start>` is free space on `run-start`. `<end>` is free space on `run-end`,
or on the last event when the run has none. `<lowest>` is the lowest free
space on the run's events. Each size is GiB (1024³ bytes) with one decimal.
The counts are the run's `step-end` outcomes. `<m:ss>` is the step's
`elapsed`: whole minutes and two digits of seconds, rounded down. The
slowest list is the ten steps with the highest `elapsed`, highest first;
equal times keep the order the steps started. The growth list is the ten
steps whose free space fell the most from `step-start` to `step-end`,
largest first; equal growth keeps that same order. A step's growth is its
`step-start` free space minus its `step-end` free space. A run with no
`run-end` adds a blank line and `The run did not finish.` as its last line.

### Reusing a step

A step is reusable when a build file names it, by a variable or a derived
name, and its kind keeps a record and allows reuse. Roadie reuses a
reusable step when its record has the same fingerprint and the step's kind
accepts the recorded value. It prints `reused <name>`, and the step's value
is restored from the record. A composite step (a group or an included
build file's default as returned by `include`) keeps no record. Roadie
reuses it when it has members and every member was reused, and obtains
its tuple of values from those members. Other steps that keep no record
build whenever they are started.

Before a step that keeps a record builds, Roadie prints
`build <name> = <Class>(<arguments>)`, with the same arguments `--dry`
shows. A deferred step prints that line when it starts. After that step
finishes building, Roadie prints `built <name> in <m:ss>`. `<m:ss>` is
whole minutes and two digits of seconds, rounded
down. A deferred step's duration is its start. With `--jobs` above 1 the
`built` line is prefixed like the step's other lines. A reused step prints
only `reused <name>`. A step that keeps no record, such as a group, prints
no build line. A reused step, a step that keeps no record, and a failed step
print no `built` line. A run that succeeds prints `finished in <m:ss>`,
unprefixed, as its last line, or before it serves the requested result. A
failed run and a dry run print none.

### Enforcing declared inputs

`roadie --enforce [result]` on Linux builds the whole plan, reusing
nothing: a reusable step builds and records as usual. Each program a
step runs through `_cmd` or `Command.run` runs as `strace -f -qq -xx -y
--seccomp-bpf --kill-on-exit -e trace=open,openat,openat2 -e
status=successful -o <log> <program> <arguments>`. The log is a
temporary file, deleted after the read is attempted, also when the step fails
or is interrupted. If the log cannot be read, the step records nothing and
fails under the Failures rules with `<name> failed: cannot read trace log
<path>: <reason>`. If deletion also fails, the error includes the path of
the remaining log and the reason it could not be removed. A readable, empty
log is valid. Services (`_start_cmd`, `Command.start`) and reads by Roadie's
own process are not traced.

The program reads a file when the log has an open of it without
`O_WRONLY`, and the file is a regular file inside the project root
that the `Files` listing lists (tracked, or untracked and not
ignored). The trace prints resolved paths, so the project root and
the listed paths are compared resolved. A path the same trace also
opens for writing is the program's own output, and is not checked.
Ignored files, files outside the project root, directory listings,
`stat`, and files executed but never opened are not checked.
Enforcement uses the same listing as `Files`, walking the project
directory outside a git work tree. If the listing fails, the step
records nothing and fails under the Failures rules with
`<name> failed: cannot read <path>: <reason>`.

A step declares a file when an input covers it or a dependency built
it. An input covers the files `Input.declared_files(base_dir)`
returns. A dependency built a file when its value is a `Path`, or a
tuple of them: a file stands for itself, and a directory for every
file under it.

A step with undeclared reads prints `<name> reads files it does not
declare: <paths>` once it has built. `<paths>` are relative to the
project root, in POSIX form, sorted, and joined with `, `. The step
records nothing, and its report `step-end` outcome is `failed`. Its
value stays live, so the steps that take it still build. Other steps
keep starting. After the last step, the run fails with `undeclared
reads in <n> steps: <names>`, in plan order, and exits 1. Any other
failure keeps the Failures rules, and a step that fails that way is
not checked.

## Customization

### Dependencies and attributes

A step is an instance of a `Step` subclass. `Step.build(run)` builds the step
and returns its value; `Step.teardown(value)` tears it down and does nothing
by default. When constructed, a step records its base directory and the
directory of the build file loading it.

Declare a step's attributes with `Attribute[T]` from `roadie.build`.
Roadie reads marked fields in declaration order, with base classes first.
A string annotation is evaluated in its class's module. An unreadable
annotation fails with `<Class>.<field> annotation cannot be read: <reason>`.

Declare the step's other instance fields with ordinary type annotations.
These fields are the step's own state, outside its fingerprint, dependencies,
and `--dry` output. An undeclared instance variable fails with `<step>
attribute <name> is not declared in its class`. A public field holding a
step or an input, directly or in a tuple, must carry the mark. It otherwise
fails with `<step> field <name> holds a step but is not an Attribute`.
These checks run when the step is fingerprinted or shown by `--dry`.

An attribute that is a step, or a tuple holding steps, makes those steps
dependencies. An attribute that is an input, or a tuple holding inputs, is
fingerprinted. The remaining attributes must be plain values: `None`, `str`,
`int`, `float`, `bool`, a `Path`, or a tuple of them. Any other attribute
fails with `<step> attribute <name> must be a plain value, an input, or a
step`, when the step is fingerprinted or shown by `--dry`. An attribute
whose name Roadie keeps for itself — its bookkeeping, such as `name`,
`base_dir`, its hooks, such as `report`, and its class
attributes `reusable`, `recorded` and `deferred` — fails with `<step>
attribute <name> is reserved by Roadie`, at the same point. A subclass may
still override those class attributes and hooks.

### Step values

`run[step]` returns the value of a dependency built or restored earlier in
the run. A step the run has not built, or has already torn down, fails with
`<name> is not available in this run`. `run.env` is a read-only mapping of
the values the run added to `os.environ` from its environment files (see
Environment files). Every step's fingerprint hashes `run.env`. A key the
process environment already holds is not in `run.env` and is not hashed; a
step that must rerun when such a variable changes takes an `Env` input.
`run.artifact(step, suffix)` returns a path for an artifact of the step,
unique to the step and the suffix, and creates its parent directory.

### Step helpers

`Step` provides helpers that run a program in the step's base directory:
`_cmd` runs it to completion, and `_start_cmd` starts
a server and returns a `RunningProcess` once it is ready. The docstrings of
`Command.run` and `Command.start` specify output, options, and readiness.
`RunningProcess.extend(cls, **fields)` creates a deployment of the
`RunningProcess` subclass `cls`, keeping the existing process, URL, output
readers and saved launch settings, and setting the subclass fields.
`_start_on_port` chooses a free port, calls a function for the command and
environment at that port, and retries port collisions as its docstring describes.
A command that cannot start fails with `<step> failed: cannot run <program>:
<reason>`, where `<reason>` is the error's text without its filename.

On Windows, a program `_cmd` or a service names without a directory is found
as a shell finds it: `shutil.which` along the `PATH` the program runs with,
trying each `PATHEXT` extension, the first match winning. A name not found
starts and fails as on any other platform. A program found as a `.cmd` or
`.bat` file runs as `cmd.exe /d /s /c "<file> <arguments>"`, with `cmd.exe`
from `ComSpec`. Each argument is in double quotes, and backslashes before the
closing quote are doubled, so cmd.exe reads spaces and `& | < > ^ ( )`
literally. An argument holding `"`, `%` or a line break fails before starting
with `cannot run <program>: cmd.exe would read <character> in <argument>`.
Roadie's own `git` and `cargo` queries, and POSIX, are unchanged.

Stopping a server signals its process group and every descendant. On Linux
the descendants come from `/proc`; on macOS, where `/proc` is absent, from
`ps -A -o pid=,ppid=`. A `ps` that cannot be run leaves the group signal as
the only one. On Windows, Roadie runs `taskkill /T /PID <pid>`, waits up to
10 seconds, then `taskkill /T /F /PID <pid>`. A console program has no window
to close, so when the first `taskkill` fails, the forced one follows at once.
If `taskkill` cannot run, Roadie kills the process alone.

### Step hooks

A step writer subclasses `Step` or one of its subclasses, and
overrides what its kind needs. Roadie calls:

- `publish(run, value)` after the step builds, not when it is reused; its
  result becomes the step's value. By default it returns `value`.
- `report(run, value)` after the step builds or is reused; raising fails the step.
- `serve(run, value)` on the requested result, before the run tears it down.
- `encode(value)` for the JSON value the record keeps, `matches(recorded)` to
  accept a recorded value for reuse, and `decode(recorded)` to restore the
  value from it. By default both use a Pydantic `TypeAdapter` for the step's
  value type `T`, so a tuple comes back as a tuple and a dictionary key comes
  back as its declared type. A step class with no concrete `T` keeps the JSON
  value as decoded. A recorded value that is not a valid `T` fails the step.
- `output_fingerprint(fingerprint, value)` for the step's output fingerprint;
  by default a digest of the value.
- `call_arguments()` for the positional and keyword arguments `--dry` shows;
  by default every attribute that is not `None`, as `name=value`. A group
  shows its members positionally.

A step class sets these class attributes:

- `reusable = False`: the step is never reused.
- `recorded = False`: the kind keeps no record; the step's output fingerprint
  is its own fingerprint.
- `deferred = True`: the kind is deferred.
- `serves = True`: the kind serves its requested result. The run releases
  its lock and prints its total before `serve` is called on it. Its commands
  read standard input from the null device, and an interrupt names it while
  it is live.
- `keeps_stdin = True`: a requested service inherits standard input, and
  Roadie leaves the input to the service.

### Input fingerprints

An input is an instance of a subclass of `Input`, which
implements `fingerprint(base_dir) -> str`: a digest of what it names, seen
from the step's base directory. `run_state` keeps an input's
state for the length of a run; its docstring specifies it.

`Input.declared_files(base_dir)` returns the files its fingerprint
reads, as paths seen from the step's base directory. It is empty by
default. `Files`, `CargoPackage`, `NodeEnv` and `PnpmPackage` return
the files their listings name: for `Files` the named files and the
files under its directories, for `CargoPackage` and `PnpmPackage`
also the files of the workspace packages they depend on, and for
`NodeEnv` and `PnpmPackage` the workspace manifests and lockfiles
their fingerprints cover.

## Implementation

### Packages

`roadie.build` is the build-file API. `roadie.engine` loads and runs build
files and defines the extension points, `Step` and `Input`; it never imports
`roadie.build` or `roadie.cli`. `roadie.cli` is the command.
`roadie.system` holds every difference between operating systems and
imports nothing from Roadie. It offers operations and capabilities, never
the platform's name, so no other package branches on the platform. Ruff's
`banned-api` rule enforces it: platform checks, platform-only modules and
POSIX-only process calls fail `ruff check` outside `roadie.system` and the
tests' shared support module.

### Step fingerprints

A step's fingerprint is a SHA-256 digest of:

- its class, by module and qualified name; a class defined in a build file
  is `roadie:<path relative to the project root>.<qualname>`;
- a hash of the source files of the modules that define the classes of the
  step's class hierarchy, and of Roadie's own modules, each keyed by its
  module name. The hierarchy includes standard-library modules (`abc`,
  `typing`). A class defined in a build file adds that file, keyed by
  `roadie:<path relative to the project root>`;
- its base directory, relative to the project root;
- the values of `run.env`;
- its plain attributes; a `Path` inside the project root counts as its
  relative path in POSIX form;
- the fingerprints of its inputs;
- the output fingerprints of its dependencies.

### Dry run output

`--dry` prints one line per step in plan order:
`<name> = <Class>(<arguments>)` followed by `# reuse`, `# run`, or
`# not started` as described under [Command line](#command-line).
`<arguments>` are the step's call arguments: by default every
attribute that is not `None`, as `name=value`. A group shows its members
positionally. A step argument is shown by its name.

### Records

A build file's record is `<root>/target/roadie/<directory>/build.record.json`,
where `<directory>` is the build file's directory relative to the project
root (none for the root itself; `_outside/<12 hex digits of a digest of the
path>` when outside it). The file holds a format version and its entries,
both read through a Pydantic model. Each entry maps a variable or derived
name to its step fingerprint, its output fingerprint, its encoded value, and the
names of the artifact files `run.artifact` returned while the step built. A
reused step keeps those names. A record of another version counts as empty,
so its steps rebuild. A record that cannot be read counts as empty too, and
Roadie prints `ignoring unreadable record <path>: <reason>` once per record
file per run, so a damaged file never fails the run. The reason is `invalid
JSON`, `not a Roadie record`, or the operating system's message when the file
cannot be read.

A successful step replaces its entry; entries the build file no longer
defines, whether a variable or a derived name, are dropped. A failed step
writes nothing. The file is written through a temporary file and renamed.

### Artifacts

`run.artifact(step, suffix)` returns
`<root>/target/roadie/<directory>/<variable><suffix>` and adds that file's
name to the step's record entry. `<directory>` is the same as for the step's
record, and `<variable>` is the step's variable or derived name.

A **sweep** deletes leftovers from `target/roadie/`, at most once a day.

When it runs: after a successful run, while that run still holds the lock.
`<root>/target/roadie/swept` holds the time of the last sweep. Roadie sweeps
when that time is more than 24 hours old, has no timezone, or cannot be read,
and then writes the current time. When the file is missing, Roadie writes it
and does not sweep. A failed run never sweeps.

What it deletes:

- in every record directory, each file that no record entry lists. That
  includes the artifacts of unnamed steps and the files of a record of
  another version;
- every record directory whose build file no longer exists. In the root
  directory, only the record and the artifacts go; the lock and `swept` stay.
  A directory under `_outside` always stays, because its name does not say
  where its build file is; its unlisted files are still deleted.

### Developing on Windows

Roadie's own checks run pytest with one worker per CPU, because most of the
suite's time on Windows goes to starting processes. The tests need no admin
rights; do not run them elevated.

Windows makes symlinks only in Developer Mode or with admin rights. A test
that makes symlinks probes once whether it can, and skips with `symlinks need
Windows Developer Mode or admin rights` when it cannot. Defender's real-time
scan of every file a process opens slows each import and each process start.

`scripts\setup-windows.cmd` sets a machine up for both. It needs PowerShell 7
(`pwsh` on PATH) and stops naming it when it is missing. Run it as yourself,
not elevated. It resolves, as your account, the checkout, uv's cache and
Python installs, the Python the `.venv` is based on, and pytest's temporary
folders, then asks Windows once to elevate. Elevated, it turns on Developer
Mode and adds those folders to Defender's exclusions; folders, not programs,
so `python.exe` and `git.exe` are still scanned elsewhere. It prints what it
did, then whether Python can make symlinks yet; when it cannot, it shows
Python's error, and signing out and back in may help. It exits with status 1 when Windows does not elevate or either
change fails, naming the cause; organization-managed Defender can refuse
exclusions. A checkout on a Dev Drive needs no exclusions, since Defender
scans it in performance mode.
