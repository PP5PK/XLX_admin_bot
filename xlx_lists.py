"""
xlx_lists.py - Reads, validates and edits the xlxd 2.7.2 list files:
xlxd.whitelist, xlxd.blacklist, xlxd.interlink and xlxd.terminal.

Shared by the bot (menus, preview) and by the root helper
xlx_admin_apply.py, which recomputes every change with this module.

How xlxd reads them (ccallsignlist.cpp, cpeercallsignlist.cpp,
cg3protocol.cpp):
  * one entry per line; leading/trailing blanks are trimmed; a line that
    starts with '#' is a comment. There are no comments after an entry:
    '#' there would be read as a token.
  * tokens are separated by spaces, tabs or commas
  * reading stops at a line of 256 characters or more, and the last line is
    ignored when the file does not end with a newline
  * callsigns are compared as written (upper case) and cut at 7 characters
    (the 8th becomes a module)
  * white/black/interlink are re-read every 30 s and the terminal options
    every 10 s, when the file's mtime changes; no restart is needed

Edits keep every comment and every other line as it is.

Only the Python standard library is used.
"""

import os
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

import xlx_ini

LISTS_DIR = "/xlxd"
NB_OF_MODULES = xlx_ini.NB_OF_MODULES
MAX_LINE = 250                  # xlxd stops reading at 256 characters
TOKEN_SPLIT = re.compile(r"[ ,\t]+")


@dataclass(frozen=True)
class ListDef:
    name: str           # whitelist, blacklist, interlink, terminal
    title: str
    icon: str
    help: str
    fmt: str            # input format shown to the admin
    reload: int         # seconds between xlxd's checks of the file
    log_re: str         # journal line written by xlxd after a reload

    @property
    def filename(self) -> str:
        return "xlxd." + self.name

    @property
    def policy_id(self) -> str:
        return "LISTS." + self.name.upper()


LISTS = {
    "whitelist": ListDef(
        "whitelist", "Whitelist", "\u2705",
        "Callsigns allowed to connect. Empty list = everybody is allowed; "
        "with one entry or more, only listed callsigns can connect.",
        "CALLSIGN [MODULES]  e.g. PP5PK, PY5* or PP5PK BD", 30,
        r"Gatekeeper loaded (\d+) lines from \S*xlxd\.whitelist"),
    "blacklist": ListDef(
        "blacklist", "Blacklist", "\u26D4",
        "Callsigns denied access, checked after the whitelist.",
        "CALLSIGN  e.g. N0CALL or LX*", 30,
        r"Gatekeeper loaded (\d+) lines from \S*xlxd\.blacklist"),
    "interlink": ListDef(
        "interlink", "Interlink", "\U0001F517",
        "Peers this reflector links to. An XLX peer must list this "
        "reflector too.",
        "XLXnnn host MODULES | YSFnnnnn host[:port] M | NXnnnnn host:port M "
        "| P25nnnnn host:port M | REFnnn/XRFnnn/DCSnnn host[:port] LR", 30,
        r"Gatekeeper loaded (\d+) lines from \S*xlxd\.interlink"),
    "terminal": ListDef(
        "terminal", "Terminal", "\U0001F4DF",
        "G3 terminal mode options (Icom terminal / access point): two fixed "
        "options, address and modules.",
        "address IP | modules LETTERS or *", 10,
        r"G3 handler loaded (\d+) options"),
}
ORDER = ["whitelist", "blacklist", "interlink", "terminal"]

# xlxd.terminal is not a list of entries but two options, each on its own
# line, "address <IPv4>" and "modules <letters or *>" (cg3protocol.cpp).
# They are written and removed as a pair: the file holds both or neither.
# Without them xlxd uses the defaults below.
TERMINAL_OPTIONS = {
    "address": ("Address", "IP the terminal route responder answers with, "
                "usually the reflector's own IP",
                "the address the request was sent to"),
    "modules": ("Modules", "module letters, e.g. BCD, or * for all",
                "* (all modules)"),
}


def path_of(name: str, folder: str = LISTS_DIR,
            ini_path: str = xlx_ini.INI_PATH) -> str:
    """The file xlxd reads for a list: [Files] <NAME>_PATH of xlxd.ini (or
    its default /xlxd/xlxd.<name>), which must be directly in /xlxd.
    folder stands for /xlxd (tests). Raises ListError for another place."""
    configured = "{}/{}".format(xlx_ini.LISTS_FOLDER, LISTS[name].filename)
    try:
        ini = xlx_ini.IniFile.load(ini_path)
        configured = ini.effective(
            xlx_ini.KEY_BY_ID["FILES.{}_PATH".format(name.upper())])
    except OSError:
        pass
    err = xlx_ini.check_list_path(configured)
    if err:
        raise ListError("{} in xlxd.ini is {}; the bot only edits lists "
                        "that are {}".format(name.upper() + "_PATH",
                                             configured, err))
    return os.path.join(folder, configured.rsplit("/", 1)[1])


class ListError(Exception):
    pass


# --------------------------------------------------------------------------
# Validation of one entry
# --------------------------------------------------------------------------

def _modules(token: str, what: str = "modules") -> str:
    """'*' or upper-case module letters, each once."""
    token = token.upper()
    if token == "*":
        return token
    last = chr(ord("A") + NB_OF_MODULES - 1)
    if not re.fullmatch(r"[A-Z]+", token) or any(c > last for c in token):
        raise ListError("{} must be letters A to {} or *".format(what, last))
    if len(set(token)) != len(token):
        raise ListError("{} {} has a letter twice".format(what, token))
    return token


def _host(text: str, port: str) -> str:
    """host, host:port; port is 'no', 'optional' or 'required'."""
    host, sep, num = text.partition(":")
    if sep and port == "no":
        raise ListError("no port here, the host only")
    if not sep and port == "required":
        raise ListError("the port is required, host:port")
    if not (xlx_ini._is_ipv4(host) or xlx_ini._is_hostname(host)):
        raise ListError("{} is not an IPv4 address or a hostname".format(
            host or "(empty)"))
    if sep:
        if not num.isdigit() or not 1 <= int(num) <= 65535:
            raise ListError("port must be 1 to 65535")
        return "{}:{}".format(host, int(num))
    return host


def _callsign(token: str) -> str:
    call = token.upper()
    if len(call) > 7:
        raise ListError("{} is too long: xlxd compares 7 characters at "
                        "most".format(call))
    if call == "*":
        return call
    if not re.fullmatch(r"[A-Z0-9/\-]*[A-Z0-9]\*?", call):
        raise ListError("{} is not a callsign (letters, digits, '/', '-', "
                        "and '*' only at the end)".format(call))
    return call


def normalize(name: str, text: str) -> str:
    """Validated entry as it will be written, or ListError."""
    text = text.strip()
    if not text or text.startswith("#"):
        raise ListError("empty entry")
    tokens = TOKEN_SPLIT.split(text)
    if name in ("whitelist", "blacklist"):
        if len(tokens) > 2:
            raise ListError("format: " + LISTS[name].fmt)
        call = _callsign(tokens[0])
        if len(tokens) == 2:
            if name == "blacklist":
                raise ListError("the blacklist has no module field: a "
                                "callsign is denied on every module")
            return "{} {}".format(call, _modules(tokens[1]))
        line = call
    elif name == "interlink":
        line = _interlink(tokens)
    elif name == "terminal":
        if len(tokens) != 2:
            raise ListError("format: " + LISTS[name].fmt)
        option = tokens[0].lower()
        if option == "address":
            if not xlx_ini._is_ipv4(tokens[1]):
                raise ListError("address must be an IPv4 address")
            line = "address " + tokens[1]
        elif option == "modules":
            line = "modules " + _modules(tokens[1])
        else:
            raise ListError("the options are 'address' and 'modules'")
    else:
        raise ListError("unknown list")
    if len(line) > MAX_LINE:
        raise ListError("entry too long")
    return line


def _interlink(tokens: List[str]) -> str:
    if len(tokens) != 3:
        raise ListError("format: CALLSIGN host MODULES")
    call = tokens[0].upper()
    host = tokens[1]
    mods = tokens[2].upper()
    if re.fullmatch(r"XLX[A-Z0-9]{3}", call):
        return "{} {} {}".format(call, _host(host, "no"), _modules(mods))
    m = re.fullmatch(r"(YSF|NX|P25)(\d{5})", call)
    if m:
        if not 1 <= int(m.group(2)) <= (99999 if m.group(1) == "YSF"
                                        else 65535):
            raise ListError("{} id out of range".format(m.group(1)))
        port = "optional" if m.group(1) == "YSF" else "required"
        if len(mods) != 1:
            raise ListError("{} peers take exactly one module".format(
                m.group(1)))
        return "{} {} {}".format(call, _host(host, port),
                                 _modules(mods, "module"))
    if re.fullmatch(r"(REF|XRF|DCS)\d{3}", call):
        if not re.fullmatch(r"[A-Z]{2}", mods):
            raise ListError("{} peers take two module letters: local "
                            "module then remote module, e.g. BC"
                            .format(call[:3]))
        _modules(mods[0], "local module")
        return "{} {} {}".format(call, _host(host, "optional"), mods)
    raise ListError("peer callsign must be XLXnnn, YSFnnnnn, NXnnnnn, "
                    "P25nnnnn, REFnnn, XRFnnn or DCSnnn")


def entry_key(name: str, line: str) -> str:
    """What makes two entries the same (callsign, peer or option)."""
    return TOKEN_SPLIT.split(line.strip())[0].upper()


# --------------------------------------------------------------------------
# File
# --------------------------------------------------------------------------

@dataclass
class Entry:
    line: int           # index in the line list
    text: str           # trimmed line


class ListFile:
    def __init__(self, name: str, text: str):
        if name not in LISTS:
            raise ListError("unknown list")
        self.name = name
        self.missing = False
        self.text = text
        self.lines = text.split("\n")
        self.entries: List[Entry] = []
        for i, raw in enumerate(self.lines):
            t = raw.strip(" \t\r")
            if t and not t.startswith("#"):
                self.entries.append(Entry(i, t))

    @classmethod
    def load(cls, name: str, folder: str = LISTS_DIR,
             ini_path: str = xlx_ini.INI_PATH) -> "ListFile":
        """A file that does not exist yet loads as an empty list
        (missing=True); the first entry added creates it."""
        try:
            with open(path_of(name, folder, ini_path), "rb") as fh:
                lf = cls(name, fh.read().decode("utf-8", errors="replace"))
        except FileNotFoundError:
            lf = cls(name, "")
            lf.missing = True
        return lf

    @property
    def digest(self) -> str:
        return xlx_ini.sha256(self.text.encode("utf-8"))

    def problems(self, entry: Entry) -> str:
        """Why xlxd may read an existing entry differently ('' = fine)."""
        try:
            norm = normalize(self.name, entry.text)
        except ListError as exc:
            return str(exc)
        if TOKEN_SPLIT.split(norm) != TOKEN_SPLIT.split(entry.text):
            return "xlxd reads it as: " + norm
        return ""

    def _render(self, lines: List[str]) -> str:
        # xlxd ignores a last line without a newline
        while len(lines) > 1 and lines[-1] == "" and lines[-2] == "":
            lines.pop()
        text = "\n".join(lines)
        if not text.endswith("\n"):
            text += "\n"
        return text

    def _entry(self, index: int, expected: Optional[str]) -> Entry:
        if not 0 <= index < len(self.entries):
            raise ListError("that entry no longer exists; open the list "
                            "again")
        e = self.entries[index]
        if expected is not None and e.text != expected:
            raise ListError("the list changed; open it again")
        return e

    def _check_duplicate(self, line: str, skip: Optional[int] = None):
        key = entry_key(self.name, line)
        for i, e in enumerate(self.entries):
            if i != skip and entry_key(self.name, e.text) == key:
                raise ListError("{} is already in the list (entry {}); "
                                "edit that one".format(key, i + 1))

    def with_added(self, text: str) -> Tuple[str, str]:
        line = normalize(self.name, text)
        self._check_duplicate(line)
        lines = list(self.lines)
        while lines and lines[-1].strip() == "":
            lines.pop()
        lines.append(line)
        return self._render(lines + [""]), line

    def with_edited(self, index: int, text: str,
                    expected: Optional[str] = None) -> Tuple[str, str]:
        e = self._entry(index, expected)
        line = normalize(self.name, text)
        if line == e.text:
            raise ListError("the entry is already {}".format(line))
        self._check_duplicate(line, skip=index)
        lines = list(self.lines)
        lines[e.line] = line
        return self._render(lines), line

    # ---- terminal options --------------------------------------------

    def option_lines(self, option: str) -> List[Entry]:
        return [e for e in self.entries
                if TOKEN_SPLIT.split(e.text)[0].lower() == option]

    def option_value(self, option: str) -> Optional[str]:
        """Value xlxd uses (the last line wins), None = not set."""
        lines = self.option_lines(option)
        if not lines:
            return None
        tokens = TOKEN_SPLIT.split(lines[-1].text)
        return tokens[1] if len(tokens) > 1 else None

    def with_pair(self, address: str,
                  modules: str) -> Tuple[str, List[str]]:
        """Writes 'address X' and 'modules Y' on consecutive lines, where
        the old option lines were, else after the commented examples, else
        at the end. Other option lines (duplicates) are dropped."""
        new = [normalize(self.name, "address " + address),
               normalize(self.name, "modules " + modules)]
        olds = [e for e in self.entries
                if TOKEN_SPLIT.split(e.text)[0].lower() in TERMINAL_OPTIONS]
        if [e.text for e in olds] == new:
            raise ListError("the terminal options are already {} / {}"
                            .format(*[n.split(" ", 1)[1] for n in new]))
        lines = list(self.lines)
        if olds:
            at = olds[0].line
        else:
            # after the commented examples ("#address 193.1.2.3")
            examples = [i for i, raw in enumerate(lines)
                        if re.match(r"^\s*#(address|modules)\s+\S+\s*$",
                                    raw)]
            if examples:
                at = examples[-1] + 1
            else:
                while lines and lines[-1].strip() == "":
                    lines.pop()
                at = len(lines)
        for e in sorted(olds, key=lambda e: -e.line):
            del lines[e.line]
            if e.line < at:
                at -= 1
        lines[at:at] = new
        return self._render(lines), new

    def without_pair(self) -> str:
        lines = list(self.lines)
        for e in sorted(self.entries, key=lambda e: -e.line):
            if TOKEN_SPLIT.split(e.text)[0].lower() in TERMINAL_OPTIONS:
                del lines[e.line]
        return self._render(lines)

    def with_removed(self, index: int,
                     expected: Optional[str] = None) -> Tuple[str, str]:
        e = self._entry(index, expected)
        lines = list(self.lines)
        del lines[e.line]
        return self._render(lines), e.text


def plan(lf: ListFile, op: str, value: str = "", index: int = -1,
         expected: Optional[str] = None,
         option: str = "") -> Tuple[str, List[str], List[str]]:
    """(new text, removed entries, added entries). Raises ListError.
    Terminal: op "pair" with value "<address> <modules>" (values only, the
    option names are added here) or "unpair"; both options always together.
    """
    if op in ("pair", "unpair"):
        if lf.name != "terminal":
            raise ListError("unknown operation")
        old = [e.text for e in lf.entries
               if TOKEN_SPLIT.split(e.text)[0].lower() in TERMINAL_OPTIONS]
        if op == "pair":
            parts = value.split()
            if len(parts) != 2:
                raise ListError("both values are needed: address and "
                                "modules")
            text, lines = lf.with_pair(parts[0], parts[1])
            return text, [o for o in old if o not in lines], \
                [n for n in lines if n not in old]
        if not old:
            raise ListError("the terminal options are not set")
        return lf.without_pair(), old, []
    if lf.name == "terminal":
        raise ListError("the terminal options are set one by one")
    if op == "add":
        text, line = lf.with_added(value)
        return text, [], [line]
    if op == "edit":
        old = lf._entry(index, expected).text
        text, line = lf.with_edited(index, value, expected)
        return text, [old], [line]
    if op == "remove":
        text, line = lf.with_removed(index, expected)
        return text, [line], []
    raise ListError("unknown operation")


def diff_entries(before: ListFile, after: ListFile):
    """(removed, added) entries between two versions of a list."""
    old = [e.text for e in before.entries]
    new = [e.text for e in after.entries]
    removed = [t for t in old if t not in new]
    added = [t for t in new if t not in old]
    return removed, added


def warnings(name: str, lf: ListFile, removed: List[str],
             added: List[str]) -> List[str]:
    """Consequences worth a line in the confirmation."""
    out = []
    count_after = len(lf.entries) - len(removed) + len(added)
    if name == "whitelist":
        if not lf.entries and added:
            out.append("This is the first whitelist entry: from now on ONLY "
                       "listed callsigns can connect.")
        if lf.entries and count_after == 0:
            out.append("The whitelist becomes empty: EVERYBODY can connect "
                       "again.")
        if "*" in [entry_key(name, a) for a in added]:
            out.append("'*' allows every callsign.")
    elif name == "blacklist":
        if "*" in [entry_key(name, a) for a in added]:
            out.append("'*' blocks EVERYBODY.")
    elif name == "interlink":
        gone = {entry_key(name, r) for r in removed}
        new = {entry_key(name, a) for a in added}
        for peer in sorted(gone):
            if peer in new:
                out.append("{} is disconnected and linked again with the "
                           "new settings within about 30 s.".format(peer))
            else:
                out.append("{} is disconnected within about 30 s."
                           .format(peer))
        for a in added:
            if a.startswith("XLX") and entry_key(name, a) not in gone:
                out.append("{}: the other reflector must list this one in "
                           "its interlink too.".format(entry_key(name, a)))
    elif name == "terminal":
        for a in added:
            if a.startswith("modules") and a != "modules *":
                out.append("G3 terminals on modules not listed are "
                           "disconnected.")
    return out
