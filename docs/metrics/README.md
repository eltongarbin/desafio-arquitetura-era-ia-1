# Helpdesk architecture metrics

The metrics script analyzes the tracked `app/helpdesk/` tree at a Git revision. It ignores `__init__.py` package glue and external/standard-library imports. For each remaining module it reports afferent coupling (`Ca`), efferent coupling (`Ce`), instability (`I = Ce / (Ce + Ca)`, or 0 when both are zero), abstraction (`A`, the fraction of classes inheriting from a recognized `Protocol` or `ABC`), and distance from the Main Sequence (`D = |A + I - 1|`). Values are rounded to two decimal places; the CSV header is `component,ca,ce,i,a,d`.

## Reproduce artifacts

From the repository root, after the `v2-decoupled` tag exists and has been validated, run:

```sh
./scripts/generate_architecture_metrics.sh \
  v1-coupled v1-coupled \
  v2-decoupled v2-decoupled \
  main main
```

The script extracts only `app/helpdesk/` from each revision with `git archive`, runs the same `scripts/architecture_metrics.py`, and writes CSV, SVG, interactive HTML, and a `.revision` file containing the resolved commit SHA for each commit-backed ref under `metrics/results/`. It never reads the working tree's environment files. To write elsewhere, set `METRICS_OUTPUT_DIR`; to select another Python executable, set `PYTHON`.

The script fails on any missing ref rather than substituting another revision. For each commit-backed ref, the generated `.revision` file must resolve to that exact named source ref. These artifacts are structural measurements; they do not establish runtime latency, model quality, or resilience.

## Current artifacts

The canonical versioned evidence is in [`../../metrics/results/`](../../metrics/results/). `docs/metrics/` keeps companion copies for the historical `v1-coupled` and `main` refs; these are mirrors, not a second source of truth. As of 2026-12-22, both directories map `v1-coupled` to commit `40d29e04b1cb4dcb6d7022f18b4db1b12c349349` and `main` to commit `a1aedd76fc046077edc71c11222f3f999d3e1433`; their CSVs match, and the SVG/HTML files were regenerated with the current renderer.

`metrics/results/v2-decoupled.*` remains a provisional measurement of the staged `app/helpdesk/` snapshot. Its `.revision` is marked `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f`, the tree SHA of the exact staged `app/helpdesk/` subtree used for the calculation. This identifies that package subtree—not the entire staged index, a commit, or a tag. It must not be presented as a tagged/release result. Generate commit-backed artifacts for all three refs only after `v2-decoupled` exists and is validated.
