"""Tests for the tags command."""

from types import SimpleNamespace

import pytest
from mutagen.id3 import ID3
from typer.testing import CliRunner

from song_automations import cli, mirror
from tests.test_tags.test_tags import make_mp3, make_wav

runner = CliRunner()


class FakeSpotify:
    """Spotify client whose only playlist holds no tracks.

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
            No tracks.
        """
        return []

    def get_user_playlists(self):
        """Lists the playlists of the account.

        Returns:
            No playlists.
        """
        return []


@pytest.fixture
def library(tmp_path, monkeypatch):
    """Builds a library with an untagged MP3 file, a WAV file Rekordbox cannot read and a broken file.

    Args:
        tmp_path: Pytest temporary folder.
        monkeypatch: Pytest patcher.

    Returns:
        The library folder.
    """
    make_mp3(tmp_path / "juba" / "Bicep - Glue.mp3")
    make_wav(tmp_path / "wavs" / "Fluke - Zion.wav", {"title": ["Zion"], "artist": ["Fluke"]})
    (tmp_path / "wavs" / "Broken.wav").write_bytes(b"not audio")
    (tmp_path / "playlists.tsv").write_text("empty\thttps://open.spotify.com/playlist/abc123\n", encoding="utf-8")
    monkeypatch.setattr(mirror, "removed_root", lambda root: root / ".removed")
    monkeypatch.setattr(cli, "SpotifyClient", FakeSpotify)
    monkeypatch.setattr(cli, "_init_settings", lambda: SimpleNamespace(local_library_dir=tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    ("arguments", "said", "written"),
    [
        (["tags"], "Tags filled in for 2 files: juba (1), wavs (1)", True),
        (["tags", "--dry-run"], "Tags would be filled in for 2 files: juba (1), wavs (1)", False),
        (["tags", "--only", "juba"], "Tags filled in for 1 files: juba (1)", True),
        (["mirror"], "Tags filled in for 2 files: juba (1), wavs (1)", True),
        (["mirror", "--dry-run"], "Tags would be filled in for 2 files: juba (1), wavs (1)", False),
    ],
)
def test_tags_are_filled_in_by_the_command_and_by_the_mirror(library, flat, arguments, said, written):
    """Both commands fill in the tags, say how many per folder and name the file they left alone."""
    result = runner.invoke(cli.app, arguments)

    output = flat(result.output)
    assert result.exit_code == 0
    assert said in output
    assert ("Reload Tags" in output) == written
    assert ("Tags of wavs/Broken.wav left alone: it is not a plain WAV file" in output) == ("juba" not in arguments)
    assert (library / "juba" / "Bicep - Glue.mp3").read_bytes().startswith(b"ID3") == written
    if written:
        assert ID3(library / "juba" / "Bicep - Glue.mp3")["TPE1"].text == ["Bicep"]


@pytest.mark.parametrize(
    ("arguments", "setting", "code", "said"),
    [
        (["tags", "--only", "nothing-here"], True, 0, "Nothing to fill in."),
        (["tags"], False, 1, "Pass the library folder or set LOCAL_LIBRARY_DIR."),
        (["tags", "no-such-folder"], True, 1, "Pass the library folder or set LOCAL_LIBRARY_DIR."),
    ],
)
def test_tags_says_when_there_is_nothing_to_do_or_no_library(library, monkeypatch, flat, arguments, setting, code, said):
    """A run without files to fill says so, and a library that is not there ends the run."""
    monkeypatch.setattr(cli, "_init_settings", lambda: SimpleNamespace(local_library_dir=library if setting else None))

    result = runner.invoke(cli.app, arguments)

    assert result.exit_code == code
    assert said in flat(result.output)
