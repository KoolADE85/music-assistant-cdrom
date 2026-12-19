"""Shared test data for the CD-ROM provider."""

import json
from pathlib import Path
from typing import Any

from cdrom.drive import LEAD_IN_FRAMES, Toc, TocTrack

FIXTURES = Path(__file__).parent / "fixtures"
EXAMPLE_DISC_ID = "49HHV7Eb8UKF3aQiNmu1GR8vKTY-"
EXAMPLE_RELEASE_ID = "cdda0000-0000-0000-0000-e3d1c757b11b"
EXAMPLE_TRACK_COUNT = 6
EXAMPLE_YEAR = 2001
# the first SCSI CD drive, sr0
DEVICE_NUMBER = "11:0"


def load_fixture(name: str) -> Any:
    """
    Return a parsed JSON fixture.

    :param name: File name of the fixture.
    """
    return json.loads((FIXTURES / name).read_text())


def example_toc() -> Toc:
    """Return the table of contents of the example disc as the drive reports it.

    It is the worked example of MusicBrainz's disc id documentation, which gives its disc id:
    https://musicbrainz.org/doc/Disc_ID_Calculation
    """
    disc = load_fixture("discid_example.json")
    return Toc(
        first_track=1,
        last_track=len(disc["offsets"]),
        lead_out=disc["sectors"] - LEAD_IN_FRAMES,
        tracks=tuple(
            TocTrack(number=number, start=offset - LEAD_IN_FRAMES, is_audio=True)
            for number, offset in enumerate(disc["offsets"], start=1)
        ),
    )


def cd_text_packs(pack_type: int, texts: list[str], first_track: int = 0, flags: int = 0) -> bytes:
    """
    Return CD-Text packs that carry the given per-track strings.

    :param pack_type: The CD-Text pack type, e.g. 0x80 for titles.
    :param texts: One string per track, starting at first_track.
    :param first_track: Track number of the first string (0 is the disc).
    :param flags: The fourth pack byte (double byte flag, block number).
    """
    payload = b"".join(text.encode("latin-1") + b"\0" for text in texts)
    payload += b"\0" * (-len(payload) % 12)
    packs = bytearray()
    for sequence, offset in enumerate(range(0, len(payload), 12)):
        packs += bytes((pack_type, first_track, sequence, flags))
        packs += payload[offset : offset + 12]
        packs += b"\0\0"
    return bytes(packs)
