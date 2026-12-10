import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import clean, commit, git, holdout, write

from holdout.cli import BUNDLE, IGNORE_TEXT, MANIFEST, NOTE, digest

CLI = Path(__file__).parent.parent / "src" / "holdout" / "cli.py"
OWN = {".gitignore", NOTE, MANIFEST, BUNDLE}
TESTS = {
    "test_refund.py": "def test_refund():\n    assert True\n",
    "data file.txt": "spaces\n",
    "-dash.txt": "leading dash\n",
    "-sub folder/test_deep.py": "def test_deep():\n    pass\n",
    "fixtures/blob.bin": bytes(range(256)),
}


def seal(capfd, recipient, *args, folder="tests/acceptance"):
    command = ["--command", "pytest -q tests/acceptance"] if "--command" not in args else []
    return holdout(capfd, "seal", "--recipient", recipient, *command, *args, "--", folder)


def listing(folder):
    return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()}


def test_seal_and_unseal_round_trip(repo, capfd, keys):
    recipient, key = keys()
    folder = repo / "tests" / "acceptance"
    write(folder, TESTS)
    (folder / "-sub folder" / "test_deep.py").chmod(0o755)
    write(folder, {"__pycache__/test_refund.cpython-313.pyc": b"compiled"})
    code, out, _ = seal(capfd, recipient)
    assert code == 0
    assert "sealed 5 files into tests/acceptance/holdout.age and removed them." in out
    assert listing(folder) == OWN
    assert not (folder / "-sub folder").exists()
    manifest = json.loads((folder / MANIFEST).read_text())
    assert manifest == {
        "holdout": 1,
        "recipients": [recipient],
        "command": "pytest -q tests/acceptance",
        "runner": "pytest",
        "directory": ".",
        "sha256": digest((folder / BUNDLE).read_bytes()),
        "files": sorted(
            digest(data if isinstance(data, bytes) else data.encode()) for data in TESTS.values()
        ),
        "visible": [],
    }
    assert (folder / ".gitignore").read_text() == IGNORE_TEXT
    assert "holdout unseal tests/acceptance" in (folder / NOTE).read_text()
    git(repo, "add", "-A")
    assert git(repo, "status", "--porcelain").splitlines() == sorted(
        f"A  tests/acceptance/{name}" for name in OWN
    )
    commit(repo, "Seal the acceptance tests")

    code, out, _ = holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")
    assert code == 0
    assert "unsealed 5 files into tests/acceptance." in out
    assert listing(folder) == OWN | set(TESTS)
    for name, content in TESTS.items():
        expected = content if isinstance(content, bytes) else content.encode()
        assert (folder / name).read_bytes() == expected
    assert os.access(folder / "-sub folder" / "test_deep.py", os.X_OK)
    assert not os.access(folder / "test_refund.py", os.X_OK)
    # Unsealed files cannot be added to git by mistake.
    git(repo, "add", "-A")
    assert git(repo, "status", "--porcelain") == ""
    assert clean(repo)

    # Sealing again keeps the keys and command, with a new bundle.
    write(folder, {"test_new.py": "def test_new():\n    pass\n"})
    old = (folder / BUNDLE).read_bytes()
    code, out, _ = holdout(capfd, "seal", "tests/acceptance")
    assert code == 0
    assert "sealed 6 files" in out
    assert (folder / BUNDLE).read_bytes() != old
    manifest = json.loads((folder / MANIFEST).read_text())
    assert (manifest["recipients"], manifest["command"]) == (
        [recipient],
        "pytest -q tests/acceptance",
    )
    assert listing(folder) == OWN


def test_unseal_with_the_wrong_key_fails_without_showing_it(repo, capfd, keys):
    recipient, _ = keys("ci")
    _, other = keys("other")
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    assert seal(capfd, recipient)[0] == 0
    code, out, err = holdout(capfd, "unseal", "--key-file", other, "tests/acceptance")
    assert code == 2
    assert "the key does not match any of the keys tests/acceptance/holdout.age is encrypted" in err
    secret = other.read_text().splitlines()[-1]
    assert secret not in out + err
    assert listing(repo / "tests/acceptance") == OWN


def test_a_changed_bundle_is_refused(repo, capfd, keys):
    recipient, key = keys()
    folder = repo / "tests/acceptance"
    write(folder, {"test_a.py": "x = 1\n" * 50})
    assert seal(capfd, recipient)[0] == 0
    bundle = bytearray((folder / BUNDLE).read_bytes())
    middle = len(bundle) * 3 // 4
    bundle[middle] = ord("A") if bundle[middle] != ord("A") else ord("B")
    (folder / BUNDLE).write_bytes(bundle)
    code, _, err = holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")
    assert code == 2
    assert "tests/acceptance/holdout.age does not match the SHA-256 in holdout.json" in err
    assert holdout(capfd, "verify", "tests/acceptance")[0] == 1
    # With the manifest updated as well, age itself refuses the changed file.
    manifest = json.loads((folder / MANIFEST).read_text())
    manifest["sha256"] = digest(bytes(bundle))
    (folder / MANIFEST).write_text(json.dumps(manifest))
    code, out, err = holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")
    assert code == 2
    assert "could not decrypt tests/acceptance/holdout.age: it is damaged" in err
    assert key.read_text().splitlines()[-1] not in out + err
    assert listing(folder) == OWN


def test_files_that_do_not_match_the_manifest_are_refused(repo, capfd, keys):
    recipient, key = keys()
    folder = repo / "tests/acceptance"
    write(folder, {"test_a.py": "x = 1\n", "test_b.py": "x = 2\n"})
    assert seal(capfd, recipient)[0] == 0
    manifest = json.loads((folder / MANIFEST).read_text())
    manifest["files"] = manifest["files"][:1]
    (folder / MANIFEST).write_text(json.dumps(manifest))
    code, _, err = holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")
    assert code == 2
    assert "the files in tests/acceptance/holdout.age do not match the SHA-256 hashes" in err
    code, out, _ = holdout(capfd, "verify", "--key-file", key, "tests/acceptance")
    assert code == 1
    assert "do not match the SHA-256 hashes in holdout.json" in out
    assert listing(folder) == OWN


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--command", "pytest", "--", "tests/acceptance"], "give CI's age public key"),
        (["--recipient", "fake1ci", "--", "tests/acceptance"], "give the command that runs"),
        (["--recipient", "fake1ci", "--command", "", "--", "tests/acceptance"], "command is empty"),
        (["--recipient", "fake1ci", "--command", "pytest '", "--", "tests/acceptance"], "split"),
        (["--recipient", "a\nb", "--command", "pytest", "--", "tests/acceptance"], "on one line"),
        (["--recipient", "nope", "--command", "pytest", "--", "tests/acceptance"], "malformed"),
        (["--recipient", "fake1ci", "--command", "pytest", "--", "missing"], "not a folder"),
        (["--recipient", "fake1ci", "--command", "pytest", "--", "."], "inside the repository"),
        (["--recipient", "fake1ci", "--command", "pytest", "--", "../x"], "inside the repository"),
        (["--recipient", "fake1ci", "--command", "pytest", "--", "empty"], "no files to seal"),
    ],
)
def test_seal_errors_exit_two_and_change_nothing(repo, capfd, fake_age, args, message):
    fake_age()
    (repo / "empty").mkdir()
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    code, _, err = holdout(capfd, "seal", *args)
    assert code == 2
    assert message in err
    assert listing(repo / "tests/acceptance") == {"test_a.py"}


def test_seal_refuses_symlinks_and_a_gitignore_it_did_not_write(repo, capfd, fake_age, tmp_path):
    recipient, _ = fake_age()
    folder = repo / "tests/acceptance"
    write(folder, {"test_a.py": "x = 1\n"})
    (folder / "linked.py").symlink_to(tmp_path / "gitconfig")
    code, _, err = seal(capfd, recipient)
    assert code == 2
    assert "tests/acceptance/linked.py is a symbolic link" in err
    (folder / "linked.py").unlink()
    (folder / ".gitignore").write_text("*.log\n")
    code, _, err = seal(capfd, recipient)
    assert code == 2
    assert ".gitignore was not written by holdout" in err
    assert listing(folder) == {"test_a.py", ".gitignore"}


def test_seal_warns_when_the_files_are_in_git_history(repo, capfd, fake_age):
    recipient, _ = fake_age()
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    code, out, _ = seal(capfd, recipient)
    assert code == 0
    assert "in git" not in out
    write(repo / "tests/other", {"test_b.py": "x = 2\n"})
    commit(repo, "Add a test")
    code, out, _ = seal(capfd, recipient, folder="tests/other")
    assert code == 0
    assert "holdout: some of them are in git history, where anyone with the repository" in out
    write(repo / "tests/staged", {"test_c.py": "x = 3\n"})
    git(repo, "add", "tests/staged")
    code, out, _ = seal(capfd, recipient, folder="tests/staged")
    assert code == 0
    assert "holdout: some of them are staged in git; unstage them" in out


def test_seal_records_the_folder_the_command_runs_in(repo, capfd, fake_age, monkeypatch):
    recipient, key = fake_age()
    write(repo / "web/tests/hidden", {"a.test.ts": "x\n"})
    monkeypatch.chdir(repo / "web")
    assert seal(capfd, recipient, "--command", "npx vitest run", folder="tests/hidden")[0] == 0
    manifest = json.loads((repo / "web/tests/hidden" / MANIFEST).read_text())
    assert (manifest["directory"], manifest["runner"]) == ("web", "vitest")
    # Sealed again from elsewhere, without a command, they stay.
    assert holdout(capfd, "unseal", "--key-file", key, "tests/hidden")[0] == 0
    monkeypatch.chdir(repo)
    assert holdout(capfd, "seal", "web/tests/hidden")[0] == 0
    manifest = json.loads((repo / "web/tests/hidden" / MANIFEST).read_text())
    assert (manifest["directory"], manifest["runner"]) == ("web", "vitest")


def test_age_warnings_are_shown_when_sealing(repo, capfd, fake_age, tmp_path):
    recipient, _ = fake_age()
    wrapper = tmp_path / "fake-bin" / "age"
    wrapper.write_text(
        wrapper.read_text().replace(
            "    body = base64",
            '    print("age: warning: an old key", file=sys.stderr)\n    body = base64',
        )
    )
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    code, _, err = seal(capfd, recipient)
    assert (code, err) == (0, "age: warning: an old key\n")


def test_unseal_never_overwrites_or_writes_outside_the_folder(repo, capfd, fake_age, tmp_path):
    recipient, key = fake_age()
    folder = repo / "tests/acceptance"
    write(folder, {"sub/test_a.py": "x = 1\n"})
    assert seal(capfd, recipient)[0] == 0
    write(folder, {"sub/test_a.py": "mine\n"})
    code, _, err = holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")
    assert code == 2
    assert "tests/acceptance already has 1 file of the bundle" in err
    assert (folder / "sub/test_a.py").read_text() == "mine\n"
    (folder / "sub/test_a.py").unlink()
    (folder / "sub").rmdir()
    (folder / "sub").symlink_to(tmp_path)
    code, _, err = holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")
    assert code == 2
    assert "sub/test_a.py leads out of" in err
    assert not (tmp_path / "test_a.py").exists()


@pytest.mark.parametrize(
    "path", ["../escape.py", "/abs.py", "a/../../b.py", "holdout.json", "", "x/.git/config"]
)
def test_a_bundle_with_unsafe_paths_is_refused(repo, capfd, fake_age, tmp_path, path):
    recipient, key = fake_age()
    folder = repo / "tests/acceptance"
    write(folder, {"test_a.py": "x = 1\n"})
    assert seal(capfd, recipient)[0] == 0
    payload = json.dumps(
        {
            "holdout": 1,
            "salt": "00" * 16,
            "files": [{"path": path, "executable": False, "data": ""}],
        }
    )
    age = tmp_path / "fake-bin" / "age"
    subprocess.run(
        [str(age), "-r", recipient, "-o", str(folder / BUNDLE)], input=payload.encode(), check=True
    )
    manifest = json.loads((folder / MANIFEST).read_text())
    manifest |= {"sha256": digest((folder / BUNDLE).read_bytes()), "files": [digest(b"")]}
    (folder / MANIFEST).write_text(json.dumps(manifest))
    code, _, err = holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")
    assert code == 2
    assert "the bundle holds an invalid path" in err
    assert not (repo / "escape.py").exists()
    assert not (tmp_path / "escape.py").exists()


def test_verify(repo, capfd, fake_age):
    recipient, key = fake_age()
    folder = repo / "tests/acceptance"
    write(folder, {"test_a.py": "x = 1\n", "test_b.py": "x = 2\n"})
    assert seal(capfd, recipient)[0] == 0
    code, out, _ = holdout(capfd, "verify", "tests/acceptance")
    assert (code, out) == (
        0,
        "holdout: tests/acceptance: 2 sealed files, holdout.age matches holdout.json.\n",
    )
    code, out, _ = holdout(capfd, "verify", "--key-file", key, "tests/acceptance")
    assert code == 0
    assert "(contents checked with the key)" in out
    # A copy committed somewhere else, and files left in the folder.
    write(repo, {"tests/old/test_copy.py": "x = 2\n", "tests/acceptance/test_c.py": "x = 3\n"})
    commit(repo)
    code, out, _ = holdout(capfd, "verify", "tests/acceptance")
    assert code == 1
    assert out.splitlines() == [
        "holdout: tests/acceptance has problems:",
        "  1 file besides the sealed bundle: seal or delete them",
        "  tests/old/test_copy.py is tracked by git and has the content of a sealed file",
    ]


def test_verify_errors_exit_two(repo, capfd, fake_age):
    recipient, _ = fake_age()
    _, other = fake_age("other")
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    code, _, err = holdout(capfd, "verify", "tests/acceptance")
    assert code == 2
    assert "tests/acceptance is not sealed: cannot read" in err
    assert seal(capfd, recipient)[0] == 0
    assert holdout(capfd, "verify", "--key-file", other, "tests/acceptance")[0] == 2
    (repo / "tests/acceptance" / MANIFEST).write_text('{"holdout": 1}')
    code, _, err = holdout(capfd, "verify", "tests/acceptance")
    assert (code, err) == (2, "holdout: tests/acceptance/holdout.json is not a holdout manifest\n")


def test_verify_in_github_actions_prints_file_names_as_plain_text(
    repo, capfd, fake_age, monkeypatch
):
    recipient, _ = fake_age()
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    assert seal(capfd, recipient)[0] == 0
    write(repo, {"::error::x.py": "x = 1\n"})
    commit(repo)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, out, _ = holdout(capfd, "verify", "tests/acceptance")
    assert code == 1
    first, *_, last = out.splitlines()
    assert first.startswith("::stop-commands::")
    assert last == f"::{first.removeprefix('::stop-commands::')}::"


def test_age_is_never_run_from_a_relative_path_entry(repo, capfd, monkeypatch):
    planted = repo / "age"
    planted.write_text("#!/bin/sh\ntouch planted\n")
    planted.chmod(0o755)
    monkeypatch.setenv("PATH", f".{os.pathsep}/usr/bin{os.pathsep}/bin")
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    code, _, err = seal(capfd, "age1x")
    assert code == 2
    assert "age was not found on PATH" in err
    assert not (repo / "planted").exists()


def test_the_action_can_run_the_script_without_installing_it():
    result = subprocess.run(
        [sys.executable, "-I", str(CLI), "--help"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0
    assert result.stdout.startswith("usage: holdout")


def test_version_comes_from_the_installed_package(capfd):
    from importlib.metadata import version

    code, out, _ = holdout(capfd, "--version")
    assert (code, out) == (0, f"{version('isumitjha-holdout')}\n")


@pytest.mark.parametrize(
    ("folder", "command"),
    [("tests/my tests", "holdout unseal 'tests/my tests'"), ("-t", "holdout unseal -- -t")],
)
def test_the_note_shows_a_command_that_works(repo, capfd, fake_age, folder, command):
    recipient, _ = fake_age()
    write(repo / folder, {"test_a.py": "x = 1\n"})
    assert seal(capfd, recipient, folder=folder)[0] == 0
    assert f"runs `{command}`" in (repo / folder / NOTE).read_text()


def test_seal_refuses_git_folders(repo, capfd, fake_age):
    recipient, _ = fake_age()
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n", "sub/.git/config": "[core]\n"})
    code, _, err = seal(capfd, recipient)
    assert code == 2
    assert "sub/.git/config is not a regular file of the tests" in err


@pytest.mark.parametrize("name", ["g", ".GIT"])
def test_never_seals_the_git_folder(repo, capfd, fake_age, name):
    recipient, _ = fake_age()
    if name == "g":
        (repo / "g").symlink_to(".git")
    elif not (repo / ".GIT").exists():
        pytest.skip("this file system tells .GIT from .git")
    code, _, err = seal(capfd, recipient, folder=name)
    assert code == 2
    assert "into .git" in err or "inside the repository" in err
    assert git(repo, "log", "--oneline") != ""


def test_verify_ignores_empty_files(repo, capfd, fake_age):
    recipient, _ = fake_age()
    write(repo / "tests/acceptance", {"__init__.py": "", "test_a.py": "x = 1\n"})
    assert seal(capfd, recipient)[0] == 0
    write(repo, {"pkg/__init__.py": ""})
    commit(repo)
    assert holdout(capfd, "verify", "tests/acceptance")[0] == 0


def test_unseal_restores_the_gitignore_a_change_removed(repo, capfd, fake_age):
    recipient, key = fake_age()
    folder = repo / "tests/acceptance"
    write(folder, {"test_hidden.py": "x = 1\n"})
    assert seal(capfd, recipient)[0] == 0
    commit(repo)
    git(repo, "rm", "-q", "tests/acceptance/.gitignore")
    commit(repo, "Remove the .gitignore")
    code, out, _ = holdout(capfd, "verify", "tests/acceptance")
    assert code == 1
    assert ".gitignore is missing or changed, so unsealed tests could be committed" in out
    (folder / ".gitignore").symlink_to(repo / "calc.py")
    assert holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")[0] == 0
    assert (folder / ".gitignore").read_text() == IGNORE_TEXT
    assert not (folder / ".gitignore").is_symlink()
    assert "def add" in (repo / "calc.py").read_text()
    git(repo, "add", "-A")
    assert "test_hidden.py" not in git(repo, "status", "--porcelain")


def test_verify_reports_a_changed_gitignore(repo, capfd, fake_age):
    recipient, _ = fake_age()
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    assert seal(capfd, recipient)[0] == 0
    (repo / "tests/acceptance/.gitignore").write_text("*.log\n")
    code, out, _ = holdout(capfd, "verify", "tests/acceptance")
    assert code == 1
    assert ".gitignore is missing or changed" in out


SPLIT = {
    **{f"test_{n}.py": f"def test_{n}(two):\n    assert two == 2\n" for n in range(4)},
    "conftest.py": "import pytest\n\n\n@pytest.fixture\ndef two():\n    return 2\n",
    "data [1].json": "{}\n",
}


def test_share_seals_a_random_part_of_the_tests_and_leaves_the_rest(repo, capfd, keys):
    recipient, key = keys()
    folder = repo / "tests/acceptance"
    write(folder, SPLIT)
    code, out, _ = seal(capfd, recipient, "--share", "0.5")
    assert code == 0
    assert "sealed 2 files" in out
    assert "4 files stay visible, as listed in holdout.json." in out
    manifest = json.loads((folder / MANIFEST).read_text())
    visible = manifest["visible"]
    assert len(visible) == 4
    assert {"conftest.py", "data [1].json"} < set(visible)
    assert listing(folder) == OWN | set(visible)
    # The visible files can be committed; nothing else in the folder can.
    git(repo, "add", "-A")
    added = git(repo, "diff", "--cached", "--name-only", "--", "tests/acceptance").splitlines()
    assert sorted(added) == sorted(f"tests/acceptance/{name}" for name in OWN | set(visible))
    commit(repo)
    assert holdout(capfd, "verify", "tests/acceptance")[0] == 0
    # Sealed again after unsealing, the same files stay visible.
    ignore = (folder / ".gitignore").read_text()
    assert holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")[0] == 0
    assert (folder / ".gitignore").read_text() == ignore
    assert listing(folder) == OWN | set(SPLIT)
    code, out, _ = holdout(capfd, "seal", "tests/acceptance")
    assert code == 0
    assert "sealed 2 files" in out
    assert json.loads((folder / MANIFEST).read_text())["visible"] == visible
    assert listing(folder) == OWN | set(visible)


def test_only_the_sealed_share_runs_with_the_visible_support_files(repo, capfd, fake_age):
    recipient, key = fake_age()
    write(repo / "tests/acceptance", SPLIT)
    command = f"{shlex.quote(sys.executable)} -m pytest -q tests"
    assert seal(capfd, recipient, "--share", "0.5", "--command", command)[0] == 0
    commit(repo)
    code, out, _ = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert code == 0
    assert out.endswith("holdout: Hidden tests: 2 passed, 0 failed, 0 skipped.\n")
    assert clean(repo)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--share", "0"], "expected a number above 0 and at most 1, got '0'"),
        (["--share", "1.5"], "expected a number above 0 and at most 1"),
        (["--share", "half"], "expected a number above 0 and at most 1"),
    ],
)
def test_share_must_be_a_fraction(repo, capfd, fake_age, args, message):
    recipient, _ = fake_age()
    write(repo / "tests/acceptance", SPLIT)
    code, _, err = seal(capfd, recipient, *args)
    assert code == 2
    assert message in err
    assert listing(repo / "tests/acceptance") == set(SPLIT)


def test_share_needs_test_files_and_a_first_seal(repo, capfd, fake_age):
    recipient, _ = fake_age()
    write(repo / "tests/acceptance", {"conftest.py": "x = 1\n"})
    code, _, err = seal(capfd, recipient, "--share", "0.5")
    assert code == 2
    assert "tests/acceptance has no test files to choose from" in err
    write(repo / "tests/acceptance", SPLIT)
    assert seal(capfd, recipient)[0] == 0
    write(repo / "tests/acceptance", {"test_new.py": "x = 1\n"})
    code, _, err = seal(capfd, recipient, "--share", "0.5")
    assert code == 2
    assert "--share only applies the first time a folder is sealed" in err


def test_manifests_without_visible_files_still_load(repo, capfd, fake_age):
    recipient, key = fake_age()
    write(repo / "tests/acceptance", {"test_a.py": "x = 1\n"})
    assert seal(capfd, recipient)[0] == 0
    manifest = json.loads((repo / "tests/acceptance" / MANIFEST).read_text())
    del manifest["visible"]
    (repo / "tests/acceptance" / MANIFEST).write_text(json.dumps(manifest))
    assert holdout(capfd, "verify", "--key-file", key, "tests/acceptance")[0] == 0


def test_rekey_changes_the_keys_without_unsealing(repo, capfd, keys):
    old_public, old_key = keys("old")
    new_public, new_key = keys("new")
    folder = repo / "tests/acceptance"
    write(folder, {"test_x.py": "def test_x():\n    assert False\n"})
    command = f"{shlex.quote(sys.executable)} -m pytest -q tests/acceptance"
    assert seal(capfd, old_public, "--command", command)[0] == 0
    commit(repo)
    before = holdout(capfd, "run", "--key-file", old_key, "tests/acceptance")[1].splitlines()[-1]
    code, out, _ = holdout(
        capfd, "rekey", "--key-file", old_key, "--recipient", new_public, "tests/acceptance"
    )
    assert code == 0
    assert out == (
        "holdout: tests/acceptance/holdout.age is now encrypted to 1 key; commit it with "
        "holdout.json.\nThe old keys still open the earlier copies in git history, so if one "
        "leaked, the tests are known: write new ones. rekey only changes who can open the bundle "
        "from now on.\n"
    )
    assert listing(folder) == OWN
    manifest = json.loads((folder / MANIFEST).read_text())
    assert manifest["recipients"] == [new_public]
    assert holdout(capfd, "verify", "--key-file", new_key, "tests/acceptance")[0] == 0
    code, _, err = holdout(capfd, "verify", "--key-file", old_key, "tests/acceptance")
    assert code == 2
    assert "the key does not match" in err
    commit(repo)
    after = holdout(capfd, "run", "--key-file", new_key, "tests/acceptance")[1].splitlines()[-1]
    assert after.startswith("Failed, by opaque ID: ")
    assert after == before
    assert clean(repo)


def test_rekey_changes_nothing_on_errors(repo, capfd, fake_age):
    public, key = fake_age()
    _, other = fake_age("other")
    folder = repo / "tests/acceptance"
    write(folder, {"test_a.py": "x = 1\n"})
    assert seal(capfd, public)[0] == 0
    bundle, manifest = (folder / BUNDLE).read_bytes(), (folder / MANIFEST).read_bytes()
    rekey = ["rekey", "tests/acceptance", "--recipient", "fake1new"]
    code, _, err = holdout(capfd, *rekey, "--key-file", other)
    assert code == 2
    assert "the key does not match" in err
    code, _, err = holdout(capfd, *rekey[:-1], "a\nb", "--key-file", key)
    assert code == 2
    assert "on one line" in err
    code, _, err = holdout(capfd, "rekey", "tests/acceptance", "--key-file", key)
    assert code == 2
    assert "the following arguments are required: --recipient" in err
    assert ((folder / BUNDLE).read_bytes(), (folder / MANIFEST).read_bytes()) == (bundle, manifest)
    assert listing(folder) == OWN
