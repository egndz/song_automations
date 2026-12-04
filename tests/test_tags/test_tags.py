"""Tests for filling in the tags Rekordbox reads."""

import struct
import wave
from pathlib import Path

import pytest
from mutagen.id3 import ID3, TALB, TCON, TIT2, TPE1
from mutagen.wave import WAVE

from song_automations import tags
from song_automations.tags import (
    TagError,
    fill_file,
    fill_library,
    name_parts,
    read_info,
    riff_chunks,
    write_info,
)

FRAMES = {"title": TIT2, "artist": TPE1, "album": TALB, "genre": TCON}


def chunk(name: bytes, body: bytes) -> bytes:
    """Builds one RIFF chunk.

    Args:
        name: Four letter chunk id.
        body: Chunk body.

    Returns:
        The chunk with its pad byte.
    """
    return name + struct.pack("<I", len(body)) + body + (b"\x00" if len(body) & 1 else b"")


def make_wav(path: Path, id3: dict[str, list[str]] | None = None, extra: bytes = b"") -> Path:
    """Writes a short WAV file.

    Args:
        path: File to write.
        id3: Values of the ID3 chunk by field name, None for no ID3 chunk.
        extra: Chunks to put after the audio and the ID3 chunk.

    Returns:
        The path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(8000)
        handle.writeframes(bytes(range(200)))
    if id3 is not None:
        audio = WAVE(path)
        audio.add_tags()
        for name, values in id3.items():
            audio.tags.add(FRAMES[name](encoding=3, text=values))
        audio.save()
    if extra:
        data = path.read_bytes() + extra
        path.write_bytes(data[:4] + struct.pack("<I", len(data) - 8) + data[8:])
    return path


def make_mp3(path: Path, id3: dict[str, list[str]] | None = None) -> Path:
    """Writes a file that stands in for an MP3 file.

    Args:
        path: File to write.
        id3: Values of the ID3 tag by field name, None for no tag.

    Returns:
        The path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfb\x90\x00" * 64)
    if id3 is not None:
        found = ID3()
        for name, values in id3.items():
            found.add(FRAMES[name](encoding=3, text=values))
        found.save(path, v2_version=4)
    return path


def audio_of(path: Path) -> tuple[int, bytes]:
    """Reads where the audio chunk of a WAV file sits and what it holds.

    Args:
        path: WAV file.

    Returns:
        Offset and bytes of the audio chunk.
    """
    with path.open("rb") as handle:
        found = next(part for part in riff_chunks(handle) if part.name == b"data")
        handle.seek(found.start)
        return found.start, handle.read(8 + found.size)


INFO_ENCODER = chunk(b"LIST", b"INFO" + chunk(b"ISFT", b"Lavf60\x00"))
INFO_TITLE = chunk(b"LIST", b"INFO" + chunk(b"INAM", b"Old Title\x00") + chunk(b"ISFT", b"Lavf\x00"))


@pytest.mark.parametrize(
    ("stem", "parts"),
    [
        ("Bicep - Glue", ("Bicep", "Glue")),
        ("A, B - Song - X Remix", ("A, B", "Song - X Remix")),
        ("Aluna & KAYTRANADA - The Recipe (feat. Rema) [Official Music Video]", ("Aluna & KAYTRANADA", "The Recipe (feat. Rema)")),
        ("Artemas - i like the way you kiss me (lyric video)", ("Artemas", "i like the way you kiss me")),
        ("Alok - FUEGO (Original Mix) (Official Audio) [Visualizer]", ("Alok", "FUEGO (Original Mix)")),
        ("Alok  -  Me   & You", ("Alok", "Me & You")),
        ("Anchor Point", None),
        ("Bicep - (Official Video)", None),
        (" - Glue", None),
    ],
)
def test_name_parts_splits_artist_and_title(stem, parts):
    """A name is split at its first dash, and a note about the video is dropped."""
    assert name_parts(stem) == parts


@pytest.mark.parametrize(
    ("extra", "values", "info", "layout"),
    [
        (b"", {"INAM": "Glue", "IART": "Bicep"}, {"INAM": "Glue", "IART": "Bicep"}, ["fmt ", "data", "id3 ", "LIST"]),
        (INFO_ENCODER, {"INAM": "Café"}, {"ISFT": "Lavf60", "INAM": "Café"}, ["fmt ", "data", "id3 ", "LIST"]),
        (INFO_TITLE, {"INAM": "New", "IPRD": "Odd"}, {"INAM": "New", "ISFT": "Lavf", "IPRD": "Odd"}, ["fmt ", "data", "id3 ", "LIST"]),
        (
            INFO_ENCODER + chunk(b"cue ", b"\x00" * 4),
            {"IART": "Bicep"},
            {"ISFT": "Lavf60", "IART": "Bicep"},
            ["fmt ", "data", "id3 ", "JUNK", "cue ", "LIST"],
        ),
        (
            INFO_ENCODER + INFO_TITLE,
            {"IART": "Bicep"},
            {"ISFT": "Lavf", "INAM": "Old Title", "IART": "Bicep"},
            ["fmt ", "data", "id3 ", "JUNK", "JUNK", "LIST"],
        ),
    ],
)
def test_write_info_adds_fields_and_leaves_the_audio(tmp_path, extra, values, info, layout):
    """The fields arrive next to the ones already there, and the audio chunk stays where it was."""
    path = make_wav(tmp_path / "a.wav", {"title": ["x"]}, extra)
    audio = audio_of(path)

    write_info(path, values)

    with path.open("rb") as handle:
        assert [part.name.decode() for part in riff_chunks(handle)] == layout
    assert read_info(path) == info
    assert audio_of(path) == audio
    assert WAVE(path).tags["TIT2"].text == ["x"]


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\xff\xfb" * 20, "not a plain WAV file"),
        (b"RIFF\x10\x00\x00\x00WAVEfmt ", "its size does not agree with its header"),
        (b"RIFF\x0c\x00\x00\x00WAVEdata\xff\x00\x00\x00", "a chunk is cut off"),
        (b"RIFF\x08\x00\x00\x00WAVEdata", "a chunk is cut off"),
        (b"RF64\x08\x00\x00\x00WAVEdata", "not a plain WAV file"),
    ],
)
def test_write_info_refuses_a_file_it_cannot_read_as_wav(tmp_path, data, error):
    """A file that is not a plain WAV file is refused and keeps its bytes."""
    path = tmp_path / "a.wav"
    path.write_bytes(data)

    with pytest.raises(TagError, match=error):
        write_info(path, {"INAM": "Glue"})

    assert path.read_bytes() == data


@pytest.mark.parametrize(
    ("extra", "failure"),
    [
        (b"", "fields"),
        (INFO_ENCODER, "fields"),
        (INFO_ENCODER + chunk(b"cue ", b"\x00" * 4), "fields"),
        (INFO_ENCODER, "limit"),
    ],
)
def test_write_info_puts_the_old_bytes_back_when_the_file_does_not_read_back(tmp_path, monkeypatch, extra, failure):
    """A write that does not read back right, or would pass the size limit, leaves the file as it was."""
    path = make_wav(tmp_path / "a.wav", {"title": ["x"]}, extra)
    before = path.read_bytes()
    real = tags._info_values
    calls = []

    def forgetful(handle, chunks):
        calls.append(1)
        return real(handle, chunks) if len(calls) == 1 else {}

    if failure == "fields":
        monkeypatch.setattr(tags, "_info_values", forgetful)
    else:
        monkeypatch.setattr(tags, "RIFF_LIMIT", len(before))

    with pytest.raises(TagError, match="put back" if failure == "fields" else "limit of the WAV format"):
        write_info(path, {"INAM": "Glue", "IART": "Bicep"})

    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("name", "id3", "extra", "fields", "info"),
    [
        (
            "Bicep - Glue.wav",
            {"title": ["Glue"], "artist": ["Bicep", "Hammer"], "album": ["Isles"], "genre": ["house"]},
            INFO_ENCODER,
            ["title", "artist", "album", "genre"],
            {"ISFT": "Lavf60", "INAM": "Glue", "IART": "Bicep, Hammer", "IPRD": "Isles", "IGNR": "house"},
        ),
        ("Bicep - Glue.wav", {"title": ["Glue"], "artist": ["Bicep"]}, b"", ["title", "artist"], {"INAM": "Glue", "IART": "Bicep"}),
        (
            "Bicep - Glue.wav",
            {"title": ["Glue"], "artist": ["Bicep"]},
            INFO_TITLE,
            ["artist"],
            {"INAM": "Old Title", "ISFT": "Lavf", "IART": "Bicep"},
        ),
        ("Bicep - Glue [Official Video].wav", None, b"", ["title", "artist"], {"INAM": "Glue", "IART": "Bicep"}),
        ("Bicep - Glue.wav", {"album": ["Isles"]}, b"", ["title", "artist", "album"], {"INAM": "Glue", "IART": "Bicep", "IPRD": "Isles"}),
        ("Anchor Point.wav", None, b"", [], {}),
        ("Bicep - Glue.wav", None, INFO_TITLE, [], {"INAM": "Old Title", "ISFT": "Lavf"}),
    ],
)
def test_fill_file_fills_a_wav_file_from_its_id3_chunk_or_its_name(tmp_path, name, id3, extra, fields, info):
    """Fields Rekordbox cannot see are copied over, fields that hold a value stay, and a second run finds nothing."""
    path = make_wav(tmp_path / name, id3, extra)
    audio = audio_of(path)[1]

    assert fill_file(path) == fields
    assert read_info(path) == info
    assert fill_file(path) == []
    assert audio_of(path)[1] == audio
    if id3 is None and fields:
        assert WAVE(path).tags["TPE1"].text == ["Bicep"]


@pytest.mark.parametrize(
    ("name", "id3", "fields", "title", "artist"),
    [
        ("Bicep - Glue.mp3", None, ["title", "artist"], "Glue", "Bicep"),
        ("Delaporte, Alice Wonder - Ángel caído (Lyric Video).mp3", {"genre": ["pop"]}, ["title", "artist"], "Ángel caído", "Delaporte, Alice Wonder"),
        ("Bicep - Glue.mp3", {"title": ["Kept"]}, [], "Kept", ""),
        ("Bicep - Glue.mp3", {"artist": ["Kept"]}, [], "", "Kept"),
        ("Anchor Point.mp3", None, [], "", ""),
    ],
)
def test_fill_file_fills_an_mp3_file_without_title_and_artist_from_its_name(tmp_path, name, id3, fields, title, artist):
    """Only a file with neither title nor artist is filled, and its other tags stay."""
    path = make_mp3(tmp_path / name, id3)

    assert fill_file(path) == fields
    assert fill_file(path) == []
    found = ID3(path) if fields or id3 else None
    assert tags.frame_text(found, "TIT2") == title
    assert tags.frame_text(found, "TPE1") == artist
    assert tags.frame_text(found, "TCON") == ("pop" if id3 and "genre" in id3 else "")


@pytest.mark.parametrize(
    ("name", "maker", "fields"),
    [
        ("Bicep - Glue.wav", make_wav, ["title", "artist"]),
        ("Bicep - Glue.mp3", make_mp3, ["title", "artist"]),
        ("Bicep - Glue.flac", make_mp3, []),
    ],
)
def test_fill_file_writes_nothing_on_a_dry_run_or_to_another_format(tmp_path, name, maker, fields):
    """A dry run names the fields and keeps every byte, and other formats are left alone."""
    path = maker(tmp_path / name)
    before = path.read_bytes()

    assert fill_file(path, dry_run=True) == fields
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("only", "dry_run", "found"),
    [
        (None, False, [("afro", "Bicep - Glue.mp3", ["title", "artist"], ""), ("wavs", "Broken.wav", [], "it is not a plain WAV file"), ("wavs", "Fluke - Zion.wav", ["title", "artist", "album"], "")]),
        ("afro", False, [("afro", "Bicep - Glue.mp3", ["title", "artist"], "")]),
        ("wavs", True, [("wavs", "Broken.wav", [], "it is not a plain WAV file"), ("wavs", "Fluke - Zion.wav", ["title", "artist", "album"], "")]),
    ],
)
def test_fill_library_goes_through_the_folders_and_reports_what_it_could_not_fill(tmp_path, only, dry_run, found):
    """Every folder asked for is gone through, complete files are not listed and a broken file is reported."""
    make_mp3(tmp_path / "afro" / "Bicep - Glue.mp3")
    make_mp3(tmp_path / "afro" / "Done - Song.mp3", {"title": ["Song"], "artist": ["Done"]})
    make_wav(tmp_path / "wavs" / "Fluke - Zion.wav", {"title": ["Zion"], "artist": ["Fluke"], "album": ["Risotto"]})
    (tmp_path / "wavs" / "Broken.wav").write_bytes(b"not audio at all")
    make_mp3(tmp_path / ".hidden" / "Bicep - Glue.mp3")

    fixes = fill_library(tmp_path, only, dry_run)

    assert [(fix.folder, fix.name, fix.fields, fix.error) for fix in fixes] == found
    assert fill_library(tmp_path, only, dry_run=True) == ([fix for fix in fixes] if dry_run else [fix for fix in fixes if fix.error])
