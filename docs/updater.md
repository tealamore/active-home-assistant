# The updater

A small program on the PC that runs the assistant. Every hour it looks at GitHub for
what you've merged:

- **The assistant:** it builds the new version, backs up the database, swaps the
  containers and waits up to 2 minutes for an answer. If none comes, the old version
  comes back and you get a message. If the PC or Docker goes off halfway, it finishes
  that at the next start, and tells you.
- **The watcher, the Firefox add-on and the app:** it puts new versions in the
  `updates` folder, and the assistant hands them out.

It updates itself together with the assistant. The code is in
[`updater/`](../updater/), and it needs only Python and Docker.

It never restarts the assistant within 15 minutes of something that's due, like a
timer or a game's ring. You can pause updates in the app's settings.

## Set it up

You need Python 3.12 or newer from [python.org](https://www.python.org/downloads/windows/),
not the Microsoft Store's, and the assistant running in Docker.

1. Make a key on GitHub, under **Settings > Developer settings > Personal access
   tokens > Fine-grained tokens > Generate new token**.
   - **Expiration:** a year is fine. You swap it with one command. An expired key only
     stops the updates, and `status` says so.
   - **Repository access:** *Only select repositories*, and pick
     `active-home-assistant`, `pc-watcher` and `nudge-android`.
   - **Permissions:** *Actions*, *Contents* and *Pull requests*, each **Read-only**.
     GitHub adds *Metadata* by itself. Leave the rest alone.
2. In the assistant's folder, the one with your `.env`:

   ```sh
   git pull
   docker compose up -d --build
   python -m updater setup
   ```

   Paste the key when it asks. It doesn't show on the screen.
3. Open the file that it names, or sign in to Windows again.

From then on, don't update with `git pull` and `docker compose up`. That starts the
version in this folder instead, until the updater puts the newest merged one back
within the hour. Your `.env` and `docker-compose.override.yml` stay in this folder and
count for every version. After you change one, run `python -m updater restart`.

## Commands

Run these in the assistant's folder.

| Command | What it does |
| --- | --- |
| `python -m updater status` | What's installed, what was skipped, and whether the GitHub key works |
| `python -m updater now` | Looks right away |
| `python -m updater restart` | Starts the assistant again with a changed `.env` |
| `python -m updater key` | Asks for a new GitHub key, when the old one has expired |
| `python -m updater trust` | Counts everything on `main` now as yours |
| `python -m updater off` | No longer starts it when you sign in |

Its log, `updater.log`, is in `%LOCALAPPDATA%\assistant-updater`, next to the backups.

## What it takes

A version has to pass all of these. What doesn't is left out, and you get a message.

- It's on `main`, and everything merged since the version before came from a pull
  request that **you** merged. A commit pushed straight to `main` doesn't count. If one
  was yours, `trust` lets it through.
- The tests passed on exactly that commit.
- The app also passed its nightly run on the emulator, so it comes the morning after
  you merge. The app and the add-on come from a release on GitHub, with the checksum
  that it shows.
- The watcher is packed on this PC from the code of that commit. Each file of the
  add-on has to be the same as in that commit, and it asks for its own updates at a name
  in `API_HOSTS`.

A version of the assistant that doesn't start is skipped for good. One that can't be
built is skipped after 3 tries. The next one you merge is tried as usual.

**What could go wrong:** it runs what's on your `main`, so someone who can merge there
as you can run code on this PC. Keep two-factor sign-in on for GitHub. The app can't be
compared with its code, so it's only as safe as the key that signs it. The GitHub key only
reads those three repositories, so it can't change anything there. It's stored as a
file in your Windows user folder, like your `.env`, and is never logged or passed on to
the assistant. Programs that run as you can read both.

## Go back to a backup

The updater keeps a backup from before each update, for 14 days and at least the last
three. This puts one back and keeps today's database under the name `before_restore`.
In PowerShell, in the assistant's folder, with the name of the backup you want, or the
path of one that you made yourself:

```powershell
$backup = "$env:LOCALAPPDATA\assistant-updater\backups\2026-12-24-070859-before-42.dump"
docker compose cp $backup db:/tmp/restore.dump
docker compose stop assistant
docker compose exec db psql -U assistant -d postgres -c "ALTER DATABASE assistant RENAME TO before_restore"
docker compose exec db createdb -U assistant assistant
docker compose exec db pg_restore -U assistant -d assistant --exit-on-error /tmp/restore.dump
docker compose exec db rm /tmp/restore.dump
python -m updater restart
```

What you did after the backup is then missing, but completed tasks stay completed in
Asana. Once all is well, remove the old one with
`docker compose exec db dropdb -U assistant before_restore`.

## Remove it

Run `python -m updater off`, sign out of Windows and in again, and delete
`%LOCALAPPDATA%\assistant-updater` and the key on GitHub. The assistant keeps running
the version it has. To build it by hand again: `git pull`, then
`docker compose up -d --build`.
