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


def test_the_log_count_includes_a_scan_log_carried_outside_the_calculations_list(modules):
    log = {"kind": "output_log", "sha256": "a" * 64, "filename": "freq.out"}
    scan = {"kind": "output_log", "sha256": "b" * 64, "filename": "scan.out"}
    payload = {
        "species": [{"calculations": [{"artifacts": [log, dict(log)]}], "statmech": {"rotors": [{"scan": {"artifacts": [scan]}}]}}],
        "transition_states": [],
    }
    assert modules.pdep_payload.output_log_counts(payload) == {"output_log_attachments": 3, "distinct_output_log_files": 2}


def test_the_stated_single_point_energies_are_compared_with_the_logs_wherever_they_sit(modules, monkeypatch):
    import base64

    from app.services import sp_energy_reconciliation

    def log(text):
        return [{"kind": "output_log", "filename": "sp.out", "content_base64": base64.b64encode(text.encode()).decode()}]

    read = {"-1.0": -1.0, "-2.0": -2.0 + 6.4e-7, "-3.0": None}
    monkeypatch.setattr(sp_energy_reconciliation, "parse_sp_energy_from_log", lambda text, method=None: read[text])
    payload = {
        "species": [
            {"calculations": [{"key": "a_sp", "sp_electronic_energy_hartree": -1.0, "artifacts": log("-1.0")}]},
            {"conformers": [{"calculation": {"key": "b_sp", "sp_electronic_energy_hartree": -2.0, "artifacts": log("-2.0")}}]},
            {"calculations": [{"key": "c_sp", "sp_electronic_energy_hartree": -3.0, "artifacts": log("-3.0")}]},
            {"calculations": [{"key": "d_freq", "artifacts": log("-1.0")}]},
        ],
        "transition_states": [],
    }

    agreement = modules.pdep_payload.single_point_energy_agreement(payload)

    assert agreement["compared"] == 2 and agreement["not_readable_from_the_log"] == ["c_sp"]
    assert agreement["within_1e-13_hartree"] == 1 and list(agreement["above_1e-13_hartree"]) == ["b_sp"]
    assert agreement["within_tolerance"] == 2 and agreement["tolerance_hartree"] == 1e-6


def test_without_a_data_root_the_payload_attaches_no_logs(modules):
    built = modules.pdep_payload.build(RUN)
    assert built["ingestion"]["output_log_attachments"] == 0
    assert built["ingestion"]["data_files_from_data_root"] == []


# --- the reference rate read from Arkane's chem.inp ----------------------------------------------------------------

CHEM_INP = """ELEMENTS
H
N
END

SPECIES
N2H3
H2
END

THERMO
END

REACTIONS    KCAL/MOLE   MOLES

NH3N(+M)<=>N2H3(+M)                                 1.000e+00 0.000     0.000
    TCHEB/ 300.000   3000.000 /
    PCHEB/ 0.010     98.692   /
    CHEB/ 2 2/
    CHEB/ 3.164e+00    -1.125e-01  /
    CHEB/ 2.506e+00    4.096e-02   /

H+H<=>H2(+M)                                        1.000e+00 0.000     0.000
    TCHEB/ 300.000   3000.000 /
    PCHEB/ 0.010     98.692   /
    CHEB/ 2 2/
    CHEB/ 3.164e+00    -1.125e-01  /
    CHEB/ 2.506e+00    4.096e-02   /

END
"""


def test_the_reference_rate_is_read_when_chem_inp_names_a_species_its_species_section_omits(modules, tmp_path):
    (tmp_path / "chem.inp").write_text(CHEM_INP)
    found = modules.pdep_payload.chemkin_reference_rate(tmp_path)
    assert found is not None and found["channel"] == "NH3N -> N2H3" and found["k_from_chem_inp"] > 0


TRANSPORT_DECLARATION = Path(__file__).resolve().parents[1] / "snapshot" / "n2h3_transport_sources.json"
ONE_D_MIN = {"cN2H2", "tN2H2", "H2NN", "N2H3", "NNH"}
NOX_2018 = {"H2", "H", "NH2", "NH"}
JASPER_MILLER_DOI = "10.1016/j.combustflame.2013.08.004"
GLARBORG_DOI = "10.1016/j.pecs.2018.01.002"


def test_the_n2h3_transport_declaration_loads_with_the_pinned_loader(modules):
    from scripts.pdep_ingestion.builder import load_transport_declaration

    declared = load_transport_declaration(TRANSPORT_DECLARATION)

    assert set(declared) == ONE_D_MIN | {"NH3N"} | NOX_2018 | {"N2"}


def test_the_n2h3_transport_declaration_cites_its_sources(modules):
    from scripts.pdep_ingestion.builder import load_transport_declaration

    declared = load_transport_declaration(TRANSPORT_DECLARATION)

    for label in ONE_D_MIN:
        assert declared[label].scientific_origin.value == "computed"
        assert declared[label].literature["doi"] == JASPER_MILLER_DOI
    assert declared["NH3N"].scientific_origin.value == "estimated"
    assert declared["NH3N"].literature["doi"] == JASPER_MILLER_DOI
    assert "N2H3" in declared["NH3N"].note and "unchanged" in declared["NH3N"].note
    for label in NOX_2018:
        assert declared[label].scientific_origin.value == "estimated"
        assert declared[label].literature["doi"] == GLARBORG_DOI
    assert declared["N2"].scientific_origin.value == "computed"
    assert declared["N2"].literature is None
    assert declared["N2"].note == "private communication (J. Jasper, Argonne)"
    # N and NH3 are not deposited as species, so their parameters are not declared.
    assert not {"N", "NH3"} & set(declared)
    for label, entry in declared.items():
        if label != "N2":
            assert {"kind", "title", "journal", "year", "volume", "pages", "doi"} <= set(entry.literature)


ENERGY_TRANSFER_NOTE = "by analogy to N3H5, private communication (J. Jasper, Argonne)"


def test_the_n2h3_energy_transfer_declaration_loads(modules):
    from scripts.pdep_ingestion.builder import load_energy_transfer_declaration

    declared = load_energy_transfer_declaration(TRANSPORT_DECLARATION)

    assert declared.scientific_origin.value == "estimated"
    assert declared.literature is None
    assert declared.note == ENERGY_TRANSFER_NOTE


def test_the_payload_states_the_declared_energy_transfer_origin(modules, tmp_path):
    declaration = tmp_path / "declaration.json"
    declaration.write_text(json.dumps({"energy_transfer": {"scientific_origin": "estimated", "note": ENERGY_TRANSFER_NOTE}}))

    built = modules.pdep_payload.build(RUN, DATA_ROOT, declaration)

    (entry,) = built["payload"]["solve"]["energy_transfer"]
    assert entry["scientific_origin"] == "estimated"
    assert entry["note"] == ENERGY_TRANSFER_NOTE
    assert "literature" not in entry
    assert built["ingestion"]["energy_transfer_origin_declared"] is True


def test_without_a_declaration_the_energy_transfer_states_no_origin(modules):
    built = modules.pdep_payload.build(RUN, DATA_ROOT)

    (entry,) = built["payload"]["solve"]["energy_transfer"]
    assert "scientific_origin" not in entry
    assert entry["note"].startswith("The run declared a single energyTransferModel")
    assert built["ingestion"]["energy_transfer_origin_declared"] is False
