#!/usr/bin/env python3

"""Archive an IMAP account as original RFC 822 ``.eml`` files.

Downloads are checkpointed after every message. Re-running the script skips
completed messages, recovers files saved immediately before an interruption,
and safely downloads any incomplete message again.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import imaplib
import json
import logging
import os
import re
import signal
import ssl
import sys
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

LOGGER = logging.getLogger("imap-archive")


@dataclass(frozen=True)
class Config:
    host: str
    username: str
    password: str
    account_name: str
    port: int
    use_ssl: bool
    archive_dir: Path
    folders: list[str] | None
    mark_as_seen: bool
    timeout_seconds: int
    delay_seconds: float
    retry_attempts: int
    retry_delay_seconds: float
    verify_existing_checksums: bool

    @property
    def account_archive_dir(self) -> Path:
        return account_directory(
            self.archive_dir, self.host, self.username, self.account_name
        )


@dataclass(frozen=True)
class MailboxInfo:
    name: str
    delimiter: str | None
    flags: list[str]
    subscribed: bool


@dataclass(frozen=True)
class MessageRecord:
    mailbox: str
    uidvalidity: str
    uid: str
    filename: str
    sha256: str
    size_bytes: int
    archived_at: str


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_env_file(path: Path = Path(".env")) -> None:
    """Load a simple dotenv file without making a third-party package mandatory."""
    if not path.is_file():
        return

    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ValueError(f"Invalid .env line {line_number}: expected NAME=VALUE")

        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"Invalid variable name on .env line {line_number}")

        if len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        elif len(value) >= 2 and value[0] == value[-1] == '"':
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid quoted value on .env line {line_number}"
                ) from exc
        else:
            value = re.sub(r"\s+#.*$", "", value).rstrip()

        os.environ.setdefault(name, value)


def required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise ValueError(f"Required environment variable is missing: {name}")
    return value


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false, not {value!r}")


def env_int(name: str, default: int, minimum: int = 0) -> int:
    raw_value = os.getenv(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a whole number") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw_value = os.getenv(name, str(default))
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def load_config() -> Config:
    load_env_file()
    folders_value = os.getenv("IMAP_FOLDERS", "").strip()
    folders = (
        [item.strip() for item in folders_value.split(",") if item.strip()]
        if folders_value
        else None
    )
    use_ssl = env_bool("IMAP_USE_SSL", True)
    host = required_env("IMAP_HOST")
    username = required_env("IMAP_USERNAME")
    account_name = os.getenv("IMAP_ACCOUNT_NAME", username).strip()
    if not account_name:
        raise ValueError("IMAP_ACCOUNT_NAME must not be empty")
    return Config(
        host=host,
        username=username,
        password=required_env("IMAP_PASSWORD"),
        account_name=account_name,
        port=env_int("IMAP_PORT", 993 if use_ssl else 143, 1),
        use_ssl=use_ssl,
        archive_dir=Path(os.getenv("ARCHIVE_DIR", "./email-archive")).expanduser(),
        folders=folders,
        mark_as_seen=env_bool("IMAP_MARK_AS_SEEN", False),
        timeout_seconds=env_int("IMAP_TIMEOUT_SECONDS", 60, 1),
        delay_seconds=env_float("DOWNLOAD_DELAY_SECONDS", 0.0),
        retry_attempts=env_int("IMAP_RETRY_ATTEMPTS", 3, 1),
        retry_delay_seconds=env_float("IMAP_RETRY_DELAY_SECONDS", 5.0),
        verify_existing_checksums=env_bool("VERIFY_EXISTING_CHECKSUMS", False),
    )


def safe_path_component(value: str) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]", "_", value.strip())
    value = re.sub(r'[<>:"/\\|?*]', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    if not value:
        return "_unnamed"
    return value[:180]


def account_directory(
    archive_root: Path, host: str, username: str, account_name: str
) -> Path:
    """Return a readable, collision-resistant directory for one account."""
    identity = f"{host.casefold()}\0{username}".encode()
    identity_hash = hashlib.sha256(identity).hexdigest()[:10]
    return archive_root / f"{safe_path_component(account_name)}--{identity_hash}"


def split_mailbox_path(mailbox_name: str, delimiter: str | None) -> list[str]:
    parts = mailbox_name.split(delimiter) if delimiter else [mailbox_name]
    return [safe_path_component(part) for part in parts] or ["_unnamed"]


def mailbox_directory(mailboxes_root: Path, mailbox: MailboxInfo) -> Path:
    parts = split_mailbox_path(mailbox.name, mailbox.delimiter)
    name_hash = hashlib.sha256(mailbox.name.encode("utf-8")).hexdigest()[:10]
    parts[-1] = f"{parts[-1]}--{name_hash}"
    return mailboxes_root.joinpath(*parts)


def decode_modified_utf7(value: bytes) -> str:
    """Decode the modified UTF-7 used for IMAP mailbox names."""
    result: list[str] = []
    index = 0
    while index < len(value):
        if value[index : index + 1] != b"&":
            end = value.find(b"&", index)
            if end == -1:
                end = len(value)
            result.append(value[index:end].decode("ascii"))
            index = end
            continue
        end = value.find(b"-", index)
        if end == -1:
            raise ValueError("Malformed modified UTF-7 mailbox name")
        encoded = value[index + 1 : end]
        if not encoded:
            result.append("&")
        else:
            padding = b"=" * (-len(encoded) % 4)
            try:
                decoded = base64.b64decode(encoded.replace(b",", b"/") + padding)
                result.append(decoded.decode("utf-16-be"))
            except (binascii.Error, UnicodeDecodeError) as exc:
                raise ValueError("Malformed modified UTF-7 mailbox name") from exc
        index = end + 1
    return "".join(result)


def encode_modified_utf7(value: str) -> bytes:
    """Encode a mailbox name for an IMAP command."""
    result = bytearray()
    unicode_buffer: list[str] = []

    def flush_buffer() -> None:
        if not unicode_buffer:
            return
        raw = "".join(unicode_buffer).encode("utf-16-be")
        encoded = base64.b64encode(raw).rstrip(b"=").replace(b"/", b",")
        result.extend(b"&" + encoded + b"-")
        unicode_buffer.clear()

    for character in value:
        codepoint = ord(character)
        if 0x20 <= codepoint <= 0x7E:
            flush_buffer()
            result.extend(b"&-" if character == "&" else character.encode("ascii"))
        else:
            unicode_buffer.append(character)
    flush_buffer()
    return bytes(result)


def quote_mailbox_name(value: str) -> str:
    encoded = encode_modified_utf7(value)
    quoted = b'"' + encoded.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'
    return quoted.decode("ascii")


def _unquote_imap_bytes(value: bytes) -> bytes:
    if len(value) >= 2 and value[:1] == value[-1:] == b'"':
        value = value[1:-1]
        value = re.sub(rb"\\(.)", rb"\1", value)
    return value


def parse_imap_list_response(line: bytes, subscribed: bool) -> MailboxInfo | None:
    match = re.match(
        rb"^\((?P<flags>[^)]*)\)\s+"
        rb'(?P<delimiter>NIL|"(?:[^"\\]|\\.)*")\s+'
        rb"(?P<name>.+)$",
        line.strip(),
    )
    if not match:
        LOGGER.warning("Could not parse mailbox response: %r", line)
        return None

    flags_raw = match.group("flags").strip()
    flags = [item.decode("ascii", "replace") for item in flags_raw.split()]
    delimiter_raw = match.group("delimiter")
    delimiter = (
        None
        if delimiter_raw.upper() == b"NIL"
        else _unquote_imap_bytes(delimiter_raw).decode("ascii", "replace")
    )
    try:
        name = decode_modified_utf7(_unquote_imap_bytes(match.group("name").strip()))
    except (UnicodeDecodeError, ValueError) as exc:
        LOGGER.warning("Could not decode mailbox response %r: %s", line, exc)
        return None
    return MailboxInfo(
        name=name, delimiter=delimiter, flags=flags, subscribed=subscribed
    )


def get_mailbox_responses(client: imaplib.IMAP4, command: str) -> list[bytes]:
    if command == "LIST":
        status, response = client.list()
    elif command == "LSUB":
        status, response = client.lsub()
    else:
        raise ValueError(f"Unsupported IMAP command: {command}")
    if status != "OK":
        raise RuntimeError(f"IMAP {command} command failed")
    return [item for item in response or [] if isinstance(item, bytes) and item]


def list_mailboxes(client: imaplib.IMAP4) -> list[MailboxInfo]:
    subscribed_names: set[str] = set()
    try:
        for line in get_mailbox_responses(client, "LSUB"):
            mailbox = parse_imap_list_response(line, subscribed=True)
            if mailbox:
                subscribed_names.add(mailbox.name)
    except (imaplib.IMAP4.error, RuntimeError) as exc:
        LOGGER.warning("Could not retrieve subscriptions: %s", exc)

    mailboxes: list[MailboxInfo] = []
    for line in get_mailbox_responses(client, "LIST"):
        mailbox = parse_imap_list_response(line, subscribed=False)
        if mailbox:
            mailboxes.append(
                MailboxInfo(
                    name=mailbox.name,
                    delimiter=mailbox.delimiter,
                    flags=mailbox.flags,
                    subscribed=mailbox.name in subscribed_names,
                )
            )
    return mailboxes


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".part")
    with temporary_path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary_path, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_journal(path: Path) -> dict[str, MessageRecord]:
    records: dict[str, MessageRecord] = {}
    if not path.exists():
        return records
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            try:
                data = json.loads(line)
                record = MessageRecord(**data)
            except (json.JSONDecodeError, TypeError) as exc:
                LOGGER.warning(
                    "Ignoring incomplete journal line %s in %s: %s",
                    line_number,
                    path,
                    exc,
                )
                continue
            records[record.uid] = record
    return records


def close_incomplete_journal_line(path: Path) -> None:
    """Keep a crash-truncated record from swallowing the next appended record."""
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("rb+") as handle:
        handle.seek(-1, os.SEEK_END)
        if handle.read(1) == b"\n":
            return
        handle.seek(0, os.SEEK_END)
        handle.write(b"\n")
        handle.flush()
        os.fsync(handle.fileno())


def append_journal(handle: BinaryIO, record: MessageRecord) -> None:
    line = (
        json.dumps(asdict(record), ensure_ascii=False, sort_keys=True).encode("utf-8")
        + b"\n"
    )
    handle.write(line)
    handle.flush()
    os.fsync(handle.fileno())


def append_failure(
    handle: BinaryIO, mailbox: str, uidvalidity: str, uid: str, error: BaseException
) -> None:
    line = (
        json.dumps(
            {
                "failed_at": utc_now(),
                "mailbox": mailbox,
                "uidvalidity": uidvalidity,
                "uid": uid,
                "error": str(error),
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )
    handle.write(line)
    handle.flush()
    os.fsync(handle.fileno())


def response_value(client: imaplib.IMAP4, name: str) -> str | None:
    status, values = client.response(name)
    if status != name or not values:
        return None
    for value in values:
        if isinstance(value, bytes) and value:
            return value.decode("ascii", "replace")
    return None


def search_uids(
    client: imaplib.IMAP4,
    first_sequence: int,
    last_sequence: int,
    chunk_size: int = 500,
) -> list[str]:
    """List UIDs as small FETCH responses so huge mailboxes remain supported."""
    uids: list[str] = []
    for batch_start in range(first_sequence, last_sequence + 1, chunk_size):
        batch_end = min(batch_start + chunk_size - 1, last_sequence)
        status, response = client.fetch(f"{batch_start}:{batch_end}", "(UID)")
        if status != "OK":
            raise RuntimeError(
                f"IMAP FETCH failed while listing messages {batch_start}:{batch_end}"
            )
        for item in response or []:
            metadata = item[0] if isinstance(item, tuple) else item
            if not isinstance(metadata, bytes):
                continue
            match = re.search(rb"\bUID\s+(\d+)\b", metadata, re.IGNORECASE)
            if match:
                uids.append(match.group(1).decode("ascii"))
    if any(not uid.isdigit() for uid in uids):
        raise RuntimeError("Server returned an invalid message UID")
    return uids


def enumerate_uids(
    client: imaplib.IMAP4,
    config: Config,
    mailbox: MailboxInfo,
    message_count: int,
    sequences_per_connection: int = 25_000,
) -> list[str]:
    if message_count <= sequences_per_connection:
        return search_uids(client, 1, message_count)

    uids: list[str] = []
    for first_sequence in range(1, message_count + 1, sequences_per_connection):
        last_sequence = min(
            first_sequence + sequences_per_connection - 1, message_count
        )
        enumeration_client = connect(config)
        try:
            status, _ = enumeration_client.select(
                quote_mailbox_name(mailbox.name), readonly=True
            )
            if status != "OK":
                raise RuntimeError(f"Could not select mailbox {mailbox.name!r}")
            uids.extend(search_uids(enumeration_client, first_sequence, last_sequence))
        finally:
            try:
                enumeration_client.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
    return uids


def reconnect_selected_mailbox(
    client: imaplib.IMAP4,
    config: Config,
    mailbox: MailboxInfo,
    expected_uidvalidity: str,
) -> imaplib.IMAP4:
    try:
        client.logout()
    except (imaplib.IMAP4.error, OSError):
        pass

    refreshed_client = connect(config)
    try:
        status, _ = refreshed_client.select(
            quote_mailbox_name(mailbox.name), readonly=not config.mark_as_seen
        )
        if status != "OK":
            raise RuntimeError(f"Could not select mailbox {mailbox.name!r}")
        refreshed_uidvalidity = response_value(refreshed_client, "UIDVALIDITY")
        if refreshed_uidvalidity != expected_uidvalidity:
            raise RuntimeError(
                f"Mailbox {mailbox.name!r} changed while it was being scanned"
            )
        return refreshed_client
    except BaseException:
        try:
            refreshed_client.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
        raise


def fetch_message(client: imaplib.IMAP4, uid: str, mark_as_seen: bool) -> bytes:
    body_item = "BODY[]" if mark_as_seen else "BODY.PEEK[]"
    status, response = client.uid("FETCH", uid, f"(UID RFC822.SIZE {body_item})")
    if status != "OK":
        raise RuntimeError(f"IMAP FETCH failed for UID {uid}")
    for item in response or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            metadata = item[0] if isinstance(item[0], bytes) else b""
            uid_match = re.search(rb"\bUID\s+(\d+)\b", metadata, re.IGNORECASE)
            if uid_match and uid_match.group(1).decode("ascii") != uid:
                continue
            return item[1]
    raise RuntimeError(f"Server returned no message body for UID {uid}")


def existing_file_is_complete(
    path: Path, record: MessageRecord, verify_checksum: bool
) -> bool:
    try:
        if path.stat().st_size != record.size_bytes:
            return False
    except FileNotFoundError:
        return False
    return not verify_checksum or sha256_file(path) == record.sha256


def save_message(path: Path, contents: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".part")
    digest = hashlib.sha256(contents).hexdigest()
    with temporary_path.open("wb") as handle:
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary_path, path)
    return digest


def archive_mailbox(
    client: imaplib.IMAP4, config: Config, mailbox: MailboxInfo
) -> tuple[int, int, int]:
    if any(flag.lower() == r"\noselect" for flag in mailbox.flags):
        LOGGER.info("Skipping non-selectable mailbox %s", mailbox.name)
        return 0, 0, 0

    status, select_response = client.select(
        quote_mailbox_name(mailbox.name), readonly=not config.mark_as_seen
    )
    if status != "OK":
        raise RuntimeError(f"Could not select mailbox {mailbox.name!r}")

    uidvalidity = response_value(client, "UIDVALIDITY")
    if not uidvalidity or not uidvalidity.isdigit():
        raise RuntimeError(
            f"Mailbox {mailbox.name!r} did not provide a valid UIDVALIDITY"
        )
    uidnext = response_value(client, "UIDNEXT")

    message_count = 0
    for item in select_response or []:
        if isinstance(item, bytes) and item.isdigit():
            message_count = int(item)
            break

    account_root = config.account_archive_dir
    mailbox_root = mailbox_directory(account_root / "mailboxes", mailbox)
    version_root = mailbox_root / f"uidvalidity-{uidvalidity}"
    messages_root = version_root / "messages"
    journal_path = version_root / "messages.jsonl"
    failures_path = version_root / "failures.jsonl"
    close_incomplete_journal_line(journal_path)
    records = load_journal(journal_path)
    uids = enumerate_uids(client, config, mailbox, message_count)

    atomic_write_json(
        mailbox_root / "mailbox.json",
        {
            **asdict(mailbox),
            "local_directory": str(mailbox_root.relative_to(account_root)),
            "current_uidvalidity": uidvalidity,
            "uidnext": uidnext,
            "message_count": len(uids),
            "updated_at": utc_now(),
        },
    )

    download_client = client
    refreshed_connection = message_count > 25_000
    if refreshed_connection:
        download_client = reconnect_selected_mailbox(
            client, config, mailbox, uidvalidity
        )

    downloaded = 0
    skipped = 0
    failed = 0
    consecutive_content_failures = 0
    version_root.mkdir(parents=True, exist_ok=True)
    try:
        with journal_path.open("ab") as journal, failures_path.open("ab") as failures:
            for position, uid in enumerate(uids, start=1):
                message_path = messages_root / f"{uid}.eml"
                record = records.get(uid)
                if record and existing_file_is_complete(
                    message_path, record, config.verify_existing_checksums
                ):
                    skipped += 1
                    continue

                if message_path.is_file() and record is None:
                    recovered_record = MessageRecord(
                        mailbox=mailbox.name,
                        uidvalidity=uidvalidity,
                        uid=uid,
                        filename=str(message_path.relative_to(account_root)),
                        sha256=sha256_file(message_path),
                        size_bytes=message_path.stat().st_size,
                        archived_at=utc_now(),
                    )
                    append_journal(journal, recovered_record)
                    records[uid] = recovered_record
                    skipped += 1
                    LOGGER.info(
                        "Recovered saved UID %s without downloading it again", uid
                    )
                    continue

                try:
                    contents = fetch_message(download_client, uid, config.mark_as_seen)
                except (imaplib.IMAP4.abort, OSError, TimeoutError):
                    LOGGER.warning(
                        "%s: connection failed for UID %s; confirming on a fresh connection",
                        mailbox.name,
                        uid,
                    )
                    download_client = reconnect_selected_mailbox(
                        download_client, config, mailbox, uidvalidity
                    )
                    refreshed_connection = True
                    try:
                        contents = fetch_message(
                            download_client, uid, config.mark_as_seen
                        )
                    except (imaplib.IMAP4.abort, OSError, TimeoutError) as second_error:
                        append_failure(
                            failures, mailbox.name, uidvalidity, uid, second_error
                        )
                        failed += 1
                        consecutive_content_failures += 1
                        LOGGER.error(
                            "%s: could not archive UID %s after two independent attempts: %s",
                            mailbox.name,
                            uid,
                            second_error,
                        )
                        if consecutive_content_failures >= 3:
                            raise RuntimeError(
                                "The server refused message contents for three "
                                "consecutive messages; stopping to avoid falsely "
                                "classifying the mailbox as unreadable"
                            ) from second_error
                        download_client = reconnect_selected_mailbox(
                            download_client, config, mailbox, uidvalidity
                        )
                        refreshed_connection = True
                        continue
                consecutive_content_failures = 0
                checksum = save_message(message_path, contents)
                new_record = MessageRecord(
                    mailbox=mailbox.name,
                    uidvalidity=uidvalidity,
                    uid=uid,
                    filename=str(message_path.relative_to(account_root)),
                    sha256=checksum,
                    size_bytes=len(contents),
                    archived_at=utc_now(),
                )
                append_journal(journal, new_record)
                records[uid] = new_record
                downloaded += 1
                LOGGER.info(
                    "%s: saved UID %s (%s/%s)",
                    mailbox.name,
                    uid,
                    position,
                    len(uids),
                )
                if config.delay_seconds:
                    time.sleep(config.delay_seconds)
    finally:
        if refreshed_connection:
            try:
                download_client.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
    return downloaded, skipped, failed


def connect(config: Config) -> imaplib.IMAP4:
    if config.use_ssl:
        client: imaplib.IMAP4 = imaplib.IMAP4_SSL(
            config.host,
            config.port,
            ssl_context=ssl.create_default_context(),
            timeout=config.timeout_seconds,
        )
    else:
        client = imaplib.IMAP4(config.host, config.port, timeout=config.timeout_seconds)
    status, _ = client.login(config.username, config.password)
    if status != "OK":
        raise RuntimeError("IMAP login failed")
    return client


def selected_mailboxes(
    config: Config, mailboxes: Iterable[MailboxInfo]
) -> list[MailboxInfo]:
    available = list(mailboxes)
    if config.folders is None:
        return available
    by_name = {mailbox.name: mailbox for mailbox in available}
    missing = [name for name in config.folders if name not in by_name]
    if missing:
        raise ValueError(
            "Requested mailbox folders were not found: " + ", ".join(missing)
        )
    return [by_name[name] for name in config.folders]


def archive_once(config: Config) -> tuple[int, int, int]:
    account_root = config.account_archive_dir
    account_root.mkdir(parents=True, exist_ok=True)
    LOGGER.info("Backing up account %s to %s", config.account_name, account_root)
    discovery_client = connect(config)
    try:
        mailboxes = selected_mailboxes(config, list_mailboxes(discovery_client))
        atomic_write_json(
            account_root / "archive.json",
            {
                "format_version": 2,
                "account_name": config.account_name,
                "host": config.host,
                "username": config.username,
                "mailboxes": [asdict(mailbox) for mailbox in mailboxes],
                "updated_at": utc_now(),
            },
        )
    finally:
        try:
            discovery_client.logout()
        except (imaplib.IMAP4.error, OSError):
            pass

    downloaded = 0
    skipped = 0
    failed = 0
    for mailbox in mailboxes:
        mailbox_client = connect(config)
        try:
            new_count, skipped_count, failed_count = archive_mailbox(
                mailbox_client, config, mailbox
            )
            downloaded += new_count
            skipped += skipped_count
            failed += failed_count
        finally:
            try:
                mailbox_client.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
    return downloaded, skipped, failed


def run_with_retries(config: Config) -> tuple[int, int, int]:
    for attempt in range(1, config.retry_attempts + 1):
        try:
            return archive_once(config)
        except (imaplib.IMAP4.abort, OSError, TimeoutError) as exc:
            if attempt == config.retry_attempts:
                raise
            LOGGER.warning(
                "Connection interrupted (%s). Retrying in %.1f seconds (%s/%s)",
                exc,
                config.retry_delay_seconds,
                attempt,
                config.retry_attempts,
            )
            time.sleep(config.retry_delay_seconds)
    raise AssertionError("unreachable")


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _interrupt_handler(signum: int, frame: Any) -> None:
    del signum, frame
    raise KeyboardInterrupt


def main() -> int:
    configure_logging()
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _interrupt_handler)
    try:
        config = load_config()
        downloaded, skipped, failed = run_with_retries(config)
    except KeyboardInterrupt:
        LOGGER.warning(
            "Backup interrupted. Run the same command to continue where it stopped."
        )
        return 130
    except (ValueError, RuntimeError, imaplib.IMAP4.error, OSError) as exc:
        LOGGER.error("Backup failed: %s", exc)
        return 1
    if failed:
        LOGGER.error(
            "Backup finished with missing messages: %s downloaded, %s already complete, "
            "%s unavailable from the server",
            downloaded,
            skipped,
            failed,
        )
        return 2
    LOGGER.info(
        "Backup complete: %s downloaded, %s already complete", downloaded, skipped
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
