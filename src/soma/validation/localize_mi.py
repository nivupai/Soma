"""Source-localization error against ground truth: the Localize-MI dataset.

Localize-MI (Mikulan et al. 2020, Sci Data 7:127, doi:10.12751/g-node.1cc1ae, CC BY-NC-SA 4.0)
holds 61 sessions of 256-channel EEG recorded while a pair of adjacent intracerebral contacts
delivered single pulses, in 7 people. The contacts' MRI positions are known, so the distance
from an EEG source estimate to the midpoint of the pair is a real localization error.

For every session this module averages the epochs, takes the stimulation-artifact peak (largest
global field power within 2 ms of the pulse) and localizes that one time point with

* a single free equivalent current dipole, and
* MNE / dSPM / eLORETA peaks on a regular volume grid (and on the dataset's cortical source
  space where the head model is in the person's own anatomy),

under three head models: Soma's (from the defaced T1), the dataset's own BEM surfaces (from
the original MRI) and an fsaverage template warped to the digitized electrodes only.

Two things about the paper's headline 5.4 mm: it is the best of 4,800 inverse settings per
session *chosen with the true location*, and the peak was searched only in the stimulated
hemisphere. Here the main numbers use one fixed setting and no knowledge of the answer; an
oracle search over a smaller grid is reported separately, as ``oracle`` (maximum over the whole
window) and ``oracle-at-peak`` (added after sub-02: at one site the window maximum fell on the
switch between the two pulse phases and gave 71 mm instead of 19 mm).

Sensor noise model: the artifact is 10-1000 times the averaged EEG noise, so the misfit comes
from the head model, not from noise. Whitening with the pre-stimulus covariance (as the paper
does) then magnifies low-noise sensor patterns where the head model is least accurate, and one
dipole explains only ~60 % of the whitened field against 90-97 % of the plain field. The main
results therefore weight all channels equally (``EQUAL``); ``@whitened`` results keep the
pre-stimulus covariance. This was decided on goodness of fit in sub-01 and sub-04, after their
first (whitened) errors had been seen.

Files: the DOI archive has the same electrode file for all seven people. The authors corrected
it in their own repository (commit d7a123d), so files under ``corrected`` win over the archive.

Not a clinical tool; the skull model's readiness label stays NOT_READY.
"""

import csv
import json
import re
import time
import traceback
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import nibabel as nib
import numpy as np

from soma.sourcemap.config import SkullConfig, SourceMapConfig, UncertaintyConfig, expand
from soma.sourcemap.coreg import apply, rigid_fit, to_mne_trans
from soma.sourcemap.headmodel import (
    BOUNDARIES,
    MNE_IDS,
    HeadModel,
    downsample,
    enforce_nesting,
    ico_grade,
    ico_map,
    make_bem,
    scanner_surfaces,
    signed_distance_to,
    subdivide,
    vertex_normals,
)
from soma.sourcemap.pipeline import MAX_DRAW_ATTEMPTS
from soma.sourcemap.uncertainty import error_scales_mm, perturb

TASK = "seegstim"
SFREQ, TMIN = 8000.0, -0.25  # dataset loader of the authors (fx_bids.load_bids)
MODELS = ("soma", "dataset", "template")
METHODS = ("MNE", "dSPM", "eLORETA")
EQUAL, WHITENED = "equal", "whitened"
LOCK_YIELD_S = 40.0
DRAW_BLOCK = 5  # Monte Carlo draws per turn with the heavy-job lock
GIFTI = {"inner_skull": "inner_skull", "outer_skull": "outer_skull", "outer_scalp": "outer_skin"}


@dataclass(frozen=True)
class LocalizeConfig:
    root: str = "/Volumes/YOTUO/soma-data/localize-mi/dataset"
    corrected: str = "/Volumes/YOTUO/soma-data/localize-mi/corrected-d7a123d"
    output: str = "/Volumes/YOTUO/soma-data/localize-mi/soma-results"
    fsaverage: str = "${SOMA_CHECKOUT}/data/anatomy/fsaverage"
    lock_dir: str = "/Volumes/YOTUO/soma-data/locks/heavy-job.lock"
    skull: SkullConfig = field(
        default_factory=lambda: SkullConfig(
            fold_models=tuple(
                f"${{SOMA_CHECKOUT}}/reports/milestone33/skull-improve/models/ideas-fold-{f}.pkl"
                for f in "ABC"
            )
        )
    )
    conductivities: tuple[float, float, float] = (0.3, 0.006, 0.3)  # scalp, skull, brain S/m
    bem_ico: int = 4
    peak_window_s: float = 0.002
    noise_window_s: tuple[float, float] = (-0.25, -0.05)
    noise_decimate: int = 4
    grid_mm: float = 5.0
    mindist_mm: float = 5.0
    snr: float = 3.0
    depth: float = 0.8
    surface_loose: float = 0.2
    oracle_loose: tuple[float, ...] = (0.2, 0.6, 1.0)
    oracle_depth: tuple[float, ...] = (0.2, 0.5, 0.8)
    oracle_snr: tuple[float, ...] = (1.0, 2.0, 3.0, 4.0)
    uncertainty: UncertaintyConfig = field(default_factory=UncertaintyConfig)


@dataclass(frozen=True)
class _SomaInput(SourceMapConfig):
    """Source-map config whose T1 is the dataset's defaced scan (no session folder)."""

    @property
    def t1(self) -> Path:
        return self.bids / self.subject / "anat" / f"{self.subject}_T1w.nii"


def log(message: str) -> None:
    print(f"[localize-mi {time.strftime('%H:%M:%S')}] {message}", flush=True)


# ------------------------------------------------------------------------------- dataset files


def find(cfg: LocalizeConfig, relative: str) -> Path:
    """A dataset file, preferring the authors' corrected copy."""
    for base in (cfg.corrected, cfg.root):
        path = expand(base) / relative
        if path.exists():
            return path
    raise FileNotFoundError(relative)


def read_tsv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def subjects(cfg: LocalizeConfig) -> list[str]:
    return sorted(p.name for p in (expand(cfg.root) / "derivatives" / "epochs").glob("sub-*"))


def runs(cfg: LocalizeConfig, subject: str) -> list[str]:
    folder = expand(cfg.root) / "derivatives" / "epochs" / subject / "eeg"
    found = (re.search(r"_(run-\d+)_epochs\.npy$", p.name) for p in folder.glob(f"{subject}_*"))
    return sorted(m.group(1) for m in found if m)


def parse_stimulation(trial_type: str) -> tuple[tuple[str, str], float]:
    """``"X'14-15 0.3mA"`` -> (("X'14", "X'15"), 0.3)."""
    match = re.fullmatch(r"([A-Za-z]+'?)(\d+)-(\d+) ([\d.]+)mA", trial_type.strip())
    if not match:
        raise ValueError(f"Cannot read stimulation site from {trial_type!r}")
    shaft, a, b, current = match.groups()
    return (f"{shaft}{a}", f"{shaft}{b}"), float(current)


def native_to_surface_shift_mm(t1: Path) -> Any:
    """Scanner RAS minus FreeSurfer surface RAS (c_ras) of a conformed T1."""
    image: Any = nib.load(t1)
    affine = np.asarray(image.affine)
    if not np.allclose(np.linalg.norm(affine[:3, :3], axis=0), 1.0, atol=1e-3):
        raise ValueError(f"{t1.name} is not a conformed 1 mm volume")
    return (affine @ np.r_[np.asarray(image.shape[:3]) / 2.0, 1.0])[:3]


def contacts_mm(cfg: LocalizeConfig, subject: str, space: str) -> dict[str, Any]:
    name = f"{subject}_task-{TASK}_space-{space}_electrodes.tsv"
    rows = read_tsv(find(cfg, f"derivatives/epochs/{subject}/ieeg/{name}"))
    return {r["name"]: np.array([float(r[k]) for k in "xyz"]) * 1000.0 for r in rows}


@dataclass
class Anatomy:
    """What is fixed per person. Positions are FreeSurfer surface RAS, metres.

    Surface RAS is native scanner RAS minus a constant shift, so distances are identical.
    """

    subject: str
    head_to_mri: Any
    contacts: dict[str, Any]
    shift_mm: Any
    receipt: dict[str, Any]


def load_anatomy(cfg: LocalizeConfig, subject: str) -> tuple[Anatomy, Any]:
    """Anatomy plus the dataset's forward model (its source space and head-MRI transform)."""
    import mne

    fwd_path = find(cfg, f"derivatives/sourcemodelling/{subject}/fwd/{subject}_fwd.fif")
    fwd = mne.read_forward_solution(fwd_path, verbose="ERROR")
    trans = fwd["mri_head_t"]
    matrix = trans["trans"] if trans["to"] == 5 else np.linalg.inv(trans["trans"])
    shift = native_to_surface_shift_mm(find(cfg, f"{subject}/anat/{subject}_T1w.nii"))
    native = contacts_mm(cfg, subject, "T1w")
    surface = contacts_mm(cfg, subject, "surface")
    disagreement = max(float(np.linalg.norm(native[n] - shift - surface[n])) for n in native)
    if disagreement > 0.1:
        raise ValueError(f"{subject}: T1 header and contact files disagree by {disagreement} mm")
    anatomy = Anatomy(
        subject,
        matrix,
        {n: (v - shift) / 1000.0 for n, v in native.items()},
        shift,
        {"contact_frame_disagreement_mm": disagreement, "forward": str(fwd_path)},
    )
    return anatomy, fwd


def make_info(cfg: LocalizeConfig, subject: str) -> Any:
    """EEG info with this person's digitized electrodes, in the dataset's own head frame."""
    import mne

    base = f"derivatives/epochs/{subject}/eeg/{subject}_task-{TASK}"
    rows = read_tsv(find(cfg, f"{base}_electrodes.tsv"))
    marks = json.loads(find(cfg, f"{base}_coordsystem.json").read_text())
    fid = marks["AnatomicalLandmarkCoordinates"]
    names = [r["name"] for r in rows]
    montage = mne.channels.make_dig_montage(
        {r["name"]: np.array([float(r[k]) for k in "xyz"]) for r in rows},
        nasion=fid["NAS"],
        lpa=fid["LPA"],
        rpa=fid["RPA"],
        coord_frame="head",
    )
    info = mne.create_info(names, SFREQ, "eeg")
    info.set_montage(montage)
    return info


@dataclass
class Session:
    run: str
    site: tuple[str, str]
    current_mA: float
    evoked: Any  # average-referenced, +/- peak window
    peak: Any  # the single artifact-peak sample
    noise_cov: Any
    receipt: dict[str, Any]


def peak_sample(data: Any) -> int:
    """Sample with the largest global field power (spatial SD over channels)."""
    return int(np.argmax(np.asarray(data).std(axis=0)))


def load_session(cfg: LocalizeConfig, subject: str, run: str, info: Any) -> Session:
    import mne

    base = f"derivatives/epochs/{subject}/eeg/{subject}_task-{TASK}_{run}"
    channels = read_tsv(find(cfg, f"{base}_channels.tsv"))
    trials = read_tsv(find(cfg, f"{base}_epochs.tsv"))
    kinds = {t["trial_type"] for t in trials}
    if len(kinds) != 1:
        raise ValueError(f"{subject} {run}: mixed stimulation sites {kinds}")
    site, current = parse_stimulation(kinds.pop())
    if [c["name"] for c in channels] != info.ch_names:
        raise ValueError(f"{subject} {run}: channel order differs from the electrode file")
    info = info.copy()
    info["bads"] = [c["name"] for c in channels if c["status"] == "bad"]
    data = np.load(find(cfg, f"{base}_epochs.npy"))  # plain float array (no pickles)
    epochs = mne.EpochsArray(data, info, tmin=TMIN, verbose="ERROR")
    epochs.set_eeg_reference("average", projection=True, verbose="ERROR")
    epochs.apply_proj(verbose="ERROR")
    quiet = epochs.copy().crop(*cfg.noise_window_s).decimate(cfg.noise_decimate, verbose="ERROR")
    cov = mne.compute_covariance(quiet, method="shrunk", rank="info", verbose="ERROR")
    evoked = epochs.average().crop(-cfg.peak_window_s, cfg.peak_window_s)
    good = mne.pick_types(evoked.info, eeg=True, exclude="bads")
    index = peak_sample(evoked.data[good])
    at = float(evoked.times[index])
    peak = evoked.copy().crop(at, at)
    noise = float(np.sqrt(np.mean(np.diag(cov.data)) / evoked.nave))
    receipt = {
        "n_epochs": len(data),
        "n_good_channels": len(good),
        "peak_time_ms": at * 1000,
        "peak_gfp_uV": float(evoked.data[good, index].std() * 1e6),
        "peak_snr": float(evoked.data[good, index].std() / noise),
    }
    return Session(run, site, current, evoked, peak, cov, receipt)


# ------------------------------------------------------------------------------- head models


@dataclass
class HeadSurfaces:
    """Three nested BEM surfaces in the person's surface-RAS frame (metres)."""

    name: str
    surfaces: dict[str, Any]
    tris: dict[str, Any]
    receipt: dict[str, Any]
    disagreement: Any = None

    def head_model(self) -> HeadModel:
        n = len(self.surfaces["inner_skull"])
        spread = np.zeros(n) if self.disagreement is None else self.disagreement
        return HeadModel(self.surfaces, self.tris, spread, self.receipt)


def nest(name: str, full: dict[str, Any], tris: dict[str, Any], cfg: LocalizeConfig) -> Any:
    rr, tt = {}, {}
    for b in BOUNDARIES:
        rr[b], tt[b] = downsample(full[b], tris[b], cfg.bem_ico)
    rr, receipt = enforce_nesting(
        rr,
        tt,
        inner_gap_mm=cfg.skull.inner_outer_gap_mm,
        outer_gap_mm=cfg.skull.outer_scalp_gap_mm,
    )
    return HeadSurfaces(name, rr, tt, {"nesting": receipt})


def dataset_surfaces(cfg: LocalizeConfig, subject: str) -> HeadSurfaces:
    """The authors' watershed surfaces from the original (not defaced) MRI."""
    rr, tris = {}, {}
    for b, stem in GIFTI.items():
        path = find(cfg, f"derivatives/sourcemodelling/{subject}/anat/{subject}_{stem}.surf.gii")
        image: Any = nib.load(path)
        rr[b] = np.asarray(image.darrays[0].data, dtype=float) / 1000.0
        tris[b] = np.asarray(image.darrays[1].data, dtype=np.int64)
    out: HeadSurfaces = nest("dataset", rr, tris, cfg)
    return out


def soma_surfaces(cfg: LocalizeConfig, subject: str, shift_mm: Any) -> HeadSurfaces:
    """Soma's M33 skull and scalp from the defaced T1 (long step, cached on disk)."""
    config = _SomaInput(
        subject=subject,
        bids_root=cfg.root,
        output=str(expand(cfg.output) / "soma-headmodel"),
        skull=cfg.skull,
    )
    meshes, _, disagreement, model = scanner_surfaces(config)
    full = {b: meshes[b].vertices.xyz - shift_mm / 1000.0 for b in BOUNDARIES}
    out: HeadSurfaces = nest("soma", full, {b: meshes[b].faces for b in BOUNDARIES}, cfg)
    out.disagreement = disagreement[ico_map(ico_grade(len(disagreement)), cfg.bem_ico)]
    out.receipt["inner_skull_model"] = model
    return out


def fit_template(
    points: Any, fiducials: Any, scalp: Any, template_fiducials: Any, *, fiducial_weight: float = 3
) -> tuple[Any, Any]:
    """Affine (rotation, shift, one scale per template axis) taking digitized points onto a
    template scalp. Uses no MRI of the person. Returns (4x4 head->template, distances in m)."""
    from scipy.optimize import least_squares
    from scipy.spatial import cKDTree
    from scipy.spatial.transform import Rotation

    start = rigid_fit(fiducials, template_fiducials, scale=True)
    size = float(np.cbrt(np.linalg.det(start[:3, :3])))
    x0 = np.r_[
        Rotation.from_matrix(start[:3, :3] / size).as_rotvec(),
        start[:3, 3] * 10,  # decimetres: similar step size to the angles
        np.full(3, np.log(size)),
    ]
    tree = cKDTree(scalp)

    def matrix(x: Any) -> Any:
        out = np.eye(4)
        out[:3, :3] = np.diag(np.exp(x[6:])) @ Rotation.from_rotvec(x[:3]).as_matrix()
        out[:3, 3] = x[3:6] / 10
        return out

    def residual(x: Any) -> Any:
        m = matrix(x)
        near = tree.query(apply(m, points))[0]
        fid = np.linalg.norm(apply(m, fiducials) - template_fiducials, axis=1)
        return np.r_[near, fid * np.sqrt(fiducial_weight)] * 1000

    fit = least_squares(residual, x0, loss="soft_l1", f_scale=5.0)
    best = matrix(fit.x)
    return best, tree.query(apply(best, points))[0]


def template_surfaces(cfg: LocalizeConfig, info: Any, head_to_mri: Any) -> HeadSurfaces:
    """fsaverage's BEM surfaces scaled to the digitized electrodes and landmarks."""
    import mne

    folder = expand(cfg.fsaverage) / "bem"
    surfs = mne.read_bem_surfaces(folder / "fsaverage-5120-5120-5120-bem.fif", verbose="ERROR")
    by_id = {int(s["id"]): s for s in surfs}
    rr = {b: np.asarray(by_id[MNE_IDS[b]]["rr"], dtype=float) for b in BOUNDARIES}
    tris = {b: np.asarray(by_id[MNE_IDS[b]]["tris"], dtype=np.int64) for b in BOUNDARIES}
    from soma.sourcemap.coreg import FIDUCIALS, head_points

    points = head_points(info)
    marks, _ = mne.io.read_fiducials(folder / "fsaverage-fiducials.fif", verbose="ERROR")
    order = {1: "LPA", 2: "NAS", 3: "RPA"}
    template_fid = {order[int(m["ident"])]: np.asarray(m["r"], float) for m in marks}
    dense = (rr["outer_scalp"], tris["outer_scalp"])
    for _ in range(2):  # ~2 mm vertex spacing, so nearest vertex is close to nearest surface
        dense = subdivide(*dense)
    to_template, distance = fit_template(
        points["eeg"],
        np.array([points["fiducials"][n] for n in FIDUCIALS]),
        dense[0],
        np.array([template_fid[n] for n in FIDUCIALS]),
    )
    to_native = np.asarray(head_to_mri) @ np.linalg.inv(to_template)
    out: HeadSurfaces = nest(
        "template", {b: apply(to_native, rr[b]) for b in BOUNDARIES}, tris, cfg
    )
    out.receipt["coregistration"] = {
        "uses": "digitized electrodes and landmarks only (no MRI of the person)",
        "scale_xyz": np.linalg.norm(to_template[:3, :3], axis=1).tolist(),
        "electrode_to_scalp_median_mm": float(np.median(distance) * 1000),
    }
    return out


def plane_distance(points: Any, rr: Any, tris: Any) -> Any:
    """Signed height (m, + outside) over the tangent plane at each point's nearest vertex."""
    from scipy.spatial import cKDTree

    nearest = cKDTree(rr).query(points)[1]
    return np.sum((points - rr[nearest]) * vertex_normals(rr, tris)[nearest], axis=1)


def electrode_distance_mm(head: HeadSurfaces, info: Any, head_to_mri: Any) -> dict[str, float]:
    """Digitized electrode height over this model's scalp (+ outside)."""
    points = apply(head_to_mri, np.array([c["loc"][:3] for c in info["chs"]]))
    d = plane_distance(points, head.surfaces["outer_scalp"], head.tris["outer_scalp"]) * 1000
    return {"median": float(np.median(d)), "p95_abs": float(np.percentile(abs(d), 95))}


# ------------------------------------------------------------------------------- localization


def volume_grid(head: HeadSurfaces, spacing_mm: float, mindist_mm: float) -> Any:
    """Regular lattice inside this model's own inner skull (no information about the site).

    The margin to the bone uses tangent planes; MNE's own ``mindist`` check measures to the
    nearest vertex, which lets points between vertices sit closer than asked.
    """
    rr, step = head.surfaces["inner_skull"], spacing_mm / 1000.0
    axes = [
        np.arange(np.floor(lo / step), np.ceil(hi / step) + 1) * step
        for lo, hi in zip(rr.min(axis=0), rr.max(axis=0), strict=True)
    ]
    points = np.stack(np.meshgrid(*axes, indexing="ij"), axis=-1).reshape(-1, 3)
    inside = signed_distance_to(points, rr, head.tris["inner_skull"]) < 0
    margin = plane_distance(points, rr, head.tris["inner_skull"]) < -mindist_mm / 1000.0
    return points[inside & margin]


def volume_source_space(points: Any) -> Any:
    import mne

    normals = np.tile([0.0, 0.0, 1.0], (len(points), 1))
    return mne.setup_volume_source_space(pos={"rr": points, "nn": normals}, verbose="ERROR")


def dataset_source_space(fwd: Any, head_to_mri: Any) -> Any:
    """The authors' cortical sources (4098 per hemisphere), back in the MRI frame."""
    import mne

    src = fwd["src"].copy()
    for s in src:
        mne.transforms.transform_surface_to(s, "mri", to_mne_trans(head_to_mri), copy=False)
    return src


def solve_forward(cfg: LocalizeConfig, info: Any, trans: Any, src: Any, bem: Any) -> Any:
    from soma.sourcemap.inverse import forward

    return forward(info, trans, src, bem, cfg.mindist_mm)


def forward_positions(fwd: Any, head_to_mri: Any) -> Any:
    """Positions (m, surface RAS) of the sources kept in a forward solution."""
    return apply(head_to_mri, fwd["source_rr"])


def distributed_peak(
    evoked: Any, fwd: Any, cov: Any, *, loose: float, depth: float, snrs: Any, methods: Any
) -> dict[tuple[str, float], Any]:
    """Source amplitudes (n_sources, n_times) for every method and SNR of one operator."""
    from mne.minimum_norm import apply_inverse, make_inverse_operator

    operator = make_inverse_operator(
        evoked.info, fwd, cov, loose=loose, depth=depth, verbose="ERROR"
    )
    return {
        (m, snr): apply_inverse(
            evoked, operator, 1.0 / snr**2, method=m, pick_ori=None, verbose="ERROR"
        ).data
        for m in methods
        for snr in snrs
    }


def noise_model(session: Session, kind: str) -> Any:
    import mne

    return session.noise_cov if kind == WHITENED else mne.make_ad_hoc_cov(session.peak.info)


def fit_dipole(
    session: Session, cov: Any, bem: Any, trans: Any, mindist_mm: float
) -> tuple[Any, float]:
    """Free single dipole at the artifact peak: position (head frame, m) and goodness of fit."""
    import mne

    dipole, _ = mne.fit_dipole(session.peak, cov, bem, trans, min_dist=mindist_mm, verbose="ERROR")
    return np.asarray(dipole.pos[0]), float(dipole.gof[0])


def error_record(position_m: Any, site_m: Any) -> dict[str, Any]:
    delta = (np.asarray(position_m) - site_m) * 1000
    return {
        "error_mm": float(np.linalg.norm(delta)),
        "dx_mm": float(delta[0]),
        "dy_mm": float(delta[1]),
        "dz_mm": float(delta[2]),
        "position_mm": (np.asarray(position_m) * 1000).tolist(),
    }


def localize(
    cfg: LocalizeConfig,
    session: Session,
    anatomy: Anatomy,
    bem: Any,
    fwd_volume: Any,
    noise: Iterable[str] = (EQUAL, WHITENED),
) -> dict[str, Any]:
    """Dipole and volume-grid errors of one session under one head model."""
    trans = to_mne_trans(anatomy.head_to_mri)
    site = site_midpoint(anatomy, session.site)
    grid = forward_positions(fwd_volume, anatomy.head_to_mri)
    floor = float(np.linalg.norm(grid - site, axis=1).min() * 1000)
    out: dict[str, Any] = {"volume-floor": {"error_mm": floor}}
    for kind in noise:
        tag = "" if kind == EQUAL else f"@{kind}"
        cov = noise_model(session, kind)
        position, gof = fit_dipole(session, cov, bem, trans, cfg.mindist_mm)
        mri = apply(anatomy.head_to_mri, position)[0]
        out[f"dipole{tag}"] = {**error_record(mri, site), "gof": gof}
        maps = distributed_peak(
            session.peak,
            fwd_volume,
            cov,
            loose=1.0,
            depth=cfg.depth,
            snrs=(cfg.snr,),
            methods=METHODS,
        )
        for (method, _), data in maps.items():
            out[f"volume-{method}{tag}"] = error_record(grid[int(np.argmax(data[:, 0]))], site)
    return out


def localize_surface(
    cfg: LocalizeConfig, session: Session, anatomy: Anatomy, fwd: Any
) -> dict[str, Any]:
    """Cortical source space: one fixed setting, plus the paper-style oracle search."""
    site = site_midpoint(anatomy, session.site)
    positions = forward_positions(fwd, anatomy.head_to_mri)
    out: dict[str, Any] = {}
    for kind in (EQUAL, WHITENED):
        maps = distributed_peak(
            session.peak,
            fwd,
            noise_model(session, kind),
            loose=cfg.surface_loose,
            depth=cfg.depth,
            snrs=(cfg.snr,),
            methods=METHODS,
        )
        tag = "" if kind == EQUAL else f"@{kind}"
        for (m, _), d in maps.items():
            out[f"surface-{m}{tag}"] = error_record(positions[int(np.argmax(d[:, 0]))], site)
    out["surface-floor"] = {
        "error_mm": float(np.linalg.norm(positions - site, axis=1).min() * 1000)
    }
    n_left = int(fwd["src"][0]["nuse"])
    left = np.arange(len(positions)) < n_left
    side = left if "'" in session.site[0] else ~left  # a prime marks left-hemisphere shafts
    # ``oracle`` takes each source's maximum over the whole window, so it can land on the switch
    # between the two pulse phases; ``oracle-at-peak`` uses the instant every other method uses.
    at_peak = int(np.argmin(np.abs(session.evoked.times - session.peak.times[0])))
    best: dict[str, dict[str, Any]] = {
        "oracle": {"error_mm": np.inf},
        "oracle-at-peak": {"error_mm": np.inf},
    }
    tried = 0
    for loose in cfg.oracle_loose:
        for depth in cfg.oracle_depth:
            # eLORETA ignores depth weighting, so it is computed once per loose value.
            methods = METHODS if depth == cfg.oracle_depth[-1] else METHODS[:2]
            maps = distributed_peak(
                session.evoked,
                fwd,
                session.noise_cov,
                loose=loose,
                depth=depth,
                snrs=cfg.oracle_snr,
                methods=methods,
            )
            for (method, snr), data in maps.items():
                tried += 1
                amplitudes = {"oracle": data.max(axis=1), "oracle-at-peak": data[:, at_peak]}
                for name, amplitude in amplitudes.items():
                    where = int(np.argmax(np.where(side, amplitude, -np.inf)))
                    record = error_record(positions[where], site)
                    if record["error_mm"] < best[name]["error_mm"]:
                        best[name] = {
                            **record,
                            "best_method": method,
                            "best_loose": loose,
                            "best_depth": depth,
                            "best_snr": snr,
                        }
    for name, record in best.items():
        out[name] = {**record, "settings_tried": tried}
    return out


def site_midpoint(anatomy: Anatomy, site: tuple[str, str]) -> Any:
    return (anatomy.contacts[site[0]] + anatomy.contacts[site[1]]) / 2.0


# ------------------------------------------------------------------------------- per subject


def _save(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    partial.write_text(json.dumps(value, indent=1))
    partial.replace(path)


def forward_agreement(ours: Any, theirs: Any) -> dict[str, float]:
    """Per-source correlation of our dataset-BEM gains with the authors' forward model."""
    import mne

    a = mne.convert_forward_solution(ours, force_fixed=True, use_cps=False, verbose="ERROR")
    b = mne.convert_forward_solution(theirs, force_fixed=True, use_cps=False, verbose="ERROR")
    keep = [np.isin(sb["vertno"], sa["vertno"]) for sa, sb in zip(a["src"], b["src"], strict=True)]
    order = [b["sol"]["row_names"].index(n) for n in a["sol"]["row_names"]]
    g1, g2 = a["sol"]["data"], b["sol"]["data"][order][:, np.concatenate(keep)]
    g1, g2 = g1 - g1.mean(axis=0), g2 - g2.mean(axis=0)
    n1, n2 = np.linalg.norm(g1, axis=0), np.linalg.norm(g2, axis=0)
    r = np.sum(g1 * g2, axis=0) / (n1 * n2)
    return {
        "median_r": float(np.median(r)),
        "p05_r": float(np.percentile(r, 5)),
        "median_gain_ratio": float(np.median(n1 / n2)),
    }


def build_surfaces(cfg: LocalizeConfig, name: str, anatomy: Anatomy, info: Any) -> HeadSurfaces:
    if name == "soma":
        return soma_surfaces(cfg, anatomy.subject, anatomy.shift_mm)
    if name == "dataset":
        return dataset_surfaces(cfg, anatomy.subject)
    return template_surfaces(cfg, info, anatomy.head_to_mri)


def run_subject(
    cfg: LocalizeConfig, subject: str, *, draws: int = 0, models: Iterable[str] = MODELS
) -> None:
    """All sessions of one person, resumable: one JSON per head model and per Monte Carlo draw."""
    out = expand(cfg.output) / subject
    anatomy, dataset_fwd = load_anatomy(cfg, subject)
    info = make_info(cfg, subject)
    trans = to_mne_trans(anatomy.head_to_mri)
    sessions: list[Session] = []

    def all_sessions() -> list[Session]:
        if not sessions:
            log(f"{subject}: averaging epochs and estimating noise")
            sessions.extend(load_session(cfg, subject, r, info) for r in runs(cfg, subject))
        return sessions

    for name in models:
        path = out / f"{name}.json"
        if path.exists():
            continue
        head = build_surfaces(cfg, name, anatomy, info)
        log(f"{subject}: {name} head model, forward solutions")
        bem = make_bem(head.surfaces, head.tris, cfg.conductivities)
        grid = volume_grid(head, cfg.grid_mm, cfg.mindist_mm)
        volume = solve_forward(cfg, info, trans, volume_source_space(grid), bem)
        surface = None
        receipt = {
            **head.receipt,
            **anatomy.receipt,
            "grid_sources": int(volume["nsource"]),
            "electrode_to_scalp_signed_mm": electrode_distance_mm(head, info, anatomy.head_to_mri),
        }
        if name != "template":
            src = dataset_source_space(dataset_fwd, anatomy.head_to_mri)
            surface = solve_forward(cfg, info, trans, src, bem)
        if name == "dataset":
            receipt["agreement_with_authors_forward"] = forward_agreement(surface, dataset_fwd)
            log(f"{subject}: forward agreement {receipt['agreement_with_authors_forward']}")
        rows = []
        for s in all_sessions():
            log(f"{subject} {s.run} {'-'.join(s.site)} {s.current_mA} mA: {name}")
            result = localize(cfg, s, anatomy, bem, volume)
            if surface is not None:
                result.update(localize_surface(cfg, s, anatomy, surface))
            scalp = head.surfaces["outer_scalp"]
            site = site_midpoint(anatomy, s.site)
            rows.append(
                {
                    "subject": subject,
                    "run": s.run,
                    "site": "-".join(s.site),
                    "current_mA": s.current_mA,
                    "model": name,
                    "site_depth_from_scalp_mm": float(
                        np.linalg.norm(scalp - site, axis=1).min() * 1000
                    ),
                    **s.receipt,
                    "results": result,
                }
            )
        _save(path, {"receipt": receipt, "sessions": rows})
    if draws:
        run_draws(cfg, anatomy, info, all_sessions, draws)


def run_draws(
    cfg: LocalizeConfig, anatomy: Anatomy, info: Any, all_sessions: Any, draws: int
) -> None:
    """Soma head model perturbed by its measured surface error, every session re-localized."""
    folder = expand(cfg.output) / anatomy.subject / "draws"
    todo = [k for k in range(draws) if not (folder / f"draw-{k:03d}.json").exists()]
    if not todo:
        return
    head = soma_surfaces(cfg, anatomy.subject, anatomy.shift_mm)
    model = head.head_model()
    unc = cfg.uncertainty
    scales = error_scales_mm(model, unc)
    trans = to_mne_trans(anatomy.head_to_mri)
    # Same lattice in every draw; MNE drops sources that end up outside a perturbed skull.
    src = volume_source_space(volume_grid(head, cfg.grid_mm, cfg.mindist_mm))
    for k in todo:
        log(f"{anatomy.subject}: Monte Carlo head model {k + 1} of {draws}")
        for attempt in range(MAX_DRAW_ATTEMPTS):  # same redraw rule and seeds as sourcemap
            surfaces, nesting = perturb(
                model,
                scales,
                np.random.default_rng([unc.seed, k] if attempt == 0 else [unc.seed, k, attempt]),
                unc,
                cfg.skull.inner_outer_gap_mm,
                cfg.skull.outer_scalp_gap_mm,
            )
            try:
                bem = make_bem(surfaces, model.tris, cfg.conductivities)
                break
            except RuntimeError as error:
                if "inside" not in str(error) or attempt == MAX_DRAW_ATTEMPTS - 1:
                    raise
                log(f"draw {k + 1}: perturbed surfaces still cross ({error}); redrawing")
        volume = solve_forward(cfg, info, trans, src, bem)
        rows = [
            {"run": s.run, "results": localize(cfg, s, anatomy, bem, volume, (EQUAL,))}
            for s in all_sessions()
        ]
        _save(
            folder / f"draw-{k:03d}.json",
            {
                "mean_abs_displacement_mm": nesting["mean_abs_displacement_mm"],
                "attempts": attempt + 1,
                "grid_sources": int(volume["nsource"]),
                "sessions": rows,
            },
        )


def run(
    cfg: LocalizeConfig, names: list[str], *, draws: int = 20, models: Iterable[str] = MODELS
) -> dict[str, Any]:
    """Every subject, holding the machine-wide heavy-job lock one subject stage at a time."""
    from soma.sourcemap.batch import heavy_lock

    lock = expand(cfg.lock_dir)
    models = tuple(models)
    # All point estimates first, then Monte Carlo in blocks (finished draws are skipped).
    for stage_draws in (0, *range(DRAW_BLOCK, draws, DRAW_BLOCK), *((draws,) if draws else ())):
        for subject in names:
            # Poll fast: the other batch frees the lock for only seconds between its stages.
            with heavy_lock(lock, f"localize-mi {subject} draws={stage_draws}", poll_s=0.5):
                try:
                    run_subject(cfg, subject, draws=stage_draws, models=models)
                except Exception as error:  # one person must not stop the others
                    log(f"{subject}: FAILED: {error}\n{traceback.format_exc()}")
            time.sleep(LOCK_YIELD_S)  # let a job polling every 30 s take its turn
            write_summary(cfg)
    return write_summary(cfg)


# ------------------------------------------------------------------------------- summary


def describe(values: Iterable[float]) -> dict[str, float]:
    v = np.asarray(list(values), dtype=float)
    return {
        "n": len(v),
        "mean": float(v.mean()),
        "median": float(np.median(v)),
        "sd": float(v.std(ddof=1)) if len(v) > 1 else 0.0,
        "p90": float(np.percentile(v, 90)),
    }


def flat_rows(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per session x head model x method."""
    rows = []
    for doc in results:
        for s in doc["sessions"]:
            shared = {k: v for k, v in s.items() if k != "results"}
            for method, r in s["results"].items():
                values = {k: v for k, v in r.items() if k != "position_mm"}
                rows.append({**shared, "method": method, **values})
    return rows


def spread(
    baseline: list[dict[str, Any]], draws: list[dict[str, Any]], methods: Iterable[str]
) -> list[dict[str, Any]]:
    """Per session and method: how far the estimate and its error move across head models."""
    out = []
    for s in baseline:
        for m in methods:
            base = s["results"][m]
            picked = [r["results"][m] for d in draws for r in d["sessions"] if r["run"] == s["run"]]
            if not picked:
                continue
            errors = np.array([p["error_mm"] for p in picked])
            moved = np.linalg.norm(
                np.array([p["position_mm"] for p in picked]) - base["position_mm"], axis=1
            )
            out.append(
                {
                    "subject": s["subject"],
                    "run": s["run"],
                    "method": m,
                    "draws": len(picked),
                    "baseline_error_mm": base["error_mm"],
                    "error_mean_mm": float(errors.mean()),
                    "error_sd_mm": float(errors.std(ddof=1)) if len(errors) > 1 else 0.0,
                    "error_p05_mm": float(np.percentile(errors, 5)),
                    "error_p95_mm": float(np.percentile(errors, 95)),
                    "shift_mean_mm": float(moved.mean()),
                    "shift_p95_mm": float(np.percentile(moved, 95)),
                }
            )
    return out


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    columns = list(dict.fromkeys(k for r in rows for k in r))
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, columns)
        writer.writeheader()
        writer.writerows(rows)


def write_summary(cfg: LocalizeConfig) -> dict[str, Any]:
    root = expand(cfg.output)
    results = [
        json.loads(p.read_text())
        for m in MODELS
        for p in sorted(root.glob(f"sub-[0-9][0-9]/{m}.json"))
    ]
    if not results:
        return {}
    rows = flat_rows(results)
    write_csv(root / "sessions.csv", rows)
    groups: dict[str, Any] = {"overall": {}, "per_subject": {}}
    for r in rows:
        key = f"{r['model']}/{r['method']}"
        groups["overall"].setdefault(key, []).append(r["error_mm"])
        groups["per_subject"].setdefault(r["subject"], {}).setdefault(key, []).append(r["error_mm"])
    summary: dict[str, Any] = {
        "overall": {k: describe(v) for k, v in groups["overall"].items()},
        "per_subject": {
            s: {k: describe(v) for k, v in g.items()} for s, g in groups["per_subject"].items()
        },
    }
    # A shift shared by all sites of one person points to electrode/MRI registration, which
    # every head model inherits, rather than to the head model.
    summary["mean_dipole_offset_mm"] = {
        f"{doc['sessions'][0]['subject']}/{doc['sessions'][0]['model']}": [
            float(np.mean([s["results"]["dipole"][k] for s in doc["sessions"]]))
            for k in ("dx_mm", "dy_mm", "dz_mm")
        ]
        for doc in results
        if "dx_mm" in doc["sessions"][0]["results"]["dipole"]
    }
    mc = []
    for path in sorted(root.glob("sub-[0-9][0-9]/soma.json")):
        draws = [
            json.loads(p.read_text()) for p in sorted((path.parent / "draws").glob("draw-*.json"))
        ]
        methods = ("dipole", *(f"volume-{m}" for m in METHODS))
        mc.extend(spread(json.loads(path.read_text())["sessions"], draws, methods))
    if mc:
        write_csv(root / "monte-carlo.csv", mc)
        summary["monte_carlo"] = {
            m: {
                k: describe(r[k] for r in mc if r["method"] == m)
                for k in ("error_sd_mm", "shift_mean_mm", "shift_p95_mm")
            }
            for m in dict.fromkeys(r["method"] for r in mc)
        }
    _save(root / "summary.json", summary)
    return summary


def with_overrides(
    cfg: LocalizeConfig,
    root: Path | None = None,
    corrected: Path | None = None,
    output: Path | None = None,
) -> LocalizeConfig:
    return replace(
        cfg,
        root=str(root or cfg.root),
        corrected=str(corrected or cfg.corrected),
        output=str(output or cfg.output),
    )


__all__ = [
    "Anatomy",
    "HeadSurfaces",
    "LocalizeConfig",
    "Session",
    "describe",
    "fit_template",
    "parse_stimulation",
    "peak_sample",
    "run",
    "run_subject",
    "spread",
    "volume_grid",
    "write_summary",
]
