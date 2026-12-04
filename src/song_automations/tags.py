"""Fills in the tags a DJ program reads but a file of the library lacks.

Rekordbox reads the tags of a WAV file from its RIFF INFO chunk and ignores
the ID3 chunk that most taggers write, so a fully tagged WAV file shows up
without artist and album. The INFO chunk is filled from the ID3 chunk here.
A file without any title or artist tag gets both from a file name of the form
`Artists - Title`. A field that already holds a value is never changed, and
the audio of a file is never rewritten.
"""

import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from mutagen import MutagenError
from mutagen.id3 import ID3, TIT2, TPE1, ID3NoHeaderError
from mutagen.wave import WAVE

from song_automations.mirror import audio_files, library_folders

INFO_FRAMES = {"INAM": "TIT2", "IART": "TPE1", "IPRD": "TALB", "IGNR": "TCON"}
FIELD_NAMES = {"INAM": "title", "IART": "artist", "IPRD": "album", "IGNR": "genre"}
VIDEO_NOTE = re.compile(
    r"\s*[\[(][^\])]*\b(?:official|video|visuali[sz]er|lyrics?|audio)\b[^\])]*[\])]\s*$",
    re.IGNORECASE,
)
RIFF_LIMIT = 0xFFFFFFFF
UTF16 = 1


class TagError(RuntimeError):
    """A file whose tags cannot be filled in as it stands."""


@dataclass(frozen=True)
class Chunk:
    """One chunk of a RIFF file.

    Args:
        name: Four letter chunk id.
        start: Offset of the chunk header in the file.
        size: Size of the chunk body in bytes.
        form: First four bytes of the body of a LIST chunk, else empty.
    """

    name: bytes
    start: int
    size: int
    form: bytes = b""

    @property
    def end(self) -> int:
        """Offset right after the chunk and its pad byte."""
        return self.start + 8 + self.size + (self.size & 1)


@dataclass
class TagFix:
    """What was filled in for one file.

    Args:
        folder: Folder name.
        name: File name.
        fields: Names of the fields filled in, or that would be on a dry run.
        error: Why the file was left alone, empty when it was not.
    """

    folder: str
    name: str
    fields: list[str] = field(default_factory=list)
    error: str = ""


def name_parts(stem: str) -> tuple[str, str] | None:
    """Splits a file name into artist and title.

    A note about the video a file came from, such as `[Official Video]`, is
    dropped from the end of the title.

    Args:
        stem: File name without suffix.

    Returns:
        Artist and title, None when the name is not `Artists - Title`.
    """
    artist, dash, title = stem.partition(" - ")
    while VIDEO_NOTE.search(title):
        title = VIDEO_NOTE.sub("", title)
    artist, title = " ".join(artist.split()), " ".join(title.split())
    return (artist, title) if dash and artist and title else None


def frame_text(tags: ID3 | None, frame: str) -> str:
    """Reads one text frame of an ID3 tag.

    Args:
        tags: ID3 tag, None when the file has none.
        frame: Frame id such as TIT2.

    Returns:
        The values joined by a comma, empty when the frame is absent.
    """
    found = tags.getall(frame) if tags is not None else []
    if not found:
        return ""
    values = found[0].genres if frame == "TCON" else found[0].text
    return ", ".join(text for text in (str(value).strip() for value in values) if text)


def riff_chunks(handle: BinaryIO) -> list[Chunk]:
    """Lists the chunks of a WAV file.

    Args:
        handle: File opened for binary reading.

    Returns:
        The chunks in file order.

    Raises:
        TagError: When the file is not a plain WAV file whose chunks fill it exactly.
    """
    total = handle.seek(0, 2)
    handle.seek(0)
    head = handle.read(12)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        raise TagError("it is not a plain WAV file")
    if struct.unpack("<I", head[4:8])[0] + 8 != total:
        raise TagError("its size does not agree with its header")
    chunks = []
    position = 12
    while position < total:
        handle.seek(position)
        header = handle.read(8)
        if len(header) < 8:
            raise TagError("a chunk is cut off")
        name, size = struct.unpack("<4sI", header)
        form = handle.read(4) if name == b"LIST" and size >= 4 else b""
        chunk = Chunk(name, position, size, form)
        if chunk.start + 8 + size > total:
            raise TagError("a chunk is cut off")
        chunks.append(chunk)
        position = chunk.end
    return chunks


def _info_values(handle: BinaryIO, chunks: list[Chunk]) -> dict[bytes, bytes]:
    """Reads the fields of the INFO chunks of a WAV file.

    Args:
        handle: File opened for binary reading.
        chunks: Chunks of the file.

    Returns:
        Field id and raw value, without the closing zero bytes.
    """
    values = {}
    for chunk in chunks:
        if chunk.name != b"LIST" or chunk.form != b"INFO":
            continue
        handle.seek(chunk.start + 12)
        body = handle.read(chunk.size - 4)
        position = 0
        while position + 8 <= len(body):
            name, size = struct.unpack("<4sI", body[position : position + 8])
            values[name] = body[position + 8 : position + 8 + size].rstrip(b"\x00")
            position += 8 + size + (size & 1)
    return values


def read_info(path: Path) -> dict[str, str]:
    """Reads the RIFF INFO fields of a WAV file.

    Args:
        path: WAV file.

    Returns:
        Field id and text.

    Raises:
        TagError: When the file is not a plain WAV file.
    """
    with path.open("rb") as handle:
        values = _info_values(handle, riff_chunks(handle))
    return {name.decode("latin-1"): value.decode("utf-8", "replace") for name, value in values.items()}


def _info_chunk(values: dict[bytes, bytes]) -> bytes:
    """Builds a LIST chunk that holds INFO fields.

    Args:
        values: Field id and raw value.

    Returns:
        The bytes of the chunk.
    """
    body = b"INFO"
    for name, value in values.items():
        text = value + b"\x00"
        body += name + struct.pack("<I", len(text)) + text + (b"\x00" if len(text) & 1 else b"")
    return b"LIST" + struct.pack("<I", len(body)) + body


def write_info(path: Path, values: dict[str, str]) -> None:
    """Adds fields to the RIFF INFO chunk of a WAV file.

    The fields already there are kept. Only the INFO chunk and the size in the
    file header are written, never the audio. The file is read again afterwards,
    and its old bytes are put back when the audio chunk moved or the fields did
    not arrive.

    Args:
        path: WAV file.
        values: Field id and text to set.

    Raises:
        TagError: When the file is not a plain WAV file, would grow past the
            limit of the format, or did not read back right.
    """
    with path.open("r+b") as handle:
        chunks = riff_chunks(handle)
        total = handle.seek(0, 2)
        audio = [(chunk.start, chunk.size) for chunk in chunks if chunk.name == b"data"]
        infos = [chunk for chunk in chunks if chunk.name == b"LIST" and chunk.form == b"INFO"]
        merged = _info_values(handle, chunks)
        merged.update({name.encode("latin-1"): text.encode("utf-8") for name, text in values.items()})
        new = _info_chunk(merged)
        in_place = len(infos) == 1 and infos[0].end == total
        position = infos[0].start if in_place else total
        if position + len(new) - 8 > RIFF_LIMIT:
            raise TagError("it would grow past the limit of the WAV format")
        handle.seek(position)
        old_tail = handle.read()
        renamed = [] if in_place else infos
        handle.seek(position)
        handle.write(new)
        handle.truncate()
        handle.seek(4)
        handle.write(struct.pack("<I", position + len(new) - 8))
        for chunk in renamed:
            handle.seek(chunk.start)
            handle.write(b"JUNK")
        handle.flush()
        try:
            after = riff_chunks(handle)
            arrived = _info_values(handle, after) == merged
            same_audio = [(chunk.start, chunk.size) for chunk in after if chunk.name == b"data"] == audio
        except TagError:
            arrived = same_audio = False
        if arrived and same_audio:
            return
        handle.seek(position)
        handle.write(old_tail)
        handle.truncate()
        handle.seek(4)
        handle.write(struct.pack("<I", total - 8))
        for chunk in renamed:
            handle.seek(chunk.start)
            handle.write(b"LIST")
    raise TagError("it did not read back right, so its old tags were put back")


def _fill_wav(path: Path, dry_run: bool) -> list[str]:
    """Fills the INFO fields of a WAV file from its ID3 tag or its name.

    Args:
        path: WAV file.
        dry_run: Whether to only report.

    Returns:
        Names of the fields filled in.

    Raises:
        TagError: When the file is not a plain WAV file or did not read back right.
        MutagenError: When the tags of the file cannot be read or written.
    """
    have = read_info(path)
    audio = WAVE(path)
    wanted = {name: frame_text(audio.tags, frame) for name, frame in INFO_FRAMES.items()}
    parts = name_parts(path.stem)
    untagged = not wanted["INAM"] and not wanted["IART"] and not have.get("INAM") and not have.get("IART")
    if untagged and parts:
        wanted["IART"], wanted["INAM"] = parts
        if not dry_run:
            if audio.tags is None:
                audio.add_tags()
            audio.tags.add(TPE1(encoding=UTF16, text=[parts[0]]))
            audio.tags.add(TIT2(encoding=UTF16, text=[parts[1]]))
            audio.save()
    missing = {name: text for name, text in wanted.items() if text and not have.get(name)}
    if missing and not dry_run:
        write_info(path, missing)
    return [FIELD_NAMES[name] for name in missing]


def _fill_mp3(path: Path, dry_run: bool) -> list[str]:
    """Fills title and artist of an MP3 file that has neither from its name.

    Args:
        path: MP3 file.
        dry_run: Whether to only report.

    Returns:
        Names of the fields filled in.

    Raises:
        MutagenError: When the tags of the file cannot be read or written.
    """
    try:
        tags = ID3(path)
        version = 4 if tags.version[1] == 4 else 3
    except ID3NoHeaderError:
        tags = ID3()
        version = 3
    parts = name_parts(path.stem)
    if frame_text(tags, "TIT2") or frame_text(tags, "TPE1") or not parts:
        return []
    if not dry_run:
        tags.add(TPE1(encoding=UTF16, text=[parts[0]]))
        tags.add(TIT2(encoding=UTF16, text=[parts[1]]))
        tags.save(path, v2_version=version)
    return ["title", "artist"]


def fill_file(path: Path, dry_run: bool = False) -> list[str]:
    """Fills in the tags one file lacks.

    Args:
        path: Audio file.
        dry_run: Whether to only report.

    Returns:
        Names of the fields filled in, empty for a complete file and for a
        format other than WAV and MP3.

    Raises:
        TagError: When a WAV file cannot be written safely.
        MutagenError: When the tags of the file cannot be read or written.
    """
    suffix = path.suffix.lower()
    if suffix == ".wav":
        return _fill_wav(path, dry_run)
    if suffix == ".mp3":
        return _fill_mp3(path, dry_run)
    return []


def fill_library(library: Path, only: str | None = None, dry_run: bool = False) -> list[TagFix]:
    """Fills in the missing tags of every file of a library.

    Args:
        library: Library folder.
        only: Name of the single folder to go through, None for all.
        dry_run: Whether to only report.

    Returns:
        One entry per file that was filled in or could not be.
    """
    fixes = []
    for folder in library_folders(library):
        if only is not None and folder.name != only:
            continue
        for path in audio_files(folder):
            try:
                fields = fill_file(path, dry_run)
            except (TagError, MutagenError, OSError) as error:
                fixes.append(TagFix(folder.name, path.name, error=str(error) or type(error).__name__))
                continue
            if fields:
                fixes.append(TagFix(folder.name, path.name, fields))
    return fixes
