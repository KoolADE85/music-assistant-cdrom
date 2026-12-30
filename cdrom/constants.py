"""Constants for the CD-ROM provider."""

from __future__ import annotations

from typing import Final

from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

CONF_DEVICE: Final = "device"
CONF_MUSICBRAINZ_LOOKUP: Final = "musicbrainz_lookup"
DEFAULT_DEVICE: Final = "/dev/cdrom"
CONF_AUTOPLAY: Final = "autoplay"
CONF_READ_SPEED: Final = "read_speed"
# the drive's own setting is left alone unless a speed is chosen
READ_SPEED_DEFAULT: Final = "default"
READ_SPEEDS: Final = ("2", "4", "8", "16")
CONF_AUTOPLAY_PLAYER: Final = "autoplay_player"
AUTOPLAY_OFF: Final = "off"
AUTOPLAY_LAST_ACTIVE_PLAYER: Final = "__last_active__"

CD_AUDIO_FORMAT: Final = AudioFormat(
    content_type=ContentType.PCM_S16LE,
    sample_rate=44100,
    bit_depth=16,
    channels=2,
)
# one second of audio per read keeps a read short enough to stop playback promptly
READ_CHUNK_FRAMES: Final = 75
# the first reads of a stream are timed in the debug log, later ones only when slower than this
TIMED_READS: Final = 10
SLOW_READ_SECONDS: Final = 0.5
# a read this slow, once the drive has spun up, is likely the drive re-reading a difficult spot
TROUBLE_READ_SECONDS: Final = 2.0

# "cdda" (CD Digital Audio) and zeros mark the fake release id of a disc at a glance
CD_RELEASE_ID_PREFIX: Final = "cdda0000-0000-0000-0000-"

# the suffix keeps the disc apart from the same album of another provider: MA merges albums
# by name when either lacks a MusicBrainz release id
ALBUM_NAME_FORMAT: Final = "{title} (Audio CD)"
FALLBACK_ALBUM_NAME: Final = "Audio CD"
FALLBACK_TRACK_NAME: Final = "Track {number}"

MUSICBRAINZ_URL: Final = "https://musicbrainz-mirror.music-assistant.io/ws/2"
MUSICBRAINZ_TIMEOUT: Final = 30
COVER_ART_URL: Final = "https://coverartarchive.org/release/{release_id}/front-500"
