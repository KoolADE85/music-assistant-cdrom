"""The community catalog's rules for the provider's files, checked without a server.

The catalog refuses a release that breaks them; these follow the checks of its provider template.
"""

import json
import re
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from music_assistant import providers
from music_assistant_models.provider import ProviderManifest

DOMAIN = "cdrom"
REPOSITORY = Path(__file__).resolve().parents[1]
# where the catalog takes a provider from: a folder named after its domain, provider, or
# providers/<domain>
FOLDERS = (REPOSITORY / DOMAIN, REPOSITORY / "provider", REPOSITORY / "providers" / DOMAIN)
PROVIDER = REPOSITORY / DOMAIN
# a package name with optional extras and version specifiers, as the server installs them
REQUIREMENT = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._, -]+\])?"
    r"(\s*(==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!_-]+"
    r"(\s*,\s*(==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!_-]+)*)?"
)
MAX_ICON_BYTES = 5 * 1024
SERVER_TRANSLATIONS = Path(providers.__file__).parents[1] / "translations"
SVG = "{http://www.w3.org/2000/svg}"


def _read_object(path: Path) -> dict[str, object]:
    """Return a JSON file that holds an object."""
    content: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(content, dict), f"{path.name} does not hold a JSON object"
    return {str(key): value for key, value in content.items()}


def _text_keys(texts: dict[str, object], prefix: str = "") -> set[str]:
    """Return the dotted keys of the texts in a nested strings file."""
    keys: set[str] = set()
    for name, value in texts.items():
        if isinstance(value, dict):
            keys |= _text_keys({str(key): item for key, item in value.items()}, f"{prefix}{name}.")
        else:
            keys.add(f"{prefix}{name}")
    return keys


def test_one_provider_folder_named_after_the_domain() -> None:
    """The provider is in one folder the catalog takes it from, and CI checks that folder."""
    found = [folder for folder in FOLDERS if (folder / "manifest.json").is_file()]
    assert found == [PROVIDER]
    assert _read_object(PROVIDER / "manifest.json")["domain"] == DOMAIN
    ci = (REPOSITORY / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert f"folder: {DOMAIN}\n" in ci


def test_domain_is_free() -> None:
    """The server has no provider of its own with this domain."""
    assert not (Path(providers.__file__).parent / DOMAIN).exists()


async def test_manifest_is_valid() -> None:
    """The manifest is plain JSON that the server parses, with a name, description and owner."""
    manifest = await ProviderManifest.parse(str(PROVIDER / "manifest.json"))
    assert manifest.name.strip()
    assert manifest.description.strip()
    assert manifest.codeowners
    assert manifest.documentation is not None
    assert manifest.documentation.startswith("https://")


def test_requirements_are_package_names() -> None:
    """Each requirement is a package name with version specifiers: no URL, marker or option."""
    requirements = _read_object(PROVIDER / "manifest.json")["requirements"]
    assert isinstance(requirements, list)
    for requirement in requirements:
        assert isinstance(requirement, str)
        assert REQUIREMENT.fullmatch(requirement), requirement


def test_translations_match_the_texts() -> None:
    """Translations are into languages the server has, and only of texts strings.json has."""
    texts = _text_keys(_read_object(PROVIDER / "strings.json"))
    languages = {path.stem for path in SERVER_TRANSLATIONS.glob("*.json")} - {"en"}
    for path in (PROVIDER / "translations").glob("*.json"):
        assert path.stem in languages, f"the server has no translations into {path.stem}"
        assert _text_keys(_read_object(path)) <= texts, path.name


@pytest.mark.parametrize("name", ["icon.svg", "icon_dark.svg", "icon_monochrome.svg"])
def test_icon_only_draws(name: str) -> None:
    """Each icon is a small SVG without declarations or elements from outside SVG."""
    content = (PROVIDER / name).read_text(encoding="utf-8")
    assert len(content.encode()) <= MAX_ICON_BYTES
    assert "<!" not in content.replace("<!--", "")
    root = ET.fromstring(content)
    assert root.tag == f"{SVG}svg"
    for element in root.iter():
        assert element.tag.startswith(SVG), f"{element.tag} is not an SVG element"
