"""A stand-in for `go test -json` in tests, run as `python fake_go.py test ./...`.

Each folder under the current one with *_test.go files is a package. It finds the `func TestX(`
declarations there, fails each test whose name ends with "Fails", and prints the events of
`go test -json` on standard output, with test names and messages, plus a package that does not
build when a file holds "build error". Like go, it keeps compiled tests in GOCACHE, and refuses to
run without one, so that tests never write to the real build cache.
"""

import json
import os
import re
import sys
from pathlib import Path

TEST = re.compile(r"func (Test\w+)\(")


def event(**fields: str) -> None:
    print(json.dumps(fields))


def main() -> None:
    cache = os.environ.get("GOCACHE")
    if not cache:
        sys.exit("go: GOCACHE is not set")
    failed = False
    for folder in sorted({path.parent for path in Path().glob("**/*_test.go")}):
        package = f"example.com/m/{folder.as_posix()}"
        text = "".join(path.read_text() for path in sorted(folder.glob("*_test.go")))
        if "build error" in text:
            event(ImportPath=package, Action="build-output", Output=f"{folder}/x_test.go: {text}")
            event(Action="fail", Package=package, FailedBuild=package)
            failed = True
            continue
        Path(cache).mkdir(parents=True, exist_ok=True)
        (Path(cache) / folder.name).write_text(text)
        package_failed = False
        for name in TEST.findall(text):
            event(Action="run", Package=package, Test=name)
            fails = name.endswith("Fails")
            output = f"    {folder}/x_test.go:5: {name} got 10.01, want 10\n" if fails else ""
            event(Action="output", Package=package, Test=name, Output=output)
            event(Action="fail" if fails else "pass", Package=package, Test=name)
            package_failed |= fails
        event(Action="fail" if package_failed else "pass", Package=package)
        failed |= package_failed
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
