"""Read-only IMAP access built on IMAPClient.

Mailboxes are always opened with ``readonly=True`` (EXAMINE, not SELECT), so
flags such as \\Seen are not altered by reading or syncing. The deliberate
exceptions to "no writing IMAP commands" are the two draft operations —
``append_draft`` APPENDs a new message to the drafts folder, and
``delete_draft`` removes one message, only if it is flagged ``\\Draft`` and
lives in the drafts folder (STORE \\Deleted + UID EXPUNGE, nothing else) —
and ``move_message``, which moves one message to another folder (UID MOVE,
or UID COPY + STORE \\Deleted + UID EXPUNGE). Nothing here ever deletes
mail outside the drafts folder.
"""

from __future__ import annotations

import email
import html
import re
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

from imapclient import IMAPClient

from .config import Account


@dataclass
class Attachment:
    filename: str | None
    mime_type: str | None
    size: int
    data: bytes


@dataclass
class ParsedEmail:
    uid: int
    message_id: str | None
    in_reply_to: str | None
    references: list[str]
    from_addr: str
    to_addr: str
    subject: str
    date: str | None  # ISO 8601
    body: str
    attachments: list[Attachment]


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001
        return value


def _iso_date(msg: Message) -> str | None:
    raw = msg.get("Date")
    if not raw:
        return None
    try:
        return parsedate_to_datetime(raw).isoformat()
    except Exception:  # noqa: BLE001
        return None


class _HtmlText(HTMLParser):
    """Collect visible text from HTML, dropping script/style/head content."""

    _SKIP = {"script", "style", "head", "title"}
    _BREAK = {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BREAK or tag == "td":
            self.parts.append("\n" if tag in self._BREAK else " ")

    def handle_data(self, data) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _HtmlText()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML degrades to tag stripping
        return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())
    text = "".join(parser.parts).replace("\u00a0", " ").replace("\u200c", "")
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _decode_text(part: Message) -> str:
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:  # unknown charset label
        return payload.decode("utf-8", errors="replace")


def _body_and_attachments(msg: Message) -> tuple[str, list[Attachment]]:
    """Plain-text body, falling back to text extracted from HTML parts.

    Many senders (Apple, PayPal, …) ship HTML only or an empty text/plain
    alternative, so the HTML is used whenever no usable plain text exists.
    """
    body_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[Attachment] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disposition = str(part.get("Content-Disposition") or "").lower()
        ctype = part.get_content_type()
        filename = part.get_filename()
        is_attachment = "attachment" in disposition or filename is not None
        if is_attachment:
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                Attachment(
                    filename=_decode(filename) or None,
                    mime_type=ctype,
                    size=len(payload),
                    data=payload,
                )
            )
        elif ctype == "text/plain":
            body_parts.append(_decode_text(part))
        elif ctype == "text/html":
            html_parts.append(_decode_text(part))
    body = "\n".join(body_parts).strip()
    if not body and html_parts:
        body = "\n".join(html_to_text(h) for h in html_parts).strip()
    return (body, attachments)


def parse_message(uid: int, raw: bytes) -> ParsedEmail:
    msg = email.message_from_bytes(raw)
    body, attachments = _body_and_attachments(msg)
    refs = (msg.get("References") or "").split()
    return ParsedEmail(
        uid=uid,
        message_id=(msg.get("Message-ID") or None),
        in_reply_to=(msg.get("In-Reply-To") or None),
        references=refs,
        from_addr=_decode(msg.get("From")),
        to_addr=_decode(msg.get("To")),
        subject=_decode(msg.get("Subject")),
        date=_iso_date(msg),
        body=body,
        attachments=attachments,
    )


class ImapConnection:
    """Thin read-only wrapper around IMAPClient as a context manager."""

    def __init__(self, account: Account) -> None:
        self.account = account
        self._client: IMAPClient | None = None

    def __enter__(self) -> "ImapConnection":
        self._client = IMAPClient(
            self.account.host, port=self.account.port, ssl=self.account.ssl
        )
        self._client.login(self.account.user, self.account.password)
        return self

    def __exit__(self, *exc) -> None:
        if self._client is not None:
            try:
                self._client.logout()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

    @property
    def client(self) -> IMAPClient:
        assert self._client is not None, "connection not opened"
        return self._client

    def list_folders(self) -> list[str]:
        return [entry[2] for entry in self.client.list_folders()]

    def list_folders_with_flags(self) -> list[tuple[str, set[str]]]:
        """Return ``(name, flags)`` per folder, flags decoded to a str set."""
        out: list[tuple[str, set[str]]] = []
        for flags, _delim, name in self.client.list_folders():
            decoded = {f.decode() if isinstance(f, bytes) else f for f in flags}
            out.append((name, decoded))
        return out

    def examine(self, folder: str) -> dict:
        """Open a folder read-only; returns SELECT/EXAMINE response."""
        return self.client.select_folder(folder, readonly=True)

    def search_uids_since(self, last_uid: int) -> list[int]:
        uids = self.client.search(["UID", f"{last_uid + 1}:*"])
        return [u for u in uids if u > last_uid]

    def fetch_raw(self, uid: int) -> bytes | None:
        resp = self.client.fetch([uid], ["RFC822"])
        item = resp.get(uid)
        return item.get(b"RFC822") if item else None

    DRAFTS_FALLBACK_NAMES = ("Entwürfe", "Drafts", "INBOX.Drafts", "INBOX/Drafts")

    def find_drafts_folder(self) -> str:
        """Locate the drafts folder via the \\Drafts SPECIAL-USE flag.

        Falls back to well-known folder names if the server does not
        advertise a flagged drafts folder.
        """
        folders = self.client.list_folders()
        for flags, _delim, name in folders:
            if b"\\Drafts" in flags:
                return name
        names = {name for _flags, _delim, name in folders}
        for candidate in self.DRAFTS_FALLBACK_NAMES:
            if candidate in names:
                return candidate
        raise ValueError(
            f"No drafts folder found for account '{self.account.name}'"
        )

    def append_draft(self, folder: str, raw: bytes) -> int | None:
        """Store a message in ``folder`` with the \\Draft flag (IMAP APPEND).

        The single write operation in this module: it only ever adds a new
        message and never touches existing ones. Returns the new UID when
        the server reports it (UIDPLUS APPENDUID), else None.
        """
        resp = self.client.append(folder, raw, flags=[b"\\Draft"])
        match = re.search(rb"APPENDUID \d+ (\d+)", resp or b"")
        return int(match.group(1)) if match else None

    _DRAFT_HEADERS = b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM TO SUBJECT DATE)]"

    @staticmethod
    def _draft_summary(uid: int, item: dict) -> dict:
        flags = {f.decode() if isinstance(f, bytes) else f for f in item.get(b"FLAGS", ())}
        header = next(
            (v for k, v in item.items() if isinstance(k, bytes) and k.startswith(b"BODY[HEADER")),
            b"",
        )
        msg = email.message_from_bytes(header or b"")
        return {
            "uid": uid,
            "message_id": (msg.get("Message-ID") or "").strip() or None,
            "to": _decode(msg.get("To")),
            "subject": _decode(msg.get("Subject")),
            "date": _iso_date(msg),
            "is_draft": "\\Draft" in flags,
        }

    def list_drafts(self, folder: str, limit: int = 50) -> list[dict]:
        """List messages in the drafts folder, newest first (read-only)."""
        self.examine(folder)
        uids = sorted(self.client.search(["ALL"]), reverse=True)[:limit]
        if not uids:
            return []
        resp = self.client.fetch(uids, ["FLAGS", self._DRAFT_HEADERS])
        return [self._draft_summary(uid, resp[uid]) for uid in uids if uid in resp]

    def delete_draft(
        self, folder: str, uid: int | None = None, message_id: str | None = None
    ) -> dict:
        """Permanently delete one draft from the drafts folder.

        The second deliberate write operation next to ``append_draft``. It is
        narrowly fenced: the message must carry the ``\\Draft`` flag and live
        in ``folder`` (the caller passes the drafts folder), it is addressed
        by UID or ``Message-ID`` header, and the expunge is a UID EXPUNGE so
        that no other message flagged ``\\Deleted`` is swept away with it.
        Servers without UIDPLUS are refused rather than risking that.
        """
        if (uid is None) == (message_id is None):
            raise ValueError("Pass exactly one of 'uid' or 'message_id'")
        if not self.client.has_capability("UIDPLUS"):
            raise ValueError(
                "IMAP server lacks UIDPLUS; refusing to expunge without UID EXPUNGE"
            )
        self.client.select_folder(folder, readonly=False)
        if message_id is not None:
            wanted = message_id.strip()
            if not wanted.startswith("<"):
                wanted = f"<{wanted}>"
            found = self.client.search(["HEADER", "Message-ID", wanted])
            if not found:
                raise ValueError(f"No draft with Message-ID {wanted} in '{folder}'")
            if len(found) > 1:
                raise ValueError(
                    f"Message-ID {wanted} is ambiguous in '{folder}' (UIDs {found}); use 'uid'"
                )
            uid = found[0]
        resp = self.client.fetch([uid], ["FLAGS", self._DRAFT_HEADERS])
        if uid not in resp:
            raise ValueError(f"No message with UID {uid} in '{folder}'")
        summary = self._draft_summary(uid, resp[uid])
        if not summary["is_draft"]:
            raise ValueError(
                f"UID {uid} in '{folder}' is not flagged \\Draft; refusing to delete it"
            )
        self.client.add_flags([uid], [b"\\Deleted"])
        self.client.expunge([uid])  # UID EXPUNGE (UIDPLUS)
        return summary

    # --- moving -------------------------------------------------------------

    def resolve_folder(self, spec: str) -> tuple[str, set[str]]:
        """Resolve a folder given by exact name, case-insensitive name, or a
        SPECIAL-USE flag such as ``\\Archive`` / ``\\Trash``.

        Returns the server's folder name and its flags. Non-selectable
        folders are refused.
        """
        wanted = spec.strip()
        if not wanted:
            raise ValueError("Folder must not be empty")
        folders = [
            (name, {f.decode() if isinstance(f, bytes) else f for f in flags})
            for flags, _delim, name in self.client.list_folders()
        ]
        match = None
        if wanted.startswith("\\"):
            flag = wanted.lower()
            match = next((f for f in folders if flag in {x.lower() for x in f[1]}), None)
        if match is None:
            match = next((f for f in folders if f[0] == wanted), None)
        if match is None:
            ci = [f for f in folders if f[0].lower() == wanted.lower()]
            if len(ci) == 1:
                match = ci[0]
        if match is None:
            raise ValueError(
                f"No folder '{spec}' in account '{self.account.name}'. "
                f"Available: {', '.join(sorted(f[0] for f in folders))}"
            )
        if "\\Noselect" in match[1] or "\\NonExistent" in match[1]:
            raise ValueError(f"Folder '{match[0]}' cannot hold messages")
        return match

    @staticmethod
    def _norm_mid(value: str | None) -> str | None:
        if not value:
            return None
        value = value.strip()
        if not value:
            return None
        return value if value.startswith("<") else f"<{value}>"

    def _uid_by_message_id(self, message_id: str) -> list[int]:
        return sorted(self.client.search(["HEADER", "Message-ID", message_id]))

    def _locate(
        self,
        source: str,
        uid: int,
        message_id: str | None,
        uidvalidity: int | None,
    ) -> tuple[int, str | None]:
        """SELECT ``source`` read-write and confirm which UID to write to.

        The UID comes from the index, so it is checked before anything is
        written: the folder's UIDVALIDITY must still match and the message
        at that UID must carry the expected ``Message-ID`` header. If not,
        the message is looked up by ``Message-ID`` instead; if that is not
        unique, a ValueError is raised and nothing is changed.

        Returns ``(uid, normalised Message-ID)``.
        """
        wanted = self._norm_mid(message_id)
        meta = self.client.select_folder(source, readonly=False)
        uid_ok = uidvalidity is None or meta.get(b"UIDVALIDITY") == uidvalidity
        if uid_ok:
            resp = self.client.fetch([uid], ["BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"])
            item = resp.get(uid)
            if item is None:
                uid_ok = False
            elif wanted is not None:
                header = next(
                    (v for k, v in item.items()
                     if isinstance(k, bytes) and k.startswith(b"BODY[HEADER")),
                    b"",
                )
                found = self._norm_mid(
                    email.message_from_bytes(header or b"").get("Message-ID")
                )
                uid_ok = found == wanted
        if not uid_ok:
            if wanted is None:
                raise ValueError(
                    f"UID {uid} is no longer valid in '{source}' and the message has "
                    "no Message-ID to look it up; not moved (re-sync and retry)"
                )
            candidates = self._uid_by_message_id(wanted)
            if not candidates:
                raise ValueError(
                    f"Message {wanted} is no longer in '{source}' (moved or deleted?)"
                )
            if len(candidates) > 1:
                raise ValueError(
                    f"Message-ID {wanted} is ambiguous in '{source}' (UIDs {candidates}); not moved"
                )
            uid = candidates[0]

        return uid, wanted

    def move_message(
        self,
        source: str,
        uid: int,
        dest: str,
        message_id: str | None = None,
        uidvalidity: int | None = None,
        locate_in: str | None = None,
    ) -> dict:
        """Move one message from ``source`` to ``dest``.

        ``locate_in`` names the folder in which to look up the message's new
        UID instead of ``dest`` (Gmail: a message moved out of the trash is
        indexed from All Mail, not from the label it was moved to).

        The UID is verified first (see ``_locate``). Uses UID MOVE (RFC 6851)
        when available, else UID COPY + STORE \\Deleted + UID EXPUNGE (UIDPLUS required, so
        no other \\Deleted message is expunged with it).

        Returns ``{"uid", "new_uid", "message_id"}``; ``new_uid`` is None if
        the server did not report it and it could not be found by header.
        """
        has_move = self.client.has_capability("MOVE")
        if not has_move and not self.client.has_capability("UIDPLUS"):
            raise ValueError(
                "IMAP server supports neither MOVE nor UIDPLUS; refusing to move"
            )
        uid, wanted = self._locate(source, uid, message_id, uidvalidity)

        if has_move:
            resp = self.client.move([uid], dest)
        else:
            resp = self.client.copy([uid], dest)
            self.client.add_flags([uid], [b"\\Deleted"])
            self.client.expunge([uid])  # UID EXPUNGE (UIDPLUS)

        new_uid = None
        text = resp.decode(errors="replace") if isinstance(resp, bytes) else str(resp or "")
        m = re.search(r"COPYUID \d+ (\S+) (\S+)", text)
        if locate_in is None and m and m.group(2).isdigit():
            new_uid = int(m.group(2))
        if new_uid is None and wanted is not None:
            self.client.select_folder(locate_in or dest, readonly=True)
            found = self._uid_by_message_id(wanted)
            new_uid = found[-1] if found else None
        return {"uid": uid, "new_uid": new_uid, "message_id": wanted}

    # --- Gmail labels -------------------------------------------------------

    def is_gmail(self) -> bool:
        return self.client.has_capability("X-GM-EXT-1")

    @staticmethod
    def _labels(raw) -> set[str]:
        return {x.decode() if isinstance(x, bytes) else str(x) for x in (raw or ())}

    def gmail_folder_labels(self) -> dict[int, list[str]]:
        """Labels of every message in the currently examined folder (Gmail)."""
        uids = sorted(self.client.search(["ALL"]))
        out: dict[int, list[str]] = {}
        for i in range(0, len(uids), 1000):
            resp = self.client.fetch(uids[i:i + 1000], ["X-GM-LABELS"])
            for uid, item in resp.items():
                out[uid] = sorted(self._labels(item.get(b"X-GM-LABELS")))
        return out

    def gmail_relabel(
        self,
        source: str,
        uid: int,
        add: tuple[str, ...] = (),
        remove: tuple[str, ...] = (),
        message_id: str | None = None,
        uidvalidity: int | None = None,
    ) -> dict:
        """Change the Gmail labels of one message (X-GM-LABELS STORE).

        Gmail has no folders, only labels: archiving means removing the
        ``\\Inbox`` label, "moving" to a label means adding it and removing
        ``\\Inbox``. The message itself stays where it is (in All Mail, with
        the same UID); nothing is copied or deleted. The UID is verified
        first (see ``_locate``).

        Labels already present (or already absent) are left alone; with
        nothing to change no STORE is sent and ``changed`` is False.

        Returns ``{"uid", "message_id", "changed", "labels_before",
        "labels_after"}``.
        """
        if not self.is_gmail():
            raise ValueError("Labels are a Gmail feature (X-GM-EXT-1 missing)")
        uid, wanted = self._locate(source, uid, message_id, uidvalidity)
        before = self._labels(self.client.get_gmail_labels([uid]).get(uid))
        to_add = [lb for lb in add if lb not in before]
        to_remove = [lb for lb in remove if lb in before]
        if to_add:
            self.client.add_gmail_labels([uid], to_add, silent=True)
        if to_remove:
            self.client.remove_gmail_labels([uid], to_remove, silent=True)
        after = (
            self._labels(self.client.get_gmail_labels([uid]).get(uid))
            if to_add or to_remove else before
        )
        return {
            "uid": uid,
            "message_id": wanted,
            "changed": bool(to_add or to_remove),
            "labels_before": sorted(before),
            "labels_after": sorted(after),
        }
