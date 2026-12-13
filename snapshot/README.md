# Snapshot build

One command rebuilds the demonstration snapshot on an empty local TCKDB instance. The snapshot is built
from four existing data sources, deposited through the same public routes a contributor would use. It is not a hosted
instance, and the script is the deliverable, not the database. TCKDB itself runs from the container image `pins.toml`
names, by digest; every TCKDB tool the build calls (`tckdb_archive.py`, `bootstrap_admin.py`, `pdep_ingestion`,
`verify_artifact_integrity.py`, `generate_expected_outputs.py`) runs in that image (see "How it runs").

## What it deposits

- **Source 1, E2 conformer study** (`source_e2.py`): 16 molecules, 61 starting structures, optimised with
  frequencies at B3LYP-D3(BJ)/def2-TZVP and wB97X-D/def2-TZVP (Gaussian 16 C.02) and at GFN2-xTB (xtb 6.7.1).
  - Route: the Python client builders. One `ComputedSpeciesUpload` per optimised minimum, then the job files
    attached in the builders' second phase: `job.log` (`output_log`) and `job.gjf` (`input`) for Gaussian; `xtb.out`
    (`output_log`) on both calculations and `g98.out` (`output_log`) on the frequency calculation for xtb.
  - Read from the files: the final geometry, last energy, zero-point correction, frequency list, convergence and the
    start coordinates (`job.gjf` or `start.xyz`). The server reads the Gaussian route line and SCF settings itself.
  - Each Gaussian calculation carries an `actual_protocol_declaration` read from its route line: `Int=` (integration
    grid), `SCF=` (SCF convergence threshold) and `EmpiricalDispersion=` (dispersion). Nothing else on the line, and
    nothing in an xtb task's input, maps to a declaration field; the xtb calculations carry none. `build_report.json`
    lists each declared field with the token and line it was read from.
  - The E2 tree is not in this repository. It must hold `raw_outputs/manifest_union.json`, `raw_outputs/tasks.txt` and
    `raw_outputs/tasks/<level>/<molecule>/<start>/` with `job.log` and `job.gjf` (Gaussian) or `xtb.out`, `g98.out`,
    `start.xyz`, `xtbopt.xyz` and `vibspectrum` (xtb).
- **Source 2, ARC runs** (`source_arc.py`): a fixed, ordered list of ARC run folders, each deposited through the ARC
  adapter (`tckdb_arc` in `tckdb-adapters`) with its `output/output.yml`.
  - Route: `arc_upload.py`, run per folder by `adapter_command` (a Python that imports `tckdb_arc` and ARC; without
    ARC the adapter leaves out the Hessian, IRC and GSM parts, so the runner refuses), posts each
    `computed_reaction` bundle.
  - The folder's `tckdb` block (`tckdb_upload.yml`, else `input.yml`) is reused. The API URL, the API key, the payload
    directory and the request timeout come from the build; every key setting of the block is dropped. A block naming a
    host outside `recorded_hosts` stops the build before anything is deposited.
  - The folders are read, never written. Payloads, sidecars and the adapter's output go to `<work-dir>/arc_payloads`
    and `<work-dir>/arc_logs`, in a payload directory emptied before each run, so upload state an earlier upload left
    in a folder is never read. A digest of each folder's file list is taken before its run and checked after it; a
    change stops the build. The build also stops if the API key appears in the adapter's output or a sidecar.
  - `build_report.json` records the adapter's and ARC's commits and the adapter's declared versions. The build refuses
    to start unless `adapter_path` and `arc_path` are git checkouts, so both commits are always recorded.
- **Source 3, N2H3 pressure-dependent network** (`source_pdep.py`): Keslin, Kaplan and Grinberg Dana, *Phys. Chem.
  Chem. Phys.* 2025, 27, 2680 (doi:10.1039/d4cp03837a), the Arkane run `Final_Final_CCSDT_F12_Aug_F12`.
  - Route: the PDep ingester (`tckdb/backend/scripts/pdep_ingestion`, `network_only=True`) builds one
    `NetworkPDepUploadRequest` from `input.py`, `output.py` and `supporting_information.csv`, posted to
    `/uploads/networks/pdep` with the paper as its `literature`.
  - Output logs: `data_root` names the directory the run's relative file names resolve under. The ingester runs with
    `include_artifacts=True`, so each electronic-structure output log it finds there is attached to its calculation
    (`build_report.json`, `pdep_network.output_logs` and `pdep_network.ingestion`: attachments, distinct files, data files
    read from the data root, the run's follow-ups, and `single_point_energy_agreement`: each stated single-point energy against
    the one TCKDB's parser reads from its log). A build without `data_root` stops.
  - Transport: `transport_sources` (`snapshot/n2h3_transport_sources.json`) declares where each species' collision
    parameters (sigma, epsilon) come from, by the comment beside its `collisionModel` in `input.py`. The numbers come from
    `input.py`; the file states only origin, note and literature. The server stores one transport record per declared
    species and links it to the network solve. A species with no declaration is listed in `pdep_network.ingestion`
    (`transport_undeclared`).
    - `OneDMinN2` (`cN2H2`, `tN2H2`, `H2NN`, `N2H3`, `NNH`): origin `computed`, with Jasper and Miller, *Combust. Flame*
      2014, 161, 101-110 (doi:10.1016/j.combustflame.2013.08.004), which describes the OneDMin method, here with an N2 bath.
    - `OneDMinN2, from N2H3` (`NH3N`): origin `estimated`, same literature. `NH3N` uses the values of `N2H3` unchanged;
      they were not computed for it, and its note says so.
    - `NOx2018` (`H2`, `H`, `NH2`, `NH`): origin `estimated`, with Glarborg, Miller, Ruscic and Klippenstein, *Prog.
      Energy Combust. Sci.* 2018, 67, 31-68 (doi:10.1016/j.pecs.2018.01.002).
    - `N2`, the bath gas: origin `computed`, no literature, and the note `private communication (J. Jasper, Argonne)`.
      The ingester adds the run's own comment on the species, so the stored note ends with `Comment in the Arkane input:
      Jasper, ANL`. The record has no calculation and no publication behind it, so TCKDB does not approve it.
    - Not declared: `N` and `NH3`, which are not deposited as species, so their parameters are not declared either.
  - Energy transfer: the same file declares where the network's one energy-transfer model comes from, under the key
    `energy_transfer`: origin `estimated`, no literature, and the note `by analogy to N3H5, private communication
    (J. Jasper, Argonne)`. The numbers come from `input.py`. The network solve stores that origin and note on its
    energy-transfer entry (`pdep_network.ingestion.energy_transfer_origin_declared`). The model is still stated once for
    the whole network, which the upload warns about (`network_wide_energy_transfer_scope`).
  - Deposited: 11 species, 5 transition states with geometry (TS7 has none in the run and enters only its
    micro-reaction), 6 micro-reactions, 7 states, 21 channels with their Chebyshev fits.
  - Not deposited: `N` and `NH3`, which `input.py` declares but no isomer, reactant channel, reaction or bath gas names;
    N2H3's rotor treatment (`rrho_1d` in `output.py`), because the run's files do not state the rotor's torsion atoms
    and no scan log is in the directory. The ingester's gap report is in `build_report.json`
    (`pdep_network.ingestion`).
  - The server fetches the DOI's metadata and stores the fetched title (`literature_title_mismatch`: the registry's
    title carries subscript markup).
- **Source 4, formic acid pyrolysis and oxidation model** (`source_chemkin.py`): Wu and Grinberg Dana,
  *ACS Omega* 2026, 11, 6371 (CC BY 4.0), 123 species and 3002 reactions, deposited unmodified.
  - Route: the CHEMKIN adapter (`tckdb_chemkin` in `tckdb-adapters`, from `adapter_path`), which posts to `/uploads/thermo` and
    `/uploads/kinetics`.
  - Where to get it: the files are in the submodule, `tckdb/backend/tests/integration/fixtures/rmg_formic_acid_wu2026/`.
  - The adapter's own import warnings (wrong `DUPLICATE` flags) are kept in the report; the importer never
    repairs them.

## How it runs

| Where | What |
|---|---|
| The pinned image (`image.py`), host network, as the invoking user | the API (`instance.py up`, container `tckdb-snapshot-<name>`); the migrations; creating and dropping the database and bucket (`instance_admin.py`); the curator account (`bootstrap_admin.py`); the PDep ingester (`pdep_payload.py`); the custody check (`verify_artifact_integrity.py`); the archive (`tckdb_archive.py`); the expected-output generators (`generate_expected_outputs.py` with `tckdb_paper_generators`); the CHEMKIN export check (`chemkin_export --check`); the versions recorded for TCKDB |
| The host (the environment of the top-level `README.md`) | `build.py` and the deposit clients, which talk to the API over HTTP only: the client builders (Source 1), the CHEMKIN adapter (Source 4), the posts of Sources 2 and 3, the curator's HTTP calls and the CHEMKIN export request |
| The ARC Python (`adapter_command`) | the ARC adapter (Source 2), over HTTP |

Every container is started from the pinned image: `laxzal/tckdb-api@<image_digest>` when that digest is present
locally, else `laxzal/tckdb-api:<version>` when it is present and its digest is the manifest or config digest
`pins.toml` lists for this host's platform (what `docker load` of the saved file gives); only when neither is present is
the digest pulled. `python3 snapshot/image.py` prints the reference. This repository is mounted read-only at `/paper` and
put on the image's `PYTHONPATH` (for `tckdb_paper_generators` and the two scripts above), with the CHEMKIN and QCSchema
adapters of the tckdb-adapters checkout (mounted read-only at `/adapters`). Nothing of the `tckdb/` submodule is put on
the image's path: the backend, `tckdb-schemas` and Cantera are the image's own. The only writable mount is the
directory a step writes (the archive, `expected_outputs/`).

Before it deposits anything the build checks that the API container (`instance.container` in the sources file, else
the name `instance.py` gives it) runs a pinned image (`docker inspect`), that it is the server at `instance.api_url`
(a loopback address, the container's `--port`, and the database revision `/api/v1/status` reports equal to the image's
migration head), and it checks the image again when it writes `build_record.json`, which records what ran
(`tckdb_image.api_container_image`: id, digests, platform and which pinned identity it is) and the versions inside the
image (`tckdb_image.inside`). It then saves the image for the host's platform, tagged `laxzal/tckdb-api:<version>`,
gzipped, as `tckdb-api-<version>.tar.gz` in the output; `build_record.json` (`exports.image`) has its size, SHA-256,
platform, manifest and config digests, read back from the file and checked against `pins.toml`.

## Run it

Needs Docker, a Python environment set up as in the top-level `README.md` (for the host side), a PostgreSQL server
with the RDKit cartridge and an S3-compatible object store on the host's network; the `tckdb/` submodule's compose file
starts both.

```bash
git submodule update --init
(cd tckdb && DB_PASSWORD=tckdb S3_SECRET_KEY=tckdb_secret docker compose up -d db seaweedfs)
python snapshot/instance.py up --name a --port 8101
cp snapshot/sources.example.yml my_sources.yml   # set the E2 root and adapter_path; instance, database and s3 at
                                                 # 127.0.0.1:8101, tckdb_test_snapshot_a, tckdb-test-snapshot-a
python snapshot/build.py --sources my_sources.yml --out-dir snapshot_out
python snapshot/instance.py down --name a --drop
```

The build refuses a non-empty instance, and checks the whole sources file (every enabled source, stubs included)
before it deposits anything. `instance.py` starts the API with `RATE_LIMIT_ENABLED=false`: one client making a few
thousand calls would otherwise spend the per-minute budget. The build also refuses unless the `tckdb/` submodule and
the tckdb-adapters checkout are at the commits `pins.toml` names.

`build.py` puts the submodule's `tckdb-client` and `tckdb-schemas` and this repository's root first on its import path,
and stops if `tckdb_client` or `tckdb_schemas` is imported from outside `tckdb/`, or if the installed `tckdb-client` or
`tckdb-schemas` is not the submodule's version (the client sends its installed version with every request).
`build_record.json` records both.

### The tckdb-adapters checkout

The CHEMKIN and QCSchema adapters are not part of TCKDB. They come from a git checkout of
[tckdb-adapters](https://github.com/TCKDB/tckdb-adapters) at the commit in `pins.toml` (`[tckdb_adapters]`), named
by the top-level `adapter_path` of the sources file, the same way Source 2 names the checkout of its ARC adapter:

```bash
git clone https://github.com/TCKDB/tckdb-adapters.git /path/to/tckdb-adapters
git -C /path/to/tckdb-adapters checkout <commit from pins.toml>
```

```yaml
adapter_path: /path/to/tckdb-adapters
sources:
  arc_runs:
    adapter_path: /path/to/tckdb-adapters   # optional; when given, the same checkout
```

The build refuses a sources file whose `adapter_path` is missing, is not the top level of a git checkout holding
`adapters/tckdb_chemkin` and `adapters/tckdb_qcschema`, or differs from `arc_runs.adapter_path`. It puts the two
adapters' directories first on its import path, mounts the checkout read-only in the image containers that need them
(the generators, the PDep ingester), and stops if either is imported on the host from anywhere else. `build_record.json`
records the checkout's commit (`source_commit.tckdb_adapters_commit`) and the versions its pyproject files declare
(`packages.declared_by_the_adapters_checkout`); the path itself is never written. `readback.py` reads `adapter_path`
from the same sources file. The unit tests take the checkout from `TCKDB_ADAPTERS_ROOT` instead (top-level
`README.md`).

## What comes out

In `--out-dir`:

- `tckdb.archive`: the whole instance, from `tckdb/backend/scripts/tckdb_archive.py`. Job files travel as blobs.
- `expected_outputs/<name>.json` and `.md`: the paper's numbers, from `tckdb/backend/scripts/ops/generate_expected_outputs.py`
  run as `--generators tckdb_paper_generators.registry:GENERATORS` (the generators registered in
  `tckdb_paper_generators/registry.py`).
- `build_report.json`: per source what was deposited, and every refusal and warning grouped by code.
- `build_record.json`: source commit (this repository's and the submodule's), package versions, the approval statement, archive digest, and per source
  its options and a count and digest of the files it read. No path on the builder's machine is written to it.

Generators run for the snapshot (`EXPECTED_OUTPUTS` in `build.py`, 21): `corpus_counts`, `conformer_basins`,
`calculation_evidence`, `deposit_warnings`, `hessian_reanalysis`, `thermo_selection_outcomes`,
`structure_selection_outcomes`, `mechanism_roundtrip_counts`, `mechanism_fixture_provenance`,
`selected_thermo_by_species`, `candidate_lineage`, `transition_state_evidence`, `use_case_ch4_oh`,
`approved_record_edits`, `use_case_chemkin_export`, `ch3_enthalpy_of_formation`, `network_n2h3`,
`chemkin_reconciliation`, `species_thermo_sources`, `caught_error` and `dataset_release`. The registry's
`qcschema_interchange` is not run: it needs `qcelemental`, which the TCKDB image does not ship.

- `use_case_ch4_oh`: the computed rate coefficient of C + [OH] => O + [CH3], k(300 K) from its stored fit, the
  transition state's imaginary frequency and IRC evidence, the levels of the cited energies, and the deposit's warnings.
- `use_case_chemkin_export`: the CHEMKIN export of the use case, made in-process by the export route's own function
  from the database alone (no API, no saved files). The request is found from the published release
  `demo-release-1` and the rate record's submission: the rate record is the one the release selects; the [CH3] thermo
  record must be both selected by the release and deposited by that submission (a [CH3] record in only one of them is
  not named); the thermo records of the other species are the ones that submission deposited. The output has the
  records named, a digest of each file (refs masked, `generated_at` removed), what the manifest says could not be
  written, the result of loading the files with Cantera 3.2.0's strict `ck2yaml` (`permissive=False`), k(300 K) of the
  forward reaction as Cantera evaluates it next to the stored fit's k(300 K) with their ratio, and H298 of [CH3] from
  the exported polynomial next to the record's and Cantera's.
  - The 300 K ratio is reported as it is, next to what the digits written in `chem.inp` can explain of it.
  - Each written parameter is also compared with the stored fit (n; A after the reference temperature; Ea in cal/mol),
    and each number in a NASA card with the stored record's, within half a unit in its last written place; Cantera's
    k is compared with the hand evaluation of the written A, n and Ea. H298 of [CH3] from the polynomial is reported
    next to the record's scalar H298 (not gated) and next to Cantera's (gated).
  - The build refuses the snapshot unless Cantera loaded the files, the stored fit is in cm3 mol-1 s-1, all of those
    agree, the 300 K ratio is within its bound, the files are written to at least the precision the exporter writes (nine significant
    digits of A, n and Ea and of the NASA coefficients' mantissas; more digits pass), and the manifest has no gaps.
    Without Cantera the output says `cantera_not_installed`, and the build refuses that.
- `ch3_enthalpy_of_formation`: every [CH3] thermo record (H298, level, the deposit it came from) and the H298
  selection answer with a level-of-theory filter.
- `network_n2h3`: wells, channels and k(T, P) forms of the stored network, its stored output logs, the program and
  version each of its calculations cites, and k(1000 K, 1 bar) of NH3N -> N2H3 from the stored Chebyshev fit.
- `chemkin_reconciliation`: the formic acid model file's reactions against the rate records and reactions stored,
  with every line not stored as its own reaction and why.
- `species_thermo_sources`: species with thermo from more than one source, with H298, S298 and Cp(300 K) per record.
- `caught_error`: the rejected records, the structure-evidence finding, the deposit's warnings and the kinetics
  selection answer.
- `dataset_release`: each release's handle, selections, shipped candidates, manifest artifacts and version pins.

Every generator orders its rows by content, never by public ref, and emits no timestamp, so two builds compare equal
once refs are masked.

## The literature rows depend on the network

The CHEMKIN deposit and the two transport sources of the N2H3 network cite their papers by DOI, and the server fetches
each DOI's metadata from Crossref when it stores the literature row. The rows, and so the archive, therefore depend on whether that lookup was reachable and what the
registry returned at the time. `build_record.json` records what was stored: the title, whether the title came from
the registry or from the sources file (`title_source`), and the number of authors. The literature payload has no
author field, and in the build checked the stored row had no authors (`authors_stored` in the record). Rebuilding offline, or after the registry changes the
record, can change those rows and nothing else. A transport declaration gives the full fragment, so a failed lookup
stores the title given in the file (`title_source`).

## Curation is a demonstration

After the deposits, the build creates a curator account with the operator CLI
(`tckdb/backend/scripts/bootstrap_admin.py --role curator`; no public route grants that role). Everything below goes through
the public curator routes as that account, never as the depositor, and every summary, note and rationale it writes says
the build script wrote it for a demonstration and that it is not an independent review. The plan is the `curation`
block of the sources file.

- **Approval.** Every pending submission is approved with `POST /submissions/{id}/approve`, paged to the end, except the
  caught-error run's submission. An approval needs the submission's records checked and its sources approved first:
  - a `submission_review_incomplete` answer is followed by a check of every record in the approval's sample (records of
    the artifact kind are not checked), then the approval is asked again;
  - the submission's approval skips a record the server will not approve (`evidence_basis_not_approvable`: the CHEMKIN
    deposit's estimated rates and thermo have no calculation behind them), counts it in `build_record.json`
    (`approval.skipped_records`) and leaves it `not_reviewed`;
  - a submission with no record that can be approved stays pending and is listed in `approval.nothing_approvable`;
  - the approval sample is drawn with a seed made from the submission's random ref, so two builds check different
    records; `compare.py` compares them by count, reason and checker, and reports how many records the two share;
  - the build stops if an approval fails for any other reason, or if anything else is still pending.
- **The reference tier.** A record with no calculation behind it is reference tier. Reads, selections and exports leave
  it out unless asked (`include_reference`); the read-back asks for it where the corpus holds such records (the CHEMKIN
  deposit) and states in its output how many it found there. `thermo_selection_outcomes` counts the reference-tier thermo
  records its selections leave out.
- **Masked logs.** The server stores a Gaussian output log with its timing values replaced, so the stored file's digest
  is not the local file's. The read-back compares the artifact's `original_sha256` (set when `masking_rule` is) with the
  local file and downloads the object by its stored digest.
- **The caught error** (`curation.caught_error`): one ARC run whose transition state is wrong.
  - A structure-evidence finding on the transition state's optimised geometry (`POST /curation/structure-evidence-findings`),
    citing its frequency calculation.
  - Its transition state, transition-state entry, kinetics and transition-state calculations are rejected, and its other
    records approved, record by record (`PATCH /record-reviews/{record_type}/{record_id}`). The grain is the record: the
    run's species records are sound, and approving its submission would approve every record it holds, so the
    submission itself stays unapproved.
- **One dataset release** (`curation.release`), following `tckdb/backend/docs/deployment/cutting_a_dataset_release.md`:
  - a curation policy, a draft release, and one selection per listed record (`kinetics`, `transition_state_entry`, or
    `thermo` with a SMILES), each named by its ARC run;
  - the custody check (`tckdb/backend/scripts/ops/verify_artifact_integrity.py --release`);
  - publication. No DOI is minted.
  - Licence: the release is opened under `curation.release.data_license` (`CC-BY-NC-4.0`), and the build stops if the
    server opens it under another. The ARC deposits keep the licence their depositor attested (`CC-BY-4.0`), which
    covers publication under `CC-BY-NC-4.0`.
  - Rights: the ARC deposits carry the depositor's `rights` fragment (`sources.arc_runs.rights`, tckdb-arc 0.15.6 or
    later). A deposit the release ships that has no rights basis is attested by the curator with `source_terms` when it
    came from a source named in `curation.release.source_terms`; any other stops the build.
- `build_record.json` (`approval`) holds the calls' answers: the finding, every record review, the selections, the
  attestations and the manifest's verification.

## The CHEMKIN export

When the sources file has a `chemkin_export` block (`use_case_export.py`; example in `sources.example.yml`), the build
calls `POST /scientific/export/chemkin` as the curator after the release. The request seeds the reaction of the named
ARC run and names that run's rate record and one thermo record per listed species (found through the API from the run's
deposit; the exporter never picks, and a refusal stops the build with the server's answer). The returned `chem.inp`,
`therm.dat` and `manifest.json` (`tran.dat` when written) are saved in `<out-dir>/chemkin_export/` with
`export_request.json`.

The build then checks that the saved files equal the in-process export byte for byte, refs included (`manifest.json`
without its `generated_at`), and that the generator's output shows the files loaded in Cantera and the rate and H298 agreeing with
the records (above). Run the same comparison on any database holding the snapshot (a restored archive, say), in the image as the top-level
`README.md` ("Reproduce", step 4) shows:

```bash
python -m tckdb_paper_generators.chemkin_export --check /deposited/chemkin_export --tckdb-root /app
```

## Check it

```bash
# Two builds from empty instances: same content?
python snapshot/compare.py build_one_out build_two_out

# Restore the archive into a third empty instance and read samples back, including a job file by digest
python snapshot/instance.py up --name c --port 8103
python snapshot/instance.py restore --name c --archive snapshot_out/tckdb.archive
python snapshot/readback.py --api-url http://127.0.0.1:8103 --sources my_sources.yml
```

`readback.py` runs on the host in the environment of the top-level `README.md`, talking to the instance over HTTP; the
N2H3 request and the expected Chebyshev evaluations are built in the pinned image (`pdep_payload.py`), so it imports
nothing of TCKDB's backend.

`compare.py` does not expect identical bytes: public refs are random and timestamps differ. It masks public refs in
the expected outputs and, for the archive, timestamps, refs and the bucket name in artifact URIs. It re-sorts
nothing, so a difference in row order is a difference. The files in `chemkin_export/` are compared the same way (refs,
and the manifest's `generated_at`, masked).

## What is not deposited

- `wb97xd/1_propyl/k00`: one imaginary mode, excluded as a non-minimum.
- `ethylene_glycol/c02` (B3LYP) and `hydroxyacetone/c00` (GFN2): the continuation from `repair1` is deposited
  (restart geometry); the first attempt's output is not.
- Gaussian punch files (`fort.7`): no artifact kind admits the name.
- xtb's `hessian`, `vibspectrum`, `charges`, `wbo`, `xtbrestart`, `start.xyz`, `xtbopt.xyz`, `xtbhess.xyz`, `task.env`
  and `xtbopt.log`: no artifact kind admits the name, or (`xtbopt.log`) the file carries no program signature.
  `status.txt` is the worker's record, not a job file.

Every task of the campaign is checked for its output first (`build_report.json`, `e2_conformers.provenance`). A log
that cannot be read is recorded as a refusal and the build goes on.
