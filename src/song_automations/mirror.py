"""Keeps local playlist folders in step with their Spotify playlists.

A library is a folder that holds one folder of audio files per playlist and a
`playlists.tsv` that links folder names to Spotify playlists. Spotify is the
source of truth: a file whose track left the playlist is set aside, and a
track without a file is reported. Nothing is fetched and nothing is deleted
for good. A `blacklist.txt` names tracks that are kept out of every folder,
whatever the playlists say.
"""

import re
import shutil
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from rapidfuzz import fuzz
from spotipy import SpotifyException

from song_automations.clients.spotify import SpotifyPlaylist, SpotifyTrack

LINKS_FILE = "playlists.tsv"
BLACKLIST_FILE = "blacklist.txt"
AUDIO_SUFFIXES = frozenset({".mp3", ".m4a", ".flac", ".wav", ".aiff", ".aif", ".opus", ".ogg"})
PLAYLIST_ID = re.compile(r"playlist[/:]([A-Za-z0-9]+)")
NEAR_NAME = 90
MOST = 0.5
FEW_FILES = 3
REMOVED_DIR = ".removed"


class MirrorError(RuntimeError):
    """A library that cannot be mirrored as it stands."""


class PlaylistReader(Protocol):
    """What the mirror needs from Spotify."""

    def get_playlist_tracks(self, playlist_id: str, with_local: bool = False) -> list[SpotifyTrack]:
        """Lists the tracks of a playlist.

        Args:
            playlist_id: Spotify playlist id.
            with_local: Whether to include files the user added from their computer.

        Returns:
            The tracks.
        """


@dataclass(frozen=True)
class Link:
    """One line of the links file.

    Args:
        folder: Name of the folder inside the library.
        playlist_id: Spotify playlist id the folder follows.
    """

    folder: str
    playlist_id: str


@dataclass
class FolderPlan:
    """What a folder needs to match its playlist.

    Args:
        keep: Files whose track is in the playlist.
        remove: Files whose track is not in the playlist.
        unsure: Files kept because their name is close to a track without a file.
        missing: Playlist tracks without a file.
    """

    keep: list[Path] = field(default_factory=list)
    remove: list[Path] = field(default_factory=list)
    unsure: list[tuple[Path, SpotifyTrack]] = field(default_factory=list)
    missing: list[SpotifyTrack] = field(default_factory=list)


@dataclass
class FolderResult:
    """Outcome of mirroring one folder.

    Args:
        folder: Folder name.
        tracks: Tracks in the playlist.
        files: Audio files in the folder before the run.
        removed: Names of the files set aside, or that would be on a dry run.
        unsure: File name and track title of each file kept on a close name.
        missing: Titles of the playlist tracks without a file.
        blocked: Titles of the playlist tracks that are on the blacklist.
        skipped: Why the folder was left alone, empty when it was mirrored.
        moved_to: Where the removed files went, None when none moved.
    """

    folder: str
    tracks: int = 0
    files: int = 0
    removed: list[str] = field(default_factory=list)
    unsure: list[tuple[str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    skipped: str = ""
    moved_to: Path | None = None


@dataclass
class Sweep:
    """Files taken out of the library because their track is on the blacklist.

    Args:
        files: Folder name and file name of each file, or of each that would go on a dry run.
        moved_to: Where the files went, None when none moved.
        error: Why the sweep stopped early, empty when it went through.
    """

    files: list[tuple[str, str]] = field(default_factory=list)
    moved_to: Path | None = None
    error: str = ""


def name_key(text: str) -> str:
    """Reduces a name to its letters and digits.

    Args:
        text: File name without suffix, or artists and title.

    Returns:
        The lowercase letters and digits, accents dropped.
    """
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return "".join(c for c in plain.casefold() if c.isalnum())


def name_words(text: str) -> set[str]:
    """Splits a name into its words.

    Args:
        text: File name without suffix, or words someone typed.

    Returns:
        The lowercase runs of letters and digits, accents dropped.
    """
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return set(re.findall(r"[^\W_]+", plain.casefold()))


def track_keys(track: SpotifyTrack) -> set[str]:
    """Builds the keys a file of a track can have.

    Args:
        track: Playlist track.

    Returns:
        The key with every artist and the key with the first artist only.
    """
    return {name_key(", ".join(track.artists) + track.name), name_key(track.artist + track.name)}


def track_title(track: SpotifyTrack) -> str:
    """Formats a track the way its file is named.

    Args:
        track: Playlist track.

    Returns:
        The artists and the title.
    """
    return f"{', '.join(track.artists)} - {track.name}"


def folder_name(playlist_name: str) -> str:
    """Turns a playlist name into the folder name it would have.

    Args:
        playlist_name: Name of the playlist on Spotify.

    Returns:
        The name in lowercase snake case.
    """
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", playlist_name) if not unicodedata.combining(c)
    )
    return re.sub(r"[^a-z0-9]+", "_", plain.casefold()).strip("_")


def read_links(library: Path) -> list[Link]:
    """Reads which folder follows which playlist.

    Args:
        library: Folder that holds the links file.

    Returns:
        The links in file order.

    Raises:
        MirrorError: When the file is absent, a line cannot be read or a folder is named twice.
    """
    path = library / LINKS_FILE
    if not path.is_file():
        raise MirrorError(
            f"No {LINKS_FILE} in {library}. Each line of it holds a folder name, a tab and the "
            "link of the Spotify playlist the folder follows."
        )
    links = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.rsplit(None, 1)
        found = PLAYLIST_ID.search(parts[-1])
        folder = parts[0].strip()
        if len(parts) != 2 or not found or Path(folder).name != folder or folder in {".", ".."}:
            raise MirrorError(
                f"Line {number} of {path} is not a folder name followed by a Spotify playlist link."
            )
        if any(link.folder == folder for link in links):
            raise MirrorError(f"Line {number} of {path} names the folder '{folder}' a second time.")
        links.append(Link(folder, found.group(1)))
    return links


def audio_files(folder: Path) -> list[Path]:
    """Lists the audio files directly inside a folder.

    Args:
        folder: Playlist folder.

    Returns:
        The files sorted by name, empty when the folder is absent.
    """
    if not folder.is_dir():
        return []
    return sorted(
        path
        for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in AUDIO_SUFFIXES and not path.name.startswith(".")
    )


def library_folders(library: Path) -> list[Path]:
    """Lists the folders of a library.

    Args:
        library: Library folder.

    Returns:
        The folders sorted by name, hidden ones left out.
    """
    return sorted(path for path in library.iterdir() if path.is_dir() and not path.name.startswith("."))


def read_blacklist(library: Path) -> list[str]:
    """Reads the names of the tracks that are kept out of the library.

    Args:
        library: Folder that holds the blacklist file.

    Returns:
        One name per line of the file, lines that start with `#` left out, empty when there is no file.
    """
    path = library / BLACKLIST_FILE
    if not path.is_file():
        return []
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if name_key(line) and not line.startswith("#")]


def blocked_keys(library: Path) -> frozenset[str]:
    """Builds the keys of the tracks on the blacklist.

    Args:
        library: Library folder.

    Returns:
        The key of every name on the blacklist.
    """
    return frozenset(name_key(name) for name in read_blacklist(library))


def find_files(library: Path, words: list[str]) -> list[Path]:
    """Finds the audio files whose name holds every one of the words.

    Only whole words count, so `dub` does not fit a file of Dubfire.

    Args:
        library: Library folder.
        words: Words of an artist or a title.

    Returns:
        The files of every folder that fit, empty when no word holds a letter or digit.
    """
    asked = name_words(" ".join(words))
    if not asked:
        return []
    return [
        path
        for folder in library_folders(library)
        for path in audio_files(folder)
        if asked <= name_words(path.stem)
    ]


def add_to_blacklist(library: Path, names: list[str]) -> list[str]:
    """Writes names to the blacklist.

    Args:
        library: Library folder.
        names: Track names as `Artists - Title`.

    Returns:
        The names that were not on the list yet.
    """
    known = set(blocked_keys(library))
    added = []
    for name in names:
        key = name_key(name)
        if key and key not in known:
            known.add(key)
            added.append(" ".join(name.split()))
    if added:
        path = library / BLACKLIST_FILE
        before = path.read_text(encoding="utf-8") if path.is_file() else ""
        if before and not before.endswith("\n"):
            before += "\n"
        path.write_text(before + "".join(f"{name}\n" for name in added), encoding="utf-8")
    return added


def sweep_blacklist(library: Path, stamp: str, only: str | None = None, dry_run: bool = False) -> Sweep:
    """Sets aside every file whose track is on the blacklist.

    Every folder of the library is swept, linked to a playlist or not.

    Args:
        library: Library folder.
        stamp: Time of the run, part of the name of the folder the files go to.
        only: Name of the single folder to sweep, None for all.
        dry_run: Whether to only report.

    Returns:
        The files that went, or that would go, and why the sweep stopped when a file could not be moved.
    """
    blocked = blocked_keys(library)
    sweep = Sweep()
    if not blocked:
        return sweep
    removed_to = removed_root(library) / f"blacklist {stamp}"
    for folder in library_folders(library):
        if only is not None and folder.name != only:
            continue
        banned = [path for path in audio_files(folder) if name_key(path.stem) in blocked]
        if not banned:
            continue
        if dry_run:
            sweep.files.extend((folder.name, path.name) for path in banned)
            continue
        try:
            (removed_to / folder.name).mkdir(parents=True)
            for path in banned:
                shutil.move(str(path), removed_to / folder.name / path.name)
                sweep.files.append((folder.name, path.name))
                sweep.moved_to = removed_to
        except OSError as error:
            sweep.error = (
                f"Could not move the blacklisted files of {folder.name} to {removed_to / folder.name} "
                f"({error.strerror}), so the sweep stopped there."
            )
            break
    return sweep


def _twin(path: Path, tracks: list[SpotifyTrack]) -> SpotifyTrack | None:
    """Finds a track whose name is close to a file name.

    Args:
        path: File that matched no track exactly.
        tracks: Playlist tracks without a file.

    Returns:
        The closest track when it is close enough, else None.
    """
    key = name_key(path.stem)
    scored = [(max(fuzz.ratio(key, other) for other in track_keys(track)), track) for track in tracks]
    close = [pair for pair in scored if pair[0] >= NEAR_NAME]
    return max(close, key=lambda pair: pair[0])[1] if close else None


def plan_folder(files: list[Path], tracks: list[SpotifyTrack]) -> FolderPlan:
    """Sorts the files of a folder into kept and removed.

    A file is removed only when its name is neither the name of a playlist
    track nor close to the name of a track that has no file.

    Args:
        files: Audio files in the folder.
        tracks: Tracks of the playlist.

    Returns:
        The plan.
    """
    wanted = {key: track for track in tracks for key in track_keys(track)}
    plan = FolderPlan()
    strangers = []
    found = set()
    for path in files:
        track = wanted.get(name_key(path.stem))
        if track is None:
            strangers.append(path)
            continue
        plan.keep.append(path)
        found.add(track.id)
    absent = list({track.id: track for track in tracks if track.id not in found}.values())
    for path in strangers:
        twin = _twin(path, absent)
        if twin is None:
            plan.remove.append(path)
        else:
            plan.unsure.append((path, twin))
    close = {track.id for _, track in plan.unsure}
    plan.missing = [track for track in absent if track.id not in close]
    return plan


def removed_root(library: Path) -> Path:
    """Picks where removed files go.

    Args:
        library: Library folder.

    Returns:
        The Trash on a Mac, else a hidden folder inside the library.
    """
    trash = Path.home() / ".Trash"
    try:
        on_mac = sys.platform == "darwin" and trash.is_dir()
    except OSError:
        on_mac = False
    return trash if on_mac else library / REMOVED_DIR


def mirror_folder(
    folder: Path,
    tracks: list[SpotifyTrack],
    removed_to: Path,
    dry_run: bool = False,
    force: bool = False,
    blocked: frozenset[str] = frozenset(),
) -> FolderResult:
    """Sets aside the files of a folder whose track left the playlist.

    A folder that would lose all or most of its files is left alone unless
    forced, since that looks like a link to the wrong playlist. A folder for
    the removed files that cannot be made, or that is already there, also
    leaves the folder alone. A track on the blacklist counts as not in the
    playlist, and its file is left to the blacklist sweep.

    Args:
        folder: Playlist folder.
        tracks: Tracks of the playlist.
        removed_to: Folder the removed files move to. It must not exist yet.
        dry_run: Whether to only report.
        force: Whether to remove even when most files would go.
        blocked: Keys of the tracks on the blacklist.

    Returns:
        What was done.
    """
    files = [path for path in audio_files(folder) if name_key(path.stem) not in blocked]
    banned = [track for track in tracks if track_keys(track) & blocked]
    plan = plan_folder(files, [track for track in tracks if not track_keys(track) & blocked])
    result = FolderResult(
        folder=folder.name,
        tracks=len(tracks),
        files=len(files),
        unsure=[(path.name, track_title(track)) for path, track in plan.unsure],
        missing=[track_title(track) for track in plan.missing],
        blocked=[track_title(track) for track in banned],
    )
    most = len(plan.remove) > max(len(files) * MOST, FEW_FILES)
    if plan.remove and (most or len(plan.remove) == len(files)) and not force:
        result.skipped = (
            f"{len(plan.remove)} of {len(files)} files are not in the playlist. That looks like "
            "a link to the wrong playlist, so nothing was removed. Pass --force if it is right."
        )
        return result
    result.removed = [path.name for path in plan.remove]
    if dry_run or not plan.remove:
        return result
    try:
        removed_to.mkdir(parents=True)
    except OSError as error:
        result.removed = []
        result.skipped = f"Could not make {removed_to} ({error.strerror}), so nothing was removed."
        return result
    for path in plan.remove:
        shutil.move(str(path), removed_to / path.name)
    result.moved_to = removed_to
    return result


def mirror_library(
    client: PlaylistReader,
    library: Path,
    stamp: str,
    only: str | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> list[FolderResult]:
    """Brings every linked folder of a library in step with Spotify.

    Args:
        client: Spotify client.
        library: Library folder.
        stamp: Time of the run, part of the name of the folder removed files go to.
        only: Name of the single folder to mirror, None for all.
        dry_run: Whether to only report.
        force: Whether to remove even when most files of a folder would go.

    Returns:
        One result per linked folder.

    Raises:
        MirrorError: When the links cannot be read or name no such folder.
    """
    links = read_links(library)
    if only is not None:
        links = [link for link in links if link.folder == only]
        if not links:
            raise MirrorError(f"{LINKS_FILE} has no line for the folder '{only}'.")
    root = removed_root(library)
    blocked = blocked_keys(library)
    results = []
    for link in links:
        try:
            tracks = client.get_playlist_tracks(link.playlist_id, with_local=True)
        except SpotifyException as error:
            reason = f"Spotify did not return the playlist ({error.http_status}), so nothing was touched."
            results.append(FolderResult(folder=link.folder, skipped=reason))
            continue
        results.append(
            mirror_folder(library / link.folder, tracks, root / f"{link.folder} {stamp}", dry_run, force, blocked)
        )
    return results


def unlinked_folders(library: Path, playlists: list[SpotifyPlaylist]) -> list[tuple[str, SpotifyPlaylist | None]]:
    """Lists the folders no line links, with the playlist each seems to follow.

    Args:
        library: Library folder.
        playlists: Playlists of the account.

    Returns:
        Folder name and the one playlist whose name gives that folder name,
        None when no playlist or more than one does.
    """
    linked = {link.folder for link in read_links(library)}
    by_folder: dict[str, list[SpotifyPlaylist]] = {}
    for playlist in playlists:
        by_folder.setdefault(folder_name(playlist.name), []).append(playlist)
    found = []
    for path in library_folders(library):
        if path.name in linked:
            continue
        candidates = by_folder.get(path.name, [])
        found.append((path.name, candidates[0] if len(candidates) == 1 else None))
    return found
