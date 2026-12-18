#!/usr/bin/env python3
"""
xlx_admin_apply.py - Root helper that writes xlxd.ini and the list files
(xlxd.whitelist, .blacklist, .interlink, .terminal) for xlx_admin_bot.

Started by systemd (xlx_admin_apply.path -> xlx_admin_apply.service) when the
unprivileged bot drops a request file. It never takes file content from the
bot: the request only names an operation, and this helper recomputes the new
file itself with xlx_ini.py / xlx_lists.py, so the allow-list of editable
keys and lists (/etc/xlx_admin_bot.keys) and the validation are enforced
here, as root.

Operations
  set      SECTION.KEY = value      (editable keys only, validated; the
                                    list is /etc/xlx_admin_bot.keys)
  default  comment SECTION.KEY out  (xlxd falls back to main.h)
  undo     restore the newest backup made by this helper
  list_add / list_edit / list_remove / list_undo
           the same for one entry of a list file (fixed paths in /xlxd)
  list_pair / list_unpair
           the address + modules options of xlxd.terminal, always together

Every write:
  * is refused if xlxd.ini changed since the bot read it (sha256 "base")
  * is preceded by a dated backup in BACKUP_DIR (newest KEEP kept)
  * goes to a temporary file in the same folder, fsync'ed and renamed over
    the original, keeping its owner and mode
  * gets an mtime newer than the previous one, because xlxd only reloads the
    file when its mtime (in whole seconds) changes

The result is written as JSON to RESULT_FILE, in a folder only root can
write, for the bot to read.

Only the Python standard library is used.
"""

import argparse
import json
import os
import re
import stat
import sys
import time
from datetime import datetime

# The helper imports xlx_ini from its own (root-owned) folder; python3 -I in
# the unit keeps the current directory and the environment out of the path.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import xlx_ini  # noqa: E402
import xlx_lists  # noqa: E402
import xlx_apt  # noqa: E402

REQUEST_FILE = "/run/xlx_admin_bot/apply.request"
REBOOT_REQUEST = "/run/xlx_admin_bot/reboot.request"
APT_REQUEST = "/run/xlx_admin_bot/apt.request"
APT_RESULT = "/run/xlx_admin_apt/result.json"
RESULT_FILE = "/run/xlx_admin_apply/result.json"
BACKUP_DIR = "/var/backups/xlx_admin_bot"
KEEP = 20
MAX_REQUEST = 4096

STAMP = r"\d{8}-\d{6}(?:-\d+)?"


def backup_re(base: str):
    return re.compile(r"^{}\.{}$".format(re.escape(base), STAMP))


def extra_re(base: str):
    return re.compile(r"^{}\.{}\.(undo|restored)$".format(re.escape(base),
                                                         STAMP))


class ApplyError(Exception):
    pass


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
# Request / result
# --------------------------------------------------------------------------

def read_request(path: str) -> dict:
    """Reads and deletes the request. The folder belongs to the bot user, so
    links and anything but a small regular file are refused."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ApplyError("no request")
    except OSError as exc:
        _unlink(path)
        raise ApplyError("cannot open the request: {}".format(exc))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REQUEST:
            raise ApplyError("the request is not a small regular file")
        data = os.read(fd, MAX_REQUEST + 1)
    finally:
        os.close(fd)
        _unlink(path)
    try:
        req = json.loads(data.decode("utf-8"))
    except ValueError:
        raise ApplyError("the request is not valid JSON")
    if not isinstance(req, dict):
        raise ApplyError("the request is not a JSON object")
    return req


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def write_result(path: str, result: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    tmp = "{}.{}.tmp".format(path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def atomic_write(path: str, text: str, old_mtime: float) -> None:
    """A file that does not exist yet is created root:root 644."""
    try:
        st = os.stat(path)
        uid, gid, mode = st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)
    except FileNotFoundError:
        uid, gid, mode = 0, 0, 0o644
    folder = os.path.dirname(path)
    tmp = os.path.join(folder, ".{}.{}.tmp".format(os.path.basename(path),
                                                   os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fchown(fh.fileno(), uid, gid)
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        # xlxd compares mtimes in whole seconds
        new_mtime = max(time.time(), int(old_mtime) + 1)
        os.utime(tmp, (new_mtime, new_mtime))
        os.replace(tmp, path)
    except BaseException:
        _unlink(tmp)
        raise
    dfd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def backup_dir_ok(folder: str) -> None:
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
        raise ApplyError("{} must be a folder owned by root".format(folder))


def make_backup(folder: str, data: bytes, suffix: str = "",
                base: str = "xlxd.ini") -> str:
    """Writes a dated copy (mode 640, group of the folder). Returns the name."""
    backup_dir_ok(folder)
    gid = os.stat(folder).st_gid
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = "{}.{}".format(base, stamp)
    n = 0
    while os.path.lexists(os.path.join(folder, name + suffix)):
        n += 1
        name = "{}.{}-{}".format(base, stamp, n)
    name += suffix
    path = os.path.join(folder, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o640)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        os.fchown(fh.fileno(), 0, gid)
        os.fchmod(fh.fileno(), 0o640)
        fh.flush()
        os.fsync(fh.fileno())
    return name


def list_backups(folder: str, base: str = "xlxd.ini"):
    """Undo stack, newest first (only plain dated backups)."""
    regex = backup_re(base)
    try:
        names = [n for n in os.listdir(folder) if regex.match(n)]
    except OSError:
        return []
    return sorted(names, reverse=True)


def prune(folder: str, base: str = "xlxd.ini") -> None:
    for regex in (backup_re(base), extra_re(base)):
        names = sorted((n for n in os.listdir(folder) if regex.match(n)),
                       reverse=True)
        for name in names[KEEP:]:
            _unlink(os.path.join(folder, name))


# --------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------

def apply(req: dict, ini_path: str, backup_folder: str,
          policy_path: str = xlx_ini.POLICY_PATH,
          lists_dir: str = xlx_lists.LISTS_DIR) -> dict:
    op = str(req.get("op", ""))
    if op.startswith("list_"):
        return apply_list(req, lists_dir, backup_folder, policy_path,
                          ini_path)
    base = str(req.get("base", ""))
    with open(ini_path, "rb") as fh:
        data = fh.read()
    old_mtime = os.stat(ini_path).st_mtime
    try:
        policy = xlx_ini.read_policy(policy_path)
    except xlx_ini.PolicyError as exc:
        raise ApplyError(str(exc))
    editable = (xlx_ini.default_editable() if policy is None
                else policy - xlx_ini.HARD_LOCKED)
    if xlx_ini.sha256(data) != base:
        raise ApplyError("xlxd.ini changed on the server after the preview; "
                         "nothing was written, open the key again")
    before = xlx_ini.IniFile(data.decode("utf-8", errors="replace"))
    if before.text.encode("utf-8") != data:
        raise ApplyError("xlxd.ini is not valid UTF-8; edit it by hand")

    if op in ("set", "default"):
        try:
            key, text, _old, _new = xlx_ini.plan_change(
                before, str(req.get("section", "")), str(req.get("key", "")),
                op, str(req.get("value", "")), editable)
        except xlx_ini.ChangeError as exc:
            raise ApplyError(str(exc))
        backup = make_backup(backup_folder, data)
        restored = None
    elif op == "undo":
        stack = list_backups(backup_folder)
        wanted = str(req.get("backup", ""))
        if not stack or wanted != stack[0]:
            raise ApplyError("the newest backup changed; open Undo again")
        with open(os.path.join(backup_folder, wanted), "rb") as fh:
            text = fh.read().decode("utf-8", errors="replace")
        after = xlx_ini.IniFile(text)
        changed = xlx_ini.diff_values(before, after)
        if not changed:
            raise ApplyError("the backup has the same values as xlxd.ini")
        locked = [k.name for k, _o, _n in changed if k.id not in editable]
        if locked:
            raise ApplyError("xlxd.ini was edited outside the bot since that "
                             "backup ({}); restore it by hand".format(
                                 ", ".join(locked)))
        if after.value(xlx_ini.KEY_BY_ID["REFLECTOR.CALLSIGN"]) is None:
            raise ApplyError("the backup has no valid CALLSIGN")
        backup = make_backup(backup_folder, data, suffix=".undo")
        restored = wanted
    else:
        raise ApplyError("unknown operation {!r}".format(op))

    after = xlx_ini.IniFile(text)
    changes = xlx_ini.diff_values(before, after)
    atomic_write(ini_path, text, old_mtime)
    if restored:
        os.replace(os.path.join(backup_folder, restored),
                   os.path.join(backup_folder, restored + ".restored"))
    prune(backup_folder)
    return {
        "ok": True,
        "op": op,
        "backup": backup,
        "restored": restored,
        "changes": [[k.id, o, n] for k, o, n in changes],
        "restart": any(not k.live for k, _o, _n in changes),
        "sha256": xlx_ini.sha256(text.encode("utf-8")),
    }


def apply_list(req: dict, lists_dir: str, backup_folder: str,
               policy_path: str, ini_path: str = xlx_ini.INI_PATH) -> dict:
    op = str(req.get("op", ""))[5:]
    name = str(req.get("list", ""))
    if name not in xlx_lists.LISTS:
        raise ApplyError("unknown list {!r}".format(name))
    ldef = xlx_lists.LISTS[name]
    try:
        policy = xlx_ini.read_policy(policy_path)
    except xlx_ini.PolicyError as exc:
        raise ApplyError(str(exc))
    editable = (xlx_ini.default_editable() if policy is None
                else policy - xlx_ini.HARD_LOCKED)
    if ldef.policy_id not in editable:
        raise ApplyError("the {} is read-only from Telegram".format(
            ldef.title.lower()))
    # the path comes from xlxd.ini, limited to files directly in /xlxd
    try:
        path = xlx_lists.path_of(name, lists_dir, ini_path)
    except xlx_lists.ListError as exc:
        raise ApplyError(str(exc))
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise ApplyError("{} is not a regular file (link?); edit it by "
                             "hand".format(path))
        with open(path, "rb") as fh:
            data = fh.read()
        old_mtime = st.st_mtime
    except FileNotFoundError:
        data, old_mtime = b"", 0.0     # created by this change
    if xlx_ini.sha256(data) != str(req.get("base", "")):
        raise ApplyError("{} changed on the server after the preview "
                         "(or xlxd.ini now names another file); "
                         "nothing was written, open the list again".format(
                             ldef.filename))
    before = xlx_lists.ListFile(name, data.decode("utf-8", errors="replace"))
    if before.text.encode("utf-8") != data:
        raise ApplyError("{} is not valid UTF-8; edit it by hand".format(
            ldef.filename))
    restored = None
    if op in ("add", "edit", "remove", "pair", "unpair"):
        try:
            index = int(req.get("index", -1))
        except (TypeError, ValueError):
            raise ApplyError("bad entry number")
        expected = req.get("expected")
        try:
            text, _r, _a = xlx_lists.plan(
                before, op, str(req.get("value", "")), index,
                None if expected is None else str(expected),
                str(req.get("option", "")))
        except xlx_lists.ListError as exc:
            raise ApplyError(str(exc))
        backup = make_backup(backup_folder, data, base=ldef.filename)
    elif op == "undo":
        stack = list_backups(backup_folder, ldef.filename)
        wanted = str(req.get("backup", ""))
        if not stack or wanted != stack[0]:
            raise ApplyError("the newest backup changed; open Undo again")
        with open(os.path.join(backup_folder, wanted), "rb") as fh:
            text = fh.read().decode("utf-8", errors="replace")
        if text == before.text:
            raise ApplyError("the backup is the same as the list")
        if not text.endswith("\n"):
            text += "\n"
        backup = make_backup(backup_folder, data, suffix=".undo",
                             base=ldef.filename)
        restored = wanted
    else:
        raise ApplyError("unknown operation {!r}".format(op))

    removed, added = xlx_lists.diff_entries(
        before, xlx_lists.ListFile(name, text))
    atomic_write(path, text, old_mtime)
    if restored:
        os.replace(os.path.join(backup_folder, restored),
                   os.path.join(backup_folder, restored + ".restored"))
    prune(backup_folder, ldef.filename)
    return {
        "ok": True,
        "op": "list_" + op,
        "list": name,
        "backup": backup,
        "restored": restored,
        "removed": removed,
        "added": added,
        "changes": [],
        "restart": False,
        "sha256": xlx_ini.sha256(text.encode("utf-8")),
    }


def reboot_check(request: str, policy_path: str) -> int:
    """Removes the reboot request (so the path unit cannot loop) and says
    whether /etc/xlx_admin_bot.keys allows SYSTEM.REBOOT: exit 0 = reboot,
    exit 1 = skip (systemd ExecCondition)."""
    _unlink(request)
    try:
        policy = xlx_ini.read_policy(policy_path)
    except xlx_ini.PolicyError as exc:
        log("reboot refused: {}".format(exc))
        return 1
    editable = (xlx_ini.default_editable() if policy is None
                else policy - xlx_ini.HARD_LOCKED)
    if "SYSTEM.REBOOT" not in editable:
        log("reboot refused: SYSTEM.REBOOT is locked in {}".format(
            policy_path))
        return 1
    log("reboot requested by xlx_admin_bot")
    return 0


def apt_run(cmd) -> tuple:
    """Runs apt, copying its output to the journal; (exit code, last lines,
    whole output)."""
    import collections
    import subprocess
    env = dict(xlx_apt.APT_ENV)
    tail = collections.deque(maxlen=40)
    out = []
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, env=env)
    except OSError as exc:
        return 127, [str(exc)], str(exc)
    for line in proc.stdout:
        line = line.rstrip("\n")
        print(line, flush=True)
        tail.append(line)
        out.append(line)
    return proc.wait(), list(tail), "\n".join(out)


def apt_main(request: str, result_path: str, policy_path: str) -> int:
    """apt-get update / full-upgrade asked by the bot. The plan of the
    upgrade must be the one the admin confirmed (sha256 of the simulation)."""
    req = {}
    try:
        req = read_request(request)
        op = str(req.get("op", ""))
        key = {"update": "SYSTEM.APT_UPDATE",
               "upgrade": "SYSTEM.APT_UPGRADE"}.get(op)
        if key is None:
            raise ApplyError("unknown apt operation {!r}".format(op))
        try:
            policy = xlx_ini.read_policy(policy_path)
        except xlx_ini.PolicyError as exc:
            raise ApplyError(str(exc))
        editable = (xlx_ini.default_editable() if policy is None
                    else policy - xlx_ini.HARD_LOCKED)
        if key not in editable:
            raise ApplyError("{} is locked in {}".format(key, policy_path))
        lock = ["-o", "DPkg::Lock::Timeout=120"]
        if op == "update":
            log("apt-get update requested by user {}".format(req.get("user")))
            code, tail, out = apt_run(["apt-get"] + lock + ["update"])
            result = {"ok": code == 0, "op": op, "code": code, "tail": tail}
        else:
            ok, plan, out = xlx_apt.simulate()
            if not ok:
                raise ApplyError("the simulation failed: " +
                                 " ".join(out.splitlines()[-2:]))
            if xlx_apt.plan_hash(plan) != str(req.get("plan", "")):
                raise ApplyError("the list of packages changed after the "
                                 "preview; nothing was installed, review "
                                 "it again")
            log("apt-get full-upgrade requested by user {}: {}".format(
                req.get("user"), xlx_apt.summary(plan)))
            code, tail, out = apt_run(
                ["apt-get"] + lock + [
                    "-y", "-o", "Dpkg::Options::=--force-confdef",
                    "-o", "Dpkg::Options::=--force-confold",
                    "full-upgrade"])
            reboot, pkgs = xlx_apt.reboot_required()
            result = {"ok": code == 0, "op": op, "code": code, "tail": tail,
                      "summary": xlx_apt.summary(plan),
                      "reboot": reboot, "reboot_pkgs": pkgs}
        if code != 0 and "Could not get lock" in out:
            result["error"] = ("apt is busy (another apt or "
                               "unattended-upgrades is running); try later")
        elif code != 0:
            result["error"] = "apt-get exited with code {}".format(code)
    except ApplyError as exc:
        if str(exc) == "no request":
            return 0
        result = {"ok": False, "error": str(exc)}
        log("refused: {}".format(exc))
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": "helper error: {}".format(
            type(exc).__name__)}
        log("error: {!r}".format(exc))
    result["id"] = str(req.get("id", ""))[:64]
    write_result(result_path, result)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    # The defaults are the production paths; the options exist for tests.
    ap.add_argument("--request", default=REQUEST_FILE)
    ap.add_argument("--result", default=RESULT_FILE)
    ap.add_argument("--ini", default=xlx_ini.INI_PATH)
    ap.add_argument("--backups", default=BACKUP_DIR)
    ap.add_argument("--policy", default=xlx_ini.POLICY_PATH)
    ap.add_argument("--lists", default=xlx_lists.LISTS_DIR)
    ap.add_argument("--reboot-check", action="store_true",
                    help="ExecCondition of xlx_admin_reboot.service")
    ap.add_argument("--reboot-request", default=REBOOT_REQUEST)
    ap.add_argument("--apt", action="store_true",
                    help="run by xlx_admin_apt.service")
    ap.add_argument("--apt-request", default=APT_REQUEST)
    ap.add_argument("--apt-result", default=APT_RESULT)
    args = ap.parse_args()
    if args.reboot_check:
        return reboot_check(args.reboot_request, args.policy)
    if args.apt:
        return apt_main(args.apt_request, args.apt_result, args.policy)

    req = {}
    try:
        req = read_request(args.request)
        result = apply(req, args.ini, args.backups, args.policy, args.lists)
        if result["op"].startswith("list_"):
            detail = "{}: -{} +{}".format(result["list"], result["removed"],
                                          result["added"])
        else:
            detail = "; ".join("{} {} -> {}".format(*c)
                               for c in result["changes"])
        log("applied {} for user {}: {}".format(result["op"], req.get("user"),
                                                detail))
    except ApplyError as exc:
        if str(exc) == "no request":
            return 0
        result = {"ok": False, "error": str(exc)}
        log("refused: {}".format(exc))
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": "helper error: {}".format(
            type(exc).__name__)}
        log("error: {!r}".format(exc))
    result["id"] = str(req.get("id", ""))[:64]
    write_result(args.result, result)
    # Always 0: a refused change is reported to the bot, it is not a unit
    # failure (a failed unit would clutter systemctl --failed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
