# mail-forwarder

Forwards new mail from one mailbox into another mailbox by
**fetching via IMAP and storing the message byte-for-byte with IMAP
APPEND**. Nothing is ever re-submitted through SMTP, so Google's pipeline
never touches the headers: the copy keeps the original sender, date,
threading and recipients exactly as they were. Reply and Reply-All target
the real participants.

The source account is strictly **read-only** — no SPF/DKIM workarounds,
no DNS changes, no sent-mail residue.

## How notification works

A message APPENDed into a **brand-new conversation** triggers Gmail's own
push notification on the phone (verified 2026-12-29). No synthetic ping
mail is needed, so nothing has to be created and cleaned up afterwards.

Known gap: when an APPEND joins a thread that **already exists** in the
destination (e.g. re-marking an old message unread to re-forward it),
Gmail treats it as "conversation updated" and may stay silent. If that
ever becomes annoying, set `PING_MODE=smtp` to also send the old
disposable notification ping (requires the commented SMTP block in
`.env`; the ping deletes itself after `NOTIFY_TTL_SECONDS`).

## Prerequisites

1. IMAP access enabled on both accounts
   (Gmail: Settings → Forwarding and POP/IMAP → Enable IMAP).
2. An **app password** for each account (required with 2-Step
   Verification; create at myaccount.google.com/apppasswords). The
   destination app password needs IMAP write access only — the
   forwarder never sends mail.

## Run

```bash
cp .env.example .env   # edit credentials
docker compose up -d --build
docker compose logs -f
```

## Behavior

- Polls the source folders (`FOLDERS`, e.g. `INBOX,spam`) every
  `POLL_SECONDS`; forwards each **unseen** message. Folder entries are
  universal keywords resolved via IMAP attributes — `INBOX`, `spam`
  (`\Junk`), `sent`, `trash`, `all`, `drafts`, `starred`, `important` —
  so the config never depends on the account's UI language (a German
  account exposes `[Gmail]/Papierkorb`, an English one `[Gmail]/Trash`).
  Unknown entries are treated as literal folder names.
- **Replace semantics:** before APPENDing, any older copy of the same
  Message-ID in the destination (INBOX, archive, Trash, Spam) is removed,
  so marking a message unread in the source re-delivers a clean copy
  instead of stacking duplicates.
- **Spam routing:** mail sourced from the source account's spam folder
  (the `spam` keyword, resolved via `\Junk`) is APPENDed into the
  *destination's* Spam folder, not
  its INBOX. Gmail's spam filter only runs on SMTP delivery and never
  re-classifies IMAP-APPENDed messages, so routing has to be explicit;
  this keeps the destination inbox free of source spam (and APPENDs into
  Spam don't trigger phone notifications). Verified 2026-12-29.
- The APPEND keeps the original `Date` as internal date, so threads sort
  by real time.
- Forwarded messages are marked seen in the source; originals stay there.
- Loop protection: messages already carrying `X-Auto-Forwarded` or
  `Auto-Submitted` are skipped (insurance; with `PING_MODE=off` the
  forwarder never sends anything that could loop).
- Gmail system folders on **both** accounts are resolved via IMAP
  attributes (`\All`, `\Trash`, `\Sent`, `\Junk`), so localized account
  UIs (e.g. German `[Gmail]/Papierkorb`) work without any hardcoded
  names.
- On failure the message stays unseen and is retried next cycle.

## Caveats

- The host running the container must be up; mail arriving while it's
  down is still forwarded on the next cycle (it stays UNSEEN), as long
  as it hasn't been deleted from the source mailbox.
- Replying to a forwarded message in the destination mailbox targets
  the original participants. If the original sender address is also
  added as a "Send as" address in the destination Gmail (Settings →
  Accounts → "Send mail as"), the reply is composed and sent from that
  address — the natural setup for personal forwarding, so conversations
  continue under the original identity without touching the source
  account.