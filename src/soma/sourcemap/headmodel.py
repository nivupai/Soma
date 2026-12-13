"""Soma head model for a new T1: calibrated watershed, learned inner skull, nested 3-layer BEM.

This applies the M33 skull method to a subject that has no CT, exactly as the method was
trained and scored:

1. crop the T1 to the top 220 mm of the head (``crop_head_top``, protocol v3.1);
2. FreeSurfer conform, N3 and intensity normalisation of the crop, then ``mri_watershed`` via
   ``mne.bem.make_watershed_bem`` (deformed ico-5 spheres, 10242 vertices);
3. shift each surface along its normal by the sealed v2 calibration (``OFFSETS_MM``);
4. SynthSeg on the crop, MRI-only per-vertex features, and the improved gradient-boosted inner
   skull model (development mean 1.35 mm). The three leave-one-centre-out fold models are
   averaged; their spread is kept as a per-vertex model disagreement;
5. move the surfaces into the recon-all surface-RAS frame (the frame of the cortex and the
   source space), downsample to ico-4, force strict nesting, and solve the 3-layer BEM.

Readiness of the skull model stays NOT_READY until the independent CERMEP test (see
``docs/MILESTONE33_SKULL_PROTOCOL.md``); this module records that in every receipt.
"""

import json
import pickle
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import nibabel as nib
import numpy as np
from nibabel.freesurfer.io import write_geometry
from scipy.spatial import cKDTree

from soma.anatomy.fs_skull import crop_head_top, load_watershed, offset_mesh, tkr_to_scanner
from soma.anatomy.inner_skull_refine import (
    RefineParameters,
    _sample,
    apply_correction,
    features,
    outward_normals,
    signed_distance_mm,
    smooth_on_mesh,
    t1_scale,
)
from soma.geometry import Frame, Points
from soma.imaging.nifti import load_nifti, save_nifti
from soma.imaging.surfaces import Mesh
from soma.imaging.volumes import Volume
from soma.pipeline.synthseg import load_synthseg, to_native_grid
from soma.sourcemap.config import SourceMapConfig, expand

BOUNDARIES = ("inner_skull", "outer_skull", "outer_scalp")
# Sealed v2 calibration (scripts/run_m33_skull_v2.py): mean signed watershed bias on the
# development cases, applied along the outward normal.
OFFSETS_MM = {"inner_skull": -3.28, "outer_skull": -3.63, "outer_scalp": -0.95}
# Improved model (docs/MILESTONE33_SKULL_TRAINING_IDEAS.md): equal case weights, per-scan
# normalisation, ico-5 location prior, extra features, second-pass cascade, lighter smoothing.
IMPROVED_VARIANT = frozenset({"weighted", "casenorm", "location", "rich"})
IMPROVED_REFINE = RefineParameters(smoothing_iterations=5, max_correction_mm=12.0)
N_PROFILE = 21
PROFILE_COLS = slice(0, 2 * N_PROFILE - 1)
LONG_MM = np.r_[np.arange(-20.0, -10.5, 1.0), np.arange(11.0, 20.5, 1.0)]
PROFILE_MM = np.arange(-10.0, 10.5, 1.0)
COARSE_MM = np.arange(-10.0, 10.5, 2.0)
CSF_LABELS = (4, 43, 24)
MNE_IDS = {"inner_skull": 1, "outer_skull": 3, "outer_scalp": 4}
READINESS = "NOT_READY"


# --------------------------------------------------------------------------- external tools


def freesurfer_env(home: str, license_path: str) -> dict[str, str]:
    """Environment with FreeSurfer sourced (it is usually not on PATH on this Mac)."""
    import os

    env = dict(os.environ)
    env["FREESURFER_HOME"] = str(expand(home))
    env["FS_LICENSE"] = str(expand(license_path))
    setup = subprocess.run(
        [
            "bash",
            "-c",
            f"source {shlex.quote(env['FREESURFER_HOME'])}/SetUpFreeSurfer.sh "
            ">/dev/null 2>&1; env -0",
        ],
        capture_output=True,
        env=env,
        check=True,
    )
    for item in setup.stdout.split(b"\0"):
        if b"=" in item:
            key, value = item.decode().split("=", 1)
            env[key] = value
    return env


def crop_t1(t1_path: Path, out: Path) -> Path:
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        save_nifti(crop_head_top(load_nifti(t1_path)), out)
    return out


def watershed_subject(t1_crop: Path, subjects: Path, name: str, env: dict[str, str]) -> Path:
    """Conform -> N3 -> normalise -> mri_watershed, as in the M33 training harness."""
    subject = subjects / name
    if (subject / "bem" / "watershed" / f"{name}_outer_skin_surface").exists():
        return subject
    mri = subject / "mri"
    mri.mkdir(parents=True, exist_ok=True)
    with open(subject / "build.log", "w") as log:
        run: dict[str, Any] = {
            "env": env,
            "stdout": log,
            "stderr": subprocess.STDOUT,
            "check": True,
        }
        subprocess.run(
            ["mri_convert", "--conform", str(t1_crop.resolve()), str(mri / "orig.mgz")], **run
        )
        subprocess.run(
            [
                "mri_nu_correct.mni",
                "--i",
                str(mri / "orig.mgz"),
                "--o",
                str(mri / "nu.mgz"),
                "--n",
                "1",
            ],
            cwd=mri,
            **run,
        )
        subprocess.run(["mri_normalize", str(mri / "nu.mgz"), str(mri / "T1.mgz")], **run)
        code = (
            "import mne; mne.bem.make_watershed_bem("
            f"{name!r}, subjects_dir={str(subjects)!r}, overwrite=True, verbose='ERROR')"
        )
        subprocess.run(
            [sys.executable, "-c", code], **{**run, "env": {**env, "SUBJECTS_DIR": str(subjects)}}
        )
    return subject


def synthseg(command: str, image: Path, out_dir: Path) -> Path:
    out = out_dir / "synthseg.nii.gz"
    if out.exists():
        return out
    out_dir.mkdir(parents=True, exist_ok=True)
    argv = [
        a.format(input=image.resolve(), output=out.resolve())
        for a in shlex.split(str(expand(command.split(" ", 1)[0])) + " " + command.split(" ", 1)[1])
    ]
    subprocess.run(argv, check=True)
    return out


# --------------------------------------------------------------------------- features / model


def calibrated_watershed(subject_dir: Path, name: str) -> dict[str, Mesh]:
    return {b: offset_mesh(m, OFFSETS_MM[b]) for b, m in load_watershed(subject_dir, name).items()}


def _profile(volume: Any, like: Volume, xyz: Any, normals: Any, mm: Any) -> Any:
    t = np.asarray(mm) / 1000.0
    pts = (xyz[:, None, :] + t[None, :, None] * normals[:, None, :]).reshape(-1, 3)
    return _sample(volume, like, pts).reshape(len(xyz), len(t))


def ring_curvature(xyz: Any, faces: Any, normals: Any, rings: int) -> Any:
    """Outward bulge of each vertex over its k-ring mean (mm); same as the training script."""
    n = len(xyz)
    edges = np.vstack([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]])
    edges = np.vstack([edges, edges[:, ::-1]])
    deg = np.bincount(edges[:, 0], minlength=n).astype(float)
    avg = xyz.copy()
    for _ in range(rings):
        avg = (
            np.stack(
                [
                    np.bincount(edges[:, 0], weights=avg[edges[:, 1], k], minlength=n)
                    for k in range(3)
                ],
                axis=1,
            )
            / np.maximum(deg, 1)[:, None]
        )
    return np.sum((xyz - avg) * normals, axis=1) * 1000.0


def extra_features(meshes: dict[str, Mesh], t1: Volume, synth_native: Volume) -> Any:
    """The 'rich' MRI-only features (scripts/dev_m33_skull_features2.py), column for column."""
    inner = meshes["inner_skull"]
    xyz, faces = inner.vertices.xyz, np.asarray(inner.faces)
    normals = outward_normals(inner)
    data = t1.array(np.float32)
    labels = synth_native.array()
    wm = t1_scale(t1, synth_native)
    csf_mask = np.isin(labels, CSF_LABELS)
    csf = float(np.median(data[csf_mask])) if csf_mask.any() else 0.0
    span = wm - csf if abs(wm - csf) > 1e-6 else wm
    spacing = t1.spacing_m * 1000
    tissue = signed_distance_mm((labels > 0) & (labels != 24), spacing).astype(np.float32)
    extracsf = signed_distance_mm(labels == 24, spacing).astype(np.float32)
    superior = xyz[:, 2] - xyz[:, 2].mean()
    trees = {b: cKDTree(meshes[b].vertices.xyz) for b in ("outer_skull", "outer_scalp")}
    return np.hstack(
        [
            _profile(data, t1, xyz, normals, LONG_MM) / wm,
            (_profile(data, t1, xyz, normals, PROFILE_MM) - csf) / span,
            _profile(tissue, t1, xyz, normals, COARSE_MM),
            _profile(extracsf, t1, xyz, normals, COARSE_MM),
            ring_curvature(xyz, faces, normals, 1)[:, None],
            ring_curvature(xyz, faces, normals, 3)[:, None],
            trees["outer_skull"].query(xyz)[0][:, None] * 1000.0,
            trees["outer_scalp"].query(xyz)[0][:, None] * 1000.0,
            superior[:, None] * 1000.0,
        ]
    ).astype(np.float32)


def casenorm(x: Any) -> Any:
    x = np.array(x, dtype=np.float32, copy=True)
    block = x[:, PROFILE_COLS]
    med = np.median(block, axis=0)
    iqr = np.subtract(*np.percentile(block, [75, 25], axis=0))
    x[:, PROFILE_COLS] = (block - med) / np.maximum(iqr, 1e-3)
    return x


def design(x: Any, x2: Any, prior: Any, variant: frozenset[str] = IMPROVED_VARIANT) -> Any:
    """Feature matrix for every vertex (scripts/dev_m33_skull_improve.py ``design``)."""
    out = casenorm(x) if "casenorm" in variant else np.asarray(x, dtype=np.float32)
    if "location" in variant and prior is not None and len(prior) == len(out):
        out = np.hstack([out, np.asarray(prior, dtype=np.float32)])
    if "rich" in variant:
        out = np.hstack([out, np.asarray(x2, dtype=np.float32)])
    return out


def predict_folds(x: Any, x2: Any, folds: list[dict[str, Any]]) -> Any:
    """Per-fold cascade predictions (n_folds, n_vertices) of the outside-distance in mm."""
    predictions = []
    for fold in folds:
        matrix = design(x, x2, fold.get("prior"))
        stage1 = fold["stage1"].predict(matrix)
        predictions.append(fold["stage2"].predict(np.hstack([matrix, stage1[:, None]])))
    return np.asarray(predictions)


def load_models(paths: tuple[str, ...]) -> list[Any]:
    # These pickles are the project's own trained models (reports/milestone33/...), never
    # downloaded files.
    return [pickle.loads(expand(p).read_bytes()) for p in paths if expand(p).exists()]


# --------------------------------------------------------------------------- geometry


def ico_map(source_grade: int, dest_grade: int) -> Any:
    """Indices of a grade-``dest`` icosahedron's vertices inside a grade-``source`` one."""
    from mne.bem import _get_ico_map
    from mne.surface import _get_ico_surface

    return np.asarray(
        _get_ico_map(_get_ico_surface(source_grade), _get_ico_surface(dest_grade)), dtype=int
    )


def ico_faces(grade: int) -> Any:
    from mne.surface import _get_ico_surface

    return np.asarray(_get_ico_surface(grade)["tris"], dtype=np.int64)


def ico_grade(n_vertices: int) -> int:
    grade = int(round(np.log((n_vertices - 2) / 10) / np.log(4)))
    if 10 * 4**grade + 2 != n_vertices:
        raise ValueError(f"{n_vertices} vertices is not a subdivided icosahedron")
    return grade


def downsample(rr: Any, tris: Any, grade: int) -> tuple[Any, Any]:
    """Keep a subdivided-icosahedron surface's coarser-grade vertices (MNE ``ico=`` logic)."""
    source = ico_grade(len(rr))
    if not np.array_equal(np.asarray(tris), ico_faces(source)):
        raise ValueError("Surface triangles are not in icosahedron order; cannot downsample")
    if grade == source:
        return np.asarray(rr), np.asarray(tris)
    return np.asarray(rr)[ico_map(source, grade)], ico_faces(grade)


def vertex_normals(rr: Any, tris: Any) -> Any:
    tri = rr[tris]
    face = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    normals = np.zeros_like(rr)
    for i in range(3):
        np.add.at(normals, tris[:, i], face)
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-30)
    if float(np.mean(np.sum(normals * (rr - rr.mean(axis=0)), axis=1))) < 0:
        normals = -normals
    return normals


def signed_distance_to(points: Any, rr: Any, tris: Any) -> Any:
    """Approximate signed distance (m) from points to a closed surface: + outside, - inside.

    Nearest-vertex distance with the sign of the outward vertex normal. Accurate where surfaces
    are smooth and the meshes are dense relative to the gap, which holds for nested head layers.
    """
    normals = vertex_normals(rr, tris)
    distance, index = cKDTree(rr).query(points)
    sign = np.sign(np.sum((points - rr[index]) * normals[index], axis=1))
    sign[sign == 0] = 1.0
    return distance * sign


def outside_surface(points: Any, rr: Any, tris: Any) -> Any:
    """Exact test (total solid angle, as MNE's BEM check): True where a point is not inside."""
    from mne._surface_numba import _get_solids  # same routine as mne.bem._assert_inside

    rr = np.asarray(rr, dtype=float)
    points = np.asarray(points, dtype=float)
    # A point deeper inside than the longest edge cannot be outside (a flat face sags less
    # than its edge length below its vertices), so only the rest needs the exact test.
    corners = rr[tris]
    longest = float(np.max(np.linalg.norm(corners - np.roll(corners, 1, axis=1), axis=2)))
    candidates = signed_distance_to(points, rr, tris) > -longest
    out = np.zeros(len(points), dtype=bool)
    if candidates.any():
        total = _get_solids(corners, points[candidates])
        out[candidates] = np.abs(total / (2 * np.pi) - 1.0) > 1e-5
    return out


def smooth_values(tris: Any, values: Any, iterations: int) -> Any:
    n = len(values)
    edges = np.vstack([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]])
    edges = np.vstack([edges, edges[:, ::-1]])
    degree = np.bincount(edges[:, 0], minlength=n).astype(float)
    v = np.asarray(values, dtype=float).copy()
    for _ in range(iterations):
        total = np.bincount(edges[:, 0], weights=v[edges[:, 1]], minlength=n)
        v = 0.5 * v + 0.5 * total / np.maximum(degree, 1)
    return v


def enforce_nesting(
    surfaces: dict[str, Any],
    tris: dict[str, Any],
    *,
    inner_gap_mm: float,
    outer_gap_mm: float,
    iterations: int = 20,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Pull inner layers inward until each is at least ``gap`` inside the next one out.

    Only inner layers move (outer skull toward the scalp first, then inner skull toward the
    outer skull); the scalp, which electrodes sit on, is never changed.
    """
    out = {k: np.array(v, dtype=float, copy=True) for k, v in surfaces.items()}
    receipt: dict[str, Any] = {}
    for moving, fixed, gap_mm in (
        ("outer_skull", "outer_scalp", outer_gap_mm),
        ("inner_skull", "outer_skull", inner_gap_mm),
    ):
        gap = gap_mm / 1000.0
        initial = signed_distance_to(out[moving], out[fixed], tris[fixed])
        moved = np.zeros(len(out[moving]))
        for _ in range(iterations):
            sd = signed_distance_to(out[moving], out[fixed], tris[fixed])
            violation = sd + gap  # > 0 where the moving vertex is not gap inside
            if not np.any(violation > 1e-6):
                break
            push = np.clip(violation, 0, None) * 1.1 + np.where(violation > 0, 1e-5, 0)
            push = np.maximum(push, smooth_values(tris[moving], push, 2))
            out[moving] -= vertex_normals(out[moving], tris[moving]) * push[:, None]
            moved += push
        # The nearest-vertex distance can call a vertex inside where the surfaces cross between
        # vertices. Check with MNE's exact solid-angle test (the one make_bem uses) and push
        # any vertex still outside inward by its distance plus the gap.
        exact_fixes = 0
        for _ in range(iterations):
            outside = outside_surface(out[moving], out[fixed], tris[fixed])
            if not outside.any():
                break
            exact_fixes += int(outside.sum())
            dist = np.abs(signed_distance_to(out[moving], out[fixed], tris[fixed]))
            push = np.where(outside, dist + gap, 0.0)
            push = np.maximum(push, smooth_values(tris[moving], push, 2))
            out[moving] -= vertex_normals(out[moving], tris[moving]) * push[:, None]
            moved += push
        final = signed_distance_to(out[moving], out[fixed], tris[fixed])
        receipt[moving] = {
            "vertices_fixed_by_exact_check": exact_fixes,
            "vertices_outside_after_exact_check": int(
                outside_surface(out[moving], out[fixed], tris[fixed]).sum()
            ),
            "relative_to": fixed,
            "required_gap_mm": gap_mm,
            "vertices_violating_before": int(np.sum(initial > -gap)),
            "vertices_violating_after": int(np.sum(final > -gap + 1e-6)),
            "max_inward_move_mm": float(np.max(moved) * 1000),
            "mean_inward_move_mm": float(moved.mean() * 1000),
            "min_gap_after_mm": float(-final.max() * 1000),
        }
    return out, receipt


def scanner_to_surface_ras(meshes: dict[str, Mesh], recon_t1_mgz: Path) -> dict[str, Any]:
    """Scanner-RAS metres (Soma meshes) -> FreeSurfer surface-RAS metres of the recon-all T1."""
    to_tkr = np.linalg.inv(tkr_to_scanner(recon_t1_mgz))
    out = {}
    for name, mesh in meshes.items():
        mm = mesh.vertices.xyz * 1000.0
        out[name] = ((np.c_[mm, np.ones(len(mm))] @ to_tkr.T)[:, :3]) / 1000.0
    return out


# --------------------------------------------------------------------------- BEM


def make_bem(
    surfaces: dict[str, Any],
    tris: dict[str, Any],
    conductivities: tuple[float, float, float],
) -> Any:
    """3-layer MNE BEM solution from MRI-frame surfaces (metres), outer to inner."""
    import mne
    from mne.bem import _surfaces_to_bem

    surfs = [
        {
            "rr": np.asarray(surfaces[b]) * 1000.0,
            "tris": tris[b],
            "coord_frame": 5,
            "id": MNE_IDS[b],
        }
        for b in ("outer_scalp", "outer_skull", "inner_skull")
    ]
    model = _surfaces_to_bem(
        surfs,
        [MNE_IDS[b] for b in ("outer_scalp", "outer_skull", "inner_skull")],
        list(conductivities),
        ico=None,
    )
    return mne.make_bem_solution(model, solver="mne", verbose="ERROR")


def write_freesurfer_surfaces(surfaces: dict[str, Any], tris: dict[str, Any], folder: Path) -> None:
    """Write tkr-RAS surfaces (mm) so FreeSurfer / MNE / Slicer tools can read them."""
    folder.mkdir(parents=True, exist_ok=True)
    names = {
        "inner_skull": "inner_skull.surf",
        "outer_skull": "outer_skull.surf",
        "outer_scalp": "outer_skin.surf",
    }
    for name, rr in surfaces.items():
        write_geometry(str(folder / names[name]), rr * 1000.0, np.asarray(tris[name]))


# --------------------------------------------------------------------------- orchestration


@dataclass(frozen=True)
class HeadModel:
    """BEM-resolution (ico) surfaces in the recon-all MRI frame, metres."""

    surfaces: dict[str, Any]
    tris: dict[str, Any]
    inner_vertex_disagreement_mm: Any  # fold spread at BEM resolution (zeros without folds)
    receipt: dict[str, Any]

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        arrays = {f"rr_{k}": v for k, v in self.surfaces.items()}
        arrays.update({f"tris_{k}": v for k, v in self.tris.items()})
        np.savez_compressed(path, disagreement=self.inner_vertex_disagreement_mm, **arrays)
        path.with_suffix(".json").write_text(json.dumps(self.receipt, indent=2, default=str))

    @classmethod
    def load(cls, path: Path) -> "HeadModel":
        d = np.load(path)
        return cls(
            {b: d[f"rr_{b}"] for b in BOUNDARIES},
            {b: d[f"tris_{b}"] for b in BOUNDARIES},
            d["disagreement"],
            json.loads(path.with_suffix(".json").read_text()),
        )


def mesh_volume_ml(mesh: Mesh) -> float:
    t = mesh.vertices.xyz[np.asarray(mesh.faces)] * 1000
    return float(abs(np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2])).sum()) / 6000)


def scanner_surfaces(config: SourceMapConfig) -> tuple[dict[str, Mesh], Any, Any, dict[str, Any]]:
    """Soma surfaces in scanner RAS (needs no recon-all): meshes, prediction, disagreement.

    Cached in ``headmodel/scanner-surfaces.npz`` so the long FreeSurfer/SynthSeg part runs once.
    """
    out = config.out / "headmodel"
    cached = out / "scanner-surfaces.npz"
    if cached.exists():
        d = np.load(cached)
        meshes = {
            b: Mesh(Points(d[f"rr_{b}"], Frame.RAS), d[f"faces_{b}"], {"name": b})
            for b in BOUNDARIES
        }
        model = json.loads(cached.with_suffix(".json").read_text())
        return meshes, d["prediction"], d["disagreement"], model
    env = freesurfer_env(config.skull.freesurfer_home, config.skull.fs_license)
    name = f"{config.subject}-soma"
    crop = crop_t1(config.t1, out / "crop" / "t1-crop.nii.gz")
    subject_dir = watershed_subject(crop, out / "watershed", name, env)
    meshes = calibrated_watershed(subject_dir, name)
    t1 = load_nifti(crop)
    labels, _ = to_native_grid(
        load_synthseg(synthseg(config.skull.synthseg_command, crop, out / "synthseg")), t1
    )
    x = features(meshes["inner_skull"], t1, labels)
    folds = load_models(config.skull.fold_models)
    disagreement = np.zeros(len(x))
    if folds:
        x2 = extra_features(meshes, t1, labels)
        per_fold = predict_folds(x, x2, folds)
        prediction = per_fold.mean(axis=0)
        disagreement = np.asarray(
            smooth_on_mesh(meshes["inner_skull"], per_fold.std(axis=0), 5), dtype=float
        )
        model = {
            "kind": "improved fold ensemble (combo_rich + cascade)",
            "folds": len(folds),
            "parameters": {"smoothing_iterations": 5, "max_correction_mm": 12.0},
        }
        meshes["inner_skull"] = apply_correction(meshes["inner_skull"], prediction, IMPROVED_REFINE)
    elif config.skull.fallback_model and expand(config.skull.fallback_model).exists():
        fallback = load_models((config.skull.fallback_model,))[0]
        prediction = fallback.predict(x)
        model = {
            "kind": "v3.2 final (base features)",
            "parameters": {"smoothing_iterations": 10, "max_correction_mm": 6.0},
        }
        meshes["inner_skull"] = apply_correction(meshes["inner_skull"], prediction)
    else:
        prediction = np.zeros(len(x))
        model = {"kind": "none: calibrated watershed only (no trained model found)"}
    out.mkdir(parents=True, exist_ok=True)
    arrays: dict[str, Any] = {"prediction": prediction, "disagreement": disagreement}
    arrays.update({f"rr_{b}": meshes[b].vertices.xyz for b in BOUNDARIES})
    arrays.update({f"faces_{b}": np.asarray(meshes[b].faces) for b in BOUNDARIES})
    np.savez_compressed(cached, **arrays)
    icv_ml = float((labels.array() > 0).sum() * np.prod(t1.spacing_m * 1000) / 1000)
    model = {
        **model,
        "watershed_subject": str(subject_dir),
        "t1_crop": str(crop),
        # MRI-only QC of the M33 v2 protocol: inner-skull volume / SynthSeg intracranial volume
        # should fall in 0.80-1.80 for the watershed to be trusted.
        "qc_inner_volume_over_synthseg_icv": mesh_volume_ml(meshes["inner_skull"]) / icv_ml,
    }
    cached.with_suffix(".json").write_text(json.dumps(model, indent=2))
    return meshes, prediction, disagreement, model


def build_head_model(config: SourceMapConfig) -> HeadModel:
    """Run (or resume) the whole Soma head-model stage for ``config.subject``."""
    out = config.out / "headmodel"
    cached = out / "headmodel.npz"
    if cached.exists():
        return HeadModel.load(cached)
    meshes, prediction, disagreement, model = scanner_surfaces(config)
    recon_t1 = config.fs_subjects / config.subject / "mri" / "T1.mgz"
    surfaces_full = scanner_to_surface_ras(meshes, recon_t1)
    surfaces, tris = {}, {}
    for b in BOUNDARIES:
        surfaces[b], tris[b] = downsample(surfaces_full[b], meshes[b].faces, config.bem.ico)
    keep = ico_map(ico_grade(len(disagreement)), config.bem.ico)
    disagreement_bem = disagreement[keep] if len(keep) < len(disagreement) else disagreement
    surfaces, nesting = enforce_nesting(
        surfaces,
        tris,
        inner_gap_mm=config.skull.inner_outer_gap_mm,
        outer_gap_mm=config.skull.outer_scalp_gap_mm,
    )
    write_freesurfer_surfaces(surfaces, tris, out / "bem-surfaces")
    receipt = {
        "subject": config.subject,
        "method": "Soma M33: calibrated watershed + learned inner skull, nested BEM surfaces",
        "readiness": READINESS,
        "readiness_reason": "independent CERMEP test pending; development inner skull 1.35 mm, "
        "sealed v2 outer skull 1.58 mm and scalp 1.13 mm",
        "offsets_mm": OFFSETS_MM,
        "inner_skull_model": model,
        "inner_correction_mm": {
            "mean": float(np.mean(prediction)),
            "mean_abs": float(np.mean(np.abs(prediction))),
            "p95_abs": float(np.percentile(np.abs(prediction), 95)),
        },
        "fold_disagreement_mm": {
            "mean": float(disagreement.mean()),
            "p95": float(np.percentile(disagreement, 95)),
        },
        "bem_ico": config.bem.ico,
        "nesting": nesting,
        "frame": "FreeSurfer surface RAS of recon-all T1.mgz (MNE 'mri' frame), metres",
    }
    model_out = HeadModel(surfaces, tris, disagreement_bem, receipt)
    model_out.save(cached)
    return model_out


def scalp_points(head: HeadModel) -> Points:
    return Points(head.surfaces["outer_scalp"], Frame.MRI)


def recon_volume_shape(recon_t1_mgz: Path) -> tuple[int, ...]:
    return tuple(nib.load(recon_t1_mgz).shape)  # type: ignore[attr-defined]


def subdivide(rr: Any, tris: Any) -> tuple[Any, Any]:
    """One midpoint subdivision (4x triangles); no projection, so the surface is unchanged."""
    rr, tris = np.asarray(rr, float), np.asarray(tris, np.int64)
    edges = np.sort(np.vstack([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]]), axis=1)
    unique, inverse = np.unique(edges, axis=0, return_inverse=True)
    mids = len(rr) + inverse.reshape(3, -1).T  # (n_tri, 3): midpoints of edges 01, 12, 20
    new_rr = np.vstack([rr, rr[unique].mean(axis=1)])
    a, b, c = tris.T
    ab, bc, ca = mids.T
    new_tris = np.vstack([np.c_[a, ab, ca], np.c_[ab, b, bc], np.c_[ca, bc, c], np.c_[ab, bc, ca]])
    return new_rr, new_tris


def dense_scalp_mri(config: SourceMapConfig, times: int = 2) -> Any:
    """Full-resolution (ico-5) Soma scalp in the recon-all MRI frame, subdivided for ICP.

    The scalp is never moved by nesting, so this is the same surface as the BEM scalp at
    ~1 mm vertex spacing: nearest-vertex distances then approximate point-to-surface ones.
    """
    meshes, _, _, _ = scanner_surfaces(config)
    recon_t1 = config.fs_subjects / config.subject / "mri" / "T1.mgz"
    rr = scanner_to_surface_ras({"outer_scalp": meshes["outer_scalp"]}, recon_t1)["outer_scalp"]
    tris = np.asarray(meshes["outer_scalp"].faces)
    for _ in range(times):
        rr, tris = subdivide(rr, tris)
    return rr


def shift_surface(
    head: HeadModel, name: str, shift_mm: float, *, inner_gap_mm: float, outer_gap_mm: float
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Move one BEM surface along its outward normal (mm) and re-nest the layers.

    Moving the outer skull inward pushes the inner skull in too wherever the bone would
    become thinner than ``inner_gap_mm``.
    """
    surfaces = {k: np.array(v, copy=True) for k, v in head.surfaces.items()}
    rr, tris = surfaces[name], head.tris[name]
    surfaces[name] = rr + vertex_normals(rr, tris) * (shift_mm / 1000.0)
    return enforce_nesting(
        surfaces, head.tris, inner_gap_mm=inner_gap_mm, outer_gap_mm=outer_gap_mm
    )


__all__ = [
    "BOUNDARIES",
    "IMPROVED_VARIANT",
    "OFFSETS_MM",
    "HeadModel",
    "build_head_model",
    "casenorm",
    "design",
    "downsample",
    "enforce_nesting",
    "extra_features",
    "ico_grade",
    "ico_map",
    "make_bem",
    "predict_folds",
    "signed_distance_to",
    "shift_surface",
    "subdivide",
    "smooth_values",
    "vertex_normals",
]
