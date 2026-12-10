"""A stand-in for the age command in tests: the same options and messages, and no cryptography.

Its "encrypted" file is the plaintext in base64, after a header line that lists the recipients and
a SHA-256 of the rest, so that the tests run where age is not installed. The key line
FAKE-SECRET-KEY-<name> opens files for the recipient fake1<name>. When decryption fails, it prints
the key it was given, so that tests can check that holdout never passes age's messages on.
"""

import argparse
import base64
import hashlib
import json
import sys
from typing import NoReturn

MAGIC = b"fake-age\n"


def fail(message: str) -> NoReturn:
    print(f"age: error: {message}", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(prog="age")
    parser.add_argument("-e", "--encrypt", action="store_true")
    parser.add_argument("-d", "--decrypt", action="store_true")
    parser.add_argument("-a", "--armor", action="store_true")
    parser.add_argument("-r", "--recipient", action="append", default=[])
    parser.add_argument("-i", "--identity", action="append", default=[])
    parser.add_argument("-o", "--output")
    parser.add_argument("input", nargs="?")
    args = parser.parse_args()
    if args.decrypt:
        if args.identity != ["-"] or not args.input:
            fail("this stand-in only reads the key from standard input")
        key = sys.stdin.read()
        names = {line.strip() for line in key.splitlines() if not line.startswith("#")}
        with open(args.input, "rb") as file:
            data = file.read()
        header, _, body = data.removeprefix(MAGIC).partition(b"\n")
        try:
            meta = json.loads(header)
            plaintext = base64.b64decode(body, validate=True)
        except ValueError:
            fail(f"failed to read header: malformed file for key {key!r}")
        if not data.startswith(MAGIC) or hashlib.sha256(body).hexdigest() != meta["sha256"]:
            fail(f"chacha20poly1305: message authentication failed for key {key!r}")
        if not {f"FAKE-SECRET-KEY-{r.removeprefix('fake1')}" for r in meta["recipients"]} & names:
            fail(f"no identity matched any of the recipients for key {key!r}")
        sys.stdout.buffer.write(plaintext)
        return
    for recipient in args.recipient:
        if not recipient.startswith("fake1"):
            fail(f"malformed recipient {recipient!r}: unknown recipient type")
    if not args.recipient or not args.output:
        fail("this stand-in needs -r and -o")
    body = base64.b64encode(sys.stdin.buffer.read())
    meta = {"recipients": args.recipient, "sha256": hashlib.sha256(body).hexdigest()}
    with open(args.output, "wb") as file:
        file.write(MAGIC + json.dumps(meta).encode() + b"\n" + body)


if __name__ == "__main__":
    main()
