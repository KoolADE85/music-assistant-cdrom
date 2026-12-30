"""Shared fixtures for the CD-ROM provider tests."""

import asyncio
import threading
from typing import Any, ClassVar, NoReturn, Self
from unittest.mock import AsyncMock, MagicMock

import pytest

from cdrom import SUPPORTED_FEATURES, provider
from cdrom.discinfo import DiscInfo
from cdrom.drive import BYTES_PER_FRAME, CdromError, DriveStatus, Toc
from cdrom.parsers import LoadedDisc
from cdrom.provider import CdromProvider

from .helpers import DEVICE_NUMBER, EXAMPLE_DISC_ID, example_toc


class FakeDrive:
    """Stands in for an open drive; the class attributes set what the disc holds."""

    status_value: ClassVar[DriveStatus] = DriveStatus.DISC_OK
    toc: ClassVar[Toc | OSError] = example_toc()
    cd_text: ClassVar[bytes | CdromError | None] = None
    reads: ClassVar[list[tuple[int, int]]] = []
    read_error: ClassVar[OSError | None] = None
    # when set, a read waits for it, so a test can cancel a stream in the middle of a read
    read_gate: ClassVar[threading.Event | None] = None
    # each speed sent, with the number of reads before it
    speeds: ClassVar[list[tuple[int, int]]] = []
    speed_error: ClassVar[OSError | None] = None
    closed: ClassVar[int] = 0

    def __init__(self, device: str) -> None:
        """Open nothing."""
        self.device = device

    def __enter__(self) -> Self:
        """Return the drive."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close the drive."""
        self.close()

    def close(self) -> None:
        """Count the close."""
        FakeDrive.closed += 1

    def device_number(self) -> str:
        """Return the device number of a first SCSI CD drive."""
        return DEVICE_NUMBER

    def status(self) -> DriveStatus:
        """Return the configured status."""
        return self.status_value

    def read_toc(self) -> Toc:
        """Return the configured table of contents, or raise the configured error."""
        if isinstance(self.toc, OSError):
            raise self.toc
        return self.toc

    def read_cd_text(self) -> bytes | None:
        """Return the configured CD-Text, or raise the configured error."""
        if isinstance(self.cd_text, CdromError):
            raise self.cd_text
        return self.cd_text

    def set_speed(self, speed: int) -> None:
        """Record the speed, or raise the configured error."""
        if self.speed_error is not None:
            raise self.speed_error
        self.speeds.append((speed, len(self.reads)))

    def read_audio(self, start: int, frames: int) -> bytes:
        """Record the read and return silence, or raise the configured error."""
        if self.read_gate is not None:
            _ = self.read_gate.wait()
        if self.read_error is not None:
            raise self.read_error
        self.reads.append((start, frames))
        return bytes(frames * BYTES_PER_FRAME)


@pytest.fixture(autouse=True)
def no_real_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test that opens a drive without faking it, rather than read the host's drive."""

    def refuse(device: str) -> NoReturn:
        msg = f"the test opened the real drive {device}; use the fake_drive fixture"
        raise AssertionError(msg)

    monkeypatch.setattr(provider, "Drive", refuse)


@pytest.fixture
def fake_drive(monkeypatch: pytest.MonkeyPatch) -> type[FakeDrive]:
    """Replace the drive with a fake one holding the example disc."""
    FakeDrive.status_value = DriveStatus.DISC_OK
    FakeDrive.toc = example_toc()
    FakeDrive.cd_text = None
    FakeDrive.reads = []
    FakeDrive.read_error = None
    FakeDrive.read_gate = None
    FakeDrive.speeds = []
    FakeDrive.speed_error = None
    FakeDrive.closed = 0
    monkeypatch.setattr(provider, "Drive", FakeDrive)
    return FakeDrive


@pytest.fixture
def options() -> dict[str, Any]:
    """Return the provider's config values; missing keys get their default."""
    return {}


@pytest.fixture
def mass() -> MagicMock:
    """Return a stand-in for the Music Assistant server."""
    server = MagicMock()
    server.music.start_sync = AsyncMock()
    server.player_queues.play_media = AsyncMock()
    return server


@pytest.fixture
def manifest() -> MagicMock:
    """Return a stand-in for the provider's manifest."""
    provider_manifest = MagicMock()
    provider_manifest.domain = "cdrom"
    return provider_manifest


@pytest.fixture
def config(options: dict[str, Any]) -> MagicMock:
    """Return a stand-in for the provider's config, answering from the options."""
    provider_config = MagicMock()
    provider_config.instance_id = "cdrom--test"
    provider_config.get_value.side_effect = lambda key, default=None: options.get(key, default)
    return provider_config


@pytest.fixture
def cd_provider(mass: MagicMock, manifest: MagicMock, config: MagicMock) -> CdromProvider:
    """Return a provider with mocked dependencies and the example disc in the drive."""
    prov = CdromProvider(mass, manifest, config, SUPPORTED_FEATURES)
    prov._device = "/dev/cdrom"
    prov._device_number = DEVICE_NUMBER
    prov._speed_lock = asyncio.Lock()
    prov._disc = LoadedDisc(
        disc_id=EXAMPLE_DISC_ID,
        toc=example_toc(),
        info=DiscInfo(title="Example Album"),
    )
    return prov
