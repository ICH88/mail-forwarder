#!/usr/bin/env python3
"""Auto-forward new mail from one mailbox to another (APPEND mode).

Polls the source IMAP inbox for unseen messages and copies each one
BYTE-FOR-BYTE into the destination mailbox via IMAP APPEND. Because the
message is stored directly instead of being re-submitted through SMTP,
Google's pipeline never touches its headers: the copy keeps the original
sender, date, threading and recipients exactly as they were. Reply and
Reply-All therefore target the real participants, with no rewriting and
no workaround headers.

A brand-new conversation stored this way DOES raise the normal Gmail push
notification on the phone, so no synthetic mail is sent at all: the
source account stays strictly send-free and nothing has to be cleaned
up afterwards.
(Gmail stays quiet when an APPEND joins a thread that already exists in
the destination, which is the one known gap. Set PING_MODE=smtp to also
send the old disposable ping mail if that ever becomes annoying.)

Stdlib only: no third-party dependencies.
"""

import imaplib
import json
import logging
import os
import re
import smtplib
import sys
import time
import uuid
from email import message_from_bytes
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from datetime import timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("mail-forwarder")


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        log.error("Missing required environment variable: %s", name)
        sys.exit(1)
    return value


# --- Source account (read side) -------------------------------------------
IMAP_HOST = env("IMAP_HOST")
IMAP_USER = env("IMAP_USER")
IMAP_PASS = env("IMAP_PASS")
# Folders to poll, comma-separated. Default: INBOX only. Set to e.g.
# "INBOX,spam" to also forward mail that the SOURCE account's spam filter
# flagged, leaving spam decisions to the destination. Entries are matched
# case-insensitively against the source account's real folder names and
# IMAP attributes: "spam" resolves via \Junk/\Spam, "sent" via \Sent,
# "trash" via \Trash, "all" via \All, "inbox" is INBOX. Anything else is
# used as a literal folder name. This keeps the config free of locale-
# specific names like "[Gmail]/Spam" (the destination account shows
# localized names such as "[Gmail]/Papierkorb").
IMAP_FOLDERS = [f.strip() for f in os.environ.get("FOLDERS", os.environ.get("IMAP_FOLDER", "INBOX")).split(",") if f.strip()]
IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))

# --- Destination account (write side) --------------------------------------
DEST_IMAP_HOST = env("DEST_IMAP_HOST", IMAP_HOST)
DEST_IMAP_PORT = int(os.environ.get("DEST_IMAP_PORT", str(IMAP_PORT)))
DEST_IMAP_USER = env("DEST_IMAP_USER")
DEST_IMAP_PASS = env("DEST_IMAP_PASS")

# --- SMTP: used ONLY for the optional notification ping --------------------
# PING_MODE=off (default) relies on the push notification that Gmail itself
# raises for an APPENDed message. It is reliable for brand-new
# conversations but Gmail stays quiet when the APPEND joins a thread that
# already exists in the destination - i.e. precisely the re-forward case.
# Set PING_MODE=smtp to also send the disposable ping mail as a fallback.
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_USER = os.environ.get("SMTP_USER", IMAP_USER)
SMTP_PASS = os.environ.get("SMTP_PASS", IMAP_PASS)
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
PING_MODE = os.environ.get("PING_MODE", "off").strip().lower()

FORWARD_TO = env("FORWARD_TO")

POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
MAX_MESSAGES_PER_CYCLE = int(os.environ.get("MAX_MESSAGES_PER_CYCLE", "20"))
# How long a notification ping stays in the destination before the
# forwarder deletes it again. Long enough to read the push notification
# and glance at the ping, short enough to keep the inbox clean.
NOTIFY_TTL_SECONDS = int(os.environ.get("NOTIFY_TTL_SECONDS", "600"))
PINGS_FILE = os.environ.get("PINGS_FILE", "/data/pings.json")
# Socket timeout for every IMAP operation. Without it, a silently dead TCP
# connection (WSL NAT dropping idle sockets, Gmail keepalive expiry) blocks
# reads forever and the poller stalls without a trace; with it, a hung cycle
# raises, main() logs it, and the next poll reconnects.
IMAP_TIMEOUT_SECONDS = int(os.environ.get("IMAP_TIMEOUT_SECONDS", "60"))

# Pending notification pings: [{"token": str, "ts": float, "found": bool}]
pings: list[dict] = []


def connect_imap(host: str, port: int, user: str, password: str) -> imaplib.IMAP4_SSL:
    box = imaplib.IMAP4_SSL(host, port)
    box.sock.settimeout(IMAP_TIMEOUT_SECONDS)
    box.login(user, password)
    return box


def connect_smtp() -> smtplib.SMTP:
    if SMTP_PORT == 465:
        server: smtplib.SMTP = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT)
    else:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT)
        server.starttls()
    server.login(SMTP_USER, SMTP_PASS)
    return server


def load_pings() -> list[dict]:
    try:
        with open(PINGS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return [p for p in data if isinstance(p, dict) and "token" in p and "ts" in p]
    except (OSError, ValueError):
        pass
    return []


def save_pings() -> None:
    try:
        with open(PINGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(pings, fh)
    except OSError:
        pass


def is_loop_risk(msg) -> bool:
    """Skip messages that were themselves auto-forwarded (e.g. a ping
    looped back by Google), or anything explicitly marked as automated,
    to avoid forwarding loops."""
    if msg.get("X-Auto-Forwarded"):
        return True
    auto_submitted = msg.get("Auto-Submitted", "")
    return auto_submitted.lower() not in ("", "no")


def resolve_gmail_folder(box: imaplib.IMAP4_SSL, attribute: bytes) -> str | None:
    """Find a Gmail system folder by its IMAP attribute (b"\\Trash", b"\\Sent",
    b"\\All", b"\\Junk" ...). Non-English Gmail accounts expose localized
    names ("[Gmail]/Papierkorb" instead of "[Gmail]/Trash"), so hardcoding
    the English name fails silently on those accounts."""
    try:
        status, data = box.list()
        if status == "OK":
            for line in data:
                if not line or attribute not in line:
                    continue
                m = re.search(rb'"([^"]+)"\s*$', line)
                if m:
                    return m.group(1).decode()
    except Exception:
        pass
    return None


# Maps the generic FOLDERS keywords onto IMAP attributes. "inbox" is not
# listed: it is the literal, universally named INBOX folder.
FOLDER_ATTRIBUTE_KEYWORDS = {
    "spam": (b"\\Junk", b"\\Spam"),
    "junk": (b"\\Junk", b"\\Spam"),
    "sent": (b"\\Sent",),
    "trash": (b"\\Trash",),
    "all": (b"\\All",),
    "drafts": (b"\\Drafts",),
    "starred": (b"\\Flagged",),
    "important": (b"\\Important",),
}


def resolve_source_folder(box: imaplib.IMAP4_SSL, entry: str) -> str:
    """Resolve one FOLDERS entry to a real folder name on the source
    account. Generic keywords (spam, sent, trash, all, ...) are looked up
    via IMAP attributes, so the config never depends on the account's UI
    language; anything else is treated as a literal folder name."""
    low = entry.lower()
    if low == "inbox":
        return "INBOX"
    if low in FOLDER_ATTRIBUTE_KEYWORDS:
        for attribute in FOLDER_ATTRIBUTE_KEYWORDS[low]:
            name = resolve_gmail_folder(box, attribute)
            if name:
                return name
        log.warning("No folder with attribute %s on source account; keeping %r", FOLDER_ATTRIBUTE_KEYWORDS[low][0].decode(), entry)
        return entry
    return entry


def quote_crit(mid: str) -> str:
    return 'HEADER Message-ID "%s"' % mid.replace('"', "")


def q(folder: str) -> str:
    """Quote a folder name for IMAP commands when it contains spaces.
    imaplib passes mailbox names through verbatim, so "[Gmail]/Spam"
    would be sent unquoted; Gmail tolerates that, but quoting is the
    RFC-correct form and keeps every command consistent."""
    if " " in folder and not folder.startswith('"'):
        return '"%s"' % folder
    return folder


def dest_replace_old_copy(
    dest: imaplib.IMAP4_SSL,
    mid: str,
    all_mail: str | None,
    trash: str | None,
    spam: str | None = None,
) -> None:
    """If a copy of this Message-ID already exists in the destination
    (re-marked mail being re-forwarded, or an old SMTP-style forward),
    remove it so the new APPEND does not stack a duplicate. Deleted
    copies are purged from Trash afterwards so nothing lingers."""
    if not mid:
        return
    crit = quote_crit(mid)
    # 1) INBOX copies: \Deleted + expunge (Gmail moves them to Trash).
    try:
        if dest.select("INBOX")[0] == "OK":
            status, data = dest.uid("search", None, crit)
            uids = data[0].split() if status == "OK" else []
            if uids:
                for uid in uids:
                    dest.uid("store", uid, "+FLAGS", "\\Deleted")
                dest.expunge()
                log.info("Removed %d old copy(ies) from destination INBOX", len(uids))
    except Exception as exc:
        log.warning("Old-copy cleanup (INBOX) failed: %s", exc)
    # 2) Archived copies: \Deleted is ignored in All Mail, so move them
    #    to Trash through Gmail's label interface instead.
    if all_mail:
        try:
            if dest.select('"%s"' % all_mail)[0] == "OK":
                status, data = dest.uid("search", None, crit)
                uids = data[0].split() if status == "OK" else []
                if uids:
                    for uid in uids:
                        dest.uid("store", uid, "+X-GM-LABELS", r'"\\Trash"')
                    log.info("Moved %d archived copy(ies) to Trash", len(uids))
        except Exception as exc:
            log.warning("Old-copy cleanup (All Mail) failed: %s", exc)
    # 3) Purge Trash so replaced copies leave no trace.
    if trash:
        try:
            if dest.select('"%s"' % trash)[0] == "OK":
                status, data = dest.uid("search", None, crit)
                uids = data[0].split() if status == "OK" else []
                if uids:
                    for uid in uids:
                        dest.uid("store", uid, "+FLAGS", "\\Deleted")
                    dest.expunge()
                    log.info("Purged %d old copy(ies) from Trash", len(uids))
        except Exception as exc:
            log.warning("Old-copy cleanup (Trash) failed: %s", exc)
    # 4) Destination Spam copies: \Deleted + expunge purges them for good
    #    (Gmail removes spam-folder messages permanently on expunge).
    if spam:
        try:
            if dest.select('"%s"' % spam)[0] == "OK":
                status, data = dest.uid("search", None, crit)
                uids = data[0].split() if status == "OK" else []
                if uids:
                    for uid in uids:
                        dest.uid("store", uid, "+FLAGS", "\\Deleted")
                    dest.expunge()
                    log.info("Purged %d old copy(ies) from destination Spam", len(uids))
        except Exception as exc:
            log.warning("Old-copy cleanup (Spam) failed: %s", exc)


def dest_append(dest: imaplib.IMAP4_SSL, raw: bytes, msg, folder: str = "INBOX") -> None:
    """APPEND the raw message into the given destination folder (INBOX by
    default; spam-sourced mail goes to the destination Spam folder), unread,
    with the original Date as internal date so the thread sorts by real time."""
    internal = None
    date_hdr = msg.get("Date")
    if date_hdr:
        try:
            internal = parsedate_to_datetime(date_hdr)
            if internal is not None and internal.tzinfo is None:
                # Date header without timezone: imaplib APPEND requires an
                # aware datetime; assume UTC rather than failing the forward.
                internal = internal.replace(tzinfo=timezone.utc)
        except Exception:
            internal = None
    status, _ = dest.append(q(folder), "", internal, raw)
    if status != "OK":
        raise RuntimeError("APPEND rejected by destination server")


def send_ping(server: smtplib.SMTP, msg) -> str:
    """Send a tiny SMTP notification mail. SMTP delivery is the only thing
    that triggers the phone push notification; the ping is disposable and
    is deleted from the destination again after NOTIFY_TTL_SECONDS."""
    token = uuid.uuid4().hex
    subj = msg.get("Subject", "(no subject)")
    ping = EmailMessage()
    ping["From"] = IMAP_USER
    ping["To"] = FORWARD_TO
    ping["Subject"] = "\U0001F4EC %s" % subj
    ping["X-Auto-Forwarded"] = "1"
    ping["X-Fwd-Ping"] = token
    ping.set_content(
        "New mail forwarded to this inbox:\n"
        "\n"
        "  From:    %s\n"
        "  Date:    %s\n"
        "  Subject: %s\n"
        "\n"
        "The full, unmodified copy is in your inbox (delivered by the mail\n"
        "forwarder). This notice deletes itself automatically.\n"
        % (msg.get("From", "(unknown)"), msg.get("Date", "(unknown)"), subj)
    )
    server.send_message(ping, from_addr=IMAP_USER, to_addrs=[FORWARD_TO])
    return token


def expire_pings(dest: imaplib.IMAP4_SSL, trash: str | None, sent: str | None) -> None:
    """Delete notification pings that have served their purpose. An entry
    is kept until the ping is really gone (INBOX delete moves it to Trash,
    so it usually takes two cycles), or up to 24h if it never arrived."""
    global pings
    folders = ["INBOX"]
    if trash:
        folders.append('"%s"' % trash)
    if sent:
        folders.append('"%s"' % sent)
    now = time.time()
    remaining: list[dict] = []
    for p in pings:
        age = now - p["ts"]
        if age < NOTIFY_TTL_SECONDS:
            remaining.append(p)
            continue
        if age > 86400:
            continue  # give up on this one
        try:
            crit = 'HEADER X-Fwd-Ping "%s"' % p["token"]
            alive = False
            for folder in folders:
                if dest.select(folder)[0] != "OK":
                    continue
                status, data = dest.uid("search", None, crit)
                uids = data[0].split() if status == "OK" else []
                if uids:
                    alive = True
                    for uid in uids:
                        dest.uid("store", uid, "+FLAGS", "\\Deleted")
                    dest.expunge()
                    log.info("Deleted expired notification ping in %s", folder)
            if alive:
                p["found"] = True
                remaining.append(p)
            elif p.get("found"):
                pass  # gone for good -> drop the entry
            else:
                remaining.append(p)  # never delivered yet -> keep waiting
        except Exception as exc:
            log.warning("Ping expiry failed for %s: %s", p.get("token"), exc)
            remaining.append(p)
    pings = remaining


def process_folder(box, dest, server, folder: str, dest_all, dest_trash, dest_spam,
                   is_spam_src: bool = False) -> None:
    status, _ = box.select(q(folder))
    if status != "OK":
        log.warning("Cannot select folder %r", folder)
        return
    # Mail sourced from the source account's spam folder is mirrored into the
    # destination's Spam folder, not its INBOX: Gmail's spam filter never sees
    # IMAP-APPENDed mail, so the routing has to be explicit. The spam flag
    # is decided by the caller via the source account's \Junk attribute, so
    # routing stays correct regardless of the folder's localized name.
    target = dest_spam if is_spam_src else "INBOX"
    if is_spam_src and not target:
        log.warning("[%s] Destination Spam folder unresolved; skipping", folder)
        return
    status, data = box.uid("search", None, "UNSEEN")
    if status != "OK":
        return
    uids = data[0].split()
    if not uids:
        return
    log.info("[%s] Found %d unseen message(s)", folder, len(uids))

    for uid in uids[:MAX_MESSAGES_PER_CYCLE]:
        status, fetched = box.uid("fetch", uid, "(BODY.PEEK[])")
        if status != "OK" or not fetched or fetched[0] is None:
            log.warning("Could not fetch UID %s in %s", uid.decode(), folder)
            continue
        raw = b""
        for part in fetched:
            if isinstance(part, tuple):
                raw = part[1]
                break
        if not raw:
            continue

        msg = message_from_bytes(raw)
        if is_loop_risk(msg):
            box.uid("store", uid, "+FLAGS", "\\Seen")
            continue

        mid = (msg.get("Message-ID") or "").strip()
        try:
            # Replace any old copy first, then store the byte-for-byte
            # original, then fire the notification ping.
            dest_replace_old_copy(dest, mid, dest_all, dest_trash, dest_spam)
            dest_append(dest, raw, msg, target)
            box.uid("store", uid, "+FLAGS", "\\Seen")
            log.info(
                "[%s] APPENDed '%s' -> %s %s",
                folder, msg.get("Subject", "(no subject)"), DEST_IMAP_USER, target,
            )
            if PING_MODE == "smtp":
                try:
                    token = send_ping(server, msg)
                    pings.append({"token": token, "ts": time.time(), "found": False})
                    save_pings()
                except smtplib.SMTPException as exc:
                    log.error("Copy stored but notification ping failed: %s", exc)
        except Exception as exc:
            log.error("Failed to forward UID %s in %s: %s", uid.decode(), folder, exc)
            # Do not mark as seen; retry next cycle.


def process_cycle() -> None:
    box = connect_imap(IMAP_HOST, IMAP_PORT, IMAP_USER, IMAP_PASS)
    try:
        # Resolve every FOLDERS entry via IMAP attributes where possible,
        # so no locale-specific folder name is ever hardcoded.
        folders = [resolve_source_folder(box, f) for f in IMAP_FOLDERS]
        # The source account's real spam folder, for attribute-based spam
        # routing (not name matching, which breaks on localized names).
        src_spam = resolve_gmail_folder(box, b"\\Junk") or resolve_gmail_folder(box, b"\\Spam")
        dest = connect_imap(DEST_IMAP_HOST, DEST_IMAP_PORT, DEST_IMAP_USER, DEST_IMAP_PASS)
        try:
            # Resolve the destination's Gmail system folders via their IMAP
            # attributes: non-English account UIs expose localized names
            # ([Gmail]/Papierkorb etc.) that must not be hardcoded.
            dest_all = resolve_gmail_folder(dest, b"\\All")
            dest_trash = resolve_gmail_folder(dest, b"\\Trash")
            dest_sent = resolve_gmail_folder(dest, b"\\Sent")
            dest_spam = resolve_gmail_folder(dest, b"\\Junk")
            server = None
            try:
                if PING_MODE == "smtp":
                    server = connect_smtp()
                for folder in folders:
                    process_folder(
                        box, dest, server, folder, dest_all, dest_trash, dest_spam,
                        is_spam_src=bool(src_spam) and folder == src_spam,
                    )
            finally:
                if server is not None:
                    try:
                        server.close()
                    except Exception:
                        pass
            if PING_MODE == "smtp":
                save_pings()
                expire_pings(dest, dest_trash, dest_sent)
                save_pings()
        finally:
            try:
                dest.logout()
            except Exception:
                pass
    finally:
        try:
            box.logout()
        except Exception:
            pass


def main() -> None:
    global pings
    pings = load_pings()
    log.info(
        "Starting APPEND mode: copying new mail from %s (%s) byte-for-byte "
        "into %s via IMAP APPEND, polling every %ds; ping mode: %s",
        ",".join(IMAP_FOLDERS), IMAP_USER, DEST_IMAP_USER,
        POLL_SECONDS, PING_MODE,
    )
    while True:
        try:
            process_cycle()
        except (imaplib.IMAP4.error, OSError) as exc:
            log.warning("Cycle failed (%s); retrying in %ds", exc, POLL_SECONDS)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()