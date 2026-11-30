#!/usr/bin/python3 -I
"""Run the MNG1 commands approved for the current joint-release phase."""

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

PHASES = {"hold", "snapshot", "activate", "accept", "open", "rollback", "check-rollback"}
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}


def read_private(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("host_input_not_private")
    return path.read_bytes()


def run(phase, plan_path):
    if phase not in PHASES or plan_path != Path.cwd() / "plan.json":
        raise ValueError("invalid_host_invocation")
    plan = json.loads(read_private(plan_path))
    commands = read_private(plan_path.with_name("host-commands.json"))
    if hashlib.sha256(commands).hexdigest() != plan["host_commands_sha256"]:
        raise ValueError("host_commands_changed")
    phases = json.loads(commands)
    if set(phases) != PHASES:
        raise ValueError("host_phases_invalid")
    for steps in phases.values():
        if not isinstance(steps, list) or not steps or any(not valid_argv(step) for step in steps):
            raise ValueError("host_command_invalid")

    for argv in phases[phase]:
        subprocess.run(argv, check=True, env=ENV, stdin=subprocess.DEVNULL)


def valid_argv(argv):
    return (
        isinstance(argv, list)
        and bool(argv)
        and all(isinstance(value, str) and "\0" not in value for value in argv)
        and Path(argv[0]).is_absolute()
    )


def main():
    try:
        if len(sys.argv) != 3:
            raise ValueError("invalid_host_invocation")
        run(sys.argv[1], Path(sys.argv[2]))
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
