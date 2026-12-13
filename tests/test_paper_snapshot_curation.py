"""What the curation step reads back from the instance."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SNAPSHOT_DIR = Path(__file__).resolve().parents[1] / "snapshot"


@pytest.fixture(scope="module")
def curation():
    sys.path.insert(0, str(SNAPSHOT_DIR))
    try:
        import curation as module

        yield module
    finally:
        sys.path.remove(str(SNAPSHOT_DIR))


class _PagedCurator:
    """Answers the artifact search in pages of ``page`` records, ``total`` records in all."""

    def __init__(self, total: int, page: int) -> None:
        self.total, self.page, self.calls = total, page, []

    def ok(self, method, path, params=None, **_):
        self.calls.append(dict(params or {}))
        start = int((params or {}).get("cursor") or 0)
        end = min(start + self.page, self.total)
        return {"records": [{"n": i} for i in range(start, end)], "next_cursor": str(end) if end < self.total else None}


def test_the_artifact_count_reads_every_page(curation):
    curator = _PagedCurator(total=203, page=200)
    assert curation._artifact_count(curator, "calc_x") == 203
    assert [c.get("cursor") for c in curator.calls] == [None, "200"]
    assert all(c["calculation_ref"] == "calc_x" for c in curator.calls)


# --------------------------------------------------------------------------
# approval under the checked-records rule
# --------------------------------------------------------------------------


class _Response:
    def __init__(self, status_code: int, body=None, text: str = "") -> None:
        self.status_code, self._body = status_code, body
        self.text = text or (str(body) if body is not None else "")
        self.content = b"x"

    def json(self):
        return self._body


class _Server:
    """Answers the routes ``approve_all`` and the plan-ordered approval use, and records every call."""

    def __init__(self, *, pending, approve, reviews=None, plan=None, rows=None, patch_changes_row=True, refuse=()) -> None:
        self.pending, self.approve_answers, self.reviews, self.plan = list(pending), approve, reviews or {}, plan
        self.rows, self.patch_changes_row, self.refuse = rows, patch_changes_row, set(refuse)
        self.calls: list[tuple[str, str]] = []

    def _record(self, method, path):
        self.calls.append((method, path))

    def ok(self, method, path, params=None, json=None, **_):
        self._record(method, path)
        if path == "/submissions/for-review":
            rows, self.pending_served = (self.pending, True) if not (params or {}).get("offset") else ([], True)
            return rows
        if path == "/record-reviews" and method == "GET":
            if self.rows is not None:
                return [dict(r) for r in self.rows] if not params.get("skip") else []
            return self.reviews.get(params["submission_id"], []) if not params.get("skip") else []
        if path.endswith("/check"):
            return {"checked_by": 1}
        if path.endswith("/approval-plan"):
            return self.plan
        raise AssertionError((method, path))

    def call(self, method, path, json=None, **_):
        self._record(method, path)
        if method == "PATCH":
            _, _, kind, rid = path.split("/")
            if (kind, int(rid)) in self.refuse:
                return _Response(409, text='{"code":"identity_record_rejected","detail":"identity_record_rejected: rests on a rejected record"}')
            if self.rows is not None and self.patch_changes_row:
                for row in self.rows:
                    if row["record_type"] == kind and row["record_id"] == int(rid):
                        row["status"] = json["status"]
            return _Response(200, {"status": json["status"], "record_public_ref": path.rsplit("/", 1)[-1]})
        if path.endswith("/approve"):
            sid = int(path.split("/")[2])
            response = self.approve_answers[sid].pop(0)
            if response.status_code == 200:
                self.pending = [r for r in self.pending if r["id"] != sid]
            return response
        raise AssertionError((method, path))


def _report(curation):
    import common

    return common.Report()


def test_approve_all_checks_the_records_when_the_server_asks_then_approves(curation):
    incomplete = _Response(409, text="submission_review_incomplete: 2 records are unchecked")
    done = _Response(200, {"approved_record_count": 2, "skipped_records": [], "superseded_records_kept": []})
    reviews = {1: [
        {"record_type": "species_entry", "record_id": 11},
        {"record_type": "artifact", "record_id": 12},
        {"record_type": "calculation", "record_id": 13},
    ]}
    server = _Server(pending=[{"id": 1, "public_ref": "sub_a"}], approve={1: [incomplete, done]}, reviews=reviews)

    outcome = curation.approve_all(server, _report(curation))

    posts = [c for c in server.calls if c[0] == "POST"]
    assert posts == [
        ("POST", "/submissions/1/approve"),
        ("POST", "/record-reviews/calculation/13/check"),
        ("POST", "/record-reviews/species_entry/11/check"),
        ("POST", "/submissions/1/approve"),
    ]
    assert outcome["approved_submissions"] == 1 and outcome["approved_record_count"] == 2
    assert outcome["records_checked"] == 2 and outcome["pending_after"] == 0


def test_a_submission_with_nothing_approvable_is_listed_and_does_not_stop_the_build(curation):
    nothing = _Response(409, text="submission_has_no_approvable_record: nothing this submission links can be approved")
    done = _Response(200, {"approved_record_count": 1, "skipped_records": [
        {"record_type": "thermo", "record_ref": "thm_x", "reason": "evidence_basis_not_approvable"}], "superseded_records_kept": []})
    server = _Server(
        pending=[{"id": 1, "public_ref": "sub_a"}, {"id": 2, "public_ref": "sub_b"}], approve={1: [nothing], 2: [done]}
    )

    report = _report(curation)
    outcome = curation.approve_all(server, report)

    assert outcome["approved_submissions"] == 1
    assert outcome["nothing_approvable"] == {"count": 1, "submission_refs": ["sub_a"]}
    assert outcome["pending_after"] == 1
    assert outcome["skipped_records"]["by_reason"] == {"evidence_basis_not_approvable": 1}
    assert [r["code"] for r in report.refusals] == ["submission_has_no_approvable_record"]


def test_any_other_refusal_of_an_approval_still_stops_the_build(curation):
    blocked = _Response(409, text="submission_approval_blocked: a linked record cannot move to approved")
    server = _Server(pending=[{"id": 1, "public_ref": "sub_a"}], approve={1: [blocked]})
    with pytest.raises(RuntimeError, match="approval incomplete"):
        curation.approve_all(server, _report(curation))


def test_records_are_approved_one_by_one_in_the_order_the_plan_gives(curation):
    plan = {"would_approve": [
        {"record_type": "calculation", "record_ref": "calc_a"},
        {"record_type": "thermo", "record_ref": "thm_b"},
        {"record_type": "kinetics", "record_ref": "kin_c"},
    ], "would_refuse": []}
    rows = [
        {"record_type": "kinetics", "record_id": 3, "record_public_ref": "kin_c", "status": "not_reviewed"},
        {"record_type": "calculation", "record_id": 1, "record_public_ref": "calc_a", "status": "not_reviewed"},
        {"record_type": "thermo", "record_id": 2, "record_public_ref": "thm_b", "status": "not_reviewed"},
        {"record_type": "calculation", "record_id": 9, "record_public_ref": "calc_z", "status": "rejected"},
    ]
    server = _Server(pending=[], approve={}, plan=plan, rows=rows)

    done = curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")

    patches = [c[1] for c in server.calls if c[0] == "PATCH"]
    assert patches == ["/record-reviews/calculation/1", "/record-reviews/thermo/2", "/record-reviews/kinetics/3"]
    assert [d["record_type"] for d in done["approved"]] == ["calculation", "thermo", "kinetics"]
    assert done["left_unapproved"] == []


def _blocked(record_type, record_ref, review_status="rejected", refusal_code=None, identity_records=()):
    return {
        "record_type": record_type, "record_ref": record_ref, "review_status": review_status,
        "target_status": "approved", "refusal_code": refusal_code, "identity_records": list(identity_records),
    }


def test_a_record_the_curator_rejected_is_listed_by_the_plan_as_blocking_and_is_not_approved(curation):
    plan = {"would_approve": [{"record_type": "thermo", "record_ref": "thm_b"}], "would_refuse": [],
            "blocking_records": [_blocked("transition_state", "ts_a")]}
    rows = [
        {"record_type": "transition_state", "record_id": 23, "record_public_ref": "ts_a", "status": "rejected"},
        {"record_type": "thermo", "record_id": 2, "record_public_ref": "thm_b", "status": "not_reviewed"},
    ]
    server = _Server(pending=[], approve={}, plan=plan, rows=rows)

    done = curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")

    assert [c[1] for c in server.calls if c[0] == "PATCH"] == ["/record-reviews/thermo/2"]
    assert [d["record_type"] for d in done["approved"]] == ["thermo"]
    assert done["already_rejected"] == [{"record_type": "transition_state", "record_ref": "ts_a"}]
    assert done["left_unapproved"] == []


def test_a_blocked_record_that_is_not_rejected_stops_the_build(curation):
    plan = {"would_approve": [], "would_refuse": [], "blocking_records": [_blocked("thermo", "thm_b", "under_review")]}
    rows = [{"record_type": "thermo", "record_id": 2, "record_public_ref": "thm_b", "status": "under_review"}]
    server = _Server(pending=[], approve={}, plan=plan, rows=rows)
    with pytest.raises(RuntimeError, match="thm_b"):
        curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")
    assert not [c for c in server.calls if c[0] == "PATCH"]


def test_a_record_the_plan_blocks_as_a_self_approval_stops_the_build_before_any_approval(curation):
    plan, rows = _aec_case(blocked=1)
    plan["blocking_records"] = [_blocked("thermo", "thm_x", "not_reviewed", "record_self_approval")]
    server = _Server(pending=[], approve={}, plan=plan, rows=rows)
    with pytest.raises(RuntimeError, match="record_self_approval"):
        curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")
    assert not [c for c in server.calls if c[0] == "PATCH"]


def _aec_case(extra_rows: int = 0, blocked: int = 0):
    """One named record and 5 applied energy corrections, which have no public ref; ``blocked`` of them rest on a rejected
    identity record, so the plan lists them as blocking and not as ones it would approve."""
    entry = {"record_type": "applied_energy_correction", "record_ref": None}
    rejected = [{"record_type": "transition_state_entry", "record_ref": "tse_a"}]
    plan = {
        "would_approve": [{"record_type": "thermo", "record_ref": "thm_b"}] + [dict(entry) for _ in range(5 - blocked)],
        "would_refuse": [],
        "blocking_records": [
            _blocked("applied_energy_correction", None, "not_reviewed", "identity_record_rejected", rejected)
            for _ in range(blocked)
        ],
    }
    rows = [{"record_type": "thermo", "record_id": 2, "record_public_ref": "thm_b", "status": "not_reviewed"}] + [
        {"record_type": "applied_energy_correction", "record_id": 140 + i, "record_public_ref": None, "status": "not_reviewed"}
        for i in range(5 + extra_rows)
    ]
    return plan, rows


def test_records_without_a_public_ref_are_approved_each_on_its_own_row(curation):
    plan, rows = _aec_case()
    server = _Server(pending=[], approve={}, plan=plan, rows=rows)

    done = curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")

    patches = [c[1] for c in server.calls if c[0] == "PATCH"]
    assert patches[1:] == [f"/record-reviews/applied_energy_correction/{140 + i}" for i in range(5)]
    assert len(set(patches)) == 6 and len(done["approved"]) == 6
    assert {r["status"] for r in server.rows} == {"approved"}


def test_unnamed_plan_entries_that_do_not_match_the_unnamed_rows_stop_the_build(curation):
    plan, rows = _aec_case(extra_rows=1)
    server = _Server(pending=[], approve={}, plan=plan, rows=rows)
    with pytest.raises(RuntimeError, match="5 unnamed applied_energy_correction"):
        curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")
    assert not [c for c in server.calls if c[0] == "PATCH"]


def test_a_patch_that_changes_no_row_stops_the_build(curation):
    plan, rows = _aec_case()
    server = _Server(pending=[], approve={}, plan=plan, rows=rows, patch_changes_row=False)
    with pytest.raises(RuntimeError, match="row\\(s\\) changed status"):
        curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")


def test_a_record_resting_on_a_rejected_identity_is_left_unapproved_and_listed(curation):
    plan, rows = _aec_case(blocked=1)
    server = _Server(pending=[], approve={}, plan=plan, rows=rows, refuse={("applied_energy_correction", 144)})

    done = curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")

    assert len(done["approved"]) == 5
    assert done["left_unapproved"] == [
        {"record_type": "applied_energy_correction", "record_ref": None, "reason": "identity_record_rejected"}
    ]
    assert {r["record_id"]: r["status"] for r in server.rows if r["record_type"] == "applied_energy_correction"}[144] == "not_reviewed"
    assert {r["status"] for r in server.rows if r["record_id"] != 144} == {"approved"}


def test_the_row_the_server_refuses_is_found_among_the_unnamed_rows_whichever_it_is(curation):
    plan, rows = _aec_case(blocked=1)
    server = _Server(pending=[], approve={}, plan=plan, rows=rows, refuse={("applied_energy_correction", 140)})

    done = curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")

    assert [d["record_id"] for d in done["approved"] if d["record_type"] == "applied_energy_correction"] == [141, 142, 143, 144]
    assert len(done["left_unapproved"]) == 1
    assert {r["record_id"]: r["status"] for r in server.rows if r["record_type"] == "applied_energy_correction"}[140] == "not_reviewed"


def test_a_refusal_of_a_record_the_plan_did_not_block_stops_the_build(curation):
    plan, rows = _aec_case()
    server = _Server(pending=[], approve={}, plan=plan, rows=rows, refuse={("applied_energy_correction", 142)})
    with pytest.raises(RuntimeError, match="409"):
        curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")


def test_a_plan_that_blocks_a_record_the_server_then_approves_stops_the_build(curation):
    plan, rows = _aec_case(blocked=1)
    server = _Server(pending=[], approve={}, plan=plan, rows=rows)
    with pytest.raises(RuntimeError, match="identity_record_rejected"):
        curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")


def test_any_other_refusal_of_a_record_approval_stops_the_build(curation):
    plan, rows = _aec_case()
    server = _Server(pending=[], approve={}, plan=plan, rows=rows)
    server.call_original = server.call
    server.call = lambda method, path, **kw: (
        _Response(409, text="submission_approval_blocked") if method == "PATCH" and path.endswith("/142") else server.call_original(method, path, **kw)
    )
    with pytest.raises(RuntimeError, match="409"):
        curation.approve_in_plan_order(server, 7, [dict(r) for r in rows], "ok")


class _ReleaseServer:
    """Answers the routes ``cut_release`` uses with no selections; the release it opens carries ``opened_under``."""

    def __init__(self, opened_under: str) -> None:
        self.opened_under, self.bodies = opened_under, {}

    def ok(self, method, path, json=None, **_):
        self.bodies[(method, path)] = json
        if path == "/releases/policies":
            return {"name": json["name"]}
        if path == "/releases":
            return {"release_ref": "rel_x", "data_license": self.opened_under}
        if path.endswith("/manifest"):
            return {"verification": {"verified": True, "problems": []}}
        raise AssertionError((method, path))

    def call(self, method, path, json=None, **_):
        self.bodies[(method, path)] = json
        return _Response(200, {"tag": "t", "data_license": self.opened_under})


def _release_config(**extra):
    return {
        "tag": "t", "title": "T", "citation_text": "c", "contact": "x@example.invalid",
        "policy": {"name": "p", "version": "1"}, "selections": [], **extra,
    }


def _custody_passes(curation, monkeypatch):
    import types

    monkeypatch.setattr(
        curation.image, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="custody verified\n")
    )


def test_the_release_is_opened_under_the_configured_data_license(curation, monkeypatch):
    _custody_passes(curation, monkeypatch)
    server = _ReleaseServer("CC-BY-NC-4.0")

    outcome = curation.cut_release(server, _report(curation), _release_config(data_license="CC-BY-NC-4.0"), {})

    assert server.bodies[("POST", "/releases")]["data_license"] == "CC-BY-NC-4.0"
    assert outcome["release"]["data_license"] == "CC-BY-NC-4.0"


def test_a_release_opened_under_another_license_stops_the_build(curation, monkeypatch):
    _custody_passes(curation, monkeypatch)
    server = _ReleaseServer("CC-BY-4.0")

    with pytest.raises(RuntimeError, match="CC-BY-NC-4.0"):
        curation.cut_release(server, _report(curation), _release_config(data_license="CC-BY-NC-4.0"), {})


def test_a_release_with_no_configured_license_sends_none(curation, monkeypatch):
    _custody_passes(curation, monkeypatch)
    server = _ReleaseServer("CC-BY-4.0")

    curation.cut_release(server, _report(curation), _release_config(), {})

    assert "data_license" not in server.bodies[("POST", "/releases")]
