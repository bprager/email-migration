import imaplib
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).with_name("email-backup.py")
SPEC = importlib.util.spec_from_file_location("email_backup", SCRIPT_PATH)
assert SPEC and SPEC.loader
email_backup = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = email_backup
SPEC.loader.exec_module(email_backup)


class FakeImap:
    def __init__(self, messages, interrupt_on_uid=None):
        self.messages = messages
        self.interrupt_on_uid = interrupt_on_uid
        self.fetches = []
        self.selected = None
        self.logged_out = False

    def select(self, mailbox, readonly=False):
        self.selected = (mailbox, readonly)
        return "OK", [str(len(self.messages)).encode("ascii")]

    def response(self, name):
        values = {"UIDVALIDITY": b"42", "UIDNEXT": b"4"}
        return name, [values[name]]

    def logout(self):
        self.logged_out = True
        return "BYE", [b"Logged out"]

    def fetch(self, sequence, query):
        del query
        first, last = map(int, sequence.split(":"))
        ordered = sorted(self.messages, key=int)
        selected = ordered[first - 1 : last]
        return "OK", [
            f"{position} (UID {uid})".encode("ascii")
            for position, uid in enumerate(selected, start=first)
        ]

    def uid(self, command, *args):
        if command == "SEARCH":
            first_uid, last_uid = map(int, args[-1].split(":"))
            matching = [
                uid for uid in self.messages if first_uid <= int(uid) <= last_uid
            ]
            return "OK", [b" ".join(uid.encode("ascii") for uid in matching)]
        if command == "FETCH":
            uid = args[0]
            self.fetches.append(uid)
            if uid == self.interrupt_on_uid:
                raise imaplib.IMAP4.abort("simulated disconnect")
            body = self.messages[uid]
            metadata = (
                f"1 (UID {uid} RFC822.SIZE {len(body)} BODY[] {{{len(body)}}}".encode()
            )
            return "OK", [(metadata, body), b")"]
        raise AssertionError(f"Unexpected command: {command}")


def make_config(
    archive_dir, username="person@example.test", account_name="person@example.test"
):
    return email_backup.Config(
        host="imap.example.test",
        username=username,
        password="secret",
        account_name=account_name,
        port=993,
        use_ssl=True,
        archive_dir=archive_dir,
        folders=None,
        mark_as_seen=False,
        timeout_seconds=10,
        delay_seconds=0,
        retry_attempts=3,
        retry_delay_seconds=0,
        verify_existing_checksums=False,
    )


class EmailBackupTests(unittest.TestCase):
    def test_uid_search_is_split_into_bounded_ranges(self):
        client = FakeImap({"1": b"one", "50000": b"two", "50001": b"three"})
        uids = email_backup.search_uids(client, 1, 3, chunk_size=2)
        self.assertEqual(uids, ["1", "50000", "50001"])

    def test_large_mailbox_enumeration_rotates_connections(self):
        messages = {str(uid): str(uid).encode() for uid in range(1, 7)}
        main_client = FakeImap(messages)
        rotated_clients = [FakeImap(messages) for _ in range(3)]
        mailbox = email_backup.MailboxInfo("INBOX", "/", [], True)
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = make_config(Path(temporary_directory))
            with mock.patch.object(
                email_backup, "connect", side_effect=rotated_clients
            ) as connect_mock:
                uids = email_backup.enumerate_uids(
                    main_client,
                    config,
                    mailbox,
                    message_count=6,
                    sequences_per_connection=2,
                )

        self.assertEqual(uids, list(messages))
        self.assertEqual(connect_mock.call_count, 3)
        self.assertTrue(all(client.logged_out for client in rotated_clients))

    def test_modified_utf7_round_trip(self):
        for name in ["INBOX", "Projects & Plans", "Reise/Österreich", "日本語"]:
            encoded = email_backup.encode_modified_utf7(name)
            self.assertEqual(email_backup.decode_modified_utf7(encoded), name)

    def test_list_response_parses_quoted_mailbox(self):
        mailbox = email_backup.parse_imap_list_response(
            rb'(\HasNoChildren \Sent) "/" "Sent Items"', subscribed=True
        )
        self.assertEqual(
            mailbox,
            email_backup.MailboxInfo(
                name="Sent Items",
                delimiter="/",
                flags=[r"\HasNoChildren", r"\Sent"],
                subscribed=True,
            ),
        )

    def test_interrupted_download_resumes_at_next_message(self):
        messages = {
            "1": b"From: one@example.test\r\n\r\nFirst",
            "2": b"From: two@example.test\r\n\r\nSecond",
            "3": b"From: three@example.test\r\n\r\nThird",
        }
        mailbox = email_backup.MailboxInfo("INBOX", "/", [], True)
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = make_config(Path(temporary_directory))
            interrupted_client = FakeImap(messages, interrupt_on_uid="2")
            resumed_client = FakeImap(messages)
            with mock.patch.object(
                email_backup, "connect", return_value=resumed_client
            ):
                downloaded, skipped, failed = email_backup.archive_mailbox(
                    interrupted_client, config, mailbox
                )
            self.assertEqual(interrupted_client.fetches, ["1", "2"])
            self.assertEqual(resumed_client.fetches, ["2", "3"])
            self.assertEqual((downloaded, skipped, failed), (3, 0, 0))

            mailbox_root = email_backup.mailbox_directory(
                config.account_archive_dir / "mailboxes", mailbox
            )
            message_root = mailbox_root / "uidvalidity-42" / "messages"
            for uid, contents in messages.items():
                self.assertEqual((message_root / f"{uid}.eml").read_bytes(), contents)

            journal = mailbox_root / "uidvalidity-42" / "messages.jsonl"
            self.assertEqual(len(journal.read_text(encoding="utf-8").splitlines()), 3)

    def test_saved_file_without_journal_is_recovered(self):
        messages = {"1": b"From: saved@example.test\r\n\r\nAlready saved"}
        mailbox = email_backup.MailboxInfo("INBOX", "/", [], True)
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = make_config(Path(temporary_directory))
            mailbox_root = email_backup.mailbox_directory(
                config.account_archive_dir / "mailboxes", mailbox
            )
            message_path = mailbox_root / "uidvalidity-42" / "messages" / "1.eml"
            message_path.parent.mkdir(parents=True)
            message_path.write_bytes(messages["1"])

            client = FakeImap(messages)
            downloaded, skipped, failed = email_backup.archive_mailbox(
                client, config, mailbox
            )
            self.assertEqual(client.fetches, [])
            self.assertEqual((downloaded, skipped, failed), (0, 1, 0))

    def test_unreadable_message_is_recorded_and_later_messages_continue(self):
        messages = {"1": b"First", "2": b"Broken", "3": b"Third"}
        mailbox = email_backup.MailboxInfo("INBOX", "/", [], True)
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = make_config(Path(temporary_directory))
            first_client = FakeImap(messages, interrupt_on_uid="2")
            confirmation_client = FakeImap(messages, interrupt_on_uid="2")
            continuation_client = FakeImap(messages)
            with mock.patch.object(
                email_backup,
                "connect",
                side_effect=[confirmation_client, continuation_client],
            ):
                downloaded, skipped, failed = email_backup.archive_mailbox(
                    first_client, config, mailbox
                )

            self.assertEqual((downloaded, skipped, failed), (2, 0, 1))
            self.assertEqual(continuation_client.fetches, ["3"])
            mailbox_root = email_backup.mailbox_directory(
                config.account_archive_dir / "mailboxes", mailbox
            )
            failures = (mailbox_root / "uidvalidity-42" / "failures.jsonl").read_text(
                encoding="utf-8"
            )
            self.assertIn('"uid": "2"', failures)

    def test_truncated_journal_does_not_hide_later_progress(self):
        first_messages = {"1": b"First"}
        mailbox = email_backup.MailboxInfo("INBOX", "/", [], True)
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = make_config(Path(temporary_directory))
            email_backup.archive_mailbox(FakeImap(first_messages), config, mailbox)
            mailbox_root = email_backup.mailbox_directory(
                config.account_archive_dir / "mailboxes", mailbox
            )
            journal = mailbox_root / "uidvalidity-42" / "messages.jsonl"
            with journal.open("ab") as handle:
                handle.write(b'{"uid": "interrupted')

            all_messages = {"1": b"First", "2": b"Second"}
            resumed_client = FakeImap(all_messages)
            email_backup.archive_mailbox(resumed_client, config, mailbox)
            self.assertEqual(resumed_client.fetches, ["2"])

            final_client = FakeImap(all_messages)
            downloaded, skipped, failed = email_backup.archive_mailbox(
                final_client, config, mailbox
            )
            self.assertEqual(final_client.fetches, [])
            self.assertEqual((downloaded, skipped, failed), (0, 2, 0))

    def test_different_users_have_separate_archive_directories(self):
        mailbox = email_backup.MailboxInfo("INBOX", "/", [], True)
        with tempfile.TemporaryDirectory() as temporary_directory:
            archive_root = Path(temporary_directory)
            personal = make_config(
                archive_root,
                username="person@example.test",
                account_name="email",
            )
            work = make_config(
                archive_root,
                username="person@work.test",
                account_name="email",
            )

            email_backup.archive_mailbox(
                FakeImap({"1": b"Personal message"}), personal, mailbox
            )
            email_backup.archive_mailbox(
                FakeImap({"1": b"Work message"}), work, mailbox
            )

            self.assertNotEqual(personal.account_archive_dir, work.account_archive_dir)
            self.assertTrue(personal.account_archive_dir.name.startswith("email--"))
            self.assertTrue(work.account_archive_dir.name.startswith("email--"))
            personal_message = (
                email_backup.mailbox_directory(
                    personal.account_archive_dir / "mailboxes", mailbox
                )
                / "uidvalidity-42/messages/1.eml"
            )
            work_message = (
                email_backup.mailbox_directory(
                    work.account_archive_dir / "mailboxes", mailbox
                )
                / "uidvalidity-42/messages/1.eml"
            )
            self.assertEqual(personal_message.read_bytes(), b"Personal message")
            self.assertEqual(work_message.read_bytes(), b"Work message")


if __name__ == "__main__":
    unittest.main()
