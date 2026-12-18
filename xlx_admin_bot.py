#!/usr/bin/env python3
"""
xlx_admin_bot.py - Telegram admin bot for an XLXd 2.7.2+ reflector.

Commands (private chat only, authorised Telegram ids only):
  /menu          button menu (inline keyboard) with submenus per category
  /status        state of xlxd.service, version, stations and links
  /logs [n]      last n lines of the xlxd journal (default 20, max 50)
  /restart       restart xlxd.service after a "Confirm" button
  /config        xlxd.ini by section; editable keys can be changed
  /lists         whitelist, blacklist, interlink, terminal: add, edit,
                 remove, undo
  /server        server status, apt update / full-upgrade, reboot
  /activity      last changes made with the bot (audit log)
  /cancel        stop typing a value

The menu is one message that is edited in place as the admin moves through
it, like @BotFather's menus. Menus are declared in MENUS; a new category is
a new entry there plus, for a new action, a branch in AdminBot.run_action().

The bot runs as an unprivileged user. It never calls systemctl restart
itself: it drops a request file that a root-owned systemd path unit
(systemd/xlx_admin_restart.path) watches. That unit can only restart
xlxd.service, the command is fixed in systemd/xlx_admin_restart.service.
xlxd.ini is written the same way: the bot asks for an operation (set,
default, undo) and the root helper xlx_admin_apply.py recomputes, validates,
backs up and writes the file (see xlx_ini.py for the key table).

Every action is written to an audit log (who, what, when) and, optionally,
posted to a Telegram chat or forum topic.

Configuration is read from environment variables, see Config.from_env().
Only the Python standard library is used.

Run `xlx_admin_bot.py --dry-run` to use the console instead of Telegram:
commands are typed on stdin as the first admin id, buttons are pressed by
typing their number, and the restart is only simulated (no request file is
written).
"""

import argparse
import difflib
import html
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import xlx_ini  # noqa: E402
import xlx_lists  # noqa: E402
import xlx_apt  # noqa: E402

VERSION = "0.7.4"

log = logging.getLogger("xlx_admin_bot")

TG_MAX_CHARS = 3900
# Updates older than this when the bot starts are dropped, so a /restart
# typed while the bot was down is never executed later by surprise.
STALE_UPDATE_SECONDS = 60
# A systemd unit name, used to reject odd values in XLX_SERVICE
UNIT_RE = re.compile(r"[A-Za-z0-9@_.\-]+\.service")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def esc(value) -> str:
    return html.escape(str(value), quote=False)


def plain(text: str) -> str:
    """HTML message as plain text (console output)."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def plural(n: int, singular: str, plural_form: str) -> str:
    return "{} {}".format(n, singular if n == 1 else plural_form)


def human_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return "{}d {}h {}m".format(days, hours, minutes)
    if hours:
        return "{}h {}m".format(hours, minutes)
    if minutes:
        return "{}m {}s".format(minutes, secs)
    return "{}s".format(secs)


def run(cmd: List[str], timeout: float = 15) -> subprocess.CompletedProcess:
    """Runs a command without a shell. Never raises for a missing binary."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

@dataclass
class Config:
    token: str
    admins: List[int]
    service: str
    xml_path: str
    state_file: str
    request_file: str
    audit_log: str
    audit_chat: str
    audit_thread: Optional[int]
    audit_reads: bool
    confirm_timeout: float
    restart_wait: float
    logs_default: int
    logs_max: int
    ini_path: str
    policy_path: str
    lists_dir: str
    reboot_request: str
    reboot_state: str
    menu_idle: float
    read_idle: float
    apt_request: str
    apt_result: str
    apt_state: str
    apply_request: str
    apply_result: str
    backup_dir: str
    apply_wait: float
    reload_watch: float
    input_timeout: float
    dry_run: bool

    @staticmethod
    def from_env(dry_run: bool) -> "Config":
        def get(name, default=""):
            return os.environ.get(name, default).strip()

        def flag(name, default):
            value = os.environ.get(name)
            if value is None:
                return default
            return value.strip().lower() in ("1", "true", "yes", "on")

        admins = []
        for item in re.split(r"[\s,;]+", get("TG_ADMIN_IDS")):
            if not item:
                continue
            if not re.fullmatch(r"\d+", item):
                sys.exit("TG_ADMIN_IDS must hold numeric user ids only: "
                         "{!r}".format(item))
            admins.append(int(item))

        thread = get("TG_AUDIT_THREAD_ID")
        cfg = Config(
            token=get("TG_TOKEN"),
            admins=admins,
            service=get("XLX_SERVICE", "xlxd.service"),
            xml_path=get("XLX_XML_PATH", "/var/log/xlxd.xml"),
            state_file=get("ADMIN_STATE_FILE",
                           "/var/lib/xlx_admin_bot/state.json"),
            request_file=get("ADMIN_RESTART_REQUEST",
                             "/run/xlx_admin_bot/restart.request"),
            audit_log=get("ADMIN_AUDIT_LOG", "/var/log/xlx_admin_bot.log"),
            audit_chat=get("TG_AUDIT_CHAT_ID"),
            audit_thread=int(thread) if thread else None,
            audit_reads=flag("ADMIN_AUDIT_READS_TO_TG", False),
            confirm_timeout=float(get("ADMIN_CONFIRM_SECONDS", "60")),
            restart_wait=float(get("ADMIN_RESTART_WAIT_SECONDS", "45")),
            logs_default=int(get("ADMIN_LOGS_DEFAULT", "20")),
            logs_max=int(get("ADMIN_LOGS_MAX", "50")),
            # Read-only here; the root helper always writes /xlxd/xlxd.ini
            ini_path=get("XLX_INI_PATH", xlx_ini.INI_PATH),
            # Read-only here too; the helper always reads the default path
            policy_path=get("XLX_POLICY_PATH", xlx_ini.POLICY_PATH),
            lists_dir=get("XLX_LISTS_DIR", xlx_lists.LISTS_DIR),
            # Must match systemd/xlx_admin_reboot.path
            reboot_request=get("ADMIN_REBOOT_REQUEST",
                               "/run/xlx_admin_bot/reboot.request"),
            reboot_state=get("ADMIN_REBOOT_STATE",
                             "/var/lib/xlx_admin_bot/reboot.json"),
            # Idle time before a screen goes back to the main menu (0 = off)
            # Must match systemd/xlx_admin_apt.path and xlx_admin_apply.py
            apt_request=get("ADMIN_APT_REQUEST",
                            "/run/xlx_admin_bot/apt.request"),
            apt_result=get("ADMIN_APT_RESULT",
                           "/run/xlx_admin_apt/result.json"),
            apt_state=get("ADMIN_APT_STATE",
                          "/var/lib/xlx_admin_bot/apt.json"),
            menu_idle=float(get("ADMIN_MENU_IDLE_SECONDS", "60")),
            read_idle=float(get("ADMIN_READ_IDLE_SECONDS", "300")),
            apply_request=get("ADMIN_APPLY_REQUEST",
                              "/run/xlx_admin_bot/apply.request"),
            apply_result=get("ADMIN_APPLY_RESULT",
                             "/run/xlx_admin_apply/result.json"),
            backup_dir=get("ADMIN_BACKUP_DIR", "/var/backups/xlx_admin_bot"),
            apply_wait=float(get("ADMIN_APPLY_WAIT_SECONDS", "20")),
            reload_watch=float(get("ADMIN_RELOAD_WATCH_SECONDS", "240")),
            input_timeout=float(get("ADMIN_INPUT_SECONDS", "120")),
            dry_run=dry_run,
        )
        if not UNIT_RE.fullmatch(cfg.service):
            sys.exit("XLX_SERVICE is not a .service unit name")
        if not cfg.admins:
            sys.exit("TG_ADMIN_IDS is not set")
        if not dry_run and not cfg.token:
            sys.exit("TG_TOKEN must be set (or use --dry-run)")
        return cfg


# --------------------------------------------------------------------------
# Audit log
# --------------------------------------------------------------------------

class Audit:
    """One line per action in the audit file, optionally also on Telegram."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.telegram = None  # set by main() when not in dry-run

    def write(self, user: dict, action: str, result: str = "",
              detail: str = "", change: bool = True) -> None:
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        who = "{}{}".format(
            user.get("id", "?"),
            " (@{})".format(user["username"]) if user.get("username") else "")
        parts = [stamp, "user={}".format(who), "action={}".format(action)]
        if result:
            parts.append("result={}".format(result))
        if detail:
            parts.append("detail={}".format(detail.replace("\n", " ")))
        line = " ".join(parts)
        log.info("AUDIT %s", line)
        if self.cfg.audit_log and not self.cfg.dry_run:
            try:
                with open(self.cfg.audit_log, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError as exc:
                log.warning("Cannot write audit log %s: %s",
                            self.cfg.audit_log, exc)
        if (self.telegram is not None and self.cfg.audit_chat and
                (change or self.cfg.audit_reads)):
            self.telegram.send(
                self.cfg.audit_chat,
                "\U0001F4DD <code>{}</code>".format(esc(line)),
                thread_id=self.cfg.audit_thread)


# --------------------------------------------------------------------------
# Reflector access (read-only, plus the restart request file)
# --------------------------------------------------------------------------

class Reflector:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def unit_state(self) -> Dict[str, str]:
        props = ("ActiveState,SubState,MainPID,NRestarts,Result,"
                 "ActiveEnterTimestamp,ActiveEnterTimestampMonotonic,"
                 "InactiveEnterTimestamp")
        res = run(["systemctl", "show", self.cfg.service, "-p", props])
        state: Dict[str, str] = {}
        if res.returncode != 0:
            state["_error"] = (res.stderr or "systemctl failed").strip()
            return state
        for line in res.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                state[key] = value
        return state

    @staticmethod
    def uptime_of(state: Dict[str, str]) -> Optional[float]:
        try:
            started = int(state.get("ActiveEnterTimestampMonotonic", "0"))
        except ValueError:
            return None
        if started <= 0 or state.get("ActiveState") != "active":
            return None
        # systemd's monotonic stamps use CLOCK_MONOTONIC in microseconds
        return time.clock_gettime(time.CLOCK_MONOTONIC) - started / 1e6

    def xml_summary(self) -> Optional[Dict[str, object]]:
        """Version, callsign and counts from the XML status file."""
        try:
            with open(self.cfg.xml_path, "r", encoding="utf-8",
                      errors="replace") as fh:
                text = fh.read()
            mtime = os.stat(self.cfg.xml_path).st_mtime
        except OSError:
            return None
        version = re.search(r"<Version>(.*?)</Version>", text)
        callsign = re.search(r"<(\S+)\s+linked peers>", text)
        return {
            "version": version.group(1).strip() if version else "",
            "callsign": callsign.group(1).strip() if callsign else "",
            "nodes": len(re.findall(r"<NODE>", text)),
            "peers": len(re.findall(r"<PEER>", text)),
            "age": time.time() - mtime,
        }

    def journal(self, lines: int, since: Optional[float] = None) -> str:
        cmd = ["journalctl", "-u", self.cfg.service, "--no-pager",
               "-o", "short-iso", "-q"]
        if since is not None:
            cmd += ["--since", "@{}".format(int(since))]
        else:
            cmd += ["-n", str(lines)]
        res = run(cmd)
        if res.returncode != 0 and not res.stdout:
            return "journalctl failed: " + (res.stderr or "").strip()
        return res.stdout.rstrip("\n")

    def request_restart(self, who: dict) -> None:
        """Atomically drops the request file the root path unit watches."""
        path = self.cfg.request_file
        tmp = "{}.{}.tmp".format(path, os.getpid())
        payload = json.dumps({"user": who.get("id"), "time": int(time.time())})
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)


# --------------------------------------------------------------------------
# Telegram transport
# --------------------------------------------------------------------------


class Telegram:
    def __init__(self, token: str):
        self.token = token

    def call(self, method: str, payload: dict,
             timeout: float = 20) -> Optional[dict]:
        url = "https://api.telegram.org/bot{}/{}".format(self.token, method)
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            try:
                body = json.load(exc)
            except Exception:  # noqa: BLE001
                body = {"ok": False, "description": "HTTP %s" % exc.code}
            body["_status"] = exc.code
            return body
        except Exception as exc:  # noqa: BLE001
            # Never log the URL or the exception text: they can hold the token
            log.warning("Telegram %s failed: %s", method, type(exc).__name__)
            return None

    def call_retry(self, method: str, payload: dict) -> Optional[dict]:
        for attempt in range(3):
            res = self.call(method, payload)
            if res and res.get("ok"):
                return res
            if res and res.get("_status") == 429:
                wait = res.get("parameters", {}).get("retry_after", 5)
                time.sleep(float(wait) + 1)
                continue
            if res is not None:  # an API error: retrying will not help
                desc = res.get("description", "?")
                # A Refresh that changed nothing is not an error
                if "not modified" not in desc:
                    log.warning("%s failed: %s", method, desc)
                return res
            time.sleep(2 * (attempt + 1))  # network error: try again
        return None

    def send(self, chat_id, text: str, thread_id: Optional[int] = None,
             buttons: Optional[list] = None) -> Optional[dict]:
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        # The General topic of a forum group is addressed by leaving the
        # thread id out: Telegram rejects message_thread_id=1.
        if thread_id is not None and thread_id != 1:
            payload["message_thread_id"] = thread_id
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": keyboard(buttons)}
        return self.call_retry("sendMessage", payload)

    def edit(self, chat_id, message_id: int, text: str,
             buttons: Optional[list] = None) -> Optional[dict]:
        # editMessageText does not take a thread id; no buttons = removed
        payload = {"chat_id": chat_id, "message_id": message_id,
                   "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": keyboard(buttons)}
        return self.call_retry("editMessageText", payload)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery",
                  {"callback_query_id": callback_id, "text": text})


def keyboard(rows: list) -> list:
    """[[(label, data), ...], ...] -> Telegram inline_keyboard."""
    return [[{"text": label, "callback_data": data} for label, data in row]
            for row in rows]


class ConsoleTelegram:
    """Dry-run stand-in: prints what would be sent and numbers the buttons
    so they can be pressed by typing the number."""

    def __init__(self):
        self.next_id = 1
        self.buttons: List[tuple] = []  # (message_id, label, data)

    def _show(self, tag: str, message_id: int, text: str, buttons) -> None:
        print("[{} #{}] {}".format(tag, message_id, plain(text)), flush=True)
        self.buttons = []
        if buttons:
            for row in buttons:
                cells = []
                for label, data in row:
                    self.buttons.append((message_id, label, data))
                    cells.append("[{}] {}".format(len(self.buttons), label))
                print("    " + "   ".join(cells), flush=True)

    def send(self, chat_id, text, thread_id=None, buttons=None):
        mid = self.next_id
        self.next_id += 1
        self._show("BOT", mid, text, buttons)
        return {"ok": True, "result": {"message_id": mid}}

    def edit(self, chat_id, message_id, text, buttons=None):
        self._show("EDIT", message_id, text, buttons)
        return {"ok": True}

    def answer_callback(self, callback_id, text=""):
        if text:
            print("[TOAST] {}".format(text), flush=True)


# --------------------------------------------------------------------------
# Menus
# --------------------------------------------------------------------------

# Button data (Telegram limit: 64 bytes):
#   m:<menu>                         open a static menu (MENUS)
#   a:<action>:<arg>:<back menu>     run an action ("-" = no argument)
#   c:s:<Section>                    xlxd.ini section
#   c:k:<Section>:<KEY>              xlxd.ini key
#   c:v:<Section>:<KEY>:<value>      preview "set" with a value from a button
#   c:i:<Section>:<KEY>              ask for a typed value
#   c:d:<Section>:<KEY>              preview "back to default"
#   c:u                              preview "undo the last change"
#   l:v:<list>:<page>                show a list
#   l:a:<list>                       add an entry (typed)
#   l:s:<list>:<e|r>:<page>          pick the entry to edit / remove
#   l:e:<list>:<n> / l:r:<list>:<n>  edit (typed) / remove entry n
#   l:u:<list>                       undo the last change of a list
#   l:p:terminal:<setup|address|modules>  set the terminal pair / one value
#   l:q:terminal:<value>             answer the current terminal step
#   l:x:terminal                     remove both terminal options
#   y:<nonce> / n:<nonce>            confirm / cancel a pending action
# A "Back" button to the parent is added to every static menu.
MENUS: Dict[str, dict] = {
    "main": {
        "title": "Main menu",
        "parent": None,
        "rows": [
            [("\U0001F4CA XLX Status", "a:status:-:main"),
             ("\U0001F5A5 Server", "m:server")],
            [("\u2699\ufe0f Service", "m:service"),
             ("\U0001F4DC Logs", "m:logs")],
            [("\U0001F6E0 Configuration", "m:config"),
             ("\U0001F4CB Lists", "m:lists")],
        ],
    },
    "service": {
        "title": "Service",
        "parent": "main",
        "rows": [
            [("\U0001F4CA XLX Status", "a:status:-:service"),
             ("\U0001F504 Restart", "a:restart:-:service")],
        ],
    },
    "logs": {
        "title": "Logs",
        "parent": "main",
        "rows": [
            [("10 lines", "a:logs:10:logs"), ("20 lines", "a:logs:20:logs"),
             ("50 lines", "a:logs:50:logs")],
            [("\U0001F9FE Bot activity", "a:activity:-:logs")],
        ],
    },
    "server": {
        "title": "Server",
        "parent": "main",
        "rows": [
            [("\U0001F4CA Server status", "a:server:-:server")],
            [("\U0001F504 apt update", "a:aptupdate:-:server"),
             ("\u2B06\ufe0f apt full-upgrade", "a:aptupgrade:-:server")],
            [("\U0001F501 Reboot server", "a:reboot:-:server")],
        ],
    },
    "lists": {
        "title": "Lists",
        "parent": "main",
        "rows": [
            [(xlx_lists.LISTS[n].icon + " " + xlx_lists.LISTS[n].title,
              "l:v:{}:0".format(n)) for n in xlx_lists.ORDER[:2]],
            [(xlx_lists.LISTS[n].icon + " " + xlx_lists.LISTS[n].title,
              "l:v:{}:0".format(n)) for n in xlx_lists.ORDER[2:]],
        ],
    },
    # rows are built from xlx_ini.SECTIONS in AdminBot.render_menu()
    "config": {
        "title": "Configuration",
        "parent": "main",
        "rows": [],
    },
}

BACK = "\u2B05\ufe0f Back"
REFRESH = "\U0001F501 Refresh"
LOCK = "\U0001F512"
EDIT = "\u270F\ufe0f"


def menu_path(menu_id: str) -> List[str]:
    path = []
    while menu_id:
        path.insert(0, MENUS[menu_id]["title"])
        menu_id = MENUS[menu_id]["parent"]
    return path


def section_crumbs(section: str) -> List[str]:
    return menu_path("config") + ["[{}]".format(section)]


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------

@dataclass
class Pending:
    """An action waiting for its Confirm button."""
    nonce: str
    kind: str           # "restart" or "config"
    user: dict
    chat_id: int
    message_id: int
    back: str           # where the Back button goes afterwards ("m:..")
    data: dict = field(default_factory=dict)
    created: float = field(default_factory=time.monotonic)


@dataclass
class AwaitInput:
    """An admin was asked to type a value: an xlxd.ini key (section, key)
    or a list entry (list_name; index -1 = new entry)."""
    chat_id: int
    message_id: int
    expires: float
    section: str = ""
    key: str = ""
    list_name: str = ""
    index: int = -1
    expected: str = ""
    option: str = ""        # terminal step being asked: address, modules
    mode: str = ""          # terminal flow: setup, address, modules
    pair_address: str = ""  # address typed in step 1 of "setup"

    @property
    def back(self) -> str:
        if self.mode == "reboot":
            return "m:server"
        if self.list_name:
            return "l:v:{}:0".format(self.list_name)
        return "c:k:{}:{}".format(self.section, self.key)


@dataclass
class ReloadWatch:
    """Waiting for xlxd to report it re-read a file after a change."""
    chat_id: int
    since: float
    deadline: float
    label: str          # "xlxd.ini", "the whitelist"...
    pattern: str        # journal line that confirms the reload
    notes: str          # journal lines worth showing (regex)
    detail: str         # what is now in use


class AdminBot:
    HELP = (
        "<b>XLX admin bot</b> v{}\n"
        "/menu - button menu\n"
        "/status - state of the reflector service\n"
        "/logs [n] - last n log lines (default {}, max {})\n"
        "/restart - restart the reflector (asks for confirmation)\n"
        "/config - xlxd.ini settings\n"
        "/lists - whitelist, blacklist, interlink, terminal\n"
        "/server - server status and reboot\n"
        "/activity - last changes made with the bot\n"
        "/cancel - stop typing a value\n"
        "/help - this message")

    def __init__(self, cfg: Config, tg, audit: Audit):
        self.cfg = cfg
        self.tg = tg
        self.audit = audit
        self.xlx = Reflector(cfg)
        self.pending: Dict[str, Pending] = {}
        self.awaiting: Dict[int, AwaitInput] = {}
        self.watches: List[ReloadWatch] = []
        self.reboot_wait: Optional[dict] = None   # reboot asked, not seen yet
        self.screens: Dict[int, dict] = {}        # newest menu per chat
        self.apt_job: Optional[dict] = None       # apt update / upgrade
        self.stop = False
        self.started_wall = time.time()
        self.offset = self._load_offset()

    # ---- state ----------------------------------------------------------

    def _load_offset(self) -> Optional[int]:
        try:
            with open(self.cfg.state_file, "r", encoding="utf-8") as fh:
                return int(json.load(fh)["offset"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _save_offset(self) -> None:
        if self.cfg.dry_run:
            return
        tmp = self.cfg.state_file + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.cfg.state_file), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"offset": self.offset}, fh)
            os.replace(tmp, self.cfg.state_file)
        except OSError as exc:
            log.warning("Cannot save state file: %s", exc)

    # ---- authorisation --------------------------------------------------

    def authorised(self, user: Optional[dict], chat: Optional[dict]) -> bool:
        """Private chat with an admin, nothing else. Others get no reply."""
        if not user or not chat:
            return False
        return (chat.get("type") == "private" and
                user.get("id") in self.cfg.admins and
                chat.get("id") == user.get("id"))

    # ---- update loop ----------------------------------------------------

    def run_telegram(self) -> None:
        self._set_commands()
        self.check_reboot_state()
        self.check_apt_state()
        while not self.stop:
            # Poll in short steps while something has to be checked
            busy = (self.watches or self.pending or self.awaiting or
                    self.reboot_wait or self.apt_job or
                    any(sc["kind"] != "main" and sc["buttons"]
                        for sc in self.screens.values()))
            payload = {"timeout": 10 if busy else 50,
                       "allowed_updates": ["message", "callback_query"]}
            if self.offset is not None:
                payload["offset"] = self.offset
            res = self.tg.call("getUpdates", payload, timeout=65)
            if not res or not res.get("ok"):
                if res and res.get("_status") == 409:
                    log.error("Another instance is polling with this token")
                time.sleep(5)
            else:
                for upd in res.get("result", []):
                    self.offset = upd["update_id"] + 1
                    try:
                        self.handle_update(upd)
                    except Exception:  # noqa: BLE001
                        log.exception("Error while handling an update")
                if res.get("result"):
                    self._save_offset()
            self.housekeeping()

    def housekeeping(self) -> None:
        try:
            self.expire_pending()
            self.expire_input()
            self.check_watches()
            self.check_reboot_wait()
            self.check_idle()
            self.check_apt_job()
        except Exception:  # noqa: BLE001
            log.exception("Error in housekeeping")

    def _set_commands(self) -> None:
        commands = [
            {"command": "menu", "description": "Button menu"},
            {"command": "status", "description": "Reflector service state"},
            {"command": "logs", "description": "Last reflector log lines"},
            {"command": "restart", "description": "Restart the reflector"},
            {"command": "config", "description": "xlxd.ini settings"},
            {"command": "lists", "description": "Whitelist, blacklist, "
                                                "interlink, terminal"},
            {"command": "server", "description": "Server status and reboot"},
            {"command": "activity", "description": "Last changes made with "
                                                   "the bot"},
            {"command": "cancel", "description": "Stop typing a value"},
            {"command": "help", "description": "Help"},
        ]
        # Only the admins' chats get the command menu
        for admin in self.cfg.admins:
            self.tg.call("setMyCommands", {
                "commands": commands,
                "scope": {"type": "chat", "chat_id": admin}})

    def handle_update(self, upd: dict) -> None:
        if "message" in upd:
            msg = upd["message"]
            if not self.authorised(msg.get("from"), msg.get("chat")):
                log.debug("Ignored message from id %s",
                          (msg.get("from") or {}).get("id"))
                return
            if msg.get("date", 0) < self.started_wall - STALE_UPDATE_SECONDS:
                log.info("Dropped a stale message from before the start")
                return
            self.on_text(msg["from"], msg["chat"]["id"], msg.get("text", ""))
        elif "callback_query" in upd:
            cb = upd["callback_query"]
            msg = cb.get("message") or {}
            if not self.authorised(cb.get("from"), msg.get("chat")):
                log.debug("Ignored callback from id %s",
                          (cb.get("from") or {}).get("id"))
                return
            self.on_callback(cb["from"], cb["id"], msg, cb.get("data", ""))

    # ---- output helpers -------------------------------------------------

    def show(self, chat_id: int, message_id: Optional[int], text: str,
             buttons: Optional[list] = None,
             kind: str = "nav") -> Optional[int]:
        """Edits the menu message in place, or sends a new one.
        kind: "main" (main menu), "nav" (menus, pickers, results) or "read"
        (status, logs...), for the idle return to the main menu."""
        if message_id is not None:
            res = self.tg.edit(chat_id, message_id, text, buttons)
            if res and (res.get("ok") or
                        "not modified" in res.get("description", "")):
                self.touch(chat_id, message_id, kind, bool(buttons))
                return message_id
            # the message is gone or too old to edit: send a new one
        res = self.tg.send(chat_id, text, buttons=buttons)
        if res and res.get("ok"):
            mid = res["result"]["message_id"]
            self.touch(chat_id, mid, kind, bool(buttons))
            return mid
        return None

    def edit(self, chat_id: int, message_id: int, text: str,
             buttons: Optional[list] = None, kind: str = "nav"):
        """tg.edit that also restarts the idle timer of that screen."""
        res = self.tg.edit(chat_id, message_id, text, buttons)
        self.touch(chat_id, message_id, kind, bool(buttons))
        return res

    # ---- idle return to the main menu -----------------------------------

    def touch(self, chat_id: int, message_id: int, kind: str,
              has_buttons: bool) -> None:
        """Remembers the newest menu message of a chat and when it last
        changed. Only that message returns to the main menu when idle."""
        current = self.screens.get(chat_id)
        if current and current["message_id"] != message_id and \
                not has_buttons:
            return  # a plain notice elsewhere does not move the menu
        self.screens[chat_id] = {"message_id": message_id, "kind": kind,
                                 "buttons": has_buttons,
                                 "last": time.monotonic()}

    def check_idle(self) -> None:
        now = time.monotonic()
        for chat_id, sc in list(self.screens.items()):
            if sc["kind"] == "main" or not sc["buttons"]:
                continue
            idle = self.cfg.read_idle if sc["kind"] == "read" \
                else self.cfg.menu_idle
            if idle <= 0 or now - sc["last"] < idle:
                continue
            # leave alone what has its own timeout
            if any(p.chat_id == chat_id for p in self.pending.values()) or \
                    any(w.chat_id == chat_id
                        for w in self.awaiting.values()):
                continue
            text, rows = self.render_menu("main")
            res = self.tg.edit(chat_id, sc["message_id"], text, rows)
            if res and (res.get("ok") or
                        "not modified" in res.get("description", "")):
                self.touch(chat_id, sc["message_id"], "main", True)
            else:
                del self.screens[chat_id]  # deleted or too old to edit

    def header(self, crumbs: List[str], suffix: str = "") -> str:
        """'📡 XLX300 admin · Main menu › Service › Status · 18:55:29'"""
        xml = self.xlx.xml_summary()
        name = (xml or {}).get("callsign") or "XLX"
        text = "<b>\U0001F4E1 {} admin</b> \u00b7 {}".format(
            esc(name), esc(" \u203A ".join(crumbs)))
        return text + (" \u00b7 " + esc(suffix) if suffix else "")

    @staticmethod
    def crumbs(back: Optional[str], leaf: str) -> List[str]:
        return (menu_path(back) if back else []) + [leaf]

    @staticmethod
    def back_row(back: Optional[str], refresh: Optional[str] = None) -> list:
        """back is callback data ('m:service', 'c:s:YSF') or a menu id."""
        row = []
        if refresh:
            row.append((REFRESH, refresh))
        if back:
            if ":" not in back:
                back = "m:" + back
            row.append((BACK, back))
        return [row] if row else []

    def show_after(self, chat_id: int, message_id: Optional[int],
                   target: str, prefix: str, extra: Optional[list] = None):
        """After a successful change: the result on top of the screen it
        belongs to (section, list, menu), so no Back is needed."""
        prefix += "\n\n"
        kind, _, rest = target.partition(":")
        parts = rest.split(":")
        if kind == "c" and parts[0] == "s" and len(parts) > 1:
            self.show_section(chat_id, message_id, parts[1], prefix, extra)
        elif kind == "l" and len(parts) > 1 and parts[1] == "terminal":
            self.show_terminal(chat_id, message_id, prefix, extra)
        elif kind == "l" and len(parts) > 1 and parts[1] in xlx_lists.LISTS:
            self.show_list(chat_id, message_id, parts[1], 0, prefix, extra)
        elif kind == "m" and rest in MENUS:
            text, rows = self.render_menu(rest)
            self.show(chat_id, message_id, prefix + text,
                      (extra or []) + rows,
                      "main" if rest == "main" else "nav")
        else:
            self.show(chat_id, message_id, prefix.rstrip(),
                      (extra or []) + self.back_row(target))

    # ---- static menus ---------------------------------------------------

    def render_menu(self, menu_id: str):
        menu = MENUS[menu_id]
        rows = [list(r) for r in menu["rows"]]
        text = self.header(menu_path(menu_id))
        if menu_id == "config":
            names = xlx_ini.SECTIONS
            for i in range(0, len(names), 3):
                rows.append([("[{}]".format(n), "c:s:" + n)
                             for n in names[i:i + 3]])
            rows.append([("\u21A9\ufe0f Undo last change", "c:u")])
            text += ("\n{}\n{} editable \u00b7 {} read-only from Telegram"
                     .format(esc(self.cfg.ini_path), EDIT, LOCK) +
                     self.policy_warning())
        if menu["parent"]:
            rows.append([(BACK, "m:" + menu["parent"])])
        return text, rows

    def show_menu(self, chat_id: int, message_id: Optional[int],
                  menu_id: str = "main") -> None:
        text, rows = self.render_menu(menu_id)
        self.show(chat_id, message_id, text, rows,
                  "main" if menu_id == "main" else "nav")

    # ---- commands typed in the chat -------------------------------------

    def on_text(self, user: dict, chat_id: int, text: str) -> None:
        text = (text or "").strip()
        waiting = self.awaiting.pop(user.get("id"), None)
        if waiting and waiting.mode == "reboot":
            # second factor of the reboot: anything but the exact name stops
            self.reboot_second_factor(user, chat_id, waiting, text)
            return
        if not text.startswith("/"):
            if waiting and time.monotonic() < waiting.expires:
                self.on_typed_value(user, chat_id, waiting, text)
            return
        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        args = parts[1:]
        if cmd == "/cancel":
            self.show(chat_id, None, "Nothing to cancel." if not waiting
                      else "Cancelled, nothing was changed.",
                      self.back_row(waiting.back if waiting else "main"))
        elif cmd in ("/start", "/menu"):
            self.show_menu(chat_id, None, "main")
        elif cmd == "/config":
            self.show_menu(chat_id, None, "config")
        elif cmd == "/lists":
            self.show_menu(chat_id, None, "lists")
        elif cmd == "/server":
            self.show_menu(chat_id, None, "server")
        elif cmd == "/activity":
            self.run_action(user, chat_id, None, "activity", "-", None)
        elif cmd == "/help":
            self.show(chat_id, None, self.HELP.format(
                VERSION, self.cfg.logs_default, self.cfg.logs_max),
                [[("\U0001F4CB Open menu", "m:main")]])
        elif cmd == "/status":
            self.run_action(user, chat_id, None, "status", "-", None)
        elif cmd == "/logs":
            if args and (not args[0].isdigit() or int(args[0]) < 1):
                self.show(chat_id, None, "Usage: /logs [n], n from 1 to "
                          "{}".format(self.cfg.logs_max))
                return
            self.run_action(user, chat_id, None, "logs",
                            args[0] if args else "-", None)
        elif cmd == "/restart":
            self.run_action(user, chat_id, None, "restart", "-", None)
        else:
            self.show(chat_id, None, "Unknown command. /menu or /help.")

    # ---- buttons --------------------------------------------------------

    def on_callback(self, user: dict, cb_id: str, msg: dict,
                    data: str) -> None:
        self.expire_pending()
        chat_id = msg.get("chat", {}).get("id", user.get("id"))
        message_id = msg.get("message_id")
        kind, _, rest = data.partition(":")
        if kind in ("y", "n"):
            self.on_confirm(user, cb_id, message_id, kind, rest)
            return
        self.tg.answer_callback(cb_id)
        # Any other button ends a pending "type a value" (a terminal step
        # button answers it, see on_list_button)
        waiting = self.awaiting.pop(user.get("id"), None)
        if kind == "m":
            if rest in MENUS:
                self.show_menu(chat_id, message_id, rest)
        elif kind == "a":
            fields = (rest.split(":") + ["-", "-", "-"])[:3]
            back = fields[2] if fields[2] in MENUS else None
            self.run_action(user, chat_id, message_id, fields[0], fields[1],
                            back)
        elif kind == "c":
            self.on_config_button(user, chat_id, message_id, rest)
        elif kind == "l":
            self.on_list_button(user, chat_id, message_id, rest, waiting)

    # ---- actions --------------------------------------------------------

    def run_action(self, user: dict, chat_id: int,
                   message_id: Optional[int], action: str, arg: str,
                   back: Optional[str]) -> None:
        """One place for every action, from a button or a typed command.
        message_id None = answer with a new message."""
        if action == "status":
            self.audit.write(user, "status", change=False)
            self.show(chat_id, message_id, self.render_status(back),
                      self.back_row(back or "main",
                                    "a:status:-:{}".format(back or "-")),
                      kind="read")
        elif action == "logs":
            n = int(arg) if arg.isdigit() else self.cfg.logs_default
            n = max(1, min(n, self.cfg.logs_max))
            self.audit.write(user, "logs", detail="lines={}".format(n),
                             change=False)
            text = self.header(self.crumbs(back, "{} lines".format(n)),
                               time.strftime("%H:%M:%S")) + "\n" + \
                self.log_text("Last {} lines of {}".format(
                    n, self.cfg.service), self.xlx.journal(n))
            self.show(chat_id, message_id, text, self.back_row(
                back or "main", "a:logs:{}:{}".format(n, back or "-")),
                kind="read")
        elif action == "restart":
            self.start_restart(user, chat_id, message_id,
                               "m:" + (back or "main"))
        elif action == "server":
            self.audit.write(user, "server_status", change=False)
            self.show(chat_id, message_id, self.render_server(back),
                      self.back_row(back or "main",
                                    "a:server:-:{}".format(back or "-")),
                      kind="read")
        elif action == "reboot":
            self.start_reboot(user, chat_id, message_id,
                              "m:" + (back or "main"))
        elif action == "aptupdate":
            self.start_apt_update(user, chat_id, message_id)
        elif action == "aptupgrade":
            self.preview_apt_upgrade(user, chat_id, message_id)
        elif action == "activity":
            self.show(chat_id, message_id, self.render_activity(back),
                      self.back_row(back or "main",
                                    "a:activity:-:{}".format(back or "-")),
                      kind="read")

    def render_status(self, back: Optional[str] = None) -> str:
        st = self.xlx.unit_state()
        xml = self.xlx.xml_summary()
        lines = [self.header(self.crumbs(back, "XLX Status"),
                             time.strftime("%H:%M:%S"))]
        if "_error" in st:
            lines.append("\u26A0\ufe0f systemctl: " + esc(st["_error"]))
            return "\n".join(lines)
        active = st.get("ActiveState", "?")
        icon = "\U0001F7E2" if active == "active" else "\U0001F534"
        lines.append("{} <b>{}</b> ({}) \u00b7 {}".format(
            icon, esc(active), esc(st.get("SubState", "?")),
            esc(self.cfg.service)))
        up = self.xlx.uptime_of(st)
        if up is not None:
            lines.append("Up {} \u00b7 since {}".format(
                human_duration(up), esc(st.get("ActiveEnterTimestamp", "?"))))
        elif st.get("InactiveEnterTimestamp"):
            lines.append("Inactive since {}".format(
                esc(st["InactiveEnterTimestamp"])))
        lines.append("PID {} \u00b7 automatic restarts: {} \u00b7 "
                     "last result: {}".format(
                         esc(st.get("MainPID", "?")),
                         esc(st.get("NRestarts", "?")),
                         esc(st.get("Result", "?"))))
        if xml:
            lines.append("Version {} \u00b7 {} \u00b7 {}".format(
                esc(xml["version"] or "?"),
                plural(xml["nodes"], "node", "nodes"),
                plural(xml["peers"], "link", "links")))
            if xml["age"] > 60:
                lines.append("\u26A0\ufe0f {} not updated for {}".format(
                    esc(self.cfg.xml_path), human_duration(xml["age"])))
        else:
            lines.append("\u26A0\ufe0f Cannot read " + esc(self.cfg.xml_path))
        return "\n".join(lines)

    @staticmethod
    def log_text(title: str, body: str, limit: int = TG_MAX_CHARS) -> str:
        body = body or "(no lines)"
        budget = limit - len(title) - 20
        if len(body) > budget:
            # keep the newest lines, cut at a line start
            body = body[-budget:]
            body = "\u2026" + body[body.find("\n"):] if "\n" in body else body
        return "<b>{}</b>\n<pre>{}</pre>".format(esc(title), esc(body))

    # ---- configuration: reading -----------------------------------------

    def load_ini(self):
        """(IniFile, None) or (None, error text)."""
        try:
            return xlx_ini.IniFile.load(self.cfg.ini_path), None
        except PermissionError:
            return None, ("Cannot read {} (permission denied). It must be "
                          "readable by the group xlxadmin, see the README."
                          .format(self.cfg.ini_path))
        except OSError as exc:
            return None, "Cannot read {}: {}".format(self.cfg.ini_path, exc)

    def editable(self) -> set:
        """Editable key ids now (re-read every time, so xlx_admin_keys
        changes need no restart). Unsafe policy file = nothing editable."""
        return xlx_ini.editable_ids(self.cfg.policy_path,
                                    check_owner=not self.cfg.dry_run)

    def policy_warning(self) -> str:
        try:
            xlx_ini.read_policy(self.cfg.policy_path,
                                check_owner=not self.cfg.dry_run)
        except xlx_ini.PolicyError as exc:
            return "\n\u26A0\ufe0f Everything is read-only: " + esc(exc)
        return ""

    def on_config_button(self, user: dict, chat_id: int,
                         message_id: Optional[int], rest: str) -> None:
        parts = rest.split(":")
        op = parts[0]
        if op == "u":
            self.preview_undo(user, chat_id, message_id)
            return
        section = parts[1] if len(parts) > 1 else ""
        if section not in xlx_ini.SECTIONS:
            self.show_menu(chat_id, message_id, "config")
            return
        if op == "s":
            self.show_section(chat_id, message_id, section)
            return
        key = xlx_ini.find_key(section, parts[2] if len(parts) > 2 else "")
        if key is None:
            self.show_section(chat_id, message_id, section)
        elif op == "k":
            self.show_key(chat_id, message_id, key)
        elif op == "v" and len(parts) > 3:
            self.preview_change(user, chat_id, message_id, key, "set",
                                parts[3])
        elif op == "d":
            self.preview_change(user, chat_id, message_id, key, "default")
        elif op == "i" and key.id in self.editable():
            self.ask_value(user, chat_id, message_id, key)
        else:
            self.show_key(chat_id, message_id, key)

    def show_section(self, chat_id: int, message_id: Optional[int],
                     section: str, prefix: str = "",
                     extra: Optional[list] = None) -> None:
        ini, err = self.load_ini()
        lines = [self.header(section_crumbs(section))]
        if err:
            self.show(chat_id, message_id, "\n".join(lines + [esc(err)]),
                      self.back_row("m:config"))
            return
        rows, row = [], []
        editable = self.editable()
        for key in xlx_ini.keys_of(section):
            value = ini.value(key)
            text = esc(xlx_ini.shown(key, ini.effective(key)
                                     if key.kind != xlx_ini.APIKEY
                                     else value))
            note = " <i>(default)</i>" if value is None and \
                key.kind != xlx_ini.APIKEY else ""
            bad = " \u26A0\ufe0f" if ini.bad_lines(key) else ""
            lines.append("{} <code>{}</code> = <b>{}</b>{}{}".format(
                EDIT if key.id in editable else LOCK, esc(key.name), text,
                note,
                bad))
            row.append(("{} {}".format(EDIT if key.id in editable else LOCK,
                                       key.name),
                        "c:k:{}:{}".format(section, key.name)))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        if any(ini.bad_lines(k) for k in xlx_ini.keys_of(section)):
            lines.append("\u26A0\ufe0f = a line xlxd ignores (bad value)")
        rows += self.back_row("m:config")
        self.show(chat_id, message_id, prefix + "\n".join(lines),
                  (extra or []) + rows)

    def show_key(self, chat_id: int, message_id: Optional[int],
                 key: xlx_ini.Key) -> None:
        ini, err = self.load_ini()
        crumbs = section_crumbs(key.section) + [key.name]
        if err:
            self.show(chat_id, message_id,
                      self.header(crumbs) + "\n" + esc(err),
                      self.back_row("c:s:" + key.section))
            return
        value = ini.value(key)
        lines = [self.header(crumbs)]
        if key.help:
            lines.append(esc(key.help))
        lines.append("")
        if key.kind == xlx_ini.APIKEY:
            lines.append("Value: <b>{}</b> (never shown)".format(
                xlx_ini.shown(key, value)))
        else:
            lines.append("Value: <b>{}</b>{}".format(
                esc(xlx_ini.shown(key, ini.effective(key))),
                " (not in the file, default)" if value is None else ""))
            lines.append("Default: {}".format(
                "none, required" if key.id in xlx_ini.NO_DEFAULT
                else esc(xlx_ini.shown(key, key.default))))
        for e in ini.bad_lines(key):
            lines.append("\u26A0\ufe0f line {} is ignored by xlxd: "
                         "<code>{}</code>".format(
                             e.line + 1,
                             esc(e.raw) if key.kind != xlx_ini.APIKEY
                             else "(hidden)"))
        lines.append("Valid: {}".format(esc(xlx_ini.describe_range(key))))
        lines.append("Applies: {}".format(
            "live, within 3 min, no restart" if key.live
            else "<b>needs a restart</b> of xlxd"))
        rows = []
        if key.id not in self.editable():
            lines.append("\n{} Read-only from Telegram{}.".format(
                LOCK, " (always)" if key.id in xlx_ini.HARD_LOCKED else
                ", see xlx_admin_keys on the server"))
        else:
            base = "{}:{}".format(key.section, key.name)
            if key.kind == xlx_ini.INT and (key.vmin, key.vmax) == (0, 1):
                rows.append([("1 (on)", "c:v:{}:1".format(base)),
                             ("0 (off)", "c:v:{}:0".format(base))])
            elif key.kind == xlx_ini.MODULE:
                letters = [chr(ord("A") + i)
                           for i in range(xlx_ini.NB_OF_MODULES)]
                for i in range(0, len(letters), 7):
                    rows.append([(c, "c:v:{}:{}".format(base, c))
                                 for c in letters[i:i + 7]])
            else:
                rows.append([("{} Type a new value".format(EDIT),
                              "c:i:" + base)])
            if (key.id not in xlx_ini.NO_DEFAULT and
                    ini.entries.get(key.id)):
                rows.append([("\u21A9\ufe0f Back to default ({})".format(
                    xlx_ini.shown(key, key.default)), "c:d:" + base)])
        rows += self.back_row("c:s:" + key.section)
        self.show(chat_id, message_id, "\n".join(lines), rows)

    def ask_value(self, user: dict, chat_id: int, message_id: Optional[int],
                  key: xlx_ini.Key) -> None:
        self.awaiting[user["id"]] = AwaitInput(
            chat_id, message_id, time.monotonic() + self.cfg.input_timeout,
            section=key.section, key=key.name)
        text = ("{}\n{} Send the new value of <code>{}</code> as a "
                "message.\nValid: {}\nWaiting {:.0f} s. /cancel to stop."
                .format(self.header(section_crumbs(key.section) +
                                    [key.name]),
                        EDIT, esc(key.name),
                        esc(xlx_ini.describe_range(key)),
                        self.cfg.input_timeout))
        self.show(chat_id, message_id, text,
                  [[("Cancel", "c:k:{}:{}".format(key.section, key.name))]])

    def expire_input(self) -> None:
        now = time.monotonic()
        for uid, w in list(self.awaiting.items()):
            if now >= w.expires:
                del self.awaiting[uid]
                self.edit(w.chat_id, w.message_id,
                             "\u231B No value received, nothing was "
                             "changed.", self.back_row(w.back))

    def on_typed_value(self, user: dict, chat_id: int, w: AwaitInput,
                       text: str) -> None:
        if w.option:
            self.edit(w.chat_id, w.message_id,
                         "{} Value received.".format(EDIT))
            self.terminal_value(user, chat_id, None, w, text)
            return
        if w.list_name:
            self.edit(w.chat_id, w.message_id,
                         "{} Entry received.".format(EDIT))
            self.preview_list_change(
                user, chat_id, None, w.list_name,
                "add" if w.index < 0 else "edit", text, w.index, w.expected)
            return
        key = xlx_ini.find_key(w.section, w.key)
        if key is None:
            return
        # The prompt message stops asking; the preview comes as a new one
        self.edit(w.chat_id, w.message_id,
                     "{} Value for <code>{}</code> received.".format(
                         EDIT, esc(key.name)))
        self.preview_change(user, chat_id, None, key, "set", text)

    # ---- configuration: changes -----------------------------------------

    @staticmethod
    def line_diff(before: str, after: str) -> str:
        """Changed lines of the file, API key lines hidden."""
        out = []
        for line in difflib.unified_diff(before.split("\n"),
                                         after.split("\n"),
                                         lineterm="", n=0):
            if line.startswith(("---", "+++", "@@")):
                continue
            if re.match(r"^[+-]\s*[#;]*\s*APIKEY\s*=", line):
                line = line[0] + "APIKEY=" + xlx_ini.MASK
            out.append(line)
        return "\n".join(out)

    def preview_change(self, user: dict, chat_id: int,
                       message_id: Optional[int], key: xlx_ini.Key, op: str,
                       value: str = "") -> None:
        ini, err = self.load_ini()
        crumbs = section_crumbs(key.section) + [key.name]
        back = "c:k:{}:{}".format(key.section, key.name)
        if err:
            self.show(chat_id, message_id, self.header(crumbs) + "\n" +
                      esc(err), self.back_row(back))
            return
        try:
            key, new_text, old, new = xlx_ini.plan_change(
                ini, key.section, key.name, op, value, self.editable())
        except xlx_ini.ChangeError as exc:
            rows = []
            if op == "set" and key.id in self.editable() and not (
                    key.kind == xlx_ini.MODULE or
                    (key.kind == xlx_ini.INT and
                     (key.vmin, key.vmax) == (0, 1))):
                rows.append([("{} Type again".format(EDIT),
                              "c:i:{}:{}".format(key.section, key.name))])
            self.show(chat_id, message_id,
                      "{}\n\u274C {}".format(self.header(crumbs), esc(exc)),
                      rows + self.back_row(back))
            return
        old_eff = old if old is not None else key.default
        new_eff = new if new is not None else key.default
        lines = [self.header(crumbs),
                 "\u26A0\ufe0f <b>Change {}?</b>".format(esc(key.name)),
                 "<b>{}</b> \u2192 <b>{}</b>{}".format(
                     esc(xlx_ini.shown(key, old_eff)),
                     esc(xlx_ini.shown(key, new_eff)),
                     " (default)" if new is None else ""),
                 "<pre>{}</pre>".format(esc(self.line_diff(ini.text,
                                                           new_text)))]
        if key.live:
            lines.append("Applies live: xlxd re-reads the file within "
                         "3 min, no restart.")
        else:
            lines.append("<b>Needs a restart</b>: xlxd keeps {} until it "
                         "is restarted.".format(
                             esc(xlx_ini.shown(key, old_eff))))
        if key.id == "REFLECTOR.CALLSIGN":
            lines.append("The new callsign is used after the restart, also "
                         "by peers, dashboards and the monitor bot.")
        if key.id in xlx_ini.PATH_NOTES:
            lines.append("\u2757 " + esc(xlx_ini.PATH_NOTES[key.id]))
        lines.append("A backup is made first. This button expires in "
                     "{:.0f} s.".format(self.cfg.confirm_timeout))
        nonce = secrets.token_hex(8)
        mid = self.show(chat_id, message_id, "\n".join(lines),
                        [[("\u2705 Confirm", "y:" + nonce),
                          ("Cancel", "n:" + nonce)]])
        if mid is None:
            return
        self.drop_pending_of(user)
        self.pending[nonce] = Pending(
            nonce, "config", user, chat_id, mid, back,
            {"op": op, "section": key.section, "key": key.name,
             "value": new or "", "base": ini.digest,
             "summary": "{}: {} -> {}".format(
                 key.id, xlx_ini.shown(key, old), xlx_ini.shown(key, new))})
        self.audit.write(user, "config_requested",
                         detail=self.pending[nonce].data["summary"])

    def preview_undo(self, user: dict, chat_id: int,
                     message_id: Optional[int]) -> None:
        crumbs = menu_path("config") + ["Undo"]
        back = "m:config"
        ini, err = self.load_ini()
        newest = None
        try:
            names = sorted((n for n in os.listdir(self.cfg.backup_dir)
                            if re.fullmatch(
                                r"xlxd\.ini\.\d{8}-\d{6}(?:-\d+)?", n)),
                           reverse=True)
            newest = names[0] if names else None
        except OSError as exc:
            err = err or "Cannot list {}: {}".format(self.cfg.backup_dir, exc)
        if err or newest is None:
            self.show(chat_id, message_id, "{}\n{}".format(
                self.header(crumbs),
                esc(err or "No change made by the bot to undo.")),
                self.back_row(back))
            return
        try:
            old = xlx_ini.IniFile.load(os.path.join(self.cfg.backup_dir,
                                                    newest))
        except OSError as exc:
            self.show(chat_id, message_id, "{}\nCannot read {}: {}".format(
                self.header(crumbs), esc(newest), esc(exc)),
                self.back_row(back))
            return
        changes = xlx_ini.diff_values(ini, old)
        stamp = re.search(r"(\d{8})-(\d{6})", newest).groups()
        when = "{}-{}-{} {}:{}:{}".format(stamp[0][:4], stamp[0][4:6],
                                          stamp[0][6:], stamp[1][:2],
                                          stamp[1][2:4], stamp[1][4:])
        lines = [self.header(crumbs),
                 "Backup made before the last change, {}".format(when)]
        if not changes:
            lines.append("It has the same values as xlxd.ini: nothing to "
                         "undo.")
            self.show(chat_id, message_id, "\n".join(lines),
                      self.back_row(back))
            return
        lines.append("\u26A0\ufe0f <b>Restore it?</b>")
        for k, o, n in changes:
            lines.append("<code>{}</code>: {} \u2192 <b>{}</b>{}".format(
                esc(k.id), esc(o), esc(n),
                "" if k.live else " (restart)"))
        editable = self.editable()
        locked = [k.name for k, _o, _n in changes if k.id not in editable]
        if locked:
            lines.append("\u274C {} changed outside the bot since then; "
                         "undo is refused, restore by hand.".format(
                             esc(", ".join(locked))))
            self.show(chat_id, message_id, "\n".join(lines),
                      self.back_row(back))
            return
        lines.append("The current file is backed up first. This button "
                     "expires in {:.0f} s.".format(self.cfg.confirm_timeout))
        nonce = secrets.token_hex(8)
        mid = self.show(chat_id, message_id, "\n".join(lines),
                        [[("\u2705 Confirm undo", "y:" + nonce),
                          ("Cancel", "n:" + nonce)]])
        if mid is None:
            return
        self.drop_pending_of(user)
        summary = "; ".join("{}: {} -> {}".format(k.id, o, n)
                            for k, o, n in changes)
        self.pending[nonce] = Pending(
            nonce, "config", user, chat_id, mid, back,
            {"op": "undo", "backup": newest, "base": ini.digest,
             "summary": "undo {} ({})".format(newest, summary)})
        self.audit.write(user, "config_requested",
                         detail=self.pending[nonce].data["summary"])

    def apply_config(self, p: Pending) -> None:
        """Sends the request to the root helper and reports the result."""
        user, data = p.user, p.data
        req_id = secrets.token_hex(8)
        request = {"id": req_id, "user": user.get("id"), "op": data["op"],
                   "base": data["base"]}
        for name in ("section", "key", "value", "backup", "list", "index",
                     "expected"):
            if name in data:
                request[name] = data[name]
        done = self.back_row(p.back)
        if self.cfg.dry_run:
            self.edit(p.chat_id, p.message_id,
                         "[dry-run] Would ask xlx_admin_apply for: "
                         "{}".format(esc(json.dumps(
                             {k: v for k, v in request.items()
                              if k != "base"}))), done)
            self.audit.write(user, p.kind + "_result", "dry-run",
                             data["summary"])
            return
        try:
            tmp = "{}.{}.tmp".format(self.cfg.apply_request, os.getpid())
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(request, fh)
            os.replace(tmp, self.cfg.apply_request)
        except OSError as exc:
            self.edit(p.chat_id, p.message_id,
                         "\u274C Cannot write the request: {}".format(
                             esc(exc)), done)
            self.audit.write(user, p.kind + "_result", "failed", str(exc))
            return
        result = self.wait_result(req_id)
        if result is None:
            self.edit(p.chat_id, p.message_id,
                         "\u274C No answer from the helper within {:.0f} s. "
                         "Is xlx_admin_apply.path enabled?".format(
                             self.cfg.apply_wait), done)
            self.audit.write(user, p.kind + "_result", "no_answer",
                             data["summary"])
            return
        if not result.get("ok"):
            self.edit(p.chat_id, p.message_id,
                         "\u274C Not written: {}".format(
                             esc(result.get("error", "?"))), done)
            self.audit.write(user, p.kind + "_result", "refused",
                             "{} ({})".format(data["summary"],
                                              result.get("error", "")))
            return
        if data["op"].startswith("list_"):
            self.report_list_result(p, result)
            return
        changes = result.get("changes", [])
        lines = ["\u2705 <b>xlxd.ini saved</b>"]
        for key_id, old, new in changes:
            lines.append("<code>{}</code>: {} \u2192 <b>{}</b>".format(
                esc(key_id), esc(old), esc(new)))
        if not changes:
            # e.g. a key commented out whose value already was the default
            lines.append("{} (the value in use does not change)".format(
                esc(data["summary"])))
        lines.append("Backup: <code>{}</code>".format(
            esc(result.get("backup", "?"))))
        live = [c[0] for c in changes
                if xlx_ini.KEY_BY_ID.get(c[0]) and
                xlx_ini.KEY_BY_ID[c[0]].live]
        rows = []
        if live:
            lines.append("\u23F3 xlxd re-reads the file within 3 min; I "
                         "will tell you when it does.")
            self.add_watch(ReloadWatch(
                p.chat_id, time.time() - 1,
                time.monotonic() + self.cfg.reload_watch, "xlxd.ini",
                r"Config: reloading",
                r"Config: (line \d+ ignored|.* changed to .*still using)",
                ", ".join(live) + " in use"))
        if result.get("restart"):
            lines.append("\U0001F504 <b>Restart needed</b> for the change "
                         "to take effect.")
            rows.append([("\U0001F504 Restart now", "a:restart:-:config")])
        target = ("c:s:" + data["section"] if data.get("section")
                  else "m:config")
        self.show_after(p.chat_id, p.message_id, target, "\n".join(lines),
                        rows)
        self.audit.write(user, p.kind + "_result", "ok", "{} backup={}".format(
            "; ".join("{}: {} -> {}".format(*c) for c in changes) or
            data["summary"], result.get("backup", "")))

    def wait_result(self, req_id: str) -> Optional[dict]:
        deadline = time.monotonic() + self.cfg.apply_wait
        while time.monotonic() < deadline and not self.stop:
            time.sleep(0.5)
            try:
                with open(self.cfg.apply_result, "r",
                          encoding="utf-8") as fh:
                    result = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(result, dict) and result.get("id") == req_id:
                return result
        return None

    def add_watch(self, watch: ReloadWatch) -> None:
        """One watch per chat and file; a newer change replaces it."""
        self.watches = [w for w in self.watches
                        if (w.chat_id, w.label) != (watch.chat_id,
                                                    watch.label)]
        self.watches.append(watch)

    def check_watches(self) -> None:
        """Reports when xlxd re-read a file after a change."""
        for w in list(self.watches):
            text = self.xlx.journal(0, since=w.since)
            lines = text.splitlines()
            idx = next((i for i, line in enumerate(lines)
                        if re.search(w.pattern, line)), None)
            if idx is not None:
                self.watches.remove(w)
                notes = [line for line in lines[idx:]
                         if w.notes and re.search(w.notes, line)]
                m = re.search(w.pattern, lines[idx])
                count = ", {} loaded".format(m.group(1)) \
                    if m and m.groups() else ""
                msg = "\U0001F501 xlxd re-read {}{}: {}.".format(
                    esc(w.label), count, esc(w.detail))
                if notes:
                    msg += "\n" + self.log_text("xlxd reported",
                                                "\n".join(notes[-10:]),
                                                limit=2500)
                else:
                    msg += "\nNo errors reported."
                self.tg.send(w.chat_id, msg)
            elif time.monotonic() >= w.deadline:
                self.watches.remove(w)
                self.tg.send(w.chat_id, "\u26A0\ufe0f xlxd did not report "
                             "re-reading {} in time. Check /logs.".format(
                                 esc(w.label)))

    # ---- lists ----------------------------------------------------------

    LIST_PAGE = 15

    def list_editable(self, name: str) -> bool:
        return xlx_lists.LISTS[name].policy_id in self.editable()

    def load_list(self, name: str):
        """(ListFile, None) or (None, error text)."""
        try:
            path = xlx_lists.path_of(name, self.cfg.lists_dir,
                                     self.cfg.ini_path)
        except xlx_lists.ListError as exc:
            return None, str(exc)
        try:
            return xlx_lists.ListFile.load(name, self.cfg.lists_dir,
                                           self.cfg.ini_path), None
        except PermissionError:
            return None, "Cannot read {} (permission denied).".format(path)
        except OSError as exc:
            return None, "Cannot read {}: {}".format(path, exc)

    def list_path(self, name: str) -> str:
        """Path shown on the list screens (from xlxd.ini)."""
        try:
            return xlx_lists.path_of(name, self.cfg.lists_dir,
                                     self.cfg.ini_path)
        except xlx_lists.ListError:
            return "(path not allowed, see below)"

    @staticmethod
    def list_crumbs(name: str, leaf: str = "") -> List[str]:
        crumbs = menu_path("lists") + [xlx_lists.LISTS[name].title]
        return crumbs + ([leaf] if leaf else [])

    def on_list_button(self, user: dict, chat_id: int,
                       message_id: Optional[int], rest: str,
                       waiting: Optional[AwaitInput] = None) -> None:
        parts = rest.split(":")
        op = parts[0]
        name = parts[1] if len(parts) > 1 else ""
        if name not in xlx_lists.LISTS:
            self.show_menu(chat_id, message_id, "lists")
            return

        def num(i, default=0):
            try:
                return int(parts[i])
            except (IndexError, ValueError):
                return default

        arg = parts[2] if len(parts) > 2 else ""
        if name == "terminal" and op == "p" and \
                arg in ("setup", "address", "modules"):
            self.terminal_ask(user, chat_id, message_id, arg,
                              "modules" if arg == "modules" else "address")
            return
        if name == "terminal" and op == "q":
            if waiting and waiting.option:
                self.terminal_value(user, chat_id, message_id, waiting, arg)
            else:
                self.show_terminal(chat_id, message_id)
            return
        if name == "terminal" and op == "x":
            self.preview_list_change(user, chat_id, message_id, name,
                                     "unpair")
            return
        if name == "terminal":
            self.show_terminal(chat_id, message_id)
            return
        if op == "v":
            self.show_list(chat_id, message_id, name, num(2))
        elif op == "a":
            self.ask_list_value(user, chat_id, message_id, name, -1)
        elif op == "s":
            self.pick_entry(chat_id, message_id, name,
                            parts[2] if len(parts) > 2 else "e", num(3))
        elif op == "e":
            self.ask_list_value(user, chat_id, message_id, name, num(2, -1))
        elif op == "r":
            self.preview_list_change(user, chat_id, message_id, name,
                                     "remove", "", num(2, -1))
        elif op == "u":
            self.preview_list_undo(user, chat_id, message_id, name)
        else:
            self.show_list(chat_id, message_id, name, 0)

    @classmethod
    def page_buttons(cls, total: int, page: int, data: str) -> list:
        """◀️ / ▶️ row; data has a {} for the page number."""
        pages = max(1, (total + cls.LIST_PAGE - 1) // cls.LIST_PAGE)
        row = []
        if page > 0:
            row.append(("\u25C0\ufe0f", data.format(page - 1)))
        if pages > 1:
            row.append(("{}/{}".format(page + 1, pages), data.format(page)))
        if page < pages - 1:
            row.append(("\u25B6\ufe0f", data.format(page + 1)))
        return [row] if row else []

    def show_list(self, chat_id: int, message_id: Optional[int], name: str,
                  page: int = 0, prefix: str = "",
                  extra: Optional[list] = None) -> None:
        ldef = xlx_lists.LISTS[name]
        lf, err = self.load_list(name)
        lines = [self.header(self.list_crumbs(name)), esc(ldef.help),
                 "<code>{}</code>".format(esc(self.list_path(name)))]
        if err:
            self.show(chat_id, message_id, "\n".join(lines + [esc(err)]),
                      self.back_row("m:lists"))
            return
        total = len(lf.entries)
        pages = max(1, (total + self.LIST_PAGE - 1) // self.LIST_PAGE)
        page = max(0, min(page, pages - 1))
        lines.append("")
        if lf.missing:
            lines.append("<i>(the file does not exist yet; the first entry "
                         "added creates it)</i>")
        elif not total:
            lines.append("<i>(no entries)</i>")
        start = page * self.LIST_PAGE
        for i, e in enumerate(lf.entries[start:start + self.LIST_PAGE],
                              start=start + 1):
            warn = lf.problems(e)
            lines.append("{}. <code>{}</code>{}".format(
                i, esc(e.text),
                "\n    \u26A0\ufe0f " + esc(warn) if warn else ""))
        lines.append("\n{} {}".format(
            plural(total, "entry", "entries"),
            "\u00b7 applies within {} s, no restart".format(ldef.reload)))
        rows = []
        if self.list_editable(name):
            row = [("\u2795 Add", "l:a:" + name)]
            if total:
                row += [("{} Edit".format(EDIT),
                         "l:s:{}:e:{}".format(name, page)),
                        ("\u2796 Remove", "l:s:{}:r:{}".format(name, page))]
            rows.append(row)
            rows.append([("\u21A9\ufe0f Undo last change", "l:u:" + name)])
        else:
            lines.append("{} Read-only from Telegram, see xlx_admin_keys on "
                         "the server.".format(LOCK))
        rows += self.page_buttons(total, page, "l:v:" + name + ":{}")
        rows += self.back_row("m:lists",
                              refresh="l:v:{}:{}".format(name, page))
        self.show(chat_id, message_id, prefix + "\n".join(lines),
                  (extra or []) + rows)

    def show_terminal(self, chat_id: int, message_id: Optional[int],
                      prefix: str = "", extra: Optional[list] = None) -> None:
        """xlxd.terminal: address + modules, always as a pair."""
        name = "terminal"
        ldef = xlx_lists.LISTS[name]
        lf, err = self.load_list(name)
        lines = [self.header(self.list_crumbs(name)), esc(ldef.help),
                 "<code>{}</code>".format(esc(self.list_path(name))), ""]
        if err:
            self.show(chat_id, message_id, "\n".join(lines + [esc(err)]),
                      self.back_row("m:lists"))
            return
        values = {o: lf.option_value(o) for o in xlx_lists.TERMINAL_OPTIONS}
        for option, (title, _desc, default) in \
                xlx_lists.TERMINAL_OPTIONS.items():
            if values[option] is None:
                lines.append("<b>{}</b>: <i>not set (xlxd default: {})</i>"
                             .format(title, esc(default)))
            else:
                lines.append("<b>{}</b>: <code>{}</code>".format(
                    title, esc(values[option])))
            if len(lf.option_lines(option)) > 1:
                lines.append("    \u26A0\ufe0f {} lines, xlxd uses the last; "
                             "saving keeps one".format(
                                 len(lf.option_lines(option))))
        both = all(v is not None for v in values.values())
        none = all(v is None for v in values.values())
        if not both and not none:
            lines.append("\n\u26A0\ufe0f Only one option is set: address and "
                         "modules go together. Set both or remove it.")
        lines.append("\nApplies within {} s, no restart.".format(
            ldef.reload))
        rows = []
        if self.list_editable(name):
            if both:
                rows.append([("{} Address".format(EDIT),
                              "l:p:terminal:address"),
                             ("{} Modules".format(EDIT),
                              "l:p:terminal:modules")])
            else:
                rows.append([("\u2795 Set address and modules",
                              "l:p:terminal:setup")])
            if not none:
                rows.append([("\u2796 Remove both", "l:x:terminal")])
            rows.append([("\u21A9\ufe0f Undo last change", "l:u:" + name)])
        else:
            lines.append("{} Read-only from Telegram, see xlx_admin_keys on "
                         "the server.".format(LOCK))
        rows += self.back_row("m:lists", refresh="l:v:{}:0".format(name))
        self.show(chat_id, message_id, prefix + "\n".join(lines),
                  (extra or []) + rows)

    def reflector_ip(self) -> Optional[str]:
        """LISTEN_IP of xlxd.ini when it is a real address (not 0.0.0.0)."""
        ini, _err = self.load_ini()
        if ini is None:
            return None
        ip = ini.value(xlx_ini.KEY_BY_ID["REFLECTOR.LISTEN_IP"])
        return ip if ip and ip != "0.0.0.0" else None

    def terminal_ask(self, user: dict, chat_id: int,
                     message_id: Optional[int], mode: str, step: str,
                     pair_address: str = "") -> None:
        """Asks one terminal value. mode setup = address then modules;
        mode address / modules = change one value, keep the other."""
        name = "terminal"
        if not self.list_editable(name):
            self.show_terminal(chat_id, message_id)
            return
        lf, err = self.load_list(name)
        if err:
            self.show_terminal(chat_id, message_id)
            return
        title, desc, default = xlx_lists.TERMINAL_OPTIONS[step]
        current = lf.option_value(step)
        self.awaiting[user["id"]] = AwaitInput(
            chat_id, message_id, time.monotonic() + self.cfg.input_timeout,
            list_name=name, option=step, mode=mode,
            pair_address=pair_address)
        leaf = "Set address and modules" if mode == "setup" else title
        lines = [self.header(self.list_crumbs(name, leaf))]
        if mode == "setup":
            lines.append("<b>Step {} of 2: {}</b>".format(
                1 if step == "address" else 2, title.lower()))
            if pair_address:
                lines.append("Address: <code>{}</code>".format(
                    esc(pair_address)))
        lines.append("Now: {}".format(
            "<code>{}</code>".format(esc(current)) if current
            else "<i>not set</i>"))
        lines.append("{} Send only the value: {}. The line is written as "
                     "<code>{} &lt;value&gt;</code>.".format(
                         EDIT, esc(desc), step))
        lines.append("Waiting {:.0f} s. /cancel to stop.".format(
            self.cfg.input_timeout))
        rows = []
        if step == "address":
            ip = self.reflector_ip()
            if ip and ip != current:
                rows.append([("Reflector IP {}".format(ip),
                              "l:q:terminal:" + ip)])
        else:
            if current != "*":
                rows.append([("* (all modules)", "l:q:terminal:*")])
        if mode == "setup" and current and \
                not (step == "modules" and current == "*"):
            rows.append([("Keep {}".format(current),
                          "l:q:terminal:" + current)])
        rows.append([("Cancel", "l:v:{}:0".format(name))])
        self.show(chat_id, message_id, "\n".join(lines), rows)

    def terminal_value(self, user: dict, chat_id: int,
                       message_id: Optional[int], w: AwaitInput,
                       value: str) -> None:
        """One terminal value received (typed or from a button)."""
        name = "terminal"
        value = value.strip()
        try:
            norm = xlx_lists.normalize(name, "{} {}".format(w.option, value))
        except xlx_lists.ListError as exc:
            self.show(chat_id, message_id, "{}\n\u274C {}".format(
                self.header(self.list_crumbs(name)), esc(exc)),
                [[("{} Type again".format(EDIT),
                   "l:p:terminal:" + w.mode)]] +
                self.back_row("l:v:terminal:0"))
            return
        value = norm.split(" ", 1)[1]
        lf, err = self.load_list(name)
        if err:
            self.show_terminal(chat_id, message_id)
            return
        if w.mode == "setup" and w.option == "address":
            self.terminal_ask(user, chat_id, message_id, "setup", "modules",
                              pair_address=value)
            return
        if w.mode == "setup":
            address, modules = w.pair_address, value
        elif w.option == "address":
            address, modules = value, lf.option_value("modules") or "*"
        else:
            address, modules = lf.option_value("address") or "", value
        self.preview_list_change(user, chat_id, message_id, name, "pair",
                                 "{} {}".format(address, modules),
                                 option=w.mode)

    def pick_entry(self, chat_id: int, message_id: Optional[int], name: str,
                   mode: str, page: int = 0) -> None:
        lf, err = self.load_list(name)
        if err or not self.list_editable(name):
            self.show_list(chat_id, message_id, name, page)
            return
        what = "edit" if mode == "e" else "remove"
        total = len(lf.entries)
        pages = max(1, (total + self.LIST_PAGE - 1) // self.LIST_PAGE)
        page = max(0, min(page, pages - 1))
        start = page * self.LIST_PAGE
        rows = []
        for i, e in enumerate(lf.entries[start:start + self.LIST_PAGE],
                              start=start):
            label = e.text if len(e.text) <= 40 else e.text[:39] + "\u2026"
            rows.append([("{}. {}".format(i + 1, label),
                          "l:{}:{}:{}".format("e" if mode == "e" else "r",
                                              name, i))])
        rows += self.page_buttons(total, page,
                                  "l:s:" + name + ":" + mode + ":{}")
        rows += self.back_row("l:v:{}:{}".format(name, page))
        self.show(chat_id, message_id, "{}\nWhich entry do you want to "
                  "{}?".format(self.header(self.list_crumbs(
                      name, what.capitalize())), what), rows)

    def ask_list_value(self, user: dict, chat_id: int,
                       message_id: Optional[int], name: str,
                       index: int) -> None:
        ldef = xlx_lists.LISTS[name]
        if not self.list_editable(name):
            self.show_list(chat_id, message_id, name)
            return
        expected = ""
        if index >= 0:
            lf, err = self.load_list(name)
            if err or index >= len(lf.entries):
                self.show_list(chat_id, message_id, name)
                return
            expected = lf.entries[index].text
        self.awaiting[user["id"]] = AwaitInput(
            chat_id, message_id, time.monotonic() + self.cfg.input_timeout,
            list_name=name, index=index, expected=expected)
        lines = [self.header(self.list_crumbs(
            name, "Add" if index < 0 else "Edit"))]
        if index >= 0:
            lines.append("Entry {} now: <code>{}</code>".format(
                index + 1, esc(expected)))
            lines.append("{} Send the new entry as a message (tap the entry "
                         "above to copy it).".format(EDIT))
        else:
            lines.append("{} Send the new entry as a message.".format(EDIT))
        lines.append("Format: <code>{}</code>".format(esc(ldef.fmt)))
        lines.append("Waiting {:.0f} s. /cancel to stop.".format(
            self.cfg.input_timeout))
        self.show(chat_id, message_id, "\n".join(lines),
                  [[("Cancel", "l:v:{}:0".format(name))]])

    def preview_list_change(self, user: dict, chat_id: int,
                            message_id: Optional[int], name: str, op: str,
                            value: str = "", index: int = -1,
                            expected: Optional[str] = None,
                            option: str = "") -> None:
        ldef = xlx_lists.LISTS[name]
        back = "l:v:{}:0".format(name)
        verb = {"add": "Add", "edit": "Edit", "remove": "Remove",
                "pair": "Set", "unpair": "Remove"}[op]
        # option = terminal flow (setup, address, modules), for Type again
        crumbs = self.list_crumbs(name, "{} address and modules".format(verb)
                                  if op in ("pair", "unpair") else verb)
        if not self.list_editable(name):
            self.show(chat_id, message_id, "{}\n{} The {} is read-only from "
                      "Telegram.".format(self.header(crumbs), LOCK,
                                         ldef.title.lower()),
                      self.back_row(back))
            return
        lf, err = self.load_list(name)
        if err:
            self.show(chat_id, message_id, self.header(crumbs) + "\n" +
                      esc(err), self.back_row(back))
            return
        if expected is None and 0 <= index < len(lf.entries):
            expected = lf.entries[index].text
        try:
            _text, removed, added = xlx_lists.plan(lf, op, value, index,
                                                   expected)
        except xlx_lists.ListError as exc:
            rows = []
            if op == "pair":
                rows.append([("{} Type again".format(EDIT),
                              "l:p:terminal:{}".format(option or "setup"))])
            elif op in ("add", "edit"):
                rows.append([("{} Type again".format(EDIT),
                              "l:{}:{}{}".format(
                                  "a" if op == "add" else "e", name,
                                  "" if op == "add" else ":{}".format(index)))])
            self.show(chat_id, message_id, "{}\n\u274C {}".format(
                self.header(crumbs), esc(exc)), rows + self.back_row(back))
            return
        diff = ["- " + r for r in removed] + ["+ " + a for a in added]
        if op == "pair":
            question = "Set address {} and modules {}?".format(
                *value.split()[:2])
        elif op == "unpair":
            question = "Remove both terminal options?"
        else:
            question = "{} {} the {}?".format(
                verb, "entry {} of".format(index + 1) if op != "add"
                else "to", ldef.title.lower())
        lines = [self.header(crumbs),
                 "\u26A0\ufe0f <b>{}</b>".format(esc(question)),
                 "<pre>{}</pre>".format(esc("\n".join(diff)))]
        for w in xlx_lists.warnings(name, lf, removed, added):
            lines.append("\u2757 " + esc(w))
        if op == "unpair":
            lines.append("Without them xlxd uses: address = {}, modules = {}."
                         .format(*[esc(d) for _t, _d, d in
                                   xlx_lists.TERMINAL_OPTIONS.values()]))
        lines.append("xlxd re-reads the {} within {} s, no restart. A "
                     "backup is made first. This button expires in {:.0f} s."
                     .format("file" if op in ("pair", "unpair") else "list",
                             ldef.reload, self.cfg.confirm_timeout))
        nonce = secrets.token_hex(8)
        mid = self.show(chat_id, message_id, "\n".join(lines),
                        [[("\u2705 Confirm", "y:" + nonce),
                          ("Cancel", "n:" + nonce)]])
        if mid is None:
            return
        self.drop_pending_of(user)
        data = {"op": "list_" + op, "list": name, "base": lf.digest,
                "summary": "{} {}: {}".format(
                    name, op, "; ".join(diff))}
        if op in ("add", "edit"):
            data["value"] = added[0]
        if op == "pair":
            data["value"] = value
        if op in ("edit", "remove"):
            data["index"] = index
            data["expected"] = expected
        self.pending[nonce] = Pending(nonce, "list", user, chat_id, mid,
                                      back, data)
        self.audit.write(user, "list_requested", detail=data["summary"])

    def preview_list_undo(self, user: dict, chat_id: int,
                          message_id: Optional[int], name: str) -> None:
        ldef = xlx_lists.LISTS[name]
        back = "l:v:{}:0".format(name)
        crumbs = self.list_crumbs(name, "Undo")
        lf, err = self.load_list(name)
        if not self.list_editable(name):
            err = err or "The {} is read-only from Telegram.".format(
                ldef.title.lower())
        newest = None
        if not err:
            regex = re.compile(r"{}\.\d{{8}}-\d{{6}}(?:-\d+)?".format(
                re.escape(ldef.filename)))
            try:
                names = sorted((n for n in os.listdir(self.cfg.backup_dir)
                                if regex.fullmatch(n)), reverse=True)
                newest = names[0] if names else None
            except OSError as exc:
                err = "Cannot list {}: {}".format(self.cfg.backup_dir, exc)
        if err or newest is None:
            self.show(chat_id, message_id, "{}\n{}".format(
                self.header(crumbs),
                esc(err or "No change made by the bot to undo.")),
                self.back_row(back))
            return
        try:
            with open(os.path.join(self.cfg.backup_dir, newest), "rb") as fh:
                old = xlx_lists.ListFile(name, fh.read().decode(
                    "utf-8", errors="replace"))
        except OSError as exc:
            self.show(chat_id, message_id, "{}\nCannot read {}: {}".format(
                self.header(crumbs), esc(newest), esc(exc)),
                self.back_row(back))
            return
        removed, added = xlx_lists.diff_entries(lf, old)
        stamp = re.search(r"(\d{8})-(\d{6})", newest).groups()
        lines = [self.header(crumbs),
                 "Backup made before the last change, {}-{}-{} {}:{}:{}"
                 .format(stamp[0][:4], stamp[0][4:6], stamp[0][6:],
                         stamp[1][:2], stamp[1][2:4], stamp[1][4:])]
        if old.text == lf.text:
            lines.append("It is the same as the list now: nothing to undo.")
            self.show(chat_id, message_id, "\n".join(lines),
                      self.back_row(back))
            return
        diff = ["- " + r for r in removed] + ["+ " + a for a in added]
        lines.append("\u26A0\ufe0f <b>Restore it?</b>")
        lines.append("<pre>{}</pre>".format(esc("\n".join(diff) or
                                                "(only comments differ)")))
        for w in xlx_lists.warnings(name, lf, removed, added):
            lines.append("\u2757 " + esc(w))
        lines.append("The list now is backed up first. This button expires "
                     "in {:.0f} s.".format(self.cfg.confirm_timeout))
        nonce = secrets.token_hex(8)
        mid = self.show(chat_id, message_id, "\n".join(lines),
                        [[("\u2705 Confirm undo", "y:" + nonce),
                          ("Cancel", "n:" + nonce)]])
        if mid is None:
            return
        self.drop_pending_of(user)
        data = {"op": "list_undo", "list": name, "backup": newest,
                "base": lf.digest,
                "summary": "{} undo {}: {}".format(name, newest,
                                                   "; ".join(diff))}
        self.pending[nonce] = Pending(nonce, "list", user, chat_id, mid,
                                      back, data)
        self.audit.write(user, "list_requested", detail=data["summary"])

    def report_list_result(self, p: Pending, result: dict) -> None:
        name = p.data["list"]
        ldef = xlx_lists.LISTS[name]
        diff = ["- " + r for r in result.get("removed", [])] + \
            ["+ " + a for a in result.get("added", [])]
        lines = ["\u2705 <b>{} saved</b>".format(esc(ldef.filename)),
                 "<pre>{}</pre>".format(esc("\n".join(diff) or
                                            "(only comments changed)")),
                 "Backup: <code>{}</code>".format(
                     esc(result.get("backup", "?"))),
                 "\u23F3 xlxd re-reads it within {} s; I will tell you when "
                 "it does.".format(ldef.reload)]
        self.add_watch(ReloadWatch(
            p.chat_id, time.time() - 1,
            time.monotonic() + max(3 * ldef.reload, 60),
            "the " + ldef.title.lower(),
            ldef.log_re if name == "terminal" else
            r"Gatekeeper loaded (\d+) lines from \S*" +
            re.escape(os.path.basename(self.list_path(name))),
            r"Gatekeeper: .*(skipping|invalid)" if name == "interlink"
            else "", "new options in use" if name == "terminal"
            else "new list in use"))
        self.show_after(p.chat_id, p.message_id, p.back, "\n".join(lines))
        self.audit.write(p.user, "list_result", "ok", "{} backup={}".format(
            p.data["summary"], result.get("backup", "")))

    # ---- server ---------------------------------------------------------

    @staticmethod
    def boot_id() -> str:
        try:
            with open("/proc/sys/kernel/random/boot_id") as fh:
                return fh.read().strip()
        except OSError:
            return ""

    @staticmethod
    def system_uptime() -> Optional[float]:
        try:
            with open("/proc/uptime") as fh:
                return float(fh.read().split()[0])
        except (OSError, ValueError, IndexError):
            return None

    def render_server(self, back: Optional[str] = None) -> str:
        host = socket.gethostname()
        lines = [self.header(self.crumbs(back, "Server status"),
                             time.strftime("%H:%M:%S")),
                 "\U0001F5A5 <b>{}</b>".format(esc(host))]
        up = self.system_uptime()
        if up is not None:
            booted = time.strftime("%Y-%m-%d %H:%M",
                                   time.localtime(time.time() - up))
            lines.append("Up {} \u00b7 booted {}".format(
                human_duration(up), booted))
        try:
            load = os.getloadavg()
            lines.append("Load {:.2f} {:.2f} {:.2f} \u00b7 {} CPU".format(
                load[0], load[1], load[2], os.cpu_count() or "?"))
        except OSError:
            pass
        try:
            info = {}
            with open("/proc/meminfo") as fh:
                for line in fh:
                    name, _, rest = line.partition(":")
                    info[name] = int(rest.split()[0]) * 1024
            total, avail = info["MemTotal"], info["MemAvailable"]
            lines.append("Memory {:.0f} of {:.0f} MiB used ({:.0f}%)".format(
                (total - avail) / 2**20, total / 2**20,
                100.0 * (total - avail) / total))
        except (OSError, KeyError, ValueError, ZeroDivisionError):
            pass
        try:
            du = shutil.disk_usage("/")
            lines.append("Disk / {:.1f} of {:.1f} GiB used ({:.0f}%)".format(
                du.used / 2**30, du.total / 2**30, 100.0 * du.used / du.total))
        except (OSError, ZeroDivisionError):
            pass
        st = self.xlx.unit_state()
        xml = self.xlx.xml_summary()
        lines.append("{} {} {}{}".format(
            "\U0001F7E2" if st.get("ActiveState") == "active"
            else "\U0001F534", esc(self.cfg.service),
            esc(st.get("ActiveState", "?")),
            " \u00b7 {} \u00b7 {}".format(
                plural(xml["nodes"], "node", "nodes"),
                plural(xml["peers"], "link", "links")) if xml else ""))
        return "\n".join(lines)

    def reboot_allowed(self) -> bool:
        return "SYSTEM.REBOOT" in self.editable()

    def start_reboot(self, user: dict, chat_id: int,
                     message_id: Optional[int], back: str) -> None:
        host = socket.gethostname()
        crumbs = menu_path("server") + ["Reboot"]
        if not self.reboot_allowed():
            self.show(chat_id, message_id, "{}\n{} Reboot is locked, see "
                      "xlx_admin_keys on the server.".format(
                          self.header(crumbs), LOCK), self.back_row(back))
            return
        if self.reboot_wait:
            self.show(chat_id, message_id, "{}\nA reboot was already asked "
                      "and is in progress.".format(self.header(crumbs)),
                      self.back_row(back))
            return
        xml = self.xlx.xml_summary()
        up = self.system_uptime()
        lines = [self.header(crumbs),
                 "\u26A0\ufe0f <b>Reboot the server {}?</b>".format(esc(host)),
                 "Up {}.".format(human_duration(up)) if up is not None
                 else "",
                 "Everything stops: the reflector ({}), the monitor bot and "
                 "this bot, until the server is back.".format(
                     "{} and {} will be disconnected".format(
                         plural(xml["nodes"], "node", "nodes"),
                         plural(xml["peers"], "link", "links"))
                     if xml else "connected stations will be disconnected"),
                 "If the server does not come back, Telegram and SSH are "
                 "lost until it is fixed at the provider.",
                 "Step 1 of 2. This button expires in {:.0f} s.".format(
                     self.cfg.confirm_timeout)]
        nonce = secrets.token_hex(8)
        mid = self.show(chat_id, message_id,
                        "\n".join(line for line in lines if line),
                        [[("\u2705 Confirm reboot", "y:" + nonce),
                          ("Cancel", "n:" + nonce)]])
        if mid is None:
            return
        self.drop_pending_of(user)
        self.pending[nonce] = Pending(nonce, "reboot", user, chat_id, mid,
                                      back, {"summary": "reboot " + host})
        self.audit.write(user, "reboot_requested", detail=host)

    def ask_reboot_name(self, user: dict, p: Pending) -> None:
        host = socket.gethostname()
        self.awaiting[user["id"]] = AwaitInput(
            p.chat_id, p.message_id,
            time.monotonic() + self.cfg.confirm_timeout, mode="reboot")
        self.edit(p.chat_id, p.message_id,
                     "{}\n\U0001F510 <b>Step 2 of 2</b>: send the server "
                     "name <code>{}</code> as a message to reboot.\nAnything "
                     "else, /cancel or {:.0f} s without an answer stops."
                     .format(self.header(menu_path("server") + ["Reboot"]),
                             esc(host), self.cfg.confirm_timeout),
                     self.back_row(p.back))

    def reboot_second_factor(self, user: dict, chat_id: int,
                             w: AwaitInput, text: str) -> None:
        host = socket.gethostname()
        back = self.back_row("m:server")
        if time.monotonic() >= w.expires or text.strip() != host:
            why = ("too late" if time.monotonic() >= w.expires
                   else "the name does not match")
            self.edit(w.chat_id, w.message_id,
                         "Reboot not done: {}.".format(why), back)
            self.audit.write(user, "reboot_cancelled", detail=why)
            return
        self.edit(w.chat_id, w.message_id,
                     "\U0001F501 Rebooting <b>{}</b>\u2026 I will tell you "
                     "when it is back.".format(esc(host)))
        self.audit.write(user, "reboot_confirmed", detail=host)
        self.do_reboot(user, chat_id, w.message_id)

    def do_reboot(self, user: dict, chat_id: int, message_id: int) -> None:
        state = {"user": user.get("id"), "username": user.get("username"),
                 "chat": chat_id, "asked": time.time(),
                 "boot_id": self.boot_id()}
        if self.cfg.dry_run:
            self.edit(chat_id, message_id, "[dry-run] Would write {} and "
                         "{}; the root unit would reboot the server.".format(
                             esc(self.cfg.reboot_state),
                             esc(self.cfg.reboot_request)),
                         self.back_row("m:server"))
            self.audit.write(user, "reboot_result", "dry-run")
            return
        try:
            for path, payload in ((self.cfg.reboot_state, state),
                                  (self.cfg.reboot_request,
                                   {"user": user.get("id"),
                                    "time": int(time.time())})):
                tmp = "{}.{}.tmp".format(path, os.getpid())
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
        except OSError as exc:
            self.edit(chat_id, message_id, "\u274C Cannot write the reboot "
                         "request: {}".format(esc(exc)),
                         self.back_row("m:server"))
            self.audit.write(user, "reboot_result", "failed", str(exc))
            return
        self.reboot_wait = {"chat": chat_id, "user": user,
                            "deadline": time.monotonic() + 180}

    def check_reboot_wait(self) -> None:
        """Still running 3 min after a reboot request: it did not happen."""
        w = self.reboot_wait
        if not w or time.monotonic() < w["deadline"]:
            return
        self.reboot_wait = None
        self._drop_reboot_state()
        refused = os.path.exists(self.cfg.reboot_request)
        self.tg.send(w["chat"], "\u274C The server did not reboot within 3 "
                     "min. {}".format(
                         "Is xlx_admin_reboot.path enabled?" if refused else
                         "Check journalctl -u xlx_admin_reboot.service "
                         "(locked in xlx_admin_keys?)."))
        self.audit.write(w["user"], "reboot_result", "no_reboot")
        try:
            os.unlink(self.cfg.reboot_request)
        except OSError:
            pass

    def _drop_reboot_state(self) -> None:
        try:
            os.unlink(self.cfg.reboot_state)
        except OSError:
            pass

    def check_reboot_state(self) -> None:
        """At start-up: report a reboot asked before this boot."""
        try:
            with open(self.cfg.reboot_state, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            return
        chat = state.get("chat")
        user = {"id": state.get("user"), "username": state.get("username")}
        if not isinstance(chat, int) or chat not in self.cfg.admins:
            self._drop_reboot_state()
            return
        if state.get("boot_id") and state.get("boot_id") == self.boot_id():
            # same boot: the bot was only restarted; keep waiting a bit
            age = time.time() - float(state.get("asked", 0))
            if age < 180:
                self.reboot_wait = {"chat": chat, "user": user,
                                    "deadline": time.monotonic() + 180 - age}
            else:
                self._drop_reboot_state()
                self.show_after(chat, None, "m:main",
                                "\u274C The reboot asked {} ago did not "
                                "happen.".format(human_duration(age)))
                self.audit.write(user, "reboot_result", "no_reboot")
            return
        self._drop_reboot_state()
        # give xlxd up to 90 s to come up after the boot
        deadline = time.monotonic() + 90
        st = self.xlx.unit_state()
        while (st.get("ActiveState") != "active" and
               time.monotonic() < deadline and not self.stop):
            time.sleep(3)
            st = self.xlx.unit_state()
        took = time.time() - float(state.get("asked", time.time()))
        up = self.system_uptime()
        ok = st.get("ActiveState") == "active"
        # with the main menu below, ready to go on
        self.show_after(chat, None, "m:main",
                        "{} <b>{}</b> is back after {} (up {}).\n{} {} {}"
                        .format("\u2705" if ok else "\u26A0\ufe0f",
                                esc(socket.gethostname()),
                                human_duration(took), human_duration(up or 0),
                                "\U0001F7E2" if ok else "\U0001F534",
                                esc(self.cfg.service),
                                esc(st.get("ActiveState", "?"))))
        self.audit.write(user, "reboot_result", "ok" if ok else "xlxd_down",
                         "back after {}".format(human_duration(took)))

    # ---- apt ------------------------------------------------------------

    APT_LIST_CHARS = 2600

    def apt_allowed(self, op: str) -> bool:
        return ("SYSTEM.APT_" + op.upper()) in self.editable()

    def apt_blocked(self, chat_id: int, message_id: Optional[int],
                    op: str, crumbs: List[str]) -> bool:
        """Shows why apt cannot run now; True = stop."""
        why = ""
        if not self.apt_allowed(op):
            why = "{} apt {} is locked, see xlx_admin_keys on the server." \
                .format(LOCK, "update" if op == "update" else "full-upgrade")
        elif self.apt_job:
            why = "\u23F3 An apt {} is already running.".format(
                self.apt_job["op"])
        if why:
            self.show(chat_id, message_id, "{}\n{}".format(
                self.header(crumbs), why), self.back_row("m:server"))
            return True
        return False

    @staticmethod
    def lists_age_text() -> str:
        age = xlx_apt.lists_age()
        return ("Package lists downloaded {} ago.".format(human_duration(age))
                if age >= 0 else "")

    def format_plan(self, plan) -> str:
        """Removals first; cut to fit in one message."""
        out = []
        for action, title in (("remove", "\u26A0\ufe0f REMOVED"),
                              ("upgrade", "Upgraded"),
                              ("install", "New")):
            items = [c for c in plan if c.action == action]
            if not items:
                continue
            out.append("{} ({}):".format(title, len(items)))
            out += ["  " + c.line() for c in items]
        text = "\n".join(out)
        if len(text) > self.APT_LIST_CHARS:
            cut = text[:self.APT_LIST_CHARS].rsplit("\n", 1)[0]
            more = text[len(cut):].count("\n")
            text = cut + "\n  \u2026 +{} more lines".format(more)
        return text

    def start_apt_update(self, user: dict, chat_id: int,
                         message_id: Optional[int]) -> None:
        crumbs = menu_path("server") + ["apt update"]
        if self.apt_blocked(chat_id, message_id, "update", crumbs):
            return
        lines = [self.header(crumbs),
                 "\U0001F504 <b>Run apt-get update?</b>",
                 "Downloads the package lists; nothing is installed. Then I "
                 "show what can be upgraded.",
                 esc(self.lists_age_text()),
                 "This button expires in {:.0f} s.".format(
                     self.cfg.confirm_timeout)]
        nonce = secrets.token_hex(8)
        mid = self.show(chat_id, message_id,
                        "\n".join(line for line in lines if line),
                        [[("\u2705 Confirm", "y:" + nonce),
                          ("Cancel", "n:" + nonce)]])
        if mid is None:
            return
        self.drop_pending_of(user)
        self.pending[nonce] = Pending(nonce, "apt", user, chat_id, mid,
                                      "m:server", {"op": "update",
                                                   "summary": "apt update"})
        self.audit.write(user, "apt_requested", detail="update")

    def preview_apt_upgrade(self, user: dict, chat_id: int,
                            message_id: Optional[int]) -> None:
        crumbs = menu_path("server") + ["apt full-upgrade"]
        if self.apt_blocked(chat_id, message_id, "upgrade", crumbs):
            return
        ok, plan, out = xlx_apt.simulate()
        head = [self.header(crumbs), esc(self.lists_age_text())]
        if not ok:
            self.show(chat_id, message_id, "\n".join(head + [
                "\u274C The simulation failed:",
                "<pre>{}</pre>".format(esc("\n".join(
                    out.splitlines()[-8:])))]), self.back_row("m:server"))
            return
        if not plan:
            self.show(chat_id, message_id, "\n".join(head + [
                "\u2705 Nothing to upgrade.",
                "Run apt update first to check for new versions."]),
                [[("\U0001F504 apt update", "a:aptupdate:-:server")]] +
                self.back_row("m:server"))
            return
        lines = head + [
            "\u2B06\ufe0f <b>Run apt-get full-upgrade?</b>",
            esc(xlx_apt.summary(plan)),
            "<pre>{}</pre>".format(esc(self.format_plan(plan)))]
        if any(c.action == "remove" for c in plan):
            lines.append("\u2757 Packages will be REMOVED, check the list.")
        lines.append("Services may be restarted by the upgrade (xlxd too: "
                     "stations drop for a moment). Your config files are "
                     "kept. Before installing, the list is checked again "
                     "and the upgrade stops if it changed.")
        lines.append("This button expires in {:.0f} s.".format(
            self.cfg.confirm_timeout))
        nonce = secrets.token_hex(8)
        mid = self.show(chat_id, message_id,
                        "\n".join(line for line in lines if line),
                        [[("\u2705 Confirm upgrade", "y:" + nonce),
                          ("Cancel", "n:" + nonce)]])
        if mid is None:
            return
        self.drop_pending_of(user)
        self.pending[nonce] = Pending(
            nonce, "apt", user, chat_id, mid, "m:server",
            {"op": "upgrade", "plan": xlx_apt.plan_hash(plan),
             "summary": "apt full-upgrade: " + xlx_apt.summary(plan)})
        self.audit.write(user, "apt_requested",
                         detail="full-upgrade: " + xlx_apt.summary(plan))

    def start_apt_job(self, user: dict, p: Pending) -> None:
        op = p.data["op"]
        name = "apt-get update" if op == "update" else "apt-get full-upgrade"
        job = {"id": secrets.token_hex(8), "op": op, "chat": p.chat_id,
               "message_id": p.message_id, "user": user,
               "started": time.time()}
        if self.cfg.dry_run:
            self.edit(p.chat_id, p.message_id, "[dry-run] Would ask the root "
                      "unit for {}.".format(name), self.back_row("m:server"))
            self.audit.write(user, "apt_result", "dry-run", op)
            return
        request = {"id": job["id"], "op": op, "user": user.get("id")}
        if op == "upgrade":
            request["plan"] = p.data["plan"]
        try:
            for path, payload in ((self.cfg.apt_state, job),
                                  (self.cfg.apt_request, request)):
                tmp = "{}.{}.tmp".format(path, os.getpid())
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                os.replace(tmp, path)
        except OSError as exc:
            self.edit(p.chat_id, p.message_id, "\u274C Cannot write the "
                      "request: {}".format(esc(exc)),
                      self.back_row("m:server"))
            self.audit.write(user, "apt_result", "failed", str(exc))
            return
        job["deadline"] = time.monotonic() + (900 if op == "update"
                                              else 4200)
        job["last_edit"] = 0.0
        self.apt_job = job
        self.edit(p.chat_id, p.message_id, "\u23F3 <b>{}</b> started\u2026"
                  .format(name))

    def check_apt_state(self) -> None:
        """At start-up: carry on with an apt job asked before a restart."""
        try:
            with open(self.cfg.apt_state, encoding="utf-8") as fh:
                job = json.load(fh)
        except (OSError, ValueError):
            return
        if job.get("chat") not in self.cfg.admins:
            self._drop_apt_state()
            return
        job["deadline"] = time.monotonic() + 4200
        job["last_edit"] = 0.0
        self.apt_job = job

    def _drop_apt_state(self) -> None:
        try:
            os.unlink(self.cfg.apt_state)
        except OSError:
            pass

    def check_apt_job(self) -> None:
        job = self.apt_job
        if not job:
            return
        name = "apt-get update" if job["op"] == "update" \
            else "apt-get full-upgrade"
        try:
            with open(self.cfg.apt_result, encoding="utf-8") as fh:
                result = json.load(fh)
        except (OSError, ValueError):
            result = None
        if isinstance(result, dict) and result.get("id") == job["id"]:
            self.finish_apt_job(job, result)
            return
        elapsed = time.time() - job["started"]
        if elapsed > 30 and os.path.exists(self.cfg.apt_request):
            self.apt_job = None
            self._drop_apt_state()
            try:
                os.unlink(self.cfg.apt_request)
            except OSError:
                pass
            self.show(job["chat"], job["message_id"], "\u274C {} did not "
                      "start. Is xlx_admin_apt.path enabled?".format(name),
                      self.back_row("m:server"))
            self.audit.write(job["user"], "apt_result", "no_start", job["op"])
            return
        if time.monotonic() > job["deadline"]:
            self.apt_job = None
            self._drop_apt_state()
            self.show(job["chat"], job["message_id"], "\u26A0\ufe0f {} is "
                      "taking too long; see journalctl -u "
                      "xlx_admin_apt.service.".format(name),
                      self.back_row("m:server"))
            return
        if time.monotonic() - job["last_edit"] >= 15:
            job["last_edit"] = time.monotonic()
            res = run(["journalctl", "-u", "xlx_admin_apt.service",
                       "--since", "@{}".format(int(job["started"])),
                       "-n", "1", "-o", "cat", "--no-pager", "-q"])
            last = (res.stdout.strip().splitlines() or [""])[-1][:150]
            self.edit(job["chat"], job["message_id"],
                      "\u23F3 <b>{}</b> running, {}\u2026{}".format(
                          name, human_duration(elapsed),
                          "\n<code>{}</code>".format(esc(last))
                          if last else ""))

    def finish_apt_job(self, job: dict, result: dict) -> None:
        self.apt_job = None
        self._drop_apt_state()
        op = job["op"]
        took = human_duration(time.time() - job["started"])
        tail = "\n".join(result.get("tail", [])[-10:])
        rows = []
        if not result.get("ok"):
            lines = ["\u274C <b>apt-get {}</b> {}: {}".format(
                "update" if op == "update" else "full-upgrade",
                "failed after " + took if "code" in result else "not run",
                esc(result.get("error", "?")))]
            if tail:
                lines.append("<pre>{}</pre>".format(esc(tail[-1500:])))
            self.audit.write(job["user"], "apt_result", "failed",
                             "{}: {}".format(op, result.get("error", "")))
        elif op == "update":
            ok, plan, _out = xlx_apt.upgradable()
            lines = ["\u2705 <b>apt-get update</b> done in {}.".format(took)]
            if plan:
                lines.append("{} can be upgraded:".format(
                    plural(len(plan), "package", "packages")))
                lines.append("<pre>{}</pre>".format(esc(
                    self.format_plan(plan))))
                rows.append([("\u2B06\ufe0f Review full-upgrade",
                              "a:aptupgrade:-:server")])
            else:
                lines.append("Everything is up to date.")
            self.audit.write(job["user"], "apt_result", "ok",
                             "update: {} upgradable".format(len(plan)))
        else:
            lines = ["\u2705 <b>apt-get full-upgrade</b> done in {}: {}."
                     .format(took, esc(result.get("summary", "")))]
            if tail:
                lines.append("<pre>{}</pre>".format(esc(tail[-1200:])))
            if result.get("reboot"):
                pkgs = ", ".join(result.get("reboot_pkgs", [])[:8])
                lines.append("\U0001F501 <b>A reboot is needed</b>{}.".format(
                    " ({})".format(esc(pkgs)) if pkgs else ""))
                rows.append([("\U0001F501 Reboot server",
                              "a:reboot:-:server")])
            else:
                lines.append("No reboot needed.")
            self.audit.write(job["user"], "apt_result", "ok",
                             "full-upgrade: {}{}".format(
                                 result.get("summary", ""),
                                 ", reboot needed" if result.get("reboot")
                                 else ""))
        self.show(job["chat"], job["message_id"], "\n".join(lines),
                  rows + self.back_row("m:server"))


    # ---- activity (audit log) -------------------------------------------

    AUDIT_RE = re.compile(r"^(\S+) user=(\S+)(?: \(@(\S+)\))? action=(\S+)"
                          r"(?: result=(\S+))?(?: detail=(.*))?$")
    READ_ACTIONS = {"status", "logs", "server_status", "activity"}

    def render_activity(self, back: Optional[str] = None,
                        count: int = 15) -> str:
        """Last changes made with the bot, from the audit log."""
        lines = [self.header(self.crumbs(back, "Bot activity"),
                             time.strftime("%H:%M:%S"))]
        try:
            with open(self.cfg.audit_log, encoding="utf-8",
                      errors="replace") as fh:
                raw = fh.readlines()[-2000:]
        except OSError as exc:
            return "\n".join(lines + ["Cannot read {}: {}".format(
                esc(self.cfg.audit_log), esc(exc))])
        items = []
        for line in raw:
            m = self.AUDIT_RE.match(line.rstrip("\n"))
            if not m or m.group(4) in self.READ_ACTIONS:
                continue
            stamp, uid, uname, action, result, detail = m.groups()
            when = stamp[8:10] + "/" + stamp[5:7] + " " + stamp[11:16]
            who = "@" + uname if uname else uid
            text = "{} {} {}{}".format(when, who, action,
                                       " " + result if result else "")
            if detail:
                text += "\n    " + (detail if len(detail) <= 110
                                    else detail[:109] + "\u2026")
            items.append(text)
        if not items:
            lines.append("No changes recorded yet.")
        else:
            lines.append("Last {} of {} (newest last), from <code>{}</code>:"
                         .format(min(count, len(items)), len(items),
                                 esc(self.cfg.audit_log)))
            body = "\n".join(items[-count:])
            lines.append("<pre>{}</pre>".format(esc(body[-3300:])))
        return "\n".join(lines)


    # ---- confirmations --------------------------------------------------

    def drop_pending_of(self, user: dict) -> None:
        """One pending confirmation per admin."""
        for nonce, p in list(self.pending.items()):
            if p.user.get("id") == user.get("id"):
                del self.pending[nonce]

    def expire_pending(self) -> None:
        now = time.monotonic()
        for nonce, p in list(self.pending.items()):
            if now - p.created > self.cfg.confirm_timeout:
                del self.pending[nonce]
                self.edit(p.chat_id, p.message_id,
                             "\u231B Not confirmed in time, nothing was "
                             "done.", self.back_row(p.back))
                self.audit.write(p.user, "{}_expired".format(p.kind))

    def on_confirm(self, user: dict, cb_id: str, message_id: Optional[int],
                   kind: str, nonce: str) -> None:
        p = self.pending.get(nonce)
        if (p is None or p.user.get("id") != user.get("id") or
                p.message_id != message_id):
            self.tg.answer_callback(cb_id, "This button is no longer valid")
            return
        del self.pending[nonce]
        if kind == "n":
            self.tg.answer_callback(cb_id, "Cancelled")
            self.edit(p.chat_id, p.message_id,
                         "Cancelled, nothing was done.",
                         self.back_row(p.back))
            self.audit.write(user, "{}_cancelled".format(p.kind))
            return
        self.audit.write(user, "{}_confirmed".format(p.kind),
                         detail=p.data.get("summary", ""))
        if p.kind == "restart":
            self.tg.answer_callback(cb_id, "Restarting\u2026")
            self.edit(p.chat_id, p.message_id,
                         "\U0001F504 Restarting {}\u2026".format(
                             esc(self.cfg.service)))
            self.do_restart(user, p.chat_id, p.message_id, p.back)
        elif p.kind == "apt":
            self.tg.answer_callback(cb_id, "Starting\u2026")
            self.start_apt_job(user, p)
        elif p.kind == "reboot":
            self.tg.answer_callback(cb_id, "Second confirmation")
            self.ask_reboot_name(user, p)
        elif p.kind in ("config", "list"):
            self.tg.answer_callback(cb_id, "Writing\u2026")
            self.edit(p.chat_id, p.message_id,
                         "\u23F3 Writing {}\u2026".format(
                             "xlxd.ini" if p.kind == "config" else
                             xlx_lists.LISTS[p.data["list"]].filename))
            self.apply_config(p)

    # ---- restart --------------------------------------------------------

    def start_restart(self, user: dict, chat_id: int,
                      message_id: Optional[int], back: str) -> None:
        xml = self.xlx.xml_summary()
        impact = ("{} and {} will be disconnected".format(
            plural(xml["nodes"], "node", "nodes"),
            plural(xml["peers"], "link", "links")) if xml else
            "connected stations will be disconnected")
        nonce = secrets.token_hex(8)
        menu = back[2:] if back.startswith("m:") else None
        text = ("{}\n\u26A0\ufe0f <b>Restart {}?</b>\n{}.\n"
                "This button expires in {:.0f} s.".format(
                    self.header(self.crumbs(menu, "Restart")),
                    esc(self.cfg.service), esc(impact),
                    self.cfg.confirm_timeout))
        buttons = [[("\u2705 Confirm restart", "y:" + nonce),
                    ("Cancel", "n:" + nonce)]]
        mid = self.show(chat_id, message_id, text, buttons)
        if mid is None:
            return
        self.drop_pending_of(user)
        self.pending[nonce] = Pending(nonce, "restart", user, chat_id, mid,
                                      back, {"summary": impact})
        self.audit.write(user, "restart_requested", detail=impact)

    def do_restart(self, user: dict, chat_id: int, message_id: int,
                   back: str = "m:main") -> None:
        done_buttons = self.back_row(back)
        before = self.xlx.unit_state()
        asked = time.time()
        if self.cfg.dry_run:
            self.edit(chat_id, message_id,
                         "[dry-run] Would write {} and wait for {} to "
                         "restart.".format(esc(self.cfg.request_file),
                                           esc(self.cfg.service)),
                         done_buttons)
            self.audit.write(user, "restart_result", "dry-run")
            return
        try:
            self.xlx.request_restart(user)
        except OSError as exc:
            self.edit(chat_id, message_id,
                         "\u274C Cannot write the restart request: "
                         "{}".format(esc(exc)), done_buttons)
            self.audit.write(user, "restart_result", "failed",
                             "request file: {}".format(exc))
            return

        result, after = self.wait_restart(before)
        log_tail = self.xlx.journal(0, since=asked - 1)
        started = re.search(r"Starting xlxd [0-9.]+", log_tail)
        if result == "ok":
            text = "\u2705 {} restarted \u00b7 PID {} \u2192 {}{}".format(
                esc(self.cfg.service), esc(before.get("MainPID", "?")),
                esc(after.get("MainPID", "?")),
                " \u00b7 " + esc(started.group(0)) if started else "")
        elif result == "not_running":
            text = "\u274C {} is {} ({}) after the restart".format(
                esc(self.cfg.service), esc(after.get("ActiveState", "?")),
                esc(after.get("SubState", "?")))
        else:
            text = ("\u274C No restart seen within {:.0f} s. Is "
                    "xlx_admin_restart.path enabled?".format(
                        self.cfg.restart_wait))
        self.edit(chat_id, message_id, text, done_buttons)
        self.audit.write(user, "restart_result", result,
                         "pid {} -> {}".format(before.get("MainPID", "?"),
                                               after.get("MainPID", "?")))
        # A restart also re-reads xlxd.ini: pending reload watches are done
        if result == "ok":
            self.watches = [w for w in self.watches if w.chat_id != chat_id]
        if result != "ok" and log_tail:
            self.show(chat_id, None, self.log_text(
                "Log since the request",
                "\n".join(log_tail.splitlines()[-25:])))

    def wait_restart(self, before: Dict[str, str]):
        """Waits for a new activation of the unit (new monotonic stamp)."""
        old_stamp = before.get("ActiveEnterTimestampMonotonic", "")
        deadline = time.monotonic() + self.cfg.restart_wait
        after = before
        while time.monotonic() < deadline and not self.stop:
            time.sleep(1)
            after = self.xlx.unit_state()
            new_stamp = after.get("ActiveEnterTimestampMonotonic", "")
            if new_stamp and new_stamp != old_stamp and new_stamp != "0":
                if after.get("ActiveState") == "active":
                    return "ok", after
            if (after.get("ActiveState") == "failed" and
                    not os.path.exists(self.cfg.request_file)):
                return "not_running", after
        if os.path.exists(self.cfg.request_file):
            return "no_restart", after
        if after.get("ActiveState") != "active":
            return "not_running", after
        return "no_restart", after

    # ---- dry-run --------------------------------------------------------

    def run_console(self) -> None:
        admin = {"id": self.cfg.admins[0], "username": "dry-run"}
        print("Dry-run as admin {}: type /menu, /config, /status, /logs 5, "
              "/restart; press a button by typing its number; any other "
              "text answers a 'type a value' prompt. Ctrl-D quits."
              .format(admin["id"]), flush=True)
        for line in sys.stdin:
            line = line.strip()
            if self.stop:
                break
            buttons = getattr(self.tg, "buttons", [])
            if (line.isdigit() and 1 <= int(line) <= len(buttons) and
                    admin["id"] not in self.awaiting):
                mid, label, data = buttons[int(line) - 1]
                print("> pressed: {}".format(label), flush=True)
                msg = {"message_id": mid,
                       "chat": {"id": admin["id"], "type": "private"}}
                self.on_callback(admin, "0", msg, data)
            else:
                self.on_text(admin, admin["id"], line)
            self.housekeeping()


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Telegram admin bot for an XLXd reflector")
    ap.add_argument("--dry-run", action="store_true",
                    help="console instead of Telegram, changes simulated")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)

    cfg = Config.from_env(args.dry_run)
    audit = Audit(cfg)
    tg = ConsoleTelegram() if cfg.dry_run else Telegram(cfg.token)
    if not cfg.dry_run:
        audit.telegram = tg
    bot = AdminBot(cfg, tg, audit)

    def shutdown(signum, _frame):
        log.info("Signal %s received, stopping", signum)
        bot.stop = True
        if cfg.dry_run:
            sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    log.info("xlx_admin_bot %s starting, %d admin(s), service %s",
             VERSION, len(cfg.admins), cfg.service)
    if cfg.dry_run:
        bot.run_console()
    else:
        bot.run_telegram()


if __name__ == "__main__":
    main()
