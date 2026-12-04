# Song Automations

Sync your Discogs collection folders to Spotify and SoundCloud playlists.

## Features

- **Folder-based sync**: Each Discogs folder becomes a playlist (e.g., "Discogs - Electronic")
- **Wantlist support**: Your wantlist syncs as "Discogs - Wantlist"
- **Want playlist**: Add a track to a playlist named "Want" and its vinyl lands on your Discogs wantlist
- **Strict track matching**: Every match has to pass artist, title, version and length checks, so wrong songs stay out
- **Full sync**: Additions AND removals - keeps playlists in sync with your collection
- **Missing tracks report**: Generate CSV/JSON reports of tracks that couldn't be found
- **Undo**: Every playlist is saved before a sync changes or deletes it, and one command puts it back
- **Runs by itself**: One command schedules a daily sync that never opens a browser and tells you when it needs you
- **Checks itself**: An audit compares every stored match with its evidence and with the other platform, without calling either

## Installation

```bash
pip install -e .
```

## Configuration

Copy `.env.example` to `.env` and fill in your credentials:

```bash
cp .env.example .env
```

Get your API credentials:
- **Discogs**: https://www.discogs.com/settings/developers
- **Spotify**: https://developer.spotify.com/dashboard
- **SoundCloud**: https://soundcloud.com/you/apps

## Usage

### Log in

```bash
# Both platforms
song-automations login

# One platform
song-automations login spotify
song-automations login soundcloud
```

Opens the approval page of each platform in your browser, waits for you to approve it and confirms with a green line. The saved login is replaced, so this is also the fix when a sync says a login has expired. A sync still opens the page by itself when no login is saved, unless it runs unattended (see "Run it every day").

The tool waits 10 minutes for the approval and then stops with a message instead of hanging. Set `LOGIN_WAIT_SECONDS` to change that. The saved logins live in `~/.song_automations/` and only your user can read them.

If Spotify refuses the saved login in the middle of a sync (for example because it was made for another Spotify app, or the approval was withdrawn), the file is renamed to `.spotify_cache.stale-` followed by the date and time, a yellow line says where it went, the approval page opens and the run carries on once you approve it.

### Sync to Spotify

```bash
# Sync all folders
song-automations sync spotify

# Sync specific folders
song-automations sync spotify --folders "Electronic,disco"

# Exclude wantlist
song-automations sync spotify --exclude-wantlist

# Dry run (preview changes)
song-automations sync spotify --dry-run
```

### Sync to SoundCloud

```bash
song-automations sync soundcloud
```

### Sync to both platforms

```bash
song-automations sync all
```

### Run it every day

```bash
# Every day at 04:30, both platforms
song-automations schedule install

# Another time, or one platform
song-automations schedule install --at 06:15 --platform spotify

# Is it installed, when does it run, how did the last run end
song-automations schedule status

# Stop running by itself
song-automations schedule uninstall
```

Run `schedule install` from the folder that holds your `.env` file, after logging in once with `song-automations login`. On macOS it writes `~/Library/LaunchAgents/com.songautomations.sync.plist` and loads it, and from then on macOS runs `song-automations --unattended sync all` at that time every day, with no terminal open. If the Mac is asleep at that time, the run happens when it wakes up. If it is switched off, that day is skipped. Installing again replaces the earlier schedule, which is how you change the time. Do that too after moving the project folder or rebuilding its Python environment, because the schedule remembers both paths.

The tool makes at most 400 Spotify searches a day, so a large collection fills in over several days. Each run carries on where the last one stopped.

**Unattended mode.** With `--unattended` in front of a command (or `UNATTENDED=true` in `.env`) the tool never opens a browser and never waits for one. If a login is missing, has expired or is refused, that platform stops at once with a message that names `song-automations login`, the other platform still runs, and the exit code is 2. On macOS a notification titled "Song Automations" tells you the same, so you find out without reading a log. A rate limit is reported the same way, with the time it lasts until. Using up the day's searches is the normal end of a run: exit code 0 and no notification. `song-automations login` always opens the browser, whatever the setting.

**The log.** Everything a scheduled run prints is added to `~/.song_automations/logs/scheduled-sync.log`, and each run starts with a line that carries its date and time. `schedule status` shows whether the schedule is installed and loaded, its time, the exit code of the last run and where the log is.

**Uninstalling.** `schedule uninstall` unloads the schedule and deletes its file. Your logins, the database and the log stay where they are.

If the project lives in Desktop, Documents or Downloads, macOS may ask once whether Python may access that folder. Allow it, otherwise the scheduled run cannot read its settings.

On Linux and other systems nothing is installed. `schedule install` prints the crontab line that does the same, for you to add with `crontab -e`.

### Run it in the cloud, with the computer off

A machine that starts empty every time, such as a cloud agent or a CI job, lacks two things your own computer has: a browser to approve the Spotify login in, and the memory of what earlier runs matched. `scripts/cloud_sync.sh` supplies both. It syncs Spotify only, because SoundCloud does not let this kind of account change playlists.

**The login.** Set `SPOTIFY_REFRESH_TOKEN` to the `refresh_token` in `~/.song_automations/.spotify_cache` of a machine where `song-automations login spotify` was approved. A machine with no saved login uses it instead of opening a browser. A login that is already saved is never replaced. If the cloud run starts to stop with exit code 2, Spotify has retired that token: log in again on your own machine and copy the new `refresh_token` over.

**The memory.** `song-automations state export FILE` packs the matches, the playlist ids, the count of recent Spotify searches and the playlist snapshots into one file of a few hundred KB. The cache of raw search answers, which is most of the database, is left out, and no login goes in. `song-automations state import FILE` unpacks it on another machine: the database that was there is renamed, not deleted, the search counts of both machines are combined, and snapshot runs are only added.

**The script.** It keeps that file, encrypted with `SONG_AUTOMATIONS_STATE_KEY`, as the only file on the branch `sync-state`:

```bash
scripts/cloud_sync.sh push   # store this machine's state on the branch (do this once, from the machine that has synced before)
scripts/cloud_sync.sh run    # on the cloud machine: pull the state, sync Spotify, store the state again
scripts/cloud_sync.sh pull   # bring the cloud's state, with its snapshots, back to this machine
```

`run` stores the state even when the sync stopped early, and exits with the sync's exit code. It refuses to start when the branch or the key is missing, because a run without its memory would spend the day's searches on tracks that were matched long ago. After `pull`, `song-automations restore RUN_ID` undoes a cloud run like any other.

The cloud machine needs these settings as environment variables: `DISCOGS_USER_TOKEN`, `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, `SPOTIFY_REDIRECT_URI`, `SPOTIFY_REFRESH_TOKEN` and `SONG_AUTOMATIONS_STATE_KEY` (any long random text, for example from `openssl rand -hex 32`; a laptop reads it from `~/.song_automations/cloud.env`). It must be allowed to reach `api.spotify.com`, `accounts.spotify.com`, `api.discogs.com`, `api.deezer.com` and the Python package index.

Once the cloud runs the sync, treat its state as the current one: run `scripts/cloud_sync.sh pull` before syncing by hand, and `push` afterwards. Do that between cloud runs, not during one. A cloud run builds on the state it pulled, so if you push while it is running, its own push at the end is refused and that run's matches are searched for again next time.

### Want playlist

Add any track to a playlist called `Want` on Spotify or SoundCloud. On the next sync (or with the command below) the tool finds the earliest vinyl pressing whose tracklist really holds that track and adds it to your Discogs wantlist. Each track is handled once; tracks with no verified vinyl are retried on later runs. Set `WANT_PLAYLIST_NAME` to use another playlist name.

```bash
song-automations want sync --platform spotify --dry-run
song-automations want sync --platform all
```

During a sync the Want playlist is handled first, and a problem there never costs you the sync. If Discogs is down or answers with an error, the tool prints a yellow warning, skips the Want playlist for that run and syncs the folders as usual. Only an expired login, a rate limit or a used-up search budget stop the run, because the folder sync would hit the same wall. With `--platform all`, a platform that is stopped does not keep the other one from running.

### Playlist from a DJ set video

Give the tool the link of a DJ set on YouTube and it makes a Spotify playlist of the tracks played. It reads the tracklist the uploader wrote, from the timestamps in the description or from the chapters of the video. When there is none, it uses the songs YouTube itself lists under the video as the music it recognised. That list can miss tracks and is not in set order, and the command says when it is used. Nothing is downloaded but the page, and no audio is analysed.

```bash
song-automations setlist "https://www.youtube.com/watch?v=VIDEO" --dry-run
song-automations setlist "https://www.youtube.com/watch?v=VIDEO"
song-automations setlist tracklist.txt --name "Sunday set"
```

- **Matching**: the same checks as the sync, so a track that is not on Spotify is listed as not found instead of being replaced by something similar. A set gives no track lengths, so the title, the artist and the version carry the decision.
- **Layouts**: lines are read as `Artist - Title` and as `Title by Artist`, and the layout that fits more lines is used. Tracklists written title first with a dash are recognised on the first three tracks, at the cost of up to three extra searches.
- **Cuts from mixed compilations**: Spotify lists tracks of DJ mix albums blended into their neighbours. The track's own release is used when Spotify has it under the same title, otherwise the cut is used and marked in the table.
- **Several copies of a track**: when Spotify has the same version more than once and nothing else tells the copies apart, the one whose title is closest to the tracklist is taken, so an extended remix is not swapped for its radio cut.
- **Replace**: `--replace` makes an existing playlist hold exactly the set, in set order. What the playlist held is saved first and `restore` brings it back. Without it nothing is ever taken out.
- **Playlist**: named `Set - <video title>`. The tool asks Spotify for a private playlist, but Spotify can still list it as public, so check its menu in the app. Set `SETLIST_PLAYLIST_PREFIX` or pass `--name` to change the name. Tracks are only ever added, each recording once, so running a set again adds what was missing the first time and never removes anything.
- **Tracklist file**: when the tracklist is somewhere else, such as a comment or a tracklist site, copy it into a text file with one `Artist - Title` per line and pass the file.
- **Searches**: each track costs one Spotify search from the same daily allowance the sync uses.
- **Requirement**: [yt-dlp](https://github.com/yt-dlp/yt-dlp) has to be installed (`brew install yt-dlp`). A tracklist file needs nothing.

### Keep local folders in step with Spotify

For a library of audio files with one folder per playlist, `mirror` makes Spotify the source of truth: a file whose track was taken out of the playlist is removed from its folder.

```bash
song-automations mirror ~/Music/sets --dry-run
song-automations mirror ~/Music/sets
song-automations mirror ~/Music/sets --only vibing_set
```

- **Links**: the library holds a `playlists.tsv`. Each line is a folder name, then a tab or spaces, then the link of the Spotify playlist the folder follows. A folder can follow one playlist only. Folders without a line are left alone but for the blacklist, and the ones that carry the name of one of your playlists are listed with the line to add.
- **Which file is which track**: files are expected to be named `Artists - Title`. Names are compared on letters and digits only, so punctuation, case and accents do not matter.
- **Removed files**: they move to a dated folder in the Trash on a Mac, and to `.removed` inside the library elsewhere. Nothing is deleted for good.
- **Close names**: a file whose name is nearly that of a playlist track without a file is kept and listed, since the title may only have been edited on Spotify.
- **Wrong link guard**: a folder that would lose all of its files, or more than half and more than three, is left alone unless you pass `--force`.
- **Files you added to the playlist yourself**: a track that Spotify shows as a local file counts as part of the playlist, so its file stays.
- **Missing files**: playlist tracks without a file are listed. The command does not fetch audio.
- **Setting**: `LOCAL_LIBRARY_DIR` names the library so the folder does not have to be passed.

A track you never want in the library goes on the blacklist:

```bash
song-automations blacklist mabudede kususa
song-automations blacklist
```

The words pick the track whose file name holds all of them as whole words, in any folder. Its name is written to `blacklist.txt` in the library, one `Artists - Title` per line, and its files move to a dated folder in the Trash. This reaches every folder, also the ones without a line in `playlists.tsv`. Words that fit more than one track are refused and the tracks are listed, so nothing goes that you did not mean. A line that starts with `#` is a note. A track that has no file can be added by its full name. From then on `mirror` removes a blacklisted file wherever it shows up again, does not list the track as missing, and tells you when a playlist still holds it. Your Spotify playlists are not changed. Without words the command shows the list.

When Rekordbox shows a track without artist or album, the file lacks the tags Rekordbox reads:

```bash
song-automations tags --dry-run
song-automations tags
```

- **WAV files**: Rekordbox reads the tags of a WAV file from its RIFF INFO chunk and ignores the ID3 chunk most taggers write. `tags` copies title, artist, album and genre from the ID3 chunk into the INFO chunk. Artwork has no place in that chunk, so Rekordbox shows none for a WAV file.
- **Files without tags**: an MP3 or WAV file with neither title nor artist gets both from a file name of the form `Artists - Title`.
- **What is left alone**: a field that already holds a value is never changed, and the audio is never rewritten. A WAV file is read again after the write, and its old bytes are put back when it does not read back right.
- **Every run of `mirror` does the same**, so new files are filled in without a separate step.
- **In Rekordbox**: it keeps what it read at import. Select the tracks, right-click and choose Reload Tags.

### Undo a sync

Before a sync changes or deletes a playlist, it saves what the playlist held: every track in order, with its title and artist. The snapshots are plain JSON files in `~/.song_automations/snapshots/<run>/<platform>/`, one per playlist, where the run is named after the time it started. A run that changes nothing saves nothing, and neither does a dry run. A sync that saved something ends with a line naming the run and the command that undoes it.

```bash
# List the saved runs, newest first
song-automations snapshots

# See what putting a run back would change
song-automations restore 20261110-143205 --dry-run

# Put every playlist of that run back
song-automations restore 20261110-143205

# Only one platform or one playlist, without being asked first
song-automations restore 20261110-143205 --platform spotify --playlist "Discogs - Electronic" --yes
```

A restore puts the same tracks back in the same order and recreates a playlist that the sync deleted. It shows what will change and asks before it writes; `--yes` skips the question. Right before it writes a playlist it reads it once more and saves that state as a run of its own, so a restore can be undone the same way, also when the playlist changed while the question was waiting.

A playlist is found by the id it had when it was saved, so one you renamed since is restored in place. Only when that id is gone does the restore use a playlist with the saved name, and the plan then says that it is not the playlist that was saved. If two saved playlists would end up in the same playlist, the restore refuses and tells you what to do.

The command exits with 0 only when every playlist is exactly as saved. If it stops partway, it names the playlist it stopped at, says whether that one may be half restored, lists the ones it did not get to and prints the command that undoes what it did. Running the same restore again finishes it.

The next sync rebuilds the playlists from your Discogs folders again, so fix the cause first, for example a wrong match in the review tool. With a daily schedule installed that next sync is the one of the following morning, so run `song-automations schedule uninstall` if you need more time.

If a snapshot cannot be written, for example because the disk is full, the sync stops with an error and leaves that playlist as it was. An unattended run also tells you so in its macOS notification. Saving costs no extra requests, because the sync reads the track list anyway; only deleting a playlist reads it once more first. The newest 30 runs are kept and older ones are deleted when a sync starts. Set `SNAPSHOT_RUNS_KEPT` to keep more or fewer. The snapshot folders and files can be read by your user only.

A few things a restore cannot bring back. A recreated playlist is a new playlist with the old name, so links to the deleted one stay dead. A playlist the run created was empty before, so restoring that run empties it and leaves it in place. On SoundCloud a track that was taken down since then stays out, and the restore says how many did not come back. On Spotify, podcast episodes and local files in a playlist are neither saved nor touched, and tracks that are put back show the day of the restore as the day they were added.

### View status

```bash
song-automations status
```

### Generate missing tracks report

```bash
# CSV format
song-automations report missing --format csv

# JSON format
song-automations report missing --format json

# Filter by platform
song-automations report missing --destination spotify
```

### Review every match

```bash
song-automations report matches --destination spotify
```

Writes a CSV with the Discogs track, the chosen streaming track, its tier (exact, original or other mix) and the tracks that were not found.

### Check the matches

```bash
song-automations audit

# Counts for one platform
song-automations audit --platform soundcloud

# Choose where the list of disagreements goes
song-automations audit --output disagreements.csv
```

The audit reads the local database and nothing else. It calls no platform, uses no quota and changes nothing, so run it whenever you like.

For each platform it shows how many tracks are matched, missing and gated, and sorts the matched ones by the evidence behind them, strongest first:

- **Same recording code (ISRC)**: the track was accepted by its code, or the match on the other platform carries the same code.
- **Exact version**: artist, title and version passed the checks.
- **Original mix instead of the listed version** and **another mix of the same song**: substitutions, the right song in another version.
- **Upload by an account that is not the artist's**: a SoundCloud upload whose account is neither the artist nor recognised as the label. The database does not keep the label or the remixers of a track, so this group holds label and remixer accounts as well as vinyl rips by strangers.

Then it takes every track that is matched on both platforms and checks whether the two matches are one recording: the recording codes have to be the same when both platforms list one, and the lengths have to be within 5 seconds when both are stored. The result is one line, for example "412 of 530 matches found on both platforms are cross-verified", followed by how many disagree and how many could not be compared.

Every disagreement goes to `~/.song_automations/reports/audit-disagreements.csv` with the artist, the title, both matched titles, both lengths, both codes and the check that failed. Different lengths are the ones worth a listen. Different codes with the same length are usually the same recording released twice.

Next to it, `audit-shared-ids.csv` lists every platform track that more than one Discogs track on that platform is matched to. The same song on two of your records shares a track for a good reason, and the column `same_discogs_title` says `yes` for those. A `no` means two different titles ended up on one track.

## How it works

1. Fetches all folders from your Discogs collection
2. For each folder, creates/finds a playlist named "Discogs - {folder_name}"
3. Fetches the tracklist for each release in the folder
4. Searches each release on the target platform and matches its tracks with hard checks
5. Adds matched tracks to the playlist
6. Removes tracks that are no longer in the Discogs folder
7. Deletes playlists for folders that no longer exist

## Matching system

Matching works release by release and only accepts a candidate that passes every check:

- **Artist**: one of the credited artists, under any name variation the release uses, must match the candidate artist. The other name variations and aliases Discogs lists for the artist are tried only when nothing matched under the credited names.
- **Title**: the base title must match, ignoring punctuation, accents and catalog prefixes such as `A1`.
- **Unwanted uploads**: covers, karaoke, tributes, mashups, bootlegs, acoustic and instrumental versions, previews, reaction videos, live recordings and radio or TV sessions (KEXP, Tiny Desk, Maida Vale and the like) are rejected unless the Discogs title carries the same word. The word has to be there as a whole word, so a track called "Alive" does not excuse a live take, and words in the artist's own name never count against an upload. DJ sets, mixtapes, radio shows and uploads merely marked "live" are rejected too, except when their length is within 5 seconds of the Discogs length, because then the upload is the record itself on a channel with such a word in its title.
- **Version**: the exact mix is preferred, then the original mix, then another mix of the same song. A mix with the wrong length drops to the lowest tier.
- **Length**: an exact-version match must be within 20 seconds of the Discogs duration when both are known.
- **No duplicates**: each streaming track is used once per playlist, and two tracks of one release never share one match. The same song on two of your records does share its streaming track. A platform often lists one recording under several ids, on the single and on the album. Those count as one track when the recording code and the length agree.

On Spotify the tool looks for the release as an album first, then runs one search per remaining track. On SoundCloud it also looks at sets and at the label's or artist's own account.

### SoundCloud: the same recording, proven by its code

Every released recording has an ISRC, a code that names that one recording. A cover, a live take or a tribute band's version has a different code or none. For each Discogs track the tool looks the code up in the public Deezer catalogue (free, no account, and the entry has to pass the checks above as the exact version). A SoundCloud track carrying the same code is accepted whatever its account is called, so the official upload on "YusufCatStevens" or "SadeOfficial" counts for Cat Stevens and Sade. The recording code Spotify lists for an exact match of the same track is used to verify the SoundCloud track in the same way, which covers tracks Deezer lacks. An upload that carries the code but is more than 20 seconds shorter or longer than the recording is refused, because labels post clips under the code of the full track. The upload also has to carry the title of the track, because uploaders type codes in themselves and a mashup can carry the code of one of its songs.

Without a matching code the older rules apply. Uploads by the artist, the label or a remixer credited on Discogs are trusted (the account name has to match exactly, so tribute accounts such as "FOOT Fighters" do not pass, and an account that only carries one of the artist's aliases is not trusted either, since short aliases are common account names). Anyone else's upload, such as a vinyl rip, is accepted only as the exact version listed on Discogs, never as a stand-in for another mix, since that is where bootleg remixes come in. It also has to be a track Deezer does not carry and for which Spotify, once checked, found nothing or only the original of the listed mix, and its length has to be within 20 seconds of the Discogs length. A full Spotify sync can take several daily runs, so SoundCloud may reach a track before Spotify has looked at it. Until then a fan upload of that track is refused, the track counts as not found on SoundCloud and is tried again after a week. `sync all` does Spotify first for that reason, and if you never sync Spotify, fan uploads are never added. In a blind check, fan uploads of released music turned out to be covers, tributes or other cuts about as often as the real record, while fan uploads of rare records were mostly genuine rips.

If Deezer cannot be reached the sync still runs, it just recognises fewer official uploads that day.

### SoundCloud needs Artist Pro to change playlists

SoundCloud lets any account search through its API, but it only lets accounts with an Artist Pro subscription create or change playlists that way. Without one, a SoundCloud sync still works out every match and stores it, then stops at the first playlist change with SoundCloud's own message and leaves the playlists as they were. Spotify is not affected. Artist Pro is the creator plan and is separate from Go+, which is about what you can listen to.

### SoundCloud Go+

Labels deliver most released music to SoundCloud as tracks that only Go+ subscribers can play in full; everyone else hears a 30 second clip, and some are blocked outright. On a sample of this collection, three out of four tracks that Spotify carries exist on SoundCloud only in that form.

SoundCloud tells the tool, per track, what the logged-in account may do with it. By default only tracks the account can play in full are added, so a Go+ account gets the label releases and a free account does not. The sync reports how many missing tracks exist only as such gated uploads, and `report matches` lists them with the status `gated`. Set `SOUNDCLOUD_GATED_TRACKS=true` to add them anyway; an upload the account can play in full is still preferred over a gated one of the same version. Switching it off again leaves the tracks that were added in place.

A gated track shows a 30 second clip instead of its length. When Discogs lists a length that therefore cannot be checked, the match is kept but marked as another version in the report, unless its ISRC proves it.

### Spotify limits

Spotify apps in development mode are blocked for about a day after roughly 900 requests. The tool makes at most 400 searches in any 23 hours (`SPOTIFY_SEARCH_BUDGET`), counted across runs, so a dry run and a real run on the same day share the allowance, and a run at the same time every day always starts with a full one. When the budget is used up the run stops cleanly, finished folders are synced and every search is saved, so the next run carries on from there. If Spotify blocks the app anyway, the sync says until when and leaves unfinished folders alone.

Tracks that are not found are retried after a week. A match you approved or corrected in the review tool is kept for good and never searched again. Saved search responses older than 30 days are deleted at the start of each sync. Run `song-automations report matches` to get a CSV of every match with its tier, so you can check substitutions and missing tracks. `song-automations review` opens a local page that lists the same matches a sync flags, which is every match that is not the exact version and that you have not approved or refused yet, weakest first.

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest

# Run linting
ruff check .
```

## License

MIT
