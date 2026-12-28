#!/usr/bin/env python3
"""Sandbox entrypoint for the Muara Defined Risk options entry.

The grading sandbox is offline and asks for exactly one artefact: the bind
file PREDICTED.json, reproduced byte for byte under the output directory.
This program therefore does no trading and no networking.  It locates the
bind file, sanity-checks it, and copies its raw bytes unchanged so that two
consecutive sandbox runs produce identical output.
"""

import json
import os
import sys

MAX_BIND_BYTES = 16384
BIND_NAME = "PREDICTED.json"


def candidate_sources():
    """Yield the places the bind file may live, most specific first."""
    seen = []
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (
        os.path.join("/bot", BIND_NAME),
        os.path.join(here, BIND_NAME),
        os.path.join(os.getcwd(), BIND_NAME),
    ):
        if path not in seen:
            seen.append(path)
            yield path


def load_bind_bytes():
    for path in candidate_sources():
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                return path, handle.read()
    raise FileNotFoundError(
        "PREDICTED.json not found next to main.py, in /bot, or in the cwd"
    )


def validate(raw):
    if not raw:
        raise ValueError("PREDICTED.json is empty")
    if len(raw) > MAX_BIND_BYTES:
        raise ValueError(
            "PREDICTED.json is %d bytes, over the %d byte cap"
            % (len(raw), MAX_BIND_BYTES)
        )
    # Decoding first proves the payload is UTF-8; json.loads then proves it
    # is a JSON document.  The bytes themselves are never re-serialised.
    document = json.loads(raw.decode("utf-8"))
    if not isinstance(document, dict):
        raise ValueError("PREDICTED.json must hold a JSON object")
    # A bind file without its handle, order, or signed receipt cannot be
    # scored; failing loudly here beats shipping a broken copy.
    for key in ("handle", "order", "receipt"):
        if not document.get(key):
            raise ValueError("PREDICTED.json is missing %r" % key)
    return document


def output_directory():
    configured = os.environ.get("OUTPUT_DIR")
    if configured:
        return configured
    if os.path.isdir("/output"):
        return "/output"
    return os.path.join(os.getcwd(), "output")


def main():
    source, raw = load_bind_bytes()
    validate(raw)
    destination_dir = output_directory()
    os.makedirs(destination_dir, exist_ok=True)
    destination = os.path.join(destination_dir, BIND_NAME)
    # Write via a sibling temp file then rename, so a reader never sees a
    # half-written bind file and repeat runs stay byte-identical.
    temporary = destination + ".tmp"
    with open(temporary, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, destination)
    os.chmod(destination, 0o644)
    print("copied %s (%d bytes) to %s" % (source, len(raw), destination))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print("main.py: %s" % error, file=sys.stderr)
        sys.exit(1)
