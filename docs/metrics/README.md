# Helpdesk architecture metrics

The canonical CLI is `metrics/architecture_metrics.py`; it accepts a `source_dir`, and `scripts/architecture_metrics.py` remains a compatibility shim. The generator analyzes either `app/helpdesk/` from a commit-backed Git ref or an exact Git tree object. It ignores `__init__.py` package glue and external/standard-library imports. For each remaining module it reports afferent coupling (`Ca`), efferent coupling (`Ce`), instability (`I = Ce / (Ce + Ca)`, or 0 when both are zero), abstraction (`A`, the fraction of classes inheriting from a recognized `Protocol` or `ABC`), and distance from the Main Sequence (`D = |A + I - 1|`). Values are rounded to two decimal places; the CSV header is `component,ca,ce,i,a,d`.

## Reproduce artifacts

From the repository root, reproduce the versioned tag artifacts from commits and the recorded current `main` artifact from its exact `app/helpdesk/` tree:

```sh
./scripts/generate_architecture_metrics.sh \
  v1-coupled v1-coupled \
  v2-decoupled v2-decoupled \
  tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9 main
```

The script extracts each source with `git archive`, runs the canonical `metrics/architecture_metrics.py`, and writes CSV, SVG, interactive HTML, and a `.revision` file under `metrics/results/`. Commit-backed refs record a commit SHA; tree-backed input records `tree:<tree-sha>`. The current `main` artifact was measured from the `app/helpdesk/` working-tree snapshot identified by `tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9`; it is not a commit-backed result or merely the staged index. The earlier `tree:a11770e8035aa0f793f656d10fa3e2a481196976` result is retained as `main-a11770.*` historical evidence. To generate a separate commit-backed measurement of the branch tip, use `METRICS_OUTPUT_DIR=/tmp/main-commit ./scripts/generate_architecture_metrics.sh main main`. The script never reads the working tree's environment files. To write elsewhere, set `METRICS_OUTPUT_DIR`; to select another Python executable, set `PYTHON`.

The script fails on any missing ref rather than substituting another revision. For each commit-backed ref, the generated `.revision` file contains that commit SHA. For an exact subtree source, pass `tree:<full-tree-sha>`; the generator archives that tree directly and writes `tree:<full-tree-sha>` to `.revision`. To measure the current `app/helpdesk/` worktree (including staged, unstaged, and non-ignored untracked files) without changing the real index or replacing versioned artifacts:

```sh
tmp_index=$(mktemp)
trap 'rm -f "$tmp_index"' EXIT
GIT_INDEX_FILE="$tmp_index" git read-tree HEAD
GIT_INDEX_FILE="$tmp_index" git add -A -- app/helpdesk
index_tree=$(GIT_INDEX_FILE="$tmp_index" git write-tree)
helpdesk_tree=$(git rev-parse "${index_tree}:app/helpdesk")
METRICS_OUTPUT_DIR=/tmp/main-worktree ./scripts/generate_architecture_metrics.sh \
  "tree:$helpdesk_tree" main-worktree
```

The `.revision` marker identifies the exact `app/helpdesk/` subtree tree SHA, not a commit or the complete temporary index tree. Keep the corresponding Git tree object available to reproduce that exact source snapshot. These artifacts are structural measurements; they do not establish runtime latency, model quality, or resilience.

## Current artifacts

The canonical versioned evidence is in [`../../metrics/results/`](../../metrics/results/). `docs/metrics/` keeps companion copies; these are mirrors, not a second source of truth. Both directories map `v1-coupled` to commit `40d29e04b1cb4dcb6d7022f18b4db1b12c349349` and the current measured `main` snapshot to `tree:c9d1458b64cff7e5d453ef32eca55b184c1cf1c9`; their CSV/SVG/HTML outputs match. The prior `main` snapshot at `tree:a11770e8035aa0f793f656d10fa3e2a481196976` is preserved as `main-a11770.*` historical evidence. The historical commit-backed `main` baseline is `a1aedd76fc046077edc71c11222f3f999d3e1433` and can be regenerated separately as described above.

No checkout atual, `metrics/results/v2-decoupled.*` contém a medição commit-backed da revisão `v2-decoupled`; `metrics/results/v2-decoupled.revision` identifica o commit `e463d22f70efc50f23b0fedd57fab306eb3a3ebb`. A cópia histórica desses artefatos dentro da tag ainda preserva `tree:57f3dce819fdb1370e854dd66b05e03314f4a52f`, o SHA da subárvore `app/helpdesk/` usada no cálculo original — não do índice completo, de um commit ou da tag. Não confundir esse marcador histórico com a proveniência commit-backed do checkout atual.
