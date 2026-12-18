#!/usr/bin/env python3
"""
xlx_admin_check - Checks that xlx_admin_bot is installed as the README says
and up to date: clone and version, unit files, services, configuration,
permissions and the running bot. Nothing is changed; for each problem the
command that fixes it is printed.

Usage (as root):  xlx_admin_check            (also: python3 xlx_admin_check.py)
                  xlx_admin_check --no-fetch (do not ask GitHub for news)

Exit code 0 = all OK, 1 = warnings only, 2 = at least one failure.
Only the Python standard library is used.
"""

import argparse
import filecmp
import grp
import os
import pwd
import re
import stat
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import xlx_lists  # noqa: E402

CLONE = "/opt/xlx_admin_bot"
ENV_FILE = "/etc/xlx_admin_bot.env"
UNIT_DIR = "/etc/systemd/system"
BOT_USER = "xlxadmin"
INI = "/xlxd/xlxd.ini"
BACKUPS = "/var/backups/xlx_admin_bot"
AUDIT_LOG = "/var/log/xlx_admin_bot.log"
POLICY = "/etc/xlx_admin_bot.keys"
LOGROTATE = "/etc/logrotate.d/xlx_admin_bot"
COMMANDS = {"/usr/local/sbin/xlx_admin_keys": "xlx_admin_keys.py",
            "/usr/local/sbin/xlx_admin_check": "xlx_admin_check.py"}
# repo file -> installed unit; path units and the bot must be enabled
UNITS = [
    ("xlx_admin_bot.service", "xlx_admin_bot.service", True),
    ("systemd/xlx_admin_restart.path", "xlx_admin_restart.path", True),
    ("systemd/xlx_admin_restart.service", "xlx_admin_restart.service", False),
    ("systemd/xlx_admin_apply.path", "xlx_admin_apply.path", True),
    ("systemd/xlx_admin_apply.service", "xlx_admin_apply.service", False),
    ("systemd/xlx_admin_reboot.path", "xlx_admin_reboot.path", True),
    ("systemd/xlx_admin_reboot.service", "xlx_admin_reboot.service", False),
    ("systemd/xlx_admin_apt.path", "xlx_admin_apt.path", True),
    ("systemd/xlx_admin_apt.service", "xlx_admin_apt.service", False),
]

TTY = sys.stdout.isatty()
BLUE = "\033[34;1m" if TTY else ""
AMBER = "\033[33;1m" if TTY else ""
BOLD = "\033[1m" if TTY else ""
RESET = "\033[0m" if TTY else ""


class Report:
    def __init__(self):
        self.warn = 0
        self.fail = 0
        self.fixes = []

    def section(self, title):
        print("\n{}{}{}".format(BOLD, title, RESET))

    def ok(self, text):
        print("  {}OK  {} {}".format(BLUE, RESET, text))

    def bad(self, text, fix=None, level="FAIL"):
        if level == "FAIL":
            self.fail += 1
        else:
            self.warn += 1
        print("  {}{:<4}{} {}".format(AMBER, level, RESET, text))
        if fix:
            print("       fix: {}".format(fix))
            self.fixes.append(fix)

    def warning(self, text, fix=None):
        self.bad(text, fix, "WARN")

    def info(self, text):
        print("       {}".format(text))


def sh(cmd, timeout=30):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=timeout, check=False)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def owner(st):
    try:
        user = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        user = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    return user, group


def check_mode(r, path, user, group, mode, fix_hint=""):
    """path must exist with user:group and exactly mode."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        r.bad("{} is missing".format(path), fix_hint or None)
        return False
    u, g = owner(st)
    m = stat.S_IMODE(st.st_mode)
    if (u, g, m) != (user, group, mode):
        r.bad("{} is {}:{} {:o}, expected {}:{} {:o}".format(
            path, u, g, m, user, group, mode),
            "chown {}:{} {p} && chmod {:o} {p}".format(
                user, group, mode, p=path))
        return False
    r.ok("{} {}:{} {:o}".format(path, user, group, mode))
    return True


def unit_prop(unit, prop):
    _c, out, _e = sh(["systemctl", "show", unit, "-p", prop, "--value"])
    return out


# --------------------------------------------------------------------------

def check_clone(r, fetch):
    r.section("Clone and version")
    if not os.path.isdir(os.path.join(CLONE, ".git")):
        r.bad("{} is not a git clone".format(CLONE),
              "cd /opt && git clone https://github.com/PP5PK/XLX_admin_bot"
              ".git xlx_admin_bot")
        return None
    version = "?"
    try:
        with open(os.path.join(CLONE, "xlx_admin_bot.py"),
                  encoding="utf-8") as fh:
            m = re.search(r'^VERSION = "([^"]+)"', fh.read(), re.M)
            version = m.group(1) if m else "?"
    except OSError:
        pass
    _c, head, _e = sh(["git", "-C", CLONE, "log", "-1",
                       "--format=%h %ad %s", "--date=short"])
    r.ok("version {} (commit {})".format(version, head))
    _c, dirty, _e = sh(["git", "-C", CLONE, "status", "--porcelain"])
    if dirty:
        r.warning("files changed or added inside the clone:",
                  "cd {} && git status".format(CLONE))
        for line in dirty.splitlines()[:10]:
            r.info(line)
    else:
        r.ok("no local changes in the clone")
    if fetch:
        code, _o, err = sh(["git", "-C", CLONE, "fetch", "-q", "origin"],
                           timeout=60)
        if code != 0:
            r.warning("cannot reach GitHub to look for updates: " +
                      (err.splitlines() or ["?"])[-1])
        else:
            _c, behind, _e = sh(["git", "-C", CLONE, "rev-list", "--count",
                                 "HEAD..@{upstream}"])
            if behind and behind != "0":
                r.bad("{} new commit(s) on GitHub not installed".format(
                    behind), "cd {} && git pull && systemctl restart "
                    "xlx_admin_bot".format(CLONE))
            else:
                r.ok("same as GitHub (origin)")
    # the root units run code from the clone: nobody else may write it
    st = os.stat(CLONE)
    u, _g = owner(st)
    if u != "root" or st.st_mode & 0o022:
        r.bad("{} must belong to root and not be writable by others".format(
            CLONE), "chown -R root:root {c} && chmod -R go-w {c}".format(
                c=CLONE))
    else:
        _c, writable, _e = sh(["find", CLONE, "-path", CLONE + "/.git",
                               "-prune", "-o", "(", "-perm", "-g+w", "-o",
                               "-perm", "-o+w", "-o", "!", "-user", "root",
                               ")", "-print"])
        if writable:
            r.bad("files in the clone writable by non-root users:",
                  "chown -R root:root {c} && chmod -R go-w {c}".format(
                      c=CLONE))
            for line in writable.splitlines()[:5]:
                r.info(line)
        else:
            r.ok("clone owned by root, not writable by others")
    # real configuration (token) must never sit in the clone: .gitignore
    # hides such files from git status
    secrets_found = []
    for root, dirs, files in os.walk(CLONE):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            if (name == ".env" or name.endswith(".env") or ".env." in name) \
                    and not name.endswith(".env.example"):
                secrets_found.append(os.path.join(root, name))
    if secrets_found:
        for path in secrets_found:
            r.bad("configuration file inside the clone (may hold the "
                  "token): {}".format(path),
                  "compare it with {} and delete it: rm {}".format(
                      ENV_FILE, path))
    else:
        r.ok("no .env file with secrets inside the clone")
    return version


def check_units(r):
    r.section("systemd units")
    reload_needed = False
    for repo, name, must_enable in UNITS:
        src = os.path.join(CLONE, repo)
        dst = os.path.join(UNIT_DIR, name)
        if not os.path.exists(dst):
            r.bad("{} is not installed".format(name),
                  "cp {} {}/ && systemctl daemon-reload{}".format(
                      src, UNIT_DIR, " && systemctl enable --now " + name
                      if must_enable else ""))
            continue
        if os.path.exists(src) and not filecmp.cmp(src, dst, shallow=False):
            r.bad("{} differs from the clone (old copy)".format(name),
                  "cp {} {}/ && systemctl daemon-reload".format(src,
                                                                  UNIT_DIR))
            continue
        if unit_prop(name, "NeedDaemonReload") == "yes":
            reload_needed = True
        if must_enable:
            enabled = unit_prop(name, "UnitFileState")
            active = unit_prop(name, "ActiveState")
            if enabled != "enabled" or active != "active":
                r.bad("{} is {} / {}".format(name, enabled, active),
                      "systemctl enable --now " + name)
                continue
            r.ok("{} installed, enabled, active".format(name))
        else:
            result = unit_prop(name, "Result")
            if result not in ("success", ""):
                r.warning("{}: last run ended with {}".format(name, result),
                          "journalctl -u {} -n 20".format(name))
            else:
                r.ok("{} installed (started by its .path)".format(name))
    if reload_needed:
        r.bad("systemd has not re-read changed unit files",
              "systemctl daemon-reload")


def check_running(r, version):
    r.section("Running bot")
    if unit_prop("xlx_admin_bot.service", "ActiveState") != "active":
        r.bad("xlx_admin_bot is not running", "systemctl restart "
              "xlx_admin_bot && journalctl -u xlx_admin_bot -n 30")
        return
    since = unit_prop("xlx_admin_bot.service", "ActiveEnterTimestamp")
    _c, out, _e = sh(["journalctl", "-u", "xlx_admin_bot", "-b", "-o", "cat",
                      "-q", "--no-pager", "-g", "xlx_admin_bot .* starting"])
    running = ""
    for line in out.splitlines():
        m = re.search(r"xlx_admin_bot (\S+) starting", line)
        if m:
            running = m.group(1)
    if running and version and running != version:
        r.bad("the bot running is {} but the clone has {}".format(
            running, version), "systemctl restart xlx_admin_bot")
    else:
        r.ok("running {} since {}".format(running or "?", since))
    user = unit_prop("xlx_admin_bot.service", "User")
    if user != BOT_USER:
        r.bad("the bot runs as {!r}, expected {}".format(user, BOT_USER),
              "copy xlx_admin_bot.service again (see systemd units)")


def check_config(r):
    r.section("Configuration")
    try:
        u = pwd.getpwnam(BOT_USER)
        r.ok("user {} exists (uid {})".format(BOT_USER, u.pw_uid))
    except KeyError:
        r.bad("user {} is missing".format(BOT_USER),
              "useradd --system --no-create-home --home-dir /nonexistent "
              "--shell /usr/sbin/nologin " + BOT_USER)
    if check_mode(r, ENV_FILE, "root", "root", 0o600,
                  "install -m 600 {}/xlx_admin_bot.env.example {}".format(
                      CLONE, ENV_FILE)):
        values = {}
        try:
            with open(ENV_FILE, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        values[k.strip()] = v.strip()
        except OSError:
            pass
        for key in ("TG_TOKEN", "TG_ADMIN_IDS"):
            if values.get(key):
                r.ok("{} is set{}".format(key, "" if key == "TG_TOKEN" else
                                          " ({})".format(values[key])))
            else:
                r.bad("{} is empty in {}".format(key, ENV_FILE))
        try:
            with open(os.path.join(CLONE, "xlx_admin_bot.env.example"),
                      encoding="utf-8") as fh:
                example = fh.read()
            # NAME -> default, from "NAME=x" or "#NAME=x" in the example
            defaults = {}
            for m in re.finditer(r"^#?([A-Z][A-Z0-9_]+)=(.*)$", example,
                                 re.M):
                defaults.setdefault(m.group(1), m.group(2).strip())
            unknown = sorted(k for k in values if k not in defaults)
            if unknown:
                r.warning("settings not known by this version: " +
                          ", ".join(unknown), "check the spelling in " +
                          ENV_FILE)
            set_here = [k for k in defaults if k in values]
            missing = [k for k in defaults if k not in values]
            r.ok("{} setting(s) set in {}, {} using the default".format(
                len(set_here), ENV_FILE, len(missing)))
            if missing:
                r.info("not in {} (default in use, from "
                       "xlx_admin_bot.env.example):".format(ENV_FILE))
                for k in missing:
                    r.info("  {} = {}".format(
                        k, defaults[k] if defaults[k] else "(empty)"))
            changed = [k for k in set_here if values[k] != defaults[k] and
                       k not in ("TG_TOKEN", "TG_ADMIN_IDS")]
            if changed:
                r.info("set to a value other than the default:")
                for k in changed:
                    r.info("  {} = {}  (default {})".format(
                        k, values[k], defaults[k] or "empty"))
        except OSError:
            pass
    check_mode(r, AUDIT_LOG, BOT_USER, BOT_USER, 0o640,
               "install -m 640 -o {u} -g {u} /dev/null {p}".format(
                   u=BOT_USER, p=AUDIT_LOG))
    if os.path.exists(LOGROTATE) and filecmp.cmp(
            os.path.join(CLONE, "systemd/xlx_admin_bot.logrotate"), LOGROTATE,
            shallow=False):
        r.ok("{} installed".format(LOGROTATE))
    else:
        r.bad("{} missing or old".format(LOGROTATE),
              "cp {}/systemd/xlx_admin_bot.logrotate {}".format(CLONE,
                                                               LOGROTATE))
    for path, script in COMMANDS.items():
        target = os.path.join(CLONE, script)
        if os.path.islink(path) and os.path.realpath(path) == target:
            r.ok("{} -> {}".format(path, target))
        else:
            r.bad("{} is not a link to {}".format(path, target),
                  "ln -sf {} {}".format(target, path))
    if os.path.exists(POLICY):
        check_mode(r, POLICY, "root", "root", 0o644,
                   "chown root:root {p} && chmod 644 {p}".format(p=POLICY))
        try:
            with open(POLICY, encoding="utf-8") as fh:
                text = fh.read()
            if "# policy-format: 2" not in text:
                r.warning("{} is in the 0.4 format (still read correctly); "
                          "saving with xlx_admin_keys updates it".format(
                              POLICY))
        except OSError:
            pass
    else:
        r.ok("{} not created: the built-in list applies".format(POLICY))


def check_xlxd_files(r):
    r.section("xlxd files")
    check_mode(r, INI, "root", BOT_USER, 0o640,
               "chgrp {u} {p} && chmod 640 {p}".format(u=BOT_USER, p=INI))
    for name in xlx_lists.ORDER:
        try:
            path = xlx_lists.path_of(name)
        except xlx_lists.ListError as exc:
            r.bad(str(exc), "set {}_PATH back to /xlxd/xlxd.{} in {}".format(
                name.upper(), name, INI))
            continue
        try:
            st = os.stat(path)
            if not st.st_mode & 0o004 and not (
                    owner(st)[1] == BOT_USER and st.st_mode & 0o040):
                r.bad("{} is not readable by {}".format(path, BOT_USER),
                      "chmod 644 " + path)
                continue
            with open(path, "rb") as fh:
                data = fh.read()
            if data and not data.endswith(b"\n"):
                r.warning("{} does not end with a newline: xlxd ignores its "
                          "last line".format(path),
                          "echo >> " + path)
            else:
                r.ok("{} readable".format(path))
        except FileNotFoundError:
            r.warning("{} does not exist".format(path))
    check_mode(r, BACKUPS, "root", BOT_USER, 0o750,
               "install -d -m 750 -o root -g {} {}".format(BOT_USER, BACKUPS))


def main() -> int:
    ap = argparse.ArgumentParser(prog="xlx_admin_check",
                                 description="Check the xlx_admin_bot "
                                             "installation (nothing is "
                                             "changed).")
    ap.add_argument("--no-fetch", action="store_true",
                    help="do not ask GitHub for new commits")
    args = ap.parse_args()
    if os.geteuid() != 0:
        print("xlx_admin_check: run it as root (it reads root-only files)",
              file=sys.stderr)
        return 2
    r = Report()
    print("{}xlx_admin_bot installation check{}".format(BLUE, RESET))
    version = check_clone(r, not args.no_fetch)
    check_units(r)
    check_running(r, version)
    check_config(r)
    check_xlxd_files(r)
    print()
    if r.fail or r.warn:
        print("{}{} problem(s), {} warning(s).{} The fix lines above work in "
              "fish and bash.".format(AMBER, r.fail, r.warn, RESET))
    else:
        print("{}Everything is in place.{}".format(BLUE, RESET))
    return 2 if r.fail else 1 if r.warn else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.exit(0)
