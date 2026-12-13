"""The N2H3 network source (``snapshot/source_pdep.py``, ``snapshot/pdep_payload.py``): the data root and the logs."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

SNAPSHOT_DIR = Path(__file__).resolve().parents[1] / "snapshot"
ROOT_FIXTURE = Path(__file__).resolve().parents[1] / "tckdb" / "backend" / "tests" / "fixtures" / "pdep" / "hydrazine_data_root"
RUN, DATA_ROOT = ROOT_FIXTURE / "run", ROOT_FIXTURE / "data_MRCI"


@pytest.fixture(scope="module")
def modules():
    sys.path.insert(0, str(SNAPSHOT_DIR))
    try:
        import build
        import common
        import pdep_payload
        import source_pdep

        yield types.SimpleNamespace(build=build, common=common, pdep_payload=pdep_payload, source_pdep=source_pdep)
    finally:
        sys.path.remove(str(SNAPSHOT_DIR))


def _run_dir(tmp_path: Path) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    (run / "input.py").write_text("")
    (run / "output.py").write_text("")
    return run


def test_validate_requires_an_existing_data_root(modules, tmp_path):
    run = _run_dir(tmp_path)
    assert modules.source_pdep.validate({"arkane_dir": str(run)}) == [
        "pdep_network: 'data_root' (the directory holding the output logs) is required"
    ]
    missing = modules.source_pdep.validate({"arkane_dir": str(run), "data_root": str(tmp_path / "nope")})
    assert any("data_root" in p and "not a directory" in p for p in missing)
    afile = tmp_path / "file"
    afile.write_text("x")
    assert any("not a directory" in p for p in modules.source_pdep.validate({"arkane_dir": str(run), "data_root": str(afile)}))
    assert modules.source_pdep.validate({"arkane_dir": str(run), "data_root": str(tmp_path)}) == []


def test_validate_requires_the_transport_sources_file_when_named(modules, tmp_path):
    run = _run_dir(tmp_path)
    cfg = {"arkane_dir": str(run), "data_root": str(tmp_path), "transport_sources": str(tmp_path / "missing.json")}
    assert any("transport_sources" in p for p in modules.source_pdep.validate(cfg))


def test_the_data_root_and_the_transport_file_are_private_paths(modules):
    assert {"data_root", "transport_sources"} <= modules.build.PATH_KEYS


class _Client:
    def __init__(self, seen):
        self.seen = seen

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def upload(self, kind, payload, idempotency_key=None):
        self.seen["upload"] = (kind, idempotency_key)
        return {"network_ref": "net_x"}


def test_deposit_mounts_the_data_root_and_asks_for_the_logs(modules, monkeypatch, tmp_path):
    source_pdep = modules.source_pdep
    run, root, transport = _run_dir(tmp_path), tmp_path / "root", tmp_path / "transport.json"
    root.mkdir()
    transport.write_text("{}")
    seen: dict = {}
    built = {
        "payload": {"name": "N2H3", "species": [], "transition_states": [], "micro_reactions": [], "states": [], "channels": []},
        "ingestion": {"output_log_attachments": 0},
        "arkane_reference_rate": None,
    }

    def fake_run(argv, env, **options):
        seen.update(argv=argv, options=options)
        return types.SimpleNamespace(stdout=json.dumps(built), returncode=0)

    monkeypatch.setattr(source_pdep.image, "run", fake_run)
    report = modules.common.Report()
    cfg = {"arkane_dir": str(run), "data_root": str(root), "transport_sources": str(transport)}
    source_pdep.deposit(types.SimpleNamespace(client=lambda: _Client(seen)), cfg, report, tmp_path)

    mounts = {inside: host for host, inside in seen["options"]["mounts"].items()}
    assert mounts == {"/arkane": run.resolve(), "/arkane_data": root.resolve(), "/transport_sources.json": transport.resolve()}
    assert seen["argv"][-4:] == ["--data-root", "/arkane_data", "--transport-sources", "/transport_sources.json"]
    assert report.source("pdep_network")["status"] == "deposited"


def test_the_payload_attaches_the_logs_found_under_the_data_root(modules):
    built = modules.pdep_payload.build(RUN, DATA_ROOT)

    ingestion = built["ingestion"]
    assert ingestion["output_log_attachments"] > 0
    assert ingestion["distinct_output_log_files"] == ingestion["output_log_attachments"]
    assert ingestion["data_files_from_data_root"]
    assert "transport_undeclared" in ingestion and "followups" in ingestion
    attached = [
        a for e in (*built["payload"]["species"], *built["payload"]["transition_states"])
        for c in e.get("calculations", []) for a in c.get("artifacts", [])
    ]
    assert len(attached) == ingestion["output_log_attachments"]
    assert all(a["kind"] == "output_log" and "/" not in a["filename"] for a in attached)


def test_without_a_data_root_the_payload_attaches_no_logs(modules):
    built = modules.pdep_payload.build(RUN)
    assert built["ingestion"]["output_log_attachments"] == 0
    assert built["ingestion"]["data_files_from_data_root"] == []
