"""Packaging checks: layout from the OctoPrint cookiecutter template and the plugin repository listing."""

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def test_listing_copies_are_identical():
    assert read("extras", "octoptz.md") == read("scripts", "plugin-repository", "octoptz.md")


def test_listing_matches_plugin():
    listing = read("extras", "octoptz.md")
    init = read("octoprint_octoptz", "__init__.py")
    assert re.search(r"^id: octoptz$", listing, re.M)
    assert re.search(r"^- ai-developed$", listing, re.M), "the ai-developed attribute is mandatory"
    assert "Hardware status" in listing
    assert "archive: https://github.com/maxhayim/OctoPrint-OctoPTZ/archive/main.zip" in listing
    assert '__plugin_pythoncompat__ = ">=3.9,<4"' in init
    assert 'python: ">=3.9,<4"' in listing


def test_cookiecutter_layout():
    for path in ("setup.py", "pyproject.toml", "MANIFEST.in", "babel.cfg", ".editorconfig",
                 "Taskfile.yml", "translations/README.txt", "extras/README.txt"):
        assert os.path.exists(os.path.join(ROOT, path)), path
    assert 'license="AGPL-3.0-or-later"' in read("setup.py")
    assert 'dynamic = ["license"]' in read("pyproject.toml")
    assert 'octoptz = "octoprint_octoptz"' in read("pyproject.toml")


def test_update_hook_points_to_this_repo():
    plugin = read("octoprint_octoptz", "plugin.py")
    hook = plugin[plugin.index("def get_update_information"):]
    hook = hook[:hook.index("def stream_routes")]
    assert '"octoptz": {' in hook
    assert '"user": "maxhayim"' in hook and '"repo": "OctoPrint-OctoPTZ"' in hook
