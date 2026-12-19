# CD-ROM provider for Music Assistant (proof of concept)

A Music Assistant **music provider** that plays the audio CD in a drive attached to the
server. While a disc is in the drive it is an album in the library: browse it, play any track,
skip and seek with MA's normal controls, and the players get titles and cover art.

It needs no extra packages. It uses the Linux kernel's CD-ROM driver through Python's standard
library:

| Job | Kernel interface |
|---|---|
| Disc in the drive? | `CDROM_DRIVE_STATUS` ioctl |
| Track list | `CDROMREADTOCHDR` / `CDROMREADTOCENTRY` ioctls |
| CD-Text | `SG_IO` with MMC READ TOC/PMA/ATIP format 5 |
| Audio | `CDROMREADAUDIO` ioctl (no paranoia error correction) |
| Disc inserted/ejected | kernel uevents (`NETLINK_KOBJECT_UEVENT`, `DISK_MEDIA_CHANGE`) |

Titles come from MusicBrainz (looked up by disc id through MA's MusicBrainz mirror, can be
switched off), else from the disc's CD-Text, else "Audio CD" / "Track N".

Each disc is its own album, even when another provider has the same release. Music Assistant
merges albums by MusicBrainz release id, or by name when either album lacks one, so the disc
gets both: the album is named "<title> (Audio CD)", and its release id is a fake one derived
from the disc id, `cdda0000-0000-0000-0000-<12 hex digits>`.

Optionally an inserted disc is played automatically ("On disc insert": play, replace, play
next, replace upcoming, add) on a chosen player or the last active one. A disc already in the
drive when MA starts is never played automatically.

## Layout

```
src/
  cdrom/                the provider, exactly as it goes into MA's providers/ folder
    drive.py            kernel interface, no Music Assistant imports
    discinfo.py         disc id, CD-Text and MusicBrainz parsing
    parsers.py          Music Assistant media items from the disc
    provider.py         the provider
tests/
  cdrom/                tests of the provider, no drive or network needed
  test_code_rules.py    project-wide bans: no linter or type checker suppressions
justfile                development tasks (`uv run just` lists them)
build/en.json           `uv run just build-translations` output, for an MA container
```

## Development

The project is managed with [uv](https://docs.astral.sh/uv/), with
[just](https://just.systems/) as its task runner (a dev dependency, so run it as
`uv run just`). It builds no package: the provider folder goes into Music Assistant as it is.
MA's server is not on PyPI, so the dev dependencies install it from its git tag, which must
match the MA version the container runs. Two of its packages need a C compiler
(`aiolibdatachannel`, `yappi`); neither is used by the provider or its tests, so
`[tool.uv] override-dependencies` leaves them out.

```sh
uv sync                  # Python, MA and the dev tools into .venv
uv run ruff format       # format
uv run ruff check        # lint
uv run ty check          # types, every rule an error
uv run vulture           # dead code
uv run pytest            # tests, 95% branch coverage required, no network
uv run just check        # every check above
```

## Requirements

- Linux, with the drive's device node available to Music Assistant. The provider opens
  `/dev/cdrom` unless the **Device** setting names another node. In Docker or Podman, pass the
  drive through under that name, e.g. `--device /dev/sr0:/dev/cdrom`.
- Host networking (`--network host`, as Music Assistant recommends anyway): the kernel sends
  disc-change events (uevents) only to the host's network namespace.
- The kernel polls the drive for disc changes: `events_poll_msecs` of the drive in
  `/sys/block/`, or the `block.events_dfl_poll_msecs` default, above 0. Without polling, the
  provider logs a warning, and a disc change is only noticed on the next library sync.

The drive is identified by its device number, so the node may have any name inside the
container.

## Running it before it is part of Music Assistant

Mount two things read-only into the Music Assistant container (paths for its
`ghcr.io/music-assistant/server` image):

| Mount | at |
|---|---|
| `src/cdrom/` | `/app/venv/lib/python3.14/site-packages/music_assistant/providers/cdrom` |
| `build/en.json` | `/app/venv/lib/python3.14/site-packages/music_assistant/translations/en.json` |

`uv run just build-translations` writes `build/en.json`: Music Assistant's own
`translations/en.json` plus this provider's strings. Music Assistant does not read a built-in
provider's `strings.json` at runtime: its build compiles all of them into `en.json`, which ships
in the image, so without it the settings show raw keys instead of labels. It is a local stand-in
only: in a pull request the upstream pre-commit hook regenerates `en.json`, and a provider from
the community catalog loads its own `strings.json`.

Restart Music Assistant after changing the provider; rerun `uv run just build-translations`
first if `strings.json` changed. `en.json` must match the Music Assistant version, so on every
upgrade: bump the `music-assistant` tag in `pyproject.toml`, run
`uv run just build-translations`, then restart Music Assistant.

Then add **CD-ROM** under Settings → Providers. It reads the disc when it loads and on every
disc change, and syncs the library: inserting a disc adds the album, ejecting removes it.
