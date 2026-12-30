# CD-ROM provider for Music Assistant

Bring back that nostalgia of CDs and liner notes, using an optical drive attached to the Music Assistant server.

This is a Music Assistant music provider that plays audio CDs using the Linux kernel's standard CD-ROM driver.

When a disc is inserted, it becomes an album in the library: browse it, play any track, skip and seek with the usual controls. Optionally, it can begin playback automatically. If enabled, MusicBrainz is used to lookup metadata and cover art.

When the disc is ejected, the album is removed from the library.


## Read speed

The setting **Read speed** asks the drive to read no faster than the chosen speed: 2×, 4×, 8× or 16× normal CD playback. This is useful to keep your drive spinning quietly. Some drives also read worn or marginal discs more reliably at a lower speed.

The setting is a request, not a guarantee. The drive has the final say and does not report its speed limit back, so Music Assistant can not show which speed is in effect.

**Disc drive default**, the default, sends no speed commands to the drive, leaving it at its own defaults. 

## Requirements

This plugin was built and tested using a Music Assistant container directly. I have not tested or used the Home Assistant method of install. 

The container needs `host` network access along with direct access to your disc drive.

In Docker/Podman, pass the drive into the container. E.g. `--device /dev/sr0:/dev/cdrom`.

The container host must be running Linux.


## Development

Prerequisites:

* `uv`

Environment setup:

```sh
uv sync
uv run just build-translations
```

```sh
uv run pytest            # tests
uv run just check        # code quality/style checks
```

## Using a dev version in Music Assistant

Mount two things read-only into the Music Assistant container (paths for its
`ghcr.io/music-assistant/server` image):

| Mount | at |
|---|---|
| `cdrom/` | `/app/venv/lib/python3.14/site-packages/music_assistant/providers/cdrom` |
| `build/en.json` | `/app/venv/lib/python3.14/site-packages/music_assistant/translations/en.json` |

`en.json` contains the strings that are used by this plugin to label things.

Normally, changes require a restart of Music Assistant.
