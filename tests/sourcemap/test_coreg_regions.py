"""Coregistration maths, region naming/aggregation and uncertainty summaries (synthetic)."""

import json

import mne
import nibabel as nib
import numpy as np
from scipy.spatial import cKDTree
from scipy.spatial.transform import Rotation

from soma.sourcemap.config import UncertaintyConfig
from soma.sourcemap.coreg import apply, icp, mri_fiducials_m, rigid_fit
from soma.sourcemap.headmodel import HeadModel
from soma.sourcemap.pipeline import align
from soma.sourcemap.regions import Atlas, region_values, yabplot_name
from soma.sourcemap.uncertainty import (
    GAUSSIAN_MEAN_ABS,
    error_scales_mm,
    inner_vertex_map,
    peak_shift_mm,
    perturb,
    smooth_field,
    summarise,
)
from tests.sourcemap.test_headmodel import sphere


def transform(deg: float, shift_mm: tuple[float, float, float]):
    m = np.eye(4)
    m[:3, :3] = Rotation.from_euler("xyz", [deg, -deg / 2, deg / 3], degrees=True).as_matrix()
    m[:3, 3] = np.asarray(shift_mm) / 1000
    return m


def test_rigid_fit_recovers_known_transform() -> None:
    rng = np.random.default_rng(2)
    pts = rng.uniform(-0.08, 0.08, (30, 3))
    truth = transform(12.0, (5.0, -3.0, 20.0))
    assert np.allclose(rigid_fit(pts, apply(truth, pts)), truth, atol=1e-10)


def test_icp_improves_on_noisy_fiducials_on_an_ellipsoid() -> None:
    rr, _ = sphere(1.0, 5)
    scalp = rr * np.array([0.075, 0.095, 0.085]) * 1000  # ellipsoid "head", metres
    rng = np.random.default_rng(3)
    idx = rng.choice(np.flatnonzero(scalp[:, 2] > -0.02), 150, replace=False)
    truth = transform(4.0, (3.0, 2.0, -4.0))
    head_pts = apply(np.linalg.inv(truth), scalp[idx])
    fids_mri = scalp[[np.argmax(scalp[:, 1]), np.argmin(scalp[:, 0]), np.argmax(scalp[:, 0])]]
    fids_head = apply(np.linalg.inv(truth), fids_mri)
    # MRI landmarks picked by hand are typically a few mm off.
    noisy = fids_mri + np.array([[0.004, 0.0, -0.003], [0.0, 0.003, 0.004], [0.0, -0.004, 0.003]])
    start = rigid_fit(fids_head, noisy)

    tree = cKDTree(scalp)

    def error(m):  # what ICP can see: distance of the head-shape points to the scalp
        return tree.query(apply(m, head_pts))[0].mean() * 1000

    matrix, history = icp(head_pts, scalp, start, fiducials=(fids_head, noisy), fiducial_weight=2.0)
    assert error(start) > 2.0
    assert error(matrix) < 0.7 * error(start) and error(matrix) < 1.5
    assert history[-1] <= history[0]


def test_bids_landmarks_map_to_surface_ras(tmp_path) -> None:
    affine = np.array([[1.0, 0, 0, -91.4], [0, 1, 0, -92.4], [0, 0, 1, -108.0], [0, 0, 0, 1]])
    data = np.zeros((32, 32, 32), np.uint8)
    nifti = tmp_path / "t1.nii.gz"
    nib.save(nib.Nifti1Image(data, affine), nifti)
    mgz = tmp_path / "T1.mgz"
    nib.save(nib.MGHImage(data, affine), mgz)
    sidecar = tmp_path / "t1.json"
    sidecar.write_text(
        json.dumps(
            {
                "AnatomicalLandmarkCoordinates": {
                    "NAS": [16, 30, 16],
                    "LPA": [2, 16, 10],
                    "RPA": [30, 16, 10],
                }
            }
        )
    )
    fids = mri_fiducials_m(sidecar, nifti, mgz)
    tkr = nib.load(mgz).header.get_vox2ras_tkr()
    assert np.allclose(fids["NAS"] * 1000, (tkr @ [16, 30, 16, 1])[:3])
    assert abs(np.linalg.norm(fids["RPA"] - fids["LPA"]) - 0.028) < 1e-9


def test_yabplot_names() -> None:
    assert yabplot_name("bankssts-lh", "aparc") == "L_bankssts"
    assert yabplot_name("insula-rh", "aparc") == "R_insula"
    assert yabplot_name("unknown-lh", "aparc") is None
    assert yabplot_name("7Networks_LH_Vis_1-lh", "schaefer400") == "7Networks_LH_Vis_1"
    assert yabplot_name("Background+FreeSurfer_Defined_Medial_Wall-lh", "schaefer400") is None


def test_region_values_average_within_labels() -> None:
    vertices = [np.array([0, 2, 4, 6]), np.array([1, 3, 5])]
    values = np.array([1.0, 2.0, 3.0, 4.0, 10.0, 20.0, 30.0])
    labels = [
        mne.Label(np.array([0, 2, 3]), hemi="lh", name="cuneus-lh"),
        mne.Label(np.array([3, 5, 9]), hemi="rh", name="cuneus-rh"),
        mne.Label(np.array([100]), hemi="lh", name="insula-lh"),
    ]
    out = region_values(values, vertices, Atlas("aparc", labels, "subject"))
    assert out["L_cuneus"] == 1.5
    assert out["R_cuneus"] == 25.0
    assert np.isnan(out["L_insula"])


def test_align_reindexes_and_fills() -> None:
    values = np.array([1.0, 2.0, 3.0])
    out, missing = align(
        values,
        [np.array([0, 5]), np.array([7])],
        [np.array([0, 3, 5]), np.array([7])],
        np.full(4, -1.0),
    )
    assert out.tolist() == [1.0, -1.0, 2.0, 3.0] and missing == 1


def test_inner_vertex_map_is_bundled_and_downsampled() -> None:
    full = inner_vertex_map(10242)
    coarse = inner_vertex_map(2562)
    assert full.shape == (10242,) and coarse.shape == (2562,)
    assert 0.3 < full.mean() < 1.5 and np.all(full >= 0)


def _head() -> HeadModel:
    surfaces, tris = {}, {}
    for name, radius in (("inner_skull", 78.0), ("outer_skull", 85.0), ("outer_scalp", 92.0)):
        surfaces[name], tris[name] = sphere(radius)
    return HeadModel(surfaces, tris, np.zeros(2562), {})


def test_perturbation_matches_soma_error_sizes() -> None:
    head = _head()
    cfg = UncertaintyConfig()
    scales = error_scales_mm(head, cfg)
    assert abs(scales["inner_skull"].mean() - 1.35) < 1e-9
    assert scales["inner_skull"].std() > 0  # shaped by the per-vertex map
    assert np.allclose(scales["outer_scalp"], 1.13)
    rng = np.random.default_rng(4)
    field = smooth_field(head.tris["inner_skull"], rng, 8)
    assert abs(field.std() - 1.0) < 1e-9 and abs(field.mean()) < 1e-9
    sizes = []
    for k in range(8):
        _, receipt = perturb(head, scales, np.random.default_rng(k), cfg, 1.0, 1.0)
        sizes.append(receipt["mean_abs_displacement_mm"]["outer_scalp"])
        assert receipt["inner_skull"]["vertices_violating_after"] == 0
    # E|N(0, s / sqrt(2/pi))| = s for each draw (up to sampling noise).
    assert abs(np.mean(sizes) - 1.13) < 0.15
    assert GAUSSIAN_MEAN_ABS < 1


def test_summarise_cv_and_top_stability() -> None:
    base = {"aparc": {"A": 10.0, "B": 5.0, "C": 1.0, "D": float("nan")}}
    draws = [{"aparc": {"A": 11.0, "B": 5.0, "C": 1.0}}, {"aparc": {"A": 9.0, "B": 5.0, "C": 12.0}}]
    out = summarise(base, draws, top_fraction=0.34)
    assert "D" not in out["aparc"]
    assert abs(out["aparc"]["A"]["sd"] - np.std([11.0, 9.0], ddof=1)) < 1e-12
    assert abs(out["aparc"]["A"]["cv"] - out["aparc"]["A"]["sd"] / 10.0) < 1e-12
    assert out["aparc"]["A"]["top_set_stability"] == 0.5
    assert np.isnan(out["aparc"]["B"]["top_set_stability"])
    positions = np.array([[0.0, 0, 0], [10.0, 0, 0]])
    assert peak_shift_mm(np.array([1.0, 0.0]), [np.array([0.0, 1.0])], positions) == [10.0]


def test_shift_surface_thins_skull_and_keeps_nesting() -> None:
    from soma.sourcemap.headmodel import shift_surface, signed_distance_to

    head = _head()  # inner 78, outer 85, scalp 92 mm
    surfaces, receipt = shift_surface(head, "outer_skull", -6.5, inner_gap_mm=1.0, outer_gap_mm=1.0)
    r_outer = np.linalg.norm(surfaces["outer_skull"], axis=1).mean() * 1000
    assert abs(r_outer - 78.5) < 0.05
    sd = signed_distance_to(
        surfaces["inner_skull"], surfaces["outer_skull"], head.tris["outer_skull"]
    )
    assert sd.max() <= -0.00099
    assert receipt["inner_skull"]["vertices_violating_before"] > 0


def test_compare_regions_identity_and_scaling() -> None:
    from soma.sourcemap.pipeline import compare_regions

    base = {"aparc": {f"R{i}": float(i + 1) for i in range(20)}}
    same = compare_regions(base, base)["aparc"]
    assert same["pearson_r"] == 1.0 and same["top10_overlap"] == 1.0
    assert same["median_abs_relative_change"] == 0.0
    scaled = compare_regions(base, {"aparc": {k: 1.2 * v for k, v in base["aparc"].items()}})
    assert abs(scaled["aparc"]["mean_relative_change"] - 0.2) < 1e-12


def test_coregister_ignores_face_points_and_reports_candidates() -> None:
    from soma.sourcemap.coreg import coregister

    rr, _ = sphere(1.0, 5)
    scalp = rr * np.array([0.075, 0.095, 0.085]) * 1000
    truth = transform(3.0, (2.0, -1.0, 3.0))
    inv = np.linalg.inv(truth)
    upper = scalp[scalp[:, 2] > 0.03]
    rng = np.random.default_rng(7)
    hsp = apply(inv, upper[rng.choice(len(upper), 60, replace=False)])
    # Face points well outside the (defaced) scalp, below the fiducial plane.
    face = np.c_[rng.uniform(-0.03, 0.03, 20), np.full(20, 0.12), rng.uniform(-0.05, -0.01, 20)]
    eeg = apply(inv, upper[rng.choice(len(upper), 30, replace=False)])
    fids_mri = {
        "NAS": np.array([0.0, 0.095, 0.0]),
        "LPA": np.array([-0.075, 0.0, 0.0]),
        "RPA": np.array([0.075, 0.0, 0.0]),
    }
    head_f = {k: apply(inv, v)[0] for k, v in fids_mri.items()}
    montage = mne.channels.make_dig_montage(
        ch_pos={f"EEG{i:03d}": p for i, p in enumerate(eeg, 1)},
        nasion=head_f["NAS"],
        lpa=head_f["LPA"],
        rpa=head_f["RPA"],
        hsp=np.vstack([hsp, face]),
        coord_frame="head",
    )
    info = mne.create_info([f"EEG{i:03d}" for i in range(1, 31)], 100.0, "eeg")
    info.set_montage(montage)
    matrix, receipt = coregister(info, fids_mri, scalp)
    assert receipt["n_points_used"] < 110  # face points dropped
    assert set(receipt["candidates"]) == {
        "fiducials_only",
        "icp_fiducial_weight_2",
        "icp_fiducial_weight_10",
    }
    assert receipt["head_shape_to_scalp_mm"]["median"] < 2.0
    assert receipt["fiducial_error_mean_mm"] < 3.0


def test_region_values_skip_dropped_sources() -> None:
    vertices = [np.array([0, 2, 4]), np.array([], int)]
    labels = [mne.Label(np.array([0, 2, 4]), hemi="lh", name="cuneus-lh")]
    atlas = Atlas("aparc", labels, "subject")
    assert region_values(np.array([1.0, np.nan, 3.0]), vertices, atlas)["L_cuneus"] == 2.0
    assert np.isnan(region_values(np.full(3, np.nan), vertices, atlas)["L_cuneus"])
