"""Every habit-card colour variable the dark theme defines must also be set by
both light-theme blocks, so the habit screens follow the app's theme."""

import re
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "templates" / "index.html").read_text()


def _block(start_marker: str) -> str:
    i = HTML.index(start_marker)
    return HTML[i:HTML.index("}", i)]


def _qx_vars(block: str) -> set:
    return set(re.findall(r"(--qx-[a-z-]+)\s*:", block))


def test_light_themes_define_every_card_colour():
    dark = _qx_vars(_block(":root {"))
    assert dark, "dark theme should define the --qx-* card colours"
    assert _qx_vars(_block(':root[data-theme="light"] {')) == dark
    assert _qx_vars(_block(':root[data-theme="auto"] {')) == dark


def test_quest_styles_have_no_hardcoded_dark_overlays():
    css = HTML[HTML.index("/* -- Daily quests:"):HTML.index(".q-row input, .q-row select")]
    assert "rgba(10,8,6" not in css and "rgba(245,239,232" not in css
