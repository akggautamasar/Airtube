#!/usr/bin/env python3
"""Add Airtube to a running host Caddy without changing unrelated sites."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BEGIN = "# BEGIN AIRTUBE MANAGED SITE"
END = "# END AIRTUBE MANAGED SITE"


def candidate_config(text, hostname):
    block = f"""{BEGIN}
{hostname} {{
    reverse_proxy 127.0.0.1:18120
}}
{END}"""
    if BEGIN in text:
        if text.count(BEGIN) != 1 or text.count(END) != 1:
            raise RuntimeError(
                "Ambiguous Airtube configuration markers. No changes made."
            )
        return re.sub(
            re.escape(BEGIN) + r".*?" + re.escape(END),
            lambda _: block,
            text,
            flags=re.S,
        )
    return text.rstrip() + "\n\n" + block + "\n"


def command(binary, env, cwd, *args):
    return subprocess.run(
        [binary, *args], env=env, cwd=cwd, capture_output=True, text=True, timeout=60
    )


def hosts(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "host" and isinstance(item, list):
                yield from (name for name in item if isinstance(name, str))
            yield from hosts(item)
    elif isinstance(value, list):
        for item in value:
            yield from hosts(item)


def main():
    if os.geteuid() != 0:
        raise RuntimeError(
            "Run with sudo python3 deploy/existing_caddy.py airtube.duckdns.org"
        )
    hostname = sys.argv[1] if len(sys.argv) == 2 else ""
    if (
        not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", hostname)
        or "." not in hostname
    ):
        raise RuntimeError("Supply a domain name without https:// or a port.")
    # Confirm the existing application responds before changing public routing.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        status = opener.open("http://127.0.0.1:18120/", timeout=10).status
    except urllib.error.HTTPError as error:
        status = error.code
    if status != 401:
        raise RuntimeError(
            f"Airtube should request login with HTTP 401 but returned {status}. No Caddy changes made."
        )
    pids = subprocess.check_output(["pgrep", "-x", "caddy"], text=True).split()
    if len(pids) != 1:
        raise RuntimeError("Expected one host Caddy process. No changes made.")
    proc = Path("/proc") / pids[0]
    argv = [
        part.decode() for part in (proc / "cmdline").read_bytes().split(b"\0") if part
    ]
    env = dict(
        entry.decode().split("=", 1)
        for entry in (proc / "environ").read_bytes().split(b"\0")
        if b"=" in entry
    )
    cwd = str((proc / "cwd").resolve())
    binary = str((proc / "exe").resolve())
    if "--resume" in argv or "run" not in argv:
        raise RuntimeError(
            "Caddy is not using a standard file-based run command. No changes made."
        )

    def flag(name, default=None):
        for index, arg in enumerate(argv):
            if arg == name:
                return argv[index + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
        return default

    config = Path(flag("--config", "Caddyfile"))
    config = (
        (Path(cwd) / config).resolve() if not config.is_absolute() else config.resolve()
    )
    adapter = flag(
        "--adapter", "caddyfile" if config.name.lower().startswith("caddyfile") else ""
    )
    if adapter != "caddyfile" or not config.is_file():
        raise RuntimeError(
            "A readable Caddyfile configuration was not detected. No changes made."
        )
    text = config.read_text()
    adapted = command(
        binary, env, cwd, "adapt", "--config", str(config), "--adapter", "caddyfile"
    )
    if adapted.returncode:
        raise RuntimeError(
            "Existing Caddy configuration did not adapt successfully. No changes made."
        )
    if hostname in set(hosts(json.loads(adapted.stdout))) and BEGIN not in text:
        raise RuntimeError(
            "This hostname is already configured. No duplicate was added."
        )
    fd, temporary_name = tempfile.mkstemp(prefix=".airtube-", dir=config.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        temporary.write_text(candidate_config(text, hostname))
        valid = command(
            binary,
            env,
            cwd,
            "validate",
            "--config",
            str(temporary),
            "--adapter",
            "caddyfile",
        )
        if valid.returncode:
            raise RuntimeError(
                "The proposed Caddy configuration failed validation. Existing configuration was not changed."
            )
        backup_directory = Path("/var/backups/airtube")
        backup_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = backup_directory / f"Caddyfile.{time.time_ns()}.backup"
        shutil.copyfile(config, backup)
        backup.chmod(0o600)
        previous = config.stat()
        os.chown(temporary, previous.st_uid, previous.st_gid)
        temporary.chmod(previous.st_mode & 0o777)
        os.replace(temporary, config)
        try:
            loaded = command(
                binary,
                env,
                cwd,
                "reload",
                "--config",
                str(config),
                "--adapter",
                "caddyfile",
            )
            if loaded.returncode:
                raise RuntimeError("Caddy rejected the reload.")
        except Exception:
            config.write_text(text)
            try:
                restored = command(
                    binary,
                    env,
                    cwd,
                    "reload",
                    "--config",
                    str(config),
                    "--adapter",
                    "caddyfile",
                )
                detail = (
                    "Original configuration reloaded."
                    if not restored.returncode
                    else "Check Caddy service status."
                )
            except Exception:
                detail = "Check Caddy service status."
            raise RuntimeError(
                "Reload failed. Original file restored. " + detail
            ) from None
        print(f"Airtube added to existing Caddy. Backup saved at {backup}")
        print(f"Open https://{hostname} and sign in as air with the existing password.")
        print(
            "Allow time for certificate issuance. Oracle ingress must allow TCP 80 and 443."
        )
        print("Termux and the SSH tunnel are no longer needed after HTTPS is working.")
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
