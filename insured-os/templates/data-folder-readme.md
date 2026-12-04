# Your Insured OS folder

This folder is your business brain. Insured OS reads and writes your profile, clients, leads, cases, rules and logs here. It lives on your computer, not inside the plugin, so updates to Insured OS never touch your data.

It can live anywhere you like: on your Desktop, in Documents, or inside OneDrive, iCloud, Google Drive or Dropbox. If a sync app like those already copies this spot, it's backed up for you. If not, Insured OS can make a backup for you (see Backups below). In the Claude desktop app, connect this folder (or the folder it sits in) so Insured OS can find it.

## Start here: CLAUDE.md and AGENTS.md
These two files are a short summary of you and your business, plus a map of which file to read for what. Your AI reads one at the start of every session, so it knows you without you explaining again. AGENTS.md has the same words, for other AI apps.

Insured OS builds them for you from the files in agent and from settings.json. Please don't edit them by hand: your changes would be replaced the next time they're rebuilt. To change a fact, just tell your AI ("change my brand colors", "I don't use GoHighLevel anymore") and it updates the right file and rebuilds them.

## What's in each folder

- `agent` holds your profile, voice, business and tools.
- `rules` holds your consent wording, check settings and approved templates.
- `clients` holds your household and policy records.
- `leads` holds your open leads and their sources.
- `cases` holds your pending applications.
- `recruits` holds your recruit notes.
- `logs` records checks, contacts, consent and stops.
- `skill-state` holds what each skill learns about how you work.
- `my-skills` holds skills you named or made for yourself.
- `drafts` holds messages and other writing to review.
- `drafts/pending` holds drafts waiting for your approval.

More folders appear here as you start using more of Insured OS.

## Backups
A backup is a second copy of this folder somewhere else, so your clients and notes are safe if this computer breaks or gets lost. Insured OS uses whatever you already have:
- If OneDrive, iCloud, Google Drive or Dropbox already syncs this folder, it's backed up. Nothing to do.
- If not, Insured OS can make a dated backup (a zip file) to a place you pick, like a USB drive or a second disk. It keeps the newest 8. Say "back up my folder" any time.
- Or "not now". That's fine too, and you can change it any time.

Backups never go inside this folder, to a website, or to any service Insured OS runs. Say "is my folder backed up?" to check.

## Please don't
- Move or rename the logs. They're the record that keeps your texting and calling safe.
- Delete lines from consent-log.csv or opt-outs.csv. Add a new line instead.
- Don't save these logs from Excel. If you have to, use CSV UTF-8.
- Put this folder inside the Insured OS plugin folder.
- Edit CLAUDE.md or AGENTS.md by hand. Ask your AI to change the fact instead.
