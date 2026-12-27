from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesHeaderParser, BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import imaplib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
import urllib.error
import urllib.request


HOST = "imap.aol.com"
# AOL exposes at most the newest 10,000 messages per folder over IMAP.
SCAN_LIMIT = 10000
FETCH_BATCH = 250
# Seconds to wait before each reconnect attempt when AOL drops a long session.
RECONNECT_WAITS = (5, 15, 30, 60, 120)
HISTORY_DIR = Path(os.environ.get("AOL_CLEANUP_HOME")
                   or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "aol-mail-cleanup")
MOVE_LIMIT = 500
MOVE_CHUNK = 100
SENDER_LIMIT = 50
DEFAULT_TARGET = "AOL Mail Cleanup - Account 1"
# AOL omits List-Unsubscribe from HEADER.FIELDS responses, so peek at the whole header block.
HEADERS = "(UID FLAGS BODY.PEEK[HEADER])"
PERSONAL_DOMAINS = {
    "aol.com", "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com", "comcast.net", "verizon.net", "att.net", "sbcglobal.net",
    "charter.net", "cox.net", "earthlink.net", "frontier.com", "q.com", "centurylink.net",
}
IMPORTANT = re.compile(
    r"\b(receipts?|invoices?|statements?|appointments?|prescriptions?|verification|"
    r"password|security|sign[ -]?in|orders?|shipping|delivery|payment|refund|tax|"
    r"medical|insurance|legal|bank|reservation)\b", re.I
)
UID = re.compile(rb"\bUID (\d+)\b")
FOLDER = re.compile(rb'\(([^)]*)\) (?:NIL|"(?:\\.|[^"])*") (.+)', re.I)
DONE_LABELS = {"unsubscribed": "Unsubscribed", "filter": "Filter made", "trashed": "Trashed"}
BLOCKED_FOLDER = b'"Cleanup - Blocked"'


class ReviewError(Exception):
    pass


class Credential(ctypes.Structure):
    _fields_ = [
        ("flags", wintypes.DWORD), ("type", wintypes.DWORD),
        ("target", wintypes.LPWSTR), ("comment", wintypes.LPWSTR),
        ("last_written", wintypes.FILETIME), ("size", wintypes.DWORD),
        ("blob", ctypes.POINTER(ctypes.c_ubyte)), ("persist", wintypes.DWORD),
        ("attribute_count", wintypes.DWORD), ("attributes", ctypes.c_void_p),
        ("target_alias", wintypes.LPWSTR), ("username", wintypes.LPWSTR),
    ]


def read_credential(target):
    if not hasattr(ctypes, "WinDLL"):
        raise ReviewError("Windows Credential Manager is required.")
    api = ctypes.WinDLL("Advapi32", use_last_error=True)
    ptr = ctypes.POINTER(Credential)()
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(type(ptr))]
    api.CredReadW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    if not api.CredReadW(target, 1, 0, ctypes.byref(ptr)):
        raise ReviewError(f"Couldn't open the Windows generic credential (error {ctypes.get_last_error()}). Check its label.")
    try:
        cred = ptr.contents
        username = (cred.username or "").strip()
        try:
            secret = ctypes.string_at(cred.blob, cred.size).decode("utf-16-le").rstrip("\x00")
        except UnicodeError:
            raise ReviewError("The credential is not a Windows text password.") from None
        if not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", username) or not secret:
            raise ReviewError("The credential needs a full email address and an AOL app password.")
        return username, secret
    finally:
        api.CredFree(ptr)


def connect(target, expected_user=None):
    username, secret = read_credential(target)
    if expected_user is not None and username.casefold() != expected_user.casefold():
        raise ReviewError("The credential now belongs to a different account. Scan again.")
    client = imaplib.IMAP4_SSL(HOST, 993, ssl_context=ssl.create_default_context(), timeout=25)
    try:
        client.login(username, secret)
    except imaplib.IMAP4.error:
        client.shutdown()
        raise ReviewError("AOL sign-in failed. Check the email address and its app password.") from None
    return client, username


def checked(result, operation):
    status, data = result
    if status != "OK":
        raise ReviewError(f"AOL did not confirm {operation}.")
    return data


def special_folders(client):
    roles = {rb"\junk": [], rb"\trash": [], BLOCKED_FOLDER: []}
    junk_names = []
    for row in checked(client.list(), "listing folders"):
        match = FOLDER.fullmatch(row) if isinstance(row, bytes) else None
        if match:
            flags, name = match.groups()
            # Only pass a single validated mailbox atom or quoted string to IMAP.
            if not re.fullmatch(rb'"(?:\\["\\]|[^"\\\r\n])*"|[A-Za-z0-9._/-]+', name):
                continue
            if rb"\noselect" in flags.lower().split():
                continue
            if name == BLOCKED_FOLDER and name not in roles[BLOCKED_FOLDER]:
                roles[BLOCKED_FOLDER].append(name)
            if name.strip(b'"').lower() in (b"bulk mail", b"spam"):
                junk_names.append(name)
            for flag in flags.lower().split():
                if flag in roles and name not in roles[flag]:
                    roles[flag].append(name)
    if not roles[rb"\junk"]:
        roles[rb"\junk"] = list(dict.fromkeys(junk_names))
    return {flag: names[0] for flag, names in roles.items() if len(names) == 1}


def select_folder(client, folder, readonly):
    checked(client.select(folder, readonly=readonly), "opening the folder")
    _, values = client.response("UIDVALIDITY")
    token = values[0] if values else None
    if not isinstance(token, bytes) or not token.isdigit():
        raise ReviewError("AOL did not supply the folder's message ID version.")
    return token


@dataclass(frozen=True)
class Message:
    folder: bytes
    uid: bytes
    sender: str
    subject: str
    mailing_list: bool
    automated: bool
    junk: bool
    deleted: bool
    to_me: bool = True
    unsub_url: str = ""
    date: str = ""


def recipients(headers):
    found = set()
    for name in ("To", "Cc"):
        try:
            value = headers[name]
            found.update(a.addr_spec.casefold() for a in (value.addresses if value else ()))
        except (AttributeError, IndexError, TypeError, ValueError):
            continue
    return found


def header(headers, name):
    """Read a header, treating malformed values (common in old spam) as missing."""
    try:
        return headers[name]
    except (ValueError, TypeError, IndexError, AttributeError):
        return None


def parse_message(folder, junk, item, account=""):
    meta, raw = item
    if not (match := UID.search(meta)):
        raise ReviewError("AOL returned a message without its ID.")
    headers = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    from_header = header(headers, "From")
    addresses = from_header.addresses if from_header and not from_header.defects else ()
    sender = ""
    if len(addresses) == 1 and addresses[0].username and addresses[0].domain:
        local, domain = addresses[0].addr_spec.rsplit("@", 1)
        sender = f"{local}@{domain.lower()}"
    subject = " ".join(str(header(headers, "Subject") or "").split())
    auto_submitted = str(header(headers, "Auto-Submitted") or "").split(";", 1)[0].strip().lower()
    precedence = str(header(headers, "Precedence") or "").strip().lower()
    flags = imaplib.ParseFlags(meta)
    unsub = str(header(headers, "List-Unsubscribe") or "")
    post = str(header(headers, "List-Unsubscribe-Post") or "").replace(" ", "").lower()
    try:
        date = parsedate_to_datetime(str(header(headers, "Date") or "")).date().isoformat()
    except (ValueError, OverflowError):
        date = ""
    # RFC 8058 one-click: only an HTTPS URL paired with the one-click POST header qualifies.
    https = next(iter(re.findall(r"<\s*(https://[^>\s]+)\s*>", unsub, re.I)), "")
    return Message(
        folder, match[1], sender, subject, bool(unsub),
        bool(header(headers, "List-Id")) or auto_submitted not in ("", "no") or precedence in ("bulk", "list", "junk"),
        junk, b"\\deleted" in (flag.lower() for flag in flags),
        not account or account.casefold() in recipients(headers),
        https if post == "list-unsubscribe=one-click" else "",
        date,
    )


def one_click_target(row):
    """The newest non-Spam one-click URL for a sender, or "" if there's no safe automatic route."""
    if row.kind == "Spam / junk":
        return ""
    candidates = [msg for msg in row.messages if msg.unsub_url and not msg.junk]
    return max(candidates, key=lambda msg: int(msg.uid)).unsub_url if candidates else ""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def one_click(url, timeout=20):
    """Send an RFC 8058 one-click POST. Redirects are not followed, so no GET is ever issued."""
    request = urllib.request.Request(
        url, data=b"List-Unsubscribe=One-Click", method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "aol-mail-cleanup/1.0 (personal mailbox cleanup)"})
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except (urllib.error.URLError, OSError, ValueError):
        return False, "request failed"
    # A 3xx means the POST was received; the confirmation page it points to isn't needed.
    return 200 <= status < 400, f"HTTP {status}"


KEEP = "Keep / review"
UNSUB = "Unsubscribe candidate"
RULE = "Block / filter candidate"
ACTIONS = (UNSUB, RULE, KEEP)


def looks_like(messages):
    """Best-effort label for what kind of sender this is."""
    n = len(messages)
    local, _, domain = messages[0].sender.rpartition("@")
    domain = domain.lower()
    if "=" in local and domain in ("groups.io", "googlegroups.com"):
        return "Human (group discussion)"
    if domain in PERSONAL_DOMAINS and not any(msg.automated or msg.mailing_list for msg in messages):
        return "Human (personal address)"
    if sum(msg.junk for msg in messages) * 2 > n:
        return "Spam / junk"
    if sum(msg.mailing_list for msg in messages) * 2 >= n:
        return "Mailing list"
    if any(re.match(r"^(re|fwd?):", msg.subject, re.I) for msg in messages):
        return "Human (conversation)"
    return "Automated"


def classify(messages):
    n = len(messages)
    kind = looks_like(messages)
    junk = sum(msg.junk for msg in messages)
    important = sum(bool(IMPORTANT.search(msg.subject)) for msg in messages)
    if kind.startswith("Human"):
        where = " (some in Spam; check for misfiled mail)" if junk else ""
        return KEEP, f"Looks like a person writing to the account{where}"
    if junk * 5 >= n * 4:
        return RULE, f"{junk} of {n} sampled messages already in AOL Spam"
    if important * 2 >= n:
        return KEEP, "Mostly receipts, account, health, or security mail"
    if junk * 2 > n:
        return RULE, f"Mostly in AOL Spam ({junk} of {n}); block rather than opt out"
    if kind == "Mailing list":
        extra = f"; {junk} landed in Spam" if junk else ""
        extra += "; some receipts/account mail" if important else ""
        return UNSUB, f"Bulk list with opt-out header{extra}"
    subjects = {" ".join(re.sub(r"\d+", "#", msg.subject.lower()).split()) for msg in messages}
    if n >= 3 and len(subjects) == 1 and "" not in subjects and all(msg.automated for msg in messages):
        return RULE, "Repeated subject from an automated sender with no opt-out"
    if not any(msg.to_me for msg in messages):
        return KEEP, "Not addressed to this account (BCC, forward, or relay); review"
    return KEEP, "Not enough evidence for a sender-wide action"


@dataclass
class Sender:
    messages: list[Message]
    action: str
    reason: str
    selected: bool
    kind: str = ""


def now():
    return datetime.now().isoformat(timespec="seconds")


class Ledger:
    """Per-account history of decisions and completed actions, kept on this machine only."""

    def __init__(self, username, root=None):
        name = re.sub(r"[^a-z0-9._@-]", "_", username.casefold())
        self.path = Path(root or HISTORY_DIR) / f"{name}.json"
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            raise ReviewError(f"Couldn't read the local history file {self.path}. Move it aside and scan again.")
        self.senders = data.get("senders", {})
        self.events = data.get("events", [])
        self.plan = data.get("plan", {})
        # First-seen date for every sender any scan has found, so later scans can flag new senders.
        self.seen = data.get("seen", {})
        # Filters created in AOL webmail by the browser automation are recorded in a sidecar file.
        sidecar = self.path.with_name(self.path.stem + ".filters-made.json")
        try:
            made = json.loads(sidecar.read_text("utf-8"))
            for sender in made.get("senders", []):
                self.entry(sender).setdefault("done", {}).setdefault("filter", made.get("at", now()))
        except (OSError, ValueError, AttributeError):
            pass
        # Unsubscribe outcomes recorded before they had their own field are restored from a sidecar file.
        sidecar = self.path.with_name(self.path.stem + ".unsubscribe-results.json")
        try:
            for sender, outcome in json.loads(sidecar.read_text("utf-8")).items():
                self.entry(sender).setdefault("unsubscribe", outcome)
        except (OSError, ValueError, AttributeError):
            pass

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Merge completed steps and events written by other tools since this ledger was loaded.
        try:
            disk = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            disk = {}
        for sender, entry in (disk.get("senders") or {}).items():
            for step, value in (entry.get("done") or {}).items():
                self.entry(sender).setdefault("done", {}).setdefault(step, value)
            if entry.get("unsubscribe"):
                self.entry(sender).setdefault("unsubscribe", entry["unsubscribe"])
        known = {json.dumps(e, sort_keys=True) for e in self.events}
        merged = [e for e in disk.get("events") or [] if json.dumps(e, sort_keys=True) not in known]
        self.events = sorted(merged + self.events, key=lambda e: e.get("at", ""))
        for sender, first in (disk.get("seen") or {}).items():
            self.seen.setdefault(sender, first)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps({"version": 1, "plan": self.plan, "senders": self.senders,
                                    "seen": self.seen, "events": self.events}, indent=1), "utf-8")
        os.replace(temp, self.path)

    def set_plan(self, senders):
        """Snapshot every sender in the plan, so other tools can act on it.

        Senders missing from this scan (for example, all their mail was deleted) keep their earlier plan entry.
        """
        present = {address.casefold() for address in senders}
        plan = {"updated": now()}
        for key, action in (("unsubscribe", UNSUB), ("block", RULE)):
            kept = {a for a in self.plan.get(key, []) if a.casefold() not in present}
            current = {a for a, row in senders.items() if row.selected and row.action == action}
            plan[key] = sorted(kept | current, key=str.casefold)
        self.plan = plan

    def entry(self, sender):
        return self.senders.setdefault(sender.casefold(), {})

    def decide(self, sender, action, selected):
        self.entry(sender).update(action=action, selected=selected, decided=now())

    def mark(self, sender, step, count=None):
        done = self.entry(sender).setdefault("done", {})
        done[step] = now() if count is None else done.get(step, 0) + count
        self.entry(sender).pop("note", None)

    def note(self, sender, text):
        self.entry(sender)["note"] = text

    def attempt(self, sender, result, detail=""):
        """Record an unsubscribe outcome ("ok", "failed" or "manual"); later steps never clear it."""
        self.entry(sender)["unsubscribe"] = {"result": result, "detail": detail, "at": now()}

    def is_done(self, sender, step):
        return step in self.senders.get(sender.casefold(), {}).get("done", {})

    def log(self, event, **details):
        self.events.append({"at": now(), "event": event, **details})

    def done_text(self, sender):
        entry = self.senders.get(sender.casefold(), {})
        parts = [f"{DONE_LABELS.get(step, step)} {value if isinstance(value, int) else value[:10]}"
                 for step, value in entry.get("done", {}).items()]
        return "; ".join(parts + ([entry["note"]] if entry.get("note") else []))


@dataclass
class Report:
    username: str
    versions: dict[bytes, bytes] = field(default_factory=dict)
    senders: dict[str, Sender] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    ledger: Ledger | None = None
    new: set[str] = field(default_factory=set)


ACTED = "Acted on, mail left"
MANUAL = "Needs manual unsubscribe"
FAILED = "Unsubscribe failed"
PLANNED = "Planned, not done"
NEW = "New since last scan"
NO_ACTION = "No action taken"
KEPT = "Kept"
STATUSES = (ACTED, MANUAL, FAILED, PLANNED, NEW, NO_ACTION, KEPT)


def sender_status(address, row, ledger, new=()):
    """Where a sender with mail still in the mailbox stands, based on the saved history."""
    if row.action == KEEP:
        return KEPT
    entry = ledger.senders.get(address.casefold(), {}) if ledger else {}
    note = entry.get("note", "")
    if note.startswith("Unsubscribe failed"):
        return FAILED
    if note.startswith("Needs manual"):
        return MANUAL
    if entry.get("done"):
        return ACTED
    if address in new:
        return NEW
    return PLANNED if row.selected else NO_ACTION


def status_summary(report):
    counts = {}
    for address, row in report.senders.items():
        status = sender_status(address, row, report.ledger, report.new)
        senders, mails = counts.get(status, (0, 0))
        counts[status] = (senders + 1, mails + len(row.messages))
    return " | ".join(f"{status}: {counts[status][0]} senders / {counts[status][1]:,} mails"
                      for status in STATUSES if status in counts)


UNSUB_OK = "Unsubscribed"
FILTERED_INSTEAD = "Couldn't unsubscribe - filtered instead"
NOT_COVERED = "Couldn't unsubscribe - no filter yet"
FILTER_ONLY = "Filtered without an unsubscribe attempt"
REPORT_GROUPS = (UNSUB_OK, FILTERED_INSTEAD, NOT_COVERED, FILTER_ONLY)


def unsubscribe_outcome(entry):
    if outcome := entry.get("unsubscribe"):
        return outcome.get("result", ""), outcome.get("detail", "")
    note = entry.get("note", "")
    if "unsubscribed" in entry.get("done", {}):
        return "ok", ""
    if note.startswith("Unsubscribe failed"):
        return "failed", note[len("Unsubscribe failed"):].strip(" ()")
    if note.startswith("Needs manual"):
        return "manual", "No one-click unsubscribe offered"
    return "", ""


def cleanup_report(ledger):
    """Group senders by what happened: unsubscribed, filtered after a failed unsubscribe, or still uncovered."""
    groups = {group: [] for group in REPORT_GROUPS}
    for address, entry in sorted(ledger.senders.items()):
        done = entry.get("done", {})
        result, detail = unsubscribe_outcome(entry)
        filtered = "filter" in done
        if result == "ok":
            group = UNSUB_OK
        elif result in ("failed", "manual"):
            group = FILTERED_INSTEAD if filtered else NOT_COVERED
            detail = ("Unsubscribe failed: " if result == "failed" else "") + (detail or "no detail")
        elif filtered:
            group = FILTER_ONLY
        else:
            continue
        if entry.get("action") == KEEP:
            detail = "; ".join(filter(None, [detail, "now set to Keep"]))
        groups[group].append({"sender": address, "detail": detail, "filter": done.get("filter", "")[:10],
                              "trashed": done.get("trashed", 0) if isinstance(done.get("trashed"), int) else 0})
    return groups


def report_text(ledger, username):
    groups = cleanup_report(ledger)
    lines = [f"Unsubscribe and filter report for {username} ({now()[:10]})",
             f"Filters move new mail to the AOL folder \"Cleanup - Blocked\". "
             f"\"Moved to Trash\" counts old mail this tool moved to Trash.", ""]
    for group, rows in groups.items():
        lines.append(f"{group}: {len(rows)} senders, {sum(r['trashed'] for r in rows):,} old mails moved to Trash")
    for group, rows in groups.items():
        lines += ["", f"== {group} ({len(rows)}) =="]
        for row in rows:
            extras = [row["detail"]] if row["detail"] else []
            extras += [f"filter {row['filter']}"] if row["filter"] else []
            extras += [f"{row['trashed']:,} moved to Trash"] if row["trashed"] else []
            lines.append(f"  {row['sender']}" + (f"  ({'; '.join(extras)})" if extras else ""))
    return "\n".join(lines)


def write_report_csv(ledger, path):
    import csv
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Group", "Sender", "Detail", "Filter created", "Old mails moved to Trash"])
        for group, rows in cleanup_report(ledger).items():
            for row in rows:
                writer.writerow([group, row["sender"], row["detail"], row["filter"], row["trashed"]])


def listed_uids(client):
    # AOL caps searches with criteria (dates, flags) at 1,000 results; ALL is not capped.
    uids = [uid for row in checked(client.uid("SEARCH", None, "ALL"), "listing messages")
            if row for uid in row.split()]
    if any(not uid.isdigit() for uid in uids):
        raise ReviewError("AOL returned an invalid message ID.")
    return sorted(set(uids), key=int)[-SCAN_LIMIT:]


def fetch_batches(client, folder, version, uids, query, label, progress, reconnect, size=FETCH_BATCH):
    for i in range(0, len(uids), size):
        progress(f"Reading {label} {i:,} of {len(uids):,}...")
        batch = uids[i:i + size]
        retries = 0
        while True:
            try:
                rows = checked(client.uid("FETCH", b",".join(batch), query), f"reading {label}")
                break
            except (imaplib.IMAP4.abort, OSError):
                while True:
                    if not reconnect or retries >= len(RECONNECT_WAITS):
                        raise
                    wait = RECONNECT_WAITS[retries]
                    retries += 1
                    progress(f"AOL dropped the connection at {i:,}; reconnecting in {wait}s "
                             f"(attempt {retries} of {len(RECONNECT_WAITS)})...")
                    time.sleep(wait)
                    try:
                        client = reconnect()
                        current = select_folder(client, folder, readonly=True)
                        break
                    except (imaplib.IMAP4.abort, OSError):
                        continue
                if current != version:
                    raise ReviewError("The folder changed while reconnecting. Scan again.") from None
        yield client, set(batch), rows


def scan(client, username, ledger=None, progress=lambda text: None, reconnect=None):
    report = Report(username, ledger=ledger)
    folders = [(b"INBOX", False)]
    junk = special_folders(client).get(rb"\junk")
    if junk and junk.upper() != b"INBOX":
        folders.append((junk, True))
    else:
        report.notes.append("No distinct AOL Spam folder identified via IMAP; Inbox only.")
    grouped = {}
    unassigned = 0
    totals = {}
    for folder, is_junk in folders:
        label = "Spam" if is_junk else "Inbox"
        version = report.versions[folder] = select_folder(client, folder, readonly=True)
        uids = listed_uids(client)
        if len(uids) >= SCAN_LIMIT:
            report.notes.append(f"{label} is at AOL's {SCAN_LIMIT:,}-message IMAP limit; older mail may be hidden")
        collected = {}
        for client, batch, rows in fetch_batches(client, folder, version, uids, HEADERS, f"{label} headers",
                                                 progress, reconnect):
            for row in rows:
                if isinstance(row, tuple):
                    msg = parse_message(folder, is_junk, row, username)
                    if msg.uid in batch and not msg.deleted:
                        collected[msg.uid] = msg
        totals[label.lower()] = len(collected)
        report.notes.append(f"{label}: {len(collected):,} scanned")
        for msg in collected.values():
            if msg.sender:
                grouped.setdefault(msg.sender, []).append(msg)
            else:
                unassigned += 1
    if unassigned:
        report.notes.append(f"{unassigned:,} without a usable sender (not actionable)")
    for sender, messages in grouped.items():
        action, reason = classify(messages)
        # Preselect all block candidates, but only repeat senders for unsubscribe.
        selected = action == RULE or (action == UNSUB and len(messages) >= 2)
        saved = ledger.senders.get(sender.casefold(), {}) if ledger else {}
        if saved.get("action") in ACTIONS:
            action, reason, selected = saved["action"], "Your earlier decision", bool(saved.get("selected"))
        report.senders[sender] = Sender(messages, action, reason, selected, looks_like(messages))
    if ledger:
        if ledger.seen:
            report.new = {a for a in report.senders if a.casefold() not in ledger.seen}
        for address in report.senders:
            ledger.seen.setdefault(address.casefold(), now()[:10])
        ledger.log("scan", senders=len(report.senders), **totals)
        ledger.set_plan(report.senders)
        ledger.save()
    return report


RECEIPT_SUBJECT = re.compile(
    r"\b(?:receipts?|invoices?|statements?|bills?|payments?|refunds?|transactions?|"
    r"orders?|purchases?|balance due|past due|autopay|direct debit|service (?:notice|interruption)|"
    r"(?:power|water|gas|internet|service) outage|outage (?:alert|update)|account (?:alert|notice)|"
    r"tax (?:form|document|statement)|1099(?:-[A-Z]+)?|W-2|"
    r"(?:insurance |coverage )?policy (?:document|renewal|notice)|"
    r"(?:insurance |warranty )?claim (?:update|decision|number)|"
    r"warranty (?:registration|confirmation)|service (?:record|invoice|appointment)|title (?:order|documents?))\b", re.I
)
PROMO_SUBJECT = re.compile(
    r"\b(?:special offer|limited[- ]time offer|sale ends|shop now|coupon|pre[- ]?approved|"
    r"savings event|(?:save|get|take)\s+\d+%\s+off)\b", re.I
)
RECEIPT_DETAILS = {
    "account or card reference": re.compile(
        r"\b(?:account|card|loan|meter)(?:\s+(?:number|no\.?))?\s*"
        r"(?:ending\s+(?:in|with)|ends\s+in|(?:[:#]\s*)?[*x•]{2,})\s*\d{3,6}\b|"
        r"\b(?:account|card|loan|meter)\s+(?:number|no\.?|#)\s*[:#]?\s*\d{5,}\b", re.I
    ),
    "service or billing address": re.compile(
        r"\b(?:service|billing|shipping|delivery|property|installation) address\s*:?\s*"
        r"\d{1,7}\s+[\w .'-]{2,80}\s(?:st(?:reet)?|ave(?:nue)?|rd|road|dr(?:ive)?|ln|lane|"
        r"blvd|boulevard|ct|court|way|pl(?:ace)?|pkwy|parkway)\b", re.I
    ),
    "transaction or invoice reference": re.compile(
        r"\b(?:order|invoice|transaction|receipt|confirmation)\s*(?:number|no\.?|id|#)\s*[:#]?\s*"
        r"(?=[\w-]*\d)[a-z0-9][a-z0-9-]{3,}\b", re.I
    ),
    "policy, claim, or document reference": re.compile(
        r"\b(?:policy|claim|case|document|warranty|registration|service (?:order|ticket))\s*"
        r"(?:number|no\.?|id|#)\s*[:#]?\s*(?=[\w-]*\d)[a-z0-9][a-z0-9-]{3,}\b", re.I
    ),
    "billed or paid amount": re.compile(
        r"\b(?:amount (?:due|paid|charged|debited)|(?:payment|order|invoice|receipt|refund)\s+total|"
        r"(?:total|balance) (?:due|paid|charged))\s*[:=]?\s*(?:USD\s*)?\$\s*\d[\d,]*\.\d{2}\b", re.I
    ),
}
RECEIPT_PREVIEW = "(UID BODY.PEEK[]<0.32768>)"
RECORDS_SENDER = re.compile(
    r"bank|creditunion|utility|utilities|waterdistrict|electric|billing|receipt|statement|"
    r"insurance|bookkeeping|529|invest|dealership|chevrolet|costcoauto|portorchardford|"
    r"servic(?:ing|es?)|warranty|escrow|mortgage", re.I
)


class MailText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.hidden += 1
        elif not self.hidden and tag in ("p", "div", "br", "td", "tr", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self.hidden:
            self.hidden -= 1
        elif not self.hidden and tag in ("p", "div", "td", "tr", "li"):
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def message_preview(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)

    def text_parts(part):
        if part.get_content_disposition() == "attachment" or part.get_filename():
            return
        if part.get_content_maintype() == "multipart":
            for child in part.iter_parts():
                yield from text_parts(child)
        elif part.get_content_type() in ("text/plain", "text/html"):
            payload = part.get_payload(decode=True) or b""
            try:
                text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if part.get_content_type() == "text/html":
                parser = MailText()
                parser.feed(text)
                parser.close()
                text = "".join(parser.parts)
            yield text

    return " ".join(" ".join(text_parts(message)).split())


def receipt_evidence(subject, text=""):
    if not RECEIPT_SUBJECT.search(subject) or PROMO_SUBJECT.search(subject):
        return ()
    return tuple(label for label, pattern in RECEIPT_DETAILS.items()
                 if pattern.search(subject) or pattern.search(text))


@dataclass
class ReceiptReview:
    listed: int
    headers: int = 0
    preview_missing: int = 0
    matches: list[tuple[Message, tuple[str, ...]]] = field(default_factory=list)


def scan_receipt_folder(client, folder, label, username, progress, reconnect):
    version = select_folder(client, folder, readonly=True)
    uids = listed_uids(client)
    result = ReceiptReview(len(uids))
    candidates = {}
    for client, batch, rows in fetch_batches(client, folder, version, uids, HEADERS, f"{label} headers",
                                             progress, reconnect):
        seen = set()
        for row in rows:
            if not isinstance(row, tuple):
                continue
            msg = parse_message(folder, False, row, username)
            if msg.uid not in batch or msg.uid in seen:
                continue
            seen.add(msg.uid)
            if msg.deleted:
                continue
            result.headers += 1
            if not RECEIPT_SUBJECT.search(msg.subject) or PROMO_SUBJECT.search(msg.subject):
                continue
            if evidence := receipt_evidence(msg.subject):
                result.matches.append((msg, evidence))
            else:
                candidates[msg.uid] = msg
    for client, batch, rows in fetch_batches(client, folder, version, sorted(candidates, key=int), RECEIPT_PREVIEW,
                                             f"{label} previews", progress, reconnect, size=20):
        seen = set()
        for row in rows:
            if not isinstance(row, tuple):
                continue
            meta, raw = row
            if not (match := UID.search(meta)) or match[1] not in batch or match[1] in seen:
                continue
            seen.add(match[1])
            msg = candidates[match[1]]
            if evidence := receipt_evidence(msg.subject, message_preview(raw)):
                result.matches.append((msg, evidence))
        result.preview_missing += len(batch - seen)
    result.matches.sort(key=lambda item: int(item[0].uid), reverse=True)
    return client, result


def audit_filter_senders(filters, record_senders):
    """Check recorded From-contains rules, then flag weaker clues for manual review."""
    filters = sorted({address.casefold() for address in filters if "@" in address})
    senders = {address.casefold() for address in record_senders if "@" in address}
    direct = {sender: [rule for rule in filters if rule in sender] for sender in sorted(senders)}
    matched_rules = {rule for matches in direct.values() for rule in matches}
    domains = {sender.rsplit("@", 1)[1] for sender in senders}
    # A shared mailbox or privacy-relay provider does not imply a shared organization.
    domains -= PERSONAL_DOMAINS | {"privaterelay.appleid.com", "groups.io"}
    possible = [rule for rule in filters if rule not in matched_rules
                and (rule.rsplit("@", 1)[1] in domains or RECORDS_SENDER.search(rule))]
    return direct, possible


def scan_receipt_audit(client, username, progress=lambda text: None, reconnect=None):
    folders = special_folders(client)
    trash = folders.get(rb"\trash")
    if not trash or trash.upper() in (b"INBOX", BLOCKED_FOLDER.upper()):
        raise ReviewError("AOL did not identify a unique Trash folder. Nothing was scanned.")
    results = {}
    for folder, label in ((trash, "Trash"), (folders.get(BLOCKED_FOLDER), "Cleanup - Blocked")):
        if folder:
            client, results[label] = scan_receipt_folder(client, folder, label, username, progress, reconnect)
    ledger = Ledger(username)
    filters = [sender for sender in ledger.senders if ledger.is_done(sender, "filter")]
    record_senders = {msg.sender for result in results.values() for msg, _ in result.matches}
    direct, possible = audit_filter_senders(filters, record_senders)
    return results, direct, possible, len(filters)


BROWSER_SESSION = os.environ.get("AOL_CLEANUP_BROWSER_SESSION", "aol-cleanup")
FILTER_TOOL = shutil.which("playwright-cli")
# Runs inside the signed-in AOL webmail page: open Settings > Filters, then add one "From contains" rule per sender.
FILTER_SCRIPT = """async page => {
  const senders = %s;
  await page.goto('https://mail.aol.com/f/settings/1');
  await page.waitForTimeout(3000);
  await page.locator('a, button, [role=tab]').filter({ hasText: /^Filters$/ }).first().click();
  await page.waitForTimeout(3000);
  const panel = page.getByRole('main');
  const listText = async () => (await panel.getByRole('list').first().innerText().catch(() => '')).toLowerCase();
  const made = [];
  for (const sender of senders) {
    const rule = ('from contains "' + sender + '"').toLowerCase();
    if ((await listText()).includes(rule)) { made.push(sender); continue; }
    await page.getByRole('button', { name: 'Add new filters' }).click();
    await page.getByRole('textbox', { name: 'Type a filter name' }).fill('Cleanup - ' + sender);
    await page.getByRole('button', { name: 'Select a filter criterion' }).click();
    await page.getByRole('menuitemradio', { name: 'contains', exact: true }).click();
    await page.getByRole('textbox', { name: 'Type a filter value' }).fill(sender);
    await page.getByRole('button', { name: 'Select folder' }).click();
    await page.getByRole('menuitemradio', { name: 'Cleanup - Blocked', exact: true }).click();
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    let ok = false;
    for (let i = 0; i < 20 && !ok; i++) { await page.waitForTimeout(400); ok = (await listText()).includes(rule); }
    if (!ok) return { made, failed: sender };
    made.push(sender);
  }
  return { made };
}"""


def create_aol_filters(senders):
    """Create AOL webmail filters through the signed-in Playwright browser session; returns (made, error)."""
    if not FILTER_TOOL:
        return [], "playwright-cli isn't installed."
    folder = HISTORY_DIR / "browser"
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "make-filters.js"
    script.write_text(FILTER_SCRIPT % json.dumps(sorted(senders, key=str.casefold)), "utf-8")
    try:
        output = subprocess.run([FILTER_TOOL, f"-s={BROWSER_SESSION}", "run-code", f"--filename={script.name}"],
                                cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=60 + 15 * len(senders)).stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f"the browser step didn't finish ({type(exc).__name__})."
    finally:
        script.unlink(missing_ok=True)
    match = re.search(r"### Result\s*(\{.*?\})\s*(?:###|$)", output, re.S)
    try:
        result = json.loads(match[1]) if match else {}
    except ValueError:
        result = {}
    made = [sender for sender in result.get("made", []) if sender in senders]
    if not match:
        return made, "no result from the browser. Open the AOL session and sign in, then try again."
    return made, f"AOL didn't confirm the filter for {result['failed']}." if result.get("failed") else ""


def record_filters(ledger, senders):
    """Record created filters in the sidecar file shared with the browser automation."""
    if not senders:
        return
    sidecar = ledger.path.with_name(ledger.path.stem + ".filters-made.json")
    try:
        data = json.loads(sidecar.read_text("utf-8"))
    except (OSError, ValueError):
        data = {"at": now(), "senders": []}
    data["senders"] = sorted(set(data.get("senders", [])) | set(senders), key=str.casefold)
    sidecar.write_text(json.dumps(data, indent=1), "utf-8")
    ledger.plan["block"] = sorted(set(ledger.plan.get("block", [])) | {s.casefold() for s in senders}, key=str.casefold)
    ledger.save()


def move_to_trash(client, report, messages):
    if not messages or len(messages) > MOVE_LIMIT or len({msg.sender for msg in messages}) > SENDER_LIMIT:
        raise ReviewError(f"Select between 1 and {MOVE_LIMIT} messages from at most {SENDER_LIMIT} senders.")
    capabilities = checked(client.capability(), "checking support for MOVE")
    trash = special_folders(client).get(rb"\trash")
    if b"MOVE" not in b" ".join(capabilities).upper().split() or not trash:
        raise ReviewError("AOL did not advertise MOVE and a unique Trash folder. Nothing was moved.")
    folders = {}
    for msg in messages:
        folders.setdefault(msg.folder, set()).add(msg.uid)
    def present(ids):
        response = checked(client.uid("SEARCH", None, "UID", ids, "UNDELETED"), "checking selected messages")
        return {uid for row in response if row for uid in row.split()}

    # UIDs never get reused within a UIDVALIDITY, so a selected message that is no longer present
    # was removed elsewhere (AOL clears Spam on its own); move only what is still there.
    moved, gone = set(), set()
    try:
        for folder, uids in folders.items():
            if folder == trash:
                raise ReviewError("The source folder is already Trash.")
            if select_folder(client, folder, readonly=False) != report.versions[folder]:
                raise ReviewError("The folder's message ID version changed. Scan again.")
            ids = b",".join(sorted(uids, key=int))
            still = present(ids) & uids
            gone |= {(folder, uid) for uid in uids - still}
            if not still:
                continue
            # AOL answers OK to a larger UID MOVE but silently moves only the first 100 messages.
            ordered = sorted(still, key=int)
            for i in range(0, len(ordered), MOVE_CHUNK):
                chunk = ordered[i:i + MOVE_CHUNK]
                ids = b",".join(chunk)
                checked(client.uid("MOVE", ids, trash), "moving messages to Trash")
                remaining = checked(client.uid("SEARCH", None, "UID", ids), "verifying the move")
                left = {uid for row in remaining if row for uid in row.split()}
                moved |= {(folder, uid) for uid in chunk if uid not in left}
                if left:
                    error = ReviewError(f"AOL left {len(left)} of {len(chunk)} messages in place.")
                    error.retryable = True
                    raise error
    except ReviewError as exc:
        error = ReviewError(f"Trash batch stopped: {exc}")
        error.moved, error.gone, error.retryable = moved, gone, getattr(exc, "retryable", False)
        raise error from None
    except (imaplib.IMAP4.error, OSError):
        error = ReviewError("AOL connection failed during a Trash batch; some messages may have moved. "
                            "Click Delete again to continue.")
        error.moved, error.gone, error.retryable = moved, gone, True
        raise error from None
    return moved, gone


def move_in_batches(client, report, messages, progress=lambda text: None, reconnect=None):
    """Move messages to Trash in verified batches.

    Returns (moved, gone, error): messages moved, messages already removed elsewhere, and the error that
    stopped the run, if any, so partial progress is kept.
    """
    batches, batch, senders = [], [], set()
    for msg in sorted(messages, key=lambda m: (m.sender.casefold(), m.folder, int(m.uid))):
        if len(batch) == MOVE_LIMIT or (msg.sender not in senders and len(senders) == SENDER_LIMIT):
            batches.append(batch)
            batch, senders = [], set()
        batch.append(msg)
        senders.add(msg.sender)
    if batch:
        batches.append(batch)
    moved, gone = [], []
    for number, batch in enumerate(batches, 1):
        progress(f"Moving batch {number} of {len(batches)} ({len(moved):,} of {len(messages):,} moved)...")
        for attempt in range(len(RECONNECT_WAITS) + 1):
            try:
                done, missing = move_to_trash(client, report, batch)
                break
            except ReviewError as exc:
                done, missing = getattr(exc, "moved", set()), getattr(exc, "gone", set())
                moved.extend(msg for msg in batch if (msg.folder, msg.uid) in done)
                gone.extend(msg for msg in batch if (msg.folder, msg.uid) in missing)
                batch = [msg for msg in batch if (msg.folder, msg.uid) not in done | missing]
                # Dropped connections and partial moves are safe to retry: presence is re-checked first.
                if not batch or not reconnect or not getattr(exc, "retryable", False) or attempt == len(RECONNECT_WAITS):
                    return moved, gone, str(exc)
                wait = RECONNECT_WAITS[attempt]
                progress(f"{exc} Retrying in {wait}s (attempt {attempt + 1} of {len(RECONNECT_WAITS)})...")
                time.sleep(wait)
                try:
                    client = reconnect()
                except (ReviewError, imaplib.IMAP4.error, OSError):
                    continue
        moved.extend(msg for msg in batch if (msg.folder, msg.uid) in done)
        gone.extend(msg for msg in batch if (msg.folder, msg.uid) in missing)
    return moved, gone, ""


def delete_reason(address, row, ledger):
    """Why a sender's old mail may be deleted, or "" if it should be left alone."""
    if row.action == KEEP:
        return ""
    if row.action == RULE and row.selected:
        return "blocked"
    if ledger and ledger.is_done(address, "unsubscribed"):
        return "unsubscribed"
    if row.kind == "Spam / junk":
        return "spam"
    return ""


class ReviewWindow:
    def __init__(self, root):
        self.root = root
        self.report = None
        self.target = tk.StringVar(value=DEFAULT_TARGET)
        self.status = tk.StringVar(value="Nothing has been read or changed.")
        self.bucket = tk.StringVar(value="All senders")
        self.include_spam = tk.BooleanVar(value=True)
        root.title("AOL Mail Cleanup - local review")
        root.geometry("1320x700")
        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)
        bar = ttk.Frame(frame)
        bar.pack(fill="x")
        ttk.Label(bar, text="Windows credential label:").pack(side="left")
        ttk.Entry(bar, textvariable=self.target, width=34).pack(side="left", padx=6)
        self.scan_button = ttk.Button(bar, text="Scan read-only", command=self.start_scan)
        self.scan_button.pack(side="left")
        self.receipt_button = ttk.Button(bar, text="Audit receipts, records & filters...",
                                         command=self.start_receipt_review)
        self.receipt_button.pack(side="left", padx=6)
        ttk.Button(bar, text="Unsubscribe & filter report...", command=self.show_cleanup_report).pack(side="left")
        menu = ttk.Combobox(bar, state="readonly", textvariable=self.bucket,
                            values=("All senders", UNSUB, RULE, KEEP) + STATUSES, width=25)
        menu.pack(side="right")
        menu.bind("<<ComboboxSelected>>", lambda _: self.refresh())
        ttk.Label(frame, textvariable=self.status, wraplength=1050).pack(anchor="w", pady=6)
        table = ttk.Frame(frame)
        table.pack(fill="both", expand=True)
        cols = ("plan", "sender", "total", "inbox", "spam", "tome", "kind", "action", "status", "done", "reason")
        self.titles = dict(zip(cols, ("In plan", "Sender", "Mails", "Inbox", "Spam", "To you", "Looks like",
                                      "Proposal", "Status", "Done", "Why")))
        self.sort_by, self.sort_desc = "total", True
        self.tree = ttk.Treeview(table, columns=cols, show="headings", selectmode="extended")
        for col, width in zip(cols, (55, 240, 50, 50, 50, 55, 150, 155, 160, 170, 260)):
            self.tree.heading(col, command=lambda c=col: self.sort(c))
            self.tree.column(col, width=width, minwidth=40, stretch=col in ("sender", "reason"))
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.show_samples())
        self.tree.bind("<Double-1>", lambda _: self.toggle())
        self.tree.bind("<space>", lambda _: self.toggle())
        self.tree.bind("<Shift-Down>", lambda _: self.extend_selection(1))
        self.tree.bind("<Shift-Up>", lambda _: self.extend_selection(-1))
        self.tree.bind("<Control-a>", lambda _: self.tree.selection_set(self.tree.get_children()) or "break")
        self.tree.bind("<Button-3>", self.show_row_menu)
        self.row_menu = tk.Menu(root, tearoff=0)
        for item in (
                ("Delete selected (move to Trash)...", lambda: self.start_delete(selected_only=True)),
                ("Unsubscribe selected (one-click)...", self.start_unsubscribe),
                ("Block selected and create AOL filters...", self.block_selected), None,
                ("Set: Unsubscribe", lambda: self.set_action(UNSUB)),
                ("Set: Block/filter", lambda: self.set_action(RULE)),
                ("Set: Keep", lambda: self.set_action(KEEP)),
                ("Toggle in plan", self.toggle), None,
                ("Mark unsubscribed (history only)", lambda: self.mark("unsubscribed")),
                ("Mark filter made (history only)", lambda: self.mark("filter"))):
            if item is None:
                self.row_menu.add_separator()
            else:
                self.row_menu.add_command(label=item[0], command=item[1])
        self.samples = tk.StringVar()
        ttk.Label(frame, textvariable=self.samples, wraplength=1050).pack(anchor="w", pady=6)
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        more = ttk.Frame(frame)
        more.pack(fill="x", pady=(6, 0))
        bulk = ttk.Frame(frame)
        bulk.pack(fill="x", pady=(6, 0))
        self.buttons = [
            ttk.Button(actions, text="Toggle in plan", command=self.toggle),
            ttk.Button(actions, text="Set: Unsubscribe", command=lambda: self.set_action(UNSUB)),
            ttk.Button(actions, text="Set: Block/filter", command=lambda: self.set_action(RULE)),
            ttk.Button(actions, text="Set: Keep", command=lambda: self.set_action(KEEP)),
            ttk.Button(actions, text="View selected plan", command=self.show_plan),
            ttk.Button(more, text="Unsubscribe planned or highlighted (one-click)...", command=self.start_unsubscribe),
            ttk.Button(more, text="Mark unsubscribed", command=lambda: self.mark("unsubscribed")),
            ttk.Button(more, text="Mark filter made", command=lambda: self.mark("filter")),
            ttk.Button(more, text="Delete old mail (blocked/unsubscribed/spam)...", command=self.start_delete),
            ttk.Button(more, text="Delete selected...", command=lambda: self.start_delete(selected_only=True)),
            ttk.Button(bulk, text="Unsubscribe all candidates (no action taken)...",
                       command=self.unsubscribe_all_candidates),
            ttk.Button(bulk, text="Block items that need manual unsubscribe...", command=self.block_manual),
        ]
        for button in self.buttons:
            button.pack(side="left", padx=(0, 6))
        ttk.Checkbutton(more, text="Include AOL Spam", variable=self.include_spam).pack(side="left")
        ttk.Label(frame, text="Click a column header to sort. Shift+click, Shift+Up/Down or Ctrl+A selects several rows. "
                              "Plan choices and Mark buttons are saved to local history.").pack(anchor="w", pady=(6, 0))
        self.refresh()

    def sort(self, col):
        if self.sort_by == col:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_by, self.sort_desc = col, col in ("plan", "total", "inbox", "spam", "tome", "done")
        self.refresh()

    def row_values(self, address, row):
        total = len(row.messages)
        junk = sum(msg.junk for msg in row.messages)
        to_me = sum(msg.to_me for msg in row.messages) * 100 // total
        done = self.report.ledger.done_text(address) if self.report.ledger else ""
        status = sender_status(address, row, self.report.ledger, self.report.new)
        return ("Yes" if row.selected else "", address, total, total - junk, junk, to_me, row.kind,
                row.action, status, done, row.reason)

    def refresh(self):
        active = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        cols = self.tree["columns"]
        for col in cols:
            arrow = (" \u25bc" if self.sort_desc else " \u25b2") if col == self.sort_by else ""
            self.tree.heading(col, text=self.titles[col] + arrow)
        if self.report:
            bucket = self.bucket.get()
            rows = [(address, values) for address, values in
                    ((address, self.row_values(address, row)) for address, row in self.report.senders.items())
                    if bucket in ("All senders", values[7], values[8])]
            index = cols.index(self.sort_by)
            def key(item):
                value = item[1][index]
                return value if isinstance(value, int) else str(value).casefold()
            rows.sort(key=lambda item: item[0].casefold())
            rows.sort(key=key, reverse=self.sort_desc)
            for address, values in rows:
                values = values[:5] + (f"{values[5]}%",) + values[6:]
                self.tree.insert("", "end", iid=address, values=values)
            self.tree.selection_set([address for address in active if self.tree.exists(address)])
        self.show_samples()
        for button in self.buttons:
            button.configure(state="normal" if self.report else "disabled")

    def remember(self, update):
        ledger = self.report.ledger if self.report else None
        if ledger:
            update(ledger)
            ledger.set_plan(self.report.senders)
            try:
                ledger.save()
            except OSError:
                self.status.set(f"Couldn't save local history to {ledger.path}.")

    def show_row_menu(self, event):
        if not self.report:
            return
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
            self.tree.focus(row)
        if self.tree.selection():
            self.row_menu.tk_popup(event.x_root, event.y_root)
            self.row_menu.grab_release()

    def block_selected(self):
        chosen = list(self.tree.selection()) if self.report else []
        if not chosen:
            return
        self.set_action(RULE)
        self.offer_filters(chosen)

    def extend_selection(self, step):
        rows = self.tree.get_children()
        focus = self.tree.focus()
        if not rows or focus not in rows:
            return "break"
        index = min(max(rows.index(focus) + step, 0), len(rows) - 1)
        self.tree.selection_add(rows[index])
        self.tree.focus(rows[index])
        self.tree.see(rows[index])
        return "break"

    def unsubscribe_all_candidates(self):
        report = self.report
        if not report:
            return
        rows = [(address, row) for address, row in report.senders.items() if row.action == UNSUB
                and sender_status(address, row, report.ledger, report.new) in (NO_ACTION, PLANNED, NEW)]
        if not rows:
            messagebox.showinfo("Nothing to send", "No unsubscribe candidates without action remain. Scan again "
                                "to refresh.", parent=self.root)
            return
        self.start_unsubscribe(rows)

    def block_manual(self):
        report = self.report
        if not report or not report.ledger:
            return
        rows = [(address, row) for address, row in report.senders.items()
                if sender_status(address, row, report.ledger, report.new) == MANUAL]
        if not rows:
            messagebox.showinfo("Nothing to block", "No senders currently need a manual unsubscribe.", parent=self.root)
            return
        listing = "\n".join(address for address, _ in rows[:20]) + (f"\n...and {len(rows) - 20} more" if len(rows) > 20 else "")
        if not messagebox.askyesno(
                "Block senders that need manual unsubscribe",
                f"Switch {len(rows)} senders to Block/filter?\n\n{listing}\n\nTheir old mail can then be moved with "
                "Delete old mail. Next you can create AOL filters for them.", parent=self.root):
            return
        for _, row in rows:
            row.action, row.reason, row.selected = RULE, "Blocked: needs manual unsubscribe", True
        self.remember(lambda ledger: [ledger.decide(address, RULE, True) for address, _ in rows])
        self.refresh()
        self.offer_filters([address for address, _ in rows])

    def offer_filters(self, senders):
        if not FILTER_TOOL:
            messagebox.showinfo("AOL filters", "These senders are now set to Block. Creating AOL filters needs the "
                                "Playwright CLI (playwright-cli) and a signed-in AOL browser session.", parent=self.root)
            return
        if not messagebox.askyesno(
                "Create AOL filters",
                f"Create {len(senders)} AOL filters (From contains the address -> Cleanup - Blocked) in the signed-in "
                f"browser session '{BROWSER_SESSION}'?\n\nThe AOL webmail window must be open and signed in to "
                f"{self.report.username}.", parent=self.root):
            self.status.set(f"{len(senders)} senders set to Block. AOL filters weren't created.")
            return
        self.status.set(f"Creating {len(senders)} AOL filters in the browser...")
        results = queue.Queue()
        threading.Thread(target=lambda: results.put(create_aol_filters(senders)), daemon=True).start()
        ledger = self.report.ledger

        def poll():
            try:
                made, error = results.get_nowait()
            except queue.Empty:
                self.root.after(500, poll)
                return

            def update(ledger):
                for sender in made:
                    ledger.mark(sender, "filter")
                ledger.log("filters_created", senders=len(made), via="AOL webmail",
                           **({"error": error} if error else {}))
            if self.report and self.report.ledger is ledger:
                self.remember(update)
            else:
                update(ledger)
                ledger.save()
            record_filters(ledger, made)
            self.status.set(f"Created {len(made)} of {len(senders)} AOL filters." + (f" Stopped: {error}" if error else "")
                            + " Use Delete old mail to move their existing mail to Trash.")
            self.refresh()
        self.root.after(500, poll)

    def start_unsubscribe(self, rows=None):
        report = self.report
        if not report or not report.ledger:
            return
        if rows is None:
            highlighted = [(address, report.senders[address]) for address in self.tree.selection()]
            rows = highlighted or self.selected()
            if not rows:
                messagebox.showinfo("Nothing to send", "No senders are in the plan or highlighted. Highlight rows "
                                    "(Shift+click or Ctrl+A) or use Unsubscribe all candidates.", parent=self.root)
                return
        planned = [(address, row) for address, row in rows
                   if row.action == UNSUB and not report.ledger.is_done(address, "unsubscribed")]
        targets = {address: one_click_target(row) for address, row in planned}
        automatic = {address: url for address, url in targets.items() if url}
        manual = sorted(address for address, url in targets.items() if not url)
        if not automatic:
            messagebox.showinfo("Nothing to send", f"None of the {len(rows)} chosen senders offers one-click unsubscribe "
                                f"(or they are set to Block/Keep, already unsubscribed, or mostly in Spam). "
                                f"{len(manual)} need a manual unsubscribe or a block.", parent=self.root)
            return
        if not messagebox.askyesno(
                "Confirm unsubscribe",
                f"Send one-click unsubscribe requests (RFC 8058) to {len(automatic)} senders for {report.username}?\n\n"
                f"Each sender is told to remove this address from its list. Senders that are mostly in AOL Spam "
                f"are never contacted. {len(manual)} planned senders have no one-click option and will be marked "
                f"'needs manual' instead.", default="no", parent=self.root):
            return
        self.remember(lambda ledger: ledger.log("unsubscribe_requested", senders=len(automatic)))
        results = queue.Queue()
        self.status.set(f"Unsubscribing 0 of {len(automatic)}...")
        for button in self.buttons:
            button.configure(state="disabled")

        def worker():
            with ThreadPoolExecutor(max_workers=6) as pool:
                for address, (ok, detail) in zip(automatic, pool.map(one_click, automatic.values())):
                    results.put((address, ok, detail))
            results.put(None)

        tally = {"ok": 0, "failed": 0}

        def poll():
            while True:
                try:
                    item = results.get_nowait()
                except queue.Empty:
                    self.status.set(f"Unsubscribing {tally['ok'] + tally['failed']} of {len(automatic)}...")
                    self.root.after(200, poll)
                    return
                if item is None:
                    break
                address, ok, detail = item
                tally["ok" if ok else "failed"] += 1
                if ok:
                    report.ledger.mark(address, "unsubscribed")
                    report.ledger.attempt(address, "ok")
                else:
                    report.ledger.note(address, f"Unsubscribe failed ({detail})")
                    report.ledger.attempt(address, "failed", detail)

            def finish(ledger):
                for address in manual:
                    ledger.note(address, "Needs manual unsubscribe")
                    ledger.attempt(address, "manual", "No one-click unsubscribe offered")
                ledger.log("unsubscribe_done", **tally, manual=len(manual))
            self.remember(finish)
            self.status.set(f"Unsubscribed {tally['ok']}; failed {tally['failed']}; {len(manual)} need manual "
                            "unsubscribe in AOL webmail (see Done column). Mail already received is not moved.")
            self.refresh()

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(200, poll)

    def mark(self, step):
        chosen = list(self.tree.selection()) if self.report else []
        if not chosen:
            messagebox.showinfo("Nothing marked", "Highlight one or more rows first.", parent=self.root)
            return
        if chosen:
            def update(ledger):
                for address in chosen:
                    ledger.mark(address, step)
                ledger.log("marked", step=step, senders=len(chosen))
            self.remember(update)
            self.refresh()
            self.status.set(f"Recorded {len(chosen)} senders as {DONE_LABELS[step].lower()} in local history only. "
                            "Nothing was sent to the senders or changed in AOL.")

    def show_samples(self):
        active = self.tree.selection()
        subjects = [] if not self.report or not active else list(dict.fromkeys(
            msg.subject[:160] for msg in self.report.senders[active[0]].messages if msg.subject))
        self.samples.set("Sample subjects: " + (" | ".join(subjects[:3]) or "(select a sender)"))

    def toggle(self):
        if self.report:
            changed = []
            for address in self.tree.selection():
                row = self.report.senders[address]
                if row.action != KEEP:
                    row.selected = not row.selected
                    changed.append((address, row))
            self.remember(lambda ledger: [ledger.decide(a, r.action, r.selected) for a, r in changed])
            self.refresh()

    def set_action(self, action):
        if self.report:
            changed = []
            for address in self.tree.selection():
                row = self.report.senders[address]
                row.action, row.reason, row.selected = action, "Set by you", action != KEEP
                changed.append((address, row))
            self.remember(lambda ledger: [ledger.decide(a, r.action, r.selected) for a, r in changed])
            self.refresh()

    def selected(self):
        return [(address, row) for address, row in self.report.senders.items() if row.selected]

    def show_plan(self):
        selected = self.selected()
        if not selected:
            messagebox.showinfo("Cleanup plan", "No senders selected.", parent=self.root)
            return
        window = tk.Toplevel(self.root)
        window.title("Selected plan - no changes applied")
        text = tk.Text(window, wrap="word", width=90, height=28)
        scroll = ttk.Scrollbar(window, command=text.yview)
        scroll.pack(side="right", fill="y")
        text.configure(yscrollcommand=scroll.set)
        text.pack(fill="both", expand=True)
        for action in (UNSUB, RULE):
            text.insert("end", action + "\n")
            for address, row in sorted(selected):
                if row.action == action:
                    done = self.report.ledger.done_text(address) if self.report.ledger else ""
                    text.insert("end", f"  {address}  ({len(row.messages)} mails{'; ' + done if done else ''})\n")
            text.insert("end", "\n")
        text.configure(state="disabled")

    def start_scan(self):
        target = self.target.get().strip()
        if not target:
            messagebox.showerror("AOL Mail Cleanup", "Enter the Windows credential label.", parent=self.root)
            return
        if not messagebox.askyesno("Confirm account-owner permission",
                                   f"Scan AOL using credential '{target}'? Continue only if the account owner authorized this review.",
                                   parent=self.root):
            return
        self.run(target, lambda client, username, progress, reconnect:
                 scan(client, username, Ledger(username), progress, reconnect),
                 "Connecting to AOL...", self.show_report)

    def show_report(self, report):
        self.report = report
        self.status.set(f"{report.username} | " + " | ".join(report.notes) + f"\nStill in mailbox: "
                        + status_summary(report) + f"\nHistory: {report.ledger.path}")
        self.refresh()

    def show_cleanup_report(self):
        """Read-only report from local history; works without a scan."""
        try:
            username = self.report.username if self.report else read_credential(self.target.get().strip())[0]
            ledger = Ledger(username)
        except ReviewError as exc:
            messagebox.showerror("AOL Mail Cleanup", str(exc), parent=self.root)
            return
        window = tk.Toplevel(self.root)
        window.title("Unsubscribe and filter report - from local history")
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill="both", expand=True)
        text = tk.Text(frame, wrap="none", width=110, height=34)
        scroll = ttk.Scrollbar(frame, command=text.yview)
        scroll.pack(side="right", fill="y")
        text.configure(yscrollcommand=scroll.set)
        text.pack(fill="both", expand=True)
        text.insert("end", report_text(ledger, username))
        text.configure(state="disabled")

        def save_csv():
            from tkinter import filedialog
            path = filedialog.asksaveasfilename(parent=window, defaultextension=".csv",
                                                initialfile="aol-cleanup-report.csv", filetypes=[("CSV", "*.csv")])
            if path:
                write_report_csv(ledger, path)

        ttk.Button(window, text="Save as CSV...", command=save_csv).pack(anchor="e", padx=12, pady=(0, 12))

    def start_receipt_review(self):
        target = self.target.get().strip()
        if not target:
            messagebox.showerror("AOL Mail Cleanup", "Enter the Windows credential label.", parent=self.root)
            return
        if not messagebox.askyesno(
                "Confirm account-owner permission",
                f"Review Trash and Cleanup - Blocked using credential '{target}'? "
                "This reads headers and short message previews locally and checks recorded cleanup filters. "
                "It will not change mail. Continue only if the account owner authorized this review.",
                default="no", parent=self.root):
            return
        self.run(target, scan_receipt_audit, "Opening AOL folders read-only...", self.show_receipt_review,
                 preserve_report=True)

    def show_receipt_review(self, audit):
        results, direct, possible, filter_count = audit
        window = tk.Toplevel(self.root)
        window.title("Receipts, important records and cleanup filters - read-only")
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill="both", expand=True)
        summary = (f"{filter_count:,} locally recorded filters checked; "
                   f"{sum(bool(rules) for rules in direct.values()):,} candidate senders match a rule; "
                   f"{len(possible):,} other filters to review. "
                   "This does not verify authenticity or check unrecorded AOL rules. Nothing was changed.")
        if "Cleanup - Blocked" not in results:
            summary += "\nCleanup - Blocked was not found as a selectable folder."
        ttk.Label(frame, text=summary, wraplength=760).pack(anchor="w", pady=(0, 8))
        text = tk.Text(frame, wrap="word", width=96, height=25)
        scroll = ttk.Scrollbar(frame, command=text.yview)
        scroll.pack(side="right", fill="y")
        text.configure(yscrollcommand=scroll.set)
        text.pack(fill="both", expand=True)
        if possible:
            text.insert("end", "Other recorded filters to review (similar domain or sender name):\n"
                        + "\n".join(possible) + "\n\n")
        for label, result in results.items():
            text.insert("end", f"{label}: {len(result.matches):,} possible matches from {result.headers:,} messages\n")
            if result.headers < result.listed or result.preview_missing:
                text.insert("end", f"Not reviewed: {result.listed - result.headers:,} missing/deleted headers; "
                            f"{result.preview_missing:,} unavailable previews.\n")
            if result.listed >= SCAN_LIMIT:
                text.insert("end", f"Scan capped at {SCAN_LIMIT:,}; older mail may be hidden.\n")
            text.insert("end", "\n")
            for msg, evidence in sorted(result.matches, key=lambda item: not direct.get(item[0].sender.casefold())):
                rules = direct.get(msg.sender.casefold(), ())
                text.insert("end", f"{msg.subject}\n{msg.sender or 'Unknown sender'}"
                            + (f" | {msg.date}" if msg.date else "") + f"\nSignals: {', '.join(evidence)}\n")
                if rules:
                    text.insert("end", f"Recorded filter match: {', '.join(rules)}\n")
                text.insert("end", "\n")
        text.configure(state="disabled")

    def start_delete(self, selected_only=False):
        report = self.report
        highlighted = set(self.tree.selection())
        if selected_only:
            if not highlighted:
                messagebox.showinfo("Nothing selected", "Highlight one or more senders first (Shift+click, "
                                    "Shift+Up/Down or Ctrl+A).", parent=self.root)
                return
            kept = sorted(a for a in highlighted if report.senders[a].action == KEEP)
            reasons = {a: "selected" for a in highlighted if a not in kept}
            if kept and not reasons:
                messagebox.showinfo("Nothing to delete", f"All {len(kept)} highlighted senders are set to Keep, and "
                                    "Keep senders are never touched. Set them to Block/filter first.", parent=self.root)
                return
        else:
            kept = []
            reasons = {address: delete_reason(address, row, report.ledger) for address, row in report.senders.items()
                       if not highlighted or address in highlighted}
            reasons = {address: reason for address, reason in reasons.items() if reason}
        pending = [msg for address in reasons for msg in report.senders[address].messages
                   if self.include_spam.get() or not msg.junk]
        if not pending:
            messagebox.showinfo("Nothing to delete",
                                "No mail from blocked, unsubscribed, or spam senders"
                                + (" among the highlighted rows" if highlighted else "") + ". Senders set to Keep are never "
                                "touched; check Include AOL Spam to include that folder.", parent=self.root)
            return
        counts = {}
        for msg in pending:
            counts[msg.sender] = counts.get(msg.sender, 0) + 1
        by_reason = {}
        for address in counts:
            by_reason[reasons[address]] = by_reason.get(reasons[address], 0) + 1
        top = sorted(counts.items(), key=lambda item: -item[1])[:15]
        details = "\n".join(f"{sender}: {count}" for sender, count in top)
        if len(counts) > 15:
            details += f"\n...and {len(counts) - 15} more senders"
        spam_count = sum(msg.junk for msg in pending)
        scope = f"the {len(highlighted)} highlighted rows" if highlighted else "all senders"
        if not messagebox.askyesno(
                "Confirm delete old mail",
                f"Move {len(pending):,} messages from {len(counts)} senders ({scope}) to AOL Trash for {report.username}?\n\n"
                + ", ".join(f"{n} {reason}" for reason, n in sorted(by_reason.items())) + f" senders. "
                f"Inbox: {len(pending) - spam_count:,}; Spam: {spam_count:,}.\n\n{details}\n\n"
                + (f"Skipping {len(kept)} highlighted Keep senders.\n\n" if kept else "") +
                "Mail goes to Trash (recoverable until AOL empties it). Senders set to Keep are never touched. "
                "Covers the mail found by the last scan.", default="no", parent=self.root):
            return
        report.ledger.log("delete_requested", messages=len(pending), senders=len(counts))
        try:
            report.ledger.save()
        except OSError:
            messagebox.showerror("AOL Mail Cleanup", f"Couldn't save local history to {report.ledger.path}. Nothing was moved.",
                                 parent=self.root)
            return

        def finished(result):
            moved, gone, error = result
            keys = {(msg.folder, msg.uid) for msg in moved + gone}
            for address in list(report.senders):
                row = report.senders[address]
                row.messages = [msg for msg in row.messages if (msg.folder, msg.uid) not in keys]
                if not row.messages:
                    del report.senders[address]
            self.report = report
            moved_counts = {}
            for msg in moved:
                moved_counts[msg.sender] = moved_counts.get(msg.sender, 0) + 1

            def update(ledger):
                for sender, count in moved_counts.items():
                    ledger.mark(sender, "trashed", count)
                ledger.log("delete_verified", messages=len(moved), already_gone=len(gone), senders=len(moved_counts),
                           stopped=bool(error), **({"error": error} if error else {}))
            self.remember(update)
            remaining = len(pending) - len(moved) - len(gone)
            self.status.set(f"Moved {len(moved):,} messages to Trash"
                            + (f"; {len(gone):,} were already gone (AOL clears Spam on its own)" if gone else "") + "."
                            + (f" Stopped with {remaining:,} left: {error}" if error else ""))
            self.refresh()

        self.run(self.scan_target, lambda client, _, progress, reconnect:
                 move_in_batches(client, report, pending, progress, reconnect),
                 f"Moving {len(pending):,} messages to Trash...", finished, expected_user=report.username)

    def run(self, target, job, status, on_success, *, expected_user=None, preserve_report=False):
        previous_report, previous_status = self.report, self.status.get()
        self.report = None
        self.refresh()
        self.scan_button.configure(state="disabled")
        self.receipt_button.configure(state="disabled")
        self.status.set(status)
        results = queue.Queue()

        def worker():
            clients = []

            def reconnect():
                fresh, _ = connect(target, username)
                clients.append(fresh)
                return fresh

            try:
                client, username = connect(target, expected_user)
                clients.append(client)
                result = job(client, username, lambda text: results.put((None, text)), reconnect)
                results.put((True, result))
            except ReviewError as exc:
                results.put((False, str(exc)))
            except (OSError, imaplib.IMAP4.error) as exc:
                # IMAP status text and socket errors carry no message content, so they're safe to show.
                detail = " ".join(str(exc).split())[:160]
                results.put((False, f"AOL IMAP connection or command failed ({type(exc).__name__}: {detail}). "
                                    "Wait a few minutes and scan again."))
            except Exception as exc:
                # Do not log raw exceptions that may contain private header data.
                results.put((False, f"Unexpected local error ({type(exc).__name__}). No report is available."))
            finally:
                for client in clients:
                    try:
                        client.logout()
                    except (OSError, imaplib.IMAP4.error):
                        pass

        def poll():
            try:
                success, value = results.get_nowait()
            except queue.Empty:
                self.root.after(100, poll)
                return
            if success is None:
                self.status.set(value)
                self.root.after(100, poll)
                return
            self.scan_button.configure(state="normal")
            self.receipt_button.configure(state="normal")
            if preserve_report:
                self.report = previous_report
                self.status.set(previous_status)
                self.refresh()
            if success:
                if not preserve_report:
                    self.scan_target = target
                on_success(value)
            else:
                if preserve_report:
                    messagebox.showerror("Receipts and records audit stopped", value, parent=self.root)
                else:
                    self.status.set(value)

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(100, poll)


def main():
    if "--report" in sys.argv[1:]:
        # Print the unsubscribe/filter report from local history without connecting to AOL.
        username = read_credential(DEFAULT_TARGET)[0]
        ledger = Ledger(username)
        sys.stdout.reconfigure(encoding="utf-8")
        print(report_text(ledger, username))
        if "--csv" in sys.argv[1:]:
            path = sys.argv[sys.argv.index("--csv") + 1]
            write_report_csv(ledger, path)
            print(f"\nSaved {path}")
        return
    root = tk.Tk()
    window = ReviewWindow(root)
    if "--scan" in sys.argv[1:]:
        # Start the scan once the window is up; it still asks for owner-permission confirmation.
        root.after(300, window.start_scan)
    root.mainloop()


if __name__ == "__main__":
    main()
