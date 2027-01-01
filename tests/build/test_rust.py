import json
import subprocess
import sys
from pathlib import Path

import pytest
from support import FIXTURES, execute, is_posix, isolate_repo, posix_only

from roadie.build import CargoPackage, RustBinary, Step
from roadie.build import rust as cargo
from roadie.engine.errors import RoadieError, StepFailed
from roadie.engine.inputs import run_scope


# (spec) Cargo workspace queries
def test_cargo_package_discovery_is_module_neutral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    packages = [
        {
            "name": "core",
            "manifest_path": str(root / "core/Cargo.toml"),
            "dependencies": [],
        },
        {
            "name": "lang",
            "manifest_path": str(root / "lang/Cargo.toml"),
            "dependencies": [],
        },
        {
            "name": "desktop",
            "manifest_path": str(root / "desktop/Cargo.toml"),
            "dependencies": [{"name": "lang"}],
        },
    ]

    def fake_run(*_args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["cwd"] == root
        return subprocess.CompletedProcess(
            args=(),
            returncode=0,
            stdout=json.dumps({"workspace_root": str(root), "packages": packages}),
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert cargo.cargo_rust_packages(root) == cargo.CargoWorkspace(
        root,
        (
            cargo.RustPackage("core", Path("core"), ()),
            cargo.RustPackage("lang", Path("lang"), ()),
            cargo.RustPackage("desktop", Path("desktop"), ("lang",)),
        ),
    )


# (spec) Cargo packages
def test_cargo_rust_packages_on_an_invalid_manifest(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text("not [valid\n")
    with pytest.raises(RoadieError) as caught:
        cargo.cargo_rust_packages(tmp_path)
    assert str(caught.value).startswith("cargo metadata failed: ")


# (spec) Cargo packages
def test_cargo_that_cannot_start_fails_with_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(RoadieError) as caught:
        cargo.cargo_rust_packages(tmp_path)
    assert str(caught.value).startswith("cannot run cargo: ")


# (spec) Cargo packages
def test_rustc_that_cannot_start_fails_with_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    _cargo_workspace(root)
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(RoadieError) as caught:
        cargo.CargoPackage("core").fingerprint(root)
    assert str(caught.value).startswith("cannot run rustc: ")


# (spec) Cargo packages
def test_a_failing_rustc_version_names_the_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", "no version")

    monkeypatch.setattr(subprocess, "run", refused)
    with pytest.raises(RoadieError) as caught:
        cargo.CargoPackage("core").fingerprint(tmp_path)
    assert str(caught.value) == "rustc --version failed: no version"


# (spec) Cargo workspace queries
def test_local_dependency_closure_includes_transitive_dependents() -> None:
    packages = (
        cargo.RustPackage("core", Path("services/core"), ()),
        cargo.RustPackage("app", Path("services/app"), ("core",)),
        cargo.RustPackage("other", Path("services/other"), ()),
    )

    assert cargo.select_rust_packages(
        packages, (Path("services/core/src/lib.rs"),)
    ) == ("core", "app")


# (spec) Cargo workspace queries
def test_local_dependency_closure_ignores_unrelated_changes() -> None:
    packages = (
        cargo.RustPackage("core", Path("services/core"), ()),
        cargo.RustPackage("app", Path("services/app"), ("core",)),
    )

    assert cargo.select_rust_packages(packages, (Path("docs/dev.md"),)) == ()


# (spec) Cargo workspace queries
def test_a_changed_root_manifest_or_lockfile_selects_every_package() -> None:
    packages = (
        cargo.RustPackage("core", Path("core"), ()),
        cargo.RustPackage("app", Path("app"), ("core",)),
    )

    assert cargo.select_rust_packages(packages, (Path("Cargo.toml"),)) == ("core", "app")
    assert cargo.select_rust_packages(packages, (Path("Cargo.lock"),)) == ("core", "app")
    assert cargo.select_rust_packages(packages, (Path("app/Cargo.toml"),)) == ("app",)


def _installed_toolchain() -> str | None:
    try:
        listed = subprocess.run(
            ["rustup", "toolchain", "list"], check=True, capture_output=True, text=True
        )
    except FileNotFoundError:
        return None
    names = listed.stdout.split()
    return names[0] if names else None


def _cargo_workspace(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    # Pin a toolchain as a real workspace does: build hosts may install only a
    # pinned toolchain and configure no rustup default.
    toolchain = _installed_toolchain()
    if toolchain is not None:
        (root / "rust-toolchain.toml").write_text(
            f'[toolchain]\nchannel = "{toolchain}"\n'
        )
    (root / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = ["core", "app", "other"]\n'
    )
    members = {
        "core": "",
        "app": 'core = { path = "../core" }\n',
        "other": "",
    }
    for name, deps in members.items():
        package = root / name
        (package / "src").mkdir(parents=True)
        (package / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n\n'
            f"[dependencies]\n{deps}"
        )
        (package / "src" / "lib.rs").write_text(f"// {name}\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)


# (spec) Cargo packages
def test_cargo_package_fingerprint_follows_its_dependency_closure(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    _cargo_workspace(root)
    package = cargo.CargoPackage("app")
    core = cargo.CargoPackage("core")
    original = package.fingerprint(root)
    core_original = core.fingerprint(root)

    (root / "other" / "src" / "lib.rs").write_text("// other changed\n")
    assert package.fingerprint(root) == original
    (root / "app" / "src" / "lib.rs").write_text("// app changed\n")
    assert core.fingerprint(root) == core_original
    (root / "app" / "src" / "lib.rs").write_text("// app\n")
    assert package.fingerprint(root) == original

    (root / "core" / "src" / "lib.rs").write_text("// core changed\n")
    assert package.fingerprint(root) != original
    with_core = core.fingerprint(root)
    assert with_core != core_original

    (root / "core" / "src" / "extra.rs").write_text("// untracked\n")
    with_untracked = core.fingerprint(root)
    assert with_untracked != with_core

    (root / ".gitignore").write_text("*.ignored\n")
    ignored_base = core.fingerprint(root)
    (root / "core" / "src" / "skip.ignored").write_text("// ignored\n")
    assert core.fingerprint(root) == ignored_base

    lock = root / "Cargo.lock"
    lock.write_text(lock.read_text() + "# marker\n" if lock.exists() else "# marker\n")
    assert core.fingerprint(root) != ignored_base


# (spec) Cargo packages
# (spec) Files input
@posix_only
def test_cargo_package_reports_an_unreadable_directory(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    _cargo_workspace(root)
    hidden = root / "core" / "secret"
    hidden.mkdir()
    (hidden / "note.rs").write_text("// hidden\n")
    hidden.chmod(0)
    try:
        with pytest.raises(RoadieError) as error:
            cargo.CargoPackage("core").fingerprint(root)
        completed = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "core"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        warning = next(
            line for line in completed.stderr.splitlines() if line.startswith("warning:")
        )
        assert str(error.value) == f"cannot read {root / 'core'}: {warning}"
    finally:
        hidden.chmod(0o755)


# (spec) Cargo packages
def test_cargo_package_fingerprint_reads_declared_cargo_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    _cargo_workspace(root)
    package = cargo.CargoPackage("core")
    monkeypatch.delenv("RUSTFLAGS", raising=False)
    monkeypatch.delenv("CARGO_PROFILE_DEV_DEBUG", raising=False)
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    baseline = package.fingerprint(root)

    monkeypatch.setenv("RUSTFLAGS", "-Dwarnings")
    assert package.fingerprint(root) != baseline
    monkeypatch.delenv("RUSTFLAGS")
    assert package.fingerprint(root) == baseline

    monkeypatch.setenv("CARGO_PROFILE_DEV_DEBUG", "line-tables-only")
    assert package.fingerprint(root) != baseline
    monkeypatch.delenv("CARGO_PROFILE_DEV_DEBUG")
    assert package.fingerprint(root) == baseline

    monkeypatch.setenv("CARGO_TARGET_DIR", str(root / "custom-target"))
    assert package.fingerprint(root) == baseline


# (spec) Cargo packages
def test_cargo_metadata_and_rustc_run_once_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    _cargo_workspace(root)
    calls: list[str] = []
    real_run = subprocess.run

    def spy(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = args[0] if args else kwargs.get("args")
        if isinstance(command, (list, tuple)) and command and command[0] in {"cargo", "rustc"}:
            calls.append(str(command[0]))
        return real_run(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subprocess, "run", spy)
    package = cargo.CargoPackage("core")
    with run_scope():
        package.fingerprint(root / "app")
        package.fingerprint(root / "core")

    assert calls.count("cargo") == 1
    assert calls.count("rustc") == 1

    # The next run sees a fresh workspace and toolchain.
    with run_scope():
        package.fingerprint(root / "app")

    assert calls.count("cargo") == 2
    assert calls.count("rustc") == 2


# (spec) Cargo packages
def test_cargo_package_in_a_subdirectory_finds_the_workspace_root(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    _cargo_workspace(root)
    workspace = cargo.cargo_rust_packages(root / "app")
    assert workspace.root == root
    package = cargo.CargoPackage("app")
    fingerprint = package.fingerprint(root / "app")
    assert package.fingerprint(root / "core") == fingerprint
    assert package.fingerprint(root) == fingerprint


# (spec) Step kinds
@pytest.mark.parametrize(
    ("package", "fixture", "executable"),
    [
        (
            "api_server",
            "cargo-build-workspace.jsonl",
            "/tmp/roadie-cargo-ws/target/debug/api-server",
        ),
        (
            "sample",
            "cargo-build-sample.jsonl",
            "/tmp/roadie-cargo-sample/sample/target/debug/sample",
        ),
    ],
)
def test_rust_binary_picks_executable_from_captured_cargo_json(
    package: str, fixture: str, executable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[tuple[str, ...]] = []

    def command(
        self: Step[object], *args: str, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        captured.append(args)
        return subprocess.CompletedProcess(
            args, 0, (FIXTURES / fixture).read_text(), ""
        )

    monkeypatch.setattr(Step, "_cmd", command)
    monkeypatch.setattr(
        "roadie.build.rust.CargoPackage.fingerprint",
        lambda self, base_dir: f"package:{self.name}",
    )
    source = Path(executable)
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"binary")
    source.chmod(0o755)
    step = RustBinary(CargoPackage(package))
    copied = execute([step])
    assert copied != source
    assert copied.read_bytes() == b"binary"
    if is_posix:
        assert copied.stat().st_mode == source.stat().st_mode
    assert captured == [
        ("cargo", "build", "--locked", "-p", package, "--message-format=json")
    ]


# (spec) Step kinds
@posix_only
def test_rust_binary_can_be_rebuilt_while_its_previous_program_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    _cargo_workspace(root)
    subprocess.run(["cargo", "generate-lockfile"], cwd=root, check=True, capture_output=True)
    source = root / "app/src/main.rs"
    old = (
        'fn main() { let _ = std::io::stdin().read_line(&mut String::new()); '
        'println!("old"); }'
    )
    source.write_text(old)
    monkeypatch.chdir(root)
    binary = RustBinary(CargoPackage("app"))
    binary.name = binary.variable = "app"
    binary.base_dir = root
    executable = execute([binary], root=root)
    with subprocess.Popen([executable], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as running:
        source.write_text('fn main() { println!("new"); }')
        assert execute([binary], root=root) == executable
        assert running.poll() is None
        assert subprocess.check_output([executable], timeout=5).strip() == b"new"
        stdout, _ = running.communicate(b"go\n", timeout=5)
        assert stdout.strip() == b"old"


# (spec) Step kinds
# (spec) Step helpers
def test_a_rust_binary_build_prints_no_cargo_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    executable = root / "app"
    executable.write_bytes(b"binary")
    executable.chmod(0o755)
    line = json.dumps(
        {
            "reason": "compiler-artifact",
            "package_id": "path+file:///tmp/app#app@0.1.0",
            "target": {"kind": ["bin"]},
            "executable": str(executable),
        }
    )
    script = root / "emit_json.py"
    script.write_text(f"print({line!r})\n")
    # On Windows `_cmd` passes the path it finds for `cargo`, and a real
    # `cargo.exe` there wins over a stand-in, so the stand-in replaces any
    # program named `cargo` at `Popen`.
    real_popen = subprocess.Popen

    def popen(args: object, *pargs: object, **kwargs: object) -> subprocess.Popen[str]:
        command = list(args) if isinstance(args, (list, tuple)) else [args]
        if command and Path(str(command[0])).stem.lower() == "cargo":
            command = [sys.executable, str(script), *command[1:]]
        return real_popen(command, *pargs, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("roadie.engine.process.subprocess.Popen", popen)
    monkeypatch.setattr(
        "roadie.build.rust.CargoPackage.fingerprint",
        lambda self, base_dir: "package:app",
    )
    step = RustBinary(CargoPackage("app"))
    step.name = step.variable = "app"
    copied = execute([step], root=root)
    assert copied.read_bytes() == b"binary"
    assert "compiler-artifact" not in capsys.readouterr().out


# (spec) Step kinds
def test_rust_binary_rejects_missing_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "roadie.build.rust.CargoPackage.fingerprint",
        lambda self, base_dir: f"package:{self.name}",
    )
    monkeypatch.setattr(
        Step, "_cmd", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "", "")
    )
    with pytest.raises(StepFailed, match="produced no executable"):
        execute([RustBinary(CargoPackage("missing"))])


# (spec) Step kinds
def test_rust_binary_rejects_several_executables(monkeypatch: pytest.MonkeyPatch) -> None:
    message = (
        json.dumps(
            {
                "reason": "compiler-artifact",
                "package_id": "path+file:///tmp/app#app@0.1.0",
                "target": {"kind": ["bin"]},
                "executable": "/tmp/one",
            }
        )
        + "\n"
        + json.dumps(
            {
                "reason": "compiler-artifact",
                "package_id": "path+file:///tmp/app#app@0.1.0",
                "target": {"kind": ["bin"]},
                "executable": "/tmp/two",
            }
        )
        + "\n"
    )
    monkeypatch.setattr(
        "roadie.build.rust.CargoPackage.fingerprint",
        lambda self, base_dir: f"package:{self.name}",
    )
    monkeypatch.setattr(
        Step,
        "_cmd",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, message, ""),
    )
    with pytest.raises(StepFailed, match="produced multiple executables"):
        execute([RustBinary(CargoPackage("app"))])


# (spec) Cargo packages
def test_a_package_missing_from_the_workspace_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path("/tmp/workspace")
    monkeypatch.setattr(
        cargo,
        "_snapshot",
        lambda directory: cargo.CargoSnapshot(
            cargo.CargoWorkspace(root, (cargo.RustPackage("core", Path("core"), ()),)),
            "rustc 1.0.0",
        ),
    )
    with pytest.raises(RoadieError, match="cargo package 'missing' is not in the workspace"):
        CargoPackage("missing").fingerprint(root)


# (spec) Step kinds
# (spec) Reusing a step
def test_rust_binary_is_rebuilt_when_its_recorded_copy_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    isolate_repo(monkeypatch, root)
    source = root / "compiler-output"
    source.write_bytes(b"v1")
    source.chmod(0o755)
    message = (
        json.dumps(
            {
                "reason": "compiler-artifact",
                "package_id": "path+file:///tmp/app#app@0.1.0",
                "target": {"kind": ["bin"]},
                "executable": str(source),
            }
        )
        + "\n"
    )
    calls: list[tuple[str, ...]] = []

    def command(self: Step[object], *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, message, "")

    monkeypatch.setattr(Step, "_cmd", command)
    monkeypatch.setattr("roadie.build.rust.CargoPackage.fingerprint", lambda self, base_dir: "package:app")
    step = RustBinary(CargoPackage("app"))
    step.name = step.variable = "app"
    first = execute([step])
    assert first.read_bytes() == b"v1"
    execute([step])
    assert len(calls) == 1
    first.write_bytes(b"tampered")
    execute([step])
    assert len(calls) == 2
    assert first.read_bytes() == b"v1"
