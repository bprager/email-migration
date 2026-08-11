import importlib.util
import mailbox
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

SCRIPT_PATH = Path(__file__).with_name("thunderbird-import.py")
SPEC = importlib.util.spec_from_file_location("thunderbird_import", SCRIPT_PATH)
assert SPEC and SPEC.loader
thunderbird_import = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = thunderbird_import
SPEC.loader.exec_module(thunderbird_import)


def create_mbox(path: Path, subjects: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    destination = mailbox.mbox(path, create=True)
    try:
        for subject in subjects:
            message = EmailMessage()
            message["From"] = "sender@example.test"
            message["To"] = "recipient@example.test"
            message["Subject"] = subject
            message.set_content(f"Body for {subject}")
            destination.add(message)
        destination.flush()
    finally:
        destination.close()
    path.with_suffix(path.suffix + ".msf").touch()


class ThunderbirdImportTests(unittest.TestCase):
    def test_discovers_nested_thunderbird_mailboxes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            source = Path(temporary_directory)
            create_mbox(source / "INBOX", ["Inbox message"])
            create_mbox(source / "INBOX.sbd" / "Archives.sbd" / "2026", ["Old"])

            discovered = thunderbird_import.discover_mailboxes(source)

        self.assertEqual(
            [item.folder for item in discovered], ["INBOX", "INBOX.Archives.2026"]
        )

    def test_import_is_resumable_and_recovers_unjournaled_file(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "source"
            output = root / "output"
            create_mbox(source / "INBOX", ["One", "Two", "Three"])

            first = thunderbird_import.run_import(
                source, output, "person@example.test", 1, 1
            )
            second = thunderbird_import.run_import(
                source, output, "person@example.test", 1, 1
            )

            mailbox_root = thunderbird_import.mailbox_output_directory(
                output / "mailboxes", "INBOX"
            )
            journal = mailbox_root / "messages.jsonl"
            lines = journal.read_text(encoding="utf-8").splitlines()
            journal.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")
            third = thunderbird_import.run_import(
                source, output, "person@example.test", 1, 1
            )
            verified = thunderbird_import.verify_import(output, 1)
            verification_report_exists = (output / "verification.json").is_file()

            messages = sorted((mailbox_root / "messages").rglob("*.eml"))
            final_lines = journal.read_text(encoding="utf-8").splitlines()

        self.assertEqual(first, (3, 0))
        self.assertEqual(second, (0, 3))
        self.assertEqual(third, (0, 3))
        self.assertGreater(verified[1], 0)
        self.assertEqual(verified[0], 3)
        self.assertTrue(verification_report_exists)
        self.assertEqual(len(messages), 3)
        self.assertEqual(len(final_lines), 3)

    def test_verification_detects_corruption(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "source"
            output = root / "output"
            create_mbox(source / "INBOX", ["One"])
            thunderbird_import.run_import(source, output, "person@example.test", 1, 1)
            mailbox_root = thunderbird_import.mailbox_output_directory(
                output / "mailboxes", "INBOX"
            )
            message_path = next((mailbox_root / "messages").rglob("*.eml"))
            message_path.write_bytes(b"corrupted")

            with self.assertRaisesRegex(ValueError, "mismatch"):
                thunderbird_import.verify_import(output, 1)


if __name__ == "__main__":
    unittest.main()
