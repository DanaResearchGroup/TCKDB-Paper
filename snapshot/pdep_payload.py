"""Build the N2H3 network's upload request from an Arkane run directory, in the pinned TCKDB image.

    python -m snapshot.pdep_payload /arkane [--data-root /arkane_data] [--transport-sources /transport.json]

Run by ``source_pdep.py`` and ``readback.py`` with the Arkane directory (and the data root) mounted read-only. Prints one
JSON document: the ``NetworkPDepUploadRequest`` the PDep ingester (``backend/scripts/pdep_ingestion``,
``network_only=True``, output logs attached) builds, what it could not carry over, the rate of one channel at a reference
point from the fit Arkane wrote to ``chem.inp``, and k of every Chebyshev fit of the request at the point
``readback.py`` reads the stored network at.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

#: The channel and point the network's rate is read at, as ``(reactants, products, temperature K, pressure bar)``.
REFERENCE_POINT = (("NH3N",), ("N2H3",), 1000.0, 1.0)
ATM_PER_BAR = 1.0 / 1.01325


def with_every_reaction_species_declared(text: str) -> str:
    """``text`` with each species a reaction names added to its SPECIES section.

    Arkane declares only the isomers there (the reactant channel ``NH3N`` is named in reactions and not declared), and
    the parser refuses a reaction that names an undeclared species. Nothing else in the file changes.
    """
    lines = text.splitlines()
    declared: set[str] = set()
    names: list[str] = []
    section = None
    species_end = None
    for index, line in enumerate(lines):
        word = line.strip().split()[0].upper() if line.strip() else ""
        if word in {"ELEMENTS", "SPECIES", "THERMO", "REACTIONS"} and not line.startswith((" ", "\t")):
            section = word
        elif word == "END":
            if section == "SPECIES":
                species_end = index
            section = None
        elif section == "SPECIES" and word:
            declared.update(line.split("!")[0].split())
        elif section == "REACTIONS" and word and not line.startswith((" ", "\t", "!")):
            fields = line.split("!")[0].split()
            equation = "".join(fields[:-3]) if len(fields) > 3 else ""
            for side in re.split(r"<=>|=>|=", equation.replace("(+M)", "").replace("(+m)", "")):
                names += [n for n in side.split("+") if n]
    missing = [n for n in dict.fromkeys(names) if n not in declared]
    if not missing or species_end is None:
        return text
    return "\n".join([*lines[:species_end], *missing, *lines[species_end:]]) + "\n"


def chemkin_reference_rate(root: Path) -> dict[str, Any] | None:
    """k of the reference channel at the reference point, from the Chebyshev fit Arkane wrote to ``chem.inp``.

    ``chem.inp`` gives the fit's pressure domain in atm (CHEMKIN convention) and its coefficients rounded to four
    significant figures; the stored network carries the ``output.py`` fit. Returns ``None`` without a ``chem.inp``.
    """
    path = root / "chem.inp"
    if not path.is_file():
        return None
    from app.chemistry.network_kinetics_eval import evaluate_chebyshev
    from tckdb_chemkin.parser import parse_mechanism

    reactants, products, temperature, pressure = REFERENCE_POINT
    for reaction in parse_mechanism(with_every_reaction_species_declared(path.read_text())).reactions:
        names = (tuple(sorted(n for _, n in reaction.reactants)), tuple(sorted(n for _, n in reaction.products)))
        if names != (tuple(sorted(reactants)), tuple(sorted(products))) or reaction.chebyshev is None:
            continue
        fit = reaction.chebyshev
        point = evaluate_chebyshev(
            temperature, pressure * ATM_PER_BAR, coefficients=fit.coefficients, tmin_k=fit.tmin, tmax_k=fit.tmax,
            pmin_bar=fit.pmin_atm, pmax_bar=fit.pmax_atm, stores_log10_k=True,
        )
        return {
            "channel": f"{' + '.join(reactants)} -> {' + '.join(products)}",
            "temperature_k": temperature,
            "pressure_bar": pressure,
            "k_from_chem_inp": point.k,
            "fit_line_in_chem_inp": reaction.line_no,
            "units": "s^-1 for a unimolecular channel, cm^3/(mol*s) for a bimolecular one (chem.inp)",
        }
    return None


#: The point ``readback.py`` evaluates every stored Chebyshev fit at, as ``(temperature K, pressure bar)``.
READBACK_POINT = (1000.0, 1.0)


def chebyshev_k_at_readback_point(payload: dict[str, Any]) -> list[float]:
    """k of every Chebyshev fit of the request at ``READBACK_POINT``, sorted, with TCKDB's own evaluator."""
    from app.chemistry.network_kinetics_eval import evaluate_chebyshev

    temperature, pressure = READBACK_POINT
    fits = [c for c in payload["solve"]["channel_kinetics"] if c["model_kind"] == "chebyshev"]
    return sorted(
        evaluate_chebyshev(
            temperature, pressure, coefficients=c["chebyshev"]["coefficients"], tmin_k=c["tmin_k"], tmax_k=c["tmax_k"],
            pmin_bar=c["pmin_bar"], pmax_bar=c["pmax_bar"], stores_log10_k=c["stores_log10_k"],
        ).k
        for c in fits
    )


def _output_logs(node: Any) -> list[dict[str, Any]]:
    """Every output-log artifact anywhere in the payload (calculations, scans, rotors), found by walking it."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("kind") == "output_log" and "sha256" in node:
            found.append(node)
        for value in node.values():
            found += _output_logs(value)
    elif isinstance(node, list):
        for value in node:
            found += _output_logs(value)
    return found


def output_log_counts(payload: dict[str, Any]) -> dict[str, int]:
    """How many output-log attachments the request carries, and how many distinct files (by SHA-256) they are."""
    attached = _output_logs(payload)
    return {"output_log_attachments": len(attached), "distinct_output_log_files": len({a["sha256"] for a in attached})}


def single_point_energy_agreement(payload: dict[str, Any]) -> dict[str, Any]:
    """Compare each single-point energy the payload states, wherever it sits, with the one TCKDB's parser reads from the
    attached log."""
    import base64

    from app.services.sp_energy_reconciliation import SP_ENERGY_ABS_TOL_HARTREE, parse_sp_energy_from_log

    differences: dict[str, float] = {}
    unread: list[str] = []

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            stated = node.get("sp_electronic_energy_hartree")
            logs = [a for a in node.get("artifacts", []) if isinstance(a, dict) and a.get("kind") == "output_log"]
            if stated is not None and logs:
                text = base64.b64decode(logs[0]["content_base64"]).decode("utf-8", errors="replace")
                read = parse_sp_energy_from_log(text, (node.get("level_of_theory") or {}).get("method"))
                if read is None:
                    unread.append(node["key"])
                else:
                    differences[node["key"]] = abs(stated - read)
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(payload)
    exact = 1e-13
    return {
        "compared": len(differences),
        "not_readable_from_the_log": sorted(unread),
        "within_1e-13_hartree": sum(1 for d in differences.values() if d <= exact),
        "above_1e-13_hartree": {key: d for key, d in sorted(differences.items()) if d > exact},
        "largest_difference_hartree": max(differences.values(), default=None),
        "tolerance_hartree": SP_ENERGY_ABS_TOL_HARTREE,
        "within_tolerance": sum(1 for d in differences.values() if d <= SP_ENERGY_ABS_TOL_HARTREE),
    }


def build(root: Path, data_root: Path | None = None, transport_sources: Path | None = None) -> dict[str, Any]:
    from scripts.pdep_ingestion.builder import (
        build_network_pdep_payload,
        load_energy_transfer_declaration,
        load_transport_declaration,
    )

    declaration = load_transport_declaration(transport_sources) if transport_sources else None
    energy_transfer = load_energy_transfer_declaration(transport_sources) if transport_sources else None
    payload, gap = build_network_pdep_payload(
        root,
        include_artifacts=True,
        network_only=True,
        data_root=data_root,
        transport_declaration=declaration,
        energy_transfer_declaration=energy_transfer,
    )
    ingestion = {
        "species_built": gap.species_built,
        "species_skipped": [list(item) for item in gap.species_skipped],
        "species_with_statmech": gap.species_with_statmech,
        "transition_states_with_geometry": gap.ts_built,
        "transition_states_without_geometry": gap.ts_stub_no_geometry,
        "transition_state_irc_logs": gap.ts_irc_logs,
        "rotor_treatment_unstated": gap.treatment_unstated,
        "micro_reactions": gap.micro_reactions,
        "channels_built": gap.channels_built,
        "channels_well_skipping": len(gap.channels_well_skipping),
        "channels_unmapped": [list(item) for item in gap.channels_unmapped],
        "channels_duplicate": [list(item) for item in gap.channels_duplicate],
        "pdep_non_chebyshev": [list(item) for item in gap.pdep_non_chebyshev],
        "unstorable_fields": gap.unstorable_fields,
        "transport_declared": gap.transport_declared,
        "transport_undeclared": gap.transport_undeclared,
        "energy_transfer_origin_declared": gap.energy_transfer_origin_declared,
        "data_files_from_data_root": gap.data_files_from_data_root,
        "followups": gap.followups,
        **output_log_counts(payload),
        "single_point_energy_agreement": single_point_energy_agreement(payload),
    }
    return {
        "payload": payload,
        "ingestion": ingestion,
        "arkane_reference_rate": chemkin_reference_rate(root),
        "chebyshev_k_at_readback_point": chebyshev_k_at_readback_point(payload),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", type=Path)
    parser.add_argument("--data-root", type=Path)
    parser.add_argument("--transport-sources", type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(build(args.root, args.data_root, args.transport_sources), default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
