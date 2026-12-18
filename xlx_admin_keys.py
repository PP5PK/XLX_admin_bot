#!/usr/bin/env python3
"""
xlx_admin_keys - Chooses which xlxd.ini keys and which lists of /xlxd can be
changed from Telegram.

Edits the policy file /etc/xlx_admin_bot.keys used by xlx_admin_bot and by
its root helper. It does not change xlxd.ini or the lists themselves: that is
done from the bot's Configuration and Lists menus.

Usage (as root):
  xlx_admin_keys                  interactive: numbered list, type a number
                                  to switch a key between editable and
                                  read-only, then save
  xlx_admin_keys list             table of all keys
  xlx_admin_keys allow KEY...     make keys editable
  xlx_admin_keys deny KEY...      make keys read-only
  xlx_admin_keys reset            back to the built-in list

KEY is SECTION.KEY (YSF.AUTOLINK_MODULE, LISTS.INTERLINK) or just KEY when
it is unique (DSCP_VALUE, WHITELIST). JSON.APIKEY is always read-only;
the [Files] paths are read-only by default.
The bot re-reads the file every time, no restart is needed.

Only the Python standard library is used.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import xlx_ini  # noqa: E402
import xlx_lists  # noqa: E402

# Accessible blue / amber, no red/green; plain text when not a terminal
TTY = sys.stdout.isatty()
BLUE = "\033[34;1m" if TTY else ""
AMBER = "\033[33;1m" if TTY else ""
DIM = "\033[2m" if TTY else ""
RESET = "\033[0m" if TTY else ""

EDIT = "\u270F\ufe0f "
LOCK = "\U0001F512"
FIXED = "\u26D4"


class KeysError(Exception):
    pass


# --------------------------------------------------------------------------
# Policy file
# --------------------------------------------------------------------------

def load(path: str):
    """(editable ids, file exists). An unsafe file is reported, not used."""
    try:
        policy = xlx_ini.read_policy(path)
    except xlx_ini.PolicyError as exc:
        raise KeysError("{} (fix it with: chown root:root {p}; "
                        "chmod 644 {p})".format(exc, p=path))
    if policy is None:
        return xlx_ini.default_editable(), False
    return policy - xlx_ini.HARD_LOCKED, True


def save(path: str, ids: set) -> None:
    if os.geteuid() != 0:
        raise KeysError("run as root to change {}".format(path))
    text = xlx_ini.render_policy(ids)
    folder = os.path.dirname(path) or "."
    tmp = os.path.join(folder, ".{}.{}.tmp".format(os.path.basename(path),
                                                   os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fchown(fh.fileno(), 0, 0)
            os.fchmod(fh.fileno(), 0o644)
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def resolve(name: str) -> xlx_ini.Key:
    name = name.strip().upper()
    if name in xlx_ini.POLICY_BY_ID:
        return xlx_ini.POLICY_BY_ID[name]
    matches = [k for k in xlx_ini.POLICY_KEYS if k.name == name]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise KeysError("{} exists in several sections, use one of: {}"
                        .format(name, ", ".join(k.id for k in matches)))
    raise KeysError("unknown key {} (see: xlx_admin_keys list)".format(name))


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def current_values(ini_path: str):
    try:
        return xlx_ini.IniFile.load(ini_path)
    except OSError:
        return None


def row(n, key: xlx_ini.Key, ids: set, ini, changed: bool) -> str:
    if key.id in xlx_ini.HARD_LOCKED:
        mark, word, color = FIXED, "fixed   ", DIM
    elif key.id in ids:
        mark, word, color = EDIT, "editable", BLUE
    else:
        mark, word, color = LOCK, "locked  ", AMBER
    value = ""
    if key.section == "Lists":
        try:
            lf = xlx_lists.ListFile.load(key.name.lower())
            value = "{} entries".format(len(lf.entries))
        except OSError:
            value = ""
    elif key.section == "System":
        value = key.help.lower()
    elif ini is not None:
        value = xlx_ini.shown(key, ini.value(key) if key.kind ==
                              xlx_ini.APIKEY else ini.effective(key))
    num = "{:>3}".format(n) if n is not None else "   "
    return "{} {}{} {}{} {:<34} {:<8} {}{}".format(
        num, color, mark, word, RESET, key.id,
        "action" if key.section == "System" else
        "live" if key.live else "restart", value,
        "  " + AMBER + "*" + RESET if changed else "")


def print_table(ids: set, ini, original: set, numbered: bool) -> list:
    """Prints the keys; returns the list of keys by number."""
    order = []
    section = None
    for key in xlx_ini.POLICY_KEYS:
        if key.section != section:
            section = key.section
            print("\n[{}]".format(section))
        number = None
        if numbered and key.id not in xlx_ini.HARD_LOCKED:
            order.append(key)
            number = len(order)
        print(row(number, key, ids, ini,
                  (key.id in ids) != (key.id in original)))
    return order


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_list(args) -> None:
    ids, exists = load(args.policy)
    print("Policy: {}{}".format(args.policy, "" if exists else
                                " (not created yet: built-in list)"))
    print_table(ids, current_values(args.ini), ids, numbered=False)


def cmd_set(args, allow: bool) -> None:
    ids, _ = load(args.policy)
    new = set(ids)
    for name in args.keys:
        key = resolve(name)
        if key.id in xlx_ini.HARD_LOCKED:
            raise KeysError("{} is always read-only".format(key.id))
        (new.add if allow else new.discard)(key.id)
    if new == ids:
        print("Nothing to change.")
        return
    save(args.policy, new)
    for k in sorted(new ^ ids):
        print("{} {}".format(k, "is now editable" if k in new
                             else "is now read-only"))


def cmd_reset(args) -> None:
    ids, exists = load(args.policy)
    new = xlx_ini.default_editable()
    if new == ids and exists:
        print("Already the built-in list.")
        return
    save(args.policy, new)
    print("Back to the built-in list ({} editable keys).".format(len(new)))


def cmd_interactive(args) -> None:
    ids, exists = load(args.policy)
    original = set(ids)
    ini = current_values(args.ini)
    while True:
        print("\n{}Keys of {} and lists that can be changed from Telegram{}"
              .format(BLUE, args.ini, RESET))
        if not exists:
            print("(no {} yet: showing the built-in list)".format(args.policy))
        order = print_table(ids, ini, original, numbered=True)
        changes = ids ^ original
        print("\n{} editable  {} locked  {} always locked  "
              "{}*{} not saved yet".format(EDIT, LOCK, FIXED, AMBER, RESET))
        prompt = ("Number to switch, 's' to save ({} change{}), Enter to "
                  "quit: ".format(len(changes), "" if len(changes) == 1
                                  else "s")
                  if changes else "Number to switch, Enter to quit: ")
        try:
            answer = input(prompt).strip().lower()
        except EOFError:
            answer = ""
        if answer == "":
            if changes:
                try:
                    sure = input("Quit without saving {} change(s)? [y/N] "
                                 .format(len(changes))).strip().lower()
                except EOFError:
                    sure = "y"
                if sure != "y":
                    continue
            print("Nothing saved.")
            return
        if answer == "s":
            if not changes:
                continue
            print()
            for k in sorted(changes):
                print("  {} -> {}".format(
                    k, "editable" if k in ids else "read-only"))
            try:
                sure = input("Save these changes? [y/N] ").strip().lower()
            except EOFError:
                sure = ""
            if sure == "y":
                save(args.policy, ids)
                print("Saved to {}. The bot uses it from now on, no "
                      "restart needed.".format(args.policy))
                return
            continue
        if answer.isdigit() and 1 <= int(answer) <= len(order):
            key = order[int(answer) - 1]
            if key.id in ids:
                ids.discard(key.id)
            else:
                ids.add(key.id)
            continue
        print("{}Type a number from the list, 's' or Enter.{}".format(
            AMBER, RESET))


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="xlx_admin_keys",
        description="Choose which xlxd.ini keys can be changed from "
                    "Telegram (xlx_admin_bot).")
    # The defaults are the production paths; the options exist for tests.
    ap.add_argument("--policy", default=xlx_ini.POLICY_PATH,
                    help=argparse.SUPPRESS)
    ap.add_argument("--ini", default=xlx_ini.INI_PATH,
                    help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list", help="table of all keys")
    p_allow = sub.add_parser("allow", help="make keys editable")
    p_allow.add_argument("keys", nargs="+", metavar="KEY")
    p_deny = sub.add_parser("deny", help="make keys read-only")
    p_deny.add_argument("keys", nargs="+", metavar="KEY")
    sub.add_parser("reset", help="back to the built-in list")
    args = ap.parse_args()
    try:
        if args.cmd == "list":
            cmd_list(args)
        elif args.cmd == "allow":
            cmd_set(args, True)
        elif args.cmd == "deny":
            cmd_set(args, False)
        elif args.cmd == "reset":
            cmd_reset(args)
        else:
            cmd_interactive(args)
    except KeysError as exc:
        print("xlx_admin_keys: {}".format(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nNothing saved.")
        return 130
    except BrokenPipeError:  # e.g. "xlx_admin_keys list | head"
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
