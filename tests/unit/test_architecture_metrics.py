from __future__ import annotations

import csv
import io
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from metrics.architecture_metrics import (
    ModuleMetrics,
    calculate_metrics,
    main,
    render_csv,
    render_html,
    render_svg,
)


def write_module(root: Path, relative_path: str, source: str) -> None:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def by_component(metrics: list[ModuleMetrics]) -> dict[str, ModuleMetrics]:
    return {metric.component: metric for metric in metrics}


def test_no_production_module_is_in_the_strict_coupling_pain_zone() -> None:
    package = Path(__file__).resolve().parents[2] / "app" / "helpdesk"
    metrics = calculate_metrics(package)

    pain_zone = [
        metric
        for metric in metrics
        if metric.a < 0.5 and metric.i < 0.5 and metric.d >= 0.5
    ]

    assert not pain_zone, "Strict coupling pain-zone modules: " + ", ".join(
        f"{metric.component}(A={metric.a:.2f}, I={metric.i:.2f}, D={metric.d:.2f})"
        for metric in pain_zone
    )


def test_counts_distinct_internal_dependencies_and_excludes_package_glue_and_external_imports(
    tmp_path: Path,
) -> None:
    package = tmp_path / "helpdesk"
    write_module(
        package,
        "__init__.py",
        "from .target import Payload\nclass PackageGlue: ...\n",
    )
    write_module(package, "target.py", "import json\nclass Payload: ...\n")
    write_module(
        package,
        "api.py",
        """\
import helpdesk.target
from helpdesk import target as imported_target
from .target import Payload
from vendor.target import ExternalPayload
from external.helpdesk.target import AlsoExternal
""",
    )
    write_module(
        package,
        "sub/consumer.py",
        "from ..target import Payload\nimport helpdesk.target\n",
    )

    metrics = calculate_metrics(package)
    result = by_component(metrics)

    assert [item.component for item in metrics] == ["api", "sub.consumer", "target"]
    assert "__init__" not in result
    assert result["api"].ce == 1
    assert result["sub.consumer"].ce == 1
    assert result["target"].ca == 2
    assert result["target"].ce == 0
    assert result["target"].i == 0.0
    assert result["target"].d == 1.0


def test_resolves_absolute_imports_from_nested_internal_packages(tmp_path: Path) -> None:
    package = tmp_path / "helpdesk"
    write_module(package, "features/__init__.py", "")
    write_module(package, "features/ticket.py", "class Ticket: ...\n")
    write_module(package, "service.py", "from features import ticket\n")

    result = by_component(calculate_metrics(package))

    assert result["service"].ce == 1
    assert result["features.ticket"].ca == 1


def test_counts_typing_protocol_and_abc_aliases_but_excludes_extensions_and_bare_names(tmp_path: Path) -> None:
    package = tmp_path / "domain"
    write_module(
        package,
        "contracts.py",
        """\
from typing import Protocol as Port
from typing_extensions import Protocol as ExtPort
from abc import ABC as AbstractBase
import typing as t
import abc as abc_module

class First(Port): ...
class Second(ExtPort): ...
class Third(AbstractBase): ...
class Fourth(t.Protocol): ...
class Fifth(abc_module.ABC): ...
class Unrelated(Protocol): ...
class Concrete: ...
""",
    )

    result = by_component(calculate_metrics(package))["contracts"]

    assert result.a == 0.57
    assert result.i == 0.0
    assert result.d == 0.43


def test_zero_class_and_zero_dependency_modules_have_defined_metrics(tmp_path: Path) -> None:
    package = tmp_path / "sample"
    write_module(package, "empty.py", "# no imports or classes\n")
    write_module(package, "concrete.py", "class Concrete: ...\n")

    result = by_component(calculate_metrics(package))

    assert result["empty"] == ModuleMetrics("empty", 0, 0, 0.0, 0.0, 1.0)
    assert result["concrete"] == ModuleMetrics("concrete", 0, 0, 0.0, 0.0, 1.0)


def test_invalid_source_directory_and_invalid_python_are_reported(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="source path is not a directory"):
        calculate_metrics(tmp_path / "missing")

    package = tmp_path / "bad"
    write_module(package, "syntax_error.py", "def broken(:\n")
    with pytest.raises(ValueError, match="could not parse Python module"):
        calculate_metrics(package)


def test_csv_header_order_rounding_and_newline_are_stable() -> None:
    metrics = [
        ModuleMetrics("zeta", 2, 1, 1 / 3, 2 / 3, 0.0001),
        ModuleMetrics("alpha", 0, 0, 0.0, 0.0, 1.0),
    ]

    rendered = render_csv(metrics)
    rows = list(csv.reader(io.StringIO(rendered)))

    assert rows == [
        ["component", "ca", "ce", "i", "a", "d"],
        ["alpha", "0", "0", "0.00", "0.00", "1.00"],
        ["zeta", "2", "1", "0.33", "0.67", "0.00"],
    ]
    assert rendered.endswith("\n")
    assert "\r\n" not in rendered


def test_svg_has_accessible_focus_targets_tooltip_details_and_chart_anatomy() -> None:
    metrics = [ModuleMetrics("api", 2, 1, 0.33, 0.67, 0.0)]

    svg = render_svg(metrics, "Coupling & abstraction")

    assert 'role="group"' in svg
    assert "aria-labelledby=\"chart-title chart-description\"" in svg
    assert 'class="point" tabindex="0" role="img"' in svg
    assert 'class="point-hit"' in svg and 'r="14"' in svg
    assert 'class="point-mark"' in svg and 'r="6"' in svg
    assert "stroke-width: 2" in svg
    assert ".grid { stroke: var(--grid); stroke-width: 1; }" in svg
    assert ".axis { stroke: var(--axis); stroke-width: 1; }" in svg
    assert ".sequence { stroke: var(--sequence); stroke-width: 2; stroke-dasharray:" in svg
    assert 'A + I = 1' in svg
    assert "Coupling &amp; abstraction" in svg


def test_svg_separates_coincident_points_deterministically_without_changing_metrics() -> None:
    metrics = [
        ModuleMetrics("left-bottom-anchor", 0, 0, 0.0, 0.0, 1.0),
        ModuleMetrics("left-bottom-copy-a", 1, 0, 0.0, 0.0, 0.2),
        ModuleMetrics("left-bottom-copy-b", 2, 0, 0.0, 0.0, 0.3),
        ModuleMetrics("right-bottom-a", 0, 1, 1.0, 0.0, 0.1),
        ModuleMetrics("right-bottom-b", 1, 1, 1.0, 0.0, 0.2),
        ModuleMetrics("right-bottom-c", 2, 1, 1.0, 0.0, 0.3),
        ModuleMetrics("left-top-a", 0, 1, 0.0, 1.0, 0.1),
        ModuleMetrics("left-top-b", 1, 1, 0.0, 1.0, 0.2),
        ModuleMetrics("bottom-mid-a", 0, 1, 0.5, 0.0, 0.1),
        ModuleMetrics("bottom-mid-b", 1, 1, 0.5, 0.0, 0.2),
        ModuleMetrics("singleton", 3, 1, 0.37, 0.73, 0.0),
    ]
    svg = render_svg(metrics)
    reversed_svg = render_svg(list(reversed(metrics)))
    namespace = {"svg": "http://www.w3.org/2000/svg"}

    def positions_by_component(rendered: str) -> dict[str, tuple[float, float]]:
        root = ET.fromstring(rendered)
        points = root.findall(".//svg:g[@class='point']", namespace)
        positions = {}
        for point in points:
            title = point.find("svg:title", namespace)
            hit_target = point.find("svg:circle[@class='point-hit']", namespace)
            assert title is not None and title.text is not None
            assert hit_target is not None
            component = title.text.split(" | ", 1)[0]
            positions[component] = (
                float(hit_target.attrib["cx"]),
                float(hit_target.attrib["cy"]),
            )
        return positions

    positions = positions_by_component(svg)
    assert positions == positions_by_component(reversed_svg)
    assert len(positions) == len(metrics)
    assert positions["left-bottom-anchor"] == (110.0, 570.0)
    assert positions["right-bottom-a"] == (900.0, 570.0)
    assert positions["left-top-a"] == (110.0, 110.0)
    assert positions["bottom-mid-a"] == (505.0, 570.0)
    assert positions["singleton"] == (402.3, 234.2)

    for x, y in positions.values():
        assert 110 <= x <= 900
        assert 110 <= y <= 570
    for index, (x1, y1) in enumerate(positions.values()):
        for x2, y2 in list(positions.values())[index + 1 :]:
            assert (x1 - x2) ** 2 + (y1 - y2) ** 2 >= 32**2

    expected_anchors = {
        "left-bottom-copy-a": "left-bottom-anchor",
        "left-bottom-copy-b": "left-bottom-anchor",
        "right-bottom-b": "right-bottom-a",
        "right-bottom-c": "right-bottom-a",
        "left-top-b": "left-top-a",
        "bottom-mid-b": "bottom-mid-a",
    }
    root = ET.fromstring(svg)
    guides = root.findall(".//svg:line[@class='collision-leader']", namespace)
    assert len(guides) == len(expected_anchors)
    for guide in guides:
        component = guide.attrib["data-component"]
        anchor = guide.attrib["data-anchor"]
        assert expected_anchors[component] == anchor
        assert (
            float(guide.attrib["x1"]),
            float(guide.attrib["y1"]),
        ) == positions[anchor]
        assert (
            float(guide.attrib["x2"]),
            float(guide.attrib["y2"]),
        ) == positions[component]
        if component == "right-bottom-c":
            assert positions[component] == (836.0, 538.0)
            assert min(float(guide.attrib["y1"]), float(guide.attrib["y2"])) > 532.4

    points = root.findall(".//svg:g[@class='point']", namespace)
    assert len(points) == len(metrics)
    metric_by_component = {item.component: item for item in metrics}
    for point in points:
        component = point.find("svg:title", namespace).text.split(" | ", 1)[0]
        item = metric_by_component[component]
        expected_tooltip = (
            f"{item.component} | Ca {item.ca} | Ce {item.ce} | "
            f"I {item.i:.2f} | A {item.a:.2f} | D {item.d:.2f}"
        )
        assert point.attrib["tabindex"] == "0"
        assert point.attrib["role"] == "img"
        assert point.attrib["aria-label"] == expected_tooltip
        assert point.find("svg:title", namespace).text == expected_tooltip

    csv_rows = list(csv.reader(io.StringIO(render_csv(metrics))))
    assert len(csv_rows) == len(metrics) + 1
    assert {row[0] for row in csv_rows[1:]} == set(metric_by_component)


def test_html_exposes_table_theme_toggle_and_safe_pointer_and_keyboard_tooltips() -> None:
    item = ModuleMetrics('<img src=x onerror="alert(1)">', 1, 0, 0.0, 0.5, 0.5)
    svg = render_svg([item])

    document = render_html([item], "Metrics", svg, "metrics.csv")

    assert '<button id="theme-toggle" type="button" aria-pressed="false">' in document
    assert 'data-theme="light"' in document and "Use dark theme" in document
    assert '<table id="metrics-table"><caption>Module metrics</caption>' in document
    assert "<th scope=\"col\">component</th>" in document
    assert "pointerenter" in document and "pointermove" in document
    assert "addEventListener('focus'" in document and "addEventListener('blur'" in document
    assert "tooltip.textContent = point.getAttribute('aria-label')" in document
    assert "innerHTML" not in document
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in document
    assert 'href="metrics.csv"' in document


def test_html_keeps_mobile_chart_and_table_scroll_inside_the_page() -> None:
    item = ModuleMetrics("api", 2, 1, 0.33, 0.67, 0.0)
    document = render_html([item], "Metrics", render_svg([item]), "metrics.csv")

    assert "main { width: 100%; min-width: 0; max-width: 1040px;" in document
    assert "header { display: flex; width: 100%; min-width: 0;" in document
    assert "header h1 { width: 100%; overflow-wrap: anywhere; }" in document
    assert ".chart-scroll-wrap { width: 100%; max-width: 100%; min-width: 0; overflow-x: auto; }" in document
    assert ".chart-scroll-wrap svg { width: 640px; max-width: none; }" in document
    assert 'class="chart-scroll-wrap"><svg' in document
    assert ".table-wrap { width: 100%; max-width: 100%; min-width: 0; overflow-x: auto; }" in document
    assert "table { min-width: 560px; }" in document
    assert 'class="small chart-scroll-hint">On narrow screens, scroll horizontally to view the full chart.' in document


def test_svg_escapes_untrusted_component_text_in_aria_attributes_and_labels() -> None:
    item = ModuleMetrics('x" onfocus="alert(1)', 0, 0, 0.0, 0.0, 1.0)

    svg = render_svg([item])

    assert 'aria-label="x&quot; onfocus=&quot;alert(1)' in svg
    assert '<script>' not in svg


def test_html_cli_writes_companion_csv_and_relative_url_encoded_link(tmp_path: Path) -> None:
    package = tmp_path / "src"
    write_module(package, "module.py", "class Service: ...\n")
    html_path = tmp_path / "reports" / "architecture.html"
    csv_path = tmp_path / "exports" / "architecture metrics.csv"

    assert main([str(package), "--html", str(html_path), "--csv", str(csv_path)]) == 0

    document = html_path.read_text(encoding="utf-8")
    assert csv_path.exists()
    assert 'href="../exports/architecture%20metrics.csv"' in document
    assert list(csv.reader(csv_path.open(encoding="utf-8")))[0] == [
        "component",
        "ca",
        "ce",
        "i",
        "a",
        "d",
    ]


def test_html_cli_generates_sibling_csv_when_csv_path_is_omitted(tmp_path: Path) -> None:
    package = tmp_path / "src"
    write_module(package, "module.py", "")
    html_path = tmp_path / "out" / "report.html"

    assert main([str(package), "--html", str(html_path)]) == 0

    assert html_path.with_suffix(".csv").exists()
    assert 'href="report.csv"' in html_path.read_text(encoding="utf-8")


def test_html_cli_rejects_stdout_csv_because_html_needs_a_downloadable_csv(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    package = tmp_path / "src"
    write_module(package, "module.py", "")

    with pytest.raises(SystemExit) as error:
        main([str(package), "--csv", "-", "--html", str(tmp_path / "report.html")])

    assert error.value.code == 2
    assert "--csv - cannot be combined with --html" in capsys.readouterr().err
