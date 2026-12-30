"""
Access to an audio CD through the Linux CD-ROM driver.

Everything here is a blocking call on a file descriptor of the drive's device node, meant to
be run in an executor thread. The ioctl numbers and structures are the ones of the kernel's
userspace API (include/uapi/linux/cdrom.h, include/scsi/sg.h).
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import socket
from dataclasses import dataclass
from enum import IntEnum
from typing import Self, final

FRAMES_PER_SECOND = 75
BYTES_PER_FRAME = 2352
# the MusicBrainz disc id and the MMC addressing count the 2 second lead-in, LBA does not
LEAD_IN_FRAMES = 150
# on a CD-Extra disc the audio session ends this many frames before the data track starts
# (lead-out + lead-in + pre-gap between the two sessions)
SESSION_GAP_FRAMES = 11400

_CDROMREADTOCHDR = 0x5305
_CDROMREADTOCENTRY = 0x5306
_CDROMREADAUDIO = 0x530E
_CDROM_DRIVE_STATUS = 0x5326
_CDROM_SELECT_SPEED = 0x5322
_SG_IO = 0x2285
_CDROM_LBA = 0x01
_CDROM_LEADOUT = 0xAA
_CDROM_DATA_TRACK = 0x04
_CDSL_CURRENT = 0x7FFFFFFF
_SG_DXFER_FROM_DEV = -3
_SCSI_CHECK_CONDITION = 0x02
_SENSE_ILLEGAL_REQUEST = 0x05
_ASC_INVALID_FIELD_IN_CDB = 0x24
_MMC_READ_TOC_PMA_ATIP = 0x43
_TOC_FORMAT_CD_TEXT = 0x05
_SG_TIMEOUT_MS = 10000
# the CD-Text answer starts with a 4 byte header: 2 bytes length, 2 reserved
_CD_TEXT_HEADER_SIZE = 4

_NETLINK_KOBJECT_UEVENT = 15
_UEVENT_KERNEL_GROUP = 1


class DriveStatus(IntEnum):
    """Status of the drive as reported by CDROM_DRIVE_STATUS."""

    NO_INFO = 0
    NO_DISC = 1
    TRAY_OPEN = 2
    DRIVE_NOT_READY = 3
    DISC_OK = 4


class CdromError(OSError):
    """Raised when the drive rejects a command."""


@dataclass(frozen=True)
class TocTrack:
    """One track of the table of contents."""

    number: int
    start: int  # first frame (LBA)
    is_audio: bool


@dataclass(frozen=True)
class Toc:
    """Table of contents of a disc."""

    first_track: int
    last_track: int
    lead_out: int  # first frame (LBA) after the last track
    tracks: tuple[TocTrack, ...]

    @property
    def audio_tracks(self) -> tuple[TocTrack, ...]:
        """Return the tracks that hold audio."""
        return tuple(track for track in self.tracks if track.is_audio)

    def track_end(self, number: int) -> int:
        """
        Return the first frame (LBA) after the given track.

        :param number: The track number.
        """
        index = next(i for i, track in enumerate(self.tracks) if track.number == number)
        if index + 1 == len(self.tracks):
            return self.lead_out
        following = self.tracks[index + 1]
        if self.tracks[index].is_audio and not following.is_audio:
            return following.start - SESSION_GAP_FRAMES
        return following.start


@final
class _MsfOrLba(ctypes.Union):
    lba: int
    _fields_ = (("msf", ctypes.c_ubyte * 3), ("lba", ctypes.c_int))


@final
class _TocHeader(ctypes.Structure):
    first_track: int
    last_track: int
    _fields_ = (("first_track", ctypes.c_ubyte), ("last_track", ctypes.c_ubyte))


@final
class _TocEntry(ctypes.Structure):
    ctrl: int
    addr: _MsfOrLba
    _fields_ = (
        ("track", ctypes.c_ubyte),
        ("adr", ctypes.c_ubyte, 4),
        ("ctrl", ctypes.c_ubyte, 4),
        ("format", ctypes.c_ubyte),
        ("addr", _MsfOrLba),
        ("datamode", ctypes.c_ubyte),
    )


@final
class _ReadAudio(ctypes.Structure):
    _fields_ = (
        ("addr", _MsfOrLba),
        ("addr_format", ctypes.c_ubyte),
        ("nframes", ctypes.c_int),
        ("buf", ctypes.c_void_p),
    )


@final
class _SgIoHeader(ctypes.Structure):
    status: int
    host_status: int
    driver_status: int
    _fields_ = (
        ("interface_id", ctypes.c_int),
        ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte),
        ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p),
        ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte),
        ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort),
        ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int),
        ("duration", ctypes.c_uint),
        ("info", ctypes.c_uint),
    )


@final
class Drive:
    """An open CD-ROM drive."""

    def __init__(self, device: str) -> None:
        """
        Open the drive without waiting for a disc.

        :param device: Path of the drive's device node, e.g. /dev/cdrom.
        """
        self.device = device
        self._fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)

    def __enter__(self) -> Self:
        """Return the open drive."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close the drive."""
        self.close()

    def close(self) -> None:
        """Close the drive."""
        os.close(self._fd)

    def device_number(self) -> str:
        """Return the drive's device number as sysfs and uevents give it, e.g. "11:0".

        Unlike the node's path, it is the same on the host and in a container.
        """
        rdev = os.fstat(self._fd).st_rdev
        return f"{os.major(rdev)}:{os.minor(rdev)}"

    def status(self) -> DriveStatus:
        """Return whether the drive holds a disc."""
        return DriveStatus(fcntl.ioctl(self._fd, _CDROM_DRIVE_STATUS, _CDSL_CURRENT))

    def set_speed(self, speed: int) -> None:
        """
        Set the fastest speed the drive may read at; the drive rounds it to one it supports.

        :param speed: Speed as a multiple of normal CD playback (1x); 0 for the drive's maximum.
        """
        fcntl.ioctl(self._fd, _CDROM_SELECT_SPEED, speed)

    def read_toc(self) -> Toc:
        """
        Return the table of contents of the disc.

        Waits for the drive while it spins up a newly inserted disc.
        """
        header = _TocHeader()
        fcntl.ioctl(self._fd, _CDROMREADTOCHDR, header)
        tracks: list[TocTrack] = []
        for number in range(header.first_track, header.last_track + 1):
            entry = self._read_toc_entry(number)
            tracks.append(
                TocTrack(
                    number=number,
                    start=entry.addr.lba,
                    is_audio=not entry.ctrl & _CDROM_DATA_TRACK,
                )
            )
        return Toc(
            first_track=header.first_track,
            last_track=header.last_track,
            lead_out=self._read_toc_entry(_CDROM_LEADOUT).addr.lba,
            tracks=tuple(tracks),
        )

    def read_cd_text(self) -> bytes | None:
        """Return the raw CD-Text packs of the disc, or None if it has no CD-Text."""
        header = self._read_toc_cd_text(_CD_TEXT_HEADER_SIZE)
        if header is None:
            return None
        # the length field counts the bytes after itself
        length = int.from_bytes(header[:2], "big") + 2
        if length <= _CD_TEXT_HEADER_SIZE:
            return None
        data = self._read_toc_cd_text(length)
        return data[_CD_TEXT_HEADER_SIZE:length] if data is not None else None

    def read_audio(self, start: int, frames: int) -> bytes:
        """
        Read raw audio frames (16 bit little-endian stereo PCM at 44.1 kHz).

        :param start: First frame (LBA) to read.
        :param frames: Number of frames to read.
        """
        buffer = ctypes.create_string_buffer(frames * BYTES_PER_FRAME)
        request = _ReadAudio(
            addr=_MsfOrLba(lba=start),
            addr_format=_CDROM_LBA,
            nframes=frames,
            buf=ctypes.cast(buffer, ctypes.c_void_p),
        )
        fcntl.ioctl(self._fd, _CDROMREADAUDIO, request)
        return buffer.raw

    def _read_toc_entry(self, track: int) -> _TocEntry:
        entry = _TocEntry(track=track, format=_CDROM_LBA)
        fcntl.ioctl(self._fd, _CDROMREADTOCENTRY, entry)
        return entry

    def _read_toc_cd_text(self, length: int) -> bytes | None:
        data = ctypes.create_string_buffer(length)
        sense = ctypes.create_string_buffer(32)
        command = (ctypes.c_ubyte * 10)(
            _MMC_READ_TOC_PMA_ATIP, 0, _TOC_FORMAT_CD_TEXT, 0, 0, 0, 0, length >> 8, length & 0xFF
        )
        request = _SgIoHeader(
            interface_id=ord("S"),
            dxfer_direction=_SG_DXFER_FROM_DEV,
            cmd_len=len(command),
            mx_sb_len=len(sense),
            dxfer_len=length,
            dxferp=ctypes.cast(data, ctypes.c_void_p),
            cmdp=ctypes.cast(command, ctypes.c_void_p),
            sbp=ctypes.cast(sense, ctypes.c_void_p),
            timeout=_SG_TIMEOUT_MS,
        )
        fcntl.ioctl(self._fd, _SG_IO, request)
        if request.status == 0 and request.host_status == 0 and request.driver_status == 0:
            return data.raw
        sense_key = sense.raw[2] & 0x0F
        if (
            request.status == _SCSI_CHECK_CONDITION
            and sense_key == _SENSE_ILLEGAL_REQUEST
            and sense.raw[12] == _ASC_INVALID_FIELD_IN_CDB
        ):
            # the drive's answer for a disc without CD-Text
            return None
        msg = (
            f"READ TOC (CD-Text) failed on {self.device}: status {request.status:#x}, "
            f"host {request.host_status:#x}, driver {request.driver_status:#x}, "
            f"sense {sense_key:#x}/{sense.raw[12]:#x}/{sense.raw[13]:#x}"
        )
        raise CdromError(errno.EIO, msg)


def open_uevent_socket() -> socket.socket:
    """Return a non-blocking socket that receives the kernel's device events."""
    sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, _NETLINK_KOBJECT_UEVENT)
    try:
        sock.bind((0, _UEVENT_KERNEL_GROUP))
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def parse_uevent(message: bytes) -> dict[str, str]:
    """
    Return the properties of a kernel device event.

    :param message: One datagram as received on the uevent socket.
    """
    properties: dict[str, str] = {}
    # the first field is the "action@devpath" summary, the rest are KEY=value pairs
    for field in message.split(b"\0")[1:]:
        key, sep, value = field.partition(b"=")
        if sep:
            properties[key.decode("ascii", "replace")] = value.decode("utf-8", "replace")
    return properties
