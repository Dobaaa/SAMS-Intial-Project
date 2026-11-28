from services.agreement_service import _normalize_site_no


def test_full_reference_typed_as_site_no_is_reduced():
    assert _normalize_site_no("SAG-2026-323-001") == "323"
    assert _normalize_site_no(" sag-2026-323 ") == "323"
    assert _normalize_site_no("319") == "319"
    assert _normalize_site_no("SAG-BGCC-QS-2026-319-SXX") == "SAG-BGCC-QS-2026-319-SXX"
