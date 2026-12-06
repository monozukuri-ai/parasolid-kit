from __future__ import annotations

import importlib.util
import json
from dataclasses import FrozenInstanceError, replace
from math import isclose, pi

import pytest

from parasolid_kit import BrepMetrics, CurveKind, Sense, Vector3
from parasolid_kit.interop import InteropLimits, OcctConversionError
from parasolid_kit.interop.occt import (
    OcctConversionOptions,
    ShapeRelationKind,
    ValidationTolerances,
    to_occt,
)
from tests._occt_fixtures import (
    make_analytic_curve_sheet_model,
    make_box_model,
    make_cylinder_hole_model,
    make_vertex_bounded_arc_sheet_model,
)

HAS_OCP = importlib.util.find_spec("OCP") is not None


def test_occt_options_require_explicit_units_and_apply_exact_length_scale() -> None:
    options = OcctConversionOptions(source_unit="m", target_unit="mm")

    assert options.applied_scale == 1000.0
    assert options.to_dict()["source_to_metres"] == 1.0
    assert options.to_dict()["target_to_metres"] == 0.001
    with pytest.raises(FrozenInstanceError):
        options.target_unit = "cm"  # type: ignore[misc]
    with pytest.raises(ValueError, match="source_unit must be one of"):
        OcctConversionOptions(source_unit="yard")  # type: ignore[arg-type]


def test_validation_tolerances_scale_by_metric_dimension() -> None:
    tolerances = ValidationTolerances(linear_absolute=1.0e-3, relative=1.0e-4)

    assert tolerances.linear_threshold(20.0) == 2.0e-3
    assert tolerances.area_threshold(200.0) == 2.0e-2
    assert tolerances.volume_threshold(2000.0) == 0.2


def test_unsupported_geometry_fails_before_optional_runtime_import() -> None:
    model = make_box_model()
    unsupported = replace(model.curves[0], kind=CurveKind.ELLIPSE)
    model = replace(model, curves=(unsupported, *model.curves[1:]))

    with pytest.raises(OcctConversionError) as captured:
        to_occt(model, source_unit="mm")

    assert captured.value.diagnostic.code == "occt.unsupported_curve"
    report = captured.value.report
    assert report is not None
    assert report.conversion_complete is False
    assert report.ocp_version is None
    assert any(item.code == "occt.unsupported_curve" for item in report.diagnostics)


def test_entity_limit_fails_with_a_partial_conversion_report() -> None:
    model = make_box_model()

    with pytest.raises(OcctConversionError) as captured:
        to_occt(model, source_unit="mm", limits=InteropLimits(max_entities=1))

    assert captured.value.diagnostic.code == "occt.limit_exceeded"
    assert captured.value.report is not None
    assert captured.value.report.usage.entities > 1


def test_requested_healing_is_an_explicit_unsupported_operation() -> None:
    with pytest.raises(OcctConversionError) as captured:
        to_occt(make_box_model(), source_unit="mm", heal=True)

    assert captured.value.diagnostic.code == "occt.healing_unavailable"
    assert captured.value.report is not None
    assert captured.value.report.healing_requested is True
    assert captured.value.report.healing_performed is False


def test_strict_conversion_rejects_an_incomplete_source_before_occt_import() -> None:
    model = replace(make_box_model(), complete=False)

    with pytest.raises(OcctConversionError) as captured:
        to_occt(model, source_unit="mm")

    assert captured.value.diagnostic.code == "occt.source_incomplete"
    assert captured.value.report is not None
    assert captured.value.report.source_complete is False


def test_half_bounded_circle_edge_is_rejected_before_occt_import() -> None:
    model = make_cylinder_hole_model()
    half_bounded = replace(model.edges[0], start_vertex=999)
    model = replace(model, edges=(half_bounded, *model.edges[1:]))

    with pytest.raises(OcctConversionError) as captured:
        to_occt(model, source_unit="mm")

    assert captured.value.diagnostic.code == "occt.unsupported_topology"
    assert captured.value.diagnostic.details == {"entity_kind": "edge", "entity_id": 1}
    assert captured.value.report is not None
    assert captured.value.report.ocp_version is None


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_vertex_bounded_circle_edge_is_the_arc_between_its_vertices() -> None:
    radius = 4.0
    result = to_occt(make_vertex_bounded_arc_sheet_model(radius), source_unit="mm")
    output = result.report.output_topology.to_dict()

    assert result.report.conversion_complete is True
    assert result.report.occt_valid is True
    assert output["faces"] == 1
    assert output["edges"] == 3
    assert output["vertices"] == 3
    assert "project_3d_curve_to_surface_parameters" in result.report.topology_operations
    assert isclose(result.report.metrics.surface_area or 0.0, pi * radius**2 / 4, rel_tol=1.0e-9)


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_synthetic_box_converts_to_a_valid_shared_topology_solid() -> None:
    result = to_occt(make_box_model(), source_unit="mm")
    output = result.report.output_topology.to_dict()

    assert result.report.conversion_complete is True
    assert result.report.occt_valid is True
    assert result.report.healing_performed is False
    assert output["solids"] == 1
    assert output["faces"] == 6
    assert output["edges"] == 12
    assert output["vertices"] == 8
    assert isclose(result.report.metrics.surface_area or 0.0, 5200.0, rel_tol=1.0e-10)
    assert isclose(result.report.metrics.volume or 0.0, 24000.0, rel_tol=1.0e-10)
    json.dumps(result.to_dict())


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_ring_circle_running_against_its_cylinder_keeps_the_loop_directions() -> None:
    # Onshape writes the bottom inner ring of a tube clockwise about the
    # cylinder axis. The loops still run the right way (their half-edges are
    # reversed), but the OCCT ring edge generated for the cylinder runs the
    # other way, so the annulus would get its inner wire backwards.
    model = make_cylinder_hole_model()
    ring = next(curve for curve in model.curves if curve.id == 3)
    flipped = replace(
        ring,
        definition=replace(ring.definition, normal=Vector3(0.0, 0.0, -1.0)),
    )
    half_edges = tuple(
        replace(
            item,
            sense=Sense.NEGATIVE if item.sense is Sense.POSITIVE else Sense.POSITIVE,
        )
        if item.edge == 3
        else item
        for item in model.half_edges
    )
    model = replace(
        model,
        curves=tuple(flipped if curve.id == 3 else curve for curve in model.curves),
        half_edges=half_edges,
    )

    result = to_occt(model, source_unit="mm")

    assert result.report.occt_valid is True
    reference = to_occt(make_cylinder_hole_model(), source_unit="mm").report.metrics
    assert isclose(result.report.metrics.volume or 0.0, reference.volume or 1.0, rel_tol=1e-9)
    assert isclose(
        result.report.metrics.surface_area or 0.0, reference.surface_area or 1.0, rel_tol=1e-9
    )


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_periodic_cylinder_hole_preserves_many_to_many_provenance() -> None:
    result = to_occt(make_cylinder_hole_model(), source_unit="mm")
    output = result.report.output_topology.to_dict()
    relation_kinds = {item.relation for item in result.source_map.relations}

    assert result.report.occt_valid is True
    assert result.report.healing_performed is False
    assert output["solids"] == 1
    assert output["faces"] == 4
    assert output["edges"] == 6
    assert output["vertices"] == 4
    assert ShapeRelationKind.SPLIT in relation_kinds
    assert ShapeRelationKind.MERGED in relation_kinds
    assert ShapeRelationKind.GENERATED in relation_kinds
    assert result.report.generated_topology_count == 6
    generated_targets = {
        item.target_key
        for item in result.source_map.relations
        if item.relation is ShapeRelationKind.GENERATED
    }
    assert any(target.startswith("occt:edge:") for target in generated_targets)
    assert any(target.startswith("occt:vertex:") for target in generated_targets)


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_same_semantics_in_text_and_binary_models_have_matching_metrics() -> None:
    text = make_box_model()
    binary = replace(text, source_format="binary")

    text_result = to_occt(text, source_unit="mm")
    binary_result = to_occt(binary, source_unit="mm")

    assert text_result.report.metrics == binary_result.report.metrics


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_source_length_units_scale_coordinates_area_and_volume() -> None:
    result = to_occt(make_box_model(0.04, 0.03, 0.02), source_unit="m")

    assert result.report.options.applied_scale == 1000.0
    assert isclose(result.report.metrics.surface_area or 0.0, 5200.0, rel_tol=1.0e-10)
    assert isclose(result.report.metrics.volume or 0.0, 24000.0, rel_tol=1.0e-10)


def test_measure_option_is_a_validated_boolean() -> None:
    assert OcctConversionOptions(source_unit="mm").to_dict()["measure"] is True
    assert OcctConversionOptions(source_unit="mm", measure=False).to_dict()["measure"] is False
    with pytest.raises(TypeError, match="measure must be a boolean"):
        OcctConversionOptions(source_unit="mm", measure=1)  # type: ignore[arg-type]


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_unmeasured_conversion_builds_the_same_shape_and_reports_no_metrics(monkeypatch) -> None:
    from parasolid_kit.interop.occt import conversion

    measured = to_occt(make_cylinder_hole_model(), source_unit="mm").to_dict()

    def unexpected(shape: object) -> None:
        raise AssertionError("an unmeasured conversion measured the shape")

    monkeypatch.setattr(conversion, "validate_and_measure", unexpected)
    result = to_occt(make_cylinder_hole_model(), source_unit="mm", measure=False)
    unmeasured = result.to_dict()

    assert result.report.conversion_complete is True
    assert result.report.occt_valid is True
    assert unmeasured["report"]["metrics"] == {
        "bounding_box": None,
        "surface_area": None,
        "volume": None,
    }
    assert measured["report"]["metrics"]["volume"] is not None
    measured["report"]["metrics"] = unmeasured["report"]["metrics"]
    assert unmeasured == measured


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_unmeasured_conversion_does_not_compare_the_source_metrics() -> None:
    model = make_box_model()
    metrics = BrepMetrics(
        model.metrics.bounding_box,
        model.metrics.surface_area,
        (model.metrics.volume or 0.0) * 2.0,
    )

    result = to_occt(replace(model, metrics=metrics), source_unit="mm", measure=False)

    assert result.report.conversion_complete is True
    assert result.report.occt_valid is True
    assert not any(item.code == "occt.metric_mismatch" for item in result.report.diagnostics)


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_unmeasured_conversion_still_rejects_a_shape_brepcheck_rejects(monkeypatch) -> None:
    from parasolid_kit.interop.occt import conversion

    monkeypatch.setattr(conversion, "shape_is_valid", lambda shape: False)

    with pytest.raises(OcctConversionError) as captured:
        to_occt(make_box_model(), source_unit="mm", measure=False)

    assert captured.value.diagnostic.code == "occt.invalid_shape"
    assert captured.value.report is not None
    assert captured.value.report.occt_valid is False


@pytest.mark.skipif(not HAS_OCP, reason="requires the optional OCCT profile")
def test_source_metric_disagreement_fails_with_measured_partial_report() -> None:
    model = make_box_model()
    metrics = BrepMetrics(
        model.metrics.bounding_box,
        model.metrics.surface_area,
        (model.metrics.volume or 0.0) * 2.0,
    )

    with pytest.raises(OcctConversionError) as captured:
        to_occt(replace(model, metrics=metrics), source_unit="mm")

    assert captured.value.diagnostic.code == "occt.metric_mismatch"
    assert captured.value.report is not None
    assert captured.value.report.occt_valid is True
    assert captured.value.report.conversion_complete is False
    assert captured.value.report.metrics.volume == 24000.0


@pytest.mark.skipif(not HAS_OCP, reason="OCP is not installed")
@pytest.mark.parametrize("declared_by", ["body", "vertex", "edge"])
def test_trimmed_edge_respects_local_source_tolerance(declared_by):
    model = make_analytic_curve_sheet_model(CurveKind.TRIMMED)
    point = model.points[0]
    # Move the vertex along the sheet's straight edge, off its trimmed semicircle.
    offset = 3.3e-6
    model = replace(
        model,
        points=(
            replace(point, position=replace(point.position, x=point.position.x + offset)),
            model.points[1],
        ),
    )
    if declared_by == "body":
        model = replace(model, bodies=(replace(model.bodies[0], linear_resolution=1e-5),))
    elif declared_by == "vertex":
        model = replace(
            model, vertices=(replace(model.vertices[0], tolerance=1e-5), model.vertices[1])
        )
    else:
        model = replace(model, edges=(replace(model.edges[0], tolerance=1e-5), model.edges[1]))
    report = to_occt(model, source_unit="mm", measure=False).report
    assert report.conversion_complete and report.occt_valid
    end = model.points[1]
    error = offset if declared_by == "vertex" else 2e-5
    outside = replace(end, position=replace(end.position, x=end.position.x + error))
    with pytest.raises(OcctConversionError, match="end point differs"):
        to_occt(replace(model, points=(model.points[0], outside)), source_unit="mm", measure=False)


@pytest.mark.skipif(not HAS_OCP, reason="OCP is not installed")
def test_line_edge_checks_each_vertex_against_its_own_tolerance():
    from OCP.BRep import BRep_Builder

    from parasolid_kit import LineCurve
    from parasolid_kit.interop.occt.geometry import GeometryFactory

    factory = GeometryFactory(OcctConversionOptions(source_unit="m", target_unit="mm"))
    line = LineCurve(Vector3(0.0, 0.0, 0.0), Vector3(1.0, 0.0, 0.0))
    start, end = Vector3(0.0, 3.3e-9, 0.0), Vector3(0.01, 0.0, 0.0)
    v1, v2 = factory.make_vertex(start), factory.make_vertex(end)
    BRep_Builder().UpdateVertex(v1, 0.01)
    assert not factory.make_line_edge(line, v1, v2, start, end).IsNull()
    end = replace(end, y=3.3e-9)
    with pytest.raises(ValueError, match="end vertex"):
        factory.make_line_edge(line, v1, factory.make_vertex(end), start, end)
