"""Tests for the blacklist command."""

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from song_automations import cli, mirror
from song_automations.clients.spotify import SpotifyTrack

runner = CliRunner()
MABUDEDE = "De Cave Man, Kususa - Mabudede (Kususa Remix)"
GLUE = SpotifyTrack("glue", "", "Glue", "Bicep", ["Bicep"], "", 0, 0, True)
BANNED = SpotifyTrack("mab", "", "Mabudede (Kususa Remix)", "De Cave Man", ["De Cave Man", "Kususa"], "", 0, 0, True)


class FakeSpotify:
    """Spotify client whose only playlist still holds the blacklisted track.

    Args:
        settings: Settings, unused.
    """

    def __init__(self, settings) -> None:
        self.settings = settings

    def get_playlist_tracks(self, playlist_id, with_local=False):
        """Lists the tracks.

        Args:
            playlist_id: Playlist id.
            with_local: Whether local files are wanted.

        Returns:
            The kept track and the blacklisted one.
        """
        return [GLUE, BANNED]

    def get_user_playlists(self):
        """Lists the playlists of the account.

        Returns:
            No playlists.
        """
        return []


@pytest.fixture
def library(tmp_path, monkeypatch):
    """Builds a library with a linked folder and an unlinked one behind the command.

    Args:
        tmp_path: Pytest temporary folder.
        monkeypatch: Pytest patcher.

    Returns:
        The library folder.
    """
    folders = {
        "afro_set": [f"{MABUDEDE}.mp3", "Bicep - Glue.mp3"],
        "sunset": [f"{MABUDEDE}.mp3", "Kususa - One.mp3", "Kususa - Two.mp3", "Kususa - Three.mp3"],
    }
    for folder, names in folders.items():
        (tmp_path / folder).mkdir()
        for name in names:
            (tmp_path / folder / name).write_bytes(b"audio")
    (tmp_path / "playlists.tsv").write_text("afro_set\thttps://open.spotify.com/playlist/abc123\n", encoding="utf-8")
    monkeypatch.setattr(mirror, "removed_root", lambda root: root / ".removed")
    monkeypatch.setattr(cli, "SpotifyClient", FakeSpotify)
    monkeypatch.setattr(cli, "_init_settings", lambda: SimpleNamespace(local_library_dir=tmp_path))
    return tmp_path


def names_in(folder):
    """Lists the file names of a folder.

    Args:
        folder: Folder to list.

    Returns:
        The names sorted.
    """
    return sorted(path.name for path in folder.iterdir())


@pytest.mark.parametrize(
    ("words", "listed", "gone"),
    [
        (["mabudede", "kususa"], f"{MABUDEDE}\n", 2),
        (["Mabudede"], f"{MABUDEDE}\n", 2),
        (["Fluke - Zion"], "Fluke - Zion\n", 0),
    ],
)
def test_blacklist_adds_the_track_and_takes_its_files_out(library, flat, words, listed, gone):
    """The track the words pick is written to the list and leaves every folder."""
    result = runner.invoke(cli.app, ["blacklist", *words])

    output = flat(result.output)
    assert result.exit_code == 0
    assert f"Added to the blacklist: {listed.strip()}" in output
    assert (library / "blacklist.txt").read_text(encoding="utf-8") == listed
    assert ("Removed, on the blacklist:" in output) == bool(gone)
    assert (f"{MABUDEDE}.mp3" in names_in(library / "afro_set")) == (not gone)
    assert (f"{MABUDEDE}.mp3" in names_in(library / "sunset")) == (not gone)
    assert len(list((library / ".removed").rglob("*.mp3"))) == gone if gone else not (library / ".removed").exists()


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        (["kususa"], "These words fit 4 tracks, so nothing was done."),
        (["kususa", "remix", "bicep"], "No file in the library has all of these words."),
        (["mabu"], "No file in the library has all of these words."),
        (["glue", "kususa"], "No file in the library has all of these words."),
        (["nobody", "nothing"], "No file in the library has all of these words."),
        (["--library", "no-such-folder", "mabudede"], "Pass --library with the library folder or set LOCAL_LIBRARY_DIR."),
    ],
)
def test_blacklist_refuses_words_that_do_not_pick_a_track(library, flat, arguments, said):
    """Words that fit too many tracks or none, or a library that is not there, change nothing."""
    result = runner.invoke(cli.app, ["blacklist", *arguments])

    assert result.exit_code == 1
    assert said in flat(result.output)
    assert not (library / "blacklist.txt").exists()
    assert len(names_in(library / "sunset")) == 4


@pytest.mark.parametrize(
    ("first", "said"),
    [
        ([], "0 on the blacklist in"),
        (["mabudede"], "1 on the blacklist in"),
    ],
)
def test_blacklist_without_words_shows_the_list(library, flat, first, said):
    """The list is shown with its count, and adding a track twice says it is there already."""
    if first:
        runner.invoke(cli.app, ["blacklist", *first])
        again = runner.invoke(cli.app, ["blacklist", "--library", str(library), MABUDEDE.upper()])
        assert f"Already on the blacklist: {MABUDEDE.upper()}" in flat(again.output)

    output = flat(runner.invoke(cli.app, ["blacklist"]).output)

    assert said in output
    assert (MABUDEDE in output) == bool(first)


@pytest.mark.parametrize(
    ("options", "said", "stays"),
    [
        ([], "Removed, on the blacklist:", False),
        (["--dry-run"], "On the blacklist, would be removed:", True),
        (["--only", "afro_set"], "Removed, on the blacklist:", False),
    ],
)
def test_mirror_sweeps_the_blacklist_and_names_the_playlist_that_holds_the_track(library, flat, options, said, stays):
    """A file that came back goes again, the track is not missing and the playlist is named."""
    (library / "blacklist.txt").write_text(f"{MABUDEDE}\n", encoding="utf-8")

    result = runner.invoke(cli.app, ["mirror", *options])

    output = flat(result.output)
    assert result.exit_code == 0
    assert said in output
    assert f"afro_set/{MABUDEDE}.mp3" in output
    assert "On the blacklist, still in the playlist:" in output
    assert "no file yet:" not in output
    assert "Not in the playlist" not in output
    assert (f"{MABUDEDE}.mp3" in names_in(library / "afro_set")) == stays
    assert (f"{MABUDEDE}.mp3" in names_in(library / "sunset")) == (stays or "--only" in options)
