"""Tests for the CD-ROM driver access, against a fake kernel."""

import ctypes
import errno
from pathlib import Path
from typing import Any

import pytest

from cdrom import drive as drive_module
from cdrom.drive import (
    BYTES_PER_FRAME,
    CdromError,
    Drive,
    DriveStatus,
    Toc,
    TocTrack,
    open_uevent_socket,
    parse_uevent,
)

DATA_TRACK_CTRL = 0x04
CHECK_CONDITION = 0x02
SENSE_MEDIUM_ERROR = 0x03
SENSE_ILLEGAL_REQUEST = 0x05
ASC_INVALID_FIELD = 0x24
AUDIO_BYTE = 0x5A


class FakeKernel:
    """Answers the drive's ioctls like the Linux CD-ROM driver for a two track disc."""

    def __init__(self) -> None:
        """Hold an audio track, a data track and no CD-Text."""
        self.status = DriveStatus.DISC_OK
        self.speeds: list[int] = []
        self.entries = {1: (0, 0), 2: (20000, DATA_TRACK_CTRL), 0xAA: (30000, 0)}
        self.cd_text: bytes | None = None
        self.sense = (0, 0)
        self.audio_reads: list[tuple[int, int]] = []

    def ioctl(self, fd: int, request: int, arg: Any, *_: object) -> int:
        """Answer one ioctl, filling in the request structure."""
        del fd
        if request == drive_module._CDROM_DRIVE_STATUS:
            return self.status
        if request == drive_module._CDROMREADTOCHDR:
            arg.first_track, arg.last_track = 1, 2
        elif request == drive_module._CDROMREADTOCENTRY:
            arg.addr.lba, arg.ctrl = self.entries[arg.track]
        elif request == drive_module._CDROM_SELECT_SPEED:
            self.speeds.append(arg)
        elif request == drive_module._CDROMREADAUDIO:
            self.audio_reads.append((arg.addr.lba, arg.nframes))
            ctypes.memset(arg.buf, AUDIO_BYTE, arg.nframes * BYTES_PER_FRAME)
        elif request == drive_module._SG_IO:
            self._read_toc_cd_text(arg)
        else:
            raise OSError(errno.ENOTTY, "Inappropriate ioctl for device")
        return 0

    def _read_toc_cd_text(self, request: Any) -> None:
        if self.sense != (0, 0) or self.cd_text is None:
            sense_key, asc = (
                self.sense if self.sense != (0, 0) else (SENSE_ILLEGAL_REQUEST, ASC_INVALID_FIELD)
            )
            sense = bytearray(32)
            sense[2], sense[12] = sense_key, asc
            ctypes.memmove(request.sbp, bytes(sense), len(sense))
            request.status = CHECK_CONDITION
            return
        answer = (len(self.cd_text) + 2).to_bytes(2, "big") + b"\0\0" + self.cd_text
        ctypes.memmove(request.dxferp, answer, min(len(answer), request.dxfer_len))


@pytest.fixture
def kernel(monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    """Route the drive's ioctls to a fake kernel."""
    fake = FakeKernel()
    monkeypatch.setattr(drive_module.fcntl, "ioctl", fake.ioctl)
    return fake


@pytest.fixture
def device(tmp_path: Path) -> str:
    """Return a file that stands in for the drive's device node."""
    node = tmp_path / "cdrom"
    node.touch()
    return str(node)


def test_drive_device_number(device: str) -> None:
    """The device number comes from the open node; a plain file has none, so it is 0:0."""
    with Drive(device) as drive:
        assert drive.device_number() == "0:0"


def test_drive_reads_status_and_toc(kernel: FakeKernel, device: str) -> None:
    """The table of contents lists audio and data tracks and the lead-out."""
    with Drive(device) as drive:
        assert drive.status() == DriveStatus.DISC_OK
        toc = drive.read_toc()

    assert toc == Toc(
        first_track=1,
        last_track=2,
        lead_out=30000,
        tracks=(
            TocTrack(number=1, start=0, is_audio=True),
            TocTrack(number=2, start=20000, is_audio=False),
        ),
    )
    del kernel


def test_drive_sets_speed(kernel: FakeKernel, device: str) -> None:
    """The speed goes to the kernel as is; 0 asks for the drive's maximum."""
    with Drive(device) as drive:
        drive.set_speed(8)
        drive.set_speed(0)

    assert kernel.speeds == [8, 0]


def test_drive_reads_audio(kernel: FakeKernel, device: str) -> None:
    """Audio is read as raw frames from the requested position."""
    with Drive(device) as drive:
        audio = drive.read_audio(150, 2)

    assert kernel.audio_reads == [(150, 2)]
    assert audio == bytes([AUDIO_BYTE]) * 2 * BYTES_PER_FRAME


def test_drive_reads_cd_text(kernel: FakeKernel, device: str) -> None:
    """The CD-Text packs are returned without the answer's header."""
    kernel.cd_text = b"\x80" + bytes(17)

    with Drive(device) as drive:
        assert drive.read_cd_text() == kernel.cd_text


def test_drive_without_cd_text(kernel: FakeKernel, device: str) -> None:
    """A disc without CD-Text, which the drive rejects as an invalid field, has none."""
    with Drive(device) as drive:
        assert drive.read_cd_text() is None
    del kernel


def test_drive_with_empty_cd_text(kernel: FakeKernel, device: str) -> None:
    """A CD-Text answer that holds no packs is no CD-Text."""
    kernel.cd_text = b""

    with Drive(device) as drive:
        assert drive.read_cd_text() is None


def test_drive_cd_text_error(kernel: FakeKernel, device: str) -> None:
    """Any other rejection of the CD-Text read is an error."""
    kernel.sense = (SENSE_MEDIUM_ERROR, 0x11)

    with Drive(device) as drive, pytest.raises(CdromError, match="READ TOC"):
        drive.read_cd_text()


def test_drive_that_can_not_be_opened(tmp_path: Path) -> None:
    """A missing device node raises the open error."""
    with pytest.raises(FileNotFoundError):
        Drive(str(tmp_path / "missing"))


class FakeSocket:
    """Stands in for the netlink socket and records what is done with it."""

    def __init__(self, family: int, kind: int, protocol: int) -> None:
        """Record the address family, type and protocol."""
        self.args = (family, kind, protocol)
        self.bound: object = None
        self.blocking = True
        self.closed = False
        self.bind_error: OSError | None = None

    def bind(self, address: object) -> None:
        """Bind, or raise the configured error."""
        if self.bind_error is not None:
            raise self.bind_error
        self.bound = address

    def setblocking(self, flag: bool) -> None:
        """Record the blocking mode."""
        self.blocking = flag

    def close(self) -> None:
        """Record the close."""
        self.closed = True


def test_uevent_socket_joins_the_kernel_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The socket listens to the kernel's uevent multicast group without blocking."""
    created: list[FakeSocket] = []

    def make(family: int, kind: int, protocol: int) -> FakeSocket:
        created.append(FakeSocket(family, kind, protocol))
        return created[-1]

    monkeypatch.setattr(drive_module.socket, "socket", make)

    open_uevent_socket()

    assert created[0].args[2] == drive_module._NETLINK_KOBJECT_UEVENT
    assert created[0].bound == (0, drive_module._UEVENT_KERNEL_GROUP)
    assert not created[0].blocking


def test_uevent_socket_is_closed_when_bind_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A socket that can not join the group is closed before the error is raised."""
    created: list[FakeSocket] = []

    def make(family: int, kind: int, protocol: int) -> FakeSocket:
        created.append(FakeSocket(family, kind, protocol))
        created[-1].bind_error = PermissionError(errno.EPERM, "Operation not permitted")
        return created[-1]

    monkeypatch.setattr(drive_module.socket, "socket", make)

    with pytest.raises(PermissionError):
        open_uevent_socket()
    assert created[0].closed


def test_parse_uevent() -> None:
    """A uevent's KEY=value fields become properties; the summary line is skipped."""
    message = b"change@/devices/x/block/sr0\0ACTION=change\0DEVNAME=sr0\0EMPTY=\0junk\0"

    assert parse_uevent(message) == {"ACTION": "change", "DEVNAME": "sr0", "EMPTY": ""}
