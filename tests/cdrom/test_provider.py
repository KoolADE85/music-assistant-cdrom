"""Tests for the CD-ROM provider."""

import asyncio
import errno
import logging
import socket
import threading
from dataclasses import replace
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientError, ClientResponseError
from music_assistant.models.player import Player
from music_assistant_models.enums import (
    ExternalID,
    MediaType,
    PlaybackState,
    PlayerType,
    QueueOption,
)
from music_assistant_models.errors import (
    MediaNotFoundError,
    MusicAssistantError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    SetupFailedError,
    UnsupportedSystemError,
)

import cdrom
from cdrom import SUPPORTED_FEATURES, provider
from cdrom.constants import (
    AUTOPLAY_LAST_ACTIVE_PLAYER,
    CONF_AUTOPLAY,
    CONF_AUTOPLAY_PLAYER,
    CONF_MUSICBRAINZ_LOOKUP,
    CONF_READ_SPEED,
    READ_SPEED_DEFAULT,
)
from cdrom.discinfo import Credit, DiscInfo
from cdrom.drive import (
    BYTES_PER_FRAME,
    FRAMES_PER_SECOND,
    SESSION_GAP_FRAMES,
    CdromError,
    DriveStatus,
    TocTrack,
)
from cdrom.parsers import LoadedDisc, cd_release_id, track_item_id
from cdrom.provider import CdromProvider

from .conftest import FakeDrive
from .helpers import (
    DEVICE_NUMBER,
    EXAMPLE_DISC_ID,
    EXAMPLE_RELEASE_ID,
    EXAMPLE_TRACK_COUNT,
    cd_text_packs,
    example_toc,
    load_fixture,
)

SEEK_SECONDS = 10
MEDIA_CHANGE = (
    b"change@/devices/x/block/sr0\0ACTION=change\0MAJOR=11\0MINOR=0\0DEVNAME=sr0\0"
    b"DISK_MEDIA_CHANGE=1\0"
)


class FakeResponse:
    """Stands in for an aiohttp response used as an async context manager."""

    def __init__(
        self, status: int, body: object = None, headers: dict[str, str] | None = None
    ) -> None:
        """Answer with the given status, JSON body and headers."""
        self.status = status
        self.body = body
        self.headers = headers or {}

    async def __aenter__(self) -> FakeResponse:
        """Return the response."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Release nothing."""

    async def json(self, **_kwargs: object) -> object:
        """Return the JSON body."""
        return self.body

    def raise_for_status(self) -> None:
        """Raise for an error status, like aiohttp."""
        if self.status >= HTTPStatus.BAD_REQUEST:
            raise ClientResponseError(MagicMock(), (), status=self.status)


@pytest.fixture
def queues(cd_provider: CdromProvider, mass: MagicMock) -> dict[str, SimpleNamespace]:
    """Give the provider two available players: player_a (used last) and player_b."""
    found = {
        "player_a": SimpleNamespace(
            queue_id="player_a",
            display_name="Player A",
            available=True,
            state=PlaybackState.IDLE,
            elapsed_time_last_updated=200.0,
        ),
        "player_b": SimpleNamespace(
            queue_id="player_b",
            display_name="Player B",
            available=True,
            state=PlaybackState.IDLE,
            elapsed_time_last_updated=100.0,
        ),
    }
    mass.players.all_players.return_value = [
        SimpleNamespace(player_id=queue_id, type=PlayerType.PLAYER, name=queue_id)
        for queue_id in found
    ]
    mass.player_queues.get.side_effect = found.get

    async def play_media(queue_id: str, media: Any, **_kwargs: object) -> None:
        # like MA's media resolver, ask the provider for the tracks of the album
        del queue_id
        await cd_provider.get_album_tracks(media.item_id)

    mass.player_queues.play_media.side_effect = play_media
    return found


def _played_on(mass: MagicMock) -> tuple[str, QueueOption] | None:
    call = mass.player_queues.play_media.await_args
    if call is None:
        return None
    queue_id, album = call.args
    assert album.item_id == EXAMPLE_DISC_ID
    return str(queue_id), QueueOption(call.kwargs["option"])


async def _insert_disc(
    cd_provider: CdromProvider,
    mass: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    inserted: bool = True,
) -> None:
    disc = cd_provider._disc
    assert disc is not None
    monkeypatch.setattr(cd_provider, "_read_disc", MagicMock(return_value=(disc.disc_id, disc.toc)))
    monkeypatch.setattr(cd_provider, "_get_musicbrainz_disc", AsyncMock(return_value=None))
    monkeypatch.setattr(cd_provider, "_read_cd_text", MagicMock(return_value=None))
    tasks: list[asyncio.Task[None]] = []

    def create_task(target: Any, *args: object, **_kwargs: object) -> asyncio.Task[None]:
        tasks.append(asyncio.ensure_future(target(*args)))
        return tasks[-1]

    mass.create_task = create_task
    # run the load as the provider does, so waiting for the disc waits for this load
    cd_provider._disc_task = asyncio.ensure_future(cd_provider._load_disc(inserted=inserted))
    tasks.append(cd_provider._disc_task)
    async with asyncio.timeout(1):
        while not all(task.done() for task in tasks):
            await asyncio.gather(*tasks)


def _player(player_id: str, name: str, player_type: PlayerType = PlayerType.PLAYER) -> MagicMock:
    """Return a stand-in that only has the attributes a real player has."""
    player = MagicMock(spec=Player)
    player.player_id = player_id
    player.name = name
    player.type = player_type
    return player


async def test_setup_returns_the_provider(
    mass: MagicMock, manifest: MagicMock, config: MagicMock
) -> None:
    """On Linux the setup returns the provider."""
    instance = await cdrom.setup(mass, manifest, config)

    assert isinstance(instance, CdromProvider)


async def test_setup_needs_linux(
    mass: MagicMock, manifest: MagicMock, config: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anywhere but Linux the setup fails: there is no Linux CD-ROM driver."""
    monkeypatch.setattr(cdrom.sys, "platform", "darwin")

    with pytest.raises(UnsupportedSystemError):
        await cdrom.setup(mass, manifest, config)


@pytest.mark.usefixtures("fake_drive")
async def test_init_watches_the_drive_until_unload(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setup listens for disc changes and loads the disc; unload stops both."""
    ours, kernel = socket.socketpair()
    ours.setblocking(False)  # as the real uevent socket
    monkeypatch.setattr(provider, "open_uevent_socket", lambda: ours)
    monkeypatch.setattr(cd_provider, "_warn_if_kernel_does_not_poll", MagicMock())
    load_task = MagicMock()
    mass.create_task.return_value = load_task

    await cd_provider.handle_async_init()
    kernel.send(MEDIA_CHANGE)
    await asyncio.sleep(0.01)

    # the first load, then the disc change, which counts as an insert
    assert [call.args[1] for call in mass.create_task.call_args_list] == [False, True]
    await cd_provider.unload()
    assert ours.fileno() == -1
    load_task.cancel.assert_called_once()
    kernel.close()


async def test_unload_without_init_is_harmless(cd_provider: CdromProvider) -> None:
    """A provider whose setup failed early can still be unloaded."""
    await cd_provider.unload()


async def test_init_fails_without_drive(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drive that can not be opened fails the setup."""

    def no_drive(device: str) -> FakeDrive:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", device)

    monkeypatch.setattr(provider, "Drive", no_drive)
    del fake_drive

    with pytest.raises(SetupFailedError, match="No such file or directory"):
        await cd_provider.handle_async_init()


@pytest.mark.usefixtures("fake_drive")
async def test_init_fails_without_uevents(
    cd_provider: CdromProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the kernel's device events the setup fails: disc changes would go unnoticed."""

    def no_socket() -> socket.socket:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(provider, "open_uevent_socket", no_socket)
    monkeypatch.setattr(cd_provider, "_warn_if_kernel_does_not_poll", MagicMock())

    with pytest.raises(SetupFailedError, match="Operation not permitted"):
        await cd_provider.handle_async_init()


@pytest.fixture
def sysfs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Return an empty sysfs for the provider, whose drive is device 11:0."""
    monkeypatch.setattr(provider, "_SYSFS", tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    ("poll_msecs", "warns"),
    [(("2000", None), False), (("0", None), True), (("-1", "0"), True), (("-1", "2000"), False)],
)
def test_warns_when_the_kernel_does_not_poll(
    cd_provider: CdromProvider,
    sysfs: Path,
    caplog: pytest.LogCaptureFixture,
    poll_msecs: tuple[str, str | None],
    warns: bool,
) -> None:
    """Without polling, the kernel reports no disc changes, which is worth a warning."""
    drive_msecs, default_msecs = poll_msecs
    (sysfs / "dev" / "block" / DEVICE_NUMBER).mkdir(parents=True)
    (sysfs / "dev" / "block" / DEVICE_NUMBER / "events_poll_msecs").write_text(f"{drive_msecs}\n")
    if default_msecs is not None:
        parameters = sysfs / "module" / "block" / "parameters"
        parameters.mkdir(parents=True)
        (parameters / "events_dfl_poll_msecs").write_text(f"{default_msecs}\n")

    with caplog.at_level(logging.WARNING):
        cd_provider._warn_if_kernel_does_not_poll()

    assert ("does not poll" in caplog.text) == warns


@pytest.mark.usefixtures("sysfs")
def test_no_sysfs_is_not_a_warning(
    cd_provider: CdromProvider, caplog: pytest.LogCaptureFixture
) -> None:
    """When the kernel does not say whether it polls the drive, nothing is warned about."""
    with caplog.at_level(logging.WARNING):
        cd_provider._warn_if_kernel_does_not_poll()

    assert caplog.text == ""


async def test_library_holds_the_disc(cd_provider: CdromProvider) -> None:
    """The disc in the drive is the library: one album with all its tracks."""
    albums = [album async for album in cd_provider.get_library_albums()]
    tracks = [track async for track in cd_provider.get_library_tracks()]

    assert [album.item_id for album in albums] == [EXAMPLE_DISC_ID]
    assert len(tracks) == EXAMPLE_TRACK_COUNT
    assert tracks[0].item_id == track_item_id(EXAMPLE_DISC_ID, 1)


async def test_library_artists_are_the_credited_ones(cd_provider: CdromProvider) -> None:
    """The artists of the library are those credited on the disc, each found by id."""
    cd_provider._disc = LoadedDisc(
        EXAMPLE_DISC_ID, example_toc(), DiscInfo(artists=(Credit("Example Artist"),))
    )

    artists = [artist async for artist in cd_provider.get_library_artists()]

    assert [artist.name for artist in artists] == ["Example Artist"]
    assert (await cd_provider.get_artist(artists[0].item_id)).name == "Example Artist"
    with pytest.raises(MediaNotFoundError):
        await cd_provider.get_artist("somebody else")


async def test_empty_drive_has_empty_library(cd_provider: CdromProvider) -> None:
    """Without a disc the library is empty, so a sync removes the previous disc."""
    cd_provider._disc = None

    assert [album async for album in cd_provider.get_library_albums()] == []
    assert [track async for track in cd_provider.get_library_tracks()] == []
    assert [artist async for artist in cd_provider.get_library_artists()] == []
    with pytest.raises(MediaNotFoundError):
        await cd_provider.get_album(EXAMPLE_DISC_ID)


async def test_other_disc_is_not_found(cd_provider: CdromProvider) -> None:
    """A track of a disc that is no longer in the drive can not be played."""
    with pytest.raises(MediaNotFoundError):
        await cd_provider.get_stream_details(track_item_id("other-disc", 1), MediaType.TRACK)


async def test_track_numbers_beyond_the_disc_are_not_found(cd_provider: CdromProvider) -> None:
    """A track number the disc does not have is not found."""
    with pytest.raises(MediaNotFoundError):
        await cd_provider.get_track(track_item_id(EXAMPLE_DISC_ID, 99))


async def test_data_track_does_not_stream(cd_provider: CdromProvider) -> None:
    """The data track of a CD-Extra disc is no audio and can not be played."""
    toc = example_toc()
    data_start = toc.lead_out + SESSION_GAP_FRAMES
    cd_extra = replace(
        toc,
        last_track=toc.last_track + 1,
        lead_out=data_start + 30000,
        tracks=(*toc.tracks, TocTrack(number=toc.last_track + 1, start=data_start, is_audio=False)),
    )
    cd_provider._disc = LoadedDisc(EXAMPLE_DISC_ID, cd_extra, DiscInfo())

    with pytest.raises(MediaNotFoundError):
        await cd_provider.get_stream_details(
            track_item_id(EXAMPLE_DISC_ID, cd_extra.last_track), MediaType.TRACK
        )


async def test_stream_reads_the_track(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive]
) -> None:
    """A track streams from its first frame up to the next track."""
    toc = example_toc()
    details = await cd_provider.get_stream_details(
        track_item_id(EXAMPLE_DISC_ID, 2), MediaType.TRACK
    )

    audio = b"".join([chunk async for chunk in cd_provider.get_audio_stream(details)])

    assert fake_drive.reads[0][0] == toc.tracks[1].start
    assert len(audio) == (toc.tracks[2].start - toc.tracks[1].start) * BYTES_PER_FRAME
    assert details.duration == (toc.tracks[2].start - toc.tracks[1].start) // FRAMES_PER_SECOND
    assert fake_drive.closed == 1


async def test_stream_read_error_is_logged_and_raised(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive], caplog: pytest.LogCaptureFixture
) -> None:
    """A failed read ends the stream with its error, logs where and when, and closes the drive."""
    caplog.set_level(logging.DEBUG)
    toc = example_toc()
    details = await cd_provider.get_stream_details(
        track_item_id(EXAMPLE_DISC_ID, toc.first_track), MediaType.TRACK
    )
    fake_drive.read_error = OSError(errno.EIO, "Input/output error")

    with pytest.raises(OSError, match="Input/output error"):
        _ = [chunk async for chunk in cd_provider.get_audio_stream(details)]

    assert "Read 1 of the stream failed" in caplog.text
    assert fake_drive.closed == 1


def _config_with(options: dict[str, Any]) -> MagicMock:
    """Return a new config, as Music Assistant passes it to update_config: the old one stays."""
    new_config = MagicMock()
    new_config.get_value.side_effect = lambda key, default=None: options.get(key, default)
    return new_config


async def _play_first_track(cd_provider: CdromProvider) -> None:
    """Stream the first track to its end."""
    details = await cd_provider.get_stream_details(
        track_item_id(EXAMPLE_DISC_ID, example_toc().first_track), MediaType.TRACK
    )
    _ = [chunk async for chunk in cd_provider.get_audio_stream(details)]


async def test_stream_leaves_the_speed_alone_by_default(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive]
) -> None:
    """With the drive's maximum chosen and never changed, no speed is sent at all."""
    await _play_first_track(cd_provider)

    assert fake_drive.speeds == []


@pytest.mark.parametrize("options", [{CONF_READ_SPEED: "8"}])
async def test_stream_sends_the_chosen_speed_before_reading(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive]
) -> None:
    """A chosen speed is sent before the first read of every stream."""
    await _play_first_track(cd_provider)
    await _play_first_track(cd_provider)

    first_stream_reads = len(fake_drive.reads) // 2
    assert fake_drive.speeds == [(8, 0), (8, first_stream_reads)]


@pytest.mark.parametrize("options", [{CONF_READ_SPEED: "8"}])
async def test_back_to_maximum_is_sent_once(
    cd_provider: CdromProvider,
    fake_drive: type[FakeDrive],
) -> None:
    """Going back to the drive's maximum sends it on save, and then never again."""
    new_config = _config_with({CONF_READ_SPEED: READ_SPEED_DEFAULT})
    await cd_provider.update_config(new_config, {f"values/{CONF_READ_SPEED}"})
    await _play_first_track(cd_provider)
    await _play_first_track(cd_provider)

    assert fake_drive.speeds == [(0, 0)]


async def test_saved_speed_is_sent_right_away(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive]
) -> None:
    """With no stream reading, a saved speed goes to the drive at once."""
    await cd_provider.update_config(
        _config_with({CONF_READ_SPEED: "8"}), {f"values/{CONF_READ_SPEED}"}
    )

    assert fake_drive.speeds == [(8, 0)]
    assert fake_drive.closed == 1


@pytest.mark.parametrize("options", [{CONF_READ_SPEED: "8"}])
async def test_saved_speed_waits_for_a_reading_stream(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive]
) -> None:
    """While a stream reads, a saved maximum waits for the next stream, which sends it."""
    cd_provider._open_streams = 1
    new_config = _config_with({CONF_READ_SPEED: READ_SPEED_DEFAULT})
    await cd_provider.update_config(new_config, {f"values/{CONF_READ_SPEED}"})
    assert fake_drive.speeds == []
    cd_provider._open_streams = 0

    await _play_first_track(cd_provider)

    assert fake_drive.speeds == [(0, 0)]


async def test_saved_speed_with_unopenable_drive_is_logged(
    cd_provider: CdromProvider, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A drive that can not be opened on save is logged; the next stream sends the speed."""

    def refuse(device: str) -> NoReturn:
        raise OSError(errno.ENOENT, "No such file or directory", device)

    monkeypatch.setattr(provider, "Drive", refuse)

    await cd_provider.update_config(
        _config_with({CONF_READ_SPEED: "8"}), {f"values/{CONF_READ_SPEED}"}
    )

    assert "Can not open the drive to set the read speed" in caplog.text


@pytest.mark.usefixtures("fake_drive")
async def test_speed_change_does_not_reload(cd_provider: CdromProvider, mass: MagicMock) -> None:
    """A changed speed is taken as is: a reload would forget a speed still to restore."""
    new_config = _config_with({CONF_READ_SPEED: "4"})
    await cd_provider.update_config(new_config, {f"values/{CONF_READ_SPEED}"})

    mass.call_later.assert_not_called()
    assert cd_provider.config is new_config
    assert not cd_provider._restore_maximum_speed


async def test_other_changes_reload(
    cd_provider: CdromProvider, mass: MagicMock, config: MagicMock
) -> None:
    """Any other change goes to Music Assistant's handling, which reloads the provider."""
    changed = {f"values/{CONF_READ_SPEED}", f"values/{CONF_MUSICBRAINZ_LOOKUP}"}

    await cd_provider.update_config(config, changed)

    mass.call_later.assert_called_once()


@pytest.mark.parametrize("options", [{CONF_READ_SPEED: "8"}])
async def test_speed_error_is_logged_and_playback_goes_on(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive], caplog: pytest.LogCaptureFixture
) -> None:
    """A drive that refuses the speed still plays, at whatever speed it reads."""
    fake_drive.speed_error = OSError(errno.EINVAL, "Invalid argument")

    await _play_first_track(cd_provider)

    assert "Can not set the read speed" in caplog.text
    assert fake_drive.reads


@pytest.mark.parametrize("options", [{CONF_READ_SPEED: "8"}])
async def test_failed_restore_is_tried_again(
    cd_provider: CdromProvider,
    fake_drive: type[FakeDrive],
) -> None:
    """A maximum that could not be restored on save is sent again with the next stream."""
    fake_drive.speed_error = OSError(errno.EIO, "Input/output error")
    new_config = _config_with({CONF_READ_SPEED: READ_SPEED_DEFAULT})
    await cd_provider.update_config(new_config, {f"values/{CONF_READ_SPEED}"})
    fake_drive.speed_error = None

    await _play_first_track(cd_provider)
    await _play_first_track(cd_provider)

    assert fake_drive.speeds == [(0, 0)]


async def test_abandoned_read_is_logged(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive], caplog: pytest.LogCaptureFixture
) -> None:
    """A read the stream gives up on is logged with where it was and how long it ran."""
    caplog.set_level(logging.DEBUG)
    gate = threading.Event()
    fake_drive.read_gate = gate
    stream = asyncio.create_task(_play_first_track(cd_provider))
    await asyncio.sleep(0.05)

    _ = stream.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stream
    gate.set()

    assert "Read 1 of the stream abandoned" in caplog.text
    assert "had an abandoned read" in caplog.text
    assert fake_drive.closed == 1


class _ReadClock:
    """A clock for the provider that each fake read moves on by the next given duration."""

    def __init__(self, durations: list[float]) -> None:
        """Take the durations of the first reads; later reads take 0.1 s."""
        self.now = 0.0
        self.durations = durations

    def monotonic(self) -> float:
        """Return the current time."""
        return self.now

    def read(self) -> None:
        """Pass the time of one read."""
        self.now += self.durations.pop(0) if self.durations else 0.1


def _time_reads(
    monkeypatch: pytest.MonkeyPatch, fake_drive: type[FakeDrive], durations: list[float]
) -> None:
    """Make the fake drive's reads take the given durations on the provider's clock."""
    clock = _ReadClock(durations)
    monkeypatch.setattr(provider, "time", clock)
    read_audio = fake_drive.read_audio

    def timed_read(drive: FakeDrive, start: int, frames: int) -> bytes:
        clock.read()
        return read_audio(drive, start, frames)

    monkeypatch.setattr(fake_drive, "read_audio", timed_read)


async def test_clean_track_logs_no_summary(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive], caplog: pytest.LogCaptureFixture
) -> None:
    """A track read without trouble adds nothing to the log at the normal level."""
    caplog.set_level(logging.INFO)

    await _play_first_track(cd_provider)

    assert fake_drive.reads
    assert "had" not in caplog.text


@pytest.mark.parametrize("options", [{CONF_READ_SPEED: "8"}])
async def test_slow_reads_after_spin_up_are_summed_up(
    cd_provider: CdromProvider,
    fake_drive: type[FakeDrive],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Slow reads once the drive has spun up get one line; the spin-up's slow reads do not."""
    caplog.set_level(logging.INFO)
    _time_reads(monkeypatch, fake_drive, [2.5, 1.0, 0.1, 3.8, 0.1, 2.9])

    await _play_first_track(cd_provider)

    assert "Track 1, read at 8x, had 2 slow reads (3.8 s, 2.9 s)" in caplog.text


async def test_failed_read_is_summed_up(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive], caplog: pytest.LogCaptureFixture
) -> None:
    """A failed read is a warning and is named in the track's line."""
    caplog.set_level(logging.INFO)
    fake_drive.read_error = OSError(errno.EIO, "Input/output error")

    with pytest.raises(OSError, match="Input/output error"):
        await _play_first_track(cd_provider)

    assert any(
        record.levelno == logging.WARNING and "failed" in record.getMessage()
        for record in caplog.records
    )
    assert "Track 1, read at the disc drive default, had a failed read" in caplog.text


async def test_stream_seeks(cd_provider: CdromProvider, fake_drive: type[FakeDrive]) -> None:
    """Seeking starts the read at the frame of the requested second."""
    toc = example_toc()
    details = await cd_provider.get_stream_details(
        track_item_id(EXAMPLE_DISC_ID, toc.last_track), MediaType.TRACK
    )

    stream = cd_provider.get_audio_stream(details, SEEK_SECONDS)
    audio = b"".join([chunk async for chunk in stream])

    assert fake_drive.reads[0][0] == toc.tracks[-1].start + SEEK_SECONDS * FRAMES_PER_SECOND
    expected_frames = toc.lead_out - toc.tracks[-1].start - SEEK_SECONDS * FRAMES_PER_SECOND
    assert len(audio) == expected_frames * BYTES_PER_FRAME


async def test_read_disc_returns_id_and_toc(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive]
) -> None:
    """An audio disc is read as its disc id and table of contents, without its CD-Text."""
    fake_drive.cd_text = CdromError(errno.EIO, "CD-Text must not be read here")

    assert cd_provider._read_disc() == (EXAMPLE_DISC_ID, example_toc())


def test_read_cd_text(cd_provider: CdromProvider, fake_drive: type[FakeDrive]) -> None:
    """The CD-Text is read as its raw packs."""
    fake_drive.cd_text = b"packs"

    assert cd_provider._read_cd_text() == b"packs"


@pytest.mark.parametrize("status", [DriveStatus.NO_DISC, DriveStatus.TRAY_OPEN])
def test_read_disc_without_disc(
    cd_provider: CdromProvider, fake_drive: type[FakeDrive], status: DriveStatus
) -> None:
    """An empty drive or an open tray holds no disc."""
    fake_drive.status_value = status

    assert cd_provider._read_disc() is None


def test_read_disc_that_vanishes(cd_provider: CdromProvider, fake_drive: type[FakeDrive]) -> None:
    """A disc ejected while its table of contents is read counts as no disc."""
    fake_drive.toc = OSError(errno.ENOMEDIUM, "No medium found")

    assert cd_provider._read_disc() is None


def test_read_disc_error(cd_provider: CdromProvider, fake_drive: type[FakeDrive]) -> None:
    """Any other read error is raised."""
    fake_drive.toc = OSError(errno.EIO, "Input/output error")

    with pytest.raises(OSError, match="Input/output error"):
        cd_provider._read_disc()


def test_read_data_disc(cd_provider: CdromProvider, fake_drive: type[FakeDrive]) -> None:
    """A disc without audio tracks is no audio CD."""
    toc = example_toc()
    fake_drive.toc = replace(toc, tracks=(TocTrack(number=1, start=0, is_audio=False),))

    assert cd_provider._read_disc() is None


def test_unreadable_cd_text(cd_provider: CdromProvider, fake_drive: type[FakeDrive]) -> None:
    """A CD-Text read error leaves the disc without CD-Text."""
    fake_drive.cd_text = CdromError(errno.EIO, "READ TOC (CD-Text) failed")

    assert cd_provider._read_cd_text() is None


async def test_musicbrainz_wins_over_cd_text(
    cd_provider: CdromProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the lookup on, MusicBrainz metadata is used when MusicBrainz knows the disc."""
    fixture = load_fixture("discid_example.json")
    monkeypatch.setattr(cd_provider, "_get_musicbrainz_disc", AsyncMock(return_value=fixture))
    read_cd_text = MagicMock(return_value=cd_text_packs(0x80, ["CD-Text Title"]))
    monkeypatch.setattr(cd_provider, "_read_cd_text", read_cd_text)

    info = await cd_provider._lookup_disc_info(EXAMPLE_DISC_ID, example_toc())

    assert info.title == "Example Album"
    assert info.mb_release_id is not None
    read_cd_text.assert_not_called()


async def test_cd_text_when_musicbrainz_fails(
    cd_provider: CdromProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the lookup fails, the CD-Text titles are used."""
    failing = AsyncMock(side_effect=ClientError("network down"))
    monkeypatch.setattr(cd_provider, "_get_musicbrainz_disc", failing)
    cd_text = cd_text_packs(0x80, ["CD-Text Title"])
    monkeypatch.setattr(cd_provider, "_read_cd_text", MagicMock(return_value=cd_text))

    info = await cd_provider._lookup_disc_info(EXAMPLE_DISC_ID, example_toc())

    assert info.title == "CD-Text Title"


@pytest.mark.parametrize("options", [{CONF_MUSICBRAINZ_LOOKUP: False}])
async def test_lookup_off_skips_musicbrainz(
    cd_provider: CdromProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the lookup off, MusicBrainz is not asked."""
    lookup = AsyncMock()
    monkeypatch.setattr(cd_provider, "_get_musicbrainz_disc", lookup)
    monkeypatch.setattr(cd_provider, "_read_cd_text", MagicMock(return_value=None))

    info = await cd_provider._lookup_disc_info(EXAMPLE_DISC_ID, example_toc())

    lookup.assert_not_called()
    assert info == DiscInfo()


def _run_tasks(mass: MagicMock) -> list[asyncio.Future[None]]:
    """Make MA's create_task run its target, and return the started tasks."""
    background: list[asyncio.Future[None]] = []

    def create_task(target: Any, *args: object, **_kwargs: object) -> asyncio.Future[None]:
        background.append(asyncio.ensure_future(target(*args) if callable(target) else target))
        return background[-1]

    mass.create_task.side_effect = create_task
    return background


async def test_musicbrainz_lookup_is_cached(cd_provider: CdromProvider, mass: MagicMock) -> None:
    """The lookup goes through MA's cache, and asks MusicBrainz on a cache miss."""
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    mass.http_session.get.return_value = FakeResponse(200, {"releases": []})
    background = _run_tasks(mass)

    assert await cd_provider._get_musicbrainz_disc(EXAMPLE_DISC_ID) == {"releases": []}
    await asyncio.gather(*background)
    mass.cache.set.assert_awaited_once()


async def test_unknown_disc_is_not_cached(cd_provider: CdromProvider, mass: MagicMock) -> None:
    """A stored "not found" is asked again, and a new "not found" is not stored."""
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, True, True))
    mass.cache.set = AsyncMock()
    background = _run_tasks(mass)
    mass.http_session.get.return_value = FakeResponse(404, {})

    assert await cd_provider._get_musicbrainz_disc(EXAMPLE_DISC_ID) is None
    await asyncio.gather(*background)
    mass.http_session.get.assert_called_once()
    mass.cache.set.assert_not_awaited()


async def test_failed_lookup_is_not_cached(cd_provider: CdromProvider, mass: MagicMock) -> None:
    """A lookup that fails is not stored, so the next insert asks again."""
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    background = _run_tasks(mass)
    mass.http_session.get.return_value = FakeResponse(500, {})

    with pytest.raises(ClientResponseError):
        await cd_provider._get_musicbrainz_disc(EXAMPLE_DISC_ID)
    await asyncio.gather(*background, return_exceptions=True)
    mass.cache.set.assert_not_awaited()


async def test_musicbrainz_unknown_disc(cd_provider: CdromProvider, mass: MagicMock) -> None:
    """A disc id MusicBrainz does not know gives no data."""
    mass.http_session.get.return_value = FakeResponse(404)

    assert await cd_provider._fetch_musicbrainz_disc(EXAMPLE_DISC_ID) is None


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (FakeResponse(429, headers={"Retry-After": "5"}), RateLimited),
        (FakeResponse(503), ResourceTemporarilyUnavailable),
        (FakeResponse(500), ClientResponseError),
    ],
)
async def test_musicbrainz_errors(
    cd_provider: CdromProvider,
    mass: MagicMock,
    response: FakeResponse,
    error: type[Exception],
) -> None:
    """Rate limits and outages are raised for the throttler to retry; other errors as such."""
    mass.http_session.get.return_value = response

    with pytest.raises(error):
        await cd_provider._fetch_musicbrainz_disc(EXAMPLE_DISC_ID)


async def test_album_from_musicbrainz_has_cover_and_ids(
    cd_provider: CdromProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A MusicBrainz match gives the album its cover art and MusicBrainz ids."""
    fixture = load_fixture("discid_example.json")
    monkeypatch.setattr(cd_provider, "_get_musicbrainz_disc", AsyncMock(return_value=fixture))
    info = await cd_provider._lookup_disc_info(EXAMPLE_DISC_ID, example_toc())
    cd_provider._disc = LoadedDisc(EXAMPLE_DISC_ID, example_toc(), info)

    album = await cd_provider.get_album(EXAMPLE_DISC_ID)
    track = await cd_provider.get_track(track_item_id(EXAMPLE_DISC_ID, 4))

    assert album.get_external_id(ExternalID.MB_ALBUM) == EXAMPLE_RELEASE_ID
    assert album.get_external_id(ExternalID.MB_RELEASEGROUP) is not None
    assert album.metadata.images is not None
    assert album.metadata.images[0].path.endswith("/front-500")
    assert [artist.name for artist in album.artists] == ["Example Artist"]
    assert track.name == "Example Track 4"


async def test_unknown_disc_gets_placeholder_names(cd_provider: CdromProvider) -> None:
    """Without any metadata, the album and tracks get placeholder names."""
    track = await cd_provider.get_track(track_item_id(EXAMPLE_DISC_ID, 3))
    cd_provider._disc = LoadedDisc(EXAMPLE_DISC_ID, example_toc(), DiscInfo())
    album = await cd_provider.get_album(EXAMPLE_DISC_ID)

    assert track.name == "Track 3"
    assert album.get_external_id(ExternalID.MB_ALBUM) == EXAMPLE_RELEASE_ID
    assert album.name == "Audio CD"
    assert [artist.name for artist in album.artists] == ["[unknown]"]


async def test_disc_change_starts_library_sync(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ejecting the disc syncs the library, so the album disappears."""
    cd_provider._library_synced = True
    cd_provider._synced_disc_id = EXAMPLE_DISC_ID
    monkeypatch.setattr(cd_provider, "_read_disc", MagicMock(return_value=None))

    await cd_provider._load_disc(inserted=False)

    assert cd_provider._disc is None
    mass.music.start_sync.assert_awaited_once()


async def test_same_disc_does_not_sync(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading the same disc again does not sync the library."""
    cd_provider._library_synced = True
    cd_provider._synced_disc_id = EXAMPLE_DISC_ID
    toc = example_toc()
    monkeypatch.setattr(cd_provider, "_read_disc", MagicMock(return_value=(EXAMPLE_DISC_ID, toc)))
    monkeypatch.setattr(cd_provider, "_get_musicbrainz_disc", AsyncMock(return_value=None))
    monkeypatch.setattr(cd_provider, "_read_cd_text", MagicMock(return_value=None))

    await cd_provider._load_disc(inserted=False)

    mass.music.start_sync.assert_not_awaited()


async def test_interrupted_load_still_syncs(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A load that was cancelled before its sync does not hide the change from the library."""
    cd_provider._library_synced = True
    cd_provider._synced_disc_id = EXAMPLE_DISC_ID
    # the cancelled load had already cleared the disc but not started the sync
    cd_provider._disc = None
    monkeypatch.setattr(cd_provider, "_read_disc", MagicMock(return_value=None))

    await cd_provider._load_disc(inserted=False)

    mass.music.start_sync.assert_awaited_once()


async def test_first_load_always_syncs(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first load syncs even without a disc, to drop a disc ejected while MA was down."""
    cd_provider._disc = None
    monkeypatch.setattr(cd_provider, "_read_disc", MagicMock(return_value=None))

    await cd_provider._load_disc(inserted=False)

    mass.music.start_sync.assert_awaited_once()


@pytest.fixture
def second_provider(mass: MagicMock, manifest: MagicMock) -> CdromProvider:
    """Return a second provider instance, for a second drive holding the same disc."""
    second_config = MagicMock()
    second_config.instance_id = "cdrom--second"
    second_config.get_value.side_effect = lambda _key, default=None: default
    prov = CdromProvider(mass, manifest, second_config, SUPPORTED_FEATURES)
    prov._device = "/dev/sr1"
    prov._device_number = "11:1"
    prov._disc = LoadedDisc(EXAMPLE_DISC_ID, example_toc(), DiscInfo())
    return prov


def test_instances_only_react_to_their_own_drive(
    cd_provider: CdromProvider,
    second_provider: CdromProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disc change in the second drive reloads the second instance only."""
    second_drive_change = MEDIA_CHANGE.replace(b"MINOR=0", b"MINOR=1")
    loads: dict[str, MagicMock] = {}
    for prov in (cd_provider, second_provider):
        uevents = MagicMock()
        uevents.recv.side_effect = [second_drive_change, BlockingIOError]
        prov._uevent_socket = uevents
        loads[prov.instance_id] = MagicMock()
        monkeypatch.setattr(prov, "_start_disc_load", loads[prov.instance_id])

        prov._on_uevent()

    loads[cd_provider.instance_id].assert_not_called()
    loads[second_provider.instance_id].assert_called_once_with(inserted=True)


async def test_instances_map_their_items_to_themselves(
    cd_provider: CdromProvider, second_provider: CdromProvider
) -> None:
    """Each instance's album belongs to that instance, so MA keeps the two drives apart."""
    first = [album async for album in cd_provider.get_library_albums()]
    second = [album async for album in second_provider.get_library_albums()]

    assert [m.provider_instance for m in first[0].provider_mappings] == ["cdrom--test"]
    assert [m.provider_instance for m in second[0].provider_mappings] == ["cdrom--second"]


def test_uevent_only_reacts_to_media_change_of_own_drive(
    cd_provider: CdromProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a media change event of the configured drive reloads the disc."""
    messages = [
        b"change@/devices/x/block/sr1\0ACTION=change\0MAJOR=11\0MINOR=1\0DEVNAME=sr1\0"
        b"DISK_MEDIA_CHANGE=1\0",
        b"change@/devices/x/block/sr0\0ACTION=change\0MAJOR=11\0MINOR=0\0DEVNAME=sr0\0SYNTH_UUID=0\0",
    ]
    uevents = MagicMock()
    uevents.recv.side_effect = [*messages, BlockingIOError]
    cd_provider._uevent_socket = uevents
    start_disc_load = MagicMock()
    monkeypatch.setattr(cd_provider, "_start_disc_load", start_disc_load)

    cd_provider._on_uevent()
    start_disc_load.assert_not_called()

    uevents.recv.side_effect = [MEDIA_CHANGE, BlockingIOError]
    cd_provider._on_uevent()
    start_disc_load.assert_called_once_with(inserted=True)


def test_cd_release_id_decodes_url_safe_disc_ids() -> None:
    """Disc ids using the URL-safe characters "._-" give a marked, valid release id."""
    assert cd_release_id("QYntZL5k2pG9F4c.hWun_7DQua4-") == "cdda0000-0000-0000-0000-4189ed64be64"


@pytest.mark.usefixtures("queues")
@pytest.mark.parametrize("options", [{CONF_AUTOPLAY: "next", CONF_AUTOPLAY_PLAYER: "player_b"}])
async def test_autoplay_queues_the_disc_on_the_chosen_player(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inserted disc is queued on the chosen player with the chosen queue option."""
    await _insert_disc(cd_provider, mass, monkeypatch)

    assert _played_on(mass) == ("player_b", QueueOption.NEXT)


@pytest.mark.usefixtures("queues")
@pytest.mark.parametrize("options", [{CONF_AUTOPLAY: "replace"}])
async def test_autoplay_is_only_for_inserted_discs(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disc that is already in the drive at startup is not played."""
    await _insert_disc(cd_provider, mass, monkeypatch, inserted=False)

    assert _played_on(mass) is None


@pytest.mark.usefixtures("queues")
async def test_autoplay_is_off_by_default(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the setting an inserted disc is not played."""
    await _insert_disc(cd_provider, mass, monkeypatch)

    assert _played_on(mass) is None


@pytest.mark.parametrize("options", [{CONF_AUTOPLAY: "replace"}])
async def test_autoplay_last_active_player(
    cd_provider: CdromProvider,
    mass: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    queues: dict[str, SimpleNamespace],
) -> None:
    """The last active player is the one playing now, or else the one used most recently."""
    await _insert_disc(cd_provider, mass, monkeypatch)
    assert _played_on(mass) == ("player_a", QueueOption.REPLACE)

    queues["player_b"].state = PlaybackState.PLAYING
    await _insert_disc(cd_provider, mass, monkeypatch)
    assert _played_on(mass) == ("player_b", QueueOption.REPLACE)


@pytest.mark.parametrize("options", [{CONF_AUTOPLAY: "play", CONF_AUTOPLAY_PLAYER: "player_b"}])
async def test_autoplay_skips_an_offline_player(
    cd_provider: CdromProvider,
    mass: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    queues: dict[str, SimpleNamespace],
) -> None:
    """An offline chosen player is not replaced by another one."""
    queues["player_b"].available = False

    await _insert_disc(cd_provider, mass, monkeypatch)

    assert _played_on(mass) is None


@pytest.mark.usefixtures("queues")
@pytest.mark.parametrize("options", [{CONF_AUTOPLAY: "play"}])
async def test_autoplay_without_players(
    cd_provider: CdromProvider, mass: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without any available player nothing is played."""
    mass.players.all_players.return_value = []

    await _insert_disc(cd_provider, mass, monkeypatch)

    assert _played_on(mass) is None


@pytest.mark.usefixtures("queues")
@pytest.mark.parametrize("options", [{CONF_AUTOPLAY: "play", CONF_AUTOPLAY_PLAYER: "player_b"}])
async def test_autoplay_failure_is_logged(
    cd_provider: CdromProvider,
    mass: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A player that refuses the disc is logged, not raised."""
    mass.player_queues.play_media.side_effect = MusicAssistantError("player refused")

    with caplog.at_level(logging.WARNING):
        await _insert_disc(cd_provider, mass, monkeypatch)

    assert "player refused" in caplog.text


@pytest.mark.parametrize("options", [{CONF_AUTOPLAY_PLAYER: "gone"}])
async def test_player_options_list_playback_targets_by_name(
    cd_provider: CdromProvider, mass: MagicMock
) -> None:
    """The player setting lists the players by name and keeps an offline choice."""
    mass.players.all_players.return_value = [
        _player("player_b", "Player B"),
        _player("player_c", "another player"),
        _player("player_b_ap", "Player B (AirPlay)", PlayerType.PROTOCOL),
    ]

    entries = {entry.key: entry for entry in await cd_provider.get_config_entries()}

    assert [(o.value, o.title) for o in entries[CONF_AUTOPLAY_PLAYER].options] == [
        (AUTOPLAY_LAST_ACTIVE_PLAYER, None),
        ("player_c", "another player"),
        ("player_b", "Player B"),
        ("gone", "gone"),
    ]


def test_cd_audio_is_not_a_streaming_service(cd_provider: CdromProvider) -> None:
    """The library holds exactly what is on the disc, so MA must not keep removed items."""
    assert not cd_provider.is_streaming_provider
