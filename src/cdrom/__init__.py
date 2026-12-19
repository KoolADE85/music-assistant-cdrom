"""
CD-ROM provider for Music Assistant.

Plays the audio CD in a drive attached to the Music Assistant server. The disc shows as an
album in the library while it is in the drive. Titles come from MusicBrainz (by disc id) or
from the CD-Text on the disc. Uses only the Linux kernel's CD-ROM driver, no extra packages.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from music_assistant_models.enums import ProviderFeature
from music_assistant_models.errors import UnsupportedSystemError

from .provider import CdromProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    if sys.platform != "linux":
        msg = "The CD-ROM provider needs the Linux CD-ROM driver"
        raise UnsupportedSystemError(msg)
    return CdromProvider(mass, manifest, config, SUPPORTED_FEATURES)
