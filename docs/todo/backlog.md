# Backlog

Planned work that [the spec](../spec.md) does not describe. Each item is one
bullet, except the input-enforcement design, which is moved whole.

## Features

- The rest of input enforcement (the design below).
- A project-root override (`config(root=...)`) for a project whose root is not
  its git top level.
- A cargo-nextest test step that reads the runner's JUnit report into
  `TestResults`.
- The interrupt tests pass when pytest starts in the background: a shell's
  `&` leaves SIGINT ignored, so `raise_signal(SIGINT)` and
  `_thread.interrupt_main()` do nothing, and each test waits out its child's
  60-second sleep (7.5 minutes for the suite). A session fixture installs
  `signal.default_int_handler` and restores the previous handler; child
  sleeps match the watchers' 10-second limit.
- `test_a_server_that_prints_five_megabytes_keeps_under_one` fails in the
  full suite on `bbox` (`assert 2180174 < 1000000`, two runs of two) and
  passes alone, and fails now and then on a 32-CPU machine; the cause is
  unconfirmed (`docs/todo/builds.md` Facts, 2026-11-22 and 2027-01-01).
- A build file names modules; every manifest with its own version in a
  module's tree, down to any nested module, follows the module's version or
  has none; vendored manifests can be left out.
- A service can start on a port that turns out to be taken. A function
  separate from `_start_cmd`, which only starts a process, takes the
  service's command and environment as a function of the port, a preferred
  port, and an attempt cap. It starts the service on the preferred port, or on
  a free one if that is busy, and tries again on a new free port when the
  attempt fails because the port was busy. The service says so with a
  declared exit code. Without one, the process exiting before it is ready
  while something else now listens on its port counts as busy. The result
  holds the URL of the port that worked. Tests take the preferred port first,
  free that port of an earlier listener, and reach the cap (Niva's Jammer
  `dev` stack).
- A dev stack restarts a service when one of its declared inputs is saved: it
  builds first, so a failed build leaves the service up, and quick saves cause
  one rebuild. A setting on the service in the build file turns this on. It
  needs R20's restart.
- In a stack that restarts on save, a service that crashes leaves the stack up.
  Roadie says it is down and starts it again after the next relevant save.
- Niva, when it upgrades Roadie past R20: take the backend as a service of
  `dev`, and drop the port swap in `WebDevServer` and the Vite plugin
  `jammer/web/dev-backend.ts` with its `b` and `q` keys, which no longer get
  the terminal.
- Niva, when it upgrades Roadie past CQ3: import the process helpers and
  `cargo_executable` from `roadie.build`, and run `gh` through `Command`
  instead of passing a step to `_gh_json`. Its `ContractFuzz` calls
  `self._check_cmd(completed)`, which CQ3 removed. Either Roadie gives
  `Command` a public exit check, or `ContractFuzz` raises its own failure.
- Resume Windows tests: fix `test_ctrl_c_stops_a_requested_service_that_outlives_it`
  on a Windows machine (CI's Python 3.15.2 worker crashed with
  `keyboard-interrupt`; `87311d1` holds the unverified start), then restore
  `windows-latest` to CI's matrix.
- Share one JUnit reader between `Pytest` and Niva's `ContractFuzz`, after
  the naming and aggregation differences are settled (7).
- Niva, when it upgrades Roadie past CQ8: mark its steps' attributes
  `Attribute[...]` and declare their other fields, about 29 steps
  including `jammer/ops/jammer_build/steps.py:77`'s
  `files: Files = field(init=False)`.
- Niva, when it upgrades Roadie past CQ6: drop its three environment-file
  readers (`forge/forge/build_box.py`, `forge/forge/environment.py`,
  `jammer/ops/pulumi_util.py`), since steps then read the run's values from
  `os.environ`, and change any `report` or `serve` override to take `run`.
- Niva, in its own change spec: declare helper-code and Node inputs (3);
  compose Jammer's process and storage owners (9); one workspace-version
  reader (10); distinct mypy cache directories from one helper (H5).

## User manual

Guidance taken out of the spec because it follows from the rules.

- For a step to rerun when an environment variable changes, take an `Env`
  input, as in `Bundle(mode=Env("MODE"))`. An unset variable differs from
  an empty one.
- A rebuilt `File` whose content is unchanged leaves its consumers reusable.
- A Python upgrade reruns every step: the code hash covers `abc` and `typing`.
- A requested service keeps the terminal's standard input, so a dev server
  can read keystrokes.
- A failed `Tests` step records nothing, so failures are never replayed.
- A step that is not reusable, such as a service, builds on every run, and
  its consumers can still be reused.
- A `Group` lets one result stand for several steps.

## Input and output kinds not built

- `Dir(path)` input: a directory's tracked content, fingerprinted by git tree
  id.
- `Host(label)` input: the class of machine a step needs.
- `GitCommit` input: a commit SHA, which differs on every commit, so a step
  that takes it never matches an earlier run.
- `Image(tag)` output: a container image a step built.

## Enforcing declared inputs

What R18 leaves out:

- When an enforcement run happens (nightly, or on a change to Roadie
  or a step's code).
- `Files(code=..., data=...)`: separating a step's code from the data
  it checks.
- The restricted tree mode: running a step in a directory holding
  only its declared inputs.
- Marking earlier verdicts unverified when an enforcement run finds
  an undeclared read.
- Tracing on macOS or Windows.
- Tracing services and reads by Roadie's own process.
- Niva's move to `--enforce`, which is Niva's change.
