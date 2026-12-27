from __future__ import annotations

import ast
import subprocess
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
APP_ROOT = REPOSITORY_ROOT / "app"
ADAPTER_PATH = Path("helpdesk/gateway_adapter.py")
COMPOSITION_ROOTS = {Path("helpdesk/application.py")}
FEATURE_MODULES = {
    Path("helpdesk/classification.py"),
    Path("helpdesk/extraction.py"),
    Path("helpdesk/report.py"),
    Path("helpdesk/suggestion.py"),
}
PROVIDER_SDKS = {"anthropic", "openai"}


def _module_name(relative_path: Path) -> tuple[str, str]:
    parts = list(relative_path.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
        return ".".join(parts), ".".join(parts)
    module = ".".join(parts)
    return module, module.rpartition(".")[0]


def _production_python_sources() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "app"],
        cwd=REPOSITORY_ROOT,
        check=True,
        capture_output=True,
    )
    paths = [
        REPOSITORY_ROOT / Path(raw_path.decode("utf-8"))
        for raw_path in result.stdout.split(b"\0")
        if raw_path.endswith(b".py")
    ]
    return sorted(path for path in paths if path.exists() or path.is_symlink())


def _imported_modules(tree: ast.Module, relative_path: Path) -> set[str]:
    _, package = _module_name(relative_path)
    imported: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
            continue
        if not isinstance(node, ast.ImportFrom):
            continue

        if node.level:
            parts = package.split(".") if package else []
            remove_count = node.level - 1
            if remove_count > len(parts):
                continue
            if remove_count:
                parts = parts[:-remove_count]
            if node.module:
                parts.extend(node.module.split("."))
            base = ".".join(parts)
        else:
            base = node.module or ""

        imported.add(base)
        for alias in node.names:
            if alias.name != "*":
                imported.add(".".join(part for part in (base, alias.name) if part))

    return imported


def _is_gateway_adapter_import(import_name: str) -> bool:
    return import_name in {
        "gateway_adapter",
        "helpdesk.gateway_adapter",
        "app.helpdesk.gateway_adapter",
    }


def _is_httpx_import(import_name: str) -> bool:
    return import_name == "httpx" or import_name.startswith("httpx.")


def _is_provider_sdk_import(import_name: str) -> bool:
    return import_name.split(".", 1)[0] in PROVIDER_SDKS


def test_gateway_protocol_and_provider_dependencies_stay_inside_the_adapter_boundary() -> None:
    violations: list[str] = []
    source_paths = _production_python_sources()
    required_sources = {
        APP_ROOT / ADAPTER_PATH,
        *(APP_ROOT / path for path in COMPOSITION_ROOTS),
        *(APP_ROOT / path for path in FEATURE_MODULES),
    }
    missing_sources = required_sources.difference(source_paths)
    if missing_sources:
        violations.extend(
            f"{path.relative_to(APP_ROOT)}: required source module is missing"
            for path in sorted(missing_sources)
        )

    for source_path in source_paths:
        relative_path = source_path.relative_to(APP_ROOT)
        if source_path.is_symlink():
            violations.append(f"{relative_path}: production source must not be a symlink")
            continue
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        imports = _imported_modules(tree, relative_path)

        if relative_path != ADAPTER_PATH:
            if any(_is_httpx_import(import_name) for import_name in imports):
                violations.append(f"{relative_path}: imports HTTPX outside gateway_adapter.py")

        if relative_path in FEATURE_MODULES:
            if any(_is_provider_sdk_import(import_name) for import_name in imports):
                violations.append(f"{relative_path}: imports a provider SDK")
            if any(import_name == "fastapi" or import_name.startswith("fastapi.") for import_name in imports):
                violations.append(f"{relative_path}: imports the HTTP framework outside the composition boundary")
            if any(
                isinstance(node, ast.Name) and node.id in {"bind_inference", "get_inference"}
                for node in ast.walk(tree)
            ) or any(
                isinstance(node, ast.ImportFrom)
                and any(alias.name in {"bind_inference", "get_inference"} for alias in node.names)
                for node in ast.walk(tree)
            ):
                violations.append(f"{relative_path}: uses the mutable inference registry")
            if not any(
                import_name in {"ports", "helpdesk.ports", "app.helpdesk.ports"}
                for import_name in imports
            ):
                violations.append(f"{relative_path}: does not import the inference port")

        if any(_is_gateway_adapter_import(import_name) for import_name in imports):
            if relative_path not in COMPOSITION_ROOTS:
                violations.append(f"{relative_path}: imports gateway_adapter outside a process composition root")

    assert not violations, "\n".join(violations)
