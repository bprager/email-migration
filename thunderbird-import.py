#!/usr/bin/env python3

"""Convert a preserved Thunderbird mbox account into resumable .eml archives."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import mailbox
import os
import re
import signal
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Iterator

LOGGER = logging.getLogger("thunderbird-import")


@dataclass(frozen=True)
class ImportRecord:
    folder: str
    ordinal: int
    filename: str
    sha256: str
    size_bytes: int
    imported_at: str


@dataclass(frozen=True)
class ThunderbirdMailbox:
    folder: str
    source_path: Path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_path_component(value: str) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]", "_", value.strip())
    value = re.sub(r'[<>:"/\\|?*]', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    return (value or "_unnamed")[:180]


def thunderbird_folder_name(relative_path: Path) -> str:
    parts = [
        part[:-4] if part.endswith(".sbd") else part
        for part in relative_path.parts
    ]
    return ".".join(parts)


def mailbox_output_directory(root: Path, folder: str) -> Path:
    parts = [safe_path_component(part) for part in folder.split(".")]
    name_hash = hashlib.sha256(folder.encode("utf-8")).hexdigest()[:10]
    parts[-1] = f"{parts[-1]}--{name_hash}"
    return root.joinpath(*parts)


def discover_mailboxes(source_root: Path) -> list[ThunderbirdMailbox]:
    mailboxes: list[ThunderbirdMailbox] = []
    for index_path in source_root.rglob("*.msf"):
        source_path = index_path.with_suffix("")
        if not source_path.is_file() or source_path.stat().st_size == 0:
            continue
        relative_path = source_path.relative_to(source_root)
        mailboxes.append(
            ThunderbirdMailbox(
                folder=thunderbird_folder_name(relative_path),
                source_path=source_path,
            )
        )
    return sorted(mailboxes, key=lambda item: item.folder.casefold())


def close_incomplete_journal_line(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        return
    with path.open("rb+") as handle:
        handle.seek(-1, os.SEEK_END)
        if handle.read(1) != b"\n":
            handle.seek(0, os.SEEK_END)
            handle.write(b"\n")


def load_journal(path: Path) -> dict[int, ImportRecord]:
    records: dict[int, ImportRecord] = {}
    if not path.is_file():
        return records
    with path.open("rb") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            try:
                value = json.loads(raw_line)
                record = ImportRecord(**value)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                LOGGER.warning(
                    "Ignoring invalid journal line %s in %s: %s",
                    line_number,
                    path,
                    exc,
                )
                continue
            records[record.ordinal] = record
    return records


def append_journal(handle: BinaryIO, record: ImportRecord) -> None:
    handle.write(
        (json.dumps(asdict(record), ensure_ascii=False, sort_keys=True) + "\n").encode(
            "utf-8"
        )
    )


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".part")
    with temporary_path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary_path, path)


def message_path(messages_root: Path, ordinal: int) -> Path:
    shard = f"{(ordinal - 1) // 1000:06d}"
    return messages_root / shard / f"{ordinal:09d}.eml"


def save_message(path: Path, contents: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".part")
    with temporary_path.open("wb") as handle:
        handle.write(contents)
        handle.flush()
    os.replace(temporary_path, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iter_mbox(path: Path) -> Iterator[tuple[int, bytes]]:
    source = mailbox.mbox(path, factory=None, create=False)
    try:
        for ordinal, key in enumerate(source.iterkeys(), start=1):
            yield ordinal, source.get_bytes(key, from_=False)
    finally:
        source.close()


def import_mailbox(
    mailbox_info: ThunderbirdMailbox,
    source_root: Path,
    output_root: Path,
    checkpoint_every: int,
    progress_every: int,
) -> tuple[int, int]:
    mailbox_root = mailbox_output_directory(
        output_root / "mailboxes", mailbox_info.folder
    )
    messages_root = mailbox_root / "messages"
    journal_path = mailbox_root / "messages.jsonl"
    close_incomplete_journal_line(journal_path)
    records = load_journal(journal_path)

    imported = 0
    skipped = 0
    total = 0
    mailbox_root.mkdir(parents=True, exist_ok=True)
    with journal_path.open("ab") as journal:
        for ordinal, contents in iter_mbox(mailbox_info.source_path):
            total = ordinal
            digest = hashlib.sha256(contents).hexdigest()
            destination = message_path(messages_root, ordinal)
            record = records.get(ordinal)
            if (
                record
                and record.sha256 == digest
                and record.size_bytes == len(contents)
                and destination.is_file()
                and destination.stat().st_size == len(contents)
            ):
                skipped += 1
                continue

            if destination.is_file() and destination.read_bytes() == contents:
                skipped += 1
            else:
                save_message(destination, contents)
                imported += 1

            new_record = ImportRecord(
                folder=mailbox_info.folder,
                ordinal=ordinal,
                filename=str(destination.relative_to(output_root)),
                sha256=digest,
                size_bytes=len(contents),
                imported_at=utc_now(),
            )
            append_journal(journal, new_record)
            records[ordinal] = new_record
            if ordinal % checkpoint_every == 0:
                journal.flush()
                os.fsync(journal.fileno())
            if ordinal % progress_every == 0:
                LOGGER.info(
                    "%s: processed %s messages (%s new, %s already complete)",
                    mailbox_info.folder,
                    ordinal,
                    imported,
                    skipped,
                )
        journal.flush()
        os.fsync(journal.fileno())

    atomic_write_json(
        mailbox_root / "mailbox.json",
        {
            "folder": mailbox_info.folder,
            "source_path": str(mailbox_info.source_path.relative_to(source_root)),
            "source_size_bytes": mailbox_info.source_path.stat().st_size,
            "message_count": total,
            "updated_at": utc_now(),
        },
    )
    LOGGER.info(
        "%s complete: %s messages (%s new, %s already complete)",
        mailbox_info.folder,
        total,
        imported,
        skipped,
    )
    return imported, skipped


def run_import(
    source_root: Path,
    output_root: Path,
    account_name: str,
    checkpoint_every: int = 100,
    progress_every: int = 1000,
) -> tuple[int, int]:
    if not source_root.is_dir():
        raise ValueError(f"Thunderbird source directory does not exist: {source_root}")
    mailboxes = discover_mailboxes(source_root)
    if not mailboxes:
        raise ValueError(f"No non-empty Thunderbird mailboxes found in {source_root}")

    output_root.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        output_root / "import.json",
        {
            "format_version": 1,
            "account_name": account_name,
            "source_root": str(source_root),
            "mailboxes": [
                {
                    "folder": item.folder,
                    "source_path": str(item.source_path.relative_to(source_root)),
                    "source_size_bytes": item.source_path.stat().st_size,
                }
                for item in mailboxes
            ],
            "updated_at": utc_now(),
        },
    )

    imported = 0
    skipped = 0
    for mailbox_info in mailboxes:
        new_count, skipped_count = import_mailbox(
            mailbox_info,
            source_root,
            output_root,
            checkpoint_every,
            progress_every,
        )
        imported += new_count
        skipped += skipped_count
    return imported, skipped


def verify_import(output_root: Path, progress_every: int = 10_000) -> tuple[int, int]:
    manifest_path = output_root / "import.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        mailboxes = manifest["mailboxes"]
    except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError(f"Invalid or missing import manifest: {manifest_path}") from exc

    verified = 0
    verified_bytes = 0
    for mailbox_value in mailboxes:
        try:
            folder = mailbox_value["folder"]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Invalid mailbox entry in {manifest_path}") from exc
        mailbox_root = mailbox_output_directory(output_root / "mailboxes", folder)
        journal_path = mailbox_root / "messages.jsonl"
        metadata_path = mailbox_root / "mailbox.json"
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            expected_count = int(metadata["message_count"])
        except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ValueError(f"Invalid mailbox metadata: {metadata_path}") from exc
        records = load_journal(journal_path)
        expected_ordinals = set(range(1, expected_count + 1))
        if set(records) != expected_ordinals:
            missing = len(expected_ordinals - set(records))
            unexpected = len(set(records) - expected_ordinals)
            raise ValueError(
                f"Journal mismatch for {folder}: {missing} missing and "
                f"{unexpected} unexpected records"
            )

        message_files = list((mailbox_root / "messages").rglob("*.eml"))
        if len(message_files) != expected_count:
            raise ValueError(
                f"File count mismatch for {folder}: expected {expected_count}, "
                f"found {len(message_files)}"
            )
        partial_files = list((mailbox_root / "messages").rglob("*.part"))
        if partial_files:
            raise ValueError(f"Partial message files remain for {folder}")

        for ordinal in range(1, expected_count + 1):
            record = records[ordinal]
            path = output_root / record.filename
            try:
                size = path.stat().st_size
            except FileNotFoundError as exc:
                raise ValueError(f"Missing message file: {path}") from exc
            if size != record.size_bytes:
                raise ValueError(f"Size mismatch for message file: {path}")
            if sha256_file(path) != record.sha256:
                raise ValueError(f"Checksum mismatch for message file: {path}")
            verified += 1
            verified_bytes += size
            if verified % progress_every == 0:
                LOGGER.info("Verified %s messages", verified)
        LOGGER.info("%s verified: %s messages", folder, expected_count)
    atomic_write_json(
        output_root / "verification.json",
        {
            "format_version": 1,
            "algorithm": "sha256",
            "message_count": verified,
            "total_bytes": verified_bytes,
            "status": "complete",
            "verified_at": utc_now(),
        },
    )
    return verified, verified_bytes


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--account")
    parser.add_argument("--checkpoint-every", type=int, default=100)
    parser.add_argument("--progress-every", type=int, default=1000)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    if args.checkpoint_every < 1 or args.progress_every < 1:
        parser.error("checkpoint and progress intervals must be at least 1")
    if not args.verify_only and (args.source is None or not args.account):
        parser.error("--source and --account are required unless --verify-only is used")
    return args


def _interrupt_handler(signum: int, frame: Any) -> None:
    del signum, frame
    raise KeyboardInterrupt


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _interrupt_handler)
    args = parse_args()
    try:
        if args.verify_only:
            verified, verified_bytes = verify_import(
                args.output.expanduser(), args.progress_every
            )
            LOGGER.info(
                "Verification complete: %s messages, %s bytes",
                verified,
                verified_bytes,
            )
            return 0
        assert args.source is not None and args.account is not None
        imported, skipped = run_import(
            args.source.expanduser(),
            args.output.expanduser(),
            args.account,
            args.checkpoint_every,
            args.progress_every,
        )
    except KeyboardInterrupt:
        LOGGER.warning("Import interrupted. Run the same command to continue.")
        return 130
    except (OSError, ValueError, mailbox.Error) as exc:
        LOGGER.error("Import failed: %s", exc)
        return 1
    LOGGER.info(
        "Import complete: %s new messages, %s already complete", imported, skipped
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
