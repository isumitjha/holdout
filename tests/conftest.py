import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from holdout.cli import main

HERE = Path(__file__).parent


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def write(root, files):
    """Write `files` (name: text, or bytes) under `root`."""
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content)


def commit(repo, message="Change"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)


def holdout(capfd, *args, stdin=None):
    """Run holdout with `args` and `stdin` (bytes) on its standard input: (exit status, output,
    error output)."""
    with tempfile.TemporaryFile() as file:
        wrapper = io.TextIOWrapper(file)
        if stdin is not None:
            file.write(stdin)
            file.seek(0)
            sys.stdin = wrapper
        try:
            code = main([str(arg) for arg in args])
        except SystemExit as exc:
            code = exc.code
        finally:
            sys.stdin = sys.__stdin__
            wrapper.detach()
        if stdin is not None:
            # holdout leaves nothing of the key readable on its standard input.
            assert os.pread(file.fileno(), 100, 0) == b""
    out, err = capfd.readouterr()
    return code, out, err


def clean(repo):
    """Only the main worktree is left, and nothing in the temporary folder."""
    worktrees = git(repo, "worktree", "list", "--porcelain").count("worktree ")
    return worktrees == 1 and not any((repo.parent / "tmp").iterdir())


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository with one commit, isolated from the user's git config, as the current folder.
    Temporary folders go to tmp_path / "tmp", a symlink, as /tmp is on macOS."""
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Alice\n\temail = alice@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GITHUB_ACTIONS", "GITHUB_EVENT_NAME", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "real-tmp").mkdir()
    (tmp_path / "tmp").symlink_to(tmp_path / "real-tmp")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    path = tmp_path / "repo"
    git(tmp_path, "init", "-q", "-b", "main", str(path))
    write(path, {"calc.py": "def add(a, b):\n    return a + b\n"})
    commit(path, "Add calc")
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def fake_age(tmp_path, monkeypatch):
    """The stand-in for age in fake_age.py, first on PATH. Returns a function that makes a key
    pair: (public key, path of the private key)."""
    folder = tmp_path / "fake-bin"
    folder.mkdir()
    script = folder / "age"
    script.write_text(f"#!{sys.executable}\n" + (HERE / "fake_age.py").read_text())
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")

    def pair(name="ci"):
        key = tmp_path / f"{name}.key"
        key.write_text(f"# a key for tests\nFAKE-SECRET-KEY-{name}\n")
        return f"fake1{name}", key

    return pair


@pytest.fixture
def real_age(tmp_path):
    """Key pairs from the real age-keygen. Skipped where age is not installed, unless
    HOLDOUT_REQUIRE_AGE is set, as in the CI job that installs it."""
    if not (shutil.which("age") and shutil.which("age-keygen")):
        if os.environ.get("HOLDOUT_REQUIRE_AGE"):
            pytest.fail("age and age-keygen must be on PATH when HOLDOUT_REQUIRE_AGE is set")
        pytest.skip("age is not installed")

    def pair(name="ci"):
        key = tmp_path / f"{name}.key"
        subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
        found = subprocess.run(
            ["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True
        )
        return found.stdout.strip(), key

    return pair


@pytest.fixture(params=["stand-in", "age"])
def keys(request):
    """Key pairs for the stand-in and, where it is installed, for the real age."""
    return request.getfixturevalue("fake_age" if request.param == "stand-in" else "real_age")
