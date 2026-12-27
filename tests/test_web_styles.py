"""The rules every page's styling has to keep, checked on the source.

Cheap to break one line at a time and hard to notice in review, so they are
pinned here rather than left to a comment.
"""

import re
from pathlib import Path

import pytest

WEB = Path(__file__).parent.parent / "web"
SHEETS = {p.name: re.sub(r"/\*.*?\*/", "", p.read_text(), flags=re.S)
          for p in (WEB / "static").glob("*.css")}


def test_page_layouts_introduce_no_colour():
    literal = re.compile(r"#[0-9a-f]{3,8}\b|\b(?:rgb|hsl|oklch|lab)a?\(", re.I)
    assert not literal.findall(SHEETS["app.css"])


@pytest.mark.parametrize("name", sorted(SHEETS))
def test_nothing_is_set_below_twelve_pixels(name):
    for size, unit in re.findall(
            r"(?:font-size|--fs-\w+):\s*(\d*\.?\d+)(rem|px)", SHEETS[name]):
        assert float(size) * (16 if unit == "rem" else 1) >= 12


@pytest.mark.parametrize("name", sorted(SHEETS))
def test_only_transform_and_opacity_are_animated(name):
    # `display` and `overlay` are discrete: they keep a closing dialog on
    # screen while it fades, and animate nothing.
    allowed = {"none", "transform", "opacity", "display", "overlay"}
    for value in re.findall(r"(?<![-\w])transition:\s*([^;}]+)", SHEETS[name]):
        parts = re.split(r",(?![^(]*\))", value)
        assert {part.split()[0] for part in parts} <= allowed, value


@pytest.mark.parametrize("name", sorted(SHEETS))
def test_hover_styles_are_only_for_pointers_that_hover(name):
    outside = re.sub(r"@media \(hover: hover\) and \(pointer: fine\) \{.*?\n\}", "",
                     SHEETS[name], flags=re.S)
    assert ":hover" not in outside


def test_an_unknown_icon_draws_nothing():
    from web.app import templates

    macro = templates.env.get_template("_icons.html").module.icon
    assert str(macro("no-such-icon")) == ""
    assert 'aria-hidden="true"' in str(macro("search"))


def test_a_plate_keeps_the_mark_in_one_piece_and_escapes_it():
    from web.app import templates

    plate = templates.env.get_template("_macros.html").module.plate
    assert ">XX00AB2002<" in str(plate("XX00AB2002"))
    assert "<b>" not in str(plate("<b>", href='/vehicles/"><b>'))


def test_every_class_in_a_template_is_styled_or_scripted():
    """Merging two branches once left a page using a class the other removed."""
    root = Path(__file__).parent.parent / "web"
    known = "".join(p.read_text(encoding="utf-8") for ext in ("css", "js")
                    for p in (root / "static").glob(f"*.{ext}"))
    hooks = {"hz-plot"}  # names a part for tests only
    missing = {}
    for template in (root / "templates").glob("*.html"):
        for value in re.findall(r'class="([^"]*)"', template.read_text(encoding="utf-8")):
            for name in re.sub(r"{[{%].*?[%}]}", " ", value).split():
                if (re.fullmatch(r"[a-z][\w-]*\w", name) and name not in hooks
                        and not re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", known)):
                    missing.setdefault(name, template.name)
    assert not missing
