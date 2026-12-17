# XLX_admin_bot

Administrative panel for an XLX reflector using a Telegram bot.

A small daemon that lets the reflector admins check and control
[xlxd](https://github.com/LX3JL/xlxd) 2.7.2+ from a private Telegram chat. It is a
separate project from the monitor bot
([Monitor_XLX_Telegram](https://github.com/PP5PK/Monitor_XLX_Telegram)) and uses its own
bot token, service and folders.

Only the Python standard library is used.

## Menu and commands

Send `/menu` (or `/start`) to get a button menu, like the menus of @BotFather. It is
a single message that is edited in place as you move through it, with a **Back**
button on every submenu:

```
📡 XLX300 admin · Main menu
[ 📊 Status ]
[ ⚙️ Service ] [ 📜 Logs ]

Service  → [ 📊 Status ] [ 🔄 Restart ]   [ ⬅️ Back ]
Logs     → [ 10 lines ] [ 20 lines ] [ 50 lines ]   [ ⬅️ Back ]
Status / logs screens → [ 🔁 Refresh ] [ ⬅️ Back ]
```

The same actions can be typed as commands:

| Command | What it does |
| --- | --- |
| `/menu` | Button menu |
| `/status` | State of `xlxd.service` (active, PID, uptime, automatic restarts), xlxd version, number of nodes and links |
| `/logs [n]` | Last `n` lines of the xlxd journal (default 20, max 50) |
| `/restart` | Restarts `xlxd.service` after a **Confirm restart** button |
| `/help` | List of commands |

The restart message says how many nodes and links will be disconnected. The button is
valid for 60 s, only once, and only for the admin who asked. After the restart the bot
reports the old and new PID and the `Starting xlxd` line of the log; if xlxd does not
come back, it sends the log lines written since the request.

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
answers, with the buttons numbered: type a number to press a button. `/status` and `/logs` are real; the restart is only simulated. This runs it as
`xlxadmin` with the same groups as the service, so permission problems show up here:

```bash
systemd-run --pty --quiet --uid=xlxadmin -p SupplementaryGroups=systemd-journal -p EnvironmentFile=/etc/xlx_admin_bot.env /usr/bin/python3 /opt/xlx_admin_bot/xlx_admin_bot.py --dry-run
```

Type `/menu` and then the numbers of the buttons, or `/status`, `/logs 5`, `/restart`.
Ctrl-D quits.

### 4. Services

```bash
cp /opt/xlx_admin_bot/xlx_admin_bot.service /etc/systemd/system/
cp /opt/xlx_admin_bot/systemd/xlx_admin_restart.path /opt/xlx_admin_bot/systemd/xlx_admin_restart.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now xlx_admin_restart.path xlx_admin_bot
journalctl -u xlx_admin_bot -f
```

`xlx_admin_restart.service` is not enabled: the path unit starts it.

## Updating

```bash
cd /opt/xlx_admin_bot
git pull
systemctl restart xlx_admin_bot
```

If a unit file changed in the update, copy it again and run `systemctl daemon-reload`
before the restart. New settings are documented in `xlx_admin_bot.env.example`.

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

`XLX_SERVICE` only changes what the bot reads: the restart unit always restarts
`xlxd.service`. Edit `systemd/xlx_admin_restart.service` if your unit has another name.

## Audit log format

```
2026-12-17T18:02:11-03:00 user=123456789 (@pp5pk) action=restart_requested detail=4 nodes and 1 link will be disconnected
2026-12-17T18:02:15-03:00 user=123456789 (@pp5pk) action=restart_confirmed
2026-12-17T18:02:19-03:00 user=123456789 (@pp5pk) action=restart_result result=ok detail=pid 712 -> 15873
```

Actions: `status`, `logs`, `restart_requested`, `restart_confirmed`, `restart_cancelled`,
`restart_expired`, `restart_result` (`ok`, `not_running`, `no_restart` or `failed`).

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
- **`URLError` warnings**: the server could not reach `api.telegram.org`; the bot keeps
  retrying. The error text is not logged on purpose, because the request URL contains
  the token.

## Adding menus

Menus are declared in `MENUS` in `xlx_admin_bot.py`: each entry has a title, a parent
(for the Back button) and rows of `(label, data)` buttons. `m:<menu>` opens a submenu and
`a:<action>:<arg>:<menu to go back to>` runs an action, handled in
`AdminBot.run_action()`. Button data is limited by Telegram to 64 bytes.

## Roadmap

- Phase 2: edit `xlxd.ini` (allowed keys only, APIKEY masked), whitelist, blacklist,
  interlink and terminal files, with backup, validation, atomic write and undo.

## License

[The Unlicense](LICENSE)
