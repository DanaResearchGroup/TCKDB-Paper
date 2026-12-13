"""Read sample records back from an instance and check them against the sources.

    python snapshot/readback.py --api-url http://127.0.0.1:8103 --sources my_sources.yml

One sample per configured source:

* E2: n-butane. Every output log of the E2 tasks (every level listed) is stored on its species entry, on as many
  calculations as the tasks have; other sources' logs on the same entry are counted, not compared. One output log is
  downloaded by digest and its SHA-256 equals the digest requested.
* Formic acid model: HOCHO. Its stored NASA-7 coefficients and temperature ranges equal the CHEMKIN file's.
* ARC runs: CH4 + OH (``rotor_scan_rxn_188``), the computed record stored in that orientation. Its transition state's
  output logs are files of the run folder's ``calcs/TSs``; one is downloaded by digest and its SHA-256 equals the digest requested.
* N2H3 network: one network of that name, citing the paper's DOI; every stored Chebyshev fit, evaluated by the server at
  1000 K and 1 bar, equals the same evaluation of the fits read from the Arkane ``output.py`` (relative 1e-9). The fits
  are read and evaluated in the pinned TCKDB image (``pdep_payload.py``), so nothing of TCKDB's backend is imported here.

Registers a reader account through open registration. A source with no entry is skipped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
TCKDB_ROOT = REPO_ROOT / "tckdb"
for _path in reversed(
    [
        HERE,
        TCKDB_ROOT / "schemas" / "python" / "tckdb-schemas",
        TCKDB_ROOT / "clients" / "python" / "src",
    ]
):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import yaml  # noqa: E402

import image  # noqa: E402
import source_e2  # noqa: E402
import source_pdep  # noqa: E402
from common import Session, adapter_package_paths  # noqa: E402


def uploaded_digest(artifact: dict[str, Any]) -> str:
    """The digest of the file as uploaded: ``original_sha256`` when upload masking changed it, else ``sha256``."""
    return artifact.get("original_sha256") or artifact["sha256"]


def check_artifact_digests(artifacts: list[dict[str, Any]], local: set[str], download) -> dict[str, Any]:
    """Artifact summaries against the SHA-256 digests of the local files.

    Each artifact's uploaded digest must be that of a local file, and every local file must be found. One artifact is
    downloaded by its stored digest (``download(stored_sha256) -> bytes``) and the body must hash to it; a Gaussian log is
    stored masked, so its stored digest differs from the local file's.
    """
    uploaded = {uploaded_digest(a) for a in artifacts}
    stored = sorted({a["sha256"] for a in artifacts})
    asked = stored[0] if stored else None
    body = download(asked) if asked else b""
    matches = hashlib.sha256(body).hexdigest() == asked
    return {
        "uploaded_files_found": len(uploaded),
        "masked_on_upload": len({a["sha256"] for a in artifacts if a.get("masking_rule")}),
        "stored_digests": len(stored),
        "downloaded_digest": asked,
        "downloaded_bytes": len(body),
        "download_digest_matches_stored": matches,
        "pass": bool(artifacts) and uploaded <= local and matches,
        "uploaded_files_not_local": sorted(uploaded - local),
    }


def entry_holding_run_files(by_entry: dict[str, list[dict[str, Any]]], local: set[str]) -> tuple[str | None, list[dict[str, Any]]]:
    """The entry (``by_entry``: its ref to its output-log artifacts) with the most logs that are local files, and those logs.

    Several runs can deposit a transition state for one reaction, so the first entry is not necessarily this run's.
    Returns ``(None, [])`` when no entry holds a local file.
    """
    best: tuple[str | None, list[dict[str, Any]]] = (None, [])
    for ref, logs in sorted(by_entry.items()):
        mine = [a for a in logs if uploaded_digest(a) in local]
        if len(mine) > len(best[1]):
            best = (ref, mine)
    return best


def check_e2(client, cfg: dict[str, Any]) -> dict[str, Any]:
    root = Path(cfg["root"]).expanduser()
    levels = list(cfg.get("levels") or source_e2.LEVELS_AVAILABLE)
    tasks, _ = source_e2.load_tasks(root, levels)
    mine = [t for t in tasks if t.molecule == "n_butane"]
    deposited = [t for t in mine if source_e2.parse(t).is_minimum(t.level)]
    expected_calcs = 2 * len(deposited)
    source_digests = {
        hashlib.sha256((t.directory / name).read_bytes()).hexdigest()
        for t in deposited
        for name, kind, _ in source_e2.job_files(t)
        if kind == "output_log"
    }

    species = client.search_species(smiles="CCCC", include=["conformers"])["records"]
    entry = species[0]["entries"][0]

    artifacts = client.search_artifacts(species_entry_ref=entry["species_entry_ref"], artifact_kind="output_log", limit=200)
    mine = [r for r in artifacts["records"] if uploaded_digest(r["artifact"]) in source_digests]
    found_calcs = len({r["calculation"]["calculation_ref"] for r in mine})
    digests = check_artifact_digests([r["artifact"] for r in mine], source_digests, client.download_artifact)
    return {
        "sample": "n-butane (CCCC), species entry " + entry["species_entry_ref"],
        "calculations_expected": expected_calcs,
        "calculations_with_a_source_output_log": found_calcs,
        "output_log_digests_found": digests["uploaded_files_found"],
        "output_log_digests_expected": len(source_digests),
        "output_logs_stored_masked": digests["masked_on_upload"],
        "output_logs_of_the_entry_from_other_sources": len(artifacts["records"]) - len(mine),
        "downloaded_digest": digests["downloaded_digest"],
        "downloaded_bytes": digests["downloaded_bytes"],
        "download_digest_matches_stored": digests["download_digest_matches_stored"],
        "pass": found_calcs == expected_calcs and digests["uploaded_files_found"] == len(source_digests) and digests["pass"],
    }


def check_chemkin(client, cfg: dict[str, Any]) -> dict[str, Any]:
    from tckdb_chemkin.identity import IdentityResolver, parse_species_dictionary
    from tckdb_chemkin.parser import parse_mechanism

    fixture = Path(cfg.get("fixture_dir", "tckdb/backend/tests/integration/fixtures/rmg_formic_acid_wu2026"))
    fixture = fixture if fixture.is_absolute() else REPO_ROOT / fixture
    mechanism = parse_mechanism((fixture / cfg.get("mechanism_file", "chem_annotated.inp")).read_text())
    resolver = IdentityResolver(rmg_dict=parse_species_dictionary((fixture / "species_dictionary.txt").read_text()))
    resolved = resolver.resolve_mechanism(mechanism)
    name = next(n for n in sorted(mechanism.thermo) if n.startswith("HOCHO("))
    entry = mechanism.thermo[name]
    smiles = resolved[name].smiles

    found = client.search_thermo(smiles=smiles, multiplicity=resolved[name].multiplicity, limit=5, include_reference=True)
    records = [*found["records"], *found.get("reference_records", [])]
    nasa = records[0]["thermo"]["nasa"]
    # Low block -> a1..a7, high block -> b1..b7 (see tckdb_chemkin.payloads._nasa_payload).
    same = (
        nasa["t_low"] == entry.t_low
        and nasa["t_mid"] == entry.t_common
        and nasa["t_high"] == entry.t_high
        and list(nasa["low_temperature_coefficients"]) == list(entry.coeffs_low)
        and list(nasa["high_temperature_coefficients"]) == list(entry.coeffs_high)
    )
    return {
        "sample": f"{name} ({smiles})",
        "thermo_records_found": len(records),
        "thermo_records_in_the_reference_tier": len(found.get("reference_records", [])),
        "nasa7_equals_chemkin_file": same,
        "pass": bool(records) and same,
    }


def check_arc(client, cfg: dict[str, Any]) -> dict[str, Any]:
    run = next(r for r in cfg["runs"] if r.endswith("rotor_scan_rxn_188"))
    run_dir = Path(cfg["runs_root"]).expanduser() / run
    source_digests = {
        hashlib.sha256(p.read_bytes()).hexdigest() for p in (run_dir / "calcs" / "TSs").rglob("*") if p.is_file()
    }
    found = client.search_kinetics(reactants=["C", "[OH]"], products=["[CH3]", "O"], include_reference=True)
    kinetics = [
        r for r in [*found["records"], *found.get("reference_records", [])]
        if sorted(p["smiles"] for p in r["reaction"]["reactants"]) == ["C", "[OH]"]
        and r["kinetics"]["scientific_origin"] == "computed"
    ]
    reaction_ref = kinetics[0]["reaction"]["reaction_ref"]
    states = client.search_transition_states(reaction_ref=reaction_ref, limit=200)["records"]
    by_entry: dict[str, list[dict[str, Any]]] = {}
    for state in states:
        ref = state["transition_state_entry"]["transition_state_entry_ref"]
        found_logs = client.search_artifacts(transition_state_entry_ref=ref, artifact_kind="output_log", limit=200)
        by_entry[ref] = [r["artifact"] if "artifact" in r else r for r in found_logs["records"]]
    entry_ref, summaries = entry_holding_run_files(by_entry, source_digests)
    digests = check_artifact_digests(summaries, source_digests, client.download_artifact)
    return {
        "sample": f"{run}: C + [OH] <=> [CH3] + O, transition state entry {entry_ref}",
        "kinetics_records_found": len(kinetics),
        "kinetics_records_in_the_reference_tier": len(found.get("reference_records", [])),
        "transition_state_entries_of_the_reaction": len(by_entry),
        "output_logs_of_the_entry": len(by_entry.get(entry_ref, [])),
        "output_logs_that_are_run_files": len(summaries),
        "output_logs_stored_masked": digests["masked_on_upload"],
        "downloaded_digest_matches_stored": digests["download_digest_matches_stored"],
        "pass": entry_ref is not None and digests["pass"],
    }


def check_pdep(client, cfg: dict[str, Any]) -> dict[str, Any]:
    # The request and the expected k are built in the pinned image, by TCKDB's own ingester and evaluator.
    argv, mounts = source_pdep.payload_command(cfg)
    built = json.loads(image.run(argv, {}, mounts=mounts, adapters=image.context["adapters"]).stdout)
    payload, expected = built["payload"], built["chebyshev_k_at_readback_point"]
    temperature, pressure = 1000.0, 1.0
    network = client.search_networks(has_chebyshev=True, limit=50, include_reference=True)
    network = [*network["records"], *network.get("reference_records", [])]
    mine = [r for r in network if r["network"]["name"] == payload["name"]]
    ref = mine[0]["network"]["network_ref"]
    doi = (mine[0].get("literature") or {}).get("doi")
    stored_page = client.search_network_kinetics(network_ref=ref, limit=200, include_reference=True)
    stored = [*stored_page["records"], *stored_page.get("reference_records", [])]
    found = sorted(
        client.evaluate_network_kinetics(
            r["network_kinetics"]["network_kinetics_ref"], temperature_k=temperature, pressure_bar=pressure
        )["points"][0]["k"]
        for r in stored
    )
    agree = len(found) == len(expected) and all(abs(a - b) <= 1e-9 * abs(b) for a, b in zip(found, expected))
    cited = (cfg.get("literature") or {}).get("doi", "10.1039/d4cp03837a")
    return {
        "sample": f"network {payload['name']} ({ref})",
        "networks_found": len(mine),
        "chebyshev_fits_expected": len(expected),
        "chebyshev_fits_found": len(found),
        "chebyshev_fits_in_the_reference_tier": len(stored_page.get("reference_records", [])),
        "k_at_1000_K_1_bar_equal_to_the_arkane_fits": agree,
        "literature_doi": doi,
        "pass": len(mine) == 1 and agree and (doi or "").lower() == cited.lower(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--sources", type=Path, required=True)
    args = parser.parse_args(argv)
    config = yaml.safe_load(args.sources.read_text()) or {}
    sources = config.get("sources") or {}
    if config.get("adapter_path"):  # the CHEMKIN check parses the model with the adapter of the build
        for _path in reversed(adapter_package_paths(config["adapter_path"])):
            sys.path.insert(0, str(_path))
        image.context["adapters"] = Path(config["adapter_path"]).expanduser()

    session = Session(args.api_url)
    session.register_depositor("snapshot_reader", "snapshot-reader-pass", "reader@snapshot.invalid", "Snapshot read-back")
    results: dict[str, Any] = {}
    with session.client() as client:
        for name, check in (
            ("e2_conformers", check_e2),
            ("chemkin_formic_acid", check_chemkin),
            ("arc_runs", check_arc),
            ("pdep_network", check_pdep),
        ):
            entry = sources.get(name)
            if not entry or not entry.get("enabled", True):
                results[name] = {"skipped": "no entry in the sources config", "pass": True}
                continue
            try:
                results[name] = check(client, entry)
            except Exception as exc:  # a failed read is a failed check, reported, never swallowed
                results[name] = {"error": f"{type(exc).__name__}: {exc}", "pass": False}
    print(json.dumps(results, indent=2, sort_keys=True))
    return 0 if all(r["pass"] for r in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
