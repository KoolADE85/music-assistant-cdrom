"""CD-ROM music provider: plays the audio CD in a local drive."""

from __future__ import annotations

import asyncio
import errno
import socket
import time
from collections.abc import AsyncGenerator
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, final, override

from aiohttp import ClientError, ClientTimeout
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES
from music_assistant.helpers.json import json_loads
from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
)
from music_assistant.models.music_provider import MusicProvider
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ConfigEntryType,
    MediaType,
    PlaybackState,
    QueueOption,
    StreamType,
)
from music_assistant_models.errors import (
    MediaNotFoundError,
    MusicAssistantError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    SetupFailedError,
)
from music_assistant_models.streamdetails import StreamDetails

from .constants import (
    AUTOPLAY_LAST_ACTIVE_PLAYER,
    AUTOPLAY_OFF,
    CD_AUDIO_FORMAT,
    CONF_AUTOPLAY,
    CONF_AUTOPLAY_PLAYER,
    CONF_DEVICE,
    CONF_MUSICBRAINZ_LOOKUP,
    CONF_READ_SPEED,
    DEFAULT_DEVICE,
    MUSICBRAINZ_TIMEOUT,
    MUSICBRAINZ_URL,
    READ_CHUNK_FRAMES,
    READ_SPEED_DEFAULT,
    READ_SPEEDS,
    SLOW_READ_SECONDS,
    TIMED_READS,
    TROUBLE_READ_SECONDS,
)
from .discinfo import DiscInfo, calculate_disc_id, parse_cd_text, parse_musicbrainz_disc
from .drive import (
    FRAMES_PER_SECOND,
    CdromError,
    Drive,
    DriveStatus,
    Toc,
    open_uevent_socket,
    parse_uevent,
)
from .parsers import (
    LoadedDisc,
    parse_album,
    parse_artists,
    parse_tracks,
    split_track_item_id,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import Album, Artist, Track
    from music_assistant_models.player_queue import PlayerQueue

_SYSFS = Path("/sys")
_SYNCED_MEDIA_TYPES = [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK]
_AUTOPLAY_OPTIONS = [
    QueueOption.PLAY,
    QueueOption.REPLACE,
    QueueOption.NEXT,
    QueueOption.REPLACE_NEXT,
    QueueOption.ADD,
]


@final
class CdromProvider(MusicProvider):
    """Plays the audio CD in a local drive, which shows as one album in the library."""

    throttler = ThrottlerManager(rate_limit=1, period=1)
    _device: str
    _device_number: str
    _uevent_socket: socket.socket | None = None
    _disc: LoadedDisc | None = None
    _disc_task: asyncio.Task[None] | None = None
    # the disc the library was last synced for; set only once the sync has started, so a
    # load that is cancelled by the next disc change can not hide the change from the library
    _synced_disc_id: str | None = None
    _library_synced: bool = False
    # set when the read speed goes back to the drive's maximum: the next stream sends it once
    _restore_maximum_speed: bool = False
    # streams with the drive open; a saved speed is only sent right away while there are none
    _open_streams: int = 0
    _speed_lock: asyncio.Lock

    @override
    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the options of this provider."""
        player_options = sorted(
            (
                ConfigValueOption(player.player_id, title=player.name or player.player_id)
                for player in self.mass.players.all_players(False, False)
                if player.type in PLAYBACK_TARGET_TYPES
            ),
            key=lambda option: str(option.title).lower(),
        )
        selected_player = str(self.config.get_value(CONF_AUTOPLAY_PLAYER, ""))
        # keep a chosen player that is offline right now, so saving the form keeps it
        if selected_player not in ("", AUTOPLAY_LAST_ACTIVE_PLAYER) and not any(
            option.value == selected_player for option in player_options
        ):
            player_options.append(ConfigValueOption(selected_player, title=selected_player))
        return (
            ConfigEntry(
                key=CONF_AUTOPLAY,
                type=ConfigEntryType.STRING,
                default_value=AUTOPLAY_OFF,
                options=[
                    ConfigValueOption(AUTOPLAY_OFF),
                    *(ConfigValueOption(option.value) for option in _AUTOPLAY_OPTIONS),
                ],
            ),
            ConfigEntry(
                key=CONF_AUTOPLAY_PLAYER,
                type=ConfigEntryType.STRING,
                default_value=AUTOPLAY_LAST_ACTIVE_PLAYER,
                depends_on=CONF_AUTOPLAY,
                depends_on_value_not=AUTOPLAY_OFF,
                options=[ConfigValueOption(AUTOPLAY_LAST_ACTIVE_PLAYER), *player_options],
            ),
            ConfigEntry(
                key=CONF_MUSICBRAINZ_LOOKUP,
                type=ConfigEntryType.BOOLEAN,
                default_value=True,
            ),
            ConfigEntry(
                key=CONF_READ_SPEED,
                type=ConfigEntryType.STRING,
                default_value=READ_SPEED_DEFAULT,
                options=[
                    ConfigValueOption(READ_SPEED_DEFAULT),
                    *map(ConfigValueOption, READ_SPEEDS),
                ],
            ),
            ConfigEntry(
                key=CONF_DEVICE,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_DEVICE,
                advanced=True,
            ),
        )

    @override
    async def handle_async_init(self) -> None:
        """Open the drive and start watching it for disc changes."""
        self._speed_lock = asyncio.Lock()
        self._device = str(self.config.get_value(CONF_DEVICE, DEFAULT_DEVICE))
        try:
            self._device_number = await asyncio.to_thread(self._check_drive)
        except OSError as err:
            msg = f"Can not open the CD drive {self._device}: {err.strerror}"
            raise SetupFailedError(msg) from err
        await asyncio.to_thread(self._warn_if_kernel_does_not_poll)
        try:
            self._uevent_socket = open_uevent_socket()
        except OSError as err:
            msg = f"Can not listen for disc changes: {err.strerror}"
            raise SetupFailedError(msg) from err
        asyncio.get_running_loop().add_reader(self._uevent_socket, self._on_uevent)
        self._start_disc_load(inserted=False)

    @override
    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Take a new read speed without a reload, which would forget a speed to restore."""
        if changed_keys != {f"values/{CONF_READ_SPEED}"}:
            await super().update_config(config, changed_keys)
            return
        was_set = self._chosen_speed() is not None
        self.config = config
        self._restore_maximum_speed = was_set and self._chosen_speed() is None
        async with self._speed_lock:
            if self._open_streams:
                self.logger.info("Read speed changed; it applies from the next track read")
                return
            try:
                with await asyncio.to_thread(Drive, self._device) as drive:
                    await self._send_speed(drive)
            except OSError as err:
                self.logger.warning("Can not open the drive to set the read speed: %s", err)

    @override
    async def unload(self, is_removed: bool = False) -> None:
        """Stop watching the drive."""
        if self._uevent_socket is not None:
            _ = asyncio.get_running_loop().remove_reader(self._uevent_socket)
            self._uevent_socket.close()
            self._uevent_socket = None
        if self._disc_task is not None:
            _ = self._disc_task.cancel()
        await super().unload(is_removed)

    @property
    @override
    def is_streaming_provider(self) -> bool:
        """Return False: the library holds exactly what is on the disc."""
        return False

    @override
    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Yield the artists credited on the disc in the drive."""
        if disc := await self._current_disc():
            for artist in parse_artists(disc, self.instance_id, self.domain):
                yield artist

    @override
    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Yield the album of the disc in the drive."""
        if disc := await self._current_disc():
            yield parse_album(disc, self.instance_id, self.domain)

    @override
    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Yield the tracks of the disc in the drive."""
        if disc := await self._current_disc():
            for track in parse_tracks(disc, self.instance_id, self.domain):
                yield track

    @override
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """
        Return an artist credited on the disc in the drive.

        :param prov_artist_id: The provider item id of the artist.
        """
        disc = await self._require_disc()
        for artist in parse_artists(disc, self.instance_id, self.domain):
            if artist.item_id == prov_artist_id:
                return artist
        msg = f"Artist {prov_artist_id} is not on the disc in the drive"
        raise MediaNotFoundError(msg)

    @override
    async def get_album(self, prov_album_id: str) -> Album:
        """
        Return the album of the disc in the drive.

        :param prov_album_id: The provider item id (disc id) of the album.
        """
        disc = await self._require_disc(prov_album_id)
        return parse_album(disc, self.instance_id, self.domain)

    @override
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """
        Return the tracks of the disc in the drive.

        :param prov_album_id: The provider item id (disc id) of the album.
        """
        disc = await self._require_disc(prov_album_id)
        return parse_tracks(disc, self.instance_id, self.domain)

    @override
    async def get_track(self, prov_track_id: str) -> Track:
        """
        Return a track of the disc in the drive.

        :param prov_track_id: The provider item id of the track.
        """
        disc_id, number = split_track_item_id(prov_track_id)
        disc = await self._require_disc(disc_id)
        for track in parse_tracks(disc, self.instance_id, self.domain):
            if track.track_number == number:
                return track
        msg = f"Track {number} is not on the disc in the drive"
        raise MediaNotFoundError(msg)

    @override
    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Return the details to stream a track of the disc in the drive.

        :param item_id: The provider item id of the track.
        :param media_type: The media type, always a track.
        """
        disc_id, number = split_track_item_id(item_id)
        disc = await self._require_disc(disc_id)
        if not any(track.number == number for track in disc.toc.audio_tracks):
            msg = f"Track {number} is not on the disc in the drive"
            raise MediaNotFoundError(msg)
        start = next(t.start for t in disc.toc.tracks if t.number == number)
        end = disc.toc.track_end(number)
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=CD_AUDIO_FORMAT,
            media_type=MediaType.TRACK,
            stream_type=StreamType.CUSTOM,
            duration=(end - start) // FRAMES_PER_SECOND,
            allow_seek=True,
            can_seek=True,
            data={"start": start, "end": end},
        )

    @override
    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Yield the raw audio of a track.

        :param streamdetails: The details returned by get_stream_details.
        :param seek_position: Position in seconds within the track to start from.
        """
        position = int(streamdetails.data["start"]) + seek_position * FRAMES_PER_SECOND
        end = int(streamdetails.data["end"])
        drive = await asyncio.to_thread(Drive, self._device)
        reads = 0
        # reads count as trouble only once one was fast: the first reads spin the drive up
        spun_up = False
        trouble: list[str] = []
        slow: list[float] = []
        self._open_streams += 1
        try:
            async with self._speed_lock:
                await self._send_speed(drive)
            asked = time.monotonic()
            while position < end:
                frames = min(READ_CHUNK_FRAMES, end - position)
                started = time.monotonic()
                try:
                    audio = await asyncio.to_thread(drive.read_audio, position, frames)
                except OSError as err:
                    trouble.append("a failed read")
                    self.logger.warning(
                        "Read %s of the stream failed: %s frames at frame %s, after %.2f s, "
                        "asked for %.2f s after the previous one: %s",
                        reads + 1,
                        frames,
                        position,
                        time.monotonic() - started,
                        started - asked,
                        err,
                    )
                    raise
                except asyncio.CancelledError:
                    # the read itself runs on in its thread; this is when the stream gave up on it
                    trouble.append("an abandoned read")
                    self.logger.debug(
                        "Read %s of the stream abandoned: %s frames at frame %s, after %.2f s",
                        reads + 1,
                        frames,
                        position,
                        time.monotonic() - started,
                    )
                    raise
                took = time.monotonic() - started
                reads += 1
                if spun_up and took > TROUBLE_READ_SECONDS:
                    slow.append(took)
                spun_up = spun_up or took <= SLOW_READ_SECONDS
                if reads <= TIMED_READS or took > SLOW_READ_SECONDS:
                    self.logger.debug(
                        "Read %s of the stream: %s frames at frame %s in %.2f s, "
                        "asked for %.2f s after the previous one",
                        reads,
                        frames,
                        position,
                        took,
                        started - asked,
                    )
                yield audio
                asked = time.monotonic()
                position += frames
        finally:
            self._open_streams -= 1
            drive.close()
            if slow:
                trouble.insert(
                    0,
                    f"{len(slow)} slow read{'s' if len(slow) > 1 else ''} "
                    f"({', '.join(f'{took:.1f} s' for took in slow)})",
                )
            if trouble:
                self.logger.info(
                    "Track %s, read at %s, had %s",
                    split_track_item_id(streamdetails.item_id)[1],
                    self._speed_name(),
                    ", ".join(trouble),
                )

    def _chosen_speed(self) -> int | None:
        """Return the read speed chosen in the settings, or None for the drive's maximum."""
        value = str(self.config.get_value(CONF_READ_SPEED, READ_SPEED_DEFAULT))
        return int(value) if value in READ_SPEEDS else None

    def _speed_name(self) -> str:
        """Return the chosen read speed as the log names it."""
        speed = self._chosen_speed()
        return "the disc drive default" if speed is None else f"{speed}x"

    async def _send_speed(self, drive: Drive) -> None:
        """Send the chosen read speed, or the maximum once after going back to it."""
        speed = self._chosen_speed()
        if speed is None and not self._restore_maximum_speed:
            return
        try:
            await asyncio.to_thread(drive.set_speed, 0 if speed is None else speed)
        except OSError as err:
            self.logger.warning("Can not set the read speed: %s", err)
            return
        self._restore_maximum_speed = False
        self.logger.debug(
            "Set the read speed to %s", "the maximum" if speed is None else f"{speed}x"
        )

    def _check_drive(self) -> str:
        with Drive(self._device) as drive:
            _ = drive.status()
            return drive.device_number()

    def _warn_if_kernel_does_not_poll(self) -> None:
        # the kernel only reports disc changes of drives it polls, see block/disk-events.c
        block_dir = _SYSFS / "dev" / "block" / self._device_number
        try:
            poll_msecs = (block_dir / "events_poll_msecs").read_text().strip()
            if poll_msecs == "-1":
                poll_msecs = (
                    _SYSFS / "module" / "block" / "parameters" / "events_dfl_poll_msecs"
                ).read_text()
        except FileNotFoundError:
            self.logger.debug("Can not tell whether the kernel polls %s", self._device)
            return
        if int(poll_msecs) <= 0:
            self.logger.warning(
                "The kernel does not poll %s for disc changes, so inserting or ejecting a disc "
                + "will not be noticed until the next library sync",
                self._device,
            )

    def _on_uevent(self) -> None:
        assert self._uevent_socket is not None
        media_changed = False
        while True:
            try:
                message = self._uevent_socket.recv(65536)
            except BlockingIOError:
                break
            properties = parse_uevent(message)
            if (
                f"{properties.get('MAJOR')}:{properties.get('MINOR')}" == self._device_number
                and properties.get("DISK_MEDIA_CHANGE") == "1"
            ):
                media_changed = True
        if media_changed:
            self.logger.debug("Disc change in %s", self._device)
            self._start_disc_load(inserted=True)

    def _start_disc_load(self, inserted: bool) -> None:
        self._disc_task = self.mass.create_task(
            self._load_disc,
            inserted,
            task_id=f"{self.instance_id}_load_disc",
            abort_existing=True,
        )

    async def _current_disc(self) -> LoadedDisc | None:
        # a disc change replaces the task, so wait for the latest one to settle
        while (task := self._disc_task) is not None and not task.done():
            _ = await asyncio.wait({task})
        return self._disc

    async def _require_disc(self, disc_id: str | None = None) -> LoadedDisc:
        disc = await self._current_disc()
        if disc is None:
            msg = f"There is no audio CD in {self._device}"
            raise MediaNotFoundError(msg)
        if disc_id is not None and disc.disc_id != disc_id:
            msg = f"Disc {disc_id} is not in {self._device}"
            raise MediaNotFoundError(msg)
        return disc

    async def _load_disc(self, inserted: bool) -> None:
        loaded = await asyncio.to_thread(self._read_disc)
        if loaded is None:
            self._disc = None
            self.logger.info("No audio CD in %s", self._device)
        else:
            disc_id, toc = loaded
            info = await self._lookup_disc_info(disc_id, toc)
            self._disc = LoadedDisc(disc_id=disc_id, toc=toc, info=info)
            self.logger.info(
                "Audio CD in %s: %s (%s tracks, disc id %s)",
                self._device,
                info.title or "unknown title",
                len(toc.audio_tracks),
                disc_id,
            )
        current_id = self._disc.disc_id if self._disc else None
        if not self._library_synced or current_id != self._synced_disc_id:
            self.logger.debug("Starting library sync for disc %s", current_id)
            _ = await self.mass.music.start_sync(
                media_types=_SYNCED_MEDIA_TYPES, providers=[self.instance_id]
            )
            self._synced_disc_id = current_id
            self._library_synced = True
        if inserted and self._disc is not None:
            # a separate task: playing asks this provider for the disc, which waits for this load
            _ = self.mass.create_task(
                self._autoplay,
                self._disc,
                task_id=f"{self.instance_id}_autoplay",
                abort_existing=True,
            )

    async def _autoplay(self, disc: LoadedDisc) -> None:
        option = str(self.config.get_value(CONF_AUTOPLAY, AUTOPLAY_OFF))
        if option == AUTOPLAY_OFF:
            return
        queue = self._autoplay_queue()
        if queue is None:
            return
        self.logger.info("Auto-playing the disc on %s (%s)", queue.display_name, option)
        try:
            await self.mass.player_queues.play_media(
                queue.queue_id,
                parse_album(disc, self.instance_id, self.domain),
                option=QueueOption(option),
            )
        except MusicAssistantError as err:
            self.logger.warning("Can not auto-play the disc on %s: %s", queue.display_name, err)

    def _autoplay_queue(self) -> PlayerQueue | None:
        player_id = str(self.config.get_value(CONF_AUTOPLAY_PLAYER, AUTOPLAY_LAST_ACTIVE_PLAYER))
        if player_id != AUTOPLAY_LAST_ACTIVE_PLAYER:
            queue = self.mass.player_queues.get(player_id)
            if queue is None or not queue.available:
                self.logger.warning("Can not auto-play the disc: player %s is offline", player_id)
                return None
            return queue
        queues = [
            queue
            for player in self.mass.players.all_players(False, False)
            if player.type in PLAYBACK_TARGET_TYPES
            and (queue := self.mass.player_queues.get(player.player_id)) is not None
            and queue.available
        ]
        if not queues:
            self.logger.warning("Can not auto-play the disc: no player is available")
            return None
        # the player playing now, or else the one whose queue was used most recently
        return max(
            queues,
            key=lambda q: (q.state == PlaybackState.PLAYING, q.elapsed_time_last_updated),
        )

    def _read_disc(self) -> tuple[str, Toc] | None:
        with Drive(self._device) as drive:
            if drive.status() in (DriveStatus.NO_DISC, DriveStatus.TRAY_OPEN):
                return None
            started = time.monotonic()
            try:
                toc = drive.read_toc()
            except OSError as err:
                if err.errno == errno.ENOMEDIUM:
                    return None
                raise
            if not toc.audio_tracks:
                self.logger.debug("The disc in %s has no audio tracks", self._device)
                return None
            self.logger.debug("Read the table of contents in %.2f s", time.monotonic() - started)
        return calculate_disc_id(toc), toc

    def _read_cd_text(self) -> bytes | None:
        with Drive(self._device) as drive:
            started = time.monotonic()
            try:
                cd_text = drive.read_cd_text()
            except CdromError as err:
                self.logger.warning("Can not read CD-Text: %s", err)
                cd_text = None
            self.logger.debug("Read the CD-Text in %.2f s", time.monotonic() - started)
        return cd_text

    async def _lookup_disc_info(self, disc_id: str, toc: Toc) -> DiscInfo:
        if bool(self.config.get_value(CONF_MUSICBRAINZ_LOOKUP, True)):
            started = time.monotonic()
            try:
                data = await self._get_musicbrainz_disc(disc_id)
            except (ClientError, TimeoutError, RateLimited, ResourceTemporarilyUnavailable) as err:
                self.logger.warning("MusicBrainz lookup of disc %s failed: %s", disc_id, err)
                data = None
            self.logger.debug("MusicBrainz lookup took %.2f s", time.monotonic() - started)
            if data is not None and (info := parse_musicbrainz_disc(data, disc_id, toc)):
                return info
            self.logger.debug("MusicBrainz does not know disc %s", disc_id)
        # read only now: a disc that MusicBrainz knows is spared a read of seconds
        cd_text = await asyncio.to_thread(self._read_cd_text)
        if cd_text is not None and (info := parse_cd_text(cd_text)):
            return info
        return DiscInfo()

    # "not found" is not stored: a disc may be added to MusicBrainz, or a busy server may say so
    @use_cache(86400 * 30, cache_none=False)
    @throttle_with_retries
    async def _get_musicbrainz_disc(self, disc_id: str) -> dict[str, Any] | None:
        """
        Return the MusicBrainz releases with the given disc id, or None if it is unknown.

        :param disc_id: The MusicBrainz disc id.
        """
        return await self._fetch_musicbrainz_disc(disc_id)

    async def _fetch_musicbrainz_disc(self, disc_id: str) -> dict[str, Any] | None:
        url = f"{MUSICBRAINZ_URL}/discid/{disc_id}"
        params = {"inc": "artist-credits recordings release-groups", "fmt": "json"}
        headers = {
            "User-Agent": f"Music Assistant/{self.mass.version} (https://music-assistant.io)"
        }
        async with self.mass.http_session.get(
            url, params=params, headers=headers, timeout=ClientTimeout(total=MUSICBRAINZ_TIMEOUT)
        ) as response:
            if response.status == HTTPStatus.TOO_MANY_REQUESTS:
                backoff_time = parse_retry_after(response.headers.get("Retry-After"))
                raise RateLimited("Rate Limiter", backoff_time=backoff_time)
            if response.status in (HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE):
                raise ResourceTemporarilyUnavailable(backoff_time=30)
            if response.status in (HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND):
                return None
            response.raise_for_status()
            result: dict[str, Any] = await response.json(loads=json_loads)
            return result
