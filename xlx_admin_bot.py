#!/usr/bin/env python3
"""
xlx_admin_bot.py - Telegram admin bot for an XLXd 2.7.2+ reflector.

Commands (private chat only, authorised Telegram ids only):
  /menu          button menu (inline keyboard) with submenus per category
  /status        state of xlxd.service, version, stations and links
  /logs [n]      last n lines of the xlxd journal (default 20, max 50)
  /restart       restart xlxd.service after a "Confirm" button
  /config        xlxd.ini by section; editable keys can be changed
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
import signal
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

VERSION = "0.4.0"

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
#   y:<nonce> / n:<nonce>            confirm / cancel a pending action
# A "Back" button to the parent is added to every static menu.
MENUS: Dict[str, dict] = {
    "main": {
        "title": "Main menu",
        "parent": None,
        "rows": [
            [("\U0001F4CA Status", "a:status:-:main")],
            [("\u2699\ufe0f Service", "m:service"),
             ("\U0001F4DC Logs", "m:logs")],
            [("\U0001F6E0 Configuration", "m:config")],
        ],
    },
    "service": {
        "title": "Service",
        "parent": "main",
        "rows": [
            [("\U0001F4CA Status", "a:status:-:service"),
             ("\U0001F504 Restart", "a:restart:-:service")],
        ],
    },
    "logs": {
        "title": "Logs",
        "parent": "main",
        "rows": [
            [("10 lines", "a:logs:10:logs"), ("20 lines", "a:logs:20:logs"),
             ("50 lines", "a:logs:50:logs")],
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
    """An admin was asked to type the new value of a key."""
    section: str
    key: str
    chat_id: int
    message_id: int
    expires: float


@dataclass
class ReloadWatch:
    """Waiting for xlxd to re-read xlxd.ini after a live change."""
    chat_id: int
    since: float
    deadline: float
    keys: List[str]


class AdminBot:
    HELP = (
        "<b>XLX admin bot</b> v{}\n"
        "/menu - button menu\n"
        "/status - state of the reflector service\n"
        "/logs [n] - last n log lines (default {}, max {})\n"
        "/restart - restart the reflector (asks for confirmation)\n"
        "/config - xlxd.ini settings\n"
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
        while not self.stop:
            # Poll in short steps while something has to be checked
            busy = self.watches or self.pending or self.awaiting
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
        except Exception:  # noqa: BLE001
            log.exception("Error in housekeeping")

    def _set_commands(self) -> None:
        commands = [
            {"command": "menu", "description": "Button menu"},
            {"command": "status", "description": "Reflector service state"},
            {"command": "logs", "description": "Last reflector log lines"},
            {"command": "restart", "description": "Restart the reflector"},
            {"command": "config", "description": "xlxd.ini settings"},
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
             buttons: Optional[list] = None) -> Optional[int]:
        """Edits the menu message in place, or sends a new one."""
        if message_id is not None:
            res = self.tg.edit(chat_id, message_id, text, buttons)
            if res and (res.get("ok") or
                        "not modified" in res.get("description", "")):
                return message_id
            # the message is gone or too old to edit: send a new one
        res = self.tg.send(chat_id, text, buttons=buttons)
        if res and res.get("ok"):
            return res["result"]["message_id"]
        return None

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
        self.show(chat_id, message_id, text, rows)

    # ---- commands typed in the chat -------------------------------------

    def on_text(self, user: dict, chat_id: int, text: str) -> None:
        text = (text or "").strip()
        waiting = self.awaiting.pop(user.get("id"), None)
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
                      self.back_row("c:k:{}:{}".format(waiting.section,
                                                       waiting.key)
                                    if waiting else "main"))
        elif cmd in ("/start", "/menu"):
            self.show_menu(chat_id, None, "main")
        elif cmd == "/config":
            self.show_menu(chat_id, None, "config")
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
        # Any other button ends a pending "type a value"
        self.awaiting.pop(user.get("id"), None)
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
                                    "a:status:-:{}".format(back or "-")))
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
                back or "main", "a:logs:{}:{}".format(n, back or "-")))
        elif action == "restart":
            self.start_restart(user, chat_id, message_id,
                               "m:" + (back or "main"))

    def render_status(self, back: Optional[str] = None) -> str:
        st = self.xlx.unit_state()
        xml = self.xlx.xml_summary()
        lines = [self.header(self.crumbs(back, "Status"),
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
                     section: str) -> None:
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
        self.show(chat_id, message_id, "\n".join(lines), rows)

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
            key.section, key.name, chat_id, message_id,
            time.monotonic() + self.cfg.input_timeout)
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
                self.tg.edit(w.chat_id, w.message_id,
                             "\u231B No value received, nothing was "
                             "changed.",
                             self.back_row("c:k:{}:{}".format(w.section,
                                                              w.key)))

    def on_typed_value(self, user: dict, chat_id: int, w: AwaitInput,
                       text: str) -> None:
        key = xlx_ini.find_key(w.section, w.key)
        if key is None:
            return
        # The prompt message stops asking; the preview comes as a new one
        self.tg.edit(w.chat_id, w.message_id,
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
        for name in ("section", "key", "value", "backup"):
            if name in data:
                request[name] = data[name]
        done = self.back_row(p.back)
        if self.cfg.dry_run:
            self.tg.edit(p.chat_id, p.message_id,
                         "[dry-run] Would ask xlx_admin_apply for: "
                         "{}".format(esc(json.dumps(
                             {k: v for k, v in request.items()
                              if k != "base"}))), done)
            self.audit.write(user, "config_result", "dry-run",
                             data["summary"])
            return
        try:
            tmp = "{}.{}.tmp".format(self.cfg.apply_request, os.getpid())
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(request, fh)
            os.replace(tmp, self.cfg.apply_request)
        except OSError as exc:
            self.tg.edit(p.chat_id, p.message_id,
                         "\u274C Cannot write the request: {}".format(
                             esc(exc)), done)
            self.audit.write(user, "config_result", "failed", str(exc))
            return
        result = self.wait_result(req_id)
        if result is None:
            self.tg.edit(p.chat_id, p.message_id,
                         "\u274C No answer from the helper within {:.0f} s. "
                         "Is xlx_admin_apply.path enabled?".format(
                             self.cfg.apply_wait), done)
            self.audit.write(user, "config_result", "no_answer",
                             data["summary"])
            return
        if not result.get("ok"):
            self.tg.edit(p.chat_id, p.message_id,
                         "\u274C Not written: {}".format(
                             esc(result.get("error", "?"))), done)
            self.audit.write(user, "config_result", "refused",
                             "{} ({})".format(data["summary"],
                                              result.get("error", "")))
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
            self.watches = [w for w in self.watches
                            if w.chat_id != p.chat_id]
            self.watches.append(ReloadWatch(
                p.chat_id, time.time() - 1,
                time.monotonic() + self.cfg.reload_watch, live))
        if result.get("restart"):
            lines.append("\U0001F504 <b>Restart needed</b> for the change "
                         "to take effect.")
            rows.append([("\U0001F504 Restart now", "a:restart:-:config")])
        self.tg.edit(p.chat_id, p.message_id, "\n".join(lines),
                     rows + done)
        self.audit.write(user, "config_result", "ok", "{} backup={}".format(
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

    def check_watches(self) -> None:
        """Reports when xlxd re-read xlxd.ini after a live change."""
        for w in list(self.watches):
            text = self.xlx.journal(0, since=w.since)
            lines = text.splitlines()
            idx = next((i for i, line in enumerate(lines)
                        if "Config: reloading" in line), None)
            if idx is not None:
                self.watches.remove(w)
                after = lines[idx:]
                notes = [line for line in after
                         if re.search(r"Config: (line \d+ ignored|.* "
                                      r"changed to .*still using)", line)]
                msg = "\U0001F501 xlxd re-read xlxd.ini: {} in use.".format(
                    ", ".join(w.keys))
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
                             "re-reading xlxd.ini in {:.0f} min. Check "
                             "/logs.".format(self.cfg.reload_watch / 60))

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
                self.tg.edit(p.chat_id, p.message_id,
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
            self.tg.edit(p.chat_id, p.message_id,
                         "Cancelled, nothing was done.",
                         self.back_row(p.back))
            self.audit.write(user, "{}_cancelled".format(p.kind))
            return
        self.audit.write(user, "{}_confirmed".format(p.kind),
                         detail=p.data.get("summary", ""))
        if p.kind == "restart":
            self.tg.answer_callback(cb_id, "Restarting\u2026")
            self.tg.edit(p.chat_id, p.message_id,
                         "\U0001F504 Restarting {}\u2026".format(
                             esc(self.cfg.service)))
            self.do_restart(user, p.chat_id, p.message_id, p.back)
        elif p.kind == "config":
            self.tg.answer_callback(cb_id, "Writing\u2026")
            self.tg.edit(p.chat_id, p.message_id,
                         "\u23F3 Writing xlxd.ini\u2026")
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
            self.tg.edit(chat_id, message_id,
                         "[dry-run] Would write {} and wait for {} to "
                         "restart.".format(esc(self.cfg.request_file),
                                           esc(self.cfg.service)),
                         done_buttons)
            self.audit.write(user, "restart_result", "dry-run")
            return
        try:
            self.xlx.request_restart(user)
        except OSError as exc:
            self.tg.edit(chat_id, message_id,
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
        self.tg.edit(chat_id, message_id, text, done_buttons)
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
