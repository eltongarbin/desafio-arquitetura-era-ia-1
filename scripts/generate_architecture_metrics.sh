#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
python_bin="${PYTHON:-python3}"
output_dir="${METRICS_OUTPUT_DIR:-$repo_root/metrics/results}"

if [[ "$output_dir" != /* ]]; then
  output_dir="$repo_root/$output_dir"
fi

if (( $# == 0 || $# % 2 != 0 )); then
  printf 'Usage: %s <git-ref> <artifact-name> [<git-ref> <artifact-name> ...]\n' "$0" >&2
  printf 'Example: %s v1-coupled v1-coupled main main\n' "$0" >&2
  exit 2
fi

mkdir -p "$output_dir"
temp_dir=""
cleanup() {
  if [[ -n "$temp_dir" && -d "$temp_dir" ]]; then
    rm -rf "$temp_dir"
  fi
}
trap cleanup EXIT

while (( $# > 0 )); do
  ref="$1"
  artifact_name="$2"
  shift 2

  if [[ ! "$artifact_name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    printf 'Invalid artifact name: %s\n' "$artifact_name" >&2
    exit 2
  fi

  temp_dir="$(mktemp -d "${TMPDIR:-/tmp}/architecture-metrics.XXXXXX")"
  if [[ "$ref" == tree:* ]]; then
    source_tree="${ref#tree:}"
    if ! tree_sha="$(git -C "$repo_root" rev-parse --verify --end-of-options "${source_tree}^{tree}")" \
      || [[ "$tree_sha" != "$source_tree" ]]; then
      printf 'Tree source must be a full Git tree SHA: %s\n' "$source_tree" >&2
      exit 1
    fi
    git -C "$repo_root" archive --format=tar "$tree_sha" | tar -xf - -C "$temp_dir"
    source_dir="$temp_dir"
    provenance="tree:$tree_sha"
  else
    if ! revision="$(git -C "$repo_root" rev-parse --verify --end-of-options "${ref}^{commit}")"; then
      printf 'Git ref does not resolve to a commit: %s\n' "$ref" >&2
      exit 1
    fi
    git -C "$repo_root" archive --format=tar "$revision" app/helpdesk | tar -xf - -C "$temp_dir"
    source_dir="$temp_dir/app/helpdesk"
    provenance="$revision"
  fi

  "$python_bin" "$repo_root/metrics/architecture_metrics.py" "$source_dir" \
    --csv "$output_dir/$artifact_name.csv" \
    --svg "$output_dir/$artifact_name.svg" \
    --html "$output_dir/$artifact_name.html" \
    --title "Helpdesk architecture metrics - $artifact_name"
  printf '%s\n' "$provenance" > "$output_dir/$artifact_name.revision"
  printf 'Generated %s artifacts from %s (%s)\n' "$artifact_name" "$ref" "$provenance"

  cleanup
  temp_dir=""
done
