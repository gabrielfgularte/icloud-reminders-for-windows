# iCloud Reminders for Windows

Bring your Apple / iCloud **Reminders** to Windows.

The first piece shows them **inside the Windows 11 notification center**
(Win+N), between the notification list and the calendar - with tabs for smart
lists (Urgent, Today, Scheduled, Flagged, All, Completed) and for your own lists.
It fits in like a native panel, follows the order you see in the Reminders app
and updates in the background. More pieces are planned - see the
[roadmap](ROADMAP.md).

![Reminders card in the Windows 11 notification center](docs/screenshot.png)

Today the project has two parts:

| Part | What it does |
|---|---|
| [`collector/`](collector) | A small Python program that signs in to iCloud (with two-factor authentication), keeps a local copy of your reminders up to date and writes `reminders.json`. Every Windows integration reads this file. |
| [`mod/`](mod) | A [Windhawk](https://windhawk.net) mod that draws the Reminders card in the notification center. It only reads `reminders.json` and never touches the network. |

Why a collector? Apple has no public Reminders API on Windows, and reminders
created after the iOS 13 upgrade no longer sync over CalDAV. The collector uses
iCloud's web (CloudKit) API through [pyicloud](https://github.com/timlaing/pyicloud).

## Features

- Tabs for smart lists and any of your lists, in the order you choose
- Same order as the Reminders app: each list's manual order, and the order you
  drag reminders into in smart lists such as Today
- Due dates in your language ("Today, 14:00", "Tomorrow"...), overdue in red,
  flagged and urgent markers, list colors
- Incremental sync: after the first download, each refresh only asks iCloud for
  what changed (about a second)
- English and Portuguese (Brazil)

## Requirements

- Windows 11
- Python 3.10 or newer
- [Windhawk](https://windhawk.net)
- An Apple ID with two-factor authentication (physical security keys are not supported)

## Setup

### 1. Collector

```powershell
cd path\to\icloud-reminders-for-windows\collector
py -m pip install -r requirements.txt
py reminders_collector.py login     # Apple ID, password, then the 2FA code from your iPhone
py reminders_collector.py test      # prints your lists and reminders
py reminders_collector.py install   # notification center read access + start with Windows
```

The first sync downloads all your reminders once, including completed ones; with
a long history it can take a minute or two.

Your password is stored in Windows Credential Manager and the iCloud session in
`%LOCALAPPDATA%\iCloudRemindersForWindows\session`. Nothing is sent anywhere other
than Apple.

### 2. Windhawk mod

Install **iCloud Reminders in Notification Center** from the Windhawk catalog,
or: Windhawk → *Create a New Mod* → paste
[`mod/icloud-reminders-notification-center.wh.cpp`](mod/icloud-reminders-notification-center.wh.cpp)
→ *Compile Mod* → *Exit Editing Mode*.

Open the notification center with **Win+N**.

## Configuration

**Tabs, order and appearance** - in the mod's *Settings* in Windhawk. Each tab
is a smart list or one of your lists (type *List* + its name). Default tabs:
Urgent, Today, Scheduled, All.

**What gets exported** - `%LOCALAPPDATA%\iCloudRemindersForWindows\config.json`:

| Key | Default | Meaning |
|---|---|---|
| `refresh_seconds` | `120` | How often iCloud is checked |
| `locale` | `auto` | Date labels: `auto`, `en` or `pt` |
| `ignored_lists` | `[]` | List names never exported |
| `include_subtasks` | `false` | Export subtasks too |
| `completed_days` | `7` | Export reminders completed in the last N days (`0` disables) |
| `max_completed` | `50` | Cap for completed reminders |
| `lists_refresh_minutes` | `10` | Fallback refresh of list names and colors |

Run `py reminders_collector.py install` again after editing, to restart the collector.

## Commands

```
py reminders_collector.py paths         # where config, data and logs live
py reminders_collector.py resync        # discard the local copy and download everything again
py reminders_collector.py uninstall     # stop and remove from startup
py reminders_collector.py logout        # delete the saved session and password
py reminders_collector.py inspect       # diagnostics: record types in your Reminders zone
py reminders_collector.py inspect-sort  # diagnostics: custom orders stored by the app
```

## How the mod fits into the notification center

The notification center window is as tall as the screen; Windows shows only its
bottom part through a window region sized from its own panels. The mod places
the card where the notification list meets the calendar, reserves room for it
below the notification list, and grows the visible region by the card's height.
The card copies the notification center's own materials, fonts and scrollbar so
it looks native.

## Troubleshooting

- **"No permission to read reminders.json"** - run `install` again. It grants
  read access to *ALL APPLICATION PACKAGES* on the data folder, because the
  notification center is a sandboxed app.
- **"iCloud session expired"** - run `login` again.
- **The first Win+N after installing or updating the mod hangs** - Windows
  restarts the notification center; the next opens are normal.
- **The card doesn't appear** - enable logging for the mod in Windhawk, open
  Win+N and look for `Card inserted` in the log.
- **Collector log** - `%LOCALAPPDATA%\iCloudRemindersForWindows\collector.log`.

## Roadmap

See [ROADMAP.md](ROADMAP.md): reminder details, completing, creating and editing
reminders, and better tab settings.

## License

[GPL-3.0](LICENSE.md). The mod's technique for reaching the notification
center's XAML follows the GPL-3.0 Windhawk mods *Agenda in Calendar View* and
*Windows 11 Notification Center Styler*.
