"""
xlx_apt.py - Reads the output of apt for xlx_admin_bot.

Shared by the bot (which shows the plan of a full-upgrade, simulated without
root) and by the root helper (which simulates again right before the real
upgrade and refuses it when the plan is not the one the admin confirmed).

Only the Python standard library is used.
"""

import hashlib
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import List, Tuple

# Same environment for the simulation and the real run, in English
APT_ENV = {
    "LANG": "C", "LC_ALL": "C",
    "DEBIAN_FRONTEND": "noninteractive",
    "APT_LISTCHANGES_FRONTEND": "none",
    "NEEDRESTART_MODE": "l",          # needrestart: list, never ask
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
}
LISTS_DIR = "/var/lib/apt/lists"
REBOOT_FLAG = "/run/reboot-required"
REBOOT_PKGS = "/run/reboot-required.pkgs"

INST_RE = re.compile(r"^Inst (\S+)(?: \[([^\]]+)\])? \((\S+)")
REMV_RE = re.compile(r"^Remv (\S+)(?: \[([^\]]+)\])?")
UPGRADABLE_RE = re.compile(
    r"^(\S+?)/\S+ (\S+) \S+ \[upgradable from: ([^\]]+)\]")


@dataclass(frozen=True)
class Change:
    action: str     # upgrade, install, remove
    package: str
    old: str
    new: str

    def line(self) -> str:
        if self.action == "upgrade":
            return "{} {} \u2192 {}".format(self.package, self.old, self.new)
        if self.action == "install":
            return "{} {} (new)".format(self.package, self.new)
        return "{} {}".format(self.package, self.old)


def run(cmd: List[str], timeout: float = 120) -> Tuple[int, str]:
    env = dict(APT_ENV)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, env=env,
                             timeout=timeout, check=False)
        return res.returncode, res.stdout + res.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)


def parse_simulation(text: str) -> List[Change]:
    changes = []
    for line in text.splitlines():
        m = INST_RE.match(line)
        if m:
            pkg, old, new = m.group(1), m.group(2) or "", m.group(3)
            changes.append(Change("upgrade" if old else "install", pkg,
                                  old, new))
            continue
        m = REMV_RE.match(line)
        if m:
            changes.append(Change("remove", m.group(1), m.group(2) or "",
                                  ""))
    return changes


def simulate() -> Tuple[bool, List[Change], str]:
    """(ok, plan, output) of 'apt-get -s full-upgrade' (no root needed)."""
    code, out = run(["apt-get", "-s", "-o", "Debug::NoLocking=1",
                     "full-upgrade"])
    return code == 0, parse_simulation(out), out


def plan_hash(plan: List[Change]) -> str:
    text = "\n".join(sorted("{} {} {} {}".format(c.action, c.package, c.old,
                                                  c.new) for c in plan))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def upgradable() -> Tuple[bool, List[Change], str]:
    """Packages with a newer version in the downloaded lists."""
    code, out = run(["apt", "list", "--upgradable"])
    plan = []
    for line in out.splitlines():
        m = UPGRADABLE_RE.match(line)
        if m:
            plan.append(Change("upgrade", m.group(1), m.group(3),
                               m.group(2)))
    return code == 0, plan, out


def lists_age() -> float:
    """Seconds since the package lists were last downloaded (-1 = unknown)."""
    try:
        newest = max(os.stat(os.path.join(LISTS_DIR, n)).st_mtime
                     for n in os.listdir(LISTS_DIR)
                     if n.endswith(("Packages", "Packages.lz4",
                                    "Packages.xz", "Release", "InRelease")))
    except (OSError, ValueError):
        return -1
    return time.time() - newest


def reboot_required() -> Tuple[bool, List[str]]:
    if not os.path.exists(REBOOT_FLAG):
        return False, []
    try:
        with open(REBOOT_PKGS, encoding="utf-8") as fh:
            pkgs = sorted({line.strip() for line in fh if line.strip()})
    except OSError:
        pkgs = []
    return True, pkgs


def summary(plan: List[Change]) -> str:
    n = {a: sum(1 for c in plan if c.action == a)
         for a in ("upgrade", "install", "remove")}
    return "{} to upgrade, {} new, {} to remove".format(
        n["upgrade"], n["install"], n["remove"])
