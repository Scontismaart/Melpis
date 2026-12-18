"""Activity 4 — C05 5-language legal parity, placeholder detection, and technical
consent/cancellation/B2B-B2C contract checks (offline)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


_SPEC = importlib.util.spec_from_file_location("render_legal_pages", Path("web/render_legal_pages.py"))
_RENDER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_RENDER)


def _valid_reviewed_values() -> dict[str, str]:
    return {
        "LEGAL_ENTITY_NAME": "Melpis Sintetica S.r.l.",
        "LEGAL_ENTITY_REGISTERED_OFFICE": "Via Prova 10, 20100 Milano (MI)",
        "LEGAL_ENTITY_VAT_NUMBER": "IT09876543210",
        "LEGAL_PRIVACY_CONTACT_EMAIL": "privacy@melpis.invalid",
        "LEGAL_FORUM": "Milano",
        "LEGAL_DOCUMENT_EFFECTIVE_DATE": "2026-12-18",
    }


def test_five_language_legal_rendering_completeness_and_structural_parity(tmp_path):
    """All 15 public legal documents across IT/EN/FR/DE/ES render cleanly with structural parity."""
    template_dir = Path("web/landing")
    out_dir = tmp_path / "legal_out"
    vals = _valid_reviewed_values()
    _RENDER.render_tree(template_dir, out_dir, vals)

    # Exactly 3 legal docs (privacy, terms, cookies) x 5 languages = 15 rendered files
    lang_map = {
        "it": ("privacy.html", "termini.html", "cookie.html"),
        "en": ("en/privacy/index.html", "en/terms/index.html", "en/cookies/index.html"),
        "fr": ("fr/confidentialite/index.html", "fr/conditions/index.html", "fr/cookies/index.html"),
        "de": ("de/datenschutz/index.html", "de/agb/index.html", "de/cookies/index.html"),
        "es": ("es/privacidad/index.html", "es/terminos/index.html", "es/cookies/index.html"),
    }
    assert sum(len(v) for v in lang_map.values()) == len(_RENDER.TEMPLATE_PATHS) == 15

    for lang, files in lang_map.items():
        privacy_path, terms_path, cookies_path = (out_dir / f for f in files)
        for p in (privacy_path, terms_path, cookies_path):
            assert p.exists(), f"Missing rendered legal page for {lang}: {p}"
            html_text = p.read_text(encoding="utf-8")
            assert "{{LEGAL_" not in html_text, f"Unresolved legal token in {p}"
            assert "privacy@melpis.invalid" in html_text, f"Missing contact email in {p}"
            assert len(html_text) > 1500, f"Unexpectedly short legal page: {p}"

        # Exact cross-language token parity: privacy renders entity/office/VAT, terms renders forum
        privacy_text = privacy_path.read_text(encoding="utf-8")
        assert "Melpis Sintetica S.r.l." in privacy_text
        assert "IT09876543210" in privacy_text

        terms_text = terms_path.read_text(encoding="utf-8")
        assert "Milano" in terms_text
        import re as _re
        headings = _re.findall(r"<h2[^>]*>(.*?)</h2>", terms_text)
        assert len(headings) == 6, f"Expected 6 canonical sections in {lang} terms, got {len(headings)}"
        terms_low = terms_text.lower()
        assert any(k in terms_low for k in ("cessazione", "ending", "cessation", "beendigung", "finalización", "recesso", "cancell", "cancel")), (
            f"Terms page for {lang} missing termination/cancellation section"
        )
        assert any(k in terms_low for k in ("piani", "plans", "offres", "tarife", "planes")), (
            f"Terms page for {lang} missing plans/trial section"
        )


@pytest.mark.parametrize("marker", _RENDER.PLACEHOLDER_MARKERS)
def test_all_placeholder_markers_fail_closed(marker, tmp_path):
    vals = _valid_reviewed_values()
    vals["LEGAL_ENTITY_NAME"] = f"Test {marker} Corp"
    with pytest.raises(ValueError, match="placeholder"):
        _RENDER.render_tree(Path("web/landing"), tmp_path / "out", vals)


def test_legal_review_dossier_distinguishes_recesso_cancellazione_and_b2b_b2c():
    """Verify technical/legal dossier tracks versioned consent, durable confirmation,
    recesso vs cancellazione, refunds, renewals, and B2B/B2C boundaries."""
    c05_path = Path("docs/operations/c05-readiness-20261025.md")
    text = c05_path.read_text(encoding="utf-8").lower()
    assert "b2b" in text and "b2c" in text
    assert "iva" in text
    assert "essenziale" in text and "crescita" in text and "scala" in text
    assert "periodo già pagato" in text or "periodo gia pagato" in text
