"""A stand-in for `vitest run` in tests, so that they need no Node.js packages.

It finds the `test("name", ...)` calls in the *.test.ts files under the current folder, fails each
test whose name ends with "fails", and reports the way Vitest does: names, assertion messages and
file paths in its output, in a JUnit report (--reporter=junit --outputFile.junit=PATH), in the job
summary when GITHUB_STEP_SUMMARY is set (as Vitest's github-actions reporter does), in a results
cache in node_modules/.vite unless --no-cache is given, and in a coverage file.
"""

import os
import re
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

TEST = re.compile(r'test\("([^"]+)".*?// (.+?)$', re.DOTALL | re.MULTILINE)


def main() -> None:
    args = sys.argv[1:]
    report = next(
        (arg.split("=", 1)[1] for arg in args if arg.startswith("--outputFile.junit=")), ""
    )
    cases = []
    for path in sorted(Path().glob("**/*.test.ts")):
        if "node_modules" not in path.parts:
            for name, message in TEST.findall(path.read_text()):
                cases.append((path.as_posix(), name, message, name.endswith("fails")))
    failed = [case for case in cases if case[3]]
    for path, name, message, _ in failed:
        print(f" FAIL  {path} > {name}\nAssertionError: {message}\n ❯ {path}:5:26")
        print(f"Error in {path}: {message}", file=sys.stderr)
    print(f" Tests  {len(failed)} failed | {len(cases) - len(failed)} passed ({len(cases)})")
    Path("coverage").mkdir(exist_ok=True)
    Path("coverage/coverage-final.json").write_text(repr([case[0] for case in cases]))
    if "--no-cache" not in args:
        cache = Path("node_modules/.vite/vitest/results.json")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(repr([case[0] for case in cases]))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as file:
            file.write("".join(f"- {name}: {message}\n" for _, name, message, _ in failed))
    if report and "--reporter=junit" in args:
        rows = []
        for path, name, message, fails in cases:
            failure = (
                f'<failure message={quoteattr(message)} type="AssertionError">{path}</failure>'
            )
            rows.append(
                f'<testcase classname={quoteattr(path)} name={quoteattr(name)} time="0.001">'
                f"{failure if fails else ''}</testcase>"
            )
        Path(report).write_text(
            '<?xml version="1.0" encoding="UTF-8" ?>\n<testsuites name="vitest tests">'
            f'<testsuite name="suite">{"".join(rows)}</testsuite></testsuites>\n'
        )
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
