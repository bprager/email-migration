# Resumable IMAP email backup

This script saves every message as its original `.eml` file and keeps the
server's folder structure and account metadata alongside the messages.

## Run it

1. Copy `.env.example` to `.env` and enter the IMAP account details.
2. Run `python email-backup.py`.

No additional Python packages are required.

The script does not mark messages as read unless `IMAP_MARK_AS_SEEN=true` is
set. By default it retries a dropped connection three times.

## Resume after an interruption

Run the same command again. Each message is first saved atomically and then
recorded in a durable progress journal. Completed messages are skipped. A file
that was fully saved immediately before a crash is recovered without another
download, while a partial file is safely replaced.

If the mail server resets a folder's UID identity, the script creates a new
versioned directory rather than mixing or overwriting messages from the old
folder state.

Set `VERIFY_EXISTING_CHECKSUMS=true` to re-check every previously downloaded
file on each run. The default performs a faster size check; checksums are still
calculated and stored when messages are first saved.

## Validate the script

Run `python -m unittest -v` to exercise mailbox parsing, international folder
names, interruption recovery, and restart behavior without contacting a mail
server.
