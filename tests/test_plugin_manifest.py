"""Plugin shell contract: manifests, skill stub, AGENTS/CLAUDE, license."""

import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _pyproject_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def test_manifests_consistent():
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    for key in ("name", "version", "description", "author", "license", "skills"):
        assert key in plugin, key
    for key in ("name", "description", "owner", "plugins"):
        assert key in market, key
    assert plugin["name"] == "tidyfold"
    assert market["name"] == "tidyfold"
    assert len(market["plugins"]) == 1
    entry = market["plugins"][0]
    assert entry["name"] == "tidyfold"
    assert entry["source"] == "./"
    version = _pyproject_version()
    assert plugin["version"] == version
    assert entry["version"] == version


def test_claude_md_imports_agents():
    assert (ROOT / "CLAUDE.md").read_text(encoding="utf-8") == "@AGENTS.md\n"


def test_skill_stub_present():
    text = (ROOT / "skills" / "tidyfold" / "SKILL.md").read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines[0] == "---"
    end = lines.index("---", 1)
    assert "name: tidyfold" in lines[1:end]
    assert any(ln.startswith("description: ") for ln in lines[1:end])


def test_agents_md_present():
    path = ROOT / "AGENTS.md"
    assert path.is_file()
    assert path.read_text(encoding="utf-8").strip() != ""


def test_license_mit():
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert text.splitlines()[0] == "MIT License"
    assert "Copyright (c) 2026 duathron" in text
