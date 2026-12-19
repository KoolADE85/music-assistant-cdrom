"""Identification and descriptive metadata of an audio CD (disc id, CD-Text, MusicBrainz)."""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from typing import Any

from .drive import LEAD_IN_FRAMES, Toc

CD_TEXT_PACK_SIZE = 18
_CD_TEXT_TITLE = 0x80
_CD_TEXT_PERFORMER = 0x81
_CD_TEXT_UPC_ISRC = 0x8E
_CD_TEXT_SIZE_INFO = 0x8F
_CD_TEXT_CHARSET_ISO_8859_1 = 0x00
_CD_TEXT_CHARSET_ASCII = 0x01


@dataclass(frozen=True)
class Credit:
    """An artist credited on a disc or track."""

    name: str
    mbid: str | None = None


@dataclass(frozen=True)
class TrackInfo:
    """Descriptive metadata of one track."""

    number: int
    title: str | None = None
    artists: tuple[Credit, ...] = ()
    isrc: str | None = None
    mb_recording_id: str | None = None
    mb_track_id: str | None = None


@dataclass(frozen=True)
class DiscInfo:
    """Descriptive metadata of a disc."""

    title: str | None = None
    artists: tuple[Credit, ...] = ()
    year: int | None = None
    barcode: str | None = None
    mb_release_id: str | None = None
    mb_releasegroup_id: str | None = None
    has_front_cover: bool = False
    tracks: dict[int, TrackInfo] = field(default_factory=dict)


def calculate_disc_id(toc: Toc) -> str:
    """
    Return the MusicBrainz disc id of the disc.

    :param toc: The table of contents of the disc.
    """
    # a data session after the audio (CD-Extra) is not part of the id, the
    # MusicBrainz lead-out is then the end of the last audio track
    last_audio = toc.audio_tracks[-1].number
    offsets = [track.start for track in toc.tracks if track.number <= last_audio]
    lead_out = toc.track_end(last_audio)
    text = f"{toc.first_track:02X}{last_audio:02X}{lead_out + LEAD_IN_FRAMES:08X}"
    text += "".join(f"{offset + LEAD_IN_FRAMES:08X}" for offset in offsets)
    text += "0" * 8 * (99 - len(offsets))
    digest = base64.b64encode(hashlib.sha1(text.encode("ascii")).digest(), altchars=b"._")
    return digest.decode("ascii").replace("=", "-")


def parse_cd_text(packs: bytes) -> DiscInfo | None:
    """
    Return the disc and track titles from raw CD-Text packs.

    Only the first language block is read, and only in a single byte character set.

    :param packs: The CD-Text packs as returned by READ TOC format 5, without its header.
    """
    texts: dict[int, bytearray] = {}
    first_track: dict[int, int] = {}
    charset = _CD_TEXT_CHARSET_ISO_8859_1
    for offset in range(0, len(packs) - CD_TEXT_PACK_SIZE + 1, CD_TEXT_PACK_SIZE):
        pack = packs[offset : offset + CD_TEXT_PACK_SIZE]
        pack_type, track, flags = pack[0], pack[1] & 0x7F, pack[3]
        is_double_byte, block = flags & 0x80, (flags >> 4) & 0x07
        if block != 0:
            continue
        if pack_type == _CD_TEXT_SIZE_INFO:
            if pack[1] == 0:
                charset = pack[4]
            continue
        if is_double_byte:
            return None
        texts.setdefault(pack_type, bytearray()).extend(pack[4:16])
        first_track.setdefault(pack_type, track)
    if charset not in (_CD_TEXT_CHARSET_ISO_8859_1, _CD_TEXT_CHARSET_ASCII):
        return None

    fields = {
        pack_type: _split_cd_text(bytes(data), first_track[pack_type], charset)
        for pack_type, data in texts.items()
    }
    titles = fields.get(_CD_TEXT_TITLE, {})
    performers = fields.get(_CD_TEXT_PERFORMER, {})
    codes = fields.get(_CD_TEXT_UPC_ISRC, {})
    if not titles and not performers:
        return None
    track_numbers = sorted({*titles, *performers, *codes} - {0})
    return DiscInfo(
        title=titles.get(0),
        artists=_credits_from_text(performers.get(0)),
        barcode=codes.get(0),
        tracks={
            number: TrackInfo(
                number=number,
                title=titles.get(number),
                artists=_credits_from_text(performers.get(number)),
                isrc=codes.get(number),
            )
            for number in track_numbers
        },
    )


def parse_musicbrainz_disc(data: dict[str, Any], disc_id: str, toc: Toc) -> DiscInfo | None:
    """
    Return the metadata of a disc from a MusicBrainz discid lookup.

    When several releases share the disc id, the first one with front cover art wins,
    otherwise the first one.

    :param data: The JSON response of /ws/2/discid/<id>?inc=artist-credits+recordings.
    :param disc_id: The disc id that was looked up.
    :param toc: The table of contents of the disc, to number the tracks.
    """
    releases: list[dict[str, Any]] = data.get("releases") or []
    if not releases:
        return None
    release = next(
        (r for r in releases if (r.get("cover-art-archive") or {}).get("front")), releases[0]
    )
    medium = next(
        (
            m
            for m in release.get("media") or []
            if any(disc.get("id") == disc_id for disc in m.get("discs") or [])
        ),
        None,
    )
    if medium is None:
        return None
    audio_tracks = toc.audio_tracks
    tracks: dict[int, TrackInfo] = {}
    for index, mb_track in enumerate(medium.get("tracks") or []):
        if index >= len(audio_tracks):
            break
        number = audio_tracks[index].number
        recording = mb_track.get("recording") or {}
        tracks[number] = TrackInfo(
            number=number,
            title=_text(mb_track.get("title")) or _text(recording.get("title")),
            artists=_credits_from_musicbrainz(
                mb_track.get("artist-credit") or recording.get("artist-credit")
            ),
            mb_recording_id=_text(recording.get("id")),
            mb_track_id=_text(mb_track.get("id")),
        )
    date = _text(release.get("date")) or ""
    return DiscInfo(
        title=_text(release.get("title")),
        artists=_credits_from_musicbrainz(release.get("artist-credit")),
        year=int(date[:4]) if date[:4].isdigit() else None,
        barcode=_text(release.get("barcode")),
        mb_release_id=_text(release.get("id")),
        mb_releasegroup_id=_text((release.get("release-group") or {}).get("id")),
        has_front_cover=bool((release.get("cover-art-archive") or {}).get("front")),
        tracks=tracks,
    )


def _split_cd_text(data: bytes, first_track: int, charset: int) -> dict[int, str]:
    """Split the concatenated text of one pack type into per-track strings."""
    encoding = "ascii" if charset == _CD_TEXT_CHARSET_ASCII else "latin-1"
    result: dict[int, str] = {}
    previous = ""
    # every track's text ends with a NUL, so the last element is the unused rest of a pack
    for track, raw in enumerate(data.split(b"\0")[:-1], start=first_track):
        # a single TAB means "same as the previous track"
        text = previous if raw == b"\t" else raw.decode(encoding, "replace").strip()
        previous = text
        if text:
            result[track] = text
    return result


def _text(value: object) -> str | None:
    """Return a MusicBrainz string field, or None if it is missing or empty."""
    return value if isinstance(value, str) and value else None


def _credits_from_text(name: str | None) -> tuple[Credit, ...]:
    return (Credit(name=name),) if name is not None else ()


def _credits_from_musicbrainz(artist_credit: list[dict[str, Any]] | None) -> tuple[Credit, ...]:
    return tuple(
        Credit(name=name, mbid=_text(artist.get("id")))
        for credit in artist_credit or []
        if (artist := credit.get("artist")) and (name := _text(artist.get("name"))) is not None
    )
