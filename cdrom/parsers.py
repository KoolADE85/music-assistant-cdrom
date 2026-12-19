"""Build Music Assistant media items from the contents of an audio CD."""

from __future__ import annotations

import base64
from dataclasses import dataclass

from music_assistant.constants import UNKNOWN_ARTIST, UNKNOWN_ARTIST_ID_MBID
from music_assistant_models.enums import AlbumType, ExternalID, ImageType
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemImage,
    MediaItemMetadata,
    ProviderMapping,
    Track,
    UniqueList,
)

from .constants import (
    ALBUM_NAME_FORMAT,
    CD_AUDIO_FORMAT,
    CD_RELEASE_ID_PREFIX,
    COVER_ART_URL,
    FALLBACK_ALBUM_NAME,
    FALLBACK_TRACK_NAME,
)
from .discinfo import Credit, DiscInfo
from .drive import FRAMES_PER_SECOND, Toc

TRACK_ID_SEPARATOR = "_"


@dataclass(frozen=True)
class LoadedDisc:
    """The audio CD currently in the drive."""

    disc_id: str
    toc: Toc
    info: DiscInfo


def track_item_id(disc_id: str, number: int) -> str:
    """
    Return the provider item id of a track.

    :param disc_id: The MusicBrainz disc id of the disc.
    :param number: The track number.
    """
    return f"{disc_id}{TRACK_ID_SEPARATOR}{number}"


def cd_release_id(disc_id: str) -> str:
    """
    Return the fake MusicBrainz release id that keeps a disc a separate library album.

    :param disc_id: The MusicBrainz disc id of the disc.
    """
    digest = base64.b64decode(disc_id.replace("-", "="), altchars=b"._")
    return f"{CD_RELEASE_ID_PREFIX}{digest[:6].hex()}"


def split_track_item_id(item_id: str) -> tuple[str, int]:
    """
    Return the disc id and track number of a provider track id.

    :param item_id: The provider item id of a track.
    """
    disc_id, _, number = item_id.rpartition(TRACK_ID_SEPARATOR)
    return disc_id, int(number)


def parse_artists(disc: LoadedDisc, instance_id: str, domain: str) -> list[Artist]:
    """
    Return all artists credited on the disc.

    :param disc: The disc in the drive.
    :param instance_id: The provider instance id.
    :param domain: The provider domain.
    """
    all_credits = UniqueList(_album_credits(disc.info))
    for track in disc.info.tracks.values():
        all_credits.extend(track.artists)
    return [parse_artist(credit, instance_id, domain) for credit in all_credits]


def parse_artist(credit: Credit, instance_id: str, domain: str) -> Artist:
    """
    Return the artist of a credit.

    :param credit: The credited artist.
    :param instance_id: The provider instance id.
    :param domain: The provider domain.
    """
    item_id = credit.mbid or credit.name
    artist = Artist(
        item_id=item_id,
        provider=instance_id,
        name=credit.name,
        provider_mappings={_mapping(item_id, instance_id, domain)},
    )
    if credit.mbid is not None:
        artist.mbid = credit.mbid
    return artist


def parse_album(disc: LoadedDisc, instance_id: str, domain: str) -> Album:
    """
    Return the album of the disc.

    :param disc: The disc in the drive.
    :param instance_id: The provider instance id.
    :param domain: The provider domain.
    """
    info = disc.info
    album = Album(
        item_id=disc.disc_id,
        provider=instance_id,
        name=ALBUM_NAME_FORMAT.format(title=info.title)
        if info.title is not None
        else FALLBACK_ALBUM_NAME,
        year=info.year,
        album_type=AlbumType.ALBUM,
        artists=UniqueList(
            parse_artist(credit, instance_id, domain) for credit in _album_credits(info)
        ),
        provider_mappings={_mapping(disc.disc_id, instance_id, domain)},
    )
    # a release id no other provider has keeps the disc a separate library album
    album.add_external_id(ExternalID.MB_ALBUM, cd_release_id(disc.disc_id))
    if info.mb_releasegroup_id is not None:
        album.add_external_id(ExternalID.MB_RELEASEGROUP, info.mb_releasegroup_id)
    if info.barcode is not None:
        album.add_external_id(ExternalID.BARCODE, info.barcode)
    if info.mb_release_id is not None and info.has_front_cover:
        album.metadata = MediaItemMetadata(
            images=UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=COVER_ART_URL.format(release_id=info.mb_release_id),
                        provider=domain,
                        remotely_accessible=True,
                    )
                ]
            )
        )
    return album


def parse_tracks(disc: LoadedDisc, instance_id: str, domain: str) -> list[Track]:
    """
    Return the audio tracks of the disc.

    :param disc: The disc in the drive.
    :param instance_id: The provider instance id.
    :param domain: The provider domain.
    """
    album = parse_album(disc, instance_id, domain)
    tracks: list[Track] = []
    for toc_track in disc.toc.audio_tracks:
        number = toc_track.number
        info = disc.info.tracks.get(number)
        item_id = track_item_id(disc.disc_id, number)
        frames = disc.toc.track_end(number) - toc_track.start
        track = Track(
            item_id=item_id,
            provider=instance_id,
            name=(info.title if info is not None else None)
            or FALLBACK_TRACK_NAME.format(number=number),
            duration=frames // FRAMES_PER_SECOND,
            album=album,
            disc_number=1,
            track_number=number,
            artists=UniqueList(
                parse_artist(credit, instance_id, domain)
                for credit in (
                    (info.artists if info is not None else ()) or _album_credits(disc.info)
                )
            ),
            provider_mappings={_mapping(item_id, instance_id, domain)},
        )
        if info is not None and info.isrc is not None:
            track.add_external_id(ExternalID.ISRC, info.isrc)
        if info is not None and info.mb_recording_id is not None:
            track.mbid = info.mb_recording_id
        if info is not None and info.mb_track_id is not None:
            track.add_external_id(ExternalID.MB_TRACK, info.mb_track_id)
        tracks.append(track)
    return tracks


def _album_credits(info: DiscInfo) -> tuple[Credit, ...]:
    return info.artists or (Credit(name=UNKNOWN_ARTIST, mbid=UNKNOWN_ARTIST_ID_MBID),)


def _mapping(item_id: str, instance_id: str, domain: str) -> ProviderMapping:
    return ProviderMapping(
        item_id=item_id,
        provider_domain=domain,
        provider_instance=instance_id,
        audio_format=CD_AUDIO_FORMAT,
    )
