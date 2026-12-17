#!/usr/bin/env python3
"""
xlx_admin_bot.py - Telegram admin bot for an XLXd 2.7.2+ reflector.

Phase 1 commands (private chat only, authorised Telegram ids only):
  /status        state of xlxd.service, version, stations and links
  /logs [n]      last n lines of the xlxd journal (default 20, max 50)
  /restart       restart xlxd.service after a "Confirm" button

The bot runs as an unprivileged user. It never calls systemctl restart
itself: it drops a request file that a root-owned systemd path unit
(systemd/xlx_admin_restart.path) watches. That unit can only restart
xlxd.service, the command is fixed in systemd/xlx_admin_restart.service.

Every action is written to an audit log (who, what, when) and, optionally,
posted to a Telegram chat or forum topic.

Configuration is read from environment variables, see Config.from_env().
Only the Python standard library is used.

Run `xlx_admin_bot.py --dry-run` to use the console instead of Telegram:
commands are typed on stdin as the first admin id, and the restart is only
simulated (no request file is written).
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

VERSION = "0.1.0"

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
                log.warning("%s failed: %s", method,
                            res.get("description", "?"))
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
            payload["reply_markup"] = {"inline_keyboard": buttons}
        return self.call_retry("sendMessage", payload)

    def edit(self, chat_id, message_id: int, text: str) -> None:
        # editMessageText does not take a thread id; no buttons = removed
        self.call_retry("editMessageText", {
            "chat_id": chat_id, "message_id": message_id, "text": text,
            "parse_mode": "HTML", "disable_web_page_preview": True})

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery",
                  {"callback_query_id": callback_id, "text": text})


class ConsoleTelegram:
    """Dry-run stand-in: prints what would be sent."""

    def send(self, chat_id, text, thread_id=None, buttons=None):
        print("[BOT -> {}] {}".format(chat_id, plain(text)), flush=True)
        if buttons:
            labels = [b["text"] for row in buttons for b in row]
            print("[BUTTONS] {}  (type 'confirm' or 'cancel')".format(
                " | ".join(labels)), flush=True)
        return {"ok": True, "result": {"message_id": 1}}

    def edit(self, chat_id, message_id, text):
        print("[BOT edit] {}".format(plain(text)), flush=True)

    def answer_callback(self, callback_id, text=""):
        if text:
            print("[TOAST] {}".format(text), flush=True)


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------

@dataclass
class PendingRestart:
    nonce: str
    user: dict
    chat_id: int
    message_id: int
    created: float = field(default_factory=time.monotonic)


class AdminBot:
    HELP = (
        "<b>XLX admin bot</b> v{}\n"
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

    # ---- commands -------------------------------------------------------

    def on_text(self, user: dict, chat_id: int, text: str) -> None:
        text = (text or "").strip()
        if not text.startswith("/"):
            return
        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        args = parts[1:]
        if cmd in ("/start", "/help"):
            self.reply(chat_id, self.HELP.format(
                VERSION, self.cfg.logs_default, self.cfg.logs_max))
        elif cmd == "/status":
            self.audit.write(user, "status", change=False)
            self.reply(chat_id, self.render_status())
        elif cmd == "/logs":
            self.cmd_logs(user, chat_id, args)
        elif cmd == "/restart":
            self.cmd_restart(user, chat_id)
        else:
            self.reply(chat_id, "Unknown command. /help lists them.")

    def reply(self, chat_id: int, text: str, buttons=None):
        return self.tg.send(chat_id, text, buttons=buttons)

    def render_status(self) -> str:
        st = self.xlx.unit_state()
        xml = self.xlx.xml_summary()
        title = (xml or {}).get("callsign") or "XLX"
        lines = ["<b>\U0001F4E1 {}</b> \u00b7 {}".format(
            esc(title), time.strftime("%H:%M:%S"))]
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

    def cmd_logs(self, user: dict, chat_id: int, args: List[str]) -> None:
        n = self.cfg.logs_default
        if args:
            if not args[0].isdigit() or int(args[0]) < 1:
                self.reply(chat_id, "Usage: /logs [n], n from 1 to {}".format(
                    self.cfg.logs_max))
                return
            n = min(int(args[0]), self.cfg.logs_max)
        self.audit.write(user, "logs", detail="lines={}".format(n),
                         change=False)
        self.send_log_block(chat_id, "Last {} lines of {}".format(
            n, self.cfg.service), self.xlx.journal(n))

    def send_log_block(self, chat_id: int, title: str, body: str) -> None:
        body = body or "(no lines)"
        header = "<b>{}</b>\n".format(esc(title))
        budget = TG_MAX_CHARS - len(title) - 20
        if len(body) > budget:
            # keep the newest lines, cut at a line start
            body = body[-budget:]
            body = "\u2026" + body[body.find("\n"):] if "\n" in body else body
        self.reply(chat_id, header + "<pre>{}</pre>".format(esc(body)))

    # ---- restart --------------------------------------------------------

    def cmd_restart(self, user: dict, chat_id: int) -> None:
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
        text = ("\u26A0\ufe0f <b>Restart {}?</b>\n{}.\n"
                "This button expires in {:.0f} s.".format(
                    esc(self.cfg.service), esc(impact),
                    self.cfg.confirm_timeout))
        buttons = [[{"text": "\u2705 Confirm restart",
                     "callback_data": "rs:" + nonce},
                    {"text": "Cancel", "callback_data": "cx:" + nonce}]]
        res = self.reply(chat_id, text, buttons=buttons)
        if not res or not res.get("ok"):
            return
        self.pending[nonce] = PendingRestart(
            nonce, user, chat_id, res["result"]["message_id"])
        self.audit.write(user, "restart_requested", detail=impact)

    def expire_pending(self) -> None:
        now = time.monotonic()
        for nonce, p in list(self.pending.items()):
            if now - p.created > self.cfg.confirm_timeout:
                del self.pending[nonce]
                self.tg.edit(p.chat_id, p.message_id,
                             "\u231B Restart not confirmed in time, "
                             "nothing was done.")
                self.audit.write(p.user, "restart_expired")

    def on_callback(self, user: dict, cb_id: str, msg: dict,
                    data: str) -> None:
        self.expire_pending()
        kind, _, nonce = data.partition(":")
        p = self.pending.get(nonce)
        if (p is None or p.user.get("id") != user.get("id") or
                p.message_id != msg.get("message_id")):
            self.tg.answer_callback(cb_id, "This button is no longer valid")
            return
        del self.pending[nonce]
        if kind == "cx":
            self.tg.answer_callback(cb_id, "Cancelled")
            self.tg.edit(p.chat_id, p.message_id,
                         "Restart cancelled, nothing was done.")
            self.audit.write(user, "restart_cancelled")
            return
        if kind != "rs":
            self.tg.answer_callback(cb_id)
            return
        self.tg.answer_callback(cb_id, "Restarting\u2026")
        self.tg.edit(p.chat_id, p.message_id,
                     "\U0001F504 Restarting {}\u2026".format(
                         esc(self.cfg.service)))
        self.audit.write(user, "restart_confirmed")
        self.do_restart(user, p.chat_id, p.message_id)

    def do_restart(self, user: dict, chat_id: int, message_id: int) -> None:
        before = self.xlx.unit_state()
        asked = time.time()
        if self.cfg.dry_run:
            self.tg.edit(chat_id, message_id,
                         "[dry-run] Would write {} and wait for {} to "
                         "restart.".format(esc(self.cfg.request_file),
                                           esc(self.cfg.service)))
            self.audit.write(user, "restart_result", "dry-run")
            return
        try:
            self.xlx.request_restart(user)
        except OSError as exc:
            self.tg.edit(chat_id, message_id,
                         "\u274C Cannot write the restart request: "
                         "{}".format(esc(exc)))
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
        self.tg.edit(chat_id, message_id, text)
        self.audit.write(user, "restart_result", result,
                         "pid {} -> {}".format(before.get("MainPID", "?"),
                                               after.get("MainPID", "?")))
        if result != "ok" and log_tail:
            self.send_log_block(chat_id, "Log since the request",
                                "\n".join(log_tail.splitlines()[-25:]))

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
        print("Dry-run: type commands as admin {} (/help, /status, "
              "/logs 5, /restart), Ctrl-D to quit.".format(admin["id"]),
              flush=True)
        for line in sys.stdin:
            line = line.strip()
            if self.stop:
                break
            if line.lower() in ("confirm", "cancel") and self.pending:
                nonce = next(iter(self.pending))
                kind = "rs" if line.lower() == "confirm" else "cx"
                self.on_callback(admin, "0", {"message_id": 1},
                                 "{}:{}".format(kind, nonce))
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
