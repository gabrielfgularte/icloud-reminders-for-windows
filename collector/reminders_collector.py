"""
iCloud Reminders for Windows - collector
===================================

Fetches your Apple Reminders from iCloud (CloudKit, through the `pyicloud`
library) and writes a `reminders.json` file. The Windhawk mod
"iCloud Reminders in Notification Center" reads that file and shows the
reminders between the notification list and the calendar on Windows 11.

The collector only exports data. Everything about *presentation* (which tabs
are shown, their order, which one opens by default) is configured in the
Windhawk mod settings, so changing tabs never requires touching this script.

Commands:
    python reminders_collector.py login      Sign in to iCloud (password + 2FA code). Once.
    python reminders_collector.py test       Fetch once and print a summary.
    python reminders_collector.py install    Grant the notification center read access to
                                             the data folder, start with Windows, start now.
    python reminders_collector.py run        Keep refreshing (what the startup shortcut runs).
    python reminders_collector.py uninstall  Remove the startup shortcut and stop the collector.
    python reminders_collector.py logout     Delete the saved session and password.
    python reminders_collector.py resync     Discard the local copy and download everything again.
    python reminders_collector.py paths      Show where config, data and logs live.

Diagnostics:
    python reminders_collector.py inspect       List the record types in your Reminders zone.
    python reminders_collector.py inspect-sort  Show the custom orders stored by the app.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

__version__ = "1.0.1"

APP_NAME = "iCloudRemindersForWindows"
LEGACY_APP_NAMES = ["iCloudRemindersWidget"]  # data folders of older versions
LEGACY_STARTUP_LINKS = ["iCloud Reminders Widget.lnk"]
DATA_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "AppData" / "Local" / APP_NAME
SESSION_DIR = DATA_DIR / "session"
CONFIG_FILE = DATA_DIR / "config.json"
OUTPUT_FILE = DATA_DIR / "reminders.json"
LOG_FILE = DATA_DIR / "collector.log"
STATE_FILE = DATA_DIR / "state.json"  # local copy of your reminders + sync token
STATE_VERSION = 1
STARTUP_LINK_NAME = "iCloud Reminders for Windows.lnk"
SCHEMA_VERSION = 2

DEFAULT_CONFIG: dict[str, Any] = {
    "apple_id": "",
    "refresh_seconds": 120,             # how often open reminders are fetched
    "locale": "auto",                   # "auto", "en" or "pt" (date labels in the JSON)
    "include_subtasks": False,
    "ignored_lists": [],                # list names never exported, e.g. ["Groceries"]
    "completed_days": 7,                # export reminders completed in the last N days (0 = none)
    "max_completed": 50,
    "lists_refresh_minutes": 10,        # how often list names/colors are re-read
}

# Default Reminders colors, used when a list only carries a symbolic color name.
SYMBOLIC_COLORS = {
    "red": "#FF3B30", "orange": "#FF9500", "yellow": "#FFCC00", "green": "#34C759",
    "blue": "#007AFF", "purple": "#AF52DE", "brown": "#A2845E", "pink": "#FF2D55",
    "lightblue": "#5AC8FA", "teal": "#30B0C7", "gray": "#8E8E93", "grey": "#8E8E93",
}

STRINGS = {
    "en": {
        "weekdays": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "today": "Today", "tomorrow": "Tomorrow", "yesterday": "Yesterday",
        "date": "%m/%d", "date_year": "%m/%d/%Y", "time": "%I:%M %p",
        "completed": "Completed",
        "auth_required": "iCloud session expired. Run: python reminders_collector.py login",
        "update_failed": "Update failed",
        "signed_out": "Signed out of iCloud.",
        "starting": "Waiting for the first update…",
    },
    "pt": {
        "weekdays": ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"],
        "today": "Hoje", "tomorrow": "Amanhã", "yesterday": "Ontem",
        "date": "%d/%m", "date_year": "%d/%m/%Y", "time": "%H:%M",
        "completed": "Concluído",
        "auth_required": "A sessão do iCloud expirou. Rode: python reminders_collector.py login",
        "update_failed": "Falha ao atualizar",
        "signed_out": "Desconectado do iCloud.",
        "starting": "Aguardando a primeira atualização…",
    },
}

log = logging.getLogger("reminders_collector")


# ----------------------------------------------------------------- helpers

def setup_logging(to_console: bool) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    handler = RotatingFileHandler(LOG_FILE, maxBytes=512_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    if to_console and sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(console)


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception as exc:  # noqa: BLE001
            log.warning("Invalid config.json (%s); using defaults", exc)
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def resolve_locale(cfg: dict[str, Any]) -> str:
    value = str(cfg.get("locale", "auto")).lower()
    if value in STRINGS:
        return value
    if os.name == "nt":
        try:
            import ctypes
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            if lang_id & 0x3FF == 0x16:  # LANG_PORTUGUESE
                return "pt"
        except Exception:  # noqa: BLE001
            pass
    return "en"


def local_tz():
    try:
        from tzlocal import get_localzone
        return get_localzone()
    except Exception:  # noqa: BLE001
        return datetime.now().astimezone().tzinfo


def write_output(payload: dict[str, Any]) -> None:
    """Atomic write, so the mod never reads a half-written file."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(tmp, OUTPUT_FILE)
            return
        except PermissionError:
            time.sleep(0.2 * (attempt + 1))
    log.error("Could not replace %s (file in use?)", OUTPUT_FILE)


def read_previous_payload() -> dict[str, Any]:
    try:
        data = json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))
        if data.get("version") == SCHEMA_VERSION:
            return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def _iso_to_ts(value: Any, default: datetime) -> int:
    """Unix time of an ISO timestamp from an older payload (falls back to `default`)."""
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=local_tz())
        return int(dt.timestamp())
    except (TypeError, ValueError):
        return int(default.timestamp())


def status_payload(status: str, message: str, keep_data: bool = True) -> dict[str, Any]:
    """Payload for non-OK states; keeps the last known reminders so the widget still has content."""
    now = datetime.now(local_tz())
    previous = read_previous_payload() if keep_data else {}
    return {
        "version": SCHEMA_VERSION,
        "status": status,
        "message": message,
        "updated_at": previous.get("updated_at", now.isoformat(timespec="seconds")),
        "updated_ts": previous.get("updated_ts") or _iso_to_ts(previous.get("updated_at"), now),
        "updated_text": previous.get("updated_text", ""),
        "checked_at": now.isoformat(timespec="seconds"),
        "locale": previous.get("locale", "en"),
        "lists": previous.get("lists", []),
        "counts": previous.get("counts", {}),
        "items": previous.get("items", []),
    }


# -------------------------------------------------------------- iCloud

def make_service(cfg: dict[str, Any], password: str | None = None):
    from pyicloud import PyiCloudService
    from pyicloud.utils import get_password_from_keyring

    apple_id = cfg.get("apple_id", "").strip()
    if not apple_id:
        raise RuntimeError("Apple ID not configured. Run: python reminders_collector.py login")
    if password is None:
        try:
            password = get_password_from_keyring(apple_id)
        except Exception:  # noqa: BLE001
            password = None
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    return PyiCloudService(
        apple_id,
        password=password,
        cookie_directory=str(SESSION_DIR),
        with_family=False,
    )


def needs_2fa(api) -> bool:
    return bool(getattr(api, "requires_2fa", False) or getattr(api, "requires_2sa", False))


def parse_color(raw: str | None) -> str:
    if not raw:
        return "#8E8E93"
    raw = raw.strip()
    if raw.startswith("#") and len(raw) in (7, 9):
        return raw[:7].upper()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            for key in ("daHexString", "hexString", "hex"):
                if isinstance(data.get(key), str) and data[key].startswith("#"):
                    return data[key][:7].upper()
            name = str(data.get("ckSymbolicColorName", "")).lower()
            if name in SYMBOLIC_COLORS:
                return SYMBOLIC_COLORS[name]
        except Exception:  # noqa: BLE001
            pass
    return SYMBOLIC_COLORS.get(raw.lower(), "#8E8E93")


def is_urgent(reminder) -> bool:
    urgent = getattr(reminder, "urgent", None)
    if urgent is None:
        return False
    if urgent.enabled:
        return True
    # Only the checksum could be read (asset not decoded): the field exists only
    # while Urgent is on, so treat it as urgent.
    return urgent.modified_on is None and urgent.minimum_supported_version is None


def day_label(d, today, strings) -> str:
    delta = (d - today).days
    if delta == 0:
        return strings["today"]
    if delta == 1:
        return strings["tomorrow"]
    if delta == -1:
        return strings["yesterday"]
    if 1 < delta < 7:
        return strings["weekdays"][d.weekday()]
    return d.strftime(strings["date"] if d.year == today.year else strings["date_year"])


def format_time(dt: datetime, strings) -> str:
    text = dt.strftime(strings["time"])
    return text.lstrip("0") if strings["time"].startswith("%I") else text


def describe_due(reminder, tz, now: datetime, strings) -> dict[str, Any]:
    """Due-date fields for one reminder (all empty when it has no date)."""
    due: datetime | None = reminder.due_date
    if due is None:
        return {"due_text": "", "due_ts": None, "due_day": "", "all_day": False,
                "overdue": False, "today": False}
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)

    today = now.date()
    if reminder.all_day:
        # "Floating" date: midnight in the reminder's own time zone (or UTC).
        src_tz = timezone.utc
        if reminder.time_zone:
            try:
                src_tz = ZoneInfo(reminder.time_zone)
            except Exception:  # noqa: BLE001
                pass
        d = due.astimezone(src_tz).date()
        text = day_label(d, today, strings)
        overdue = d < today
        ts = datetime(d.year, d.month, d.day, 23, 59, tzinfo=tz).timestamp()
    else:
        local = due.astimezone(tz)
        d = local.date()
        text = f"{day_label(d, today, strings)}, {format_time(local, strings)}"
        overdue = local < now
        ts = local.timestamp()

    return {"due_text": text, "due_ts": int(ts), "due_day": d.isoformat(),
            "all_day": bool(reminder.all_day), "overdue": overdue, "today": d <= today}


def describe_completed(reminder, tz, now: datetime, strings) -> tuple[str, int | None]:
    done: datetime | None = reminder.completed_date
    if done is None:
        return strings["completed"], None
    if done.tzinfo is None:
        done = done.replace(tzinfo=timezone.utc)
    local = done.astimezone(tz)
    return (f"{strings['completed']} · {day_label(local.date(), now.date(), strings)}",
            int(local.timestamp()))


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _from_iso(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def serialize_reminder(r) -> dict[str, Any]:
    """The fields the widget needs, in a JSON-friendly form (cached in state.json)."""
    return {
        "id": r.id,
        "list_id": r.list_id,
        "title": (r.title or "").strip(),
        "desc": (r.desc or "").strip()[:200],
        "completed": bool(r.completed),
        "completed_date": _iso(r.completed_date),
        "due_date": _iso(r.due_date),
        "all_day": bool(r.all_day),
        "time_zone": r.time_zone,
        "flagged": bool(r.flagged),
        "priority": int(r.priority or 0),
        "parent_reminder_id": r.parent_reminder_id,
        "urgent": is_urgent(r),
        "created": _iso(getattr(r, "created", None)),
    }


def as_reminder(data: dict[str, Any]) -> SimpleNamespace:
    """Cached dict -> object with the attributes describe_due()/describe_completed() read."""
    ns = SimpleNamespace(**data)
    ns.due_date = _from_iso(data.get("due_date"))
    ns.completed_date = _from_iso(data.get("completed_date"))
    return ns


def is_default_zone(rlist) -> bool:
    """Lists in your own iCloud Reminders zone can be synced incrementally.
    Lists shared with you live in other zones and are re-read on every refresh."""
    return (getattr(rlist, "scope", "private") == "private"
            and getattr(rlist, "zone_name", "Reminders") == "Reminders")


SMART_LIST_PREFIX = "com.apple.reminders.smartlist."
UUID_RE = None


def _uuid_key(value: str) -> str:
    """'Reminder/ABC...' or 'abc...' -> 'ABC...' (comparable reminder id)."""
    return str(value).split("/")[-1].upper()


def parse_sort_hint(data: bytes) -> list[str]:
    """Order of reminders in a ManualSortHint (custom order of a smart list such as
    Today). The hint is JSON; we take the first array of reminder UUIDs in it."""
    import re
    global UUID_RE
    if UUID_RE is None:
        UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
                             r"[0-9A-Fa-f]{12}$")
    try:
        doc = json.loads(data.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return []

    def find(node):
        if isinstance(node, list):
            ids = [_uuid_key(x) for x in node if isinstance(x, str) and UUID_RE.match(_uuid_key(x))]
            if ids:
                return ids
            for child in node:
                found = find(child)
                if found:
                    return found
        elif isinstance(node, dict):
            for child in node.values():
                found = find(child)
                if found:
                    return found
        return []

    return find(doc)


class Collector:
    """Keeps the iCloud session and a local copy of your reminders.

    The first sync downloads everything once (it can take a minute or two with a
    long history of completed reminders). After that, each refresh only asks
    iCloud for what changed since the last sync token, which takes seconds.
    """

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.api = None
        self.timings: list[tuple[str, float]] = []  # (step, seconds), shown by `test`
        self.state = self._load_state()
        self.shared_reminders: list[dict[str, Any]] = []

    # -- state -------------------------------------------------------------
    @staticmethod
    def _load_state() -> dict[str, Any]:
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if state.get("version") == STATE_VERSION:
                return state
        except Exception:  # noqa: BLE001
            pass
        return {"version": STATE_VERSION, "apple_id": "", "cursor": None, "lists": [],
                "reminders": {}}

    def _save_state(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATE_FILE)

    def reset(self) -> None:
        self.state = {"version": STATE_VERSION, "apple_id": self.cfg.get("apple_id", ""),
                      "cursor": None, "lists": [], "reminders": {}}

    def _timed(self, label: str, started: float) -> None:
        self.timings.append((label, time.perf_counter() - started))

    # -- iCloud ------------------------------------------------------------
    def ensure_api(self) -> bool:
        if self.api is None:
            started = time.perf_counter()
            self.api = make_service(self.cfg)
            self._timed("sign-in / session check", started)
        if needs_2fa(self.api):
            self.api = None
            return False
        return True

    def sync(self, full: bool = False) -> None:
        cfg = self.cfg
        service = self.api.reminders
        if self.state.get("apple_id") != cfg.get("apple_id"):
            self.reset()  # different account: start over
        if full:
            self.reset()

        # 1) Lists (names, colors, order of their reminders): refresh when iCloud
        #    reports a change to a list (e.g. you dragged reminders around), and
        #    every few minutes as a fallback.
        lists_changed = self._lists_changed_since(service, self.state.get("cursor"))
        lists_every = int(cfg.get("lists_refresh_minutes", 10)) * 60
        lists_age = time.time() - float(self.state.get("lists_fetched_at") or 0)
        has_shared = any(not l["default_zone"] for l in self.state["lists"])
        missing_order = any("order" not in l for l in self.state["lists"])
        if (not self.state["lists"] or lists_age > lists_every or lists_age < 0 or missing_order
                or lists_changed
                or (has_shared and not getattr(self, "_list_objects", None))):
            started = time.perf_counter()
            fetched = [l for l in service.lists() if not l.deleted and not l.is_group]
            self.state["lists"] = [
                {"id": l.id, "name": l.title, "color": parse_color(l.color),
                 "default_zone": is_default_zone(l),
                 # Order of the list's reminders as arranged in the app, and how
                 # the list is sorted there (manual, due date, title...).
                 "order": list(getattr(l, "reminder_ids", []) or []),
                 "sorting": getattr(l, "sorting_style", None) or ""}
                for l in fetched
            ]
            self._list_objects = {l.id: l for l in fetched}
            self.state["lists_fetched_at"] = time.time()
            self._timed(f"lists ({len(fetched)})", started)

        # 2) Your own reminders: incremental sync with a sync token.
        reminders: dict[str, Any] = self.state["reminders"]
        cursor = self.state.get("cursor")
        started = time.perf_counter()
        new_cursor = service.sync_cursor()  # taken first, so nothing is missed
        changes = 0
        try:
            for event in service.iter_changes(since=cursor):
                changes += 1
                if event.type == "deleted" or event.reminder is None:
                    reminders.pop(event.reminder_id, None)
                else:
                    reminders[event.reminder.id] = serialize_reminder(event.reminder)
        except Exception:  # noqa: BLE001
            if cursor is None:
                raise
            log.warning("Sync token rejected; doing a full sync", exc_info=True)
            self.reset()
            self.sync()
            return
        self.state["cursor"] = new_cursor
        self.state["apple_id"] = cfg.get("apple_id", "")
        self._timed(("full sync" if cursor is None else "changes since last sync")
                    + f": {changes} reminders", started)
        self._save_state()

        # 3) Custom order of smart lists (you dragged reminders in Today, etc.).
        self._sync_sort_hints(service, cursor)

        # 4) Lists shared with you (other zones): open reminders, read directly.
        self.shared_reminders = []
        for lst in self.state["lists"]:
            if lst["default_zone"]:
                continue
            rlist = getattr(self, "_list_objects", {}).get(lst["id"])
            if rlist is None:
                continue
            started = time.perf_counter()
            result = service.list_reminders(rlist, include_completed=False, results_limit=200)
            self.shared_reminders += [serialize_reminder(r) for r in result.reminders]
            self._timed(f"shared list '{lst['name']}'", started)

    def _sync_sort_hints(self, service, cursor: str | None) -> None:
        """Reads ManualSortHint records: the order you arranged in smart lists."""
        reads = getattr(service, "_reads", None)
        if reads is None or not hasattr(reads, "_iter_zone_change_pages"):
            return
        try:
            if cursor is not None and "sort_hints" in self.state:
                changed = False
                for zone in reads._iter_zone_change_pages(
                        desired_record_types=["ManualSortHint"], desired_keys=[],
                        sync_token=cursor):
                    changed = changed or any(getattr(r, "recordType", None) == "ManualSortHint"
                                             for r in zone.records)
                if not changed:
                    return
            started = time.perf_counter()
            hints: dict[str, list[str]] = {}
            for zone in reads._iter_zone_change_pages(desired_record_types=["ManualSortHint"]):
                for rec in zone.records:
                    if getattr(rec, "recordType", None) != "ManualSortHint":
                        continue
                    fields = rec.fields
                    if fields.get_value("Deleted"):
                        continue
                    list_id = str(fields.get_value("ListID") or "")
                    raw = fields.get_value("HintDataIncludingRemindersInPrimaryAccountOnlyAsBytes")
                    order = parse_sort_hint(_as_bytes(raw))
                    if list_id and order:
                        hints[list_id] = order
            self.state["sort_hints"] = hints
            self._save_state()
            self._timed(f"smart list order ({', '.join(hints) or 'none'})", started)
        except Exception:  # noqa: BLE001
            log.debug("Reading sort hints failed", exc_info=True)

    def _lists_changed_since(self, service, cursor: str | None) -> bool:
        """True when a List record (name, color, reminder order) changed since `cursor`."""
        reads = getattr(service, "_reads", None)
        if reads is None or cursor is None or not hasattr(reads, "_iter_zone_change_pages"):
            return False
        started = time.perf_counter()
        try:
            for zone in reads._iter_zone_change_pages(desired_record_types=["List"],
                                                      desired_keys=[], sync_token=cursor):
                for rec in zone.records:
                    if getattr(rec, "recordType", None) == "List":
                        self._timed("list changed (order/name/color)", started)
                        return True
        except Exception:  # noqa: BLE001
            log.debug("List change check failed", exc_info=True)
        return False

    # -- output ------------------------------------------------------------
    def build_payload(self) -> dict[str, Any]:
        cfg = self.cfg
        tz = local_tz()
        now = datetime.now(tz)
        locale = resolve_locale(cfg)
        strings = STRINGS[locale]
        ignored = {name.casefold() for name in cfg.get("ignored_lists", [])}
        completed_days = int(cfg.get("completed_days", 7))
        completed_cutoff = (now - timedelta(days=completed_days)).timestamp()

        lists = {l["id"]: l for l in self.state["lists"] if l["name"].casefold() not in ignored}
        # Custom order of smart lists: {"today": {UUID: position}, ...}
        smart_pos = {}
        for list_id, order in self.state.get("sort_hints", {}).items():
            if list_id.startswith(SMART_LIST_PREFIX):
                smart_pos[list_id[len(SMART_LIST_PREFIX):]] = {rid: i for i, rid in enumerate(order)}
        list_index = {list_id: i for i, list_id in enumerate(lists)}
        positions = {list_id: {_uuid_key(rid): i for i, rid in enumerate(l.get("order", []))}
                     for list_id, l in lists.items()}
        shared_ids = {r["id"] for r in self.shared_reminders}
        source = [r for r in self.state["reminders"].values() if r["id"] not in shared_ids]
        source += self.shared_reminders

        items: list[dict[str, Any]] = []
        completed: list[dict[str, Any]] = []
        open_counts = {list_id: 0 for list_id in lists}

        for data in source:
            lst = lists.get(data["list_id"])
            if lst is None:
                continue
            if data.get("parent_reminder_id") and not cfg.get("include_subtasks", False):
                continue
            r = as_reminder(data)
            base = {
                "id": r.id,
                "title": r.title or "(untitled)",
                "notes": r.desc,
                "list_id": lst["id"],
                "list": lst["name"],
                "color": lst["color"],
                "flagged": r.flagged,
                "urgent": bool(data.get("urgent")),
                "priority": r.priority,
                # Position in the app: list order, then the list's manual order
                # (reminders missing from it go last).
                "list_index": list_index[lst["id"]],
                "pos": positions[lst["id"]].get(_uuid_key(r.id), 1_000_000),
                "created_ts": int(_from_iso(data.get("created")).timestamp())
                if data.get("created") else 0,
                "smart_pos": {name: pos[_uuid_key(r.id)] for name, pos in smart_pos.items()
                              if _uuid_key(r.id) in pos},
            }
            due = describe_due(r, tz, now, strings)
            if r.completed:
                if completed_days <= 0:
                    continue
                text, ts = describe_completed(r, tz, now, strings)
                if ts is None or ts < completed_cutoff:
                    continue
                completed.append({**base, **due, "completed": True, "completed_text": text,
                                  "completed_ts": ts, "scheduled": due["due_ts"] is not None})
                continue
            items.append({**base, **due, "completed": False,
                          "scheduled": due["due_ts"] is not None})
            open_counts[lst["id"]] += 1

        items.sort(key=lambda it: (it["due_ts"] is None, it["due_ts"] or 0,
                                   not it["flagged"], it["title"].casefold()))
        completed.sort(key=lambda it: -(it["completed_ts"] or 0))
        completed = completed[: int(cfg.get("max_completed", 50))]

        counts = {
            "urgent": sum(1 for it in items if it["urgent"]),
            "today": sum(1 for it in items if it["today"]),
            "scheduled": sum(1 for it in items if it["scheduled"]),
            "flagged": sum(1 for it in items if it["flagged"]),
            "all": len(items),
            "completed": len(completed),
        }
        return {
            "version": SCHEMA_VERSION,
            "status": "ok",
            "message": "",
            "updated_at": now.isoformat(timespec="seconds"),
            "updated_ts": int(now.timestamp()),
            "updated_text": format_time(now, strings),
            "checked_at": now.isoformat(timespec="seconds"),
            "locale": locale,
            "lists": [{"id": l["id"], "name": l["name"], "color": l["color"],
                       "sorting": l.get("sorting", ""),
                       "count": open_counts[l["id"]]} for l in lists.values()],
            "counts": counts,
            "items": items + completed,
        }

    def fetch(self, full: bool = False) -> dict[str, Any]:
        self.sync(full=full)
        return self.build_payload()


# ------------------------------------------------------------- commands

def cmd_login() -> int:
    from pyicloud.exceptions import PyiCloudFailedLoginException
    from pyicloud.utils import store_password_in_keyring

    cfg = load_config()
    default = cfg.get("apple_id", "")
    apple_id = input(f"Apple ID [{default}]: " if default else "Apple ID (email): ").strip() or default
    if not apple_id:
        print("An Apple ID is required.")
        return 1
    password = getpass.getpass("Apple ID password (hidden while typing): ")
    cfg["apple_id"] = apple_id
    save_config(cfg)

    try:
        api = make_service(cfg, password=password)
    except PyiCloudFailedLoginException:
        print("Wrong Apple ID or password.")
        return 1

    if needs_2fa(api):
        if getattr(api, "security_key_names", None):
            print("This account uses physical security keys, which are not supported.")
            return 1
        try:
            api.request_2fa_code()
            print("A verification code was requested. Approve it on your iPhone/Mac.")
        except Exception:  # noqa: BLE001
            print("If a code is already showing on your device, use it.")
            try:
                api.use_existing_trusted_device_code()
            except Exception:  # noqa: BLE001
                pass
        for attempt in range(3):
            code = input("6-digit code: ").strip().replace(" ", "")
            if api.validate_2fa_code(code):
                break
            print("Invalid code." + (" Try again." if attempt < 2 else ""))
        else:
            return 1
        if not api.is_trusted_session:
            api.trust_session()

    store_password_in_keyring(apple_id, password)
    print("\nSigned in. Session saved to", SESSION_DIR)
    print("Password stored in Windows Credential Manager.")
    print("Next: python reminders_collector.py test")
    return 0


def cmd_test(full: bool = False) -> int:
    cfg = load_config()
    collector = Collector(cfg)
    try:
        if not collector.ensure_api():
            print("The session needs a new sign-in: python reminders_collector.py login")
            return 1
        payload = collector.fetch(full=full)
    except Exception as exc:  # noqa: BLE001
        log.exception("Test failed")
        print("Error:", exc)
        return 1
    write_output(payload)

    print(f"\nWritten to {OUTPUT_FILE}\n")
    print("Timings:")
    for label, seconds in collector.timings:
        print(f"  {seconds:6.1f}s  {label}")
    print(f"  {sum(s for _, s in collector.timings):6.1f}s  total\n")
    print("Lists:")
    for lst in payload["lists"]:
        sorting = f", sorted by: {lst['sorting']}" if lst.get("sorting") else ""
        print(f"  - {lst['name']} ({lst['count']} open{sorting})")
    print("\nSmart lists:", ", ".join(f"{k}={v}" for k, v in payload["counts"].items()))
    print("\nOpen reminders:")
    for it in [i for i in payload["items"] if not i["completed"]][:25]:
        tags = "".join([" [URGENT]" if it["urgent"] else "", " [OVERDUE]" if it["overdue"] else "",
                        " [flag]" if it["flagged"] else ""])
        due = f" - {it['due_text']}" if it["due_text"] else ""
        print(f"  * {it['title']}{due}{tags}   ({it['list']})")
    return 0


def cmd_resync() -> int:
    """Throw away the local copy and download everything again."""
    return cmd_test(full=True)


def cmd_run() -> int:
    cfg = load_config()
    interval = max(30, int(cfg.get("refresh_seconds", 120)))
    log.info("Collector %s started (every %ss)", __version__, interval)
    collector = Collector(cfg)
    failures = 0
    while True:
        try:
            strings = STRINGS[resolve_locale(cfg)]
            if not collector.ensure_api():
                log.warning("Session requires 2FA; waiting for a new login")
                write_output(status_payload("auth_required", strings["auth_required"]))
                time.sleep(600)
                cfg = load_config()
                collector.cfg = cfg
                continue
            collector.timings.clear()
            payload = collector.fetch()
            write_output(payload)
            failures = 0
            log.info("OK: %s open reminders", payload["counts"]["all"])
        except Exception as exc:  # noqa: BLE001
            failures += 1
            log.exception("Fetch failed")
            strings = STRINGS[resolve_locale(cfg)]
            write_output(status_payload("error", f"{strings['update_failed']}: {exc}"[:200]))
            collector.api = None  # rebuild the session next round
            time.sleep(min(interval * failures, 1800))
            continue
        time.sleep(interval)


def _pythonw() -> str:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return str(candidate if candidate.exists() else exe)


def _startup_dir() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def cmd_install() -> int:
    if os.name != "nt":
        print("This command is Windows-only.")
        return 1
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not OUTPUT_FILE.exists():
        cfg = load_config()
        write_output(status_payload("starting", STRINGS[resolve_locale(cfg)]["starting"],
                                    keep_data=False))

    # 1) The notification center runs sandboxed (AppContainer) and can't read files in
    #    your profile by default. Grant read-only access to this folder only.
    #    S-1-15-2-1 = "ALL APPLICATION PACKAGES".
    result = subprocess.run(["icacls", str(DATA_DIR), "/grant", "*S-1-15-2-1:(OI)(CI)(RX)"],
                            capture_output=True, text=True)
    print("Read access for the notification center:",
          "OK" if result.returncode == 0 else result.stderr.strip())
    subprocess.run(["icacls", str(OUTPUT_FILE), "/grant", "*S-1-15-2-1:(RX)"],
                   capture_output=True, text=True)

    # 2) Startup shortcut (runs windowless through pythonw).
    link = _startup_dir() / STARTUP_LINK_NAME
    script = str(Path(__file__).resolve())
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK);"
          "$s.TargetPath=$env:TGT;$s.Arguments=$env:ARGS;"
          "$s.WorkingDirectory=$env:WD;$s.WindowStyle=7;$s.Save()")
    env = dict(os.environ, LNK=str(link), TGT=_pythonw(), ARGS=f'"{script}" run',
               WD=str(Path(script).parent))
    result = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                            capture_output=True, text=True, env=env)
    print("Startup shortcut:", link if result.returncode == 0 else result.stderr.strip())

    # 3) Start now, in the background.
    _stop_running_collectors()
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([_pythonw(), script, "run"], creationflags=flags,
                     cwd=str(Path(script).parent), close_fds=True)
    print("Collector started in the background.")
    print("\nData file (the mod's default path):\n ", OUTPUT_FILE)
    return 0


def _stop_running_collectors() -> None:
    subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
         "Where-Object { $_.CommandLine -like '*reminders_collector.py*run*' -and "
         "$_.ProcessId -ne " + str(os.getpid()) + " } | "
         "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
        capture_output=True, text=True)


def cmd_uninstall() -> int:
    for name in [STARTUP_LINK_NAME, *LEGACY_STARTUP_LINKS]:
        link = _startup_dir() / name
        if link.exists():
            link.unlink()
            print("Removed startup shortcut:", link)
    _stop_running_collectors()
    print("Collector stopped. Files in", DATA_DIR, "were kept.")
    return 0


def cmd_logout() -> int:
    import shutil
    from pyicloud.utils import delete_password_in_keyring, password_exists_in_keyring

    cfg = load_config()
    apple_id = cfg.get("apple_id", "")
    if apple_id and password_exists_in_keyring(apple_id):
        delete_password_in_keyring(apple_id)
    shutil.rmtree(SESSION_DIR, ignore_errors=True)
    STATE_FILE.unlink(missing_ok=True)
    write_output(status_payload("auth_required", STRINGS[resolve_locale(cfg)]["signed_out"],
                                keep_data=False))
    print("Session and password deleted.")
    return 0


def cmd_inspect() -> int:
    """Lists the record types stored in your iCloud Reminders zone (diagnostics)."""
    cfg = load_config()
    collector = Collector(cfg)
    if not collector.ensure_api():
        print("The session needs a new sign-in: python reminders_collector.py login")
        return 1
    reads = collector.api.reminders._reads
    counts: dict[str, int] = {}
    for zone in reads._iter_zone_change_pages(desired_record_types=None, desired_keys=[]):
        for rec in zone.records:
            rtype = getattr(rec, "recordType", type(rec).__name__)
            counts[rtype] = counts.get(rtype, 0) + 1
    print("Record types in the Reminders zone:")
    for rtype, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {rtype}: {n}")
    known = {"Reminder", "List", "Alarm", "AlarmTrigger", "Hashtag", "Attachment",
             "RecurrenceRule", "Assignment"}
    for rtype in counts:
        if rtype in known or not isinstance(rtype, str):
            continue
        print(f"\n{rtype} - fields of up to 2 records:")
        shown = 0
        for zone in reads._iter_zone_change_pages(desired_record_types=[rtype]):
            for rec in zone.records:
                if shown >= 2 or getattr(rec, "recordType", None) != rtype:
                    continue
                shown += 1
                fields = getattr(rec, "fields", None)
                names = []
                try:
                    names = list(fields.keys()) if hasattr(fields, "keys") else list(vars(fields))
                except Exception:  # noqa: BLE001
                    pass
                print(f"  {rec.recordName}: {', '.join(map(str, names))}")
    return 0


def _as_bytes(value: Any) -> bytes:
    import base64
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        try:
            return base64.b64decode(value)
        except Exception:  # noqa: BLE001
            return value.encode()
    for attr in ("downloadedData", "value", "data"):
        inner = getattr(value, attr, None)
        if inner is not None:
            return _as_bytes(inner)
    return b""


def _pb_dump(data: bytes, names: dict[str, str], depth: int = 0, out: list | None = None,
             limit: int = 400) -> list:
    """Best-effort protobuf wire-format dump (diagnostics)."""
    import uuid as _uuid
    out = [] if out is None else out
    i, n = 0, len(data)
    pad = "  " * (depth + 2)

    def varint(pos):
        result = shift = 0
        while pos < n:
            b = data[pos]
            pos += 1
            result |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                return result, pos
        raise ValueError("truncated varint")

    while i < n and len(out) < limit:
        key, i = varint(i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            v, i = varint(i)
            out.append(f"{pad}{field}: {v}")
        elif wire == 2:
            length, i = varint(i)
            chunk = data[i:i + length]
            i += length
            label = ""
            if len(chunk) == 16:
                key16 = str(_uuid.UUID(bytes=chunk)).upper()
                label = f"uuid {key16} {names.get(key16, '')}"
            elif len(chunk) == 36:
                text = chunk.decode("ascii", "replace").upper()
                label = f"text {text} {names.get(text, '')}"
            if label:
                out.append(f"{pad}{field}: {label}")
                continue
            sub_start = len(out)
            out.append(f"{pad}{field}: ({length} bytes)")
            try:
                _pb_dump(chunk, names, depth + 1, out, limit)
            except Exception:  # noqa: BLE001
                del out[sub_start + 1:]
                out[sub_start] = f"{pad}{field}: bytes {chunk[:24].hex()}"
        elif wire == 5:
            i += 4
            out.append(f"{pad}{field}: fixed32")
        elif wire == 1:
            i += 8
            out.append(f"{pad}{field}: fixed64")
        else:
            raise ValueError(f"wire type {wire}")
    return out


def cmd_inspect_sort() -> int:
    """Dumps the manual sort hints (custom order of smart lists like Today) - diagnostics."""
    import re
    import uuid
    import zlib

    cfg = load_config()
    collector = Collector(cfg)
    if not collector.ensure_api():
        print("The session needs a new sign-in: python reminders_collector.py login")
        return 1
    reads = collector.api.reminders._reads
    titles = {rid.split("/")[-1].upper(): r.get("title", "")
              for rid, r in collector.state.get("reminders", {}).items()}
    lists = {l["id"].split("/")[-1].upper(): l["name"] for l in collector.state.get("lists", [])}

    def describe_ids(found: list[str]) -> None:
        for n, rid in enumerate(found[:40], 1):
            name = titles.get(rid) or lists.get(rid) or "?"
            print(f"      {n:2}. {rid}  {name}")

    for rtype in ("ManualSortHint", "Account"):
        for zone in reads._iter_zone_change_pages(desired_record_types=[rtype]):
            for rec in zone.records:
                if getattr(rec, "recordType", None) != rtype:
                    continue
                print(f"\n{rtype} {rec.recordName}")
                for key, wrapper in rec.fields.items():
                    raw = rec.fields.get_value(key)
                    data = _as_bytes(raw) if ("Bytes" in key or "Data" in key
                                              or "Ordering" in key) else b""
                    if not data:
                        print(f"  {key}: {str(raw)[:120]}")
                        continue
                    print(f"  {key}: {len(data)} bytes, starts {data[:24].hex()}")
                    if key == "ListIDsMergeableOrdering":
                        try:
                            print("\n".join(_pb_dump(data, {**titles, **lists})))
                        except Exception as exc:  # noqa: BLE001
                            print(f"    (protobuf dump failed: {exc})")
                    candidates = [("raw", data)]
                    for wbits in (15, -15, 31):
                        try:
                            candidates.append((f"zlib{wbits}", zlib.decompress(data, wbits)))
                        except Exception:  # noqa: BLE001
                            pass
                    for label, blob in candidates:
                        text_ids = [m.upper() for m in re.findall(
                            rb"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
                            rb"[0-9A-Fa-f]{12}", blob)]
                        text_ids = [t.decode() for t in text_ids]
                        bin_ids = []
                        for known in list(titles) + list(lists):
                            try:
                                pos = blob.find(uuid.UUID(known).bytes)
                            except ValueError:
                                continue
                            if pos >= 0:
                                bin_ids.append((pos, known))
                        if text_ids:
                            print(f"    [{label}] {len(text_ids)} UUIDs as text, in order:")
                            describe_ids(text_ids)
                        if bin_ids:
                            print(f"    [{label}] {len(bin_ids)} known UUIDs as binary, in order:")
                            describe_ids([k for _, k in sorted(bin_ids)])
    return 0


def cmd_paths() -> int:
    print("Data folder:", DATA_DIR)
    print("Config:     ", CONFIG_FILE)
    print("Data file:  ", OUTPUT_FILE)
    print("Local copy: ", STATE_FILE)
    print("Log:        ", LOG_FILE)
    return 0


def migrate_legacy_data() -> None:
    """Moves the data folder of older versions (same session, no new sign-in)."""
    if DATA_DIR.exists():
        return
    for name in LEGACY_APP_NAMES:
        old = DATA_DIR.parent / name
        if not old.exists():
            continue
        if os.name == "nt":
            _stop_running_collectors()  # an old collector may hold its log file open
            for link in LEGACY_STARTUP_LINKS:
                (_startup_dir() / link).unlink(missing_ok=True)
        for attempt in range(5):
            try:
                old.rename(DATA_DIR)
                print(f"Moved data folder: {old} -> {DATA_DIR}")
                return
            except OSError:
                time.sleep(1 + attempt)
        print(f"Could not move {old} to {DATA_DIR}; please move it by hand.")
        return


def main(argv: list[str]) -> int:
    # Under pythonw.exe (no console) sys.stdout/stderr are None, and some libraries
    # call .isatty() or .write() on them. Point them at the null device instead.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    command = argv[1].lower() if len(argv) > 1 else ""
    commands = {
        "login": cmd_login, "test": cmd_test, "run": cmd_run, "install": cmd_install,
        "uninstall": cmd_uninstall, "logout": cmd_logout, "paths": cmd_paths,
        "resync": cmd_resync, "inspect": cmd_inspect, "inspect-sort": cmd_inspect_sort,
    }
    if command not in commands:
        print(__doc__)
        return 1
    migrate_legacy_data()
    setup_logging(to_console=command != "run")
    if not CONFIG_FILE.exists() and command != "paths":
        save_config(load_config())  # write defaults so users can see/edit them
    return commands[command]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
