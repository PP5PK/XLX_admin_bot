"""
xlx_ini.py - Reads, validates and edits the xlxd 2.7.2 xlxd.ini.

Shared by the bot (preview, menus), by the root helper xlx_admin_apply.py
(which recomputes every change itself and is the one that enforces the list
of editable keys) and by xlx_admin_keys.py (which edits that list).

Which keys can be changed from Telegram is a policy, kept outside the code in
POLICY_PATH (/etc/xlx_admin_bot.keys, one SECTION.KEY per line, owned by
root). Without that file the "editable" flags of KEYS below are used. Keys in
HARD_LOCKED (the JSON API key) can never be made editable.

The key table, the validation rules and the parsing follow src/cconfig.cpp
of xlxd 2.7.2:
  * a line is cut at the first '#' or ';', then trimmed
  * '[Name]' starts a section (case-insensitive)
  * 'NAME=value'; the last valid line of a key wins
  * a key left out of the file goes back to its default from main.h
  * xlxd re-reads the file every 180 s when its mtime changes; "live" keys
    take effect then, "restart" keys only after a restart

Edits keep every comment and the layout of the file: the value of the active
line is replaced, a missing key is added after its commented example line,
and "default" comments the active line out.

Only the Python standard library is used.
"""

import hashlib
import ipaddress
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

INI_PATH = "/xlxd/xlxd.ini"
POLICY_PATH = "/etc/xlx_admin_bot.keys"
RELOAD_SECONDS = 180

# kinds, as in cconfig.cpp
INT, FLOAT, MODULE, IP, HOST, CALLSIGN, DSTAR_CALLSIGN, PATH, APIKEY = (
    "int", "float", "module", "ip", "host", "callsign", "dstar_callsign",
    "path", "apikey")
# A frequency in Hz. xlxd reads it as an int from 0 to 4e9; a value typed in
# the bot must have exactly 9 digits (100 to 999.999999 MHz).
HZ = "hz"

NB_OF_MODULES = 26
MASK = "\u2022" * 8


@dataclass(frozen=True)
class Key:
    section: str        # as written in the stock file, e.g. "Reflector"
    name: str
    kind: str
    live: bool          # True = picked up at the next reload, no restart
    default: str        # main.h default as text ("" = none)
    vmin: float = 0
    vmax: float = 0
    editable: bool = False  # built-in policy, used when POLICY_PATH is missing
    help: str = ""

    @property
    def id(self) -> str:
        return "{}.{}".format(self.section.upper(), self.name)


def _port(name: str, default: int, help_text: str = "UDP port") -> Key:
    return Key("Ports", name, INT, False, str(default), 1, 65535,
               help=help_text)


# Order = order of the stock xlxd.ini. editable=True is the built-in
# allow-list, used when POLICY_PATH does not exist.
KEYS: List[Key] = [
    Key("Reflector", "CALLSIGN", CALLSIGN, False, "", editable=True,
        help="Reflector callsign, XLX followed by 3 letters or digits."),
    Key("Reflector", "LISTEN_IP", IP, False, "0.0.0.0",
        help="IP xlxd listens on."),
    Key("Reflector", "TRANSCODER_HOST", HOST, True, "127.0.0.1",
        editable=True,
        help="IP or hostname of AMBEd. Overs in progress finish on the old "
             "transcoder. Moving AMBEd onto or off this machine needs a "
             "restart."),
    Key("Network", "DSCP_MARKING_ENABLE", INT, True, "1", 0, 1,
        editable=True, help="Mark voice packets for QoS (1 = on)."),
    Key("Network", "DSCP_VALUE", INT, True, "46", 0, 63, editable=True,
        help="DSCP value, 0 to 63. 46 is EF, highest priority voice."),
    Key("DPlus", "PEER_LOGIN_CALLSIGN", DSTAR_CALLSIGN, False, "",
        editable=True,
        help="Callsign used to log in on REF peer links. Empty = the "
             "reflector's own callsign as REF and 3 digits."),
    _port("DEXTRA_PORT", 30001),
    _port("DPLUS_PORT", 20001),
    _port("DCS_PORT", 30051),
    _port("XLX_PORT", 10002),
    _port("DMRPLUS_PORT", 8880),
    _port("DMRMMDVM_PORT", 62030),
    _port("YSF_PORT", 42000),
    _port("IMRS_PORT", 21110),
    _port("M17_PORT", 17000),
    _port("G3_PRESENCE_PORT", 12346, "G3 presence port (fixed on Icom)"),
    _port("G3_CONFIG_PORT", 12345, "G3 config port (fixed on Icom)"),
    _port("G3_DV_PORT", 40000, "G3 voice port (fixed on Icom)"),
    _port("JSON_PORT", 10001, "UDP JSON monitor feed port"),
    _port("TRANSCODER_PORT", 10100, "AMBEd port, must match ambed.ini"),
    Key("YSF", "AUTOLINK_ENABLE", INT, True, "1", 0, 1, editable=True,
        help="Link YSF stations to a module as soon as they connect "
             "(1 = on). Applies to stations that connect after the reload."),
    Key("YSF", "AUTOLINK_MODULE", MODULE, True, "B", editable=True,
        help="Module YSF stations link to on connect. Applies to stations "
             "that connect after the reload."),
    Key("YSF", "DEFAULT_NODE_TX_FREQ", HZ, True, "437000000", 0, 4.0e9,
        editable=True,
        help="TX frequency in Hz reported to Wires-X for unknown nodes."),
    Key("YSF", "DEFAULT_NODE_RX_FREQ", HZ, True, "437000000", 0, 4.0e9,
        editable=True,
        help="RX frequency in Hz reported to Wires-X for unknown nodes."),
    Key("IMRS", "AUTOLINK_MODULE", MODULE, True, "B", editable=True,
        help="Module IMRS repeaters link to. Applies to repeaters that "
             "connect after the reload."),
    Key("JSON", "ENABLE", INT, False, "0", 0, 1,
        help="Serve the UDP JSON monitor feed (used by the monitor bot)."),
    Key("JSON", "BIND_IP", IP, False, "127.0.0.1",
        help="IP the JSON feed binds to."),
    Key("JSON", "APIKEY", APIKEY, False, "", 32, 256,
        help="Key of the JSON feed. Never shown."),
    Key("Gain", "YSF_TO_DMR", FLOAT, True, "7", -90, 90, editable=True,
        help="dB trim of audio arriving over YSF."),
    Key("Gain", "DMR_TO_YSF", FLOAT, True, "-4", -90, 90, editable=True,
        help="dB trim of audio sent out over YSF."),
    Key("Gain", "NXDN_TO_DMR", FLOAT, True, "-6", -90, 90, editable=True,
        help="dB trim of audio arriving from NXDN peers."),
    Key("Gain", "DMR_TO_NXDN", FLOAT, True, "-3", -90, 90, editable=True,
        help="dB trim of audio sent to NXDN peers."),
    # [Files]: read-only by default, can be allowed with xlx_admin_keys
    Key("Files", "PID_PATH", PATH, False, "/var/log/xlxd.pid",
        help="PID file. Must match PIDFile= in xlxd.service."),
    Key("Files", "WHITELIST_PATH", PATH, False, "/xlxd/xlxd.whitelist",
        help="Whitelist file read by xlxd."),
    Key("Files", "BLACKLIST_PATH", PATH, False, "/xlxd/xlxd.blacklist",
        help="Blacklist file read by xlxd."),
    Key("Files", "INTERLINK_PATH", PATH, False, "/xlxd/xlxd.interlink",
        help="Interlink file read by xlxd."),
    Key("Files", "TERMINAL_PATH", PATH, False, "/xlxd/xlxd.terminal",
        help="G3 terminal options file read by xlxd."),
    Key("Files", "XML_PATH", PATH, False, "/var/log/xlxd.xml",
        help="Status file written by xlxd, read by dashboards and bots."),
    Key("Files", "DMRIDDB_PATH", PATH, False, "/xlxd/dmrid.dat",
        help="DMR id database."),
    Key("Files", "YSFNODEDB_PATH", PATH, False, "/xlxd/ysfnode.dat",
        help="YSF node database."),
    Key("Files", "NXDNIDDB_PATH", PATH, False, "/xlxd/nxdn.csv",
        help="NXDN id database."),
]

KEY_BY_ID: Dict[str, Key] = {k.id: k for k in KEYS}
SECTIONS: List[str] = []
for _k in KEYS:
    if _k.section not in SECTIONS:
        SECTIONS.append(_k.section)

# The four list files are switched on and off in the same policy file
# (LISTS.WHITELIST...). They are not xlxd.ini keys: KEYS above is only for
# xlxd.ini, POLICY_KEYS is what the policy can name.
LIST_KEYS: List[Key] = [
    Key("Lists", name.upper(), "list", True, "", editable=True,
        help="/xlxd/xlxd." + name)
    for name in ("whitelist", "blacklist", "interlink", "terminal")
]
# Actions on the whole server, switched in the same policy file
SYSTEM_KEYS: List[Key] = [
    Key("System", "REBOOT", "action", False, "", editable=True,
        help="Reboot the server from the Server menu"),
    Key("System", "APT_UPDATE", "action", False, "", editable=True,
        help="Run apt-get update from the Server menu"),
    Key("System", "APT_UPGRADE", "action", False, "", editable=True,
        help="Run apt-get full-upgrade from the Server menu"),
]
POLICY_KEYS: List[Key] = KEYS + LIST_KEYS + SYSTEM_KEYS
POLICY_BY_ID: Dict[str, Key] = {k.id: k for k in POLICY_KEYS}

# Keys that must not be reset to the default (xlxd will not start without)
NO_DEFAULT = {"REFLECTOR.CALLSIGN"}

# Never editable from Telegram, whatever POLICY_PATH says: the JSON key is a
# secret. (The [Files] paths are read-only by default but can be allowed.)
HARD_LOCKED = {"JSON.APIKEY"}

# What else depends on a path, shown before it is changed
PATH_NOTES = {
    "FILES.PID_PATH": "xlxd.service has PIDFile=/var/log/xlxd.pid: change it "
                      "there too, or systemd loses track of xlxd.",
    "FILES.XML_PATH": "XLX Status and the monitor bot read the XML file "
                      "(XLX_XML_PATH in the bot's .env), and so do the "
                      "dashboards: change them too.",
}
LIST_PATH_KEYS = {"FILES.{}_PATH".format(n)
                  for n in ("WHITELIST", "BLACKLIST", "INTERLINK", "TERMINAL")}
for _id in LIST_PATH_KEYS:
    PATH_NOTES[_id] = (
        "The Lists menu edits the file named here right away; xlxd reads it "
        "only after the restart. A file that does not exist yet is created "
        "by the first entry added.")

LISTS_FOLDER = "/xlxd"


def check_list_path(path: str) -> str:
    """List files must be directly in /xlxd (the root helper writes them):
    returns an error text, or "" when the path is fine."""
    folder, name = path.rsplit("/", 1) if "/" in path else ("", path)
    if folder != LISTS_FOLDER or \
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        return "a file directly in {}/, e.g. {}/xlxd.whitelist".format(
            LISTS_FOLDER, LISTS_FOLDER)
    return ""


# --------------------------------------------------------------------------
# Policy: which keys can be changed from Telegram
# --------------------------------------------------------------------------

class PolicyError(Exception):
    pass


def default_editable() -> set:
    return {k.id for k in POLICY_KEYS
            if k.editable and k.id not in HARD_LOCKED}


POLICY_FORMAT = "# policy-format: 2"


def parse_policy(text: str):
    """(set of editable key ids, list of unknown or locked entries).

    Format 2 (written by xlx_admin_keys since 0.5): every key is listed,
    "KEY" = editable, "-KEY" = read-only; a key added by a later version and
    not in the file yet gets its built-in default.
    Format 1 (0.4): only editable xlxd.ini keys were listed; anything not
    listed is read-only, except the lists and the system actions, which did
    not exist then and get their built-in default."""
    allowed, denied, bad = set(), set(), []
    v2 = POLICY_FORMAT in text
    for line in text.splitlines():
        item = line.split("#", 1)[0].strip().upper()
        if not item:
            continue
        target = denied if item.startswith("-") else allowed
        item = item.lstrip("-").strip()
        if item in POLICY_BY_ID and item not in HARD_LOCKED:
            target.add(item)
        else:
            bad.append(item)
    ids = set(allowed)
    for key_id in default_editable() - denied - allowed:
        if v2 or POLICY_BY_ID[key_id].section in ("Lists", "System"):
            ids.add(key_id)
    return ids, bad


def read_policy(path: str = POLICY_PATH, check_owner: bool = True):
    """Set of editable key ids; None when the file does not exist (the
    built-in list applies). The file must belong to root and must not be
    writable by anyone else, otherwise PolicyError."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PolicyError("cannot read {}: {}".format(path, exc))
    try:
        st = os.fstat(fd)
        if check_owner and (st.st_uid != 0 or st.st_mode & 0o022):
            raise PolicyError("{} must belong to root and be writable only "
                              "by root".format(path))
        data = os.read(fd, 65536)
    finally:
        os.close(fd)
    return parse_policy(data.decode("utf-8", errors="replace"))[0]


def editable_ids(path: str = POLICY_PATH, check_owner: bool = True) -> set:
    """Editable key ids now. An unsafe policy file locks everything."""
    try:
        policy = read_policy(path, check_owner)
    except PolicyError:
        return set()
    return default_editable() if policy is None else policy - HARD_LOCKED


def render_policy(ids: set) -> str:
    """Policy file text, in the order of KEYS, grouped by section."""
    out = ["# xlx_admin_bot: keys of /xlxd/xlxd.ini and lists of /xlxd that can",
           "# be changed from Telegram. Edit with xlx_admin_keys.",
           "# KEY = editable, -KEY = read-only. JSON.APIKEY can never be",
           "# made editable.",
           POLICY_FORMAT]
    section = None
    for k in POLICY_KEYS:
        if k.id in HARD_LOCKED:
            continue
        if k.section != section:
            section = k.section
            out.append("")
            out.append("# [{}]".format(section))
        out.append(k.id if k.id in ids else "-" + k.id)
    return "\n".join(out) + "\n"


def find_key(section: str, name: str) -> Optional[Key]:
    return KEY_BY_ID.get("{}.{}".format(section.upper(), name.upper()))


def keys_of(section: str) -> List[Key]:
    return [k for k in KEYS if k.section.upper() == section.upper()]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# Validation (same rules as Validate() in cconfig.cpp, a bit stricter on
# number syntax: plain decimal only)
# --------------------------------------------------------------------------

def _is_hostname(text: str) -> bool:
    if not text or len(text) > 253:
        return False
    if re.fullmatch(r"[0-9.]+", text):
        return False  # a mistyped IP, not a hostname
    for label in text.split("."):
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?",
                            label):
            return False
    return True


def _is_ipv4(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
        return True
    except ValueError:
        return False


def validate(key: Key, text: str, for_edit: bool = False) -> Tuple[bool, str]:
    """Returns (True, normalised value) or (False, reason).
    for_edit: a value typed in the bot, where some kinds are stricter than
    what xlxd accepts when it reads the file."""
    text = text.strip()
    if key.kind == HZ:
        if for_edit:
            if not re.fullmatch(r"[1-9]\d{8}", text):
                return False, ("the frequency in Hz with exactly 9 digits, "
                               "e.g. 438500000")
            return True, text
        if not re.fullmatch(r"\d+", text) or not \
                key.vmin <= int(text) <= key.vmax:
            return False, "a frequency in Hz"
        return True, str(int(text))
    if key.kind in (INT, FLOAT):
        pattern = r"-?\d+" if key.kind == INT else r"-?\d+(?:\.\d+)?"
        if not re.fullmatch(pattern, text):
            return False, ("a whole number" if key.kind == INT
                           else "a number") + " from {:g} to {:g}".format(
                               key.vmin, key.vmax)
        number = float(text)
        if not key.vmin <= number <= key.vmax:
            return False, "from {:g} to {:g}".format(key.vmin, key.vmax)
        return True, str(int(number)) if key.kind == INT else text
    if key.kind == MODULE:
        module = text.upper()
        if len(module) != 1 or not ("A" <= module <
                                    chr(ord("A") + NB_OF_MODULES)):
            return False, "a module letter, A to Z"
        return True, module
    if key.kind == IP:
        return (True, text) if _is_ipv4(text) else (False, "an IPv4 address")
    if key.kind == HOST:
        if _is_ipv4(text) or _is_hostname(text):
            return True, text
        return False, "an IPv4 address or a hostname"
    if key.kind == CALLSIGN:
        call = text.upper()
        if not re.fullmatch(r"XLX[A-Z0-9]{3}", call):
            return False, "XLX followed by 3 letters or digits"
        return True, call
    if key.kind == DSTAR_CALLSIGN:
        call = text.upper()
        if call == "":
            return True, ""
        if not (re.fullmatch(r"[A-Z0-9]{3,7}", call) and
                re.search(r"[A-Z]", call) and re.search(r"[0-9]", call)):
            return False, "a callsign of 3 to 7 letters and digits, or empty"
        return True, call
    if key.kind == PATH:
        if not text.startswith("/") or re.search(r"[#;\s]", text) or \
                "/../" in text + "/" or text.endswith("/"):
            return False, "a full path to a file, starting with /"
        if key.id in LIST_PATH_KEYS and for_edit:
            err = check_list_path(text)
            if err:
                return False, err
        return True, text
    if key.kind == APIKEY:
        return False, "the API key cannot be set from here"
    return False, "unknown kind"


def describe_range(key: Key) -> str:
    if key.kind == INT and (key.vmin, key.vmax) == (0, 1):
        return "1 = on, 0 = off"
    if key.kind in (INT, FLOAT):
        return "{:g} to {:g}".format(key.vmin, key.vmax)
    if key.kind == HZ:
        return "frequency in Hz, exactly 9 digits, e.g. 438500000"
    if key.id in LIST_PATH_KEYS:
        return "file directly in {}/".format(LISTS_FOLDER)
    return {
        MODULE: "module letter A to Z",
        IP: "IPv4 address",
        HOST: "IPv4 address or hostname",
        CALLSIGN: "XLX + 3 letters or digits",
        DSTAR_CALLSIGN: "callsign, 3 to 7 characters, or empty",
        PATH: "full path",
        APIKEY: "32 to 256 printable characters",
    }.get(key.kind, "")


def shown(key: Key, value: Optional[str]) -> str:
    """Value as it may appear in a chat: the API key is never shown."""
    if key.kind == APIKEY:
        return "(set)" if value else "(not set)"
    if value is None:
        return "(default)"
    if key.kind == HZ and value.isdigit():
        return "{} ({:.4f} MHz)".format(value, int(value) / 1e6)
    return value if value != "" else "(empty)"


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

SECTION_RE = re.compile(r"^\s*\[([^\]]*)\]?")
COMMENTED_KEY_RE = re.compile(r"^\s*[#;]+\s*([A-Za-z0-9_]+)\s*=")


@dataclass
class Entry:
    key: Key
    line: int           # index in the line list
    raw: str            # value as written
    valid: bool
    value: str          # normalised value when valid


class IniFile:
    """The file as a list of lines plus what xlxd would read from it."""

    def __init__(self, text: str):
        self.text = text
        self.lines = text.split("\n")
        self.entries: Dict[str, List[Entry]] = {}
        self.section_at: List[str] = []       # section of each line
        self.examples: Dict[str, int] = {}    # key id -> commented example
        self.unknown: List[int] = []          # lines xlxd ignores
        self._parse()

    @classmethod
    def load(cls, path: str = INI_PATH) -> "IniFile":
        with open(path, "rb") as fh:
            return cls(fh.read().decode("utf-8", errors="replace"))

    @property
    def digest(self) -> str:
        return sha256(self.text.encode("utf-8"))

    def _parse(self) -> None:
        section = ""
        for i, line in enumerate(self.lines):
            m = COMMENTED_KEY_RE.match(line)
            if m:
                key = find_key(section, m.group(1))
                if key and key.id not in self.examples:
                    self.examples[key.id] = i
            body = re.split(r"[#;]", line, 1)[0].strip()
            if body.startswith("["):
                sm = SECTION_RE.match(body)
                section = (sm.group(1) if sm else "").strip().upper()
                self.section_at.append(section)
                continue
            self.section_at.append(section)
            if not body:
                continue
            if "=" not in body:
                self.unknown.append(i)
                continue
            name, raw = body.split("=", 1)
            name = name.strip()
            if section == "REFLECTOR" and name == "TRANSCODER_IP":
                name = "TRANSCODER_HOST"
            key = find_key(section, name)
            if key is None:
                self.unknown.append(i)
                continue
            raw = raw.strip()
            if key.kind == APIKEY:
                ok = raw == "" or (32 <= len(raw) <= 256 and
                                   all(33 <= ord(c) < 127 for c in raw))
                value = raw if ok else ""
            else:
                ok, value = validate(key, raw)
            self.entries.setdefault(key.id, []).append(
                Entry(key, i, raw, ok, value if ok else ""))

    # ---- what xlxd uses -------------------------------------------------

    def value(self, key: Key) -> Optional[str]:
        """Value xlxd would read; None = not in the file (default).
        A bad line is ignored by xlxd, so the last valid one counts."""
        valid = [e for e in self.entries.get(key.id, []) if e.valid]
        return valid[-1].value if valid else None

    def effective(self, key: Key) -> str:
        v = self.value(key)
        return key.default if v is None else v

    def bad_lines(self, key: Key) -> List[Entry]:
        return [e for e in self.entries.get(key.id, []) if not e.valid]

    def snapshot(self) -> Dict[str, str]:
        return {k.id: self.effective(k) for k in KEYS}

    # ---- edits ----------------------------------------------------------

    def _section_span(self, section: str) -> Optional[Tuple[int, int]]:
        """(first line after the header, end) of a section, or None."""
        start = None
        for i, line in enumerate(self.lines):
            body = re.split(r"[#;]", line, 1)[0].strip()
            if body.startswith("["):
                sm = SECTION_RE.match(body)
                name = (sm.group(1) if sm else "").strip().upper()
                if start is not None:
                    return start, i
                if name == section.upper():
                    start = i + 1
        if start is not None:
            return start, len(self.lines)
        return None

    def with_value(self, key: Key, value: str) -> str:
        """Text of the file with key=value (value already validated)."""
        lines = list(self.lines)
        entries = self.entries.get(key.id, [])
        if entries:
            # Replace the last line (the one xlxd uses) and comment out any
            # earlier duplicates so the file says one thing only.
            last = entries[-1]
            for e in entries[:-1]:
                lines[e.line] = "#" + lines[e.line]
            old = lines[last.line]
            indent = old[:len(old) - len(old.lstrip())]
            comment = ""
            m = re.search(r"\s*[#;].*$", old)
            if m:
                comment = m.group(0)
            lines[last.line] = "{}{}={}{}".format(indent, key.name, value,
                                                   comment)
        elif key.id in self.examples:
            lines.insert(self.examples[key.id] + 1,
                         "{}={}".format(key.name, value))
        else:
            span = self._section_span(key.section)
            if span is None:
                while lines and lines[-1] == "":
                    lines.pop()
                lines += ["", "[{}]".format(key.section),
                          "{}={}".format(key.name, value), ""]
            else:
                end = span[1]
                while end > span[0] and lines[end - 1].strip() == "":
                    end -= 1
                lines.insert(end, "{}={}".format(key.name, value))
        return "\n".join(lines)

    def with_default(self, key: Key) -> str:
        """Text of the file with the key commented out (default value)."""
        lines = list(self.lines)
        for e in self.entries.get(key.id, []):
            lines[e.line] = "#" + lines[e.line]
        return "\n".join(lines)


# --------------------------------------------------------------------------
# Change planning (used by the bot for the preview and by the helper)
# --------------------------------------------------------------------------

class ChangeError(Exception):
    pass


def plan_change(ini: IniFile, section: str, name: str, op: str,
                value: str = "", editable: Optional[set] = None
                ) -> Tuple[Key, str, Optional[str], Optional[str]]:
    """Returns (key, new file text, old value, new value) for op "set" or
    "default". Values are None for "not in the file". editable = set of
    editable key ids (None = read POLICY_PATH). Raises ChangeError."""
    key = find_key(section, name)
    if key is None:
        raise ChangeError("unknown key {}.{}".format(section, name))
    if editable is None:
        editable = editable_ids()
    if key.id not in editable or key.id in HARD_LOCKED:
        raise ChangeError("{} is read-only from Telegram".format(key.name))
    old = ini.value(key)
    if op == "set":
        ok, norm = validate(key, value, for_edit=True)
        if not ok:
            raise ChangeError("{} must be {}".format(key.name, norm))
        if old == norm and not ini.bad_lines(key):
            raise ChangeError("{} is already {}".format(key.name,
                                                        shown(key, norm)))
        text = ini.with_value(key, norm)
        new = norm
    elif op == "default":
        if key.id in NO_DEFAULT:
            raise ChangeError("{} has no default".format(key.name))
        if not ini.entries.get(key.id):
            raise ChangeError("{} already uses the default".format(key.name))
        text = ini.with_default(key)
        new = None
    else:
        raise ChangeError("unknown operation {}".format(op))
    check_result(ini, IniFile(text), key, new)
    return key, text, old, new


def check_result(before: IniFile, after: IniFile, key: Key,
                 expected: Optional[str]) -> None:
    """The new file must change exactly one value, the expected one."""
    if after.value(key) != expected:
        raise ChangeError("internal check failed for {}".format(key.name))
    a, b = before.snapshot(), after.snapshot()
    others = [k for k in a if k != key.id and a[k] != b[k]]
    if others:
        raise ChangeError("internal check failed: would also change "
                          + ", ".join(others))
    if len(after.unknown) > len(before.unknown):
        raise ChangeError("internal check failed: new unknown lines")


def diff_values(before: IniFile, after: IniFile) -> List[Tuple[Key, str, str]]:
    """(key, old, new) for every effective value that differs, masked."""
    out = []
    for k in KEYS:
        if before.effective(k) != after.effective(k):
            out.append((k, shown(k, before.value(k)),
                        shown(k, after.value(k))))
    return out
