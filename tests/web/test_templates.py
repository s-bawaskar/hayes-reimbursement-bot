from pathlib import Path

TEMPLATES = Path(__file__).resolve().parents[2] / "src" / "hayes_bot" / "web" / "templates"


def test_no_template_uses_a_browser_popup() -> None:
    """Confirmations go through the shared in-app modal (data-confirm in
    base.html), never window.confirm/alert/prompt."""
    offenders = [
        f"{path.name}: {token}"
        for path in TEMPLATES.glob("*.html")
        for token in ("confirm(", "alert(", "prompt(")
        if token in path.read_text(encoding="utf-8").replace("data-confirm", "")
        and path.name != "base.html"
    ]
    assert offenders == []


def test_base_template_carries_the_shared_confirm_modal() -> None:
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert 'id="confirm-modal"' in base
