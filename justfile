# Development tasks for the CD-ROM provider; run `uv run just` for the list.

# List the tasks
default:
    @just --list

# Run every check: format, lint, types, dead code, tests with coverage
check:
    uv sync --quiet
    uv run ruff format --check
    uv run ruff check
    uv run ty check
    uv run vulture
    uv run pytest

# Write build/en.json: Music Assistant's UI strings plus the provider's, for an MA container
build-translations:
    #!/usr/bin/env -S uv run --quiet python
    import json
    from pathlib import Path

    import music_assistant
    from flatten_dict import flatten

    provider = Path("src/cdrom")
    domain = json.loads((provider / "manifest.json").read_text())["domain"]
    strings = json.loads((provider / "strings.json").read_text())
    ma_texts = json.loads((Path(music_assistant.__file__).parent / "translations" / "en.json").read_text())

    texts = ma_texts | flatten({"provider": {domain: strings}}, reducer="dot")
    Path("build").mkdir(exist_ok=True)
    Path("build/en.json").write_text(json.dumps(dict(sorted(texts.items())), indent=2, ensure_ascii=False) + "\n")
