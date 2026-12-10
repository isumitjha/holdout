"""Acceptance tests that only CI can read.

`holdout seal` encrypts the files of a test folder with age, to a key whose private half only CI
holds, and leaves the ciphertext, a manifest and a short note in their place. `holdout run`
decrypts them into a temporary checkout of the repository, runs the test command there, and
reports only how many tests passed, with an opaque ID for each one that failed: never their names,
messages, output or files.
"""

import argparse
import base64
import contextlib
import dataclasses
import hashlib
import hmac
import itertools
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from argparse import Namespace
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import TextIO
from xml.parsers import expat

BUNDLE = "holdout.age"
MANIFEST = "holdout.json"
NOTE = "HOLDOUT.md"
IGNORE = ".gitignore"
# What holdout writes into a sealed folder. These are never sealed themselves.
OWN_FILES = (IGNORE, NOTE, MANIFEST, BUNDLE)
IGNORE_FIRST_LINE = "# Written by holdout. Only the sealed bundle is committed from this folder,"
IGNORE_TEXT = (
    f"{IGNORE_FIRST_LINE}\n# so that tests unsealed here cannot be added to git by mistake.\n*\n"
    + "".join(f"!/{name}\n" for name in OWN_FILES)
)
RUNNERS = ("pytest", "vitest", "jest", "go", "other")
STATES = ("skipped", "passed", "failed")
# Names of test files for pytest, Jest, Vitest and go test.
TEST_FILE = re.compile(r"test_.*\.py|.*_test\.(?:py|go)|.*\.(?:test|spec)\.[cm]?[jt]sx?")
SHA256 = re.compile(r"[0-9a-f]{64}")
# Files the runner reads back after a step: outputs, environment, job summary. The test command
# never learns where they are, so neither a test nor a reporter (Vitest's github-actions reporter
# writes a job summary by default) can put test names where the pull request's author sees them.
RUNNER_FILES = ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE", "GITHUB_STEP_SUMMARY")
GIT_TIMEOUT = 300
AGE_TIMEOUT = 300
MAX_REPORT = 64 * 1024 * 1024


class Failure(Exception):
    """Stops the command with exit status 2."""


class Mismatch(Failure):
    """The sealed bundle does not match its manifest."""


@dataclass(frozen=True)
class Manifest:
    recipients: list[str]  # age public keys the bundle is encrypted to
    command: str  # the test command
    runner: str  # one of RUNNERS: how to read the results
    directory: str  # where the command runs, from the top of the repository
    sha256: str  # of the bundle
    files: list[str]  # SHA-256 of each sealed file, sorted
    visible: list[str] = dataclasses.field(default_factory=list)  # files left in the folder

    def dump(self) -> bytes:
        return (json.dumps({"holdout": 1, **dataclasses.asdict(self)}, indent=2) + "\n").encode()


@dataclass(frozen=True)
class File:
    path: str  # inside the sealed folder, with "/" between folders
    data: bytes
    executable: bool


@dataclass(frozen=True)
class Outcome:
    status: int  # exit status: 0 every test passed, 1 some failed
    result: str  # "passed" or "failed"
    summary: str
    counts: dict[str, int]  # passed, failed and skipped; empty when the runner reports none
    failed: list[str]  # opaque IDs of the failed tests


def display(text: str) -> str:
    """`text` with control and other non-printable characters escaped, so a name cannot start a
    new line in the log or send escape sequences."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def annotate(level: str, message: str) -> None:
    # display() leaves no line breaks; "%" is the only other character to escape.
    print(f"::{level} title=holdout::{display(message).replace('%', '%25')}", flush=True)


@contextlib.contextmanager
def verbatim(github: bool, file: TextIO) -> Generator[None]:
    """In GitHub mode, stop the runner from reading lines printed in the block to `file` as
    workflow commands: `::cmd::` at the start of a line, or `##[cmd]` anywhere in it, could come
    from a file name in the repository."""
    if not github:
        yield
        return
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}", file=file, flush=True)
    try:
        yield
    finally:
        print(f"::{token}::", file=file, flush=True)


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def search_path() -> str:
    # Only absolute PATH entries: a relative one such as "." would run a program from the
    # repository.
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return os.pathsep.join(filter(os.path.isabs, entries))


def git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
    executable = shutil.which("git", path=search_path())
    if not executable:
        raise Failure("git was not found on PATH")
    try:
        result = subprocess.run(
            [executable, "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Failure(f"could not run git: {exc}") from exc
    if result.returncode not in ok:
        message = result.stderr.decode(errors="replace").strip()
        raise Failure(message or f"git exited with {result.returncode}")
    return result


def repository() -> tuple[Path, str]:
    """The top of the repository, and the current folder's path from there ("" at the top)."""
    found = git(Path(), "rev-parse", "--show-toplevel", "--show-prefix").stdout
    top, prefix = os.fsdecode(found).split("\n")[:2]
    return Path(top), prefix


def inside(prefix: str, path: str, what: str) -> str:
    """`path`, given relative to the current folder, as a path from the top of the repository."""
    normal = posixpath.normpath(prefix + path)
    if path.startswith("/") or normal == "." or not plain(normal.split("/")):
        raise Failure(f"{what} {path}: use a relative path to a folder inside the repository")
    return normal


def plain(parts: Sequence[str]) -> bool:
    """Whether a path with `parts` stays where it starts and out of git's own folders. On a
    file system that ignores case, .GIT is .git."""
    return not any(part == ".." or part.lower() == ".git" for part in parts)


def folder_in(top: Path, rel: str) -> Path:
    folder = top / rel
    real, root = folder.resolve(), top.resolve()
    if not real.is_relative_to(root) or not plain(real.relative_to(root).parts):
        raise Failure(f"{rel} leads out of the repository, or into .git, through a symbolic link")
    return folder


def commit(repo: Path, ref: str) -> str:
    found = git(
        repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", ok=(0, 1)
    )
    if found.returncode:
        raise Failure(f"{ref} is not a commit here (in a shallow clone, fetch it first)")
    return found.stdout.decode().strip()


def blob(repo: Path, sha: str, path: str) -> bytes | None:
    """The file at `path` in commit `sha`, or None if it has none."""
    found = git(repo, "cat-file", "blob", f"{sha}:{path}", ok=(0, 128))
    return None if found.returncode else found.stdout


def load_manifest(data: bytes, name: str) -> Manifest:
    try:
        fields = json.loads(data)
        found = Manifest(
            **{field.name: fields[field.name] for field in dataclasses.fields(Manifest)[:-1]},
            visible=fields.get("visible", []),  # not in manifests of holdout 0.1
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise Failure(f"{name} is not a holdout manifest") from exc
    directory = found.directory
    valid = (
        fields.get("holdout") == 1
        and isinstance(found.recipients, list)
        and bool(found.recipients)
        and all(isinstance(recipient, str) and recipient for recipient in found.recipients)
        and isinstance(found.command, str)
        and bool(found.command.strip())
        and found.runner in RUNNERS
        and isinstance(directory, str)
        and posixpath.normpath(directory) == directory
        and not directory.startswith(("/", "../"))
        and directory != ".."
        and isinstance(found.sha256, str)
        and SHA256.fullmatch(found.sha256) is not None
        and isinstance(found.files, list)
        and all(isinstance(sha, str) and SHA256.fullmatch(sha) for sha in found.files)
        and isinstance(found.visible, list)
        and all(plain_path(path) and "\n" not in path for path in found.visible)
    )
    if not valid:
        raise Failure(f"{name} is not a holdout manifest")
    return found


def read_bundle(folder: Path, name: str) -> tuple[Manifest, bytes]:
    """The manifest and the encrypted bundle in a sealed folder of the working tree."""
    try:
        data = (folder / MANIFEST).read_bytes()
        ciphertext = (folder / BUNDLE).read_bytes()
    except OSError as exc:
        raise Failure(f"{name} is not sealed: cannot read {exc.filename}: {exc.strerror}") from exc
    return load_manifest(data, f"{name}/{MANIFEST}"), ciphertext


def plain_path(path: object) -> bool:
    """Whether `path` is a plain relative path inside a sealed folder, not one of holdout's."""
    parts = PurePosixPath(path).parts if isinstance(path, str) else ()
    return (
        isinstance(path, str)
        and bool(parts)
        and path == "/".join(parts)
        and "\0" not in path
        and plain(parts)
        and path not in OWN_FILES
    )


def sealed_path(path: object) -> str:
    if not plain_path(path):
        raise Failure("the bundle holds an invalid path")  # not shown: it names a hidden file
    return str(path)


def pack(files: list[File], salt: bytes) -> bytes:
    entries = [
        {
            "path": file.path,
            "executable": file.executable,
            "data": base64.b64encode(file.data).decode(),
        }
        for file in files
    ]
    return json.dumps({"holdout": 1, "salt": salt.hex(), "files": entries}).encode()


def unpack(plaintext: bytes, manifest: Manifest, name: str) -> tuple[bytes, list[File]]:
    """The salt for opaque IDs, and the files, of a decrypted bundle that matches `manifest`."""
    try:
        fields = json.loads(plaintext)
        salt = bytes.fromhex(fields["salt"])
        files = [
            File(
                entry["path"],
                base64.b64decode(entry["data"], validate=True),
                bool(entry["executable"]),
            )
            for entry in fields["files"]
        ]
    except (ValueError, TypeError, KeyError) as exc:
        raise Failure(f"{name} does not hold sealed tests") from exc
    paths = [sealed_path(file.path) for file in files]
    if len(salt) < 16 or len(set(paths)) != len(paths):
        raise Failure(f"{name} does not hold sealed tests")
    if sorted(digest(file.data) for file in files) != sorted(manifest.files):
        raise Mismatch(f"the files in {name} do not match the SHA-256 hashes in {MANIFEST}")
    return salt, files


def age(args: list[str], stdin: bytes, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    path = search_path()  # also for any age plugin, which age looks up on PATH
    executable = shutil.which("age", path=path)
    if not executable:
        raise Failure("age was not found on PATH; install it from https://age-encryption.org")
    try:
        return subprocess.run(
            [executable, *args],
            input=stdin,
            capture_output=True,
            cwd=cwd,
            env={**os.environ, "PATH": path},
            timeout=AGE_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise Failure(f"age did not finish within {AGE_TIMEOUT} s") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise Failure(f"could not run age: {exc}") from exc


def encrypt(plaintext: bytes, recipients: list[str], target: Path) -> str:
    """Encrypt `plaintext` to `recipients` into `target`, and return age's warnings, if any."""
    args = ["--encrypt", "--armor", f"--output={target}"]
    args += [f"--recipient={recipient}" for recipient in recipients]
    result = age(args, plaintext, target.parent)
    message = result.stderr.decode(errors="replace").strip()
    if result.returncode:
        raise Failure(f"age could not encrypt: {message or f'exit {result.returncode}'}")
    return message


def decrypt(ciphertext: bytes, key: bytes, name: str, private: Path) -> bytes:
    """`ciphertext` decrypted with `key`, which age reads from its standard input: the key is
    never on a command line or in a file."""
    path = private / "bundle.age"
    path.write_bytes(ciphertext)
    result = age(["--decrypt", "--identity=-", str(path)], key, private)
    if result.returncode == 0:
        return result.stdout
    # age's own message is never shown: it could quote part of a malformed key.
    if b"no identity matched" in result.stderr:
        raise Failure(f"the key does not match any of the keys {name} is encrypted to")
    raise Failure(f"could not decrypt {name}: it is damaged, or the key is not an age identity")


def open_bundle(
    manifest: Manifest, ciphertext: bytes, key: bytes, name: str, private: Path
) -> tuple[bytes, list[File]]:
    if digest(ciphertext) != manifest.sha256:
        raise Mismatch(f"{name} does not match the SHA-256 in {MANIFEST}")
    return unpack(decrypt(ciphertext, key, name, private), manifest, name)


def read_key(name: str) -> bytes:
    try:
        if name == "-":
            key = sys.stdin.buffer.read()
            # Older shells pass a here-string as a deleted file, which stays readable through
            # /proc for as long as it is open.
            os.dup2(os.open(os.devnull, os.O_RDONLY), sys.stdin.fileno())
        else:
            key = Path(name).read_bytes()
    except OSError as exc:
        raise Failure(f"cannot read the key: {exc.strerror}") from exc
    if not key.strip():
        raise Failure(
            "the key is empty (GitHub passes no secrets to workflows that run for pull requests "
            "from forks)"
        )
    return key


def place(root: Path, path: str) -> Path:
    """`root / path` with its missing folders created, unless a symlinked folder on the way leads
    out of `root`."""
    target = root.joinpath(*PurePosixPath(path).parts)
    existing = target.parent
    while not existing.exists():
        existing = existing.parent
    if not existing.resolve().is_relative_to(root.resolve()):
        raise Failure(f"{path} leads out of {root} through a symbolic link")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise Failure(f"cannot create the folder for {path}: {exc.strerror}") from exc
    return target


def write(target: Path, data: bytes, executable: bool) -> None:
    """Create a file at `target`. O_EXCL: never through a symlink, or over another file."""
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755 if executable else 0o644)
        with os.fdopen(fd, "wb") as file:
            file.write(data)
    except OSError as exc:
        raise Failure(f"cannot write {target}: {exc.strerror}") from exc


def write_ignore(folder: Path, text: str) -> None:
    """Write the sealed folder's .gitignore, in place of whatever is there."""
    try:
        if os.path.lexists(folder / IGNORE):
            (folder / IGNORE).unlink()
    except OSError as exc:
        raise Failure(f"cannot replace {folder / IGNORE}: {exc.strerror}") from exc
    write(folder / IGNORE, text.encode(), False)


def remove(directory: Path) -> None:
    """Delete `directory`, also when tests made folders in it read-only. Symlinks in it, such as
    linked dependency folders, are removed without touching what they point to. A cancelled job
    gets SIGINT and then SIGTERM, which must not stop this half way."""
    signals = (signal.SIGINT, signal.SIGTERM)
    previous = [signal.signal(signum, signal.SIG_IGN) for signum in signals]
    try:
        delete(directory)
    finally:
        for signum, handler in zip(signals, previous, strict=True):
            signal.signal(signum, handler)


def delete(directory: Path) -> None:
    for root, folders, _ in os.walk(directory):
        for folder in folders:
            path = os.path.join(root, folder)
            if not os.path.islink(path):
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o700)
    shutil.rmtree(directory, ignore_errors=True)
    if directory.exists():
        print(display(f"holdout: could not delete all of {directory}"), file=sys.stderr)


@contextlib.contextmanager
def private() -> Generator[Path]:
    """A new folder only the current user can open, deleted with everything in it at the end."""
    # Resolved, as git records a worktree's path: once the folder is gone, git can no longer
    # resolve a symlink in the path (such as /tmp on macOS) to match it.
    folder = Path(tempfile.mkdtemp(prefix="holdout-")).resolve()
    try:
        yield folder
    finally:
        remove(folder)


@contextlib.contextmanager
def worktree(repo: Path, path: Path) -> Generator[Path]:
    """A detached checkout of HEAD at `path`, removed again however the block ends."""
    try:
        # No hooks: the repository's config may point core.hooksPath into the checkout.
        hooks = "core.hooksPath=/dev/null"
        git(repo, "-c", hooks, "worktree", "add", "--quiet", "--detach", str(path), "HEAD")
        yield path
    finally:
        remove(path)
        # Also removes a locked worktree, and works now that its folder is gone.
        with contextlib.suppress(Failure):  # as when it was never added
            git(repo, "worktree", "remove", "--force", "--force", str(path))


def collect(folder: Path) -> list[File]:
    """Every file in `folder` but holdout's own and those in __pycache__ folders."""

    def fail(exc: OSError) -> None:
        raise Failure(f"cannot read {exc.filename}: {exc.strerror}")

    files = []
    for root, folders, names in os.walk(folder, onerror=fail):
        here = Path(root)
        for name in folders + names:
            if (here / name).is_symlink():
                raise Failure(f"{here / name} is a symbolic link; holdout only seals files")
        folders[:] = sorted(name for name in folders if name != "__pycache__")
        for name in sorted(names):
            path = here / name
            if here == folder and name in OWN_FILES:
                continue
            if not path.is_file() or not plain(path.relative_to(folder).parts):
                raise Failure(f"{path} is not a regular file of the tests")
            try:
                data, mode = path.read_bytes(), path.stat().st_mode
            except OSError as exc:
                raise Failure(f"cannot read {path}: {exc.strerror}") from exc
            files.append(File(path.relative_to(folder).as_posix(), data, bool(mode & 0o111)))
    return files


def command_line(action: str, folder: str) -> str:
    return f"holdout {action} {'-- ' if folder.startswith('-') else ''}{shlex.quote(folder)}"


def ignore_text(visible: list[str]) -> str:
    """The sealed folder's .gitignore: everything but holdout's own files and `visible`, with the
    folders on the way to them."""
    keep = set(visible)
    for path in visible:
        parts = path.split("/")
        keep |= {"/".join(parts[:end]) + "/" for end in range(1, len(parts))}
    rules = []
    for path in sorted(keep):
        path = re.sub(r"([\\*?\[])", r"\\\1", path)  # a name, not a pattern
        rules.append(f"!/{path[:-1]}\\ \n" if path.endswith(" ") else f"!/{path}\n")
    return IGNORE_TEXT + "".join(rules)


def note(folder: str) -> str:
    return (
        "# Sealed tests\n\n"
        "The tests in this folder are sealed with [holdout](https://github.com/isumitjha/holdout): "
        f"`{BUNDLE}` holds them, encrypted with [age](https://age-encryption.org) to the keys in "
        f"`{MANIFEST}`, and only CI has a private key that opens it. CI runs them and reports how "
        "many pass, with an opaque ID for each one that fails, and nothing else.\n\n"
        "They are hidden on purpose, so that changes are checked against tests their author never "
        f"saw. To change them, someone with the key runs `{command_line('unseal', folder)}`, edits the "
        f"files and runs `{command_line('seal', folder)}`.\n"
    )


def runner_of(words: list[str]) -> str:
    names = [PurePosixPath(word).name for word in words]
    if {"pytest", "py.test"} & set(names):
        return "pytest"
    if ("go", "test") in itertools.pairwise(names):
        return "go"
    return next((name for name in ("vitest", "jest") if name in names), "other")


def split(command: str) -> list[str]:
    try:
        words = shlex.split(command)
    except ValueError as exc:
        raise Failure(f"cannot split the command into words: {exc}") from exc
    if not words:
        raise Failure("the command is empty")
    return words


def check_recipients(recipients: list[str]) -> None:
    if any(not recipient.strip() or not recipient.isprintable() for recipient in recipients):
        raise Failure("--recipient must be an age public key on one line")


def write_bundle(folder: Path, payload: bytes, recipients: list[str]) -> tuple[bytes, str]:
    """Encrypt `payload` into the folder's bundle: its ciphertext, and age's warnings, if any."""
    fd, temporary = tempfile.mkstemp(dir=folder, prefix=".holdout-")
    os.close(fd)
    try:
        warnings = encrypt(payload, recipients, Path(temporary))
        ciphertext = Path(temporary).read_bytes()
        os.replace(temporary, folder / BUNDLE)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
    return ciphertext, warnings


def seal(args: Namespace) -> int:
    top, prefix = repository()
    rel = inside(prefix, args.folder, "folder")
    folder = folder_in(top, rel)
    if not folder.is_dir():
        raise Failure(f"{args.folder} is not a folder")
    old = read_bundle(folder, args.folder)[0] if (folder / MANIFEST).exists() else None
    recipients = args.recipient or (old.recipients if old else [])
    if not recipients:
        raise Failure("give CI's age public key with --recipient")
    if args.command is not None:
        command, directory = args.command, prefix.rstrip("/") or "."
    elif old:
        command, directory = old.command, old.directory
    else:
        raise Failure("give the command that runs the tests with --command")
    check_recipients(recipients)
    words = split(command)
    runner = args.runner
    if runner == "auto":
        runner = old.runner if old and args.command is None else runner_of(words)
    ignore = folder / IGNORE
    if os.path.lexists(ignore) and not (
        ignore.is_file() and ignore.read_text(errors="replace").startswith(IGNORE_FIRST_LINE)
    ):
        raise Failure(
            f"{args.folder}/{IGNORE} was not written by holdout; move its rules up a folder"
        )
    visible = set(old.visible) if old else set()
    files = [file for file in collect(folder) if file.path not in visible]
    if args.share is not None:
        if old:
            raise Failure("--share only applies the first time a folder is sealed")
        tests = [file for file in files if TEST_FILE.fullmatch(PurePosixPath(file.path).name)]
        if not tests:
            raise Failure(f"{args.folder} has no test files to choose from")
        picked = secrets.SystemRandom().sample(tests, max(1, round(len(tests) * args.share)))
        chosen = {file.path for file in picked}
        visible = {file.path for file in files} - chosen
        if any("\n" in path for path in visible):
            raise Failure("a file that stays visible has a line break in its name")
        files = [file for file in files if file.path in chosen]
    if not files:
        raise Failure(f"{args.folder} has no files to seal")

    # Checked before anything changes, while the files are still there.
    paths = [f":(literal){rel}/{file.path}" for file in files]
    tracked = git(top, "ls-files", "-z", "--", *paths).stdout
    committed = git(top, "rev-list", "-n", "1", "--all", "--", *paths).stdout

    ciphertext, warnings = write_bundle(folder, pack(files, secrets.token_bytes(16)), recipients)
    hashes = sorted(digest(file.data) for file in files)
    manifest = Manifest(
        recipients, command, runner, directory, digest(ciphertext), hashes, sorted(visible)
    )
    (folder / MANIFEST).write_bytes(manifest.dump())
    (folder / NOTE).write_text(note(rel))
    write_ignore(folder, ignore_text(manifest.visible))

    for file in files:
        (folder / file.path).unlink()
    for root, folders, _ in os.walk(folder, topdown=False):
        for name in folders:
            path = Path(root, name)
            if name == "__pycache__":  # compiled copies of the tests
                shutil.rmtree(path)
            else:
                with contextlib.suppress(OSError):  # only empty folders
                    path.rmdir()

    if warnings:
        print(display(warnings), file=sys.stderr)
    sealed = count(len(files), "file")
    print(display(f"holdout: sealed {sealed} into {args.folder}/{BUNDLE} and removed them."))
    if visible:
        print(display(f"{count(len(visible), 'file')} stay visible, as listed in {MANIFEST}."))
    if committed:
        print(
            "holdout: some of them are in git history, where anyone with the repository can read "
            "them. Write new tests, or remove them from the history (for example with git "
            "filter-repo) before you publish it."
        )
    elif tracked:
        print("holdout: some of them are staged in git; unstage them so they are not committed.")
    print(
        display(
            f"Commit {', '.join(OWN_FILES)} in {args.folder}, and keep the private key out "
            "of the repository: give it to CI as a secret."
        )
    )
    return 0


def unseal(args: Namespace) -> int:
    top, prefix = repository()
    folder = folder_in(top, inside(prefix, args.folder, "folder"))
    manifest, ciphertext = read_bundle(folder, args.folder)
    key = read_key(args.key_file)
    with private() as tmp:
        _, files = open_bundle(manifest, ciphertext, key, f"{args.folder}/{BUNDLE}", tmp)
    existing = [file for file in files if os.path.lexists(folder / file.path)]
    if existing:
        there = count(len(existing), "file")
        raise Failure(f"{args.folder} already has {there} of the bundle; move them first")
    # Before any test is written: a change may have removed or edited the .gitignore.
    write_ignore(folder, ignore_text(manifest.visible))
    for file in files:
        write(place(folder, file.path), file.data, file.executable)
    print(display(f"holdout: unsealed {count(len(files), 'file')} into {args.folder}."))
    seal_again = command_line("seal", args.folder)
    print(display(f"git ignores them there. Run `{seal_again}` when you are done."))
    return 0


def rekey(args: Namespace) -> int:
    top, prefix = repository()
    folder = folder_in(top, inside(prefix, args.folder, "folder"))
    manifest, ciphertext = read_bundle(folder, args.folder)
    check_recipients(args.recipient)
    key = read_key(args.key_file)
    with private() as tmp:
        salt, files = open_bundle(manifest, ciphertext, key, f"{args.folder}/{BUNDLE}", tmp)
    # The same files and salt, so the tests keep their opaque IDs; only the keys change.
    ciphertext, warnings = write_bundle(folder, pack(files, salt), args.recipient)
    manifest = dataclasses.replace(manifest, recipients=args.recipient, sha256=digest(ciphertext))
    (folder / MANIFEST).write_bytes(manifest.dump())
    if warnings:
        print(display(warnings), file=sys.stderr)
    keys = count(len(args.recipient), "key")
    print(
        display(
            f"holdout: {args.folder}/{BUNDLE} is now encrypted to {keys}; commit it with "
            f"{MANIFEST}."
        )
    )
    print(
        "The old keys still open the earlier copies in git history, so if one leaked, the tests "
        "are known: write new ones. rekey only changes who can open the bundle from now on."
    )
    return 0


def check_event(allowed: bool) -> None:
    """Refuse to run a fork's code on the events where it can get the repository's secrets: a
    private repository can pass them to pull requests from forks, too."""
    name = os.environ.get("GITHUB_EVENT_NAME")
    if name not in ("pull_request", "pull_request_target", "workflow_run") or allowed:
        return
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        if name == "workflow_run":
            head = event["workflow_run"]["head_repository"]["full_name"]
        else:
            head = event["pull_request"]["head"]["repo"]["full_name"]
        own = head == event["repository"]["full_name"]
    except (KeyError, TypeError, ValueError, OSError):
        own = False  # a fork that was deleted has no head repository
    if not own:
        raise Failure(
            f"refusing to run on {name} for code from a fork: it would run next to the hidden "
            "tests and could read them (see the trust model in the README to allow it)"
        )


def lines(values: list[str]) -> list[str]:
    """The entries of a repeatable option; a value may hold several, one per line, as the
    action's inputs do."""
    return [line.strip() for value in values for line in value.splitlines() if line.strip()]


def link(repo: Path, root: Path, path: str) -> None:
    source = repo / path
    if not os.path.lexists(source):
        raise Failure(f"--link {path}: not found in the checkout")
    target = place(root, path)
    if not os.path.lexists(target):  # a path the commit has is left as it is
        target.symlink_to(source)


def report_args(runner: str, report: Path) -> list[str]:
    """Arguments that make the test runner write its results to `report` (for go test, the
    results go to standard output, which goes to `report`)."""
    if runner == "pytest":
        return [f"--junitxml={report}"]
    if runner == "vitest":
        # --no-cache: Vitest would keep the names of the test files in node_modules/.vite.
        return ["--reporter=junit", f"--outputFile.junit={report}", "--no-cache"]
    if runner == "jest":
        return ["--json", f"--outputFile={report}"]
    return ["-json"] if runner == "go" else []


def execute(argv: list[str], cwd: Path, tmp: Path, timeout: int, output: Path | None) -> int | None:
    """The exit status of `argv`, or None if it took longer than `timeout` seconds. Its standard
    output goes to `output` or nowhere, its errors nowhere, and temporary files it makes to `tmp`."""
    env = {name: value for name, value in os.environ.items() if name not in RUNNER_FILES}
    env |= {"TMPDIR": str(tmp), "TMP": str(tmp), "TEMP": str(tmp)}
    # Go keeps compiled tests in its build cache, which actions/setup-go saves after the job.
    env["GOCACHE"] = str(tmp / "go-build")
    try:
        with open(output or os.devnull, "wb") as stdout:
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except OSError as exc:
        raise Failure(f"could not run {argv[0]}: {exc.strerror or exc}") from exc
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    finally:
        # The whole process group, so nothing the tests started keeps running.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def junit_cases(data: bytes) -> list[tuple[str, str]]:
    """("passed", "failed" or "skipped", name) for each test case in a JUnit XML report."""
    cases: list[list[str]] = []
    path: list[str] = []

    def start(tag: str, attributes: dict[str, str]) -> None:
        if tag == "testcase":
            cases.append(
                ["passed", f"{attributes.get('classname', '')}\0{attributes.get('name', '')}"]
            )
        elif path and path[-1] == "testcase" and tag in ("failure", "error"):
            cases[-1][0] = "failed"
        elif path and path[-1] == "testcase" and tag == "skipped" and cases[-1][0] == "passed":
            cases[-1][0] = "skipped"
        path.append(tag)

    def refuse(*_: object) -> None:
        # A test report needs no document type; refusing one rules out entity expansion.
        raise ValueError("the report declares a document type")

    parser = expat.ParserCreate()
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda _: path.pop()
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.Parse(data, True)
    return [(state, name) for state, name in cases]


def jest_cases(data: bytes, checkout: Path) -> list[tuple[str, str]]:
    cases = []
    for suite in json.loads(data)["testResults"]:
        # Jest names files by their absolute path, which holds the random name of the checkout.
        path = os.path.relpath(suite["name"], checkout)
        results = suite["assertionResults"]
        if not results and suite["status"] == "failed":  # the file did not load
            cases.append(("failed", path))
        for result in results:
            state = {"passed": "passed", "failed": "failed"}.get(result["status"], "skipped")
            title = " > ".join([*result["ancestorTitles"], result["title"]])
            cases.append((state, f"{path}\0{title}"))
    return cases


def go_cases(data: bytes) -> list[tuple[str, str]]:
    """Cases from the events of `go test -json`. A package that fails with no failed test, as
    when it does not build, counts as one failed case."""
    states = {"pass": "passed", "fail": "failed", "skip": "skipped"}
    cases, failed, broken = [], set(), []
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):  # go test also prints lines that are not events
            continue
        action, package, test = event.get("Action"), event.get("Package"), event.get("Test")
        if action in states and test:
            cases.append((states[action], f"{package}\0{test}"))
            if action == "fail":
                failed.add(package)
        elif action == "fail" and package:
            broken.append(package)
    return cases + [("failed", package) for package in broken if package not in failed]


def testcases(
    runner: str, report: Path, salt: bytes, checkout: Path
) -> list[tuple[str, str]] | None:
    """("passed", "failed" or "skipped", opaque ID) for each test case in the runner's report, or
    None if there is no readable report. The ID is keyed with a salt from the bundle, so it says
    nothing about the test without the key."""
    try:
        if not stat.S_ISREG(report.lstat().st_mode) or report.stat().st_size > MAX_REPORT:
            return None
        data = report.read_bytes()
        if runner == "jest":
            cases = jest_cases(data, checkout)
        elif runner == "go":
            cases = go_cases(data)
        else:
            cases = junit_cases(data)
    except (OSError, ValueError, KeyError, TypeError, LookupError, expat.ExpatError):
        return None
    # One state per test, the worst: pytest reports a test that fails and then errors in its
    # teardown twice.
    states: dict[str, str] = {}
    for state, name in cases:
        states[name] = max(states.get(name, state), state, key=STATES.index)
    return [
        (state, hmac.new(salt, name.encode(), "sha256").hexdigest()[:10])
        for name, state in states.items()
    ]


def outcome(
    runner: str, status: int | None, report: Path, salt: bytes, timeout: int, checkout: Path
) -> Outcome:
    if status is None:
        raise Failure(f"the hidden tests took longer than {timeout} s and were stopped")
    if status < 0:
        raise Failure(f"the test command was stopped by signal {-status}")
    if runner == "other":
        if status:
            return Outcome(1, "failed", f"The hidden tests fail (exit {status}).", {}, [])
        return Outcome(0, "passed", "The hidden tests pass.", {}, [])
    cases = testcases(runner, report, salt, checkout)
    if cases is None:
        raise Failure(f"the test command exited with {status} and wrote no test report")
    counts = {
        state: sum(found == state for found, _ in cases)
        for state in ("passed", "failed", "skipped")
    }
    failed = sorted(case for state, case in cases if state == "failed")
    if not counts["passed"] and not failed:
        raise Failure(f"no hidden test ran (the test command exited with {status})")
    summary = "Hidden tests: " + ", ".join(f"{number} {state}" for state, number in counts.items())
    if failed:
        return Outcome(1, "failed", summary + ".", counts, failed)
    if status:
        raise Failure(f"every hidden test passed, but the test command exited with {status}")
    return Outcome(0, "passed", summary + ".", counts, failed)


def publish(found: Outcome, github: bool) -> None:
    print(f"holdout: {found.summary}")
    if found.failed:
        print(f"Failed, by opaque ID: {' '.join(found.failed)}")
    if not github:
        return
    if found.status:
        annotate("error", found.summary)
    if output := os.environ.get("GITHUB_OUTPUT"):
        values = {
            "result": found.result,
            **{state: "" for state in ("passed", "failed", "skipped")},
        }
        values |= {state: str(number) for state, number in found.counts.items()}
        with open(output, "a", encoding="utf-8") as file:
            file.write("".join(f"{name}={value}\n" for name, value in values.items()))
    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        text = ["", "### holdout", "", found.summary, ""]
        if found.failed:
            text += ["Failed, by opaque ID: " + " ".join(f"`{case}`" for case in found.failed), ""]
        with open(step_summary, "a", encoding="utf-8") as file:
            file.write("\n".join(text))


def supports(folder: Path, visible: list[str]) -> Generator[File]:
    """The visible files in `folder` that are not tests, such as a conftest.py."""
    for path in visible:
        found = folder / path
        if (
            not TEST_FILE.fullmatch(found.name)
            and found.parent.resolve().is_relative_to(folder.resolve())
            and found.is_file()
            and not found.is_symlink()
        ):
            yield File(path, found.read_bytes(), os.access(found, os.X_OK))


def put(checkout: Path, rel: str, files: list[File], visible: list[str]) -> None:
    """Make `rel` in `checkout` hold the sealed files, the visible files that are not tests, such
    as a conftest.py, and nothing else: not a conftest.py the change added there, nor the visible
    tests, which are not hidden and need not be counted."""
    folder = checkout / rel
    try:
        if os.path.lexists(folder):
            if not folder.parent.resolve().is_relative_to(checkout.resolve()):
                raise Failure("leads out of the checkout")
            if folder.is_dir() and not folder.is_symlink():
                files = [*files, *supports(folder, visible)]
                shutil.rmtree(folder)
            else:
                folder.unlink()
        for file in files:
            write(place(checkout, f"{rel}/{file.path}"), file.data, file.executable)
    except (Failure, OSError) as exc:
        # The message would name a hidden file.
        raise Failure(
            f"cannot write the sealed tests into {rel} in the checkout: a folder on the way is a "
            "symbolic link, or not a folder"
        ) from exc


def run(args: Namespace) -> int:
    check_event(args.allow_forks)
    key = read_key(args.key_file)
    top, prefix = repository()
    rel = inside(prefix, args.folder, "folder")
    links = [inside(prefix, path, "--link") for path in lines(args.link)]
    name = f"{rel}/{BUNDLE}"
    if args.base.strip():
        # From the base commit, so that a pull request cannot swap the tests for its own: anyone
        # can encrypt files to a public key.
        base = commit(top, args.base)
        data, bundle = blob(top, base, f"{rel}/{MANIFEST}"), blob(top, base, name)
        if data is None or bundle is None:
            raise Failure(f"{base[:12]} ({args.base}) has no sealed tests in {rel}")
        print(display(f"holdout: running the sealed tests in {rel} from {base[:12]}"), flush=True)
        here = top / rel
        if not all(
            (here / file).is_file()
            and not (here / file).is_symlink()
            and (here / file).read_bytes() == content
            for file, content in ((MANIFEST, data), (BUNDLE, bundle))
        ):
            raise Failure(
                f"this checkout changes the sealed tests in {rel}: only a maintainer can change "
                f"them, on the base branch, or by merging this change without this check"
            )
        manifest = load_manifest(data, f"{rel}/{MANIFEST} in {base[:12]}")
    else:
        manifest, bundle = read_bundle(folder_in(top, rel), rel)
        print(display(f"holdout: running the sealed tests in {rel}"), flush=True)
    argv = split(manifest.command)
    with private() as tmp:
        salt, files = open_bundle(manifest, bundle, key, name, tmp)
        with worktree(top, tmp / "checkout") as checkout:
            put(checkout, rel, files, manifest.visible)
            for path in links:
                link(top, checkout, path)
            cwd = checkout / manifest.directory
            if not cwd.is_dir():
                raise Failure(f"the folder {manifest.directory} for the test command is missing")
            report = tmp / "report"
            (tmp / "tmp").mkdir()
            argv += report_args(manifest.runner, report)
            output = report if manifest.runner == "go" else None
            status = execute(argv, cwd, tmp / "tmp", args.timeout, output)
            found = outcome(manifest.runner, status, report, salt, args.timeout, checkout)
    publish(found, args.github)
    return found.status


def loose_files(folder: Path, visible: list[str]) -> int:
    """How many files in `folder` are neither holdout's own nor meant to stay visible."""
    keep = {*OWN_FILES, *visible}
    total = 0
    for root, _, names in os.walk(folder):
        total += sum(Path(root, name).relative_to(folder).as_posix() not in keep for name in names)
    return total


def copies(top: Path, hashes: set[str]) -> list[str]:
    """Files tracked by git that have the content of a sealed file."""
    found = []
    for name in os.fsdecode(git(top, "ls-files", "-z").stdout).split("\0"):
        path = top / name
        if name and not path.is_symlink() and path.is_file():
            with contextlib.suppress(OSError), path.open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() in hashes:
                    found.append(name)
    return found


def verify(args: Namespace) -> int:
    top, prefix = repository()
    folder = folder_in(top, inside(prefix, args.folder, "folder"))
    manifest, ciphertext = read_bundle(folder, args.folder)
    problems = []
    try:
        if args.key_file:
            key = read_key(args.key_file)
            with private() as tmp:
                open_bundle(manifest, ciphertext, key, f"{args.folder}/{BUNDLE}", tmp)
        elif digest(ciphertext) != manifest.sha256:
            raise Mismatch(f"{BUNDLE} does not match the SHA-256 in {MANIFEST}")
    except Mismatch as exc:
        problems.append(str(exc))
    ignore, expected = folder / IGNORE, ignore_text(manifest.visible).encode()
    if ignore.is_symlink() or not ignore.is_file() or ignore.read_bytes() != expected:
        problems.append(f"{IGNORE} is missing or changed, so unsealed tests could be committed")
    if loose := loose_files(folder, manifest.visible):
        problems.append(f"{count(loose, 'file')} besides the sealed bundle: seal or delete them")
    problems += [
        f"{path} is tracked by git and has the content of a sealed file"
        # An empty file, such as an __init__.py, has the content of every other empty file.
        for path in copies(top, set(manifest.files) - {digest(b"")})
    ]
    github = os.environ.get("GITHUB_ACTIONS") == "true"
    with verbatim(github, sys.stdout):
        if problems:
            print(display(f"holdout: {args.folder} has problems:"))
            for problem in problems:
                print(display(f"  {problem}"))
        else:
            checked = " (contents checked with the key)" if args.key_file else ""
            sealed = count(len(manifest.files), "sealed file")
            print(
                display(f"holdout: {args.folder}: {sealed}, {BUNDLE} matches {MANIFEST}{checked}.")
            )
    return 1 if problems else 0


def positive(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a whole number above 0, got {text!r}")
    return number


def share(text: str) -> float:
    try:
        number = float(text)
    except ValueError:
        number = 0.0
    if not 0 < number <= 1:
        raise argparse.ArgumentTypeError(f"expected a number above 0 and at most 1, got {text!r}")
    return number


def package_version() -> str:
    try:
        return version("isumitjha-holdout")
    except PackageNotFoundError:  # run straight from a checkout, as the action does
        return "unknown"


def stop(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)  # so that the temporary files are removed on a cancelled job


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(
        prog="holdout",
        description="Keep acceptance tests where coding agents cannot read them: sealed with age "
        "in the repository, and run in CI, which reports how many pass and nothing else.",
    )
    main_parser.add_argument("--version", action="version", version=package_version())
    commands = main_parser.add_subparsers(dest="action", required=True, metavar="COMMAND")

    sealer = commands.add_parser(
        "seal",
        help="encrypt the files of a test folder and remove them",
        description="Encrypt every file in FOLDER to the age public keys given, then remove the "
        f"files. FOLDER keeps {BUNDLE} (the encrypted files), {MANIFEST} (public keys, test "
        f"command and file hashes), {NOTE} (a short note) and a {IGNORE} that keeps unsealed "
        "files out of git.",
    )
    sealer.add_argument("folder", help="the folder of tests to seal")
    sealer.add_argument(
        "--recipient",
        action="append",
        default=[],
        metavar="PUBLIC_KEY",
        help="an age public key to encrypt to, such as CI's (repeatable; default: the keys the "
        "folder was sealed to before)",
    )
    sealer.add_argument(
        "--command",
        help="the command that runs the tests, from the current folder, such as 'pytest -q "
        "tests/acceptance'. Split into words like a shell would, but never run by one (default: "
        "the command the folder was sealed with before)",
    )
    sealer.add_argument(
        "--share",
        type=share,
        metavar="FRACTION",
        help="seal a random share of the test files, such as 0.3, and leave the rest of the "
        "folder where it is, visible. Only when the folder is sealed for the first time",
    )
    sealer.add_argument(
        "--runner",
        choices=("auto", *RUNNERS),
        default="auto",
        help="how holdout counts the results: pytest, vitest, jest and go report each test, other only "
        "whether the command passed. auto (default) picks it from the command",
    )

    key_help = "a file with the age private key, or - to read it from standard input"
    rekeyer = commands.add_parser(
        "rekey",
        help="encrypt sealed tests to other keys, without unsealing them",
        description="Decrypt the bundle of FOLDER in memory with the current key and encrypt the "
        "same files to the public keys given, which replace the old ones. No test file is "
        "written to disk, and the tests keep their opaque IDs. The old keys still open earlier "
        "copies of the bundle in git history: after a leak, write new tests instead.",
    )
    rekeyer.add_argument("folder", help="the sealed folder")
    rekeyer.add_argument("--key-file", required=True, metavar="PATH", help=key_help)
    rekeyer.add_argument(
        "--recipient",
        action="append",
        required=True,
        metavar="PUBLIC_KEY",
        help="an age public key to encrypt to (repeatable; replaces the current keys)",
    )

    unsealer = commands.add_parser(
        "unseal",
        help="decrypt sealed tests back into their folder",
        description="Decrypt the sealed files of FOLDER back into it, for a maintainer to edit "
        "and seal again.",
    )
    unsealer.add_argument("folder", help="the sealed folder")
    unsealer.add_argument("--key-file", required=True, metavar="PATH", help=key_help)

    runner = commands.add_parser(
        "run",
        help="run sealed tests and report only how many pass",
        description="Decrypt the sealed tests of FOLDER into a temporary checkout of HEAD, run "
        "their command there, and report how many passed, failed and were skipped, with an "
        "opaque ID for each failed test. Their names, output and files are never shown, and the "
        "checkout is deleted.",
        epilog="Exit status: 0 if every hidden test passes, 1 if any fails, 2 on errors.",
    )
    runner.add_argument("folder", help="the sealed folder")
    runner.add_argument("--key-file", required=True, metavar="PATH", help=key_help)
    runner.add_argument(
        "--base",
        default="",
        metavar="COMMIT",
        help="take the sealed tests from this commit, such as a pull request's base, instead of "
        "the working tree",
    )
    runner.add_argument(
        "--link",
        action="append",
        default=[],
        metavar="PATH",
        help="an untracked folder of the checkout, such as node_modules, to symlink into the "
        "temporary checkout (repeatable)",
    )
    runner.add_argument(
        "--timeout",
        type=positive,
        default=900,
        metavar="SECONDS",
        help="how long the test command may take (default: 900)",
    )
    runner.add_argument(
        "--github", action="store_true", help="add GitHub annotations, outputs and a job summary"
    )
    runner.add_argument(
        "--allow-forks",
        action="store_true",
        help="run code from a fork on pull_request, pull_request_target and workflow_run, where "
        "it could read the hidden tests",
    )

    verifier = commands.add_parser(
        "verify",
        help="check a sealed folder against its manifest",
        description=f"Check that {BUNDLE} matches the hash in {MANIFEST}, that FOLDER holds "
        "nothing else, and that no file tracked by git has the content of a sealed file. With "
        "--key-file, also decrypt the bundle and check each file's hash.",
        epilog="Exit status: 0 if all is well, 1 if there are problems, 2 on errors.",
    )
    verifier.add_argument("folder", help="the sealed folder")
    verifier.add_argument("--key-file", metavar="PATH", help=key_help)
    return main_parser


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    github = getattr(args, "github", False)
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        actions = {"seal": seal, "rekey": rekey, "unseal": unseal, "run": run, "verify": verify}
        return actions[args.action](args)
    except Failure as exc:
        with verbatim(github, sys.stderr):
            print(f"holdout: {display(str(exc))}", file=sys.stderr)
        if github:
            annotate("error", str(exc))
            if output := os.environ.get("GITHUB_OUTPUT"):
                with open(output, "a", encoding="utf-8") as file:
                    file.write("result=error\n")
        return 2
    except KeyboardInterrupt:
        print("holdout: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001
        # Not the traceback: it could quote a test report or a hidden file.
        print(f"holdout: unexpected error ({type(exc).__name__})", file=sys.stderr)
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous or signal.SIG_DFL)


if __name__ == "__main__":
    raise SystemExit(main())
