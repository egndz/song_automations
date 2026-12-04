"""Tests for the mirror command."""

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from song_automations import cli, mirror
from song_automations.clients.spotify import SpotifyPlaylist, SpotifyTrack

runner = CliRunner()
GLUE = SpotifyTrack("glue", "", "Glue", "Bicep", ["Bicep"], "", 0, 0, True)
KNO = SpotifyTrack("kno", "", "So U Kno", "Overmono", ["Overmono"], "", 0, 0, True)


class FakeSpotify:
    """Spotify client with one playlist and one more that carries a folder's name.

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
            The two tracks of the only playlist.
        """
        return [GLUE, KNO]

    def get_user_playlists(self):
        """Lists the playlists of the account.

        Returns:
            One playlist named like the unlinked folder.
        """
        return [SpotifyPlaylist("funkid", "", "Funk House", "me", 0, False)]


@pytest.fixture
def library(tmp_path, monkeypatch, make_settings):
    """Builds a library with a linked folder and an unlinked one behind the command.

    Args:
        tmp_path: Pytest temporary folder.
        monkeypatch: Pytest patcher.
        make_settings: Settings factory.

    Returns:
        The library folder.
    """
    for folder, names in {"set": ["Bicep - Glue.mp3", "Fluke - Zion.mp3"], "funk_house": ["Old - Song.mp3"]}.items():
        (tmp_path / folder).mkdir()
        for name in names:
            (tmp_path / folder / name).write_bytes(b"audio")
    (tmp_path / "playlists.tsv").write_text("set\thttps://open.spotify.com/playlist/abc123\n", encoding="utf-8")
    monkeypatch.setattr(mirror, "removed_root", lambda root: root / ".removed")
    monkeypatch.setattr(cli, "SpotifyClient", FakeSpotify)
    monkeypatch.setattr(cli, "_init_settings", lambda: make_settings())
    return tmp_path


@pytest.mark.parametrize(
    ("options", "left", "said"),
    [
        ([], ["Bicep - Glue.mp3"], "Removed, no longer in the playlist:"),
        (["--only", "set"], ["Bicep - Glue.mp3"], "Removed, no longer in the playlist:"),
        (["--dry-run"], ["Bicep - Glue.mp3", "Fluke - Zion.mp3"], "Not in the playlist, would be removed:"),
    ],
)
def test_mirror_removes_what_left_the_playlist(library, flat, options, left, said):
    """Files whose track left the playlist go, missing tracks and unlinked folders are listed."""
    result = runner.invoke(cli.app, ["mirror", str(library), *options])

    output = flat(result.output)
    assert result.exit_code == 0
    assert said in output
    assert "Fluke - Zion.mp3" in output
    assert "Overmono - So U Kno" in output
    assert "left alone but for the blacklist: funk_house" in output
    assert "https://open.spotify.com/playlist/funkid" in output
    assert sorted(path.name for path in (library / "set").iterdir()) == left
    assert [path.name for path in (library / "funk_house").iterdir()] == ["Old - Song.mp3"]


@pytest.mark.parametrize(
    ("arguments", "setting", "code", "said"),
    [
        ([], None, 1, "Pass the library folder or set LOCAL_LIBRARY_DIR."),
        ([], "library", 0, "Removed, no longer in the playlist:"),
        (["--only", "nope"], "library", 1, "has no line for the folder 'nope'"),
        (["missing-folder"], None, 1, "No playlists.tsv in"),
    ],
)
def test_mirror_finds_the_library_or_says_why_not(library, monkeypatch, flat, arguments, setting, code, said):
    """The library comes from the argument or the setting, and a library that cannot be read ends the run."""
    settings = SimpleNamespace(local_library_dir=library if setting else None)
    monkeypatch.setattr(cli, "_init_settings", lambda: settings)

    result = runner.invoke(cli.app, ["mirror", *arguments])

    assert result.exit_code == code
    assert said in flat(result.output)
