from __future__ import annotations

import ast
import csv
import io
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
V1_REF = "v1-coupled"
V1_ARTIFACT = REPOSITORY_ROOT / "metrics" / "results" / "v1-coupled"


def _git(*arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(REPOSITORY_ROOT), *arguments],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _versioned_sources(revision: str) -> dict[str, str]:
    paths = _git("ls-tree", "-r", "--name-only", revision, "--", "app/helpdesk").splitlines()
    return {
        path.removeprefix("app/helpdesk/"): _git("show", f"{revision}:{path}")
        for path in paths
        if path.endswith(".py")
    }


def _independent_metrics(source_files: dict[str, str]) -> list[list[str]]:
    """Small independent AST oracle for the versioned CSV contract.

    This deliberately uses only the standard library and raw source from Git;
    it does not import or call the production metrics implementation.
    """
    modules: dict[str, ast.Module] = {}
    module_packages: dict[str, str] = {}
    package_names = {""}
    import_prefixes = {"helpdesk", "app.helpdesk"}

    for relative_path, source in source_files.items():
        parts = Path(relative_path).parts
        parent_parts = parts[:-1]
        for depth in range(len(parent_parts) + 1):
            package = ".".join(parent_parts[:depth])
            package_names.add(package)
            if package:
                import_prefixes.update(
                    {package, f"helpdesk.{package}", f"app.helpdesk.{package}"}
                )

        if parts[-1] == "__init__.py":
            continue
        module_name = ".".join((*parent_parts, Path(parts[-1]).stem))
        modules[module_name] = ast.parse(source, filename=relative_path)
        module_packages[module_name] = module_name.rpartition(".")[0]

    def resolve(name: str) -> str | None:
        if name in modules:
            return name
        for prefix in sorted(import_prefixes, key=len, reverse=True):
            marker = prefix + "."
            if name.startswith(marker):
                target = name[len(marker) :]
                if target in modules:
                    return target
        return None

    def relative_base(module_name: str, level: int, imported_module: str | None) -> str | None:
        if level == 0:
            return imported_module or ""
        parts = module_packages[module_name].split(".") if module_packages[module_name] else []
        ascend = level - 1
        if ascend > len(parts):
            return None
        if ascend:
            parts = parts[:-ascend]
        if imported_module:
            parts.extend(imported_module.split("."))
        return ".".join(parts)

    dependencies: dict[str, set[str]] = {name: set() for name in modules}
    for module_name, tree in modules.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = resolve(alias.name)
                    if target is not None and target != module_name:
                        dependencies[module_name].add(target)
                continue
            if not isinstance(node, ast.ImportFrom) or node.module == "__future__":
                continue

            base = relative_base(module_name, node.level, node.module)
            if base is None:
                continue
            direct_target = resolve(base)
            if direct_target is not None:
                if direct_target != module_name:
                    dependencies[module_name].add(direct_target)
                continue
            is_package = not base or base in package_names or base in import_prefixes
            if not is_package:
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                target = resolve(".".join(part for part in (base, alias.name) if part))
                if target is not None and target != module_name:
                    dependencies[module_name].add(target)

    reverse_dependencies: dict[str, set[str]] = defaultdict(set)
    for source, targets in dependencies.items():
        for target in targets:
            reverse_dependencies[target].add(source)

    def abstractness(tree: ast.Module) -> float:
        classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
        if not classes:
            return 0.0
        imported_abstract_names: set[str] = set()
        imported_modules: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.module in {"typing", "abc"}:
                    expected = "Protocol" if node.module == "typing" else "ABC"
                    imported_abstract_names.update(
                        alias.asname or alias.name
                        for alias in node.names
                        if alias.name == expected
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in {"typing", "abc"}:
                        imported_modules[alias.asname or alias.name] = alias.name

        def is_abstract_base(base: ast.expr) -> bool:
            while isinstance(base, ast.Subscript):
                base = base.value
            if isinstance(base, ast.Name):
                return base.id in imported_abstract_names
            if isinstance(base, ast.Attribute):
                chain: list[str] = []
                current: ast.expr = base
                while isinstance(current, ast.Attribute):
                    chain.append(current.attr)
                    current = current.value
                if not isinstance(current, ast.Name):
                    return False
                chain.append(current.id)
                chain.reverse()
                root = imported_modules.get(chain[0], chain[0])
                return (root == "typing" and chain[-1] == "Protocol") or (
                    root == "abc" and chain[-1] == "ABC"
                )
            return False

        count = sum(
            any(is_abstract_base(base) for base in class_def.bases)
            for class_def in classes
        )
        return count / len(classes)

    rows = [["component", "ca", "ce", "i", "a", "d"]]
    for name in sorted(modules):
        ca = len(reverse_dependencies[name])
        ce = len(dependencies[name])
        instability = ce / (ce + ca) if ce + ca else 0.0
        abstraction = abstractness(modules[name])
        distance = abs(abstraction + instability - 1.0)
        rows.append(
            [
                name,
                str(ca),
                str(ce),
                f"{round(instability, 2):.2f}",
                f"{round(abstraction, 2):.2f}",
                f"{round(distance, 2):.2f}",
            ]
        )
    return rows


def test_v1_generation_reproduces_versioned_csv_and_commit_provenance(tmp_path: Path) -> None:
    revision = _git("rev-parse", "--verify", "--end-of-options", f"{V1_REF}^{{commit}}")
    environment = os.environ.copy()
    environment["METRICS_OUTPUT_DIR"] = str(tmp_path)
    environment["PYTHON"] = sys.executable

    subprocess.run(
        [
            "bash",
            str(REPOSITORY_ROOT / "scripts" / "generate_architecture_metrics.sh"),
            V1_REF,
            "v1-coupled",
        ],
        cwd=REPOSITORY_ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    assert (tmp_path / "v1-coupled.csv").read_bytes() == V1_ARTIFACT.with_suffix(".csv").read_bytes()
    assert (tmp_path / "v1-coupled.revision").read_text(encoding="utf-8") == f"{revision}\n"
    assert V1_ARTIFACT.with_suffix(".revision").read_text(encoding="utf-8") == f"{revision}\n"


def test_tree_generation_reproduces_versioned_artifacts_with_tree_provenance(tmp_path: Path) -> None:
    tree_sha = _git("rev-parse", f"{V1_REF}:app/helpdesk")
    environment = os.environ.copy()
    environment["METRICS_OUTPUT_DIR"] = str(tmp_path)
    environment["PYTHON"] = sys.executable

    subprocess.run(
        [
            "bash",
            str(REPOSITORY_ROOT / "scripts" / "generate_architecture_metrics.sh"),
            f"tree:{tree_sha}",
            "v1-coupled",
        ],
        cwd=REPOSITORY_ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )

    for extension in (".csv", ".svg", ".html"):
        assert (tmp_path / f"v1-coupled{extension}").read_bytes() == V1_ARTIFACT.with_suffix(extension).read_bytes()
    assert (tmp_path / "v1-coupled.revision").read_text(encoding="utf-8") == f"tree:{tree_sha}\n"


def test_independent_ast_oracle_matches_the_immutable_v1_csv() -> None:
    revision = _git("rev-parse", "--verify", "--end-of-options", f"{V1_REF}^{{commit}}")
    versioned_csv = V1_ARTIFACT.with_suffix(".csv").read_text(encoding="utf-8")
    actual_rows = list(csv.reader(io.StringIO(versioned_csv)))

    assert actual_rows == _independent_metrics(_versioned_sources(revision))


def test_legacy_metrics_script_remains_a_functional_cli_shim(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "sample.py").write_text("class Concrete: ...\n", encoding="utf-8")

    completed = subprocess.run(
        [sys.executable, str(REPOSITORY_ROOT / "scripts" / "architecture_metrics.py"), str(source_dir)],
        cwd=REPOSITORY_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    assert completed.stdout == "component,ca,ce,i,a,d\nsample,0,0,0.00,0.00,1.00\n"
