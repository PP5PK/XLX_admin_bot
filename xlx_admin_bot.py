#!/usr/bin/env python3
"""
xlx_admin_bot.py - Telegram admin bot for an XLXd 2.7.2+ reflector.

Phase 1 commands (private chat only, authorised Telegram ids only):
  /menu          button menu (inline keyboard) with submenus per category
  /status        state of xlxd.service, version, stations and links
  /logs [n]      last n lines of the xlxd journal (default 20, max 50)
  /restart       restart xlxd.service after a "Confirm" button

The menu is one message that is edited in place as the admin moves through
it, like @BotFather's menus. Menus are declared in MENUS; a new category is
a new entry there plus, for a new action, a branch in AdminBot.run_action().

The bot runs as an unprivileged user. It never calls systemctl restart
itself: it drops a request file that a root-owned systemd path unit
(systemd/xlx_admin_restart.path) watches. That unit can only restart
xlxd.service, the command is fixed in systemd/xlx_admin_restart.service.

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

VERSION = "0.2.0"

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
#   m:<menu>                       open a menu
#   a:<action>:<arg>:<back menu>   run an action ("-" = no argument)
#   rs:<nonce> / cx:<nonce>        confirm / cancel a pending restart
# A "Back" button to the parent is added to every menu automatically.
MENUS: Dict[str, dict] = {
    "main": {
        "title": "Main menu",
        "parent": None,
        "rows": [
            [("\U0001F4CA Status", "a:status:-:main")],
            [("\u2699\ufe0f Service", "m:service"),
             ("\U0001F4DC Logs", "m:logs")],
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
}

BACK = "\u2B05\ufe0f Back"
REFRESH = "\U0001F501 Refresh"


def menu_path(menu_id: str) -> List[str]:
    path = []
    while menu_id:
        path.insert(0, MENUS[menu_id]["title"])
        menu_id = MENUS[menu_id]["parent"]
    return path


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------

@dataclass
class PendingRestart:
    nonce: str
    user: dict
    chat_id: int
    message_id: int
    back: Optional[str] = None
    created: float = field(default_factory=time.monotonic)


class AdminBot:
    HELP = (
        "<b>XLX admin bot</b> v{}\n"
        "/menu - button menu\n"
        "/status - state of the reflector service\n"
        "/logs [n] - last n log lines (default {}, max {})\n"
        "/restart - restart the reflector (asks for confirmation)\n"
        "/help - this message")

    def __init__(self, cfg: Config, tg, audit: Audit):
        self.cfg = cfg
        self.tg = tg
        self.audit = audit
        self.xlx = Reflector(cfg)
        self.pending: Dict[str, PendingRestart] = {}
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
            payload = {"timeout": 50,
                       "allowed_updates": ["message", "callback_query"]}
            if self.offset is not None:
                payload["offset"] = self.offset
            res = self.tg.call("getUpdates", payload, timeout=65)
            if not res or not res.get("ok"):
                if res and res.get("_status") == 409:
                    log.error("Another instance is polling with this token")
                time.sleep(5)
                continue
            for upd in res.get("result", []):
                self.offset = upd["update_id"] + 1
                try:
                    self.handle_update(upd)
                except Exception:  # noqa: BLE001
                    log.exception("Error while handling an update")
            if res.get("result"):
                self._save_offset()
            self.expire_pending()

    def _set_commands(self) -> None:
        commands = [
            {"command": "menu", "description": "Button menu"},
            {"command": "status", "description": "Reflector service state"},
            {"command": "logs", "description": "Last reflector log lines"},
            {"command": "restart", "description": "Restart the reflector"},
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
    def result_buttons(refresh: Optional[str], back: Optional[str]) -> list:
        row = []
        if refresh:
            row.append((REFRESH, refresh))
        if back and back in MENUS:
            row.append((BACK, "m:" + back))
        return [row] if row else []

    # ---- menus ----------------------------------------------------------

    def render_menu(self, menu_id: str):
        menu = MENUS[menu_id]
        rows = [list(r) for r in menu["rows"]]
        if menu["parent"]:
            rows.append([(BACK, "m:" + menu["parent"])])
        return self.header(menu_path(menu_id)), rows

    def show_menu(self, chat_id: int, message_id: Optional[int],
                  menu_id: str = "main") -> None:
        text, rows = self.render_menu(menu_id)
        self.show(chat_id, message_id, text, rows)

    # ---- commands typed in the chat -------------------------------------

    def on_text(self, user: dict, chat_id: int, text: str) -> None:
        text = (text or "").strip()
        if not text.startswith("/"):
            return
        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        args = parts[1:]
        if cmd in ("/start", "/menu"):
            self.show_menu(chat_id, None, "main")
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
        if kind == "m":
            self.tg.answer_callback(cb_id)
            if rest in MENUS:
                self.show_menu(chat_id, message_id, rest)
        elif kind == "a":
            self.tg.answer_callback(cb_id)
            fields = (rest.split(":") + ["-", "-", "-"])[:3]
            back = fields[2] if fields[2] in MENUS else None
            self.run_action(user, chat_id, message_id, fields[0], fields[1],
                            back)
        elif kind in ("rs", "cx"):
            self.on_confirm(user, cb_id, message_id, kind, rest)
        else:
            self.tg.answer_callback(cb_id)

    # ---- actions --------------------------------------------------------

    def run_action(self, user: dict, chat_id: int,
                   message_id: Optional[int], action: str, arg: str,
                   back: Optional[str]) -> None:
        """One place for every action, from a button or a typed command.
        message_id None = answer with a new message."""
        if action == "status":
            self.audit.write(user, "status", change=False)
            self.show(chat_id, message_id, self.render_status(back),
                      self.result_buttons("a:status:-:{}".format(back or "-"),
                                          back or "main"))
        elif action == "logs":
            n = int(arg) if arg.isdigit() else self.cfg.logs_default
            n = max(1, min(n, self.cfg.logs_max))
            self.audit.write(user, "logs", detail="lines={}".format(n),
                             change=False)
            text = self.header(self.crumbs(back, "{} lines".format(n)),
                               time.strftime("%H:%M:%S")) + "\n" + \
                self.log_text("Last {} lines of {}".format(
                    n, self.cfg.service), self.xlx.journal(n))
            self.show(chat_id, message_id, text, self.result_buttons(
                "a:logs:{}:{}".format(n, back or "-"), back or "main"))
        elif action == "restart":
            self.start_restart(user, chat_id, message_id, back)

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
    def log_text(title: str, body: str) -> str:
        body = body or "(no lines)"
        budget = TG_MAX_CHARS - len(title) - 20
        if len(body) > budget:
            # keep the newest lines, cut at a line start
            body = body[-budget:]
            body = "\u2026" + body[body.find("\n"):] if "\n" in body else body
        return "<b>{}</b>\n<pre>{}</pre>".format(esc(title), esc(body))

    # ---- restart --------------------------------------------------------

    def start_restart(self, user: dict, chat_id: int,
                      message_id: Optional[int], back: Optional[str]) -> None:
        # one pending confirmation per admin
        for nonce, p in list(self.pending.items()):
            if p.user.get("id") == user.get("id"):
                del self.pending[nonce]
        xml = self.xlx.xml_summary()
        impact = ("{} and {} will be disconnected".format(
            plural(xml["nodes"], "node", "nodes"),
            plural(xml["peers"], "link", "links")) if xml else
            "connected stations will be disconnected")
        nonce = secrets.token_hex(8)
        text = ("{}\n\u26A0\ufe0f <b>Restart {}?</b>\n{}.\n"
                "This button expires in {:.0f} s.".format(
                    self.header(self.crumbs(back, "Restart")),
                    esc(self.cfg.service),
                    esc(impact), self.cfg.confirm_timeout))
        buttons = [[("\u2705 Confirm restart", "rs:" + nonce),
                    ("Cancel", "cx:" + nonce)]]
        mid = self.show(chat_id, message_id, text, buttons)
        if mid is None:
            return
        self.pending[nonce] = PendingRestart(nonce, user, chat_id, mid,
                                             back or "main")
        self.audit.write(user, "restart_requested", detail=impact)

    def expire_pending(self) -> None:
        now = time.monotonic()
        for nonce, p in list(self.pending.items()):
            if now - p.created > self.cfg.confirm_timeout:
                del self.pending[nonce]
                self.tg.edit(p.chat_id, p.message_id,
                             "\u231B Restart not confirmed in time, "
                             "nothing was done.",
                             self.result_buttons(None, p.back))
                self.audit.write(p.user, "restart_expired")

    def on_confirm(self, user: dict, cb_id: str, message_id: Optional[int],
                   kind: str, nonce: str) -> None:
        p = self.pending.get(nonce)
        if (p is None or p.user.get("id") != user.get("id") or
                p.message_id != message_id):
            self.tg.answer_callback(cb_id, "This button is no longer valid")
            return
        del self.pending[nonce]
        if kind == "cx":
            self.tg.answer_callback(cb_id, "Cancelled")
            self.tg.edit(p.chat_id, p.message_id,
                         "Restart cancelled, nothing was done.",
                         self.result_buttons(None, p.back))
            self.audit.write(user, "restart_cancelled")
            return
        self.tg.answer_callback(cb_id, "Restarting\u2026")
        self.tg.edit(p.chat_id, p.message_id,
                     "\U0001F504 Restarting {}\u2026".format(
                         esc(self.cfg.service)))
        self.audit.write(user, "restart_confirmed")
        self.do_restart(user, p.chat_id, p.message_id, p.back)

    def do_restart(self, user: dict, chat_id: int, message_id: int,
                   back: Optional[str] = None) -> None:
        done_buttons = self.result_buttons(None, back)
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
        print("Dry-run as admin {}: type /menu, /status, /logs 5, /restart; "
              "press a button by typing its number. Ctrl-D quits."
              .format(admin["id"]), flush=True)
        for line in sys.stdin:
            line = line.strip()
            if self.stop:
                break
            buttons = getattr(self.tg, "buttons", [])
            if line.isdigit() and 1 <= int(line) <= len(buttons):
                mid, label, data = buttons[int(line) - 1]
                print("> pressed: {}".format(label), flush=True)
                msg = {"message_id": mid,
                       "chat": {"id": admin["id"], "type": "private"}}
                self.on_callback(admin, "0", msg, data)
            else:
                self.on_text(admin, admin["id"], line)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Telegram admin bot for an XLXd reflector")
    ap.add_argument("--dry-run", action="store_true",
                    help="console instead of Telegram, restart simulated")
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
