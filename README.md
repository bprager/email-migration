# Resumable IMAP email backup

This script saves every message as its original `.eml` file and keeps the
server's folder structure and account metadata alongside the messages.

## Run it

1. Copy `.env.example` to `.env` and enter the IMAP account details.
2. Run `python email-backup.py`.

No additional Python packages are required.

The script does not mark messages as read unless `IMAP_MARK_AS_SEEN=true` is
set. By default it retries a dropped connection three times.

## Back up multiple accounts

`ARCHIVE_DIR` is the shared backup directory. Each account is automatically
stored in its own subdirectory, using the IMAP username by default. For example:

```text
email-archive/
  person@example.com--a1b2c3d4e5/
  person@work.example--6f7a8b9c0d/
```

Set `IMAP_ACCOUNT_NAME=personal` or `IMAP_ACCOUNT_NAME=work` to use a friendlier
name. A short identity is retained at the end of the directory name so that
accounts cannot accidentally overwrite one another.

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

## Import a preserved Thunderbird mailbox

When the server cannot return message contents but Thunderbird already has a
complete offline copy, first preserve the account directory from Thunderbird's
`ImapMail` profile. Then convert that stable copy into individual messages:

```sh
python thunderbird-import.py \
  --source /path/to/preserved/account \
  --output /path/to/account/thunderbird-local \
  --account person@example.com
```

Each folder is converted from Thunderbird's mailbox format into sharded `.eml`
files. Progress is journaled throughout, and repeating the same command resumes
without rewriting completed messages.

After conversion, independently verify every message file against its recorded
size and checksum:

```sh
python thunderbird-import.py \
  --output /path/to/account/thunderbird-local \
  --verify-only \
  --progress-every 10000
```
