"""Localize-MI validation code on synthetic heads (no participant data)."""

import json
from pathlib import Path

import mne
import numpy as np
import pytest
from mne.surface import _get_ico_surface

from soma.sourcemap.coreg import apply, to_mne_trans
from soma.sourcemap.headmodel import make_bem, subdivide
from soma.validation import localize_mi as lm


def sphere_head() -> lm.HeadSurfaces:
    ico = _get_ico_surface(3)
    rr, tris = np.asarray(ico["rr"], float), np.asarray(ico["tris"], dtype=np.int64)
    radii = {"inner_skull": 0.080, "outer_skull": 0.086, "outer_scalp": 0.092}
    return lm.HeadSurfaces(
        "soma", {b: rr * r for b, r in radii.items()}, {b: tris for b in radii}, {}
    )


def sphere_info(head_to_mri: np.ndarray) -> mne.Info:
    ico = _get_ico_surface(2)["rr"]
    mri = ico[ico[:, 2] > -0.3] * 0.092
    points = apply(np.linalg.inv(head_to_mri), mri)
    names = [f"e{i + 1}" for i in range(len(points))]
    montage = mne.channels.make_dig_montage(
        dict(zip(names, points, strict=True)),
        nasion=[0, 0.092, 0],
        lpa=[-0.092, 0, 0],
        rpa=[0.092, 0, 0],
        coord_frame="head",
    )
    info = mne.create_info(names, lm.SFREQ, "eeg")
    info.set_montage(montage)
    return info


def test_parse_stimulation_sites() -> None:
    assert lm.parse_stimulation("N2-3 5mA") == (("N2", "N3"), 5.0)
    assert lm.parse_stimulation("X'14-15 0.3mA") == (("X'14", "X'15"), 0.3)
    with pytest.raises(ValueError):
        lm.parse_stimulation("rest")


def test_peak_sample_uses_spatial_spread_not_offset() -> None:
    data = np.zeros((4, 5))
    data[:, 1] = 100.0  # common offset: no field
    data[:, 3] = [1, -1, 1, -1]
    assert lm.peak_sample(data) == 3


def test_corrected_files_win_over_the_archive(tmp_path: Path) -> None:
    cfg = lm.LocalizeConfig(root=str(tmp_path / "zip"), corrected=str(tmp_path / "fix"))
    for folder in ("zip", "fix"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.tsv").write_text(folder)
    (tmp_path / "zip" / "b.tsv").write_text("zip")
    assert lm.find(cfg, "a.tsv").read_text() == "fix"
    assert lm.find(cfg, "b.tsv").read_text() == "zip"
    with pytest.raises(FileNotFoundError):
        lm.find(cfg, "c.tsv")


def test_fit_template_recovers_scaled_rigid_map() -> None:
    from scipy.spatial.transform import Rotation

    ico = subdivide(_get_ico_surface(5)["rr"], _get_ico_surface(5)["tris"])[0]
    scalp = ico * [0.075, 0.095, 0.085]  # ellipsoid: orientation is identifiable
    fiducials = np.array([[-0.075, 0, 0], [0, 0.095, 0], [0.075, 0, 0]])
    truth = np.eye(4)
    truth[:3, :3] = (
        np.diag([0.95, 1.04, 0.98])
        @ Rotation.from_euler("xyz", [8, -5, 4], degrees=True).as_matrix()
    )
    truth[:3, 3] = [0.003, -0.006, 0.010]
    back = np.linalg.inv(truth)
    points = apply(back, scalp[scalp[:, 2] > -0.02][::40])
    fit, distance = lm.fit_template(points, apply(back, fiducials), scalp, fiducials)
    assert np.median(distance) < 0.001
    assert np.abs(apply(fit, points) - apply(truth, points)).max() < 0.002


def test_known_dipole_is_localized_in_the_mri_frame() -> None:
    cfg = lm.LocalizeConfig(grid_mm=10.0)
    head = sphere_head()
    head_to_mri = np.eye(4)
    head_to_mri[:3, 3] = [0.004, -0.003, 0.006]  # frames differ: a mix-up would show
    trans = to_mne_trans(head_to_mri)
    info = sphere_info(head_to_mri)
    bem = make_bem(head.surfaces, head.tris, cfg.conductivities)
    grid = lm.volume_grid(head, cfg.grid_mm, cfg.mindist_mm)
    assert np.linalg.norm(grid, axis=1).max() < 0.0765

    site = np.array([0.030, 0.020, 0.040])
    source = lm.volume_source_space(site[None])
    gain = lm.solve_forward(cfg, info, trans, source, bem)["sol"]["data"]
    topography = gain @ np.array([0.2, 0.3, 0.9]) * 50e-9
    rng = np.random.default_rng(0)
    times = np.arange(-0.25, 0.01, 1 / 1000)
    info = mne.create_info(info.ch_names, 1000.0, "eeg").set_montage(info.get_montage())
    data = rng.normal(0, 1e-7, (20, len(info.ch_names), len(times)))
    data[:, :, np.argmin(abs(times))] += topography
    epochs = mne.EpochsArray(data, info, tmin=-0.25, verbose="ERROR")
    epochs.set_eeg_reference("average", projection=True, verbose="ERROR").apply_proj(
        verbose="ERROR"
    )
    cov = mne.compute_covariance(epochs, tmax=-0.05, rank="info", verbose="ERROR")
    evoked = epochs.average()
    at = evoked.times[lm.peak_sample(evoked.data)]
    assert abs(at) < 1e-6
    session = lm.Session("run-01", ("A1", "A2"), 1.0, evoked, evoked.copy().crop(at, at), cov, {})
    half = np.array([0.00175, 0, 0])
    anatomy = lm.Anatomy(
        "sub-00", head_to_mri, {"A1": site - half, "A2": site + half}, np.zeros(3), {}
    )
    volume = lm.solve_forward(cfg, info, trans, lm.volume_source_space(grid), bem)
    result = lm.localize(cfg, session, anatomy, bem, volume)
    assert result["dipole"]["error_mm"] < 1.0 and result["dipole"]["gof"] > 99
    assert result["volume-floor"]["error_mm"] < 8.7  # half the diagonal of a 10 mm cell
    # Textbook behaviour for one focal source on a volume grid: eLORETA is unbiased, MNE is
    # pulled toward the surface and dSPM toward the centre.
    radius = {m: np.linalg.norm(result[f"volume-{m}"]["position_mm"]) for m in lm.METHODS}
    assert result["volume-eLORETA"]["error_mm"] == result["volume-floor"]["error_mm"]
    assert radius["dSPM"] < radius["eLORETA"] < radius["MNE"]


def test_summary_and_spread(tmp_path: Path) -> None:
    def record(x: float) -> dict[str, object]:
        return {"error_mm": x, "position_mm": [x, 0.0, 0.0]}

    methods = ("dipole", "volume-MNE", "volume-dSPM", "volume-eLORETA")
    folder = tmp_path / "sub-01"
    (folder / "draws").mkdir(parents=True)
    sessions = [
        {
            "subject": "sub-01",
            "run": "run-01",
            "model": "soma",
            "results": {m: record(4.0) for m in methods},
        }
    ]
    (folder / "soma.json").write_text(json.dumps({"receipt": {}, "sessions": sessions}))
    for k, x in enumerate((3.0, 5.0)):
        (folder / "draws" / f"draw-{k:03d}.json").write_text(
            json.dumps(
                {"sessions": [{"run": "run-01", "results": {m: record(x) for m in methods}}]}
            )
        )
    summary = lm.write_summary(lm.LocalizeConfig(output=str(tmp_path)))
    assert summary["overall"]["soma/dipole"]["mean"] == 4.0
    assert summary["monte_carlo"]["dipole"]["shift_mean_mm"]["mean"] == 1.0
    assert summary["monte_carlo"]["dipole"]["error_sd_mm"]["mean"] == pytest.approx(np.sqrt(2))
    assert (tmp_path / "sessions.csv").read_text().count("\n") == 5


def test_oracle_window_and_peak_instant_are_reported_separately(monkeypatch):
    """A stronger wrong source at another instant moves ``oracle`` but not ``oracle-at-peak``."""
    from types import SimpleNamespace

    from soma.validation import localize_mi as module

    positions = np.array([[-0.03, 0.0, 0.0], [-0.03, -0.07, 0.0], [0.03, 0.0, 0.0]])
    # rows: site, wrong left source, right-hemisphere source (excluded by the shaft's prime)
    window = np.array([[0.0, 5.0], [9.0, 1.0], [20.0, 20.0]])

    def maps(evoked, fwd, cov, *, loose, depth, snrs, methods):
        data = window if len(evoked.times) == 2 else window[:, 1:]
        return {(m, snr): data for m in methods for snr in snrs}

    monkeypatch.setattr(module, "distributed_peak", maps)
    monkeypatch.setattr(module, "forward_positions", lambda fwd, head_to_mri: positions)
    monkeypatch.setattr(module, "noise_model", lambda session, kind: None)
    session = SimpleNamespace(
        site=("X'1", "X'2"),
        evoked=SimpleNamespace(times=np.array([0.0006, 0.0009])),
        peak=SimpleNamespace(times=np.array([0.0009])),
        noise_cov=None,
    )
    anatomy = SimpleNamespace(head_to_mri=None, contacts={"X'1": positions[0], "X'2": positions[0]})
    fwd = {"src": [{"nuse": 2}, {"nuse": 1}]}
    out = module.localize_surface(module.LocalizeConfig(), session, anatomy, fwd)
    assert out["oracle"]["error_mm"] == pytest.approx(70.0)
    assert out["oracle-at-peak"]["error_mm"] == pytest.approx(0.0)
    assert out["oracle"]["settings_tried"] == 84


def test_run_does_points_first_then_draw_blocks_and_always_yields_the_lock(monkeypatch, tmp_path):
    calls, naps = [], []
    monkeypatch.setattr(lm, "run_subject", lambda cfg, s, draws, models: calls.append((draws, s)))
    monkeypatch.setattr(lm, "write_summary", lambda cfg: {})
    monkeypatch.setattr(lm.time, "sleep", naps.append)
    cfg = lm.LocalizeConfig(lock_dir=tmp_path / "heavy.lock")
    lm.run(cfg, ["sub-01", "sub-02"], draws=12)
    assert calls == [(n, s) for n in (0, 5, 10, 12) for s in ("sub-01", "sub-02")]
    assert naps == [lm.LOCK_YIELD_S] * 8
    calls.clear()
    lm.run(cfg, ["sub-01"], draws=0)
    assert calls == [(0, "sub-01")]
