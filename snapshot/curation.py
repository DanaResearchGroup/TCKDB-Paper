"""Curation of the deposits, by a curator account the build creates.

A curator account is created with the operator CLI (no public route grants the role). Through the public curator routes
it then:

1. approves every pending submission (``POST /submissions/{id}/approve``) except the ones held for a record-level
   review. When the server asks for the records to be checked first, every record is marked checked
   (``POST /record-reviews/{record_type}/{record_id}/check``) and the approval is made again. Only records backed by
   calculations with output logs are approved: the others are listed as skipped, and a submission with nothing
   approvable stays pending and is listed;
2. reviews the caught-error run record by record (``caught_error`` in the sources file): a structure-evidence finding on
   its transition state (``POST /curation/structure-evidence-findings``), its transition state, kinetics and transition-state
   calculations rejected, then every record the submission's approval plan still lists approved, sources first
   (``PATCH /record-reviews/{record_type}/{record_id}``);
3. cuts one dataset release (``release`` in the sources file): a curation policy, a draft, its selections, and the
   publication. A deposit the release ships without a rights basis is attested by the curator with ``source_terms`` when
   it came from a source whose terms the sources file names, and stops the build otherwise;
4. for the use-case run (``use_case`` in the sources file), grades the reproducibility of its rate record and of every
   calculation of its deposit (``POST /curation/reproducibility-assessments/{record_type}/{record_id}/evaluate``), and,
   as the depositor, tries to add a file to its approved transition-state optimisation
   (``POST /calculations/{calculation_ref}/artifacts``). The server must refuse that with 409; anything else stops the
   build.

Every summary, note and rationale written says that the build script wrote it for a demonstration.
"""

from __future__ import annotations

import re
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

import image
from common import Report, Session
from tckdb_client.errors import TCKDBHTTPError

DEMONSTRATION = "Written by the paper build script as a demonstration of the curation overlay; not an independent review."
APPROVAL_SUMMARY = (
    "Approved by the paper build script as a demonstration of the curation overlay. "
    "This is not an independent review; the depositor and the build script are the same project."
)


def create_curator(db_env: dict[str, str], username: str, password: str, email: str, full_name: str) -> str:
    """Create a curator account with the operator CLI, in the pinned image."""
    done = image.run(
        [
            "python", "scripts/bootstrap_admin.py",
            "--username", username, "--email", email, "--full-name", full_name, "--role", "curator",
        ],
        {**db_env, "TCKDB_BOOTSTRAP_PASSWORD": password},
    )
    return done.stdout.strip()


PAGE = 200


class Curator:
    """The curator's authenticated HTTP session against the instance."""

    def __init__(self, session: Session, username: str, password: str) -> None:
        self.base = session.base
        self.http = httpx.Client(timeout=120.0)
        login = self.http.post(self.base + "/auth/login", json={"username": username, "password": password})
        login.raise_for_status()
        self.auth = session.session_header(login)

    def close(self) -> None:
        self.http.close()

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self.http.request(method, self.base + path, headers=self.auth, **kwargs)

    def ok(self, method: str, path: str, **kwargs: Any) -> Any:
        """Call and return the JSON body; raise with the server's answer on any non-2xx status."""
        response = self.call(method, path, **kwargs)
        if response.status_code >= 300:
            raise RuntimeError(f"{method} {path} -> {response.status_code}: {response.text[:500]}")
        return response.json() if response.content else None


def _pending(curator: Curator) -> list[dict[str, Any]]:
    """Return every submission awaiting review, paged to the end."""
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = curator.ok("GET", "/submissions/for-review", params={"limit": PAGE, "offset": offset})
        if not page:
            return rows
        rows.extend(page)
        offset += len(page)


NO_APPROVABLE = "submission_has_no_approvable_record"
REVIEW_INCOMPLETE = "submission_review_incomplete"
CHECK_NOTE = "Checked by the paper build script as a demonstration. This is not an independent review."


def _approve(curator: Curator, submission_id: int, summary: str) -> httpx.Response:
    return curator.call("POST", f"/submissions/{submission_id}/approve", json={"summary": summary})


def mark_submission_checked(curator: Curator, submission_id: int) -> int:
    """Mark every reviewable record of the submission checked (an artifact takes no check); return how many."""
    checked = 0
    for row in sorted(_submission_reviews(curator, submission_id), key=lambda r: (r["record_type"], r["record_id"])):
        if row["record_type"] == "artifact":
            continue
        curator.ok("POST", f"/record-reviews/{row['record_type']}/{row['record_id']}/check", json={"note": CHECK_NOTE})
        checked += 1
    return checked


def approve_all(
    curator: Curator, report: Report, hold: frozenset[str] = frozenset(), summary: str = APPROVAL_SUMMARY
) -> dict[str, Any]:
    """Approve every pending submission except those in ``hold``.

    The server asks for the records of a submission to be checked before it approves; when it does (409
    ``submission_review_incomplete``) every reviewable record is marked checked and the approval is made again. A
    submission with nothing the server can approve (409 ``submission_has_no_approvable_record``) is left pending and
    listed; any other refusal stops the build.
    """
    approved = approved_records = checked = kept = 0
    skipped: list[dict[str, Any]] = []
    nothing: list[str] = []
    failed: list[dict[str, Any]] = []
    for row in sorted(_pending(curator), key=lambda r: r["id"]):
        ref = row.get("public_ref")
        if ref in hold:
            continue
        response = _approve(curator, row["id"], summary)
        if response.status_code == 409 and REVIEW_INCOMPLETE in response.text:
            checked += mark_submission_checked(curator, row["id"])
            response = _approve(curator, row["id"], summary)
        if response.status_code == 200:
            body = response.json()
            approved += 1
            approved_records += body.get("approved_record_count") or 0
            kept += len(body.get("superseded_records_kept") or [])
            skipped += [
                {"record_type": s.get("record_type"), "reason": s.get("reason")} for s in body.get("skipped_records") or []
            ]
            continue
        if response.status_code == 409 and NO_APPROVABLE in response.text:
            nothing.append(ref)
            code = NO_APPROVABLE
        else:
            failed.append({"submission_ref": ref, "status": response.status_code, "body": response.text[:300]})
            code = "submission_approve_" + str(response.status_code)
        report.refusals.append(
            {"source": "curation", "where": f"approve {ref}", "code": code, "status": response.status_code,
             "message": response.text[:300]}
        )
    still_pending = sorted(r.get("public_ref") for r in _pending(curator) if r.get("public_ref") not in hold)
    if failed or set(still_pending) - set(nothing):
        raise RuntimeError(
            f"approval incomplete: {approved} approved, {len(failed)} approval(s) failed, "
            f"{len(still_pending)} submission(s) still pending; first failure: {failed[:1]}"
        )
    return {
        "approved_submissions": approved,
        "approved_record_count": approved_records,
        "records_checked": checked,
        "skipped_records": {
            "count": len(skipped),
            "by_reason": dict(sorted(Counter(s["reason"] for s in skipped).items())),
            "by_record_type": dict(sorted(Counter(str(getattr(s["record_type"], "value", s["record_type"])) for s in skipped).items())),
        },
        "superseded_records_kept": kept,
        "nothing_approvable": {"count": len(nothing), "submission_refs": sorted(nothing)},
        "held_for_record_review": sorted(hold),
        "failed": failed,
        "pending_after": len(still_pending),
        "summary_written": summary,
    }


# --------------------------------------------------------------------------
# deposits of the ARC source
# --------------------------------------------------------------------------


def arc_response(report: Report, run: str) -> dict[str, Any]:
    """The server's response to the one computed-reaction bundle of ``run``, as the ARC source recorded it."""
    for entry in report.source("arc_runs").get("runs") or []:
        if entry["run"] == run:
            uploaded = [p for p in entry["payloads"] if p["status"] == "uploaded" and p["payload_kind"] == "computed_reaction"]
            if len(uploaded) != 1:
                raise RuntimeError(f"curation: {run} has {len(uploaded)} uploaded computed_reaction bundles, not one")
            return uploaded[0]["response"]
    raise RuntimeError(f"curation: {run} is not among the deposited ARC runs")


def record_ref(curator: Curator, record_type: str, record_id: int) -> str:
    return curator.ok("GET", f"/record-reviews/{record_type}/{record_id}")["record_public_ref"]


def _submission_reviews(curator: Curator, submission_id: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = curator.ok("GET", "/record-reviews", params={"submission_id": submission_id, "limit": PAGE, "skip": offset})
        if not page:
            break
        rows.extend(page)
        offset += len(page)
        if len(page) < PAGE:
            break
    return rows


IDENTITY_REJECTED = "identity_record_rejected"


def _patch_review(curator: Curator, row: dict[str, Any], status: str, note: str) -> httpx.Response:
    return curator.call(
        "PATCH", f"/record-reviews/{row['record_type']}/{row['record_id']}", json={"status": status, "note": note}
    )


def _review_result(row: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    return {
        "record_type": row["record_type"], "record_id": row["record_id"],
        "record_ref": body.get("record_public_ref"), "status": body["status"],
    }


def _set_review(curator: Curator, row: dict[str, Any], status: str, note: str) -> dict[str, Any]:
    response = _patch_review(curator, row, status, note)
    if response.status_code >= 300:
        raise RuntimeError(f"PATCH /record-reviews/{row['record_type']}/{row['record_id']} -> {response.status_code}: {response.text[:500]}")
    return _review_result(row, response.json())


def _plan_rows(
    plan_entries: list[dict[str, Any]], rows: list[dict[str, Any]]
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """The review rows the plan's entries stand for: those with a public ref by (record type, ref), and per record type
    the unnamed ones.

    A record with none (an applied energy correction) cannot be told from its siblings by the plan, so the entries of that
    type stand for the type's unnamed, unreviewed, unrejected rows in id order, and the numbers must agree.
    """
    named = {(row["record_type"], row.get("record_public_ref")): row for row in rows if row.get("record_public_ref")}
    unnamed: dict[str, list[dict[str, Any]]] = {}
    for row in sorted(rows, key=lambda r: r["record_id"]):
        if not row.get("record_public_ref") and row.get("status") not in ("approved", "rejected"):
            unnamed.setdefault(row["record_type"], []).append(row)
    wanted = Counter(str(e["record_type"]) for e in plan_entries if not e.get("record_ref"))
    for kind, count in wanted.items():
        if len(unnamed.get(kind, [])) != count:
            raise RuntimeError(
                f"curation: the approval plan lists {count} unnamed {kind} record(s) and the submission has "
                f"{len(unnamed.get(kind, []))} to review"
            )
    for entry in plan_entries:
        if entry.get("record_ref") and (str(entry["record_type"]), entry["record_ref"]) not in named:
            raise RuntimeError(f"curation: the approval plan lists {entry['record_ref']}, which has no review row")
    return named, unnamed


def _refused_as_identity(response: Any) -> bool:
    return response.status_code == 409 and IDENTITY_REJECTED in response.text


def _patch_failed(row: dict[str, Any], response: Any) -> RuntimeError:
    return RuntimeError(
        f"PATCH /record-reviews/{row['record_type']}/{row['record_id']} -> {response.status_code}: {response.text[:500]}"
    )


def approve_in_plan_order(curator: Curator, submission_id: int, rows: list[dict[str, Any]], note: str) -> dict[str, Any]:
    """Approve record by record the records the submission's approval plan lists, in its order (sources first).

    ``rows`` are the submission's review rows. The plan is read after any rejection. It lists under ``would_approve`` what
    the approval would approve and under ``blocking_records`` what it refuses: a record the curator rejected (listed in the
    result as already rejected), and a record resting on a rejected identity record, which is left as it was and listed with
    its reason (``identity_record_rejected``). The plan cannot say which unnamed row such a record is, so the unnamed rows of
    its type are tried in id order and the server's 409 names it. Any other refusal stops the build. The rows are read
    again afterwards: every row patched must now be approved, and no other row may have changed.
    """
    plan = curator.ok("GET", f"/submissions/{submission_id}/approval-plan")
    would_approve = plan["would_approve"]
    blocking = plan.get("blocking_records") or []
    already_rejected = []
    identity_blocked = []
    for blocked in blocking:
        kind, ref, code = str(blocked["record_type"]), blocked.get("record_ref"), blocked.get("refusal_code")
        if code == IDENTITY_REJECTED:
            identity_blocked.append(blocked)
        elif code is not None:
            raise RuntimeError(f"curation: the approval plan blocks {kind} {ref} with {code}")
        elif blocked.get("review_status") == "rejected":
            already_rejected.append({"record_type": kind, "record_ref": ref})
        else:
            raise RuntimeError(
                f"curation: the approval plan blocks {kind} {ref}, whose review status is {blocked.get('review_status')}"
            )
    named, unnamed = _plan_rows(would_approve + identity_blocked, rows)
    unnamed_blocked = Counter(str(b["record_type"]) for b in identity_blocked if not b.get("record_ref"))

    approved = []
    refused = []

    def refuse(row: dict[str, Any], ref: str | None) -> None:
        refused.append(
            {"record_type": row["record_type"], "record_id": row["record_id"], "record_ref": ref, "reason": IDENTITY_REJECTED}
        )

    for entry in would_approve:
        kind = str(entry["record_type"])
        while True:
            row = named[(kind, entry["record_ref"])] if entry.get("record_ref") else unnamed[kind].pop(0)
            response = _patch_review(curator, row, "approved", note)
            if _refused_as_identity(response) and not entry.get("record_ref") and unnamed_blocked[kind] > 0:
                unnamed_blocked[kind] -= 1
                refuse(row, None)
            elif response.status_code >= 300:
                raise _patch_failed(row, response)
            else:
                approved.append(_review_result(row, response.json()))
                break
    # The unnamed blocked records the approvals above did not meet are the rows left; each must be refused.
    probes = [(str(b["record_type"]), b.get("record_ref")) for b in identity_blocked if b.get("record_ref")]
    for kind, count in list(unnamed_blocked.items()):
        probes += [(kind, None)] * count
        unnamed_blocked[kind] = 0
    for kind, ref in probes:
        row = named[(kind, ref)] if ref else unnamed[kind].pop(0)
        response = _patch_review(curator, row, "approved", note)
        if not _refused_as_identity(response):
            raise RuntimeError(
                f"curation: the approval plan blocks {kind} {ref or ''} as {IDENTITY_REJECTED}, but PATCH "
                f"/record-reviews/{kind}/{row['record_id']} answered {response.status_code}"
            )
        refuse(row, ref)
    left = [
        {"record_type": str(w["record_type"]), "record_ref": w.get("record_ref"), "reason": w["reason"]}
        for w in plan.get("would_refuse") or []
    ]
    left += [{k: r[k] for k in ("record_type", "record_ref", "reason")} for r in refused]
    before = {(r["record_type"], r["record_id"]): r.get("status") for r in rows}
    after = {
        (r["record_type"], r["record_id"]): r.get("status")
        for r in _submission_reviews(curator, submission_id) if r["record_type"] != "artifact"
    }
    patched = {(a["record_type"], a["record_id"]) for a in approved}
    changed = {key for key, status in after.items() if before.get(key) != status}
    if len(patched) != len(approved) or changed != patched or any(after[key] != "approved" for key in patched):
        raise RuntimeError(
            f"curation: {len(approved)} approval(s) made, {len(patched)} distinct row(s) patched, "
            f"{len(changed)} row(s) changed status"
        )
    if len(approved) + len(refused) != len(would_approve) + len(identity_blocked):
        raise RuntimeError("curation: an entry of the approval plan was neither approved nor refused")
    return {"approved": approved, "left_unapproved": left, "already_rejected": already_rejected}


def review_caught_error(curator: Curator, report: Report, cfg: dict[str, Any]) -> dict[str, Any]:
    """Record a finding on the run's transition state, reject its transition state and kinetics, approve the rest."""
    response = arc_response(report, cfg["run"])
    calcs = response["calculation_key_refs"]
    ts_calcs = {ref for key, ref in calcs.items() if key.startswith("ts_")}
    opt = curator.ok("GET", f"/scientific/calculations/{calcs['ts_opt']}", params={"include": "output_geometries"})
    geometry_ref = opt["record"]["output_geometries"][0]["geometry_ref"]
    finding_cfg = cfg["finding"]
    finding_body = {
        "scope": "geometry",
        "subject_ref": geometry_ref,
        "kind": finding_cfg["kind"],
        "verdict": finding_cfg["verdict"],
        "rationale": f"{finding_cfg['rationale']} {DEMONSTRATION}",
        "source_calculation_ref": calcs["ts_freq"],
    }
    finding = curator.ok("POST", "/curation/structure-evidence-findings", json=finding_body)

    note_reject = f"{cfg['reject_note']} Finding {finding['finding_ref']}. {DEMONSTRATION}"
    note_approve = f"{cfg['approve_note']} {DEMONSTRATION}"
    rejected: list[dict[str, Any]] = []
    rows = [r for r in _submission_reviews(curator, response["submission_id"]) if r["record_type"] != "artifact"]
    for row in sorted(rows, key=lambda r: (r["record_type"], r["record_id"])):
        kind = row["record_type"]
        reject = (
            kind in ("transition_state", "transition_state_entry")
            or (kind == "kinetics" and row["record_id"] in response["kinetics_ids"])
            or (kind == "calculation" and row.get("record_public_ref") in ts_calcs)
        )
        if reject:
            rejected.append(_set_review(curator, row, "rejected", note_reject))
    current = [r for r in _submission_reviews(curator, response["submission_id"]) if r["record_type"] != "artifact"]
    placed = approve_in_plan_order(curator, response["submission_id"], current, note_approve)
    approved = placed["approved"]
    if not any(r["record_type"] == "kinetics" for r in rejected) or not any(
        r["record_type"] == "transition_state_entry" for r in rejected
    ):
        raise RuntimeError(f"curation: {cfg['run']}: the transition state entry and the kinetics were not both rejected")
    return {
        "run": cfg["run"],
        "submission_ref": response["submission_ref"],
        "grain": "record (PATCH /record-reviews); the submission itself stays unapproved",
        "finding_request": finding_body,
        "finding": finding,
        "rejected": rejected,
        "approved": approved,
        "left_unapproved": placed["left_unapproved"],
        "already_rejected": placed["already_rejected"],
    }


# --------------------------------------------------------------------------
# dataset release
# --------------------------------------------------------------------------

_DEPOSIT = re.compile(r"deposit (sub_[a-z2-7]{26})")


def _selection_ref(curator: Curator, report: Report, selection: dict[str, Any]) -> str:
    response = arc_response(report, selection["run"])
    kind = selection["record"]
    if kind == "kinetics":
        return record_ref(curator, "kinetics", response["kinetics_ids"][0])
    if kind == "transition_state_entry":
        return record_ref(curator, "transition_state_entry", response["transition_state_entry_id"])
    if kind == "thermo":
        mine = {record_ref(curator, "thermo", i) for i in response["thermo_ids"]}
        found = curator.ok("GET", "/scientific/thermo/search", params={"smiles": selection["smiles"], "limit": 200})
        refs = sorted(mine & {r["thermo"]["thermo_ref"] for r in found["records"]})
        if len(refs) != 1:
            raise RuntimeError(f"curation: {selection['run']} has {len(refs)} thermo records for {selection['smiles']}")
        return refs[0]
    raise RuntimeError(f"curation: unknown selection record kind {kind!r}")


def _attest(curator: Curator, report: Report, message: str, data_license: str, terms: dict[str, str]) -> dict[str, Any]:
    """Attest the deposit a refusal names, with the terms of the source that made it; raise when no source's terms apply."""
    match = _DEPOSIT.search(message)
    if match is None:
        raise RuntimeError(f"curation: a rights refusal names no deposit: {message[:300]}")
    ref = match.group(1)
    for source, text in sorted(terms.items()):
        if ref in set(report.source(source).get("submission_refs") or []):
            body = {"license": data_license, "basis": "source_terms", "source_terms": text, "note": DEMONSTRATION}
            curator.ok("POST", f"/submissions/{ref}/rights-attestations", json=body)
            return {"submission_ref": ref, "source": source}
    raise RuntimeError(f"curation: deposit {ref} has no rights basis and no source terms apply to it: {message[:300]}")


def _with_attestations(curator, report, call, data_license, terms, attested) -> Any:
    """Make ``call``; on a rights refusal, attest the deposit it names and try again."""
    for _ in range(1000):
        response = call()
        if response.status_code < 300:
            return response.json()
        text = response.text
        if response.status_code == 422 and "rights_basis_missing" in text:
            attested.append(_attest(curator, report, text, data_license, terms))
            continue
        raise RuntimeError(f"curation: release call refused ({response.status_code}): {text[:500]}")
    raise RuntimeError("curation: more than 1000 rights attestations needed")


def cut_release(curator: Curator, report: Report, cfg: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    """Register the policy, open the release, append its selections, check custody, publish, and read the manifest."""
    policy = curator.ok("POST", "/releases/policies", json=cfg["policy"])
    keys = ("tag", "title", "citation_text", "contact", "changelog_entry", "description", "data_license", "code_license")
    create = {k: cfg[k] for k in keys if k in cfg}
    create.update(curation_policy_name=cfg["policy"]["name"], curation_policy_version=cfg["policy"]["version"])
    release = curator.ok("POST", "/releases", json=create)
    for key in ("data_license", "code_license"):
        if key in cfg and release.get(key) != cfg[key]:
            raise RuntimeError(f"curation: the release was opened with {key} {release.get(key)!r}, not {cfg[key]!r}")
    handle = cfg["tag"]
    data_license = release.get("data_license") or "CC-BY-4.0"
    terms = dict(cfg.get("source_terms") or {})
    attested: list[dict[str, Any]] = []
    selections = []
    for selection in cfg["selections"]:
        ref = _selection_ref(curator, report, selection)
        body = {"record_ref": ref, "rationale": f"{selection['rationale']} {DEMONSTRATION}"}
        made = _with_attestations(
            curator, report, lambda b=body: curator.call("POST", f"/releases/{handle}/selections", json=b),
            data_license, terms, attested,
        )
        selections.append({"record": selection["record"], "record_ref": ref, "selection": made})
    custody = image.run(
        ["python", "scripts/ops/verify_artifact_integrity.py", "--release", release["release_ref"]], env, check=False
    )
    if custody.returncode != 0:
        raise RuntimeError(f"curation: artifact custody check failed ({custody.returncode}): {custody.stdout[-500:]}")
    published = _with_attestations(
        curator, report, lambda: curator.call("POST", f"/releases/{handle}/publish"), data_license, terms, attested
    )
    manifest = curator.ok("GET", f"/scientific/releases/{handle}/manifest")
    return {
        "policy": policy,
        "release": published,
        "selections": selections,
        "rights_attested_by_curator": attested,
        "custody_check": custody.stdout.strip().splitlines()[-1:],
        "manifest_verified": (manifest.get("verification") or {}).get("verified"),
        "manifest_problems": (manifest.get("verification") or {}).get("problems"),
        "doi_minted": False,
    }


# --------------------------------------------------------------------------
# the use case: reproducibility grades, and a file refused on an approved calculation
# --------------------------------------------------------------------------

PROBE_FILENAME = "approved_calculation_probe.log"
PROBE_TEXT = (
    "Written by the paper build script to show that a file cannot be added to an approved calculation. "
    "The server is expected to refuse it.\n"
)


def grade_use_case(curator: Curator, report: Report, run: str) -> dict[str, Any]:
    """Grade the reproducibility of the run's rate record and of every calculation its deposit holds."""
    response = arc_response(report, run)
    if len(response["kinetics_ids"]) != 1:
        raise RuntimeError(f"curation: {run} deposited {len(response['kinetics_ids'])} rate records, not one")
    rows = [
        row
        for row in _submission_reviews(curator, response["submission_id"])
        if row["record_type"] == "calculation"
        or (row["record_type"] == "kinetics" and row["record_id"] in response["kinetics_ids"])
    ]
    graded = []
    for row in sorted(rows, key=lambda r: (r["record_type"], r["record_id"])):
        body = curator.ok("POST", f"/curation/reproducibility-assessments/{row['record_type']}/{row['record_id']}/evaluate")
        graded.append(
            {
                "record_type": row["record_type"],
                "record_ref": row.get("record_public_ref"),
                "grade": body["grade"],
                "rubric": f"{body['rubric_name']} v{body['rubric_version']}",
            }
        )
    if not any(g["record_type"] == "kinetics" for g in graded):
        raise RuntimeError(f"curation: {run}: the rate record was not graded")
    return {"run": run, "submission_ref": response["submission_ref"], "graded": graded}


def _artifact_count(curator: Curator, calculation_ref: str) -> int:
    """Every artifact of the calculation, read page by page."""
    params: dict[str, Any] = {"calculation_ref": calculation_ref, "limit": 200}
    count = 0
    while True:
        body = curator.ok("GET", "/scientific/artifacts/search", params=params)
        count += len(body["records"])
        if not body.get("next_cursor"):
            return count
        params = {**params, "cursor": body["next_cursor"]}


def add_file_to_approved_calculation(session: Session, curator: Curator, report: Report, run: str) -> dict[str, Any]:
    """As the depositor, try to add a file to the run's approved transition-state optimisation; require a 409."""
    response = arc_response(report, run)
    calculation_ref = response["calculation_key_refs"]["ts_opt"]
    reviews = [
        row
        for row in _submission_reviews(curator, response["submission_id"])
        if row["record_type"] == "calculation" and row.get("record_public_ref") == calculation_ref
    ]
    if len(reviews) != 1 or reviews[0]["status"] != "approved":
        raise RuntimeError(f"curation: {run}: the transition-state optimisation {calculation_ref} is not approved")
    before = _artifact_count(curator, calculation_ref)
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / PROBE_FILENAME
        probe.write_text(PROBE_TEXT)
        try:
            session.client().upload_artifact(calculation_ref, probe, "output_log", filename=PROBE_FILENAME)
        except TCKDBHTTPError as exc:
            status, detail = exc.status_code, exc.detail if exc.detail is not None else exc.response_text
        else:
            raise RuntimeError(f"curation: {run}: an approved calculation accepted a new file ({calculation_ref})")
    after = _artifact_count(curator, calculation_ref)
    if status != 409 or after != before:
        raise RuntimeError(
            f"curation: {run}: adding a file to approved {calculation_ref} answered {status} ({detail!r}); "
            f"artifacts {before} -> {after}"
        )
    return {
        "run": run,
        "calculation_ref": calculation_ref,
        "calculation": "transition-state optimisation",
        "review_status": "approved",
        "request": f"POST /calculations/{calculation_ref}/artifacts as the depositor ({PROBE_FILENAME}, output_log)",
        "status_code": status,
        "detail": detail,
        "artifacts_before": before,
        "artifacts_after": after,
    }
