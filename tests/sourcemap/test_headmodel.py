"""Soma head-model geometry helpers on icosahedron spheres (no participant data)."""

import numpy as np
import pytest
from mne.surface import _get_ico_surface

from soma.sourcemap.headmodel import (
    casenorm,
    design,
    downsample,
    enforce_nesting,
    ico_grade,
    ico_map,
    make_bem,
    outside_surface,
    signed_distance_to,
    vertex_normals,
)


def sphere(radius_mm: float, grade: int = 4):
    ico = _get_ico_surface(grade)
    return ico["rr"] * radius_mm / 1000.0, np.asarray(ico["tris"], dtype=np.int64)


def test_ico_grade_and_downsample_keep_coarse_vertices() -> None:
    rr, tris = sphere(90.0, 5)
    assert ico_grade(len(rr)) == 5
    with pytest.raises(ValueError):
        ico_grade(1000)
    small, small_tris = downsample(rr, tris, 4)
    assert len(small) == 2562 and len(small_tris) == 5120
    assert np.allclose(small, rr[ico_map(5, 4)])
    assert np.allclose(np.linalg.norm(small, axis=1), 0.09, atol=1e-5)
    with pytest.raises(ValueError):
        downsample(rr, tris[:, ::-1], 4)


def test_normals_point_outward_and_signed_distance() -> None:
    rr, tris = sphere(80.0)
    n = vertex_normals(rr, tris)
    assert np.all(np.sum(n * rr, axis=1) > 0)
    n_flipped = vertex_normals(rr, tris[:, ::-1])
    assert np.all(np.sum(n_flipped * rr, axis=1) > 0)
    points = np.array([[0.0, 0.0, 0.07], [0.0, 0.0, 0.09]])
    sd = signed_distance_to(points, rr, tris)
    assert sd[0] < 0 < sd[1]
    assert abs(sd[0] + 0.01) < 0.002 and abs(sd[1] - 0.01) < 0.002


def test_enforce_nesting_pulls_inner_layers_and_never_moves_scalp() -> None:
    surfaces, tris = {}, {}
    for name, radius in (("inner_skull", 80.0), ("outer_skull", 85.0), ("outer_scalp", 92.0)):
        surfaces[name], tris[name] = sphere(radius)
    # Bulge the inner skull through the outer skull and the outer skull through the scalp.
    top = surfaces["inner_skull"][:, 2] > 0.075
    surfaces["inner_skull"][top] *= 1.08
    side = surfaces["outer_skull"][:, 0] > 0.08
    surfaces["outer_skull"][side] *= 1.1
    scalp_before = surfaces["outer_scalp"].copy()
    nested, receipt = enforce_nesting(surfaces, tris, inner_gap_mm=1.0, outer_gap_mm=1.0)
    assert np.array_equal(nested["outer_scalp"], scalp_before)
    assert receipt["inner_skull"]["vertices_violating_before"] > 0
    assert receipt["inner_skull"]["vertices_violating_after"] == 0
    assert receipt["outer_skull"]["vertices_violating_after"] == 0
    sd = signed_distance_to(nested["inner_skull"], nested["outer_skull"], tris["outer_skull"])
    assert sd.max() <= -0.00099
    # Vertices that were fine stay put.
    untouched = ~top & (surfaces["inner_skull"][:, 2] < 0.0)
    assert np.allclose(nested["inner_skull"][untouched], surfaces["inner_skull"][untouched])


def test_design_matches_trained_feature_count() -> None:
    rng = np.random.default_rng(1)
    x = rng.standard_normal((50, 68)).astype(np.float32)  # v3.x base features
    x2 = rng.standard_normal((50, 68)).astype(np.float32)  # 'rich' features
    prior = rng.standard_normal((50, 3))
    assert design(x, x2, prior).shape == (50, 139)  # what the fold stage-1 models expect
    assert design(x, x2, rng.standard_normal((49, 3))).shape == (50, 136)  # prior skipped
    normed = casenorm(x)
    assert np.allclose(np.median(normed[:, :41], axis=0), 0, atol=1e-5)
    assert np.array_equal(normed[:, 41:], x[:, 41:])


def test_make_bem_on_concentric_spheres_solves_three_layers() -> None:
    surfaces, tris = {}, {}
    for name, radius in (("inner_skull", 80.0), ("outer_skull", 86.0), ("outer_scalp", 92.0)):
        surfaces[name], tris[name] = sphere(radius, 3)
    bem = make_bem(surfaces, tris, (0.3, 0.006, 0.3))
    assert [s["id"] for s in bem["surfs"]] == [4, 3, 1]
    assert np.allclose([s["sigma"] for s in bem["surfs"]], (0.3, 0.006, 0.3))
    assert bem["solution"].shape[0] == 3 * 642


def test_subdivide_keeps_surface_and_quadruples_triangles() -> None:
    from soma.sourcemap.headmodel import subdivide

    rr, tris = sphere(90.0, 3)
    new_rr, new_tris = subdivide(rr, tris)
    assert len(new_tris) == 4 * len(tris)
    assert len(new_rr) == len(rr) + len(tris) * 3 // 2
    # Midpoints lie on the flat triangles: just inside the sphere, never outside.
    radii = np.linalg.norm(new_rr, axis=1)
    assert radii.max() <= 0.09 + 1e-5 and radii.min() > 0.088
    n = vertex_normals(new_rr, new_tris)
    assert np.all(np.sum(n * new_rr, axis=1) > 0)


def test_enforce_nesting_catches_crossings_between_vertices() -> None:
    # A coarse outer skull: its flat faces dip about 1 mm inside its vertices, so a dense inner
    # skull just below the vertices pokes through the faces. Nearest-vertex distances miss this
    # (it made MNE's BEM check fail on one ds000117 head-model draw); the exact check must not.
    surfaces, tris = {}, {}
    surfaces["inner_skull"], tris["inner_skull"] = sphere(84.5, 4)
    surfaces["outer_skull"], tris["outer_skull"] = sphere(85.0, 2)
    surfaces["outer_scalp"], tris["outer_scalp"] = sphere(92.0, 4)
    before = outside_surface(surfaces["inner_skull"], surfaces["outer_skull"], tris["outer_skull"])
    approx = signed_distance_to(
        surfaces["inner_skull"], surfaces["outer_skull"], tris["outer_skull"]
    )
    assert before.sum() > 0 and approx.max() < -0.0001  # the approximate test sees no problem
    nested, receipt = enforce_nesting(surfaces, tris, inner_gap_mm=1.0, outer_gap_mm=1.0)
    assert receipt["inner_skull"]["vertices_fixed_by_exact_check"] > 0
    assert receipt["inner_skull"]["vertices_outside_after_exact_check"] == 0
    assert not outside_surface(
        nested["inner_skull"], nested["outer_skull"], tris["outer_skull"]
    ).any()
