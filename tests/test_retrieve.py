"""
test_retrieve.py — Step 2 evidence/credibility regression tests.

Covers: production ("live") search has no benchmark date cap while
benchmark datasets keep theirs, Serper requests carry a timeout,
media-bias lookup matches real domains/subdomains, and credibility
wording maps onto the single High/Medium/Low/Unknown vocabulary.
No network calls are made (requests.post is mocked).
"""

import json
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from src.tools.retrieve import (
    SearchEngineRetriever,
    bias_label,
    credibility_label,
    media_entry_for_url,
)
from src.api import _compute_confidence


def _capture_serper_payload(dataset):
    fake_response = MagicMock(status_code=200)
    fake_response.json.return_value = {"organic": []}
    with patch("src.tools.retrieve.requests.post", return_value=fake_response) as mock_post:
        SearchEngineRetriever(dataset)._query_search_server("test query")
    kwargs = mock_post.call_args.kwargs
    return json.loads(kwargs["data"]), kwargs


def test_live_search_has_no_date_cap():
    payload, _ = _capture_serper_payload("live")
    assert "tbs" not in payload


def test_benchmark_search_keeps_date_cap():
    payload, _ = _capture_serper_payload("feverous")
    assert payload["tbs"] == "cdr:1,cd_min:,cd_max:10/12/2021"


def test_serper_request_has_timeout():
    _, kwargs = _capture_serper_payload("live")
    assert kwargs["timeout"] == 15


def test_media_entry_matches_real_domains():
    # Dataset stores "www.bbc.com/news"; lookups must still match.
    assert media_entry_for_url("https://www.bbc.com/news/articles/abc") is not None
    assert media_entry_for_url("https://reuters.com/world/story") is not None
    # Subdomains resolve to the parent entry.
    assert media_entry_for_url("https://news.bbc.com/story") is not None
    assert media_entry_for_url("https://totally-unknown-example-xyz.com/") is None


def test_credibility_labels_unified():
    assert credibility_label(media_entry_for_url("https://www.reuters.com/")) == "High"
    assert credibility_label(media_entry_for_url("https://www.dawn.com/")) == "Medium"
    assert credibility_label(None) == "Unknown"
    assert bias_label(media_entry_for_url("https://www.reuters.com/")) == "Center"
    assert bias_label(None) == "Unknown"


def test_reuters_passes_valid_url_gate():
    # Center bias + very-high factuality must be accepted without WHOIS.
    retriever = SearchEngineRetriever("live")
    with patch("src.tools.retrieve.whois.whois", side_effect=AssertionError("whois called")):
        assert retriever._check_valid_url("reuters.com/") is True


def _evidence_with_credibility(label):
    return {
        "subclaims_with_query_evidence": [
            {
                "queries_with_evidence": [
                    {"evidence": [{"credibility_score": label}]}
                ]
            }
        ]
    }


def test_confidence_understands_dataset_wording():
    assert _compute_confidence("SUPPORT", _evidence_with_credibility("High")) == 1.0
    assert _compute_confidence("SUPPORT", _evidence_with_credibility("very high")) == 1.0
    assert _compute_confidence("SUPPORT", _evidence_with_credibility("mostly")) == 0.75
    assert _compute_confidence("SUPPORT", _evidence_with_credibility("mixed")) == 0.45
    assert _compute_confidence("SUPPORT", _evidence_with_credibility("Unknown")) == 0.4
