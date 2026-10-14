"""Every `.class` a template's script looks up must exist as a whole class token.

A missing space once glued `edit-employee-open` to the next utility class, so the
Edit button silently did nothing.
"""

import re
from pathlib import Path

TEMPLATES = Path(__file__).parents[2] / "src" / "hayes_bot" / "web" / "templates"


def test_script_class_hooks_exist_as_class_tokens() -> None:
    pages = {p.name: p.read_text(encoding="utf-8") for p in TEMPLATES.glob("*.html")}
    tokens: set[str] = set()
    for text in pages.values():
        for classes in re.findall(r'class="([^"]*)"', text):
            tokens.update(classes.split())

    missing = [
        f"{name}: .{hook}"
        for name, text in pages.items()
        for hook in set(re.findall(r"querySelector(?:All)?\(\s*[\"']\.([\w-]+)", text))
        if hook not in tokens
    ]

    assert not missing
