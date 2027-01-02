# Changelog

## 0.2.0 (2027-01-02)

Roadie now builds steps in parallel and can keep a dev stack up to date as you
edit. Upgrading from 0.1.2 needs changes to most custom steps and to some
commands.

### Check this first: mark custom step attributes

Declare what a custom step builds from with `Attribute[...]`:

```python
@dataclass(eq=False)
class Emitter(File):
    text: Attribute[str] = "hello"    # was: text: str = "hello"
    source: Attribute[File | None] = None
```

**An unmarked plain value gives no error.** Roadie no longer treats it as part
of what the step depends on, so changing it reuses the old result. Such a value
is also missing from the step's line in `roadie --dry`. An unmarked public field
that holds a step or an input fails, as does an instance variable the class does
not declare.

### Other breaking changes

Command line:

- Name the build file with `-f`: `roadie web test` is now `roadie -f web test`,
  and `roadie .` is now `roadie`. Every other word names a result, so one run
  can build several.
- A second run in the same project waits for the first instead of failing.
  `--dry` waits too.
- Steps run in parallel, and each output line starts with `[<step>]`. Use
  `--jobs 1` for the previous behavior.

Build files:

- `File(output=...)` is now `File(copy_to=...)`.
- `Release(PyProject("."))` is now `Release(".")`. `PyProject` is no longer
  exported.
- `config(env=...)` works only in the root build file, and its values apply to
  the whole run.
- A variable already set in the environment now wins over an environment file.
- `include()` returns a step instead of a plain namespace. Results are still
  its attributes, but a result named like a member of `Step` is refused.
- `Files` fails on a directory that git ignores. Depend on the step that builds
  it instead.
- `Files` no longer follows symbolic links. It records where a link points, so
  an edit to the linked file is not noticed unless you declare that file too.

Custom steps and services:

- The `report` and `serve` hooks take the run first: `report(self, run, value)`
  and `serve(self, run, value)`.
- A requested service no longer receives keyboard input, because Roadie reads
  commands from the terminal. Set `keeps_stdin = True` on the service class to
  give the input back to it.

### New

Dev stacks:

- Set `restart_on_save = True` on a service to rebuild and restart it when you
  save a file it depends on. A failed build leaves the running service up.
- Type `r` to restart services, `r <name>` for one, `s` for status, `q` to stop
  and `h` for help. `roadie --restart <name>` does it from another terminal.
- After an edit to `build.py`, a restart builds with the new file first, then
  replaces the whole stack.
- The run ends, naming the service, when any service exits unexpectedly. One
  with `restart_on_save` is marked down instead and waits for your next save.
- A service can start on a free port when its preferred one is taken, through
  `_start_on_port`.

Command line:

- `--list` prints the results, and `--jobs` sets how many steps run at once.
- `name=value` passes a parameter to steps that take a `Param`.
- `--report` records a run as JSON lines, and `--summary` prints one as Markdown.
- `--enforce` (Linux, needs `strace`) fails a step whose commands read project
  files it does not declare.

Build files:

- New steps: `Directory`, `UserApproval` and `UserTask`.
- New inputs: `Env`, `NodeEnv`, `PnpmPackage` and `Param`.
- `default_step` picks what `roadie` builds with no result named, and `setup`
  marks a step that every run builds first.
- `Release` also reads versions from `Cargo.toml` and `package.json`.

### Fixed

- Editing a step class defined in `build.py` now reruns its steps.
- Ctrl-C or SIGTERM could, rarely, be ignored or leave Roadie hanging.

### Known issue

Editing a helper module that a step calls does not rerun the step. Until this is
fixed, declare the helper as an input with `Files`.
