"""Tests for the disc id, CD-Text and MusicBrainz parsing of the CD-ROM provider."""

from dataclasses import replace

from cdrom.discinfo import (
    Credit,
    calculate_disc_id,
    parse_cd_text,
    parse_musicbrainz_disc,
)
from cdrom.drive import SESSION_GAP_FRAMES, TocTrack

from .helpers import (
    EXAMPLE_DISC_ID,
    EXAMPLE_TRACK_COUNT,
    EXAMPLE_YEAR,
    cd_text_packs,
    example_toc,
    load_fixture,
)

RELEASE_WITH_COVER = "eeeeeeee-0000-4000-8000-000000000001"
RELEASE_WITHOUT_COVER = "eeeeeeee-0000-4000-8000-000000000002"


def test_disc_id_matches_musicbrainz() -> None:
    """The disc id of a table of contents is the one MusicBrainz knows the disc by."""
    assert calculate_disc_id(example_toc()) == EXAMPLE_DISC_ID


def test_disc_id_leaves_out_data_session() -> None:
    """A CD-Extra data track is not part of the disc id, as with libdiscid."""
    audio = example_toc()
    data_start = audio.lead_out + SESSION_GAP_FRAMES
    cd_extra = replace(
        audio,
        last_track=audio.last_track + 1,
        lead_out=data_start + 30000,
        tracks=(
            *audio.tracks,
            TocTrack(number=audio.last_track + 1, start=data_start, is_audio=False),
        ),
    )

    assert calculate_disc_id(cd_extra) == EXAMPLE_DISC_ID
    assert cd_extra.track_end(audio.last_track) == audio.lead_out


def test_musicbrainz_prefers_release_with_cover_art() -> None:
    """Of several releases with the disc id, the first one with front cover art wins."""
    data = load_fixture("discid_example.json")
    data["releases"].reverse()
    assert data["releases"][0]["id"] == RELEASE_WITHOUT_COVER

    info = parse_musicbrainz_disc(data, EXAMPLE_DISC_ID, example_toc())

    assert info is not None
    assert info.mb_release_id == RELEASE_WITH_COVER
    assert info.has_front_cover
    assert info.title == "Example Album"
    assert info.year == EXAMPLE_YEAR
    assert info.artists == (Credit("Example Artist", "aaaaaaaa-0000-4000-8000-000000000001"),)
    assert info.mb_releasegroup_id == "ffffffff-0000-4000-8000-000000000001"
    assert len(info.tracks) == EXAMPLE_TRACK_COUNT
    assert info.tracks[4].title == "Example Track 4"
    assert info.tracks[1].mb_recording_id == "dddddddd-0000-4000-8000-000000000001"


def test_musicbrainz_without_cover_art_takes_first_release() -> None:
    """Without any front cover art, the first release wins."""
    data = load_fixture("discid_example.json")
    for release in data["releases"]:
        release["cover-art-archive"]["front"] = False

    info = parse_musicbrainz_disc(data, EXAMPLE_DISC_ID, example_toc())

    assert info is not None
    assert info.mb_release_id == data["releases"][0]["id"]
    assert not info.has_front_cover


def test_musicbrainz_without_releases() -> None:
    """A response without releases gives no metadata."""
    assert parse_musicbrainz_disc({"releases": []}, "x", example_toc()) is None


def test_cd_text_titles_and_performers() -> None:
    """CD-Text gives the disc and track titles, and a TAB repeats the previous performer."""
    packs = cd_text_packs(0x80, ["Disc Title", "First Song", "Second Song"])
    packs += cd_text_packs(0x81, ["Some Band", "\t", "Guest Singer"])

    info = parse_cd_text(packs)

    assert info is not None
    assert info.title == "Disc Title"
    assert info.artists == (Credit("Some Band"),)
    assert info.tracks[1].title == "First Song"
    assert info.tracks[1].artists == (Credit("Some Band"),)
    assert info.tracks[2].title == "Second Song"
    assert info.tracks[2].artists == (Credit("Guest Singer"),)


def test_cd_text_ignores_other_language_blocks() -> None:
    """Only the first language block is read."""
    packs = cd_text_packs(0x80, ["Disc Title", "First Song"])
    packs += cd_text_packs(0x80, ["Titre", "Chanson"], flags=0x10)

    info = parse_cd_text(packs)

    assert info is not None
    assert info.title == "Disc Title"
    assert info.tracks[1].title == "First Song"


def test_cd_text_double_byte_is_not_read() -> None:
    """Double byte (Japanese) CD-Text is not supported."""
    assert parse_cd_text(cd_text_packs(0x80, ["Disc", "Song"], flags=0x80)) is None


def test_cd_text_without_titles() -> None:
    """CD-Text without titles or performers gives no metadata."""
    assert parse_cd_text(b"") is None


def _size_info_pack(charset: int) -> bytes:
    """Return the CD-Text size information pack that names the character set."""
    return bytes((0x8F, 0, 0, 0, charset)) + bytes(13)


def test_cd_text_in_ascii() -> None:
    """CD-Text in the ASCII character set is read."""
    packs = _size_info_pack(0x01) + cd_text_packs(0x80, ["Disc Title"])

    info = parse_cd_text(packs)

    assert info is not None
    assert info.title == "Disc Title"


def test_cd_text_in_other_character_sets_is_not_read() -> None:
    """CD-Text in a character set other than ISO 8859-1 or ASCII is not read."""
    packs = _size_info_pack(0x80) + cd_text_packs(0x80, ["Disc Title"])

    assert parse_cd_text(packs) is None


def test_cd_text_isrcs_and_track_performers() -> None:
    """The UPC/ISRC packs give the barcode and the tracks' ISRCs."""
    packs = cd_text_packs(0x80, ["Disc Title", "First Song"])
    packs += cd_text_packs(0x8E, ["1234567890128", "XXEXA2600001"])

    info = parse_cd_text(packs)

    assert info is not None
    assert info.barcode == "1234567890128"
    assert info.tracks[1].isrc == "XXEXA2600001"


def test_musicbrainz_release_without_this_disc() -> None:
    """A release none of whose media holds the disc id gives no metadata."""
    data = load_fixture("discid_example.json")

    assert parse_musicbrainz_disc(data, "another-disc-id", example_toc()) is None


def test_musicbrainz_tracks_beyond_the_disc_are_left_out() -> None:
    """A medium with more tracks than the disc only numbers the disc's tracks."""
    toc = example_toc()
    short_toc = replace(toc, last_track=2, tracks=toc.tracks[:2])
    data = load_fixture("discid_example.json")

    info = parse_musicbrainz_disc(data, EXAMPLE_DISC_ID, short_toc)

    assert info is not None
    assert sorted(info.tracks) == [1, 2]
