"""Command-line interface for song-automations."""

import logging
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from song_automations import __version__
from song_automations.clients.deezer import DeezerClient
from song_automations.clients.discogs import DiscogsClient
from song_automations.clients.http import RateLimitError
from song_automations.clients.soundcloud import SoundCloudClient
from song_automations.clients.spotify import SpotifyClient
from song_automations.config import Settings, get_settings
from song_automations.errors import (
    RateLimitedError,
    ReauthRequiredError,
    SearchBudgetExhaustedError,
    WritesRefusedError,
)
from song_automations.logging import setup_logging
from song_automations.matching.isrc import IsrcFinder
from song_automations.matching.matcher import Tier
from song_automations.matching.resolver import SpotifySearcher
from song_automations.mirror import (
    BLACKLIST_FILE,
    LINKS_FILE,
    FolderResult,
    MirrorError,
    Sweep,
    add_to_blacklist,
    find_files,
    mirror_library,
    name_key,
    read_blacklist,
    sweep_blacklist,
    unlinked_folders,
)
from song_automations.notify import notify_attention
from song_automations.reports.audit import DISAGREEMENTS_NAME, run_audit
from song_automations.reports.matches import write_match_report
from song_automations.reports.missing import generate_missing_report
from song_automations.schedule import schedule_app
from song_automations.setlist.sync import SetlistResult, is_mixed_cut, sync_setlist
from song_automations.setlist.tracklist import (
    SetlistError,
    fetch_music_list,
    parse_tracklist,
    read_source,
)
from song_automations.snapshots import (
    RestoreStep,
    RestoreStoppedError,
    SnapshotError,
    SnapshotStore,
    apply_restore,
    change_lines,
    list_runs,
    load_run,
    plan_restores,
    restore_hint,
    select_snapshots,
    shared_run,
    shared_targets,
)
from song_automations.state.bundle import StateBundleError, export_state, import_state
from song_automations.state.tracker import StateTracker
from song_automations.sync.engine import OperationType, SyncEngine, SyncResult
from song_automations.tags import TagFix, fill_library
from song_automations.want.sync import sync_want_playlist

app = typer.Typer(
    name="song-automations",
    help="Sync Discogs collection folders to Spotify and SoundCloud playlists.",
    no_args_is_help=True,
)
sync_app = typer.Typer(help="Sync playlists to music platforms.")
report_app = typer.Typer(help="Generate reports.")
want_app = typer.Typer(help="Turn the Want playlist into Discogs wantlist entries.")
app.add_typer(sync_app, name="sync")
app.add_typer(report_app, name="report")
app.add_typer(want_app, name="want")
app.add_typer(schedule_app, name="schedule")
state_app = typer.Typer(help="Carry what the tool remembers to another machine.")
app.add_typer(state_app, name="state")

console = Console()
logger = logging.getLogger(__name__)

PLATFORM_LABELS = {"spotify": "Spotify", "soundcloud": "SoundCloud"}
RUN_STOPPING_ERRORS = (
    RateLimitedError,
    ReauthRequiredError,
    SearchBudgetExhaustedError,
    WritesRefusedError,
    RateLimitError,
    typer.Exit,
    typer.Abort,
)
_cli_overrides: dict[str, bool] = {}


def _init_settings(min_confidence: float | None = None) -> Settings:
    """Initialize settings with optional overrides.

    Args:
        min_confidence: Ignored, matching no longer uses a threshold.

    Returns:
        Configured Settings instance.
    """
    settings = get_settings()
    settings.ensure_directories()
    setup_logging(level=settings.log_level, log_file=settings.log_path)

    if _cli_overrides.get("unattended"):
        settings.unattended = True

    return settings


def _alert_owner(settings: Settings | None, error: Exception) -> None:
    """Posts a desktop notification when an unattended run needs its owner.

    Args:
        settings: Settings of the run, None when the command is always attended.
        error: What stopped the run.
    """
    if settings is not None and settings.unattended:
        notify_attention(error)


def _run_sync(
    settings: Settings,
    platform: str,
    folder_names: list[str] | None,
    exclude_wantlist: bool,
    dry_run: bool,
    force_rematch: bool = False,
    force_rematch_all: bool = False,
) -> SyncResult:
    """Execute sync for a platform.

    Args:
        settings: Application settings.
        platform: Target platform (spotify or soundcloud).
        folder_names: Optional folder filter.
        exclude_wantlist: Whether to exclude wantlist.
        dry_run: If True, don't make changes.
        force_rematch: If True, clear unreviewed match cache before syncing.
        force_rematch_all: If True, clear ALL matches including reviewed ones.

    Returns:
        SyncResult with operation details.
    """
    discogs_client = DiscogsClient(settings)
    state_tracker = StateTracker(settings.db_path)
    state_tracker.purge_search_cache()

    if force_rematch_all:
        count = state_tracker.clear_matched_tracks(platform, preserve_reviewed=False)
        console.print(f"[yellow]Cleared ALL {count} cached matches for {platform} (including reviewed)[/yellow]\n")
    elif force_rematch:
        count = state_tracker.clear_matched_tracks(platform, preserve_reviewed=True)
        console.print(f"[yellow]Cleared {count} unreviewed matches for {platform} (reviewed tracks preserved)[/yellow]\n")

    finder = IsrcFinder(DeezerClient(), state_tracker)
    engine = SyncEngine(settings, discogs_client, state_tracker, console, isrc_finder=finder)

    if platform == "spotify":
        client = SpotifyClient(settings)
        _run_want_step(settings, client, platform, discogs_client, state_tracker, dry_run)
        return engine.sync_to_spotify(
            playlist_client=client,
            include_wantlist=not exclude_wantlist,
            folder_names=folder_names,
            dry_run=dry_run,
        )
    else:
        client = SoundCloudClient(settings)
        _run_want_step(settings, client, platform, discogs_client, state_tracker, dry_run)
        return engine.sync_to_soundcloud(
            playlist_client=client,
            include_wantlist=not exclude_wantlist,
            folder_names=folder_names,
            dry_run=dry_run,
        )


def _run_want(settings, client, platform, discogs_client, state_tracker, dry_run) -> None:
    """Processes the Want playlist of a platform and prints what happened.

    Args:
        settings: Application settings.
        client: Platform client.
        platform: Platform name.
        discogs_client: Discogs client.
        state_tracker: State tracker.
        dry_run: If True, change nothing.
    """
    result = sync_want_playlist(
        client, platform, discogs_client, state_tracker, settings.want_playlist_name, dry_run
    )
    for label in result.added:
        console.print(f"[green]Added to wantlist:[/green] {label}")
    for label in result.already_wanted:
        console.print(f"[dim]Already on wantlist:[/dim] {label}")
    for label in result.not_found:
        console.print(f"[yellow]No vinyl found on Discogs:[/yellow] {label}")


def _run_want_step(settings, client, platform, discogs_client, state_tracker, dry_run) -> None:
    """Processes the Want playlist before a folder sync without letting it stop the sync.

    An expired login, a rate limit and a used-up search budget would stop the
    folder sync too, so they are passed on. Anything else, such as Discogs
    answering with a server error, only costs this run its Want step.

    Args:
        settings: Application settings.
        client: Platform client.
        platform: Platform name.
        discogs_client: Discogs client.
        state_tracker: State tracker.
        dry_run: If True, change nothing.

    Raises:
        RateLimitedError: When the platform refuses requests for a long time.
        ReauthRequiredError: When the platform login needs the browser again.
        SearchBudgetExhaustedError: When the run used all its searches.
        RateLimitError: When SoundCloud refuses requests.
    """
    try:
        _run_want(settings, client, platform, discogs_client, state_tracker, dry_run)
    except RUN_STOPPING_ERRORS:
        raise
    except Exception as error:
        logger.info("Want step failed for %s", platform, exc_info=True)
        detail = str(error) or type(error).__name__
        console.print(
            f"[yellow]Skipped the Want playlist this run ({detail}). "
            "The folder sync continues and the Want playlist is tried again next time.[/yellow]"
        )


@contextmanager
def _friendly_errors(settings: Settings | None = None) -> Iterator[None]:
    """Turns limits and expired logins into a plain message and an exit code.

    A used-up search budget is a normal stop and exits with 0. A rate limit or
    a login that needs the browser exits with 2. A playlist snapshot that could
    not be saved exits with 1, and that playlist was left unchanged. An
    unattended run also posts a desktop notification about any of the last two.

    Args:
        settings: Settings of the run, None when nobody has to be notified.

    Yields:
        Nothing, the guarded work runs inside the with block.

    Raises:
        typer.Exit: When the platform refuses the run.
    """
    try:
        yield
    except SearchBudgetExhaustedError as error:
        console.print(f"[yellow]{error}[/yellow]")
        raise typer.Exit(0) from error
    except (RateLimitedError, ReauthRequiredError) as error:
        console.print(f"[red]{error}[/red]")
        _alert_owner(settings, error)
        raise typer.Exit(2) from error
    except RateLimitError as error:
        limited = RateLimitedError("SoundCloud", error.retry_after)
        console.print(f"[red]{limited}[/red]")
        _alert_owner(settings, limited)
        raise typer.Exit(2) from error
    except WritesRefusedError as error:
        console.print(f"[yellow]{escape(str(error))}[/yellow]")
        raise typer.Exit(1) from error
    except SnapshotError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        _alert_owner(settings, error)
        raise typer.Exit(1) from error


def _targets(platform: str) -> list[str]:
    """Lists the platforms a command was asked to work on.

    Args:
        platform: spotify, soundcloud or all.

    Returns:
        Platform names, Spotify first.

    Raises:
        typer.Exit: When the platform is not one of the three choices.
    """
    if platform == "all":
        return list(PLATFORM_LABELS)
    if platform in PLATFORM_LABELS:
        return [platform]
    console.print(f"[red]Error:[/red] Unknown platform '{platform}'. Use spotify, soundcloud or all.")
    raise typer.Exit(1)


def _make_client(settings: Settings, platform: str) -> SpotifyClient | SoundCloudClient:
    """Builds the client of a platform.

    Args:
        settings: Application settings.
        platform: spotify or soundcloud.

    Returns:
        The platform client.
    """
    return SpotifyClient(settings) if platform == "spotify" else SoundCloudClient(settings)


@want_app.command("sync")
def want_sync(
    platform: Annotated[
        str,
        typer.Option("--platform", "-p", help="spotify, soundcloud or all."),
    ] = "all",
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would be added without adding it."),
    ] = False,
) -> None:
    """Put the vinyl of new tracks in the Want playlist on the Discogs wantlist."""
    targets = _targets(platform)
    settings = _init_settings()
    discogs_client = DiscogsClient(settings)
    state_tracker = StateTracker(settings.db_path)
    exit_code = 0
    for target in targets:
        try:
            with _friendly_errors(settings):
                client = _make_client(settings, target)
                _run_want(settings, client, target, discogs_client, state_tracker, dry_run)
        except typer.Exit as stop:
            exit_code = max(exit_code, stop.exit_code)
    if exit_code:
        raise typer.Exit(exit_code)


SETLIST_NAME_LIMIT = 100
SETLIST_NOTES = {Tier.ORIGINAL: "original mix", Tier.OTHER_MIX: "another mix"}


def _setlist_table(result: SetlistResult) -> Table:
    """Lays out what was found for each track of a set.

    Args:
        result: Result of the run.

    Returns:
        The table.
    """
    table = Table(title=escape(result.playlist_name))
    for heading in ("#", "At", "In the set", "On Spotify", "Note"):
        table.add_column(heading)
    for number, row in enumerate(result.rows, start=1):
        at = row.track.starts_at
        when = "" if at is None else f"{at // 3600}:{at % 3600 // 60:02d}:{at % 60:02d}"
        if row.match is None:
            found, note = "[dim]not found[/dim]", ""
        else:
            artists = ", ".join(row.match.reading.artists)
            found = escape(f"{artists} - {row.match.candidate.raw_title}".strip(" -"))
            notes = ["already in the list"] if row.repeat else []
            notes += [SETLIST_NOTES[row.match.tier]] if row.match.tier in SETLIST_NOTES else []
            notes += ["cut from a DJ mix"] if is_mixed_cut(row.match) else []
            note = ", ".join(notes)
        table.add_row(str(number), when, escape(f"{row.track.artist} - {row.track.title}"), found, note)
    return table


@app.command("setlist")
def setlist(
    source: Annotated[
        str,
        typer.Argument(help="Link to a video of a DJ set, or a text file holding a tracklist."),
    ],
    name: Annotated[
        str | None,
        typer.Option("--name", help="Playlist name. The default is the video title after the prefix."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would be added without adding it."),
    ] = False,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="Make an existing playlist hold exactly this set, in set order. What it held is saved first.",
        ),
    ] = False,
) -> None:
    """Make a Spotify playlist from the tracklist of a DJ set video."""
    settings = _init_settings()
    try:
        video = read_source(source)
    except SetlistError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    tracks = parse_tracklist(video.description, video.chapters, every_line=video.from_file)
    recognised = not tracks and bool(video.video_id)
    if recognised:
        tracks = fetch_music_list(video.video_id)
    if not tracks:
        console.print(
            "[yellow]No tracklist found in the description, the chapters or the music YouTube "
            "lists for the video. Copy the tracklist into a text file, one 'Artist - Title' per "
            "line, and pass the file instead.[/yellow]"
        )
        raise typer.Exit(1)
    if recognised:
        console.print(
            f"[yellow]No written tracklist. Using the {len(tracks)} songs YouTube recognised in "
            "the video, which can miss tracks and are not in set order.[/yellow]"
        )
    playlist_name = (name or f"{settings.setlist_playlist_prefix}{video.title}")[:SETLIST_NAME_LIMIT]
    description = f"Tracklist of {video.url}" if video.url else "Made from a tracklist"
    with _friendly_errors(settings):
        client = SpotifyClient(settings)
        searcher = SpotifySearcher(client, StateTracker(settings.db_path))
        snapshots = SnapshotStore(settings.snapshots_dir, runs_kept=settings.snapshot_runs_kept)
        result = sync_setlist(
            client, searcher, tracks, playlist_name, description, dry_run, recognised, replace, snapshots
        )
    console.print(_setlist_table(result))
    found = sum(row.match is not None for row in result.rows)
    console.print(f"{found} of {len(result.rows)} tracks found on Spotify.")
    if not found:
        return
    verb = "would be added to" if dry_run else "added to"
    kind = "the new playlist" if result.created else "the playlist"
    console.print(
        f"{result.added} {verb} {kind} '{escape(result.playlist_name)}', "
        f"{result.present} already there."
    )
    if replace and not result.created:
        taken = "would be taken out" if dry_run else "taken out"
        console.print(f"{result.removed} {taken}, and the playlist follows the order of the set.")
    hint = snapshots.hint
    if hint:
        console.print(hint)


def _mirror_table(results: list[FolderResult], dry_run: bool) -> Table:
    """Builds the table of what the mirror did to each folder.

    Args:
        results: One result per linked folder.
        dry_run: Whether nothing was moved.

    Returns:
        The table.
    """
    table = Table(title="Local folders against Spotify")
    table.add_column("Folder")
    table.add_column("On Spotify", justify="right")
    table.add_column("Files", justify="right")
    table.add_column("Would remove" if dry_run else "Removed", justify="right")
    table.add_column("No file yet", justify="right")
    for result in results:
        table.add_row(
            escape(result.folder),
            str(result.tracks),
            str(result.files),
            "skipped" if result.skipped else str(len(result.removed)),
            str(len(result.missing)),
        )
    return table


def _print_mirror_details(result: FolderResult, dry_run: bool) -> None:
    """Prints the files and tracks behind one row of the mirror table.

    Args:
        result: Result of one folder.
        dry_run: Whether nothing was moved.
    """
    if not (result.skipped or result.removed or result.unsure or result.missing or result.blocked):
        return
    console.print(f"\n[bold]{escape(result.folder)}[/bold]")
    if result.skipped:
        console.print(f"  [yellow]{escape(result.skipped)}[/yellow]")
    if result.removed:
        console.print("  Not in the playlist, would be removed:" if dry_run else "  Removed, no longer in the playlist:")
        for name in result.removed:
            console.print(f"    {escape(name)}")
    if result.moved_to:
        console.print(f"  They are in {escape(str(result.moved_to))}")
    for name, title in result.unsure:
        console.print(f"  [yellow]Kept {escape(name)}: the name is close to {escape(title)}, which has no file.[/yellow]")
    if result.missing:
        console.print("  In the playlist, no file yet:")
        for title in result.missing:
            console.print(f"    {escape(title)}")
    if result.blocked:
        console.print("  On the blacklist, still in the playlist:")
        for title in result.blocked:
            console.print(f"    {escape(title)}")


def _print_sweep(sweep: Sweep, dry_run: bool) -> None:
    """Prints the files the blacklist took out.

    Args:
        sweep: Files that went, or that would go.
        dry_run: Whether nothing was moved.
    """
    if sweep.files:
        console.print("\nOn the blacklist, would be removed:" if dry_run else "\nRemoved, on the blacklist:")
    for folder, name in sweep.files:
        console.print(f"  {escape(folder)}/{escape(name)}", soft_wrap=True)
    if sweep.moved_to:
        console.print(f"They are in {escape(str(sweep.moved_to))}", soft_wrap=True)
    if sweep.error:
        console.print(f"[red]{escape(sweep.error)}[/red]", soft_wrap=True)


def _print_tag_fixes(fixes: list[TagFix], dry_run: bool) -> None:
    """Prints how many files had tags filled in, per folder, and the files left alone.

    Args:
        fixes: One entry per file that was filled in or could not be.
        dry_run: Whether nothing was written.
    """
    counts = Counter(fix.folder for fix in fixes if fix.fields)
    if counts:
        said = "Tags would be filled in for" if dry_run else "Tags filled in for"
        folders = ", ".join(f"{escape(folder)} ({count})" for folder, count in counts.items())
        console.print(f"\n{said} {sum(counts.values())} files: {folders}", soft_wrap=True)
    if counts and not dry_run:
        console.print("Rekordbox keeps what it read at import: select the tracks there, right-click and choose Reload Tags.")
    for fix in fixes:
        if fix.error:
            console.print(f"[yellow]Tags of {escape(fix.folder)}/{escape(fix.name)} left alone: {escape(fix.error)}[/yellow]", soft_wrap=True)


@app.command("mirror")
def mirror(
    library: Annotated[
        Path | None,
        typer.Argument(help="Folder with one folder per playlist and a playlists.tsv. Default: LOCAL_LIBRARY_DIR."),
    ] = None,
    only: Annotated[
        str | None,
        typer.Option("--only", help="Mirror just this folder."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would be removed without moving anything."),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Remove even when most files of a folder are not in its playlist."),
    ] = False,
) -> None:
    """Remove local files whose track left the Spotify playlist their folder follows."""
    settings = _init_settings()
    library = library or settings.local_library_dir
    if library is None:
        console.print("[red]Pass the library folder or set LOCAL_LIBRARY_DIR.[/red]")
        raise typer.Exit(1)
    stamp = datetime.now().strftime("%Y-%m-%d %H%M%S")
    with _friendly_errors(settings):
        client = SpotifyClient(settings)
        try:
            results = mirror_library(client, library.expanduser(), stamp, only, dry_run, force)
            sweep = sweep_blacklist(library.expanduser(), stamp, only, dry_run)
            fixes = fill_library(library.expanduser(), only, dry_run)
            loose = unlinked_folders(library.expanduser(), client.get_user_playlists())
        except MirrorError as error:
            console.print(f"[red]{escape(str(error))}[/red]")
            raise typer.Exit(1) from error
    console.print(_mirror_table(results, dry_run))
    for result in results:
        _print_mirror_details(result, dry_run)
    _print_sweep(sweep, dry_run)
    _print_tag_fixes(fixes, dry_run)
    if not loose:
        return
    console.print(f"\nFolders without a line in {LINKS_FILE}, left alone but for the blacklist: {escape(', '.join(name for name, _ in loose))}")
    known = [(name, playlist) for name, playlist in loose if playlist is not None]
    if known:
        console.print("These carry the name of one of your playlists. Add the line to have the folder follow it:")
    for name, playlist in known:
        console.print(f"  {escape(name)}\thttps://open.spotify.com/playlist/{playlist.id}", soft_wrap=True)


@app.command("blacklist")
def blacklist(
    words: Annotated[
        list[str] | None,
        typer.Argument(help="Whole words that pick one track, or its full name as 'Artists - Title'. Without words the list is shown."),
    ] = None,
    library: Annotated[
        Path | None,
        typer.Option("--library", help="Folder with one folder per playlist. Default: LOCAL_LIBRARY_DIR."),
    ] = None,
) -> None:
    """Keep a track out of every local folder, whatever its playlists say."""
    settings = _init_settings()
    library = library or settings.local_library_dir
    if library is None or not library.expanduser().is_dir():
        console.print("[red]Pass --library with the library folder or set LOCAL_LIBRARY_DIR.[/red]")
        raise typer.Exit(1)
    library = library.expanduser()
    if not words:
        names = read_blacklist(library)
        console.print(f"{len(names)} on the blacklist in {escape(str(library / BLACKLIST_FILE))}", soft_wrap=True)
        for name in names:
            console.print(f"  {escape(name)}", soft_wrap=True)
        return
    names = list({name_key(found.stem): found.stem for found in find_files(library, words)}.values())
    typed = " ".join(words)
    if not names and " - " in typed and name_key(typed):
        names = [typed]
    if not names:
        console.print(
            "[red]No file in the library has all of these words. To keep out a track that has no file, "
            "give its full name as 'Artists - Title'.[/red]"
        )
        raise typer.Exit(1)
    if len(names) > 1:
        console.print(f"[red]These words fit {len(names)} tracks, so nothing was done. Add words until only the one you mean is left:[/red]")
        for name in sorted(names):
            console.print(f"  {escape(name)}", soft_wrap=True)
        raise typer.Exit(1)
    added = add_to_blacklist(library, names)
    for name in names:
        said = "Added to the blacklist" if " ".join(name.split()) in added else "Already on the blacklist"
        console.print(f"{said}: {escape(name)}", soft_wrap=True)
    sweep = sweep_blacklist(library, datetime.now().strftime("%Y-%m-%d %H%M%S"))
    _print_sweep(sweep, dry_run=False)
    if sweep.error:
        raise typer.Exit(1)


@app.command("tags")
def tags(
    library: Annotated[
        Path | None,
        typer.Argument(help="Folder with one folder per playlist. Default: LOCAL_LIBRARY_DIR."),
    ] = None,
    only: Annotated[
        str | None,
        typer.Option("--only", help="Go through just this folder."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would be filled in without writing anything."),
    ] = False,
) -> None:
    """Fill in the title, artist, album and genre that Rekordbox cannot see in a file."""
    settings = _init_settings()
    library = library or settings.local_library_dir
    if library is None or not library.expanduser().is_dir():
        console.print("[red]Pass the library folder or set LOCAL_LIBRARY_DIR.[/red]")
        raise typer.Exit(1)
    fixes = fill_library(library.expanduser(), only, dry_run)
    _print_tag_fixes(fixes, dry_run)
    if not fixes:
        console.print("Nothing to fill in.")


@app.command("login")
def login(
    platform: Annotated[
        str,
        typer.Argument(help="spotify, soundcloud or all."),
    ] = "all",
) -> None:
    """Open each platform's approval page in the browser and wait for the approval."""
    targets = _targets(platform)
    settings = _init_settings()
    minutes = max(1, round(settings.login_wait_seconds / 60))
    exit_code = 0
    for target in targets:
        label = PLATFORM_LABELS[target]
        client_id = getattr(settings, f"{target}_client_id")
        client_secret = getattr(settings, f"{target}_client_secret")
        if not client_id or not client_secret:
            console.print(
                f"[red]Error:[/red] {target.upper()}_CLIENT_ID and {target.upper()}_CLIENT_SECRET not set."
            )
            exit_code = max(exit_code, 1)
            continue
        console.print(
            f"Opening the {label} approval page in your browser. "
            f"Waiting up to {minutes} minute{'s' if minutes != 1 else ''} for the approval..."
        )
        try:
            with _friendly_errors():
                _make_client(settings, target).login()
        except typer.Exit as stop:
            exit_code = max(exit_code, stop.exit_code)
            continue
        console.print(f"[green]{label} login approved and saved.[/green]")
    if exit_code:
        raise typer.Exit(exit_code)


def _guarded_sync(settings: Settings, *args, **kwargs) -> SyncResult:
    """Runs a sync and turns limits and expired logins into a plain message.

    The settings are named, so the owner of an unattended run is told about a
    stop however the caller passes them.

    Args:
        settings: Settings of the run, which also say whether to notify the owner.
        *args: Passed to _run_sync after the settings.
        **kwargs: Passed to _run_sync.

    Returns:
        SyncResult with operation details.

    Raises:
        typer.Exit: When the platform refuses the run.
    """
    with _friendly_errors(settings):
        return _run_sync(settings, *args, **kwargs)


def version_callback(value: bool) -> None:
    """Show version and exit."""
    if value:
        console.print(f"song-automations version {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            "-v",
            help="Show version and exit.",
            callback=version_callback,
            is_eager=True,
        ),
    ] = None,
    unattended: Annotated[
        bool,
        typer.Option(
            "--unattended",
            help="Never open a browser or wait for one. Stop with a message when a login is needed.",
        ),
    ] = False,
) -> None:
    """Song Automations - Sync Discogs folders to playlists."""
    _cli_overrides["unattended"] = unattended
    if unattended:
        console.print(f"[dim]Unattended run started {datetime.now():%Y-%m-%d %H:%M}[/dim]")


@sync_app.command("spotify")
def sync_spotify(
    folders: Annotated[
        str | None,
        typer.Option(
            "--folders",
            "-f",
            help="Comma-separated list of folder names to sync.",
        ),
    ] = None,
    exclude_wantlist: Annotated[
        bool,
        typer.Option(
            "--exclude-wantlist",
            help="Exclude wantlist from sync.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            "-n",
            help="Show what would be done without making changes.",
        ),
    ] = False,
    min_confidence: Annotated[
        float | None,
        typer.Option(
            "--min-confidence",
            help="Ignored. Matching now uses fixed checks instead of a score.",
            hidden=True,
        ),
    ] = None,
    force_rematch: Annotated[
        bool,
        typer.Option(
            "--force-rematch",
            help="Re-search unreviewed tracks (preserves approved/rejected).",
        ),
    ] = False,
    force_rematch_all: Annotated[
        bool,
        typer.Option(
            "--force-rematch-all",
            help="Re-search ALL tracks including reviewed ones.",
        ),
    ] = False,
) -> None:
    """Sync Discogs folders to Spotify playlists."""
    settings = _init_settings(min_confidence)

    if not settings.discogs_user_token:
        console.print("[red]Error:[/red] DISCOGS_USER_TOKEN not set in environment.")
        raise typer.Exit(1)

    if not settings.spotify_client_id or not settings.spotify_client_secret:
        console.print(
            "[red]Error:[/red] SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET not set."
        )
        raise typer.Exit(1)

    folder_names = [f.strip() for f in folders.split(",")] if folders else None

    console.print("[bold]Syncing to Spotify...[/bold]")
    if dry_run:
        console.print("[yellow]DRY RUN - No changes will be made[/yellow]\n")

    result = _guarded_sync(settings, "spotify", folder_names, exclude_wantlist, dry_run, force_rematch, force_rematch_all)
    _print_sync_result(result, dry_run)


@sync_app.command("soundcloud")
def sync_soundcloud(
    folders: Annotated[
        str | None,
        typer.Option(
            "--folders",
            "-f",
            help="Comma-separated list of folder names to sync.",
        ),
    ] = None,
    exclude_wantlist: Annotated[
        bool,
        typer.Option(
            "--exclude-wantlist",
            help="Exclude wantlist from sync.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            "-n",
            help="Show what would be done without making changes.",
        ),
    ] = False,
    min_confidence: Annotated[
        float | None,
        typer.Option(
            "--min-confidence",
            help="Ignored. Matching now uses fixed checks instead of a score.",
            hidden=True,
        ),
    ] = None,
    force_rematch: Annotated[
        bool,
        typer.Option(
            "--force-rematch",
            help="Re-search unreviewed tracks (preserves approved/rejected).",
        ),
    ] = False,
    force_rematch_all: Annotated[
        bool,
        typer.Option(
            "--force-rematch-all",
            help="Re-search ALL tracks including reviewed ones.",
        ),
    ] = False,
) -> None:
    """Sync Discogs folders to SoundCloud playlists."""
    settings = _init_settings(min_confidence)

    if not settings.discogs_user_token:
        console.print("[red]Error:[/red] DISCOGS_USER_TOKEN not set in environment.")
        raise typer.Exit(1)

    if not settings.soundcloud_client_id or not settings.soundcloud_client_secret:
        console.print(
            "[red]Error:[/red] SOUNDCLOUD_CLIENT_ID and SOUNDCLOUD_CLIENT_SECRET not set."
        )
        raise typer.Exit(1)

    folder_names = [f.strip() for f in folders.split(",")] if folders else None

    console.print("[bold]Syncing to SoundCloud...[/bold]")
    if dry_run:
        console.print("[yellow]DRY RUN - No changes will be made[/yellow]\n")

    result = _guarded_sync(settings, "soundcloud", folder_names, exclude_wantlist, dry_run, force_rematch, force_rematch_all)
    _print_sync_result(result, dry_run)


@sync_app.command("all")
def sync_all(
    folders: Annotated[
        str | None,
        typer.Option(
            "--folders",
            "-f",
            help="Comma-separated list of folder names to sync.",
        ),
    ] = None,
    exclude_wantlist: Annotated[
        bool,
        typer.Option(
            "--exclude-wantlist",
            help="Exclude wantlist from sync.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            "-n",
            help="Show what would be done without making changes.",
        ),
    ] = False,
    force_rematch: Annotated[
        bool,
        typer.Option(
            "--force-rematch",
            help="Re-search unreviewed tracks (preserves approved/rejected).",
        ),
    ] = False,
    force_rematch_all: Annotated[
        bool,
        typer.Option(
            "--force-rematch-all",
            help="Re-search ALL tracks including reviewed ones.",
        ),
    ] = False,
) -> None:
    """Sync Discogs folders to both Spotify and SoundCloud."""
    console.print("[bold]Syncing to all platforms...[/bold]\n")

    exit_code = 0
    with shared_run():
        for name, command in (("Spotify", sync_spotify), ("SoundCloud", sync_soundcloud)):
            console.print(f"\n[bold cyan]--- {name} ---[/bold cyan]")
            try:
                command(
                    folders=folders,
                    exclude_wantlist=exclude_wantlist,
                    dry_run=dry_run,
                    min_confidence=None,
                    force_rematch=force_rematch,
                    force_rematch_all=force_rematch_all,
                )
            except typer.Exit as stop:
                exit_code = max(exit_code, stop.exit_code)
    if exit_code:
        raise typer.Exit(exit_code)


@app.command("status")
def status() -> None:
    """Show current folder-to-playlist mappings."""
    settings = get_settings()

    if not settings.db_path.exists():
        console.print("[yellow]No sync data found. Run a sync first.[/yellow]")
        return

    state_tracker = StateTracker(settings.db_path)

    table = Table(title="Folder Mappings")
    table.add_column("Folder", style="cyan")
    table.add_column("Platform", style="magenta")
    table.add_column("Playlist", style="green")
    table.add_column("Created", style="dim")

    for dest in ["spotify", "soundcloud"]:
        mappings = state_tracker.get_all_folder_mappings(dest)
        for mapping in mappings:
            table.add_row(
                mapping.discogs_folder_name,
                dest.capitalize(),
                mapping.playlist_name,
                mapping.created_at.strftime("%Y-%m-%d %H:%M"),
            )

    if table.row_count == 0:
        console.print("[yellow]No folder mappings found. Run a sync first.[/yellow]")
    else:
        console.print(table)


def _restore_table(run_id: str, steps: list[RestoreStep]) -> Table:
    """Lays out what a restore would change.

    Args:
        run_id: Run being restored.
        steps: One planned restore per playlist.

    Returns:
        A table with one row per playlist, and a note column when a playlist
        found is not plainly the one that was saved.
    """
    table = Table(title=f"Restore of run {run_id}")
    table.add_column("Platform", style="magenta")
    table.add_column("Playlist", style="green")
    table.add_column("Now", justify="right")
    table.add_column("Saved", justify="right")
    table.add_column("Put back", justify="right")
    table.add_column("Take out", justify="right")
    table.add_column("Action", style="cyan")
    noted = any(step.note for step in steps)
    if noted:
        table.add_column("Note", style="yellow")
    for step in steps:
        table.add_row(
            PLATFORM_LABELS.get(step.snapshot.platform, step.snapshot.platform),
            escape(step.snapshot.playlist_name),
            "gone" if step.playlist is None else str(len(step.current)),
            str(len(step.snapshot.tracks)),
            str(len(step.put_back)),
            str(len(step.taken_out)),
            step.action,
            *([escape(step.note)] if noted else []),
        )
    return table


@app.command("snapshots")
def list_snapshots() -> None:
    """List what was saved before each run changed playlists, newest run first."""
    runs = list_runs(get_settings().snapshots_dir)
    if not runs:
        console.print(
            "[yellow]No snapshots yet. A sync saves one before it changes a playlist.[/yellow]"
        )
        return

    table = Table(title="Playlist snapshots")
    table.add_column("Run", style="cyan", no_wrap=True)
    table.add_column("Platform", style="magenta", no_wrap=True)
    table.add_column("Playlists", justify="right", no_wrap=True)
    table.add_column("Tracks", justify="right", no_wrap=True)
    table.add_column("Notes", style="dim")
    for run in runs:
        notes = [
            f"{run.deleted} deleted" if run.deleted else "",
            "before a restore" if run.before_restore else "",
            f"{run.unreadable} unreadable" if run.unreadable else "",
        ]
        table.add_row(
            run.run_id,
            PLATFORM_LABELS.get(run.platform, run.platform),
            str(run.playlists),
            str(run.tracks),
            ", ".join(note for note in notes if note),
        )
    console.print(table)
    console.print("[dim]Put a run back with: song-automations restore RUN_ID[/dim]")


@app.command("restore")
def restore(
    run_id: Annotated[
        str,
        typer.Argument(help="Run to put back, as listed by 'song-automations snapshots'."),
    ],
    platform: Annotated[
        str,
        typer.Option("--platform", "-p", help="spotify, soundcloud or all."),
    ] = "all",
    playlist: Annotated[
        str | None,
        typer.Option("--playlist", help="Only the playlist with this name."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show what would change without changing it."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Restore without asking first."),
    ] = False,
) -> None:
    """Put playlists back exactly as they were before a run changed them."""
    targets = _targets(platform)
    settings = _init_settings()
    try:
        saved = select_snapshots(load_run(settings.snapshots_dir, run_id), targets, playlist)
    except SnapshotError as error:
        console.print(f"[red]Error:[/red] {escape(str(error))}")
        raise typer.Exit(1) from error

    needed = [name for name in targets if any(snapshot.platform == name for snapshot in saved)]
    for name in needed:
        if not getattr(settings, f"{name}_client_id") or not getattr(settings, f"{name}_client_secret"):
            console.print(
                f"[red]Error:[/red] {name.upper()}_CLIENT_ID and {name.upper()}_CLIENT_SECRET not set."
            )
            raise typer.Exit(1)

    with _friendly_errors():
        clients = {name: _make_client(settings, name) for name in needed}
        steps = plan_restores(saved, clients)
        console.print(_restore_table(run_id, steps))
        for step in steps:
            lines = change_lines(step)
            if lines:
                label = PLATFORM_LABELS[step.snapshot.platform]
                console.print(f"[bold]{escape(step.snapshot.playlist_name)}[/bold] on {label}")
                for line in lines:
                    console.print(f"  {escape(line)}", style="dim", highlight=False)
        pending = [step for step in steps if step.changes]
        if not pending:
            console.print("[green]Every playlist already matches the snapshot. Nothing to restore.[/green]")
            return
        clashes = shared_targets(pending)
        for clash in clashes:
            console.print(f"[red]Error:[/red] {escape(clash)}")
        if clashes:
            raise typer.Exit(1)
        if dry_run:
            console.print("[yellow]DRY RUN - No changes were made[/yellow]")
            return
        if not yes:
            typer.confirm(f"Put {len(pending)} playlist{'s' if len(pending) != 1 else ''} back?", abort=True)

        store = SnapshotStore(settings.snapshots_dir)
        differing = 0
        try:
            for index, step in enumerate(pending):
                label = PLATFORM_LABELS[step.snapshot.platform]
                try:
                    outcome = apply_restore(step, clients[step.snapshot.platform], store)
                except RestoreStoppedError as stopped:
                    console.print(f"[red]{escape(str(stopped))}[/red]")
                    waiting = [escape(later.snapshot.playlist_name) for later in pending[index + 1 :]]
                    if waiting:
                        console.print(f"[yellow]Not restored: {', '.join(waiting)}[/yellow]")
                    cause = stopped.__cause__
                    if isinstance(cause, (*RUN_STOPPING_ERRORS, SnapshotError)):
                        raise cause from None
                    logger.info("Restore stopped", exc_info=stopped)
                    console.print(f"[red]Reason: {escape(str(cause) or type(cause).__name__)}[/red]")
                    raise typer.Exit(1) from stopped
                console.print(
                    f"[green]Restored[/green] {escape(step.snapshot.playlist_name)} on {label} "
                    f"({len(step.snapshot.tracks) - len(outcome.lost)} of {len(step.snapshot.tracks)} tracks)"
                )
                if outcome.changed_since_preview:
                    console.print(
                        "[dim]It had changed since the plan was shown. "
                        "What it held right before the restore is what was saved.[/dim]"
                    )
                for problem in outcome.problems:
                    console.print(f"[yellow]{problem}[/yellow]")
                differing += bool(outcome.problems)
        finally:
            if store.hint:
                console.print(f"[dim]{escape(store.hint)}[/dim]")
        console.print(
            "[dim]The next sync rebuilds these playlists from your Discogs folders again.[/dim]"
        )
        if differing:
            console.print(
                f"[red]{differing} playlist{'s are' if differing != 1 else ' is'} not exactly as saved. "
                "See the warnings above.[/red]"
            )
            raise typer.Exit(1)


@report_app.command("matches")
def report_matches(
    destination: Annotated[
        str | None,
        typer.Option("--destination", "-d", help="spotify or soundcloud."),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="CSV file to write."),
    ] = None,
) -> None:
    """Write every matching decision with its evidence, weakest first."""
    settings = get_settings()
    state_tracker = StateTracker(settings.db_path)
    path = output or settings.data_dir / "reports" / "matches.csv"
    summary = write_match_report(state_tracker, path, destination)
    for platform, counts in summary.items():
        total = sum(counts.values())
        found = total - counts.get("missing", 0)
        share = 100 * found / total if total else 0
        console.print(f"[bold]{platform}[/bold]: {found}/{total} matched ({share:.1f}%) {dict(counts)}")
    console.print(f"Report written to {path}")


@app.command("audit")
def audit(
    platform: Annotated[
        str,
        typer.Option("--platform", "-p", help="spotify, soundcloud or all."),
    ] = "all",
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="CSV file for the matches that disagree."),
    ] = None,
) -> None:
    """Check every stored match against its stored evidence, without calling any platform."""
    targets = _targets(platform)
    settings = get_settings()
    run_audit(console, settings.db_path, targets, output or settings.reports_dir / DISAGREEMENTS_NAME)


@report_app.command("missing")
def report_missing(
    format: Annotated[
        str,
        typer.Option(
            "--format",
            "-f",
            help="Output format: csv or json.",
        ),
    ] = "csv",
    destination: Annotated[
        str | None,
        typer.Option(
            "--destination",
            "-d",
            help="Filter by destination: spotify or soundcloud.",
        ),
    ] = None,
    output: Annotated[
        str | None,
        typer.Option(
            "--output",
            "-o",
            help="Output file path (default: auto-generated in reports dir).",
        ),
    ] = None,
) -> None:
    """Generate a report of tracks that couldn't be found."""
    settings = get_settings()

    if not settings.db_path.exists():
        console.print("[yellow]No sync data found. Run a sync first.[/yellow]")
        return

    state_tracker = StateTracker(settings.db_path)
    dest = destination if destination in ("spotify", "soundcloud") else None

    output_path = generate_missing_report(
        state_tracker=state_tracker,
        settings=settings,
        format=format,
        destination=dest,
        output_path=output,
    )

    if output_path:
        console.print(f"[green]Report generated:[/green] {output_path}")
    else:
        console.print("[yellow]No missing tracks to report.[/yellow]")


def _print_sync_result(result, dry_run: bool) -> None:
    """Print sync result summary.

    Args:
        result: SyncResult object.
        dry_run: Whether this was a dry run.
    """
    console.print()

    if result.operations:
        table = Table(title="Operations" + (" (DRY RUN)" if dry_run else ""))
        table.add_column("Type", style="cyan")
        table.add_column("Folder", style="magenta")
        table.add_column("Track/Playlist", style="green")
        table.add_column("Confidence", justify="right")
        table.add_column("Status", style="dim")

        for op in result.operations[:50]:
            if op.operation_type == OperationType.CREATE_PLAYLIST:
                table.add_row("Create", op.folder_name, op.playlist_name, "-", "")
            elif op.operation_type == OperationType.DELETE_PLAYLIST:
                table.add_row("Delete", op.folder_name, op.playlist_name, "-", "")
            elif op.operation_type == OperationType.ADD_TRACK:
                status = "[yellow]Review[/yellow]" if op.flagged else "[green]OK[/green]"
                table.add_row(
                    "Add",
                    op.folder_name,
                    f"{op.track_artist} - {op.track_title}"[:50],
                    f"{op.confidence:.0%}",
                    status,
                )
            elif op.operation_type == OperationType.REMOVE_TRACK:
                table.add_row(
                    "Remove",
                    op.folder_name,
                    f"{op.track_artist} - {op.track_title}"[:50],
                    "-",
                    "",
                )

        if len(result.operations) > 50:
            table.add_row("...", f"({len(result.operations) - 50} more)", "", "", "")

        console.print(table)

    summary = Table.grid(padding=1)
    summary.add_column(justify="right")
    summary.add_column()

    summary.add_row("[bold]Summary:[/bold]", "")
    summary.add_row("Playlists created:", str(result.playlists_created))
    summary.add_row("Playlists deleted:", str(result.playlists_deleted))
    summary.add_row("Tracks added:", str(result.tracks_added))
    summary.add_row("Tracks removed:", str(result.tracks_removed))
    summary.add_row("Tracks missing:", f"[red]{result.tracks_missing}[/red]")
    summary.add_row("Tracks flagged:", f"[yellow]{result.tracks_flagged}[/yellow]")

    console.print(summary)

    if result.tracks_gated > 0:
        console.print(
            f"\n[yellow]{result.tracks_gated} of the missing tracks are on SoundCloud as official uploads "
            "that this account cannot play in full (most need Go+).[/yellow]\n"
            "[dim]Set SOUNDCLOUD_GATED_TRACKS=true to add them anyway.[/dim]"
        )

    if result.tracks_missing > 0:
        console.print(
            "\n[dim]Run 'song-automations report missing' to see unfound tracks.[/dim]"
        )

    snapshot_dir = getattr(result, "snapshot_dir", None)
    if snapshot_dir and not dry_run:
        console.print(f"\n[dim]{escape(restore_hint(snapshot_dir))}[/dim]")


@app.command("review")
def review(
    port: Annotated[
        int,
        typer.Option(
            "--port",
            "-p",
            help="Port to run the review server on.",
        ),
    ] = 8000,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            "-h",
            help="Host to bind the server to.",
        ),
    ] = "127.0.0.1",
) -> None:
    """Launch web UI to review flagged track matches."""
    import uvicorn

    from song_automations.web import create_app

    settings = _init_settings()

    if not settings.db_path.exists():
        console.print("[yellow]No sync data found. Run a sync first.[/yellow]")
        raise typer.Exit(1)

    console.print(f"[bold green]Starting review server at http://{host}:{port}[/bold green]")
    console.print("[dim]Press Ctrl+C to stop[/dim]\n")

    app_instance = create_app()
    uvicorn.run(app_instance, host=host, port=port, log_level="warning")


@app.command("cleanup-logs")
def cleanup_logs(
    days: Annotated[
        int,
        typer.Option(
            "--days",
            "-d",
            help="Remove logs older than this many days.",
        ),
    ] = 90,
) -> None:
    """Remove old sync logs to save disk space."""
    settings = get_settings()

    if not settings.db_path.exists():
        console.print("[yellow]No sync data found. Nothing to clean up.[/yellow]")
        return

    state_tracker = StateTracker(settings.db_path)
    deleted = state_tracker.cleanup_old_logs(days)

    if deleted > 0:
        console.print(f"[green]Deleted {deleted} log entries older than {days} days.[/green]")
    else:
        console.print(f"[dim]No log entries older than {days} days found.[/dim]")


@state_app.command("export")
def state_export(
    target: Annotated[Path, typer.Argument(help="The bundle file to write.")],
) -> None:
    """Write the matches, playlist ids, search count and snapshots into one file. No login goes in."""
    try:
        exported = export_state(get_settings(), target)
    except StateBundleError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    console.print(
        f"[green]Exported.[/green] {exported.path} holds the state and "
        f"{exported.snapshot_runs} snapshot run(s), {exported.size_bytes / 1024:.0f} KB."
    )


@state_app.command("import")
def state_import(
    source: Annotated[Path, typer.Argument(help="The bundle file to read.")],
) -> None:
    """Replace this machine's state with a bundle. The state that was here is renamed, not deleted."""
    try:
        imported = import_state(get_settings(), source)
    except StateBundleError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    console.print(f"[green]Imported.[/green] {imported.snapshot_runs_added} snapshot run(s) added.")
    if imported.set_aside:
        console.print(f"[dim]The state that was here is now {imported.set_aside}[/dim]")


if __name__ == "__main__":
    app()
