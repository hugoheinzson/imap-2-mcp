"""MCP server exposing search/read tools over the local index, plus drafts.

Search and reads are served from the SQLite/FTS index (fast, offline);
``list_mailboxes`` and ``list_drafts`` query IMAP live. Three tools write to
IMAP: ``create_draft`` APPENDs a draft (optionally with attachments
re-fetched from IMAP or Paperless) to the account's drafts folder,
``delete_draft`` removes a message from that folder, but only if it is
flagged as a draft, and ``move_email`` moves indexed messages to another
folder (e.g. the archive; on Gmail it changes labels) — it never deletes. Mail can never be sent from
here (there is no SMTP in this project). The optional
``send_attachment_to_paperless`` re-fetches an attachment read-only and posts
it to Paperless-ngx; it never changes the mailbox. Transport is streamable
HTTP so the client may run on a different machine than this server.
"""

from __future__ import annotations

import json
import logging

import anyio

from mcp.server.fastmcp import FastMCP

from .attachments import (
    InlineAttachment,
    download_url,
    list_drop_files,
    read_drop_file,
    read_inline,
)
from .compose import build_draft
from .config import Config
from .db import Database
from .imap_client import ImapConnection
from .paperless import (
    PaperlessClient,
    fetch_attachment,
    task_document_id,
    task_error,
    task_status,
)
from .sync import SyncWorker

logger = logging.getLogger(__name__)

# Upper bound for all attachments of one draft. Base64 adds a third, and most
# providers reject messages above ~25 MB.
MAX_DRAFT_ATTACHMENT_BYTES = 20 * 1024 * 1024


def build_app(config: Config, db: Database, sync: SyncWorker) -> FastMCP:
    mcp = FastMCP("imap-2-mcp", host=config.http_host, port=config.http_port)
    paperless = (
        PaperlessClient(config.paperless_url, config.paperless_token)
        if config.paperless_url and config.paperless_token
        else None
    )

    def _rows(query: str, params: tuple) -> list[dict]:
        with db.connect() as conn:
            return [dict(r) for r in conn.execute(query, params).fetchall()]

    def _labels_out(rows: list[dict]) -> list[dict]:
        """Decode the Gmail ``labels`` column; drop it for other accounts."""
        for r in rows:
            if "labels" in r:
                raw = r.pop("labels")
                if raw is not None:
                    r["labels"] = json.loads(raw)
        return rows

    def _label_clause(label: str, col: str = "labels") -> tuple[str, str]:
        """WHERE fragment matching one Gmail label, case-insensitive.

        The leading backslash of system labels is optional, and ``INBOX`` /
        ``Posteingang`` mean ``\\Inbox``.
        """
        wanted = label.strip().lstrip("\\").lower()
        if wanted in ("inbox", "posteingang"):
            wanted = "inbox"
        if not wanted:
            raise ValueError("Label must not be empty")
        return (
            f"EXISTS (SELECT 1 FROM json_each({col}) "
            "WHERE ulower(ltrim(json_each.value, '\\')) = ?)",
            wanted,
        )

    @mcp.tool()
    def list_mailboxes(account: str) -> list[str]:
        """List the IMAP folders/mailboxes of a configured account (live)."""
        acc = config.account(account)
        if acc is None:
            raise ValueError(f"Unknown account '{account}'")
        with ImapConnection(acc) as conn:
            return conn.list_folders()

    @mcp.tool()
    def list_recent(
        account: str,
        folder: str | None = None,
        limit: int = 20,
        label: str | None = None,
    ) -> list[dict]:
        """List the most recent indexed messages, newest first.

        Gmail accounts are indexed from All Mail, so ``folder`` does not tell
        what is in the Inbox there; use ``label`` instead (``INBOX`` for the
        Gmail Inbox, or any label name such as ``Belege``). Gmail messages
        carry their ``labels``.
        """
        clauses = ["account = ?"]
        params: list = [account]
        if folder:
            clauses.append("folder = ?")
            params.append(folder)
        if label:
            frag, value = _label_clause(label)
            clauses.append(frag)
            params.append(value)
        params.append(min(limit, 100))
        return _labels_out(_rows(
            f"""SELECT id, account, folder, uid, from_addr, to_addr, subject,
                       date, has_attach, labels
                FROM messages WHERE {' AND '.join(clauses)}
                ORDER BY date DESC LIMIT ?""",
            tuple(params),
        ))

    @mcp.tool()
    def get_email(message_id: int) -> dict | None:
        """Get a single indexed message (incl. body and attachment metadata)."""
        rows = _labels_out(_rows("SELECT * FROM messages WHERE id = ?", (message_id,)))
        if not rows:
            return None
        msg = rows[0]
        msg["attachments"] = _rows(
            "SELECT id, filename, mime_type, size, (text IS NOT NULL) AS has_text "
            "FROM attachments WHERE message_id = ?",
            (message_id,),
        )
        return msg

    @mcp.tool()
    def get_thread(message_id: int) -> list[dict]:
        """Get all indexed messages sharing the thread of the given message."""
        rows = _rows("SELECT thread_key FROM messages WHERE id = ?", (message_id,))
        if not rows or not rows[0]["thread_key"]:
            return _labels_out(_rows("SELECT * FROM messages WHERE id = ?", (message_id,)))
        return _labels_out(_rows(
            "SELECT * FROM messages WHERE thread_key = ? ORDER BY date ASC",
            (rows[0]["thread_key"],),
        ))

    @mcp.tool()
    def search(
        query: str,
        account: str | None = None,
        folder: str | None = None,
        limit: int = 20,
        label: str | None = None,
    ) -> list[dict]:
        """Full-text search over subject, body, sender and attachment text.

        ``query`` uses SQLite FTS5 syntax (e.g. ``rechnung AND 2025``,
        ``"genaue phrase"``). Matches in message text and attachment text are
        merged and ranked. ``label`` restricts to Gmail messages with that
        label (``INBOX`` = in the Gmail Inbox); Gmail results carry their
        ``labels``.
        """
        limit = min(limit, 100)
        clauses = ["m.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?) "
                   "OR m.id IN (SELECT a.message_id FROM attachments a "
                   "JOIN attachments_fts f ON f.rowid = a.id WHERE attachments_fts MATCH ?)"]
        params: list = [query, query]
        where = [f"({clauses[0]})"]
        if account:
            where.append("m.account = ?")
            params.append(account)
        if folder:
            where.append("m.folder = ?")
            params.append(folder)
        if label:
            frag, value = _label_clause(label, "m.labels")
            where.append(frag)
            params.append(value)
        params.append(limit)
        return _labels_out(_rows(
            f"""SELECT m.id, m.account, m.folder, m.uid, m.from_addr, m.to_addr,
                       m.subject, m.date, m.has_attach, m.labels
                FROM messages m WHERE {' AND '.join(where)}
                ORDER BY m.date DESC LIMIT ?""",
            tuple(params),
        ))

    @mcp.tool()
    def search_attachments(query: str, limit: int = 20) -> list[dict]:
        """Search only within attachment contents/filenames (FTS5 syntax)."""
        return _rows(
            """SELECT a.id AS attachment_id, a.filename, a.mime_type, a.size,
                      m.id AS message_id, m.subject, m.from_addr, m.date
               FROM attachments_fts f
               JOIN attachments a ON a.id = f.rowid
               JOIN messages m ON m.id = a.message_id
               WHERE attachments_fts MATCH ?
               ORDER BY m.date DESC LIMIT ?""",
            (query, min(limit, 100)),
        )

    @mcp.tool()
    def get_attachment_text(attachment_id: int) -> str | None:
        """Return the extracted text of an attachment, or None if unavailable."""
        rows = _rows("SELECT text FROM attachments WHERE id = ?", (attachment_id,))
        return rows[0]["text"] if rows else None

    @mcp.tool()
    async def create_draft(
        account: str,
        body: str,
        to: str | None = None,
        subject: str | None = None,
        cc: str | None = None,
        bcc: str | None = None,
        reply_to_message_id: int | None = None,
        attachment_ids: list[int] | None = None,
        paperless_document_ids: list[int] | None = None,
        paperless_original: bool = False,
        attachment_files: list[str] | None = None,
        attachment_urls: list[str] | None = None,
        inline_attachments: list[InlineAttachment] | None = None,
    ) -> dict:
        """Create a draft e-mail in the account's IMAP drafts folder.

        The draft is only stored (IMAP APPEND with the \\Draft flag) — it is
        NEVER sent; sending stays a manual step in the mail client. With
        ``reply_to_message_id`` (the id of an indexed message) the draft is
        threaded as a reply: ``to`` defaults to the original sender and
        ``subject`` to ``Re: <original subject>``.

        Files can be attached server-side (they never pass through the
        client): ``attachment_ids`` are ids of attachments of indexed mails
        (from ``get_email``/``search_attachments``, any account), re-fetched
        read-only from IMAP. ``paperless_document_ids`` are Paperless-ngx
        document ids (only when Paperless is configured); by default the
        archived PDF is attached, ``paperless_original=True`` attaches the
        file as originally consumed. At most 20 MB in total.

        More sources, for files that are not in a mail or in Paperless:
        ``attachment_files`` are paths inside the server's drop folder (see
        ``list_attachment_files``; the user fills it from any device, e.g. via
        Dropbox). ``attachment_urls`` are direct download links the server
        fetches itself (Dropbox share links work as they are). For small
        things you write yourself (an .ics, .csv, .txt, .vcf) use
        ``inline_attachments`` with ``filename`` and ``content`` (text) or
        ``content_base64``.

        IMPORTANT: a file that exists only in the chat (an upload, a pasted
        image) cannot be attached — the server never receives its bytes. Do not
        create the draft without it silently: tell the user to put the file
        into the drop folder or send a share link, then attach it from there.
        The result lists every attachment actually included.
        """
        # IMAP fetches and Paperless downloads block: keep them off the loop.
        return await anyio.to_thread.run_sync(
            lambda: _create_draft(
                account, body, to, subject, cc, bcc, reply_to_message_id,
                attachment_ids or [], paperless_document_ids or [], paperless_original,
                attachment_files or [], attachment_urls or [], inline_attachments or [],
            )
        )

    def _create_draft(
        account, body, to, subject, cc, bcc, reply_to_message_id,
        attachment_ids, paperless_document_ids, paperless_original,
        attachment_files=(), attachment_urls=(), inline_attachments=(),
    ) -> dict:
        acc = config.account(account)
        if acc is None:
            raise ValueError(f"Unknown account '{account}'")
        if paperless_document_ids and paperless is None:
            raise ValueError("Paperless is not configured (PAPERLESS_URL/PAPERLESS_API_TOKEN)")
        if attachment_files and not config.attachment_dir:
            raise ValueError("No attachment folder is configured (ATTACHMENT_DIR)")

        in_reply_to: str | None = None
        if reply_to_message_id is not None:
            rows = _rows(
                "SELECT message_id, from_addr, subject FROM messages WHERE id = ?",
                (reply_to_message_id,),
            )
            if not rows:
                raise ValueError(f"No indexed message with id {reply_to_message_id}")
            orig = rows[0]
            in_reply_to = orig["message_id"]  # may be None; then no threading headers
            if to is None:
                to = orig["from_addr"]
            if subject is None:
                subject = orig["subject"] or ""
                if not subject.lower().startswith("re:"):
                    subject = f"Re: {subject}"
        if not to or not subject:
            raise ValueError(
                "'to' and 'subject' are required unless replying to an indexed message"
            )

        files: list[tuple[str, str | None, bytes]] = []
        for att_id in attachment_ids:
            att = fetch_attachment(config, db, att_id)
            files.append((att.filename, att.mime_type, att.data))
        for doc_id in paperless_document_ids:
            files.append(paperless.download(doc_id, original=paperless_original))

        def room_left() -> int:
            return MAX_DRAFT_ATTACHMENT_BYTES - sum(len(d) for _, _, d in files)

        # The size caps below are checked while reading, so an oversized file
        # is refused before it is downloaded or loaded completely.
        for rel in attachment_files:
            files.append(read_drop_file(config.attachment_dir, rel, room_left()))
        for url in attachment_urls:
            files.append(download_url(url, room_left()))
        for spec in inline_attachments:
            files.append(read_inline(spec, room_left()))
        total = sum(len(data) for _, _, data in files)
        if total > MAX_DRAFT_ATTACHMENT_BYTES:
            raise ValueError(
                f"Attachments total {total / 1048576:.1f} MB, limit is "
                f"{MAX_DRAFT_ATTACHMENT_BYTES // 1048576} MB"
            )

        raw, draft_message_id = build_draft(
            from_addr=acc.from_addr or acc.user,
            to=to,
            subject=subject,
            body=body,
            cc=cc,
            bcc=bcc,
            in_reply_to=in_reply_to,
            attachments=files,
        )
        with ImapConnection(acc) as conn:
            folder = conn.find_drafts_folder()
            uid = conn.append_draft(folder, raw)
        logger.info(
            "Draft created: account=%s folder=%s uid=%s attachments=%d",
            account, folder, uid, len(files),
        )
        return {
            "account": account,
            "folder": folder,
            "uid": uid,
            "message_id": draft_message_id,
            "to": to,
            "subject": subject,
            "attachments": [
                {"filename": name, "mime_type": mime, "size": len(data)}
                for name, mime, data in files
            ],
        }

    @mcp.tool()
    def list_attachment_files(query: str | None = None, limit: int = 100) -> list[dict]:
        """List files in the server's attachment drop folder, newest first.

        The drop folder is how files that live outside any mail reach a draft:
        the user puts them there from any device (a synced cloud folder).
        Pass a returned ``path`` to ``create_draft(attachment_files=[...])``.
        ``query`` filters by (part of) the path, case-insensitively.
        """
        if not config.attachment_dir:
            raise ValueError("No attachment folder is configured (ATTACHMENT_DIR)")
        return list_drop_files(config.attachment_dir, query, limit)

    @mcp.tool()
    async def list_drafts(account: str, limit: int = 50) -> list[dict]:
        """List the drafts in the account's IMAP drafts folder (live, newest first).

        Returns ``uid``, ``message_id``, ``to``, ``subject`` and ``date`` per
        draft — the identifiers ``delete_draft`` accepts. ``create_draft``
        returns the same ``uid``/``message_id`` for the draft it just stored.
        """
        return await anyio.to_thread.run_sync(lambda: _list_drafts(account, limit))

    def _list_drafts(account: str, limit: int) -> list[dict]:
        acc = config.account(account)
        if acc is None:
            raise ValueError(f"Unknown account '{account}'")
        with ImapConnection(acc) as conn:
            folder = conn.find_drafts_folder()
            return [
                {"folder": folder, **d}
                for d in conn.list_drafts(folder, min(max(limit, 1), 200))
            ]

    @mcp.tool()
    async def delete_draft(
        account: str,
        uid: int | None = None,
        message_id: str | None = None,
    ) -> dict:
        """Permanently delete one draft from the account's IMAP drafts folder.

        Identify the draft by ``uid`` or by its ``message_id`` header (both are
        returned by ``create_draft`` and ``list_drafts``) — exactly one of the
        two. Only messages flagged as drafts in the drafts folder can be
        deleted; any other mail is refused. Deleted drafts are gone, not moved
        to the trash. Returns what was deleted (subject, recipient, date).
        """
        return await anyio.to_thread.run_sync(
            lambda: _delete_draft(account, uid, message_id)
        )

    def _delete_draft(account: str, uid: int | None, message_id: str | None) -> dict:
        acc = config.account(account)
        if acc is None:
            raise ValueError(f"Unknown account '{account}'")
        with ImapConnection(acc) as conn:
            folder = conn.find_drafts_folder()
            deleted = conn.delete_draft(folder, uid=uid, message_id=message_id)
        # The sync worker never notices deletions, so drop the stale index
        # rows (the drafts folder itself, or e.g. Gmail's All-Mail copy).
        if deleted["message_id"]:
            with db.connect() as conn:
                conn.execute(
                    "DELETE FROM messages WHERE account = ? AND message_id = ?",
                    (account, deleted["message_id"]),
                )
                conn.commit()
        logger.info(
            "Draft deleted: account=%s folder=%s uid=%s", account, folder, deleted["uid"]
        )
        return {"account": account, "folder": folder, "deleted": True, **deleted}

    @mcp.tool()
    async def move_email(message_ids: list[int], folder: str) -> dict:
        """Move indexed messages to another folder of the same account.

        ``message_ids`` are the index ids returned by ``search``,
        ``list_recent`` or ``get_email`` (field ``id``), at most 100 per call;
        they may span several accounts. ``folder`` is the target folder of
        each message's account: an exact name such as ``Archive`` or
        ``INBOX/Projects`` (case-insensitive if unambiguous), or a
        SPECIAL-USE flag such as ``\\Archive`` or ``\\Junk``. Moving into the
        drafts folder is refused. Nothing is deleted; every message keeps
        its index id, which now points to the new folder.

        Gmail accounts work with labels instead: ``\\Archive`` (or
        ``Archiv``/``Archive`` when no label of that name exists, or the
        All-Mail folder) archives, i.e. removes the Inbox label; ``INBOX``
        puts a message back into the Inbox; a label name such as ``Belege``
        adds that label and removes the Inbox label (like Gmail's "Move
        to"); ``\\Trash`` / ``\\Junk`` really move. Sent, Starred and
        Important are refused. Gmail results carry a ``gmail`` field with
        the action and the labels afterwards.

        Returns ``moved`` (id, account, from, to, subject) and ``failed``
        (id, error) — one failing message does not stop the others.
        """
        if not message_ids:
            raise ValueError("Pass at least one message id")
        ids = list(dict.fromkeys(int(i) for i in message_ids))
        if len(ids) > 100:
            raise ValueError("At most 100 messages per call")
        return await anyio.to_thread.run_sync(lambda: _move_emails(ids, folder))

    def _move_emails(ids: list[int], folder: str) -> dict:
        placeholders = ",".join("?" * len(ids))
        rows = {
            r["id"]: r
            for r in _rows(
                "SELECT m.id, m.account, m.folder, m.uid, m.message_id, m.subject, "
                "s.uidvalidity FROM messages m LEFT JOIN sync_state s "
                "ON s.account = m.account AND s.folder = m.folder "
                f"WHERE m.id IN ({placeholders})",
                tuple(ids),
            )
        }
        moved: list[dict] = []
        failed: list[dict] = [
            {"id": i, "error": "Unknown message id"} for i in ids if i not in rows
        ]
        by_account: dict[str, list[dict]] = {}
        for i in ids:
            if i in rows:
                by_account.setdefault(rows[i]["account"], []).append(rows[i])

        for account, items in by_account.items():
            acc = config.account(account)
            if acc is None:
                failed += [{"id": r["id"], "error": f"Unknown account '{account}'"} for r in items]
                continue
            try:
                conn_ctx = ImapConnection(acc)
                conn = conn_ctx.__enter__()
            except Exception as exc:  # noqa: BLE001
                failed += [{"id": r["id"], "error": f"IMAP login failed: {exc}"} for r in items]
                continue
            try:
                try:
                    flags_by_name = dict(conn.list_folders_with_flags())
                    if conn.is_gmail():
                        moved_g, failed_g = _move_gmail(
                            conn, account, items, folder, flags_by_name
                        )
                        moved += moved_g
                        failed += failed_g
                        continue
                    dest, dest_flags = conn.resolve_folder(folder)
                except ValueError as exc:
                    failed += [{"id": r["id"], "error": str(exc)} for r in items]
                    continue
                if "\\Drafts" in dest_flags:
                    failed += [
                        {"id": r["id"], "error": "Moving into the drafts folder is not allowed"}
                        for r in items
                    ]
                    continue
                for r in items:
                    src = r["folder"]
                    if src == dest:
                        failed.append({"id": r["id"], "error": f"Already in '{dest}'"})
                        continue
                    try:
                        res = conn.move_message(
                            src, r["uid"], dest,
                            message_id=r["message_id"], uidvalidity=r["uidvalidity"],
                        )
                    except Exception as exc:  # noqa: BLE001
                        failed.append({"id": r["id"], "error": str(exc)})
                        continue
                    _reindex_moved(r, dest, res["new_uid"])
                    logger.info(
                        "Moved: account=%s id=%s %s -> %s", account, r["id"], src, dest
                    )
                    moved.append({
                        "id": r["id"], "account": account, "from": src, "to": dest,
                        "subject": r["subject"],
                    })
            finally:
                conn_ctx.__exit__(None, None, None)
        return {"moved": moved, "failed": failed}

    _GMAIL_ARCHIVE_NAMES = {"archiv", "archive", "all mail", "alle nachrichten"}
    _GMAIL_REFUSED = {
        "\\Drafts": "Moving into the drafts folder is not allowed",
        "\\Sent": "'Sent' is a Gmail system label; not supported",
        "\\Flagged": "'Starred' is a Gmail system label; not supported",
        "\\Important": "'Important' is a Gmail system label; not supported",
    }

    def _gmail_target(conn: ImapConnection, folder: str, flags_by_name: dict) -> dict:
        """Translate a move target into Gmail terms.

        Returns ``{"kind", "dest", "add", "remove", "label"}``: kind
        ``archive`` (drop ``\\Inbox``), ``inbox`` (add ``\\Inbox``), ``label``
        (add the label, drop ``\\Inbox`` — Gmail's own "Move to") or ``move``
        (a real IMAP move, for Trash and Spam). ``dest`` is the folder the
        message is reached through afterwards.
        """
        all_mail = next(
            (n for n, f in flags_by_name.items() if "\\All" in f), None
        )
        archive = {"kind": "archive", "dest": all_mail, "add": (),
                   "remove": ("\\Inbox",), "label": None}
        spec = folder.strip()
        if spec.lower() == "\\archive" and all_mail:
            return archive
        try:
            name, flags = conn.resolve_folder(spec)
        except ValueError:
            if spec.lower() in _GMAIL_ARCHIVE_NAMES and all_mail:
                return archive
            raise
        for flag, msg in _GMAIL_REFUSED.items():
            if flag in flags:
                raise ValueError(msg)
        if "\\All" in flags:
            return archive
        if "\\Trash" in flags or "\\Junk" in flags:
            return {"kind": "move", "dest": name, "add": (), "remove": (), "label": None}
        if name.upper() == "INBOX":
            return {"kind": "inbox", "dest": name, "add": ("\\Inbox",), "remove": (),
                    "label": None}
        return {"kind": "label", "dest": name, "add": (name,), "remove": ("\\Inbox",),
                "label": name}

    def _move_gmail(
        conn: ImapConnection, account: str, items: list[dict], folder: str,
        flags_by_name: dict,
    ) -> tuple[list[dict], list[dict]]:
        """Gmail: archive / label / restore by changing labels.

        Messages indexed from All Mail keep their place and UID; only their
        labels change. Trash and Spam are real moves. A message indexed from
        anywhere else (the trash after an earlier move, or a label folder
        an account indexes explicitly) is moved with UID MOVE, which Gmail
        maps onto the same label changes.
        """
        target = _gmail_target(conn, folder, flags_by_name)
        all_mail = next((n for n, f in flags_by_name.items() if "\\All" in f), None)
        moved: list[dict] = []
        failed: list[dict] = []
        for r in items:
            src = r["folder"]
            src_is_all = "\\All" in flags_by_name.get(src, set())
            try:
                if src_is_all and target["kind"] != "move":
                    res = conn.gmail_relabel(
                        src, r["uid"], add=target["add"], remove=target["remove"],
                        message_id=r["message_id"], uidvalidity=r["uidvalidity"],
                    )
                    if not res["changed"]:
                        failed.append({"id": r["id"], "error": {
                            "archive": "Already archived (not in the Inbox)",
                            "inbox": "Already in the Inbox",
                            "label": f"Already labelled '{target['label']}' "
                                     "and not in the Inbox",
                        }[target["kind"]]})
                        continue
                    if res["uid"] != r["uid"]:
                        _reindex_moved(r, src, res["uid"])
                    _store_labels(r["id"], res["labels_after"])
                    entry = {
                        "id": r["id"], "account": account, "from": src,
                        "to": target["dest"], "subject": r["subject"],
                        "gmail": {
                            "action": target["kind"],
                            "added": [x for x in target["add"]
                                      if x not in res["labels_before"]],
                            "removed": [x for x in target["remove"]
                                        if x in res["labels_before"]],
                            "labels": res["labels_after"],
                        },
                    }
                else:
                    if src == target["dest"]:
                        failed.append({"id": r["id"], "error": f"Already in '{src}'"})
                        continue
                    # Leaving Trash/Spam: Gmail puts the message back into
                    # All Mail, which is where the sync indexes it from.
                    locate_in = all_mail if target["kind"] != "move" else None
                    res = conn.move_message(
                        src, r["uid"], target["dest"],
                        message_id=r["message_id"], uidvalidity=r["uidvalidity"],
                        locate_in=locate_in,
                    )
                    _reindex_moved(r, locate_in or target["dest"], res["new_uid"])
                    # Labels of a message in Trash/Spam are not tracked; the
                    # sync re-reads them once it is back in All Mail.
                    _store_labels(r["id"], None)
                    entry = {
                        "id": r["id"], "account": account, "from": src,
                        "to": target["dest"], "subject": r["subject"],
                        "gmail": {"action": target["kind"]},
                    }
            except Exception as exc:  # noqa: BLE001
                failed.append({"id": r["id"], "error": str(exc)})
                continue
            logger.info(
                "Gmail %s: account=%s id=%s %s -> %s",
                target["kind"], account, r["id"], src, target["dest"],
            )
            moved.append(entry)
        return moved, failed

    def _store_labels(row_id: int, labels: list[str] | None) -> None:
        with db.connect() as conn:
            conn.execute(
                "UPDATE messages SET labels = ? WHERE id = ?",
                (json.dumps(sorted(labels), ensure_ascii=False)
                 if labels is not None else None, row_id),
            )
            conn.commit()

    def _reindex_moved(row: dict, dest: str, new_uid: int | None) -> None:
        """Point the index row at the message's new place.

        The sync worker never notices moves, so the old row would turn into a
        ghost. Keep the row (same id, attachments, FTS) and update folder and
        UID. If the new UID is unknown, a negative placeholder keeps it out of
        the way; should the sync have indexed the copy already, the old row is
        dropped instead of duplicated.
        """
        with db.connect() as conn:
            if new_uid is not None:
                dup = conn.execute(
                    "SELECT id FROM messages WHERE account=? AND folder=? AND uid=?",
                    (row["account"], dest, new_uid),
                ).fetchone()
                if dup is not None:
                    conn.execute("DELETE FROM messages WHERE id = ?", (row["id"],))
                    conn.commit()
                    return
            conn.execute(
                "UPDATE messages SET folder = ?, uid = ? WHERE id = ?",
                (dest, new_uid if new_uid is not None else -row["id"], row["id"]),
            )
            conn.commit()

    @mcp.tool()
    def sync_status() -> dict:
        """Report last sync time and indexed message counts per account."""
        state = _rows(
            "SELECT account, folder, last_uid, last_sync FROM sync_state "
            "ORDER BY account, folder",
            (),
        )
        counts = _rows(
            "SELECT account, COUNT(*) AS messages FROM messages GROUP BY account",
            (),
        )
        return {"folders": state, "counts": counts}

    if paperless is not None:

        @mcp.tool()
        async def send_attachment_to_paperless(
            attachment_id: int,
            title: str | None = None,
            filename: str | None = None,
            created: str | None = None,
            correspondent_id: int | None = None,
            document_type_id: int | None = None,
            tag_ids: list[int] | None = None,
            dry_run: bool = False,
            allow_duplicate: bool = False,
        ) -> dict:
            """Archive an e-mail attachment in Paperless-ngx.

            The index holds only attachment *text*; this re-downloads the
            original file from the IMAP server (read-only) and uploads it
            directly to Paperless — the file never passes through the client.
            Find ``attachment_id`` via ``get_email`` or ``search_attachments``.

            Metadata is optional; Paperless' own matching fills in what is
            left out. ``correspondent_id``/``document_type_id``/``tag_ids`` are
            Paperless ids. ``created`` is an ISO date (YYYY-MM-DD).
            ``filename`` overrides the uploaded file name. With
            ``dry_run=True`` the file is fetched and checked but not uploaded.

            A byte-identical file already in Paperless is not uploaded again
            (status ``DUPLICATE`` with the existing document ids) unless
            ``allow_duplicate=True``.

            Waits briefly for Paperless to consume the file and returns the new
            document id, or the failure reason, or just the task id if
            consumption is still running.
            """
            # IMAP fetch, upload and task polling block for up to a minute:
            # keep them off the event loop so other tool calls stay responsive.
            return await anyio.to_thread.run_sync(
                lambda: _send_to_paperless(
                    attachment_id, title, filename, created, correspondent_id,
                    document_type_id, tag_ids, dry_run, allow_duplicate,
                )
            )

        def _send_to_paperless(
            attachment_id, title, filename, created, correspondent_id,
            document_type_id, tag_ids, dry_run, allow_duplicate,
        ) -> dict:
            att = fetch_attachment(config, db, attachment_id)
            info = {
                "attachment_id": attachment_id,
                "filename": filename or att.filename,
                "mime_type": att.mime_type,
                "size": len(att.data),
                "sha256": att.sha256,
                "source": f"{att.account}/{att.folder}/uid {att.uid}",
            }
            existing = paperless.find_by_checksum(att)
            if existing:
                info["existing_documents"] = existing
            if dry_run:
                return {**info, "status": "DRY_RUN", "uploaded": False}
            if existing and not allow_duplicate:
                return {
                    **info,
                    "status": "DUPLICATE",
                    "uploaded": False,
                    "note": "identical file already archived; pass allow_duplicate=True to upload anyway",
                }
            task_id = paperless.upload(
                att,
                filename=filename,
                title=title,
                created=created,
                correspondent_id=correspondent_id,
                document_type_id=document_type_id,
                tag_ids=tag_ids,
            )
            logger.info("Attachment %s sent to Paperless, task %s", attachment_id, task_id)
            task = paperless.wait_for_task(task_id)
            status = task_status(task)
            result = {**info, "uploaded": True, "task_id": task_id, "status": status}
            if status == "SUCCESS":
                result["document_id"] = task_document_id(task)
            elif status in ("FAILURE", "REVOKED"):
                result["error"] = task_error(task)
            else:
                result["note"] = "still processing in Paperless; check the task later"
            return result

    return mcp
