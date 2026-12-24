#!/usr/bin/env python3
"""Calculate package-level Robert C. Martin architecture metrics from Python ASTs.

The package directory is the component boundary: imports between modules under
that directory count as coupling; third-party and standard-library imports do
not. ``__init__.py`` files are package glue, not metric components.
"""

from __future__ import annotations

import argparse
import ast
import csv
import html
import io
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import quote
from xml.sax.saxutils import escape, quoteattr


CSV_HEADER = ("component", "ca", "ce", "i", "a", "d")


@dataclass(frozen=True)
class ModuleSource:
    name: str
    path: Path
    tree: ast.Module
    package: str


@dataclass(frozen=True)
class ModuleMetrics:
    component: str
    ca: int
    ce: int
    i: float
    a: float
    d: float


def _discover_sources(root: Path) -> tuple[dict[str, ModuleSource], set[str], set[str]]:
    root = root.resolve()
    if not root.exists() or not root.is_dir():
        raise ValueError(f"source path is not a directory: {root}")

    modules: dict[str, ModuleSource] = {}
    packages = {""}
    package_aliases: set[str] = {root.name}

    # Include the fully qualified name when the source directory itself is
    # nested under regular packages. The root name is also a valid alias for a
    # namespace package or a source directory added directly to sys.path.
    prefix_parts = [root.name]
    parent = root.parent
    while (parent / "__init__.py").is_file():
        prefix_parts.insert(0, parent.name)
        parent = parent.parent
    root_import_name = ".".join(prefix_parts)
    package_aliases.add(root_import_name)

    paths = sorted(root.rglob("*.py"))
    for path in paths:
        relative_parent = path.parent.relative_to(root)
        parent_parts = relative_parent.parts
        for depth in range(len(parent_parts) + 1):
            package = ".".join(parent_parts[:depth])
            packages.add(package)
            if package:
                package_aliases.add(package)
                package_aliases.add(f"{root.name}.{package}")
                package_aliases.add(f"{root_import_name}.{package}")

        if path.name == "__init__.py":
            continue
        relative = path.relative_to(root).with_suffix("")
        module_name = ".".join(relative.parts)
        package = module_name.rpartition(".")[0]
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as error:
            raise ValueError(f"could not parse Python module {path}: {error}") from error
        modules[module_name] = ModuleSource(module_name, path, tree, package)

    return modules, packages, package_aliases


def _resolve_module(
    import_name: str,
    modules: dict[str, ModuleSource],
    package_aliases: set[str],
) -> str | None:
    """Resolve an exact internal name without matching external suffixes."""
    if not import_name:
        return None
    if import_name in modules:
        return import_name

    for package_alias in sorted(package_aliases, key=len, reverse=True):
        prefix = package_alias + "."
        if import_name.startswith(prefix):
            module_name = import_name[len(prefix) :]
            if module_name in modules:
                return module_name
    return None


def _is_package_name(
    import_name: str,
    packages: set[str],
    package_aliases: set[str],
) -> bool:
    if not import_name:
        return True
    return import_name in packages or import_name in package_aliases


def _relative_base(module: ModuleSource, level: int, imported_module: str | None) -> str | None:
    if level == 0:
        return imported_module or ""

    package_parts = module.package.split(".") if module.package else []
    remove_count = level - 1
    if remove_count > len(package_parts):
        return None
    if remove_count:
        package_parts = package_parts[:-remove_count]
    if imported_module:
        package_parts.extend(imported_module.split("."))
    return ".".join(package_parts)


def _imports_for_module(
    module: ModuleSource,
    modules: dict[str, ModuleSource],
    packages: set[str],
    package_aliases: set[str],
) -> set[str]:
    dependencies: set[str] = set()

    for node in ast.walk(module.tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = _resolve_module(alias.name, modules, package_aliases)
                if target is not None and target != module.name:
                    dependencies.add(target)
            continue

        if not isinstance(node, ast.ImportFrom) or node.module == "__future__":
            continue

        base = _relative_base(module, node.level, node.module)
        if base is None:
            continue

        base_component = _resolve_module(base, modules, package_aliases)
        if base_component is not None:
            # ``from package.module import Symbol`` depends on the module; an
            # imported name is not itself a dependency unless it is a submodule
            # of a package (handled below when the base is package glue).
            dependencies.add(base_component)
            continue

        if not _is_package_name(base, packages, package_aliases):
            continue
        for alias in node.names:
            if alias.name == "*":
                continue
            child = ".".join(part for part in (base, alias.name) if part)
            target = _resolve_module(child, modules, package_aliases)
            if target is not None and target != module.name:
                dependencies.add(target)

    return dependencies


def _abstract_base_aliases(tree: ast.Module) -> tuple[dict[str, str], dict[str, str]]:
    special_names: dict[str, str] = {}
    module_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "typing":
                for alias in node.names:
                    if alias.name == "Protocol":
                        special_names[alias.asname or alias.name] = "Protocol"
            elif node.module == "abc":
                for alias in node.names:
                    if alias.name == "ABC":
                        special_names[alias.asname or alias.name] = "ABC"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"typing", "abc"}:
                    module_aliases[alias.asname or alias.name] = alias.name

    return special_names, module_aliases


def _attribute_parts(expression: ast.expr) -> list[str]:
    parts: list[str] = []
    current = expression
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return list(reversed(parts))


def _inherits_protocol_or_abc(base: ast.expr, special_names: dict[str, str], module_aliases: dict[str, str]) -> bool:
    if isinstance(base, ast.Subscript):
        return _inherits_protocol_or_abc(base.value, special_names, module_aliases)

    if isinstance(base, ast.Name):
        return base.id in special_names

    if isinstance(base, ast.Attribute):
        parts = _attribute_parts(base)
        if len(parts) < 2:
            return False
        root = module_aliases.get(parts[0], parts[0])
        terminal = parts[-1]
        return (root == "typing" and terminal == "Protocol") or (
            root == "abc" and terminal == "ABC"
        )

    return False


def _abstractness(tree: ast.Module) -> float:
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    if not classes:
        return 0.0

    special_names, module_aliases = _abstract_base_aliases(tree)
    abstract_classes = sum(
        any(
            _inherits_protocol_or_abc(base, special_names, module_aliases)
            for base in class_def.bases
        )
        for class_def in classes
    )
    return abstract_classes / len(classes)


def calculate_metrics(source_dir: str | Path) -> list[ModuleMetrics]:
    """Return stable, alphabetically ordered metrics for Python components."""
    root = Path(source_dir)
    modules, packages, package_aliases = _discover_sources(root)
    dependencies = {
        name: _imports_for_module(module, modules, packages, package_aliases)
        for name, module in modules.items()
    }
    importers: dict[str, set[str]] = {name: set() for name in modules}
    for source, targets in dependencies.items():
        for target in targets:
            importers[target].add(source)

    result: list[ModuleMetrics] = []
    for name in sorted(modules):
        ca = len(importers[name])
        ce = len(dependencies[name])
        instability = ce / (ce + ca) if ce + ca else 0.0
        abstractness = _abstractness(modules[name].tree)
        distance = abs(abstractness + instability - 1.0)
        result.append(
            ModuleMetrics(
                component=name,
                ca=ca,
                ce=ce,
                i=round(instability, 2),
                a=round(abstractness, 2),
                d=round(distance, 2),
            )
        )
    return result


def render_csv(metrics: Iterable[ModuleMetrics]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for item in sorted(metrics, key=lambda metric: metric.component):
        writer.writerow(
            (
                item.component,
                item.ca,
                item.ce,
                f"{item.i:.2f}",
                f"{item.a:.2f}",
                f"{item.d:.2f}",
            )
        )
    return output.getvalue()


def _format_tooltip(item: ModuleMetrics) -> str:
    return (
        f"{item.component} | Ca {item.ca} | Ce {item.ce} | "
        f"I {item.i:.2f} | A {item.a:.2f} | D {item.d:.2f}"
    )


def render_svg(metrics: Iterable[ModuleMetrics], title: str = "Architecture metrics") -> str:
    """Render an accessible, keyboard-focusable A × I scatter plot as SVG."""
    data = sorted(metrics, key=lambda metric: metric.component)
    width, height = 960, 700
    left, right, top, bottom = 110, 900, 110, 570
    plot_width, plot_height = right - left, bottom - top

    def x_position(value: float) -> float:
        return left + min(1.0, max(0.0, value)) * plot_width

    def y_position(value: float) -> float:
        return bottom - min(1.0, max(0.0, value)) * plot_height

    title_text = escape(title)
    pieces = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'class="architecture-chart" role="group" aria-labelledby="chart-title chart-description" data-theme="light">',
        "<style>",
        'svg { color-scheme: light; --surface: #ffffff; --ink: #191919; '
        '--secondary: #666666; --grid: #e7e7e7; --axis: #c2c2c2; '
        '--point: #257de0; --sequence: #666666; }',
        'svg[data-theme="dark"] { color-scheme: dark; --surface: #191919; '
        '--ink: #efefef; --secondary: #9c9c9c; --grid: #303030; '
        '--axis: #474747; --point: #338ced; --sequence: #9c9c9c; }',
        'text { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; fill: var(--ink); }',
        '.secondary { fill: var(--secondary); } .grid { stroke: var(--grid); stroke-width: 1; }',
        '.axis { stroke: var(--axis); stroke-width: 1; }',
        '.sequence { stroke: var(--sequence); stroke-width: 2; stroke-dasharray: 7 5; fill: none; }',
        '.point-mark { fill: var(--point); stroke: var(--surface); stroke-width: 2; transition: r 120ms ease; }',
        '.point:hover .point-mark, .point:focus .point-mark { r: 7px; }',
        '.point { cursor: pointer; outline: none; } .point:focus .point-mark { stroke: var(--ink); }',
        '.point-hit { fill: transparent; pointer-events: all; }',
        '.leader { stroke: var(--secondary); stroke-width: 1; }',
        '.collision-leader { stroke: var(--secondary); stroke-width: 1; stroke-dasharray: 3 3; }',
        '@media (prefers-reduced-motion: reduce) { .point-mark { transition: none; } }',
        "</style>",
        '<title id="chart-title">' + title_text + "</title>",
        '<desc id="chart-description">'
        + escape(
            "Scatter plot of module abstractness (A) against instability (I). "
            "Hover or focus a point for its metrics; the accessible table below contains every value."
        )
        + "</desc>",
        f'<rect width="{width}" height="{height}" fill="var(--surface)"/>',
        f'<text x="{left}" y="44" font-size="24" font-weight="650">{title_text}</text>',
        f'<text x="{left}" y="72" font-size="14" class="secondary">Each point is a Python module · Main Sequence: A + I = 1</text>',
    ]

    for tick in range(6):
        value = tick / 5
        x = x_position(value)
        y = y_position(value)
        label = f"{value:.1f}"
        pieces.extend(
            [
                f'<line x1="{x:.2f}" y1="{top}" x2="{x:.2f}" y2="{bottom}" class="grid"/>',
                f'<line x1="{left}" y1="{y:.2f}" x2="{right}" y2="{y:.2f}" class="grid"/>',
                f'<text x="{x:.2f}" y="{bottom + 25}" font-size="12" text-anchor="middle" class="secondary">{label}</text>',
                f'<text x="{left - 16}" y="{y + 4:.2f}" font-size="12" text-anchor="end" class="secondary">{label}</text>',
            ]
        )

    pieces.extend(
        [
            f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" class="axis"/>',
            f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" class="axis"/>',
            f'<line x1="{x_position(0):.2f}" y1="{y_position(1):.2f}" '
            f'x2="{x_position(1):.2f}" y2="{y_position(0):.2f}" class="sequence"/>',
            f'<text x="{right - 8}" y="{y_position(0.06) - 10:.2f}" font-size="12" text-anchor="end" class="secondary">Main Sequence</text>',
            f'<text x="{(left + right) / 2:.2f}" y="{bottom + 58}" font-size="14" text-anchor="middle">Instability (I)</text>',
            f'<text x="30" y="{(top + bottom) / 2:.2f}" font-size="14" text-anchor="middle" '
            f'transform="rotate(-90 30 {(top + bottom) / 2:.2f})">Abstractness (A)</text>',
        ]
    )

    # Keep one point at each exact metric coordinate. Separate only coincident
    # marks, preferring the directly labelled point as the cluster anchor.
    # The visual offsets do not change the values reported by the point or table.
    label_item = max(data, key=lambda item: (item.d, item.component), default=None)
    base_positions = {
        item.component: (x_position(item.i), y_position(item.a)) for item in data
    }
    groups: dict[tuple[float, float], list[ModuleMetrics]] = {}
    for item in data:
        groups.setdefault((item.i, item.a), []).append(item)

    anchor_by_component: dict[str, str] = {}
    display_positions: dict[str, tuple[float, float]] = {}
    occupied_positions: list[tuple[float, float]] = []
    for members in groups.values():
        anchor_item = (
            label_item if label_item in members else members[0]
        )
        anchor_position = base_positions[anchor_item.component]
        occupied_positions.append(anchor_position)
        for item in members:
            anchor_by_component[item.component] = anchor_item.component
            display_positions[item.component] = anchor_position

    point_radius = 6
    minimum_hit_separation = 32
    grid_step = 32
    max_rings = max(
        (plot_width + grid_step - 1) // grid_step,
        (plot_height + grid_step - 1) // grid_step,
    )
    offsets = sorted(
        (
            (dx * grid_step, dy * grid_step)
            for dx in range(-max_rings, max_rings + 1)
            for dy in range(-max_rings, max_rings + 1)
            if dx or dy
        ),
        key=lambda offset: (offset[0] ** 2 + offset[1] ** 2, offset[0], offset[1]),
    )

    for members in groups.values():
        if len(members) < 2:
            continue
        anchor_item = next(
            item for item in members if item.component == anchor_by_component[item.component]
        )
        anchor_x, anchor_y = base_positions[anchor_item.component]
        for item in members:
            if item is anchor_item:
                continue
            for dx, dy in offsets:
                candidate = (anchor_x + dx, anchor_y + dy)
                candidate_x, candidate_y = candidate
                if not (
                    left + point_radius <= candidate_x <= right - point_radius
                    and top + point_radius <= candidate_y <= bottom - point_radius
                ):
                    continue
                if any(
                    (candidate_x - other_x) ** 2 + (candidate_y - other_y) ** 2
                    < minimum_hit_separation**2
                    for other_x, other_y in occupied_positions
                ):
                    continue
                display_positions[item.component] = candidate
                occupied_positions.append(candidate)
                break
            else:
                raise ValueError(
                    f"unable to separate overlapping points for {item.component!r}"
                )

    # Draw collision guides before the marks so all point hit targets remain clear.
    for item in data:
        x, y = display_positions[item.component]
        anchor_component = anchor_by_component[item.component]
        if item.component == anchor_component:
            continue
        anchor_x, anchor_y = base_positions[anchor_component]
        pieces.append(
            f'<line x1="{anchor_x:.2f}" y1="{anchor_y:.2f}" '
            f'x2="{x:.2f}" y2="{y:.2f}" class="collision-leader" '
            f'data-component="{html.escape(item.component, quote=True)}" '
            f'data-anchor="{html.escape(anchor_component, quote=True)}" aria-hidden="true"/>'
        )

    for item in data:
        x, y = display_positions[item.component]
        tooltip_text = _format_tooltip(item)
        tooltip = escape(tooltip_text)
        tooltip_attribute = html.escape(tooltip_text, quote=True)
        pieces.append(
            f'<g class="point" tabindex="0" role="img" aria-label="{tooltip_attribute}">'
            f'<title>{tooltip}</title>'
            f'<circle class="point-hit" cx="{x:.2f}" cy="{y:.2f}" r="14"/>'
            f'<circle class="point-mark" cx="{x:.2f}" cy="{y:.2f}" r="6"/>'
            "</g>"
        )
        if item is label_item:
            label_x = x + (14 if item.i < 0.82 else -14)
            anchor = "start" if item.i < 0.82 else "end"
            label_y = max(top + 12, y - 13)
            pieces.append(
                f'<line x1="{x:.2f}" y1="{y:.2f}" x2="{label_x:.2f}" y2="{label_y + 3:.2f}" class="leader"/>'
                f'<text x="{label_x:.2f}" y="{label_y:.2f}" font-size="12" text-anchor="{anchor}">{escape(item.component)}</text>'
            )

    pieces.append("</svg>")
    return "\n".join(pieces) + "\n"


def render_html(metrics: Iterable[ModuleMetrics], title: str, svg: str, csv_name: str) -> str:
    data = sorted(metrics, key=lambda metric: metric.component)
    escaped_title = html.escape(title)
    table_rows = "\n".join(
        "<tr>"
        + "".join(
            f"<td>{html.escape(str(value))}</td>"
            for value in (
                item.component,
                item.ca,
                item.ce,
                f"{item.i:.2f}",
                f"{item.a:.2f}",
                f"{item.d:.2f}",
            )
        )
        + "</tr>"
        for item in data
    )
    headers = "".join(f"<th scope=\"col\">{html.escape(header)}</th>" for header in CSV_HEADER)
    return f'''<!doctype html>
<html lang="en" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escaped_title}</title>
<style>
:root {{ color-scheme: light; --surface: #ffffff; --page: #f9f9f9; --ink: #191919; --secondary: #666666; --border: #c2c2c2; --focus: #0e3d7e; }}
:root[data-theme="dark"] {{ color-scheme: dark; --surface: #191919; --page: #0b0b0b; --ink: #efefef; --secondary: #9c9c9c; --border: #474747; --focus: #338ced; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--page); color: var(--ink); font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }}
main {{ width: 100%; min-width: 0; max-width: 1040px; margin: 0 auto; padding: 24px; }}
header {{ display: flex; width: 100%; min-width: 0; justify-content: space-between; gap: 16px; align-items: center; }}
h1 {{ min-width: 0; font-size: 1.5rem; line-height: 1.25; margin: 0; }}
button, a {{ color: var(--focus); }}
button {{ border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--ink); padding: 8px 12px; font: inherit; cursor: pointer; }}
button:focus-visible, a:focus-visible {{ outline: 3px solid var(--focus); outline-offset: 3px; }}
.chart-card, .table-card {{ min-width: 0; margin-top: 20px; padding: 16px; background: var(--surface); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; }}
.chart-scroll-wrap {{ width: 100%; max-width: 100%; min-width: 0; overflow-x: auto; }}
.chart-scroll-wrap svg {{ display: block; width: 100%; max-width: 100%; min-width: 0; height: auto; }}
.table-wrap {{ width: 100%; max-width: 100%; min-width: 0; overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }}
th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }}
th {{ color: var(--secondary); font-size: .875rem; }}
caption {{ text-align: left; font-weight: 600; padding: 0 0 10px; }}
.small {{ color: var(--secondary); font-size: .875rem; }}
.chart-scroll-hint {{ display: none; }}
.tooltip {{ position: fixed; z-index: 10; max-width: min(32rem, calc(100vw - 24px)); padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--ink); box-shadow: 0 2px 10px #0003; pointer-events: none; font-size: .875rem; }}
.tooltip[hidden] {{ display: none; }}
.skip-link {{ position: absolute; left: -9999px; }} .skip-link:focus {{ left: 12px; top: 12px; background: var(--surface); padding: 8px; }}
@media (max-width: 600px) {{
  main {{ padding: 12px; }}
  header {{ align-items: flex-start; flex-direction: column; }}
  header h1 {{ width: 100%; overflow-wrap: anywhere; }}
  .chart-card, .table-card {{ padding: 12px; }}
  .chart-scroll-wrap svg {{ width: 640px; max-width: none; }}
  table {{ min-width: 560px; }}
  .chart-scroll-hint {{ display: block; }}
}}
</style>
</head>
<body>
<a class="skip-link" href="#metrics-table">Skip to metrics table</a>
<main>
<header><h1>{escaped_title}</h1><button id="theme-toggle" type="button" aria-pressed="false">Use dark theme</button></header>
<p class="small">Hover or keyboard-focus any point for module metrics. All values are also available in the table and <a href="{html.escape(csv_name, quote=True)}">CSV download</a>.</p>
<section class="chart-card" aria-label="Architecture metrics scatter plot"><p class="small chart-scroll-hint">On narrow screens, scroll horizontally to view the full chart.</p><div class="chart-scroll-wrap">{svg}</div></section>
<div id="chart-tooltip" class="tooltip" role="tooltip" hidden></div>
<section class="table-card"><div class="table-wrap"><table id="metrics-table"><caption>Module metrics</caption><thead><tr>{headers}</tr></thead><tbody>{table_rows}</tbody></table></div></section>
</main>
<script>
const toggle = document.getElementById('theme-toggle');
const chart = document.querySelector('.architecture-chart');
const tooltip = document.getElementById('chart-tooltip');
toggle.addEventListener('click', () => {{
  const dark = document.documentElement.dataset.theme !== 'dark';
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  chart?.setAttribute('data-theme', dark ? 'dark' : 'light');
  toggle.setAttribute('aria-pressed', String(dark));
  toggle.textContent = dark ? 'Use light theme' : 'Use dark theme';
}});
function showTooltip(point, pointerEvent) {{
  tooltip.textContent = point.getAttribute('aria-label') || '';
  point.setAttribute('aria-describedby', 'chart-tooltip');
  tooltip.hidden = false;
  const bounds = point.getBoundingClientRect();
  const x = pointerEvent ? pointerEvent.clientX : bounds.left + bounds.width / 2;
  const y = pointerEvent ? pointerEvent.clientY : bounds.top;
  const left = Math.min(window.innerWidth - tooltip.offsetWidth - 12, Math.max(12, x + 12));
  const top = Math.min(window.innerHeight - tooltip.offsetHeight - 12, Math.max(12, y + 12));
  tooltip.style.left = `${{left}}px`;
  tooltip.style.top = `${{top}}px`;
}}
function hideTooltip(point) {{
  if (document.activeElement !== point) tooltip.hidden = true;
}}
chart?.querySelectorAll('.point').forEach((point) => {{
  point.addEventListener('pointerenter', (event) => showTooltip(point, event));
  point.addEventListener('pointermove', (event) => showTooltip(point, event));
  point.addEventListener('pointerleave', () => hideTooltip(point));
  point.addEventListener('focus', () => showTooltip(point));
  point.addEventListener('blur', () => {{ tooltip.hidden = true; }});
}});
</script>
</body>
</html>
'''


def _write_or_stdout(destination: str | None, content: str) -> None:
    if destination is None or destination == "-":
        sys.stdout.write(content)
    else:
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as output:
            output.write(content)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", help="Python package directory to analyze")
    parser.add_argument("--csv", dest="csv_path", help="CSV output path (default: stdout)")
    parser.add_argument("--svg", dest="svg_path", help="Optional standalone SVG output path")
    parser.add_argument("--html", dest="html_path", help="Optional accessible HTML viewer output path")
    parser.add_argument("--title", default="Architecture metrics", help="Chart and page title")
    args = parser.parse_args(argv)

    try:
        if args.html_path and args.csv_path == "-":
            parser.error("--csv - cannot be combined with --html; use a CSV file path")

        metrics = calculate_metrics(args.source_dir)
        csv_text = render_csv(metrics)
        svg_text = render_svg(metrics, args.title) if args.svg_path or args.html_path else ""
        if args.csv_path:
            _write_or_stdout(args.csv_path, csv_text)
        elif not args.svg_path and not args.html_path:
            _write_or_stdout(None, csv_text)
        if args.svg_path:
            _write_or_stdout(args.svg_path, svg_text)
        if args.html_path:
            html_path = Path(args.html_path)
            csv_path = Path(args.csv_path) if args.csv_path else html_path.with_suffix(".csv")
            if not args.csv_path:
                _write_or_stdout(str(csv_path), csv_text)
            relative_csv = os.path.relpath(csv_path, start=html_path.parent or Path("."))
            csv_href = quote(relative_csv.replace(os.sep, "/"), safe="/.-_~")
            _write_or_stdout(
                args.html_path,
                render_html(metrics, args.title, svg_text, csv_href),
            )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
