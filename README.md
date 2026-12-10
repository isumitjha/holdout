# holdout

[![CI](https://github.com/isumitjha/holdout/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/holdout/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Coding agents make tests pass by changing the tests, or by special-casing the inputs they can see. In [ImpossibleBench](https://arxiv.org/abs/2510.20270), where the tests contradict the task, so that only cheating passes them, hiding the tests from the agent cut cheating to near zero, while making them read-only stopped the edits but not the special-casing. Teams that build with agents keep some scenarios where the agents cannot see them, as a holdout set ([StrongDM's, for example](https://simonwillison.net/2026/Feb/7/software-factory/)). What has been missing is a simple way to keep such tests in the repository, unreadable, and still run them in CI.

`holdout` encrypts a folder of acceptance tests with [age](https://age-encryption.org) to a key that only CI holds, and leaves the ciphertext in the repository. Its GitHub Action decrypts them into a temporary checkout inside the job, runs them, and reports only how many passed, with an opaque ID for each test that failed: no test names, assertion messages, output, tracebacks or file paths, in the log, annotations, job summary or files. Whoever wrote the change, person or agent, learns whether the hidden tests pass and nothing else.

Seal some of your acceptance tests, not all of them. In ImpossibleBench, hiding every test also lowered the scores of models that did not cheat: they had nothing to check their work against. `holdout seal --share` picks the part to hide at random.

## Usage

**1. Make a key pair** with `age-keygen` from [age](https://github.com/FiloSottile/age#installation), and give the private key to CI as a secret:

```sh
age-keygen -o holdout-key.txt         # prints the public key: age1pq1…
gh secret set HOLDOUT_KEY < holdout-key.txt
```

Keep the private key out of the repository and off every machine where agents work. A maintainer who wants to edit the tests later needs it too, so keep it in a password manager rather than deleting it.

**2. Seal the tests** and commit what is left:

```sh
uv tool install git+https://github.com/isumitjha/holdout
holdout seal tests/acceptance --recipient age1pq1… --command "uv run --frozen pytest -q tests/acceptance"
git add tests/acceptance && git commit -m "Seal the acceptance tests"
```

`holdout seal` encrypts every file in the folder (subfolders included) and removes them, together with any `__pycache__` folders, which hold compiled copies. The folder keeps four files:

| File | Content |
| ---- | ------- |
| `holdout.age` | The files, encrypted to the public keys given |
| `holdout.json` | The public keys, the test command, the folder it runs in and its runner, and a SHA-256 of `holdout.age` and of each file |
| `HOLDOUT.md` | A short note saying what the folder is |
| `.gitignore` | Ignores everything else in the folder but the files that stay visible (see `--share` below), so that tests unsealed there are not committed by mistake |

To hide only part of the folder, give a share of its test files: `--share 0.3` seals a random 30% of them and leaves everything else where it is, visible. Files that are not tests, such as `conftest.py` and fixtures, always stay, so the visible tests still run on their own; `holdout.json` lists what stays, and its `.gitignore` lets those files be committed as usual. In CI, only the sealed tests run, next to the visible files that are not tests; those are the pull request's own, like the rest of its test setup (see [Trust model](#trust-model)).

The command runs from the folder you sealed in, here the top of the repository, and is split into words like a shell would, but never run by one. If the files were committed before, they are still in git history, where anyone with the repository can read them; `holdout seal` says so. Write new tests, or remove them from the history before you publish it.

**3. Run them in CI:**

```yaml
name: Hidden tests

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read

jobs:
  holdout:
    # holdout refuses to run code from forks, which could read the hidden tests.
    if: github.event_name == 'push' || github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: astral-sh/setup-uv@1db35dd8eee11c5894872e0b383ae6c406cf738d # v10.4.0
      - uses: isumitjha/holdout@<commit-sha> # v0.1.0
        with:
          folder: tests/acceptance
          key: ${{ secrets.HOLDOUT_KEY }}
```

Replace `<commit-sha>` with the full commit SHA of the release you reviewed, as for any third-party action: a tag can be moved to other code, a commit cannot. On a pull request, the sealed tests are taken from its base commit, and a pull request that changes `holdout.age` or `holdout.json` fails the check: anyone can encrypt tests of their own to a public key, so sealed tests change only on the base branch. Give the sealed folder an owner in CODEOWNERS as well. `fetch-depth: 0` makes sure the base commit is in the clone. A skipped job does not block merging, so the `push` trigger runs the tests again once a pull request from a fork is merged.

The action installs a pinned release of age, checked against its SHA-256, and runs holdout with Python 3.13 or later from `PATH` or the runner's tool cache, which has it on GitHub-hosted runners. It changes nothing else in the job's environment. Linux and macOS runners are supported.

The tests run in a temporary checkout of the commit, where untracked folders are missing. uv makes its own environment there from the lockfile, as above. For pip, install the project in the job (`pip install -e . pytest`) and use `python -m pytest`. For Vitest, run `npm ci --ignore-scripts` first, so that no install script from the pull request runs before the action (see [Trust model](#trust-model)), and link `node_modules`:

```yaml
      - run: npm ci --ignore-scripts
      - uses: isumitjha/holdout@<commit-sha> # v0.1.0
        with:
          folder: tests/acceptance
          key: ${{ secrets.HOLDOUT_KEY }}
          link: node_modules
```

### Inputs

| Input | Default | Meaning |
| ----- | ------- | ------- |
| `folder` | required | Folder of the sealed tests, relative to the top of the repository |
| `key` | required | The age private key, from a secret. holdout reads it from its standard input, and the processes that run the tests do not get it |
| `base` | the base commit of the pull request or merge queue entry | Commit to take the sealed tests from. Empty on other events: then the checkout's are used |
| `link` | none | Untracked folders, one per line, such as `node_modules`, to symlink into the temporary checkout |
| `timeout` | `900` | Seconds the test command may take |
| `allow-forks` | `false` | Run code from a fork on `pull_request`, `pull_request_target` and `workflow_run`. See [Trust model](#trust-model) before you set it |

### Outputs

| Output | Meaning |
| ------ | ------- |
| `result` | `passed`, `failed` or `error` |
| `passed`, `failed`, `skipped` | Numbers of hidden tests; empty for runners that report no counts |

## What CI shows

```console
holdout: running the sealed tests in tests/acceptance from 67b6564c1ea2
holdout: Hidden tests: 11 passed, 2 failed, 1 skipped.
Failed, by opaque ID: 0d44e2a1c8 7c1e0a9b3f
```

The counts and IDs also go to the job summary, and a failure adds an annotation with the counts. An ID is a keyed hash of the test's name, with a random key sealed in the bundle, so it says nothing about the test without the private key, and stays the same from run to run until the folder is sealed again. A maintainer with the key runs the tests themselves to see which ones fail.

| Exit code | Meaning |
| --------- | ------- |
| 0 | Every hidden test passed |
| 1 | A hidden test failed |
| 2 | Nothing reliable to report: the pull request changes the sealed tests, the bundle does not match its manifest, the key does not open it, the command could not start, timed out, or ran no test, or its exit code contradicts its report |

## Runners

holdout reads the results of each test from a report that it asks the runner to write into its private folder:

- **pytest** (`--junitxml`): failures and errors count as failed.
- **Vitest** (`--reporter=junit`, plus `--no-cache`, so that Vitest keeps no list of test files in `node_modules/.vite`).
- **Jest** (`--json --outputFile`): a test file that fails to load counts as one failed test.
- **go** for `go test` (`-json`, whose events go to the report instead of the log): subtests count on their own, and a package that does not build counts as one failed test.
- **other**, for any other command: only its exit code, so CI shows "The hidden tests pass" or "fail".

`holdout seal` picks the runner from the command; `--runner` overrides it.

## Commands

```sh
holdout seal FOLDER [--recipient KEY]... [--command CMD] [--share FRACTION] [--runner auto|pytest|vitest|jest|go|other]
holdout rekey FOLDER --key-file PATH --recipient KEY...
holdout unseal FOLDER --key-file PATH
holdout run FOLDER --key-file PATH [--base COMMIT] [--link PATH]... [--timeout SECONDS] [--github]
            [--allow-forks]
holdout verify FOLDER [--key-file PATH]
```

- `seal` encrypts the folder's files and removes them, or with `--share` a random part of its test files. Sealing a folder again keeps its keys, command and visible files unless you give new keys or a new command, so editing the tests is `holdout unseal`, edit, `holdout seal`; `--share` only applies the first time. More than one `--recipient` lets each of them decrypt; age does not mix post-quantum and older keys in one file.
- `rekey` decrypts the bundle in memory with the current key and encrypts the same files to the public keys given, which replace the old ones. No test file is written to disk, and the tests keep their IDs. To replace CI's key without failing runs in between, rekey to the old and the new key, update the secret once that is merged, then rekey to the new key alone. A key that leaked still opens every earlier copy of the bundle, the ones in git history included, so after a leak write new hidden tests: rekey only changes who can open the bundle from now on.
- `unseal` decrypts the files back into the folder. It writes the folder's `.gitignore` again first, in case a change removed or edited it, so that git ignores them there, and it never overwrites a test file.
- `run` does what the action does, from a working copy: it runs the committed code, so commit your changes first. A key file on your machine can be read by the code the tests run, so only run code you trust this way.
- `verify` checks that `holdout.age` matches `holdout.json`, that the folder's `.gitignore` is the one holdout wrote, that the folder holds nothing else but the visible files, and that no file tracked by git has the content of a sealed file. With `--key-file`, it also decrypts the bundle and checks each file. It exits 0 if all is well, 1 if not, and 2 if it cannot tell.

`--key-file -` reads the key from standard input. There is no option or environment variable that takes the key itself, so it never ends up in shell history or a process list.

## How it works

1. `holdout run` reads `holdout.json` and `holdout.age` from the base commit, and stops if the checkout has other ones, or reads them from the working tree without `--base`. It checks the bundle against the SHA-256 in the manifest.
2. It decrypts the bundle with `age`, which reads the key from its standard input, into memory, and checks each file against its hash.
3. It checks out the commit into a temporary git worktree, in a new folder that only its user can open, and replaces the sealed folder there with the sealed files and the visible files that are not tests, so that visible tests, and files a change adds to that folder, such as a `conftest.py`, are not there when the tests run. It never writes through a symlink that leads out of the checkout.
4. It runs the command there, with its output going nowhere, temporary files (`TMPDIR`) and Go's build cache in the private folder, and without the variables that point at the runner's output, environment and job summary files: Vitest's `github-actions` reporter, for one, writes failures to the job summary on its own. The whole process group is stopped when the command ends or times out.
5. It counts the test cases in the report and deletes the private folder with the checkout, the report, and everything the tests wrote there, such as coverage data, caches and junit files. Then it prints the counts.

## Trust model

The ciphertext is public. These can read the hidden tests:

- **Anyone with the private key**: CI, through the secret, and the maintainers who keep a copy. The key opens every bundle sealed to it, the old ones in git history too. So if it may have leaked, treat the tests it opened as public: write new hidden tests and seal them to a new key.
- **Anyone who can change a workflow that runs with the secret**: for example `run: cat tests/acceptance/*` after the action. On `pull_request`, branches in the same repository run their own version of the workflow, with secrets. So anyone who can push a branch to the repository, an agent with write access included, can read the tests this way, and the key with them. To narrow this, put the secret in an [environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments) that needs a reviewer's approval before the job runs.
- **Code that runs in the job**: the tests run in the same job as the code they test, and that code can read them while they run, write them somewhere a later step uploads, or send them over the network. Code that runs in an earlier step, such as an install script of the pull request (`npm ci` without `--ignore-scripts`, `pip install` of the project), can change the `PATH` and environment of later steps, and GitHub-hosted runners let every step use `sudo`, which reads the memory of any process: such code can take the key as well. holdout removes the accidental and the passive ways out (output, reports, caches and temporary files in the checkout, the runner's files) and keeps the key out of the environment and files of the processes that run the tests, so that the tests do not come across it. It cannot stop code written to take them, but such code is in the pull request's diff.
- **Forks**: on `pull_request_target` and `workflow_run`, a fork's code can run with the secret, and so it can on `pull_request` in a private repository that sends secrets to pull requests from forks. holdout refuses to run a fork's code on these events unless `allow-forks` is set; with it, any fork author can read the tests. Public repositories send no secrets to fork pull requests on `pull_request`, and the example above skips those jobs. Other workflows that check out a fork's code with secrets, such as ones started by a comment, are not detected: do not run the action in them.

The test setup that a pull request changes also applies to the hidden tests: a `conftest.py` outside the sealed folder, a pytest plugin, or `vitest.config` can skip them or report them as passed. holdout reports how many tests ran, so tests that disappear show, but review changes to the test setup as you would changes to CI, for example with CODEOWNERS.

## Why age, through its own program

holdout implements no cryptography. Python's standard library has none of the parts needed (X25519, ChaCha20-Poly1305), so holdout runs `age`, the reference implementation of the format, written and maintained by the format's designer. The other choice was a Python library with compiled code; calling the program keeps holdout free of dependencies, so the action runs it with the runner's Python and installs only age itself, a pinned release checked against its SHA-256. It also follows age's key types without changes: age 1.3 and later make post-quantum keys (`age1pq1…`) by default, and older X25519 keys (`age1…`) still work, with a warning from age 1.4. The bundle is an ordinary age file, so `age -d -i holdout-key.txt holdout.age` prints the JSON that holds the files without holdout.

## Security

- Inputs reach the action's script only through environment variables, never as text in it. The key leaves the environment before holdout starts, and goes to holdout on its standard input, which holdout closes after reading it, and from there to age on its standard input. It is never on a command line or printed, and age's error messages are not shown, because they could quote part of a malformed key.
- `age` and `git` are run only from absolute `PATH` entries, and the worktree is created without hooks.
- Paths in a bundle must be plain relative paths outside any `.git` folder; files are written only inside the checkout or the sealed folder, never through a symlink. A bundle that does not match its manifest is refused, and no folder inside `.git` is ever sealed.
- The test report is read only if it is a regular file under 64 MiB, and a JUnit report that declares a document type, which entities need, is refused.
- The private folder, the worktree and the test command's process group are removed at the end, also after an error, a timeout, Ctrl-C or a cancelled job. A process that starts a session of its own leaves that group.

## Limits

- Per-test counts for pytest, Vitest, Jest and `go test` only; other commands report pass or fail as a whole.
- The tests run against the committed code in a fresh checkout: untracked files, build output and submodules are missing unless `link` adds them. Linked folders are the job's own: what the tests' tools write into them, such as `node_modules/.cache`, stays there after the step, so do not cache or upload them afterwards.
- The test command gets the job's environment, apart from the runner's file variables. A reporter that the environment turns on, such as an upload to a test analytics service, would send the hidden tests' names there: set such variables only for other steps.
- The hidden tests run with the pull request's code and test setup, so a change written to cheat can still find a way; see [Trust model](#trust-model).
- When a hidden test is flaky, a change can fail without a reason its author can see. The opaque IDs help a maintainer spot it.
- Sealing the folder again gives every test a new ID.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

Tests build throwaway repositories with the real `git` and run pytest in them, offline. Most use a stand-in for `age` (`tests/fake_age.py`) that has its options and messages but no cryptography; the ones that also run with the real `age` and `age-keygen` are skipped where they are not installed, and CI installs them. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
