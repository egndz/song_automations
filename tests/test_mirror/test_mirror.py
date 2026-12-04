"""Tests for keeping local playlist folders in step with Spotify."""

from pathlib import Path

import pytest
from spotipy import SpotifyException

from song_automations import mirror
from song_automations.clients.spotify import SpotifyPlaylist, SpotifyTrack
from song_automations.mirror import (
    Link,
    MirrorError,
    add_to_blacklist,
    find_files,
    folder_name,
    mirror_folder,
    mirror_library,
    name_key,
    plan_folder,
    read_blacklist,
    read_links,
    removed_root,
    sweep_blacklist,
    unlinked_folders,
)

STAMP = "2026-12-03 101500"


def track(artists: str, name: str) -> SpotifyTrack:
    """Builds a playlist track.

    Args:
        artists: Artist names separated by a comma.
        name: Track title.

    Returns:
        The track, its id made from the artists and the title.
    """
    names = [part.strip() for part in artists.split(",")]
    return SpotifyTrack(f"{artists}|{name}", "", name, names[0], names, "", 0, 0, True)


def fill(folder: Path, names: list[str]) -> list[Path]:
    """Creates files in a folder.

    Args:
        folder: Folder to make and fill.
        names: File names.

    Returns:
        The paths.
    """
    folder.mkdir(parents=True, exist_ok=True)
    paths = [folder / name for name in names]
    for path in paths:
        path.write_bytes(b"audio")
    return paths


class FakeSpotify:
    """Spotify client that serves playlists from a dictionary.

    Args:
        playlists: Tracks, or the error to raise, by playlist id.
    """

    def __init__(self, playlists: dict) -> None:
        self.playlists = playlists

    def get_playlist_tracks(self, playlist_id: str, with_local: bool = False) -> list[SpotifyTrack]:
        """Lists the tracks of a playlist.

        Args:
            playlist_id: Spotify playlist id.
            with_local: Whether local files are wanted, which the mirror must ask for.

        Returns:
            The tracks.

        Raises:
            SpotifyException: When the dictionary holds an error for the playlist.
        """
        assert with_local
        held = self.playlists[playlist_id]
        if isinstance(held, Exception):
            raise held
        return held


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("Haddaway - What Is Love - 7' Mix", "haddawaywhatislove7mix"),
        ('Haddaway - What Is Love - 7" Mix', "haddawaywhatislove7mix"),
        ("Lindstrøm, Röyksopp - Mighty Girl", "lindstrømroyksoppmightygirl"),
        ("Soulsearcher - Feelin’ Love", "soulsearcherfeelinlove"),
        ("松原みき - 真夜中のドア", "松原みき真夜中のトア"),
    ],
)
def test_name_key_keeps_letters_and_digits(text, key):
    """Punctuation, case and accents do not tell two names apart."""
    assert name_key(text) == key


@pytest.mark.parametrize(
    ("playlist", "folder"),
    [
        ("TECHNO AFTER BRUNCH", "techno_after_brunch"),
        ("Kobalt xmas dj set", "kobalt_xmas_dj_set"),
        ("vibing set ", "vibing_set"),
        ("Dublin's Old School: House Anthems 90s/2000", "dublin_s_old_school_house_anthems_90s_2000"),
        ("Té Amo Mix", "te_amo_mix"),
    ],
)
def test_folder_name_is_snake_case(playlist, folder):
    """A playlist name becomes a lowercase snake case folder name."""
    assert folder_name(playlist) == folder


@pytest.mark.parametrize(
    ("text", "links"),
    [
        ("vibing_set\thttps://open.spotify.com/playlist/1ABgHRntW3Itn9Dssowif9\n", [Link("vibing_set", "1ABgHRntW3Itn9Dssowif9")]),
        ("a\thttps://open.spotify.com/playlist/abc123?si=xyz\n\n# note\nb\tspotify:playlist:def456\n", [Link("a", "abc123"), Link("b", "def456")]),
        ("my set   https://open.spotify.com/playlist/abc123", [Link("my set", "abc123")]),
        ("", []),
    ],
)
def test_read_links_reads_folder_and_playlist(tmp_path, text, links):
    """Each line gives a folder name and the id of the playlist in its link."""
    (tmp_path / "playlists.tsv").write_text(text, encoding="utf-8")

    assert read_links(tmp_path) == links


@pytest.mark.parametrize(
    "text",
    [
        "vibing_set\n",
        "vibing_set\thttps://open.spotify.com/album/abc123\n",
        "../elsewhere\thttps://open.spotify.com/playlist/abc123\n",
        "a/b\thttps://open.spotify.com/playlist/abc123\n",
        "..\thttps://open.spotify.com/playlist/abc123\n",
        "a\tspotify:playlist:abc123\na\tspotify:playlist:def456\n",
        None,
    ],
)
def test_read_links_refuses_what_it_cannot_read(tmp_path, text):
    """A missing file, a line without a playlist link or a folder outside the library stops the run."""
    if text is not None:
        (tmp_path / "playlists.tsv").write_text(text, encoding="utf-8")

    with pytest.raises(MirrorError):
        read_links(tmp_path)


@pytest.mark.parametrize(
    ("names", "tracks", "keep", "remove", "unsure", "missing"),
    [
        (
            ["Bicep - Glue.mp3", "Fluke - Zion.mp3"],
            [track("Bicep", "Glue")],
            ["Bicep - Glue.mp3"],
            ["Fluke - Zion.mp3"],
            [],
            [],
        ),
        (
            ["Mato Grosso, Marco Biondi - Thunder - Marco Biondi Remix.mp3"],
            [track("Mato Grosso, Marco Biondi", "Thunder - Marco Biondi Remix")],
            ["Mato Grosso, Marco Biondi - Thunder - Marco Biondi Remix.mp3"],
            [],
            [],
            [],
        ),
        (
            ["Mato Grosso - Thunder - Marco Biondi Remix.mp3"],
            [track("Mato Grosso, Marco Biondi", "Thunder - Marco Biondi Remix")],
            ["Mato Grosso - Thunder - Marco Biondi Remix.mp3"],
            [],
            [],
            [],
        ),
        (
            ["Bicep - Glue.mp3", "Bicep - Glue.wav"],
            [track("Bicep", "Glue"), track("Bicep", "Glue")],
            ["Bicep - Glue.mp3", "Bicep - Glue.wav"],
            [],
            [],
            [],
        ),
        (
            ["Bicep - Glue.mp3"],
            [track("Bicep", "Glue"), track("Overmono", "So U Kno")],
            ["Bicep - Glue.mp3"],
            [],
            [],
            ["Overmono - So U Kno"],
        ),
        (
            ["Sounds Of Blackness - The Pressure - Frankie Knuckles Classic Mix (With Intr.mp3"],
            [track("Sounds Of Blackness", "The Pressure - Frankie Knuckles Classic Mix (With Intro)")],
            [],
            [],
            ["Sounds Of Blackness - The Pressure - Frankie Knuckles Classic Mix (With Intr.mp3"],
            [],
        ),
        (
            ["Bicep - Glue.mp3"],
            [track("Bicep", "Glue - Hammer Remix")],
            [],
            ["Bicep - Glue.mp3"],
            [],
            ["Bicep - Glue - Hammer Remix"],
        ),
        (["Bicep - Glue.mp3"], [], [], ["Bicep - Glue.mp3"], [], []),
    ],
)
def test_plan_folder_sorts_files(tmp_path, names, tracks, keep, remove, unsure, missing):
    """A file stays when its track is in the playlist or its name is close to a track without a file."""
    plan = plan_folder([tmp_path / name for name in names], tracks)

    assert [path.name for path in plan.keep] == keep
    assert [path.name for path in plan.remove] == remove
    assert [path.name for path, _ in plan.unsure] == unsure
    assert [mirror.track_title(found) for found in plan.missing] == missing


@pytest.mark.parametrize(
    ("dry_run", "left", "moved"),
    [
        (False, ["Bicep - Glue.mp3", "notes.txt"], ["Fluke - Zion.mp3"]),
        (True, ["Bicep - Glue.mp3", "Fluke - Zion.mp3", "notes.txt"], []),
    ],
)
def test_mirror_folder_sets_removed_files_aside(tmp_path, dry_run, left, moved):
    """Files whose track left the playlist move out, other files and a dry run stay put."""
    folder = tmp_path / "set"
    fill(folder, ["Bicep - Glue.mp3", "Fluke - Zion.mp3", "notes.txt"])
    aside = tmp_path / "aside"

    result = mirror_folder(folder, [track("Bicep", "Glue")], aside, dry_run=dry_run)

    assert result.removed == ["Fluke - Zion.mp3"]
    assert (result.tracks, result.files, result.skipped) == (1, 2, "")
    assert sorted(path.name for path in folder.iterdir()) == left
    assert (sorted(path.name for path in aside.iterdir()) if aside.exists() else []) == moved
    assert result.moved_to == (None if dry_run else aside)


@pytest.mark.parametrize(
    ("count", "held", "force", "removed", "skipped"),
    [
        (4, 1, False, 0, True),
        (4, 1, True, 4, False),
        (3, 1, False, 3, False),
        (0, 1, False, 0, False),
        (1, 0, False, 0, True),
        (1, 0, True, 1, False),
    ],
)
def test_mirror_folder_leaves_a_folder_that_would_lose_most_files(tmp_path, count, held, force, removed, skipped):
    """Losing all or most of a folder looks like a wrong link, so it needs --force, unless only a few of many go."""
    folder = tmp_path / "set"
    fill(folder, [*["Bicep - Glue.mp3"][:held], *[f"Artist {number} - Song.mp3" for number in range(count)]])

    result = mirror_folder(folder, [track("Bicep", "Glue")][:held], tmp_path / "aside", force=force)

    assert len(result.removed) == removed
    assert bool(result.skipped) is skipped
    assert len(list(folder.iterdir())) == held + count - removed


@pytest.mark.parametrize("blocker", ["folder", "file"])
def test_mirror_folder_removes_nothing_when_the_place_for_removed_files_is_taken(tmp_path, blocker):
    """A folder for removed files that already exists, or cannot be made, leaves every file where it is."""
    folder = tmp_path / "set"
    fill(folder, ["Bicep - Glue.mp3", "Fluke - Zion.mp3"])
    aside = tmp_path / "aside"
    aside.mkdir() if blocker == "folder" else aside.write_bytes(b"")

    result = mirror_folder(folder, [track("Bicep", "Glue")], aside)

    assert result.removed == []
    assert "nothing was removed" in result.skipped
    assert len(list(folder.iterdir())) == 2


def test_mirror_folder_reports_every_track_of_a_folder_that_does_not_exist(tmp_path):
    """A folder that is not there yet has nothing to remove and every track to get."""
    result = mirror_folder(tmp_path / "new", [track("Bicep", "Glue")], tmp_path / "aside")

    assert (result.files, result.removed, result.missing) == (0, [], ["Bicep - Glue"])
    assert not (tmp_path / "aside").exists()


@pytest.mark.parametrize(
    ("only", "folders", "gone"),
    [
        (None, ["a", "b", "dead"], ["a/Fluke - Zion.mp3", "b/Fluke - Zion.mp3"]),
        ("b", ["b"], ["b/Fluke - Zion.mp3"]),
    ],
)
def test_mirror_library_goes_through_the_linked_folders(tmp_path, monkeypatch, only, folders, gone):
    """Each linked folder follows its playlist, and a playlist Spotify refuses leaves its folder alone."""
    monkeypatch.setattr(mirror, "removed_root", lambda library: library / ".removed")
    for name in ("a", "b", "dead", "loose"):
        fill(tmp_path / name, ["Bicep - Glue.mp3", "Fluke - Zion.mp3"])
    (tmp_path / "playlists.tsv").write_text(
        "a\tspotify:playlist:pa\nb\tspotify:playlist:pb\ndead\tspotify:playlist:pd\n", encoding="utf-8"
    )
    client = FakeSpotify(
        {"pa": [track("Bicep", "Glue")], "pb": [track("Bicep", "Glue")], "pd": SpotifyException(404, -1, "gone")}
    )

    results = mirror_library(client, tmp_path, STAMP, only=only)

    assert [result.folder for result in results] == folders
    assert [bool(result.skipped) for result in results] == [name == "dead" for name in folders]
    missing = [f"{name}/Fluke - Zion.mp3" for name in ("a", "b", "dead", "loose") if not (tmp_path / name / "Fluke - Zion.mp3").exists()]
    assert missing == gone
    assert all((tmp_path / ".removed" / f"{path.split('/')[0]} {STAMP}" / "Fluke - Zion.mp3").exists() for path in gone)


def test_mirror_library_refuses_a_folder_without_a_line(tmp_path):
    """Asking for a folder the links file does not name stops the run."""
    (tmp_path / "playlists.tsv").write_text("a\tspotify:playlist:pa\n", encoding="utf-8")

    with pytest.raises(MirrorError):
        mirror_library(FakeSpotify({}), tmp_path, STAMP, only="b")


@pytest.mark.parametrize(
    ("platform", "has_trash", "expected"),
    [
        ("darwin", True, "home/.Trash"),
        ("darwin", False, "library/.removed"),
        ("linux", True, "library/.removed"),
    ],
)
def test_removed_root_is_the_trash_on_a_mac(tmp_path, monkeypatch, platform, has_trash, expected):
    """Removed files go to the Trash on a Mac and to a hidden folder of the library elsewhere."""
    home = tmp_path / "home"
    (home / ".Trash").mkdir(parents=True) if has_trash else home.mkdir()
    monkeypatch.setattr(mirror.sys, "platform", platform)
    monkeypatch.setattr(mirror.Path, "home", lambda: home)

    assert removed_root(tmp_path / "library") == tmp_path / expected


@pytest.mark.parametrize(
    ("playlists", "expected"),
    [
        (["Funk House"], [("funk_house", "Funk House"), ("misc", None)]),
        (["Funk House", "FUNK HOUSE"], [("funk_house", None), ("misc", None)]),
        ([], [("funk_house", None), ("misc", None)]),
    ],
)
def test_unlinked_folders_name_the_playlist_they_seem_to_follow(tmp_path, playlists, expected):
    """A folder without a line is listed, with the one playlist that carries its name."""
    for name in ("funk_house", "misc", "linked", ".hidden"):
        (tmp_path / name).mkdir()
    (tmp_path / "playlists.tsv").write_text("linked\tspotify:playlist:pl\n", encoding="utf-8")
    held = [SpotifyPlaylist(f"id{number}", "", name, "me", 0, False) for number, name in enumerate(playlists)]

    found = unlinked_folders(tmp_path, held)

    assert [(name, playlist.name if playlist else None) for name, playlist in found] == expected


@pytest.mark.parametrize(
    ("text", "names"),
    [
        (None, []),
        ("", []),
        ("A, B - Song (X Remix)\n\n  Fluke - Zion  \n---\n# old bans\n", ["A, B - Song (X Remix)", "Fluke - Zion"]),
    ],
)
def test_read_blacklist_reads_one_name_per_line(tmp_path, text, names):
    """Each line with a letter or digit is a name, and no file means an empty list."""
    if text is not None:
        (tmp_path / "blacklist.txt").write_text(text, encoding="utf-8")

    assert read_blacklist(tmp_path) == names


@pytest.mark.parametrize(
    ("words", "found"),
    [
        (["mabudede", "KUSUSA"], ["afro/A, Kususa - Mabudede (Kususa Remix).mp3", "sunset/A, Kususa - Mabudede (Kususa Remix).mp3"]),
        (["kususa"], ["afro/A, Kususa - Mabudede (Kususa Remix).mp3", "afro/Kususa - Other.mp3", "sunset/A, Kususa - Mabudede (Kususa Remix).mp3"]),
        (["mabudede", "nobody"], []),
        (["Mabudede (kususa remix)"], ["afro/A, Kususa - Mabudede (Kususa Remix).mp3", "sunset/A, Kususa - Mabudede (Kususa Remix).mp3"]),
        (["mabu"], []),
        (["oth"], []),
        (["!!", "-"], []),
        (["notes"], []),
    ],
)
def test_find_files_needs_every_word_in_the_name(tmp_path, words, found):
    """A file fits when its name holds every word, in any folder, and only audio counts."""
    fill(tmp_path / "afro", ["A, Kususa - Mabudede (Kususa Remix).mp3", "Kususa - Other.mp3", "notes.txt"])
    fill(tmp_path / "sunset", ["A, Kususa - Mabudede (Kususa Remix).mp3"])
    fill(tmp_path / ".hidden", ["Kususa - Mabudede.mp3"])

    assert [f"{path.parent.name}/{path.name}" for path in find_files(tmp_path, words)] == found


@pytest.mark.parametrize(
    ("before", "names", "added", "after"),
    [
        (None, ["Fluke - Zion"], ["Fluke - Zion"], "Fluke - Zion\n"),
        ("Fluke - Zion", ["A - B", "fluke: ZION", "A  -  B!"], ["A - B"], "Fluke - Zion\nA - B\n"),
        ("Fluke - Zion\n", ["Fluke - Zion", "--"], [], "Fluke - Zion\n"),
    ],
)
def test_add_to_blacklist_writes_each_track_once(tmp_path, before, names, added, after):
    """A name is written when no line names the same track yet."""
    if before is not None:
        (tmp_path / "blacklist.txt").write_text(before, encoding="utf-8")

    assert add_to_blacklist(tmp_path, names) == added
    assert (tmp_path / "blacklist.txt").read_text(encoding="utf-8") == after


@pytest.mark.parametrize(
    ("only", "dry_run", "files", "left"),
    [
        (None, False, [("afro", "Fluke - Zion.mp3"), ("sunset", "Fluke - ZION!.mp3")], ["Bicep - Glue.mp3"]),
        ("sunset", False, [("sunset", "Fluke - ZION!.mp3")], ["Bicep - Glue.mp3", "Fluke - Zion.mp3"]),
        (None, True, [("afro", "Fluke - Zion.mp3"), ("sunset", "Fluke - ZION!.mp3")], ["Bicep - Glue.mp3", "Fluke - Zion.mp3"]),
    ],
)
def test_sweep_blacklist_takes_the_files_out_of_every_folder(tmp_path, monkeypatch, only, dry_run, files, left):
    """Blacklisted files go from every folder asked for, each kept under its folder name."""
    monkeypatch.setattr(mirror, "removed_root", lambda library: library / ".removed")
    fill(tmp_path / "afro", ["Bicep - Glue.mp3", "Fluke - Zion.mp3"])
    fill(tmp_path / "sunset", ["Fluke - ZION!.mp3"])
    (tmp_path / "blacklist.txt").write_text("Fluke - Zion\n", encoding="utf-8")

    sweep = sweep_blacklist(tmp_path, STAMP, only, dry_run)

    removed_to = tmp_path / ".removed" / f"blacklist {STAMP}"
    assert sweep.files == files
    assert sweep.moved_to == (None if dry_run else removed_to)
    assert sorted(path.name for path in (tmp_path / "afro").iterdir()) == left
    assert [(folder, name) for folder, name in files if (removed_to / folder / name).is_file()] == ([] if dry_run else files)


@pytest.mark.parametrize(
    ("listed", "taken", "error"),
    [
        ("", False, None),
        ("Fluke - Zion\n", True, "so the sweep stopped there"),
    ],
)
def test_sweep_blacklist_moves_nothing_it_cannot_place(tmp_path, monkeypatch, listed, taken, error):
    """An empty blacklist sweeps nothing, and a folder that cannot be made stops the sweep and is reported."""
    monkeypatch.setattr(mirror, "removed_root", lambda library: library / ".removed")
    fill(tmp_path / "aaa", ["Fluke - Zion.mp3"])
    fill(tmp_path / "afro", ["Fluke - Zion.mp3"])
    fill(tmp_path / "zzz", ["Fluke - Zion.mp3"])
    (tmp_path / "blacklist.txt").write_text(listed, encoding="utf-8")
    if taken:
        fill(tmp_path / ".removed" / f"blacklist {STAMP}" / "afro", [])

    sweep = sweep_blacklist(tmp_path, STAMP)

    assert sweep.files == ([("aaa", "Fluke - Zion.mp3")] if taken else [])
    assert (error in sweep.error) if error else sweep.error == ""
    assert [path.name for path in (tmp_path / "afro").iterdir()] == ["Fluke - Zion.mp3"]
    assert [path.name for path in (tmp_path / "zzz").iterdir()] == ["Fluke - Zion.mp3"]


@pytest.mark.parametrize(
    ("names", "removed", "missing", "blocked"),
    [
        (["Bicep - Glue.mp3", "Fluke - Zion.mp3"], [], [], ["Fluke - Zion"]),
        (["Bicep - Glue.mp3"], [], [], ["Fluke - Zion"]),
        (["Bicep - Glue.mp3", "Fluke - Zion.mp3", "Old - Song.mp3"], ["Old - Song.mp3"], [], ["Fluke - Zion"]),
    ],
)
def test_mirror_folder_counts_a_blacklisted_track_as_not_in_the_playlist(tmp_path, names, removed, missing, blocked):
    """A blacklisted track is not missing, and its file is left to the blacklist sweep."""
    fill(tmp_path / "set", names)
    tracks = [track("Bicep", "Glue"), track("Fluke", "Zion")]

    result = mirror_folder(
        tmp_path / "set", tracks, tmp_path / "gone", dry_run=True, blocked=frozenset({name_key("Fluke - Zion")})
    )

    assert (result.removed, result.missing, result.blocked) == (removed, missing, blocked)
    assert result.tracks == 2
    assert result.files == len([name for name in names if "Zion" not in name])
