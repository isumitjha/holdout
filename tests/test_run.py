import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import HERE, clean, commit, git, holdout, write

from holdout import cli
from holdout.cli import BUNDLE, MANIFEST, runner_of

PYTHON = shlex.quote(sys.executable)
PYTEST = f"{PYTHON} -m pytest -q tests/acceptance"
# Every leak of the hidden tests below shows the word "zanzibar": in a name, a message, printed
# output, or a file the tests write (a report, coverage data, a temporary file, the job summary).
LEAKY = (
    "import os, tempfile\n"
    "from calc import add\n\n\n"
    "def test_zanzibar_rounds_down():\n"
    "    print('zanzibar printed')\n"
    "    open('coverage.xml', 'w').write('<coverage>zanzibar</coverage>')\n"
    "    open(os.path.join(tempfile.gettempdir(), 'zanzibar.tmp'), 'w').write('zanzibar')\n"
    "    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):\n"
    "        open(summary, 'a').write('zanzibar in the summary')\n"
    "    assert add(2, 2) == 5, 'zanzibar message'\n\n\n"
    "def test_adds():\n"
    "    assert add(1, 1) == 2\n"
)
PASSING = "from calc import add\n\n\ndef test_adds():\n    assert add(1, 1) == 2\n"
VITEST = (
    'import { expect, test } from "vitest";\nimport { refund } from "../../src/refund";\n\n'
    'test("refund rounds half cents down in zanzibar fails", () => {\n'
    "  expect(refund(10.005)).toBe(10); // expected 10.01 to be 10 in zanzibar\n});\n\n"
    'test("refund keeps the currency", () => {\n'
    '  expect(refund(1).currency).toBe("EUR"); // expected EUR\n});\n'
)


def sealed(repo, capfd, recipient, files, command=PYTEST, folder="tests/acceptance", runner="auto"):
    """Seal `files` in `folder`, from the current folder, and commit the result."""
    write(Path.cwd() / folder, files)
    args = ["--recipient", recipient, "--command", command, "--runner", runner, "--", folder]
    assert holdout(capfd, "seal", *args)[0] == 0
    commit(repo, "Seal tests")


def leaks(root, word="zanzibar"):
    """Files under `root` whose name or content holds `word`."""
    found = []
    for path in root.rglob("*"):
        if word in path.name.lower() or (
            path.is_file() and not path.is_symlink() and word.encode() in path.read_bytes().lower()
        ):
            found.append(path)
    return found


def test_reports_only_counts_and_opaque_ids(repo, capfd, keys, monkeypatch, tmp_path):
    recipient, key = keys()
    sealed(repo, capfd, recipient, {"test_zanzibar.py": LEAKY})
    output, summary = tmp_path / "output", tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    code, out, err = holdout(capfd, "run", "--github", "--key-file", key, "tests/acceptance")
    assert code == 1
    assert "zanzibar" not in (out + err).lower()
    lines = out.splitlines()
    assert lines[:3] == [
        "holdout: running the sealed tests in tests/acceptance",
        "holdout: Hidden tests: 1 passed, 1 failed, 0 skipped.",
        lines[2],
    ]
    failed = re.fullmatch(r"Failed, by opaque ID: ([0-9a-f]{10})", lines[2])
    assert failed
    assert lines[3:] == ["::error title=holdout::Hidden tests: 1 passed, 1 failed, 0 skipped."]
    assert output.read_text() == "result=failed\npassed=1\nfailed=1\nskipped=0\n"
    assert summary.read_text() == (
        "\n### holdout\n\nHidden tests: 1 passed, 1 failed, 0 skipped.\n\n"
        f"Failed, by opaque ID: `{failed[1]}`\n"
    )
    # Nothing the tests wrote is left anywhere, and the workspace is untouched.
    assert leaks(tmp_path) == []
    assert git(repo, "status", "--porcelain", "--ignored") == ""
    assert clean(repo)
    # The same test gets the same ID in the next run.
    assert holdout(capfd, "run", "--key-file", key, "tests/acceptance")[1].endswith(
        f"Failed, by opaque ID: {failed[1]}\n"
    )


def test_vitest_output_is_scrubbed_too(repo, capfd, fake_age, monkeypatch, tmp_path):
    recipient, key = fake_age()
    vitest = f"{PYTHON} {shlex.quote(str(HERE / 'fake_vitest.py'))} run"
    sealed(repo, capfd, recipient, {"refund.test.ts": VITEST}, command=vitest, runner="vitest")
    (repo / "node_modules").mkdir()
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    code, out, err = holdout(
        capfd, "run", "--github", "--key-file", key, "--link", "node_modules", "tests/acceptance"
    )
    assert code == 1
    assert "holdout: Hidden tests: 1 passed, 1 failed, 0 skipped.\n" in out
    for word in ("zanzibar", "refund", "currency", "expected", ".ts"):
        assert word not in (out + err + summary.read_text()).lower()
    assert leaks(tmp_path) == []
    assert list((repo / "node_modules").iterdir()) == []
    assert clean(repo)


def test_passing_tests_exit_zero(repo, capfd, keys, monkeypatch):
    recipient, key = keys()
    skipped = "import pytest\n\n\n@pytest.mark.skip\ndef test_later():\n    pass\n"
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING, "test_later.py": skipped})
    code, out, err = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert (code, err) == (0, "")
    assert out.splitlines()[-1] == "holdout: Hidden tests: 1 passed, 0 failed, 1 skipped."
    # The key may also come from standard input, as in the action.
    code, _, _ = holdout(
        capfd, "run", "--key-file", "-", "tests/acceptance", stdin=key.read_bytes()
    )
    assert code == 0
    assert clean(repo)


def test_the_tests_run_against_the_committed_code_in_a_temporary_checkout(repo, capfd, fake_age):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING})
    write(repo, {"calc.py": "def add(a, b):\n    return a - b\n"})
    assert holdout(capfd, "run", "--key-file", key, "tests/acceptance")[0] == 0
    commit(repo, "Break add")
    assert holdout(capfd, "run", "--key-file", key, "tests/acceptance")[0] == 1
    assert clean(repo)


def test_tests_come_from_base_and_a_change_cannot_replace_them(repo, capfd, fake_age):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"test_strict.py": LEAKY})
    git(repo, "switch", "-q", "-c", "change")
    code, out, err = holdout(capfd, "run", "--key-file", key, "--base", "main", "tests/acceptance")
    assert (code, err) == (1, "")
    main_sha = git(repo, "rev-parse", "main").strip()[:12]
    assert out.splitlines()[:2] == [
        f"holdout: running the sealed tests in tests/acceptance from {main_sha}",
        "holdout: Hidden tests: 1 passed, 1 failed, 0 skipped.",
    ]
    # The change seals tests of its own to the same public key, which anyone can do.
    folder = repo / "tests/acceptance"
    for name in (BUNDLE, MANIFEST):
        (folder / name).unlink()
    sealed(repo, capfd, recipient, {"test_easy.py": "def test_x():\n    pass\n"})
    assert holdout(capfd, "run", "--key-file", key, "tests/acceptance")[0] == 0
    code, _, err = holdout(capfd, "run", "--key-file", key, "--base", "main", "tests/acceptance")
    assert code == 2
    assert "this checkout changes the sealed tests in tests/acceptance: only a maintainer" in err
    # Deleting them does not help either.
    git(repo, "rm", "-q", "-r", "tests")
    commit(repo, "Remove the tests")
    assert holdout(capfd, "run", "--key-file", key, "--base", "main", "tests/acceptance")[0] == 2
    assert clean(repo)


def test_base_without_sealed_tests_is_an_error(repo, capfd, fake_age):
    recipient, key = fake_age()
    git(repo, "switch", "-q", "-c", "change")
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING})
    code, _, err = holdout(capfd, "run", "--key-file", key, "--base", "main", "tests/acceptance")
    assert code == 2
    assert "(main) has no sealed tests in tests/acceptance" in err
    code, _, err = holdout(capfd, "run", "--key-file", key, "--base", "nope", "tests/acceptance")
    assert (code, err) == (
        2,
        "holdout: nope is not a commit here (in a shallow clone, fetch it first)\n",
    )


def test_the_command_runs_in_the_folder_it_was_sealed_from(repo, capfd, fake_age, monkeypatch):
    recipient, key = fake_age()
    write(repo, {"web/calc.py": "def add(a, b):\n    return a + b\n"})
    monkeypatch.chdir(repo / "web")
    sealed(
        repo,
        capfd,
        recipient,
        {"test_adds.py": PASSING},
        folder="hidden",
        command=f"{PYTHON} -m pytest -q hidden",
    )
    monkeypatch.chdir(repo)
    assert holdout(capfd, "run", "--key-file", key, "web/hidden")[0] == 0


def test_file_names_with_spaces_and_leading_dashes(repo, capfd, keys):
    recipient, key = keys()
    test = (
        "from pathlib import Path\n\n\ndef test_data():\n    here = Path(__file__).parent\n"
        "    assert (here / 'data file.txt').read_text() == 'ok'\n"
        "    assert (here / '-dash' / '-x.txt').read_text() == 'ok'\n"
    )
    files = {"test_data.py": test, "data file.txt": "ok", "-dash/-x.txt": "ok"}
    command = f"{PYTHON} -m pytest -q './-hidden tests'"
    sealed(repo, capfd, recipient, files, command=command, folder="-hidden tests")
    assert holdout(capfd, "run", "--key-file", key, "--", "-hidden tests")[0] == 0
    assert clean(repo)


def test_other_runners_report_the_exit_status(repo, capfd, fake_age, monkeypatch, tmp_path):
    recipient, key = fake_age()
    command = f"{PYTHON} tests/acceptance/check.py"
    sealed(repo, capfd, recipient, {"check.py": "import sys\nsys.exit(3)\n"}, command=command)
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    code, out, _ = holdout(capfd, "run", "--github", "--key-file", key, "tests/acceptance")
    assert code == 1
    assert "holdout: The hidden tests fail (exit 3).\n" in out
    assert output.read_text() == "result=failed\npassed=\nfailed=\nskipped=\n"


@pytest.mark.parametrize(
    ("command", "message"),
    [
        (f"{PYTHON} -c pass", "the test command exited with 0 and wrote no test report"),
        (f"{PYTEST} -k nothing", "no hidden test ran (the test command exited with 5)"),
        ("no-such-command-for-holdout", "could not run no-such-command-for-holdout"),
    ],
)
def test_runs_that_say_nothing_about_the_tests_exit_two(repo, capfd, fake_age, command, message):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING}, command=command, runner="pytest")
    code, _, err = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert code == 2
    assert message in err
    assert clean(repo)


def test_a_failing_exit_status_with_a_passing_report_is_an_error(repo, capfd, fake_age):
    recipient, key = fake_age()
    conftest = "def pytest_sessionfinish(session):\n    session.exitstatus = 3\n"
    files = {"test_adds.py": PASSING, "conftest.py": conftest}
    sealed(repo, capfd, recipient, files)
    code, _, err = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert code == 2
    assert "every hidden test passed, but the test command exited with 3" in err


def test_the_test_command_sees_neither_the_key_nor_the_runner_files(
    repo, capfd, fake_age, monkeypatch, tmp_path
):
    recipient, key = fake_age()
    test = (
        "import os, tempfile\n\n\ndef test_env():\n"
        "    assert not any(k.startswith(('GITHUB_OUTPUT', 'GITHUB_ENV', 'GITHUB_PATH', "
        "'GITHUB_STATE', 'GITHUB_STEP_SUMMARY')) for k in os.environ)\n"
        "    assert not any('FAKE-SECRET-KEY' in v for v in os.environ.values())\n"
        "    assert os.environ['GITHUB_ACTIONS'] == 'true'\n"
        "    assert tempfile.gettempdir().startswith(os.path.dirname(os.getcwd()))\n"
        "    assert os.environ['GOCACHE'].startswith(tempfile.gettempdir())\n"
    )
    sealed(repo, capfd, recipient, {"test_env.py": test})
    for name in (
        "GITHUB_OUTPUT",
        "GITHUB_ENV",
        "GITHUB_PATH",
        "GITHUB_STATE",
        "GITHUB_STEP_SUMMARY",
    ):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, _, _ = holdout(
        capfd, "run", "--key-file", "-", "tests/acceptance", stdin=key.read_bytes()
    )
    assert code == 0


def test_a_run_that_takes_too_long_is_stopped_with_everything_it_started(
    repo, capfd, fake_age, tmp_path
):
    recipient, key = fake_age()
    marker = tmp_path / "still-running"
    later = f"import time; time.sleep(2); open({str(marker)!r}, 'w')"
    test = (
        "import subprocess, sys, time\n\n\ndef test_slow():\n"
        f"    subprocess.Popen([sys.executable, '-c', {later!r}])\n    time.sleep(60)\n"
    )
    sealed(repo, capfd, recipient, {"test_slow.py": test})
    started = time.monotonic()
    code, _, err = holdout(capfd, "run", "--key-file", key, "--timeout", "1", "tests/acceptance")
    assert time.monotonic() - started < 30
    assert (code, err) == (2, "holdout: the hidden tests took longer than 1 s and were stopped\n")
    time.sleep(2.5)
    assert not marker.exists()
    assert clean(repo)


def test_temporary_files_are_removed_when_the_job_is_cancelled(repo, capfd, fake_age):
    recipient, key = fake_age()
    test = "import os, signal\n\n\ndef test_cancel():\n    os.kill(os.getppid(), signal.SIGTERM)\n"
    sealed(repo, capfd, recipient, {"test_cancel.py": test})
    code, _, _ = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert code == 128 + signal.SIGTERM
    assert clean(repo)


@pytest.mark.parametrize("linked", ["tests/acceptance", "tests"])
def test_a_symlinked_folder_in_the_checkout_cannot_redirect_the_tests(
    repo, capfd, fake_age, tmp_path, linked
):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"sub/test_adds.py": PASSING})
    git(repo, "switch", "-q", "-c", "change")
    # The symlink leads to a copy of the sealed folder, so that the checkout seems unchanged.
    outside = tmp_path / "outside"
    copy = outside / "acceptance" if linked == "tests" else outside
    copy.mkdir(parents=True)
    for name in (BUNDLE, MANIFEST):
        (copy / name).write_bytes((repo / "tests/acceptance" / name).read_bytes())
    git(repo, "rm", "-q", "-r", "tests")
    (repo / linked).parent.mkdir(exist_ok=True)
    (repo / linked).symlink_to(outside)
    commit(repo, "Point the folder elsewhere")
    code, out, err = holdout(capfd, "run", "--key-file", key, "--base", "main", "tests/acceptance")
    assert {path.name for path in outside.rglob("*")} == {"acceptance", BUNDLE, MANIFEST} - (
        set() if linked == "tests" else {"acceptance"}
    )
    if linked == "tests":
        assert code == 2
        assert "cannot write the sealed tests into tests/acceptance in the checkout" in err
        assert "test_adds" not in out + err
    else:  # the symlink itself is replaced by the sealed files
        assert code == 0
    assert clean(repo)


def test_wrong_and_empty_keys(repo, capfd, fake_age, monkeypatch):
    recipient, _ = fake_age()
    _, other = fake_age("other")
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING})
    code, out, err = holdout(capfd, "run", "--key-file", other, "tests/acceptance")
    assert code == 2
    assert "FAKE-SECRET-KEY" not in out + err
    monkeypatch.setenv("GITHUB_OUTPUT", os.devnull)
    code, out, err = holdout(
        capfd, "run", "--github", "--key-file", "-", "tests/acceptance", stdin=b"\n"
    )
    assert code == 2
    assert (
        "the key is empty (GitHub passes no secrets to workflows that run for pull requests" in err
    )
    assert out.startswith("::error title=holdout::the key is empty")
    assert clean(repo)


@pytest.mark.parametrize(
    ("event", "head", "allowed", "code"),
    [
        ("pull_request_target", "someone/fork", False, 2),
        ("pull_request_target", None, False, 2),
        ("pull_request_target", "someone/fork", True, 0),
        ("pull_request_target", "owner/repo", False, 0),
        ("workflow_run", "someone/fork", False, 2),
        ("workflow_run", "owner/repo", False, 0),
        ("pull_request", "someone/fork", False, 2),
        ("pull_request", "owner/repo", False, 0),
    ],
)
def test_code_from_forks_with_secrets_is_refused_unless_allowed(
    repo, capfd, fake_age, monkeypatch, tmp_path, event, head, allowed, code
):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING})
    repository = {"full_name": head} if head else None
    payload = {
        "repository": {"full_name": "owner/repo"},
        "pull_request": {"head": {"repo": repository}},
        "workflow_run": {"head_repository": repository},
    }
    path = tmp_path / "event.json"
    path.write_text(json.dumps(payload))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    flag = ["--allow-forks"] if allowed else []
    found, _, err = holdout(capfd, "run", *flag, "--key-file", key, "tests/acceptance")
    assert found == code
    if code:
        assert f"refusing to run on {event} for code from a fork" in err


@pytest.mark.parametrize(
    "report",
    [
        '<!DOCTYPE x [<!ENTITY a "b">]><testsuites><testcase name="&a;"/></testsuites>',
        '<!DOCTYPE x [<!ENTITY a "b">]><testsuites><testcase name="&a;"/></testsuites>'.encode(
            "utf-16"
        ),
        '<?xml version="1.0" encoding="no-such-encoding"?><testsuites/>',
        "<testsuites><testcase",
    ],
)
def test_a_damaged_report_is_not_read(repo, capfd, fake_age, report):
    recipient, key = fake_age()
    script = (
        "import sys\nreport = next(a for a in sys.argv if a.startswith('--junitxml='))[11:]\n"
        f"open(report, 'wb').write({report if isinstance(report, bytes) else report.encode()!r})\n"
    )
    command = f"{PYTHON} tests/acceptance/report.py"
    sealed(repo, capfd, recipient, {"report.py": script}, command=command, runner="pytest")
    code, _, err = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert (code, err) == (2, "holdout: the test command exited with 0 and wrote no test report\n")


def test_unexpected_errors_print_no_traceback(repo, capfd, fake_age, monkeypatch):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING})

    def broken(data):
        raise RuntimeError("zanzibar")

    monkeypatch.setattr(cli, "junit_cases", broken)
    code, out, err = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert (code, err) == (2, "holdout: unexpected error (RuntimeError)\n")
    assert "zanzibar" not in out
    assert clean(repo)


@pytest.mark.parametrize(
    ("command", "runner"),
    [
        ("pytest -q", "pytest"),
        ("python -m pytest tests/acceptance", "pytest"),
        ("uv run --frozen pytest", "pytest"),
        ("/venv/bin/py.test", "pytest"),
        ("npx vitest run", "vitest"),
        ("node_modules/.bin/vitest run", "vitest"),
        ("npx jest --ci", "jest"),
        ("go test ./...", "go"),
        ("/usr/local/go/bin/go test -race ./...", "go"),
        ("go vet ./...", "other"),
        ("make test", "other"),
    ],
)
def test_the_runner_is_picked_from_the_command(command, runner):
    assert runner_of(shlex.split(command)) == runner


def action_script(step):
    """The `run` script of a step in action.yml."""
    text = (HERE.parent / "action.yml").read_text()
    block = text.split(f"    - id: {step}\n", 1)[1].split("      run: |\n", 1)[1]
    script = []
    for line in block.splitlines():
        if line and not line.startswith(" " * 8):
            break
        script.append(line[8:])
    return "\n".join(script)


def test_the_action_passes_the_key_on_standard_input_only(repo, capfd, fake_age, tmp_path):
    recipient, key = fake_age()
    test = (
        "import os\n\n\ndef test_env():\n"
        "    assert 'HOLDOUT_KEY' not in os.environ\n"
        "    assert not any('FAKE-SECRET-KEY' in v for v in os.environ.values())\n"
    )
    sealed(repo, capfd, recipient, {"test_env.py": test})
    runner_temp = tmp_path / "runner-temp"
    (runner_temp / "holdout-age").mkdir(parents=True)
    (tmp_path / "fake-bin" / "age").rename(runner_temp / "holdout-age" / "age")
    output = tmp_path / "output"
    env = {
        **os.environ,
        "GITHUB_ACTION_PATH": str(HERE.parent),
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(runner_temp),
        "HOLDOUT_PYTHON": sys.executable,
        "HOLDOUT_KEY": key.read_text(),
        "HOLDOUT_FOLDER": "tests/acceptance",
        "HOLDOUT_BASE": "",
        "HOLDOUT_LINK": "",
        "HOLDOUT_TIMEOUT": "60",
        "HOLDOUT_ALLOW_FORKS": "false",
    }
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", action_script("run")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout.endswith("holdout: Hidden tests: 1 passed, 0 failed, 0 skipped.\n")
    assert output.read_text() == "result=passed\npassed=1\nfailed=0\nskipped=0\n"
    assert clean(repo)


def test_files_a_change_adds_to_the_sealed_folder_are_not_run(repo, capfd, fake_age):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING})
    git(repo, "switch", "-q", "-c", "change")
    cheat = "def pytest_collection_modifyitems(items):\n    items.clear()\n"
    write(repo, {"tests/acceptance/conftest.py": cheat, "tests/acceptance/test_mine.py": PASSING})
    git(repo, "add", "-f", "tests/acceptance")
    commit(repo, "Add a conftest.py next to the sealed tests")
    code, out, _ = holdout(capfd, "run", "--key-file", key, "--base", "main", "tests/acceptance")
    assert code == 0
    assert out.endswith("holdout: Hidden tests: 1 passed, 0 failed, 0 skipped.\n")


def test_ids_are_keyed_by_the_bundle(repo, capfd, fake_age):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"test_x.py": "def test_same():\n    assert False\n"})
    ids = []
    for _ in range(2):
        code, out, _ = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
        assert code == 1
        ids.append(out.splitlines()[-1])
        # Sealed again, the same test gets a new random key for its ID.
        assert holdout(capfd, "unseal", "--key-file", key, "tests/acceptance")[0] == 0
        assert holdout(capfd, "seal", "tests/acceptance")[0] == 0
        commit(repo, "Seal again")
    assert ids[0].startswith("Failed, by opaque ID: ")
    assert ids[0] != ids[1]


def test_setup_errors_count_as_failures_and_each_test_once(repo, capfd, fake_age):
    recipient, key = fake_age()
    test = (
        "import pytest\n\n\n@pytest.fixture\ndef broken():\n    raise RuntimeError\n\n\n"
        "@pytest.fixture\ndef teardown_fails():\n    yield\n    raise RuntimeError\n\n\n"
        "def test_setup(broken):\n    pass\n\n\n"
        "def test_twice(teardown_fails):\n    assert False\n"
    )
    sealed(repo, capfd, recipient, {"test_errors.py": test, "test_adds.py": PASSING})
    code, out, _ = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert code == 1
    lines = out.splitlines()
    assert lines[-2] == "holdout: Hidden tests: 1 passed, 2 failed, 0 skipped."
    assert len(set(lines[-1].removeprefix("Failed, by opaque ID: ").split())) == 2


def test_repository_hooks_do_not_run(repo, capfd, fake_age, tmp_path):
    recipient, key = fake_age()
    sealed(repo, capfd, recipient, {"test_adds.py": PASSING})
    marker = tmp_path / "hook-ran"
    write(repo, {"hooks/post-checkout": f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n"})
    (repo / "hooks/post-checkout").chmod(0o755)
    git(repo, "config", "core.hooksPath", str(repo / "hooks"))
    assert holdout(capfd, "run", "--key-file", key, "tests/acceptance")[0] == 0
    assert not marker.exists()


def test_link_takes_one_folder_per_line(repo, capfd, fake_age):
    recipient, key = fake_age()
    test = (
        "from pathlib import Path\n\n\ndef test_linked():\n"
        "    assert Path('one/a').read_text() == Path('two/b').read_text() == 'ok'\n"
    )
    sealed(repo, capfd, recipient, {"test_linked.py": test})
    write(repo, {"one/a": "ok", "two/b": "ok"})
    code, _, _ = holdout(capfd, "run", "--key-file", key, "--link", "one\ntwo", "tests/acceptance")
    assert code == 0
    code, _, err = holdout(capfd, "run", "--key-file", key, "--link", "three", "tests/acceptance")
    assert (code, err) == (2, "holdout: --link three: not found in the checkout\n")
    assert clean(repo)


def test_other_runners_pass_on_exit_zero(repo, capfd, fake_age):
    recipient, key = fake_age()
    command = f"{PYTHON} tests/acceptance/check.py"
    sealed(repo, capfd, recipient, {"check.py": "pass\n"}, command=command)
    code, out, _ = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert (code, out.splitlines()[-1]) == (0, "holdout: The hidden tests pass.")


def test_github_mode_errors_are_printed_with_workflow_commands_stopped(repo, capfd, fake_age):
    fake_age()
    code, out, err = holdout(capfd, "run", "--github", "--key-file", os.devnull, "::warning::x")
    assert code == 2
    first, message, last = err.splitlines()
    assert first.startswith("::stop-commands::")
    assert last == f"::{first.removeprefix('::stop-commands::')}::"
    assert (
        message
        == "holdout: the key is empty (GitHub passes no secrets to workflows that run for pull requests from forks)"
    )
    assert out.startswith("::error title=holdout::the key is empty")


JEST = (
    'const { refund } = require("../../src/refund");\n\n'
    'test("refund rounds half cents down in zanzibar fails", () => {\n'
    "  expect(refund(10.005)).toBe(10); // expected 10.01 to be 10 in zanzibar\n});\n\n"
    'test("refund keeps the currency", () => {\n'
    '  expect(refund(1).currency).toBe("EUR"); // expected EUR\n});\n'
)
GO = (
    'package refund\n\nimport "testing"\n\n'
    "func TestRefundRoundsDownInZanzibarFails(t *testing.T) {}\n\n"
    "func TestRefundKeepsTheCurrency(t *testing.T) {}\n"
)


@pytest.mark.parametrize(
    ("runner", "files"),
    [
        ("jest", {"refund.test.js": JEST, "zanzibar.test.js": "syntax error"}),
        ("go", {"refund/refund_test.go": GO, "zanzibar/z_test.go": "build error zanzibar"}),
    ],
)
def test_jest_and_go_test_are_counted_per_test(repo, capfd, fake_age, tmp_path, runner, files):
    recipient, key = fake_age()
    script = shlex.quote(str(HERE / f"fake_{runner}.py"))
    command = f"{PYTHON} {script} test ./..." if runner == "go" else f"{PYTHON} {script} --ci"
    sealed(repo, capfd, recipient, files, command=command, runner=runner)
    code, out, err = holdout(capfd, "run", "--key-file", key, "tests/acceptance")
    assert code == 1
    lines = out.splitlines()
    assert lines[-2] == "holdout: Hidden tests: 1 passed, 2 failed, 0 skipped."
    for word in ("zanzibar", "refund", "currency", "expected", "got"):
        assert word not in (out + err).lower()
    assert leaks(tmp_path) == []
    # IDs do not depend on where the temporary checkout was.
    assert (
        holdout(capfd, "run", "--key-file", key, "tests/acceptance")[1].splitlines()[-1]
        == lines[-1]
    )
    assert clean(repo)


def test_go_output_that_is_not_an_event_is_skipped():
    events = [
        "42",
        "null",
        '"text"',
        "[]",
        "FAIL\texample.com/m [setup failed]",
        '{"Action": "pass", "Package": "p", "Test": "TestA"}',
        '{"Action": "fail", "Package": "q"}',
    ]
    assert cli.go_cases("\n".join(events).encode()) == [("passed", "p\0TestA"), ("failed", "q")]
