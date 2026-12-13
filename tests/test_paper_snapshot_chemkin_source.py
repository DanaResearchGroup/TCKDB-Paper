"""The CHEMKIN source reads the literature of its deposit through the reference tier, where its estimated rates are."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SNAPSHOT_DIR = Path(__file__).resolve().parents[1] / "snapshot"


@pytest.fixture(scope="module")
def source():
    sys.path.insert(0, str(SNAPSHOT_DIR))
    try:
        import source_chemkin as module

        yield module
    finally:
        sys.path.remove(str(SNAPSHOT_DIR))


class _Client:
    """Lists a rate record only under ``reference_records`` unless asked for the reference tier."""

    def __init__(self, doi: str = "10.1000/x"):
        self.asked: dict = {}
        self.doi = doi

    def search_kinetics(self, **kwargs):
        self.asked = kwargs
        record = {"kinetics": {"literature_ref": "lit_" + "a" * 26}}
        if kwargs.get("include_reference"):
            return {"records": [], "reference_records": [record]}
        return {"records": [], "reference_records": []}

    def get_literature(self, ref, include=None):
        return {
            "record": {
                "identifiers": {"doi": self.doi},
                "literature": {"title": "T", "title_source": "resolved_metadata"},
                "authors": [],
            }
        }


def test_the_literature_ref_is_found_on_a_reference_tier_record(source):
    client = _Client()
    found = source.literature_record(client, {"doi": "10.1000/x"}, "C")
    assert found["literature_supplied"] is True and found["doi"] == "10.1000/x"
    assert client.asked["include_reference"] is True


def test_no_literature_ref_on_any_record_is_still_an_error(source):
    class _None(_Client):
        def search_kinetics(self, **kwargs):
            return {"records": [], "reference_records": []}

    with pytest.raises(RuntimeError, match="no literature ref"):
        source.literature_record(_None(), {"doi": "10.1000/x"}, "C")
