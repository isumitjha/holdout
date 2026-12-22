# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `holdout seal --share FRACTION` seals a random share of a folder's test files and leaves the rest of the folder visible. Files that are not tests always stay, the split is kept when the folder is sealed again, and in CI only the sealed tests run and are counted.
- `holdout rekey` encrypts a sealed folder to new public keys with the current key, without writing the tests to disk; the tests keep their opaque IDs. It does not undo a leaked key, which still opens earlier copies of the bundle in git history.
- Per-test counts and opaque IDs for Jest (`--json`) and `go test` (`-json`), picked from the command like pytest and Vitest. A Jest file that fails to load and a Go package that does not build count as failed tests.

## [0.1.0]

### Added

- `holdout seal` encrypts a folder of tests with age to one or more public keys and removes the files, leaving the encrypted bundle, a manifest (public keys, test command, SHA-256 of the bundle and of each file), a short note and a `.gitignore` that keeps unsealed files out of git. It warns when the files are already in git history.
- `holdout unseal` decrypts them back into the folder for a maintainer with the key, without overwriting a test file, after writing the folder's `.gitignore` again.
- `holdout run` and a composite GitHub Action decrypt the tests into a temporary checkout in a private folder, run the test command there, and report only how many passed, failed and were skipped, with an opaque ID for each failed test. Output goes nowhere; reports, coverage data, caches and temporary files written in the checkout, temporary folder or Go build cache are deleted with the private folder; and the runner's output and job summary files are hidden from the tests.
- On pull requests and in merge queues, the action takes the sealed tests from the base commit, and fails when the change touches them, so it cannot replace them.
- Per-test counts for pytest and Vitest from a JUnit report; other commands pass or fail as a whole.
- `holdout verify` checks the bundle against its manifest and the folder's `.gitignore`, looks for unsealed files in the folder and for tracked copies of sealed files, and with the key checks each file.
- The key is read from a file or standard input only, reaches age on its standard input, and is never printed. The action installs a pinned age release checked against its SHA-256, and refuses to run code from a fork on `pull_request`, `pull_request_target` and `workflow_run` unless allowed.
- Exit codes: 0 when every hidden test passes, 1 when one fails, 2 on errors.
