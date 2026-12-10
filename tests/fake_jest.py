"""A stand-in for `jest` in tests, so that they need no Node.js packages.

It finds the `test("name", ...)` calls in the *.test.js files under the current folder, fails each
test whose name ends with "fails", and reports the way Jest does: names, messages and paths in its
output, and with --json --outputFile=PATH a JSON report that names each file by its absolute
path. A file that holds "syntax error" does not load, as in Jest.
"""

import json
import re
import sys
from pathlib import Path

TEST = re.compile(r'test\("([^"]+)".*?// (.+?)$', re.DOTALL | re.MULTILINE)


def main() -> None:
    args = sys.argv[1:]
    report = next((arg.split("=", 1)[1] for arg in args if arg.startswith("--outputFile=")), "")
    suites, failed = [], 0
    for path in sorted(Path().glob("**/*.test.js")):
        text = path.read_text()
        if "syntax error" in text:
            print(f" FAIL  {path}\n  SyntaxError in {path}", file=sys.stderr)
            suites.append({"name": str(path.resolve()), "status": "failed", "assertionResults": []})
            failed += 1
            continue
        results = []
        for name, message in TEST.findall(text):
            status = "failed" if name.endswith("fails") else "passed"
            failed += status == "failed"
            print(f"  ● {name}\n\n    {message}\n\n      at {path}:5:26", file=sys.stderr)
            results.append(
                {
                    "ancestorTitles": ["refund"],
                    "title": name,
                    "status": status,
                    "failureMessages": [message] if status == "failed" else [],
                }
            )
        suites.append(
            {
                "name": str(path.resolve()),
                "status": "failed" if any(r["status"] == "failed" for r in results) else "passed",
                "assertionResults": results,
            }
        )
    if report and "--json" in args:
        Path(report).write_text(json.dumps({"success": not failed, "testResults": suites}))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
