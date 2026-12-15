#!/usr/bin/env python3
"""Import a local export into the running Airtube container without a browser."""

from pathlib import Path
import subprocess
import sys


def main():
    if len(sys.argv) != 2:
        raise SystemExit(
            "Usage: sudo python3 deploy/import_cookies.py /path/to/cookies.txt"
        )
    if sys.argv[1] == "-":
        data = sys.stdin.buffer.read(256 * 1024 + 1)
    else:
        with Path(sys.argv[1]).expanduser().open("rb") as handle:
            data = handle.read(256 * 1024 + 1)
    if len(data) > 256 * 1024:
        raise SystemExit("Cookie file must be smaller than 256 KB.")
    code = """import sys
import app
try:
    app.save_cookies(sys.stdin.buffer.read(256 * 1024 + 1))
except app.CookieFileError:
    raise SystemExit('Invalid Netscape export or no YouTube cookies found.')
print('YouTube cookies saved on the server and reused automatically.')
"""
    # Send session values via stdin, never command-line arguments or logs.
    subprocess.run(
        ["docker", "compose", "exec", "-T", "airtube", "python", "-c", code],
        input=data,
        cwd=Path(__file__).resolve().parent.parent,
        check=True,
    )


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit(
            "Import failed. Check the local file path and that Airtube is running."
        )
