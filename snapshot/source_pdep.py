"""Source 3: the N2H3 pressure-dependent network (Keslin, Kaplan and Grinberg Dana, PCCP 2025, 27, 2680).

The Arkane run directory is turned into one ``NetworkPDepUploadRequest`` by the PDep ingester
(``backend/scripts/pdep_ingestion``, which reads ``input.py``, ``output.py`` and ``supporting_information.csv``), run in
the pinned TCKDB image by ``pdep_payload.py``, and posted to ``/uploads/networks/pdep`` from the host. The deposit cites the paper by DOI (``literature``). What the ingester could not
carry over is recorded under ``ingestion`` in the build report, and the rate of one channel at a reference point, from
the fit Arkane wrote to ``chem.inp``, under ``arkane_reference_rate``.

The output logs the run's ``input.py`` names (``Log()``) live outside the run directory. ``data_root`` is the directory
they are found under (read-only); the ingester attaches each as an ``output_log`` of its calculation, and the data files
(``<label>.py``) it finds there stand in for ones missing from the run. ``transport_sources`` (optional) is a JSON file
declaring where each species' collision parameters come from, and under ``energy_transfer`` where the network's
energy-transfer model comes from; without it the species carry no transport block and the model states no origin.

Entry::

    pdep_network:
      enabled: true
      arkane_dir: /path/to/Final_Final_CCSDT_F12_Aug_F12
      data_root: /path/to/Arkane_CCSDT_data
      # transport_sources: /path/to/transport_sources.json
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import image
from common import Report, Session, TCKDBError, collect_response_warnings, digest_files

SOURCE = "pdep_network"
READ_FILES = ("input.py", "output.py", "supporting_information.csv", "chem.inp")

#: The cited publication. The literature payload has no author field.
DEFAULT_LITERATURE = {
    "kind": "article",
    "title": "Pressure-dependent kinetic analysis of the N2H3 potential energy surface",
    "journal": "Physical Chemistry Chemical Physics",
    "year": 2025,
    "volume": "27",
    "pages": "2680-2691",
    "doi": "10.1039/d4cp03837a",
}


ARKANE = "/arkane"
DATA_ROOT = "/arkane_data"
TRANSPORT_SOURCES = "/transport_sources.json"


def validate(cfg: dict[str, Any]) -> list[str]:
    """Return the problems with this source's config."""
    if not cfg.get("arkane_dir"):
        return [f"{SOURCE}: 'arkane_dir' (the Arkane run directory) is required"]
    root = Path(str(cfg["arkane_dir"])).expanduser()
    problems = [f"{SOURCE}: {name} not found under arkane_dir" for name in READ_FILES[:2] if not (root / name).is_file()]
    if not cfg.get("data_root"):
        problems.append(f"{SOURCE}: 'data_root' (the directory holding the output logs) is required")
    elif not Path(str(cfg["data_root"])).expanduser().is_dir():
        problems.append(f"{SOURCE}: data_root is not a directory")
    if cfg.get("transport_sources") and not Path(str(cfg["transport_sources"])).expanduser().is_file():
        problems.append(f"{SOURCE}: transport_sources is not a file")
    return problems


def describe_inputs(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return the count and digest of the run files the ingester reads, of every file under the data root (the logs the
    ingester does not use are in it too), and of the transport declaration."""
    root = Path(cfg["arkane_dir"]).expanduser()
    described = digest_files(root, [root / name for name in READ_FILES if (root / name).is_file()])
    data_root = Path(cfg["data_root"]).expanduser()
    described["every_file_under_the_data_root"] = digest_files(data_root, [p for p in data_root.rglob("*") if p.is_file()])
    if cfg.get("transport_sources"):
        declaration = Path(cfg["transport_sources"]).expanduser()
        described["transport_sources"] = digest_files(declaration.parent, [declaration])
    return described


def payload_command(cfg: dict[str, Any]) -> tuple[list[str], dict[Path, str]]:
    """The ``pdep_payload`` command run in the image and the read-only mounts it needs."""
    argv = ["python", "-m", "snapshot.pdep_payload", ARKANE]
    mounts = {Path(cfg["arkane_dir"]).expanduser().resolve(): ARKANE}
    if cfg.get("data_root"):
        argv += ["--data-root", DATA_ROOT]
        mounts[Path(cfg["data_root"]).expanduser().resolve()] = DATA_ROOT
    if cfg.get("transport_sources"):
        argv += ["--transport-sources", TRANSPORT_SOURCES]
        mounts[Path(cfg["transport_sources"]).expanduser().resolve()] = TRANSPORT_SOURCES
    return argv, mounts


def deposit(session: Session, cfg: dict[str, Any], report: Report, work_dir: Path) -> None:
    src = report.source(SOURCE)
    argv, mounts = payload_command(cfg)
    built = json.loads(image.run(argv, image.context["env"], mounts=mounts, adapters=image.context["adapters"]).stdout)
    payload = built["payload"]
    payload["literature"] = dict(cfg.get("literature") or DEFAULT_LITERATURE)
    src["ingestion"] = built["ingestion"]
    src["output_logs"] = {
        "attachments": built["ingestion"].get("output_log_attachments"),
        "distinct_files": built["ingestion"].get("distinct_output_log_files"),
    }
    src["payload_counts"] = {
        key: len(payload.get(key) or []) for key in ("species", "transition_states", "micro_reactions", "states", "channels")
    }
    src["arkane_reference_rate"] = built["arkane_reference_rate"]
    src["payload_counts"]["channel_kinetics"] = len((payload.get("solve") or {}).get("channel_kinetics") or [])
    key = "paper-snapshot:pdep:" + str(payload.get("name") or "network")
    with session.client() as client:
        try:
            result = client.upload("network_pdep", payload, idempotency_key=key)
        except TCKDBError as exc:
            report.refuse(SOURCE, "network", exc)
            report.count(SOURCE, "uploads_refused")
            src["status"] = "refused"
            return
    collect_response_warnings(report, SOURCE, "network", result)
    report.count(SOURCE, "uploads_accepted")
    src["response"] = {k: v for k, v in (result or {}).items() if k != "warnings" and not isinstance(v, (list, dict))}
    src["status"] = "deposited"
