"""Tests for turning a disc into Music Assistant media items."""

from music_assistant.helpers.compare import (
    AlbumMatchEvidence,
    compare_album_evidence,
    compare_track,
)
from music_assistant_models.enums import ExternalID
from music_assistant_models.media_items import Album, ProviderMapping, Track

from cdrom.discinfo import Credit, DiscInfo, TrackInfo
from cdrom.parsers import LoadedDisc, parse_album, parse_artists, parse_tracks

from .helpers import EXAMPLE_DISC_ID, example_toc

INSTANCE_ID = "cdrom--test"


def test_track_artists_and_isrc() -> None:
    """Track artists are artists of the disc too, and a track's ISRC is kept."""
    info = DiscInfo(
        artists=(Credit("Some Band"),),
        tracks={1: TrackInfo(number=1, artists=(Credit("Guest Singer"),), isrc="XXEXA2600001")},
    )
    disc = LoadedDisc(EXAMPLE_DISC_ID, example_toc(), info)

    artists = parse_artists(disc, INSTANCE_ID, "cdrom")
    tracks = parse_tracks(disc, INSTANCE_ID, "cdrom")

    assert [artist.name for artist in artists] == ["Some Band", "Guest Singer"]
    assert tracks[0].get_external_id(ExternalID.ISRC) == "XXEXA2600001"
    assert [artist.name for artist in tracks[0].artists] == ["Guest Singer"]
    assert [artist.name for artist in tracks[1].artists] == ["Some Band"]


def _named_disc() -> LoadedDisc:
    """Return the example disc with a title, an artist and a track title."""
    info = DiscInfo(
        title="Example Album",
        artists=(Credit("Example Artist"),),
        tracks={1: TrackInfo(number=1, title="Example Track 1")},
    )
    return LoadedDisc(EXAMPLE_DISC_ID, example_toc(), info)


def _same_release_elsewhere(album: Album) -> Album:
    """Return the album as another provider lists it: same title, no MusicBrainz release id."""
    return Album(
        item_id="elsewhere",
        provider="other",
        name="Example Album",
        year=album.year,
        artists=album.artists,
        provider_mappings={
            ProviderMapping(item_id="elsewhere", provider_domain="other", provider_instance="other")
        },
    )


def test_album_name_marks_the_disc() -> None:
    """A titled disc is named "<title> (Audio CD)", on the album and on its tracks."""
    disc = _named_disc()

    album = parse_album(disc, INSTANCE_ID, "cdrom")
    tracks = parse_tracks(disc, INSTANCE_ID, "cdrom")

    assert album.name == "Example Album (Audio CD)"
    assert tracks[0].album is not None
    assert tracks[0].album.name == "Example Album (Audio CD)"


def test_music_assistant_keeps_the_disc_apart_from_the_same_album_elsewhere() -> None:
    """MA's own comparison does not merge the disc with another provider's copy of it."""
    disc = _named_disc()
    album = parse_album(disc, INSTANCE_ID, "cdrom")
    other_album = _same_release_elsewhere(album)
    track = parse_tracks(disc, INSTANCE_ID, "cdrom")[0]
    other_track = Track(
        item_id="elsewhere-1",
        provider="other",
        name=track.name,
        duration=track.duration,
        artists=track.artists,
        album=other_album,
        disc_number=1,
        track_number=1,
        provider_mappings={
            ProviderMapping(
                item_id="elsewhere-1", provider_domain="other", provider_instance="other"
            )
        },
    )

    assert compare_album_evidence(other_album, album, strict=True) == AlbumMatchEvidence.NO_MATCH
    assert compare_track(other_track, track, strict=True) is False
