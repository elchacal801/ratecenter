"""The documentation is run against the code, so it cannot drift from it."""

import re
import shlex
import tomllib
from pathlib import Path

import pytest
import typer.main

from ratecenter.cli import app
from ratecenter.config import Config

ROOT = Path(__file__).resolve().parent.parent
DOCS = [
    *(ROOT / f"{name}.md" for name in ("README", "CONTRIBUTING", "SECURITY", "THIRD_PARTY")),
    *sorted((ROOT / "docs").glob("*.md")),
]
COMMANDS = typer.main.get_command(app).commands


def fences(path: Path, language: str) -> list[str]:
    return re.findall(rf"^```{language}\n(.*?)^```", path.read_text(), re.S | re.M)


def cases(language: str):
    return [
        pytest.param(text, id=f"{path.name}-{n}")
        for path in DOCS for n, text in enumerate(fences(path, language))
    ]


def slug(heading: str) -> str:
    """The anchor GitHub gives a heading."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def unknown_keys(given: dict, model) -> list[str]:
    bad = []
    for key, value in given.items():
        if key not in type(model).model_fields:
            bad.append(key)
        elif isinstance(value, dict):
            inner = getattr(model, key)
            bad += (
                unknown_keys(value, inner) if hasattr(inner, "model_fields")
                else [k for k in value if k not in inner]
            )
    return bad


@pytest.mark.parametrize("text", cases("toml"))
def test_a_settings_example_loads_and_every_setting_exists(text):
    settings = tomllib.loads(text)
    Config(**settings)
    assert unknown_keys(settings, Config()) == []


def test_the_configuration_guide_shows_the_real_defaults():
    [text] = fences(ROOT / "docs/configuration.md", "toml")
    shown, real = tomllib.loads(text), Config().model_dump()

    def differs(a, b, at=""):
        for key, value in a.items():
            if isinstance(value, dict):
                yield from differs(value, b[key], f"{at}{key}.")
            elif value != b[key]:
                yield f"{at}{key}: shown {value!r}, is {b[key]!r}"

    assert list(differs(shown, real)) == []
    for weights in ("fraud_weights", "synthetic_weights"):
        assert shown["scoring"][weights] == real["scoring"][weights]


@pytest.mark.parametrize("text", cases("bash"))
def test_a_command_example_uses_real_commands_and_options(text):
    for line in text.replace("\\\n", " ").splitlines():
        words = shlex.split(line, comments=True)
        if not words or words[0] != "ratecenter":
            continue
        command = COMMANDS[words[1]]
        options = {o for p in command.params for o in (*p.opts, *p.secondary_opts)} | {"--help"}
        used = {w.split("=")[0] for w in words[2:] if re.match(r"--?[a-z]", w)}
        assert used <= options, f"{line}: {used - options}"


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_links_between_documents_lead_somewhere(path):
    text = re.sub(r"^```.*?^```", "", path.read_text(), flags=re.S | re.M)
    for target in re.findall(r"\]\((?!https?://)([^)]+)\)", text):
        name, _, anchor = target.partition("#")
        other = (path.parent / name).resolve() if name else path
        assert other.exists(), target
        if anchor:
            body = re.sub(r"^```.*?^```", "", other.read_text(), flags=re.S | re.M)
            assert anchor in {slug(h) for h in re.findall(r"^#+ (.+)$", body, re.M)}, target


def test_every_command_is_documented():
    text = "\n".join(p.read_text() for p in DOCS)
    assert [c for c in COMMANDS if f"ratecenter {c}" not in text] == []


def test_the_changelog_covers_this_version():
    # The release workflow takes the notes from the heading whose first word is
    # the version, and publishes nothing useful without one.
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    headings = re.findall(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(), re.M)
    assert headings[0] == version
