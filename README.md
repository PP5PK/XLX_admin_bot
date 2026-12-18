# XLX_admin_bot

Administrative panel for an XLX reflector using a Telegram bot.

A small daemon that lets the reflector admins check and control
[xlxd](https://github.com/LX3JL/xlxd) 2.7.2+ from a private Telegram chat. It is a
separate project from the monitor bot
([Monitor_XLX_Telegram](https://github.com/PP5PK/Monitor_XLX_Telegram)) and uses its own
bot token, service and folders.

Only the Python standard library is used.

## Features

- **Reflector service**: status (state, PID, uptime, version, nodes and links), last
  journal lines, restart with confirmation.
- **xlxd.ini**: every key by section, with value in use, default, valid range and
  live/restart flag; change, back to default and undo, with backup.
- **Lists**: whitelist, blacklist and interlink (add, edit, remove, undo) and the terminal
  address/modules pair.
- **Server**: status, apt update / full-upgrade with the plan shown first, reboot with two
  confirmations and a "server is back" notice.
- **Bot activity**: audit log of every action, viewable from Telegram.
- **Safety**: private chat with listed admins only, the bot runs without root, every
  privileged action goes through a fixed root unit, an allow-list of what can be changed
  (`xlx_admin_keys`) and an installation check (`xlx_admin_check`).

## Menu and commands

Send `/menu` (or `/start`) to get a button menu, like the menus of @BotFather. It is
a single message that is edited in place as you move through it, with a **Back**
button on every submenu:

```
📡 XLX300 admin · Main menu
[ 📊 XLX Status ] [ 🖥 Server ]
[ ⚙️ Service ] [ 📜 Logs ]
[ 🛠 Configuration ] [ 📋 Lists ]

Server        → [ 📊 Server status ] [ 🔄 apt update ] [ ⬆️ apt full-upgrade ]
                [ 🔁 Reboot server ]   [ ⬅️ Back ]
Service       → [ 📊 XLX Status ] [ 🔄 Restart ]   [ ⬅️ Back ]
Logs          → [ 10 lines ] [ 20 lines ] [ 50 lines ] [ 🧾 Bot activity ]   [ ⬅️ Back ]
Configuration → [Reflector] [Network] [DPlus] [Ports] [YSF] [IMRS] [JSON] [Gain] [Files]
                [ ↩️ Undo last change ]   [ ⬅️ Back ]
Lists         → [ ✅ Whitelist ] [ ⛔ Blacklist ] [ 🔗 Interlink ] [ 📟 Terminal ]
  a list      → [ ➕ Add ] [ ✏️ Edit ] [ ➖ Remove ]  [ ↩️ Undo last change ]
Status / logs screens → [ 🔁 Refresh ] [ ⬅️ Back ]
```

**Idle screens go back to the main menu**: a menu, a picker or a result left without a
tap for 60 s turns back into the main menu; reading screens (XLX Status, Server status,
Logs, Bot activity) after 5 minutes. Every tap restarts the count. Confirmations, typed
values and the reboot name keep their own time limits and are never interrupted. Only the
newest menu message of the chat is followed. Set `ADMIN_MENU_IDLE_SECONDS` /
`ADMIN_READ_IDLE_SECONDS` (`0` = off).

The same actions can be typed as commands:

| Command | What it does |
| --- | --- |
| `/menu` | Button menu |
| `/status` | State of `xlxd.service` (active, PID, uptime, automatic restarts), xlxd version, number of nodes and links |
| `/logs [n]` | Last `n` lines of the xlxd journal (default 20, max 50) |
| `/restart` | Restarts `xlxd.service` after a **Confirm restart** button |
| `/config` | `xlxd.ini` settings, by section |
| `/lists` | Whitelist, blacklist, interlink and terminal files |
| `/server` | Server status, apt update / full-upgrade, reboot |
| `/activity` | Last changes made with the bot |
| `/cancel` | Stop typing a value |
| `/help` | List of commands |

The restart message says how many nodes and links will be disconnected. The button is
valid for 60 s, only once, and only for the admin who asked. After the restart the bot
reports the old and new PID and the `Starting xlxd` line of the log; if xlxd does not
come back, it sends the log lines written since the request.

## Server

**Server status** shows the host name, uptime, load, memory, disk use of `/` and the state
of `xlxd.service`.

**Reboot server** asks twice:

1. a **Confirm reboot** button, with what stops (the reflector, the monitor bot and this
   bot) and how many nodes and links will be disconnected;
2. the server name (for example `svrutz-dev`) typed as a message. Anything else, `/cancel`
   or no answer within 60 s stops.

The bot then drops `/run/xlx_admin_bot/reboot.request`; the root unit
`xlx_admin_reboot.path` starts `xlx_admin_reboot.service`, whose condition deletes the
request and checks that `SYSTEM.REBOOT` is allowed in `/etc/xlx_admin_bot.keys`, and runs
`systemctl reboot`. Who asked is kept in `/var/lib/xlx_admin_bot/reboot.json`: when the
bot starts after the boot, it tells that admin the server is back, after how long, and
whether xlxd is running (it waits up to 90 s for it). If the server is still up 3 minutes
after the request, the bot says the reboot did not happen.

## apt update and full-upgrade

- **apt update** asks for one confirmation, runs `apt-get update` and then lists the
  packages that can be upgraded (current → new version), with a **Review full-upgrade**
  button.
- **apt full-upgrade** first simulates the upgrade (`apt-get -s full-upgrade`, no root,
  nothing changes) and shows the plan: packages to be removed first, marked
  `⚠️ REMOVED`, then the upgraded ones and the new ones. Nothing to upgrade → it offers **apt update**.
- One **Confirm upgrade** runs it. Right before installing, the root helper simulates
  again and stops if the plan is not the one you confirmed (for example new versions
  arrived in between): what is installed is what you saw.
- It runs without questions and keeps your configuration files when a package brings a
  new one (`--force-confdef --force-confold`); `needrestart`, if installed, only lists.
  Packages may restart their services, xlxd included (stations drop for a moment).
- The message shows the progress (last line of the output, every 15 s). At the end it
  shows the result and the last lines; when Debian asks for a reboot
  (`/run/reboot-required`, e.g. a new kernel) it says which packages and offers
  **Reboot server**, which goes through the two confirmations.
- If another apt is running (unattended-upgrades) it waits up to 2 minutes for the lock,
  then says apt is busy. The job runs in `xlx_admin_apt.service`, apart from the bot: if
  the bot restarts during the upgrade, it reports the result when it is back.

Both can be locked with `xlx_admin_keys` (`SYSTEM.APT_UPDATE`, `SYSTEM.APT_UPGRADE`,
allowed by default). The whole apt output is in `journalctl -u xlx_admin_apt.service`.

## Bot activity

Every action is appended to `/var/log/xlx_admin_bot.log` (who, what, when, result) and also
written to the service journal (`journalctl -u xlx_admin_bot | grep AUDIT`).
**Logs › Bot activity** (or `/activity`) shows the last 15 changes made with the bot,
newest last, without the read-only actions (status, logs):

```
17/12 23:51 @pp5pk config_result ok
    YSF.DEFAULT_NODE_TX_FREQ: (default) -> 438500000 backup=xlxd.ini.20261217-235113
17/12 23:53 @pp5pk list_result ok
    blacklist add: + N0CALL backup=xlxd.blacklist.20261217-235321
```

## Editing xlxd.ini

**Configuration** follows the sections of `/xlxd/xlxd.ini`. A section lists its keys with
the value xlxd uses (`(default)` when the key is not in the file and xlxd falls back to
`main.h`); ✏️ keys can be changed, 🔒 keys are read-only from Telegram. A key shows its
description, value, default, valid range and whether it applies **live** or **needs a
restart**:

- on/off keys get `1` / `0` buttons, module keys get `A`…`Z` buttons, the others ask
  you to type the value as a message (`/cancel` stops);
- **Back to default** comments the line out, so xlxd uses its built-in default
  (not offered for `CALLSIGN`, which xlxd needs to start);
- every change shows the old and new value and the changed lines, and waits for
  **Confirm**; once saved, the result is shown on top of the section screen with the
  new values, ready for the next change;
- the YSF frequencies (`DEFAULT_NODE_TX_FREQ`, `DEFAULT_NODE_RX_FREQ`) must be typed in Hz
  with exactly 9 digits (`438500000`) and are also shown in MHz;
- after a live change the bot watches the journal and tells you when xlxd re-read the
  file (it checks every 3 minutes), including any line xlxd ignored; after a change that
  needs a restart it offers **Restart now**;
- **Undo last change** restores the backup made before the newest change, after showing
  what it will change. Repeating it walks further back.

Built-in list (used until you change it with `xlx_admin_keys`, see below):

| Section | Editable | Read-only |
| --- | --- | --- |
| `[Reflector]` | `CALLSIGN` (restart), `TRANSCODER_HOST` (live) | `LISTEN_IP` |
| `[Network]` | `DSCP_MARKING_ENABLE`, `DSCP_VALUE` (live) | |
| `[DPlus]` | `PEER_LOGIN_CALLSIGN` (restart) | |
| `[Ports]` | | all ports |
| `[YSF]` | `AUTOLINK_ENABLE`, `AUTOLINK_MODULE`, `DEFAULT_NODE_TX_FREQ`, `DEFAULT_NODE_RX_FREQ` (live) | |
| `[IMRS]` | `AUTOLINK_MODULE` (live) | |
| `[JSON]` | | `ENABLE`, `BIND_IP`, `APIKEY` (never shown, only "set" / "not set") |
| `[Gain]` | the four gains (live) | |
| `[Files]` | | all paths (can be allowed with `xlx_admin_keys`) |

## Editing the lists

**Lists** opens the four files xlxd reads from `/xlxd`. The whitelist, blacklist and
interlink show their entries, numbered (15 per page), with **Add**, **Edit**, **Remove**
and **Undo last change**:

- **Add** and **Edit** ask you to type the entry as a message, in the list's format;
  **Edit** and **Remove** first show the entries as buttons to pick one;
- the entry is checked against what xlxd accepts, and normalised (upper-case callsigns and
  modules); an entry that already exists must be edited instead of added twice;
- once saved, the result is shown on top of the list with its new entries;
- the confirmation shows the removed (`-`) and added (`+`) lines and what will happen,
  for example *first whitelist entry: from now on only listed callsigns can connect*,
  *`*` in the blacklist blocks everybody*, *XLX270 is disconnected*, or *the other
  reflector must list this one too*;
- comments and the other lines of the file are kept as they are; the file always ends
  with a newline (xlxd ignores a last line without one);
- xlxd re-reads the whitelist, blacklist and interlink within 30 s and the terminal options
  within 10 s, without a restart. The bot watches the journal and tells you when it did,
  with any interlink line xlxd skipped.

| List | Format | Examples |
| --- | --- | --- |
| Whitelist | `CALLSIGN [MODULES]` | `PP5PK`, `PY5*`, `PP5PK BD`, `*` |
| Blacklist | `CALLSIGN` (no modules: denied everywhere) | `N0CALL`, `LX*` |
| Interlink | `XLXnnn host MODULES` (no port) | `XLX270 158.64.26.132 ACD` |
| | `YSFnnnnn host[:port] M` (default port 42000) | `YSF12345 ysf.example.com:42000 B` |
| | `NXnnnnn host:port M`, `P25nnnnn host:port M` | `NX10200 nxdn.example.com:41400 B` |
| | `REFnnn` / `XRFnnn` / `DCSnnn host[:port] LR` (local + remote module) | `REF001 ref001.example.com EA` |

**Terminal** is not a list but two options that always go together, each on its own
line: the file holds both or neither.

```
address 94.141.97.97      ← IPv4 address, usually the reflector's own IP
modules *                 ← module letters such as BCD, or * for all
```

- With no options, **➕ Set address and modules** asks the address (step 1) and the
  modules (step 2), then writes both lines in one change. Only the values are asked; the
  bot writes `address` and `modules`.
- The address step offers a **Reflector IP** button with `LISTEN_IP` from `xlxd.ini`
  (when it is not `0.0.0.0`); the modules step offers **\* (all modules)**.
- With both set, **✏️ Address** and **✏️ Modules** change one value and keep the other;
  **➖ Remove both** removes the two lines (xlxd then answers with the address the request
  was sent to, on all modules).
- A file with only one of the two is flagged; **Set address and modules** completes it
  (with a **Keep** button for the value already there) or **Remove both** clears it.
- The pair goes right after the commented examples (`#address 193.1.2.3`,
  `#modules BCD`); duplicate lines are dropped when the pair is saved.

Callsigns have 7 characters at most, with `*` only at the end (xlxd compares 7 characters
and turns the 8th into a module). Every list can be made read-only with `xlx_admin_keys`.

Each list is the file named in `xlxd.ini` (`WHITELIST_PATH`, `BLACKLIST_PATH`,
`INTERLINK_PATH`, `TERMINAL_PATH`, default `/xlxd/xlxd.<list>`), shown on its screen. For
safety the file must be directly in `/xlxd/` and be a regular file (not a link): a path
elsewhere is refused when it is typed in the bot, and the root helper checks it again
before writing. A file that does not exist yet is created by the first entry added. After
changing one of these paths, xlxd reads the new file only after a restart, while the Lists
menu already edits it.

## Choosing the editable keys

Which keys and lists can be changed from Telegram is kept in `/etc/xlx_admin_bot.keys`,
outside the code, and edited on the server with `xlx_admin_keys` (as root):

```
xlx_admin_keys
```

It shows every key with a number, its state, whether it applies live or needs a
restart, and the value in use:

```
[Reflector]
  1 ✏️  editable REFLECTOR.CALLSIGN                 restart  XLX300
  2 🔒 locked   REFLECTOR.LISTEN_IP                restart  0.0.0.0
  3 ✏️  editable REFLECTOR.TRANSCODER_HOST          live     127.0.0.1
...
Number to switch, Enter to quit:
```

The four lists are at the end, in a `[Lists]` section (`LISTS.WHITELIST`,
`LISTS.BLACKLIST`, `LISTS.INTERLINK`, `LISTS.TERMINAL`), and the reboot in a `[System]`
section (`SYSTEM.REBOOT`, `SYSTEM.APT_UPDATE`, `SYSTEM.APT_UPGRADE`), all allowed by
default.

Type a number to switch that key between ✏️ editable and 🔒 locked (changes are marked
`*`), `s` to review and save, Enter to quit. ⛔ `JSON.APIKEY` can never be made editable.
The `[Files]` paths are 🔒 locked by default and can be allowed here; before a path is
changed, the bot says what else depends on it (`PIDFile=` in `xlxd.service`, the XML file
read by XLX Status, the monitor bot and dashboards). The bot and the root helper read the
file every time, so no restart is needed.

The same can be done without the menu:

| Command | What it does |
| --- | --- |
| `xlx_admin_keys list` | Table of all keys |
| `xlx_admin_keys allow DSCP_VALUE PORTS.YSF_PORT` | Make keys editable |
| `xlx_admin_keys deny REFLECTOR.CALLSIGN INTERLINK` | Make keys or lists read-only |
| `xlx_admin_keys reset` | Back to the built-in list |

A key name alone works when it is unique; `AUTOLINK_MODULE` exists in `[YSF]` and
`[IMRS]`, so it needs the section. Until the file exists the built-in list applies. The
file lists every key, `KEY` for editable and `-KEY` for read-only; a key added by a later
version of the bot gets its built-in default until you change it. The
file must belong to root and be writable only by root: otherwise every key is read-only
(the bot says so in the Configuration menu).

The key table, validation rules and live/restart flags follow `src/cconfig.cpp` of
xlxd 2.7.2 and live in `xlx_ini.py`. The defaults shown are the upstream `main.h` ones; a
binary built with a changed `main.h` uses its own.

## Security model

- **Who can use it**: only the numeric Telegram ids in `TG_ADMIN_IDS`, and only in a
  private chat with the bot. Messages and buttons from anyone else, or from groups, get
  no reply at all.
- **No root**: the bot runs as the system user `xlxadmin`. It reads the journal through
  the `systemd-journal` group and asks systemd for the service state, which needs no
  privilege.
- **Restart without root**: the bot only creates `/run/xlx_admin_bot/restart.request`.
  The root unit `xlx_admin_restart.path` sees the file and starts
  `xlx_admin_restart.service`, which deletes it and runs
  `systemctl restart xlxd.service`. The command is fixed in the unit and the content of
  the file is never read, so the bot cannot ask root for anything else.
- **xlxd.ini and lists without root**: the bot only asks for an operation (`set`,
  `default`, `undo`, `list_add`, `list_edit`, `list_remove`, `list_pair`, `list_unpair`,
  `list_undo`) in
  `/run/xlx_admin_bot/apply.request`. The root unit `xlx_admin_apply.path`
  starts `xlx_admin_apply.service`, which runs `xlx_admin_apply.py`. The helper takes no
  file content from the bot: it recomputes the new file itself, enforces the list of
  editable keys and the validation, refuses the change if the file changed since the
  preview (sha256), makes a dated backup, writes a temporary file and renames it over
  the file (owner and mode kept), and makes sure the mtime changes so xlxd reloads it. It
  only writes `/xlxd/xlxd.ini` and the four list files named in `xlxd.ini`, which must be
  regular files directly in `/xlxd` (links and other places are refused).
  The result goes to `/run/xlx_admin_apply/result.json`, a folder only root can write.
- **Reboot and apt without root**: the same pattern, with `xlx_admin_reboot.path` /
  `.service` (fixed `systemctl reboot`) and `xlx_admin_apt.path` / `.service`
  (`apt-get update` or `full-upgrade`, the upgrade only when its plan is the one the admin
  confirmed). Both check `/etc/xlx_admin_bot.keys` as root before acting.
- **Allow-list**: `/etc/xlx_admin_bot.keys` (root-owned, edited with `xlx_admin_keys`)
  says which keys, lists and server actions can be changed from Telegram; the root side
  enforces it, so even a compromised bot cannot give itself more.
- **Backups**: `/var/backups/xlx_admin_bot/xlxd.ini.YYYYMMDD-HHMMSS` (and
  `xlxd.whitelist.…`, `xlxd.interlink.…`…), mode 640, root:xlxadmin (the xlxd.ini ones
  contain the APIKEY). The newest 20 of each file are kept.
- **No surprise actions**: commands sent while the bot was stopped (older than 60 s at
  start-up) are dropped, and confirmation buttons stop working when the bot restarts.
- **Audit**: every action (who, what, when, result) is appended to
  `/var/log/xlx_admin_bot.log`, and actions that change something can also be posted to a
  Telegram chat or forum topic.
- **Token**: lives only in `/etc/xlx_admin_bot.env` (mode 600, outside the clone). The
  API URL contains the token, so it is never written to any log.

Log lines are shown as xlxd writes them, IP addresses included.

## Requirements

- xlxd 2.7.2 or newer running as `xlxd.service`
- Debian 12/13 with systemd, Python 3.8+
- A **new** bot from [@BotFather](https://t.me/BotFather) (do not reuse the monitor's token)
- The numeric Telegram id of each admin (for example from
  [@userinfobot](https://t.me/userinfobot))

## Installation

The commands below work in bash and in fish. Run them as root.

### 0. Create the bot on Telegram

Use a new bot for the admin panel, never the monitor's bot: each token can only be
polled by one program.

1. Open a chat with [@BotFather](https://t.me/BotFather) and send `/newbot`.
2. Send a display name, for example `XLX300 Admin`.
3. Send a username. It must be unique and end in `bot`, for example `xlx300_admin_bot`.
4. BotFather answers with the **token** (`123456789:AA...`). Keep it for step 1 below.
   Do not paste it in any other chat, issue or commit. If it leaks, send `/revoke` to
   BotFather, pick the bot and put the new token in `/etc/xlx_admin_bot.env`.
5. Recommended: send `/setjoingroups`, pick the bot and choose **Disable**, so nobody can
   add it to a group. (The bot ignores groups anyway; for an audit topic in a supergroup,
   see below.)
6. Optional: `/setdescription` and `/setuserpic` for the bot's profile. The command menu
   is set by the bot itself, only in the admins' chats.

Then, for **each admin**:

1. Get the numeric user id: open [@userinfobot](https://t.me/userinfobot) and send any
   message; it answers with `Id: 123456789`. The `@username` is not used, only the number.
2. Open the new bot (`t.me/<username>`) and press **Start**. A bot cannot start a chat by
   itself.

**Optional audit topic.** To get a copy of the audit lines in a group: temporarily
re-enable `/setjoingroups`, add the bot to the supergroup, make it an admin, then disable
joining again. The group id is `-100` followed by the number in a message link
(`https://t.me/c/1234567890/5` gives `-1001234567890`, topic `5`). Set
`TG_AUDIT_CHAT_ID` and `TG_AUDIT_THREAD_ID`. The bot only *posts* there; commands sent in
the group are ignored.

### 1. User, clone and configuration

```bash
useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin xlxadmin
cd /opt
git clone https://github.com/PP5PK/XLX_admin_bot.git xlx_admin_bot
install -m 600 /opt/xlx_admin_bot/xlx_admin_bot.env.example /etc/xlx_admin_bot.env
# edit /etc/xlx_admin_bot.env: TG_TOKEN, TG_ADMIN_IDS
```

### 2. Audit log

```bash
install -m 640 -o xlxadmin -g xlxadmin /dev/null /var/log/xlx_admin_bot.log
cp /opt/xlx_admin_bot/systemd/xlx_admin_bot.logrotate /etc/logrotate.d/xlx_admin_bot
```

### 3. Try it without Telegram

`--dry-run` reads commands from the keyboard as the first admin id and prints the
answers, with the buttons numbered: type a number to press a button. Status, logs,
Configuration and Lists screens and the previews are real; restart, changes to xlxd.ini
and the lists, apt and reboot are only simulated (nothing is written or run). This runs it
as `xlxadmin` with the same groups as the service, so permission problems show up here:

```bash
systemd-run --pty --quiet --uid=xlxadmin -p SupplementaryGroups=systemd-journal -p EnvironmentFile=/etc/xlx_admin_bot.env /usr/bin/python3 /opt/xlx_admin_bot/xlx_admin_bot.py --dry-run
```

Type `/menu` and then the numbers of the buttons, or `/status`, `/logs 5`, `/restart`,
`/config`. When the bot asks for a value, type it.
Ctrl-D quits.

### 4. xlxd.ini access and backups

The bot reads `xlxd.ini` through the group `xlxadmin`; nobody else needs to read it
(it holds the JSON APIKEY). `xlxd.service` runs as root, which reads the file whatever its
mode. First check that nothing else on the server reads it as another user:

```bash
grep -rlsF xlxd.ini /etc/systemd/system /etc/cron.d /usr/local/bin /usr/local/sbin /opt /var/www
ps -eo user,cmd | grep -i xlx
```

Then:

```bash
chgrp xlxadmin /xlxd/xlxd.ini
chmod 640 /xlxd/xlxd.ini
install -d -m 750 -o root -g xlxadmin /var/backups/xlx_admin_bot
```

Keep `/opt/xlx_admin_bot` owned by root and not writable by `xlxadmin`: the root helper
runs code from it.

Install the `xlx_admin_keys` and `xlx_admin_check` commands:

```bash
ln -sf /opt/xlx_admin_bot/xlx_admin_keys.py /usr/local/sbin/xlx_admin_keys
ln -sf /opt/xlx_admin_bot/xlx_admin_check.py /usr/local/sbin/xlx_admin_check
```

### 5. Services

```bash
cp /opt/xlx_admin_bot/xlx_admin_bot.service /etc/systemd/system/
cp /opt/xlx_admin_bot/systemd/xlx_admin_restart.path /opt/xlx_admin_bot/systemd/xlx_admin_restart.service /etc/systemd/system/
cp /opt/xlx_admin_bot/systemd/xlx_admin_apply.path /opt/xlx_admin_bot/systemd/xlx_admin_apply.service /etc/systemd/system/
cp /opt/xlx_admin_bot/systemd/xlx_admin_reboot.path /opt/xlx_admin_bot/systemd/xlx_admin_reboot.service /etc/systemd/system/
cp /opt/xlx_admin_bot/systemd/xlx_admin_apt.path /opt/xlx_admin_bot/systemd/xlx_admin_apt.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now xlx_admin_restart.path xlx_admin_apply.path xlx_admin_reboot.path xlx_admin_apt.path xlx_admin_bot
journalctl -u xlx_admin_bot -f
```

The `.service` units next to the `.path` ones (`xlx_admin_restart`, `xlx_admin_apply`,
`xlx_admin_reboot`, `xlx_admin_apt`) are not enabled: the path units start them.

## Checking the installation

`xlx_admin_check` (as root) checks everything this README installs and changes nothing:

- the clone: version, commit, local changes, new commits on GitHub (`--no-fetch` skips
  this), owned by root and not writable by others, and no real `.env` file inside it
  (`.gitignore` hides those from `git status`; a token must only be in `/etc`);
- every unit file: installed, identical to the clone, `daemon-reload` done, the `.path`
  units and the bot enabled and active, the last run of the root units;
- the running bot: same version as the clone (else it needs a restart), runs as
  `xlxadmin`;
- `/etc/xlx_admin_bot.env` (600, token and admin ids set, unknown setting names) compared
  with `xlx_admin_bot.env.example`: the settings not in your file (their default is in
  use, shown) and the ones set to something other than the default; the audit log, the
  logrotate rule, the two command links, `/etc/xlx_admin_bot.keys`;
- `/xlxd/xlxd.ini` (root:xlxadmin 640), the four lists at the paths named in `xlxd.ini`
  (allowed place, readable, ending with a newline) and the backup folder.

Each problem comes with the command that fixes it (it works in fish and bash). Exit code:
0 all OK, 1 warnings, 2 problems.

## Updating

```bash
cd /opt/xlx_admin_bot
git pull
systemctl restart xlx_admin_bot
xlx_admin_check
```

`xlx_admin_check` then says what else the new version needs (a new or changed unit file,
a link, a permission), with the command for each. New settings are documented in
`xlx_admin_bot.env.example`. Version notes, newest first:

- **0.7.6** – `xlx_admin_check` compares your `.env` with the example and looks for
  `.env` files inside the clone. Nothing to install.
- **0.7.5** – README reviewed; env example completed. Nothing to install.
- **0.7.4** – `[Files]` paths can be allowed with `xlx_admin_keys` (locked by default);
  the lists follow the paths in `xlxd.ini`. Nothing to install.
- **0.7.2** – the "server is back" notice comes with the main menu. Nothing to install.
- **0.7.1** – `xlx_admin_check`:
  `ln -sf /opt/xlx_admin_bot/xlx_admin_check.py /usr/local/sbin/xlx_admin_check`
- **0.7.0** – apt update / full-upgrade: install the apt units.

  ```bash
  cp /opt/xlx_admin_bot/systemd/xlx_admin_apt.path /opt/xlx_admin_bot/systemd/xlx_admin_apt.service /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now xlx_admin_apt.path
  ```

- **0.6.2** – idle screens go back to the main menu. Nothing to install.
- **0.6.0** – server status, reboot, bot activity: install the reboot units.

  ```bash
  cp /opt/xlx_admin_bot/systemd/xlx_admin_reboot.path /opt/xlx_admin_bot/systemd/xlx_admin_reboot.service /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now xlx_admin_reboot.path
  ```

- **0.5.x** – lists editor, terminal pair, 9-digit YSF frequencies. Nothing to install.
  The lists are editable by default, also with a policy file saved by 0.4.
- **0.4.0** – `xlx_admin_keys`:
  `ln -sf /opt/xlx_admin_bot/xlx_admin_keys.py /usr/local/sbin/xlx_admin_keys`
- **0.3.0** – xlxd.ini editor: run installation step 4, then install the apply units.

  ```bash
  cp /opt/xlx_admin_bot/systemd/xlx_admin_apply.path /opt/xlx_admin_bot/systemd/xlx_admin_apply.service /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now xlx_admin_apply.path
  ```

## Configuration

All settings are environment variables in `/etc/xlx_admin_bot.env`.

| Variable | Default | Description |
| --- | --- | --- |
| `TG_TOKEN` | | **Required.** Token of the admin bot |
| `TG_ADMIN_IDS` | | **Required.** Numeric user ids allowed to use the bot |
| `TG_AUDIT_CHAT_ID` | | Chat or supergroup (`-100…`) that receives a copy of the audit lines |
| `TG_AUDIT_THREAD_ID` | | Topic of a forum group for the audit (General is `1` or empty) |
| `ADMIN_AUDIT_READS_TO_TG` | `0` | Also post `/status` and `/logs` to the audit chat |
| `XLX_SERVICE` | `xlxd.service` | Unit shown by `/status` and `/logs` |
| `XLX_XML_PATH` | `/var/log/xlxd.xml` | XML status file (version, nodes, links) |
| `ADMIN_AUDIT_LOG` | `/var/log/xlx_admin_bot.log` | Audit file |
| `ADMIN_STATE_FILE` | `/var/lib/xlx_admin_bot/state.json` | Telegram update offset |
| `ADMIN_RESTART_REQUEST` | `/run/xlx_admin_bot/restart.request` | Must match `PathExists=` in `xlx_admin_restart.path` |
| `ADMIN_CONFIRM_SECONDS` | `60` | Lifetime of the confirmation button |
| `ADMIN_RESTART_WAIT_SECONDS` | `45` | How long to wait for xlxd to come back |
| `ADMIN_LOGS_DEFAULT` | `20` | Lines shown by `/logs` |
| `ADMIN_LOGS_MAX` | `50` | Maximum for `/logs n` |
| `XLX_INI_PATH` | `/xlxd/xlxd.ini` | File the bot reads (the helper always writes `/xlxd/xlxd.ini`) |
| `ADMIN_APPLY_REQUEST` | `/run/xlx_admin_bot/apply.request` | Must match `xlx_admin_apply.path` |
| `ADMIN_APPLY_RESULT` | `/run/xlx_admin_apply/result.json` | Written by the helper |
| `ADMIN_BACKUP_DIR` | `/var/backups/xlx_admin_bot` | Backups (read for Undo) |
| `ADMIN_APPLY_WAIT_SECONDS` | `20` | How long to wait for the helper |
| `ADMIN_RELOAD_WATCH_SECONDS` | `240` | How long to wait for xlxd to re-read the file |
| `ADMIN_INPUT_SECONDS` | `120` | How long the bot waits for a typed value |
| `ADMIN_MENU_IDLE_SECONDS` | `60` | Idle time before a menu goes back to the main menu (`0` = off) |
| `ADMIN_READ_IDLE_SECONDS` | `300` | Same for status, logs and activity screens (`0` = off) |
| `XLX_LISTS_DIR` | `/xlxd` | Folder the bot reads the lists from (the helper always writes `/xlxd`) |
| `XLX_POLICY_PATH` | `/etc/xlx_admin_bot.keys` | Policy file the bot reads (the helper always reads `/etc/xlx_admin_bot.keys`) |
| `ADMIN_REBOOT_REQUEST` | `/run/xlx_admin_bot/reboot.request` | Must match `xlx_admin_reboot.path` |
| `ADMIN_REBOOT_STATE` | `/var/lib/xlx_admin_bot/reboot.json` | Who asked for a reboot, read at the next start |
| `ADMIN_APT_REQUEST` | `/run/xlx_admin_bot/apt.request` | Must match `xlx_admin_apt.path` |
| `ADMIN_APT_RESULT` | `/run/xlx_admin_apt/result.json` | Written by the apt helper |
| `ADMIN_APT_STATE` | `/var/lib/xlx_admin_bot/apt.json` | Running apt job, read at the next start |

`XLX_SERVICE` only changes what the bot reads: the restart unit always restarts
`xlxd.service`. Edit `systemd/xlx_admin_restart.service` if your unit has another name.

## Audit log format

```
2026-12-17T18:02:11-03:00 user=123456789 (@pp5pk) action=restart_requested detail=4 nodes and 1 link will be disconnected
2026-12-17T18:02:15-03:00 user=123456789 (@pp5pk) action=restart_confirmed
2026-12-17T18:02:19-03:00 user=123456789 (@pp5pk) action=restart_result result=ok detail=pid 712 -> 15873
```

Actions: `status`, `logs`, `restart_requested`, `restart_confirmed`, `restart_cancelled`,
`restart_expired`, `restart_result` (`ok`, `not_running`, `no_restart` or `failed`),
`config_requested`, `config_confirmed`, `config_cancelled`, `config_expired`,
`config_result` (`ok`, `refused`, `no_answer` or `failed`), the same five
`list_…` actions for the lists, `server_status`, and `reboot_requested`,
`reboot_confirmed`, `reboot_cancelled`, `reboot_expired`, `reboot_result` (`ok`,
`xlxd_down`, `no_reboot`, `failed`), and `apt_requested`, `apt_confirmed`,
`apt_cancelled`, `apt_expired`, `apt_result` (`ok`, `failed`, `no_start`). A config
line names the key, the old and new value and the backup file; a list line names the list and the removed (`-`) and added (`+`)
entries.

## Troubleshooting

- **The bot does not answer**: check that your id is in `TG_ADMIN_IDS` and that you are
  in a private chat with the bot. Unauthorised messages are only visible with
  `--verbose`.
- **`/logs` says `journalctl failed` or shows nothing**: the service user is not in
  `systemd-journal` (see `SupplementaryGroups=` in the unit).
- **"No restart seen"**: `systemctl status xlx_admin_restart.path` must be active; see
  `journalctl -u xlx_admin_restart.service`.
- **"Another instance is polling with this token"**: two processes use the same token,
  for example a forgotten dry-run or the monitor's token pasted by mistake.
- **"Cannot read /xlxd/xlxd.ini (permission denied)"**: step 4 (group `xlxadmin`,
  mode 640).
- **"No answer from the helper"**: `systemctl status xlx_admin_apply.path` must be active;
  see `journalctl -u xlx_admin_apply.service`.
- **"xlxd.ini changed on the server after the preview"**: someone edited the file between
  the preview and **Confirm**; open the key again.
- **"apt-get … did not start"**: `systemctl status xlx_admin_apt.path` must be active.
- **"apt is busy"**: another apt or unattended-upgrades held the lock for 2 minutes; try
  later.
- **"The server did not reboot within 3 min"**: `systemctl status xlx_admin_reboot.path`
  must be active; `journalctl -u xlx_admin_reboot.service` says if `SYSTEM.REBOOT` is
  locked.
- **"Everything is read-only"** in Configuration: `/etc/xlx_admin_bot.keys` must be
  `root:root`, mode 644.
- **"No change made by the bot to undo"**: Undo only restores backups made by the bot.
- **"… is already in the list; edit that one"**: each callsign, peer or terminal option
  can appear once; use **Edit**.
- **`URLError` warnings**: the server could not reach `api.telegram.org`; the bot keeps
  retrying. The error text is not logged on purpose, because the request URL contains
  the token.

## Files

| In the repository | Installed as / used at | Runs as |
| --- | --- | --- |
| `xlx_admin_bot.py` | `/opt/xlx_admin_bot/` (clone), `xlx_admin_bot.service` | xlxadmin |
| `xlx_ini.py`, `xlx_lists.py`, `xlx_apt.py` | modules shared by the bot and the helper | — |
| `xlx_admin_apply.py` | run by the `xlx_admin_apply`, `xlx_admin_reboot`, `xlx_admin_apt` units | root |
| `xlx_admin_keys.py` | `/usr/local/sbin/xlx_admin_keys` (link) | root |
| `xlx_admin_check.py` | `/usr/local/sbin/xlx_admin_check` (link) | root |
| `xlx_admin_bot.service` | `/etc/systemd/system/` | |
| `systemd/xlx_admin_{restart,apply,reboot,apt}.{path,service}` | `/etc/systemd/system/` | root |
| `systemd/xlx_admin_bot.logrotate` | `/etc/logrotate.d/xlx_admin_bot` | |
| `xlx_admin_bot.env.example` | template of `/etc/xlx_admin_bot.env` (600) | |

Data: `/var/lib/xlx_admin_bot/` (Telegram offset, reboot and apt state),
`/run/xlx_admin_bot/` (requests to the root units), `/run/xlx_admin_apply/` and
`/run/xlx_admin_apt/` (results), `/var/backups/xlx_admin_bot/` (backups),
`/var/log/xlx_admin_bot.log` (audit), `/etc/xlx_admin_bot.keys` (allow-list).

## Development notes

- Code, comments, bot texts and documentation are in English; Python standard library
  only; the bot never runs as root.
- **Anything that adds, moves or renames a file, unit, link or folder of the installation
  must also update `xlx_admin_check.py`** (so it checks the new item and prints the fix),
  this README (installation, Files table, version note) and the version number, and the
  release note must say to run `xlx_admin_check` on the server after `git pull`.
- A new privileged action goes through a fixed root unit and `xlx_admin_apply.py`, which
  re-checks it and `/etc/xlx_admin_bot.keys`; the request file never carries a command or
  file content.
- New settings go into `xlx_admin_bot.env.example` (the check flags unknown names).
- Test with `--dry-run` before releasing.

## Adding menus

Menus are declared in `MENUS` in `xlx_admin_bot.py`: each entry has a title, a parent
(for the Back button) and rows of `(label, data)` buttons. `m:<menu>` opens a submenu and
`a:<action>:<arg>:<menu to go back to>` runs an action, handled in
`AdminBot.run_action()`. The Configuration screens are built from `xlx_ini.KEYS`
(`c:` buttons, see the comment above `MENUS`); which keys are editable comes from
`/etc/xlx_admin_bot.keys`. The Lists screens use `l:` buttons and `xlx_lists.py`.
Button data is limited by Telegram to 64 bytes.

## License

[The Unlicense](LICENSE)
