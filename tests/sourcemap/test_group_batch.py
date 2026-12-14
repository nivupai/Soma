import json
import os
import socket
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from soma.sourcemap import batch, group
from soma.sourcemap.cli import parse_subjects
from soma.sourcemap.config import load_config


def test_parse_subjects() -> None:
    assert parse_subjects("1-3") == ["sub-01", "sub-02", "sub-03"]
    assert parse_subjects("sub-01, 4,sub-01") == ["sub-01", "sub-04"]
    assert parse_subjects("16-14") == ["sub-16", "sub-15", "sub-14"]


def test_sign_flips_exact_and_identity_first() -> None:
    flips = group.sign_flips(4)
    assert flips.shape == (16, 4)
    assert (flips[0] == 1).all()
    assert len({tuple(r) for r in flips}) == 16
    big = group.sign_flips(20, n_random=100)
    assert big.shape == (100, 20) and (big[0] == 1).all()


def test_fdr_matches_hand_computation() -> None:
    p = np.array([0.01, 0.04, 0.03, np.nan, 0.5])
    adj = group.fdr_bh(p)
    # sorted 0.01, 0.03, 0.04, 0.5 with m = 4 -> 0.04, 0.0533, 0.0533, 0.5
    assert adj[0] == pytest.approx(0.04)
    assert adj[2] == pytest.approx(0.04 * 4 / 3)
    assert adj[1] == pytest.approx(0.04 * 4 / 3)
    assert np.isnan(adj[3]) and adj[4] == pytest.approx(0.5)


def test_permutation_test_finds_true_effect_only() -> None:
    rng = np.random.default_rng(0)
    diffs = rng.normal(0, 1, size=(12, 30))
    diffs[:, 0] += 3.0  # a strong effect in region 0 only
    res = group.permutation_test(diffs, group.sign_flips(12))
    assert res["p_fwe"][0] < 0.01
    assert (res["p_fwe"][1:] > 0.05).mean() > 0.9
    assert res["t"][0] == pytest.approx(
        diffs[:, 0].mean() / (diffs[:, 0].std(ddof=1) / np.sqrt(12))
    )
    # uncorrected p never exceeds the FWER p
    assert np.all(res["p"] <= res["p_fwe"] + 1e-12)


def _subject(root: Path, name: str, effect: float, rng: np.random.Generator, draws: int) -> None:
    regions = ["L_fusiform", "R_fusiform", "L_precentral", "R_precentral"]
    folder = root / name
    (folder / "uncertainty").mkdir(parents=True)

    def conditions(noise: float) -> dict:
        faces = {r: 2.0 + rng.normal(0, 0.3) for r in regions}
        faces["L_fusiform"] += effect + noise
        faces["R_fusiform"] += effect + noise
        scrambled = {r: 2.0 + rng.normal(0, 0.3) for r in regions}
        return {"faces": {"aparc": faces}, "scrambled": {"aparc": scrambled}}

    base = conditions(0.0)
    (folder / "regions-conditions.json").write_text(json.dumps(base))
    contrast = {
        r: {"baseline": abs(base["faces"]["aparc"][r] - base["scrambled"]["aparc"][r])}
        for r in regions
    }
    (folder / "regions.json").write_text(json.dumps({"aparc": contrast}))
    (folder / "summary.json").write_text(
        json.dumps(
            {
                "readiness": "NOT_READY",
                "eeg": {"n_eeg_channels_used": 69, "epochs_kept": {"faces": 190, "scrambled": 190}},
                "coregistration": {"chosen": "icp", "fiducial_error_mean_mm": 4.0},
                "inverse": {"contrast_peak": {"time_s": 0.16}},
            }
        )
    )
    for k in range(draws):
        (folder / "uncertainty" / f"draw-v3-{k:03d}.json").write_text(
            json.dumps({"values": [], "condition_regions": conditions(rng.normal(0, 0.1))})
        )


def test_run_group_end_to_end(tmp_path: Path) -> None:
    rng = np.random.default_rng(1)
    names = [f"sub-{i:02d}" for i in range(1, 11)]
    for name in names:
        _subject(tmp_path, name, effect=1.5, rng=rng, draws=3)
    result = group.run_group(tmp_path, names + ["sub-99"], ["aparc"])
    assert result["missing"] == ["sub-99"]
    aparc = result["atlases"]["aparc"]
    assert aparc["n_subjects"] == 10 and aparc["n_draws"] == 3 and aparc["n_flips"] == 1024
    regions = aparc["regions"]
    assert regions["L_fusiform"]["p_fwe"] < 0.05 and regions["R_fusiform"]["t"] > 3
    assert regions["L_fusiform"]["significant_fwe_fraction"] == 1.0
    assert regions["L_precentral"]["p_fwe"] > 0.05
    assert (tmp_path / "group" / "group.json").exists()
    assert result["qc"][0]["eeg_channels"] == 69


def test_wanted_filters_runs_and_modalities() -> None:
    root = "ds000117/sub-02"
    runs = (1, 2)
    assert batch.wanted(f"{root}/ses-mri/anat/sub-02_ses-mri_T1w.nii.gz", "sub-02", runs)
    assert not batch.wanted(f"{root}/ses-mri/dwi/sub-02_ses-mri_dwi.nii.gz", "sub-02", runs)
    meg = f"{root}/ses-meg/meg/sub-02_ses-meg_task-facerecognition"
    assert batch.wanted(f"{meg}_run-02_meg.fif", "sub-02", runs)
    assert not batch.wanted(f"{meg}_run-03_meg.fif", "sub-02", runs)
    assert batch.wanted(f"{root}/ses-meg/meg/sub-02_ses-meg_coordsystem.json", "sub-02", runs)


def test_recon_command_and_done(tmp_path: Path) -> None:
    cfg = load_config(None, subject="sub-05", subjects_dir=str(tmp_path))
    cmd = batch.recon_command(cfg, 4, "-no-v8")
    assert cmd[:3] == ["recon-all", "-s", "sub-05"] and "-i" in cmd and cmd[-1] == "-no-v8"
    (tmp_path / "sub-05" / "mri" / "orig").mkdir(parents=True)
    (tmp_path / "sub-05" / "mri" / "orig" / "001.mgz").write_bytes(b"x")
    assert "-i" not in batch.recon_command(cfg, 4, "")
    status = tmp_path / "sub-05" / "scripts" / "recon-all-status.log"
    status.parent.mkdir(parents=True)
    status.write_text("#@# Tal\n")
    assert not batch.recon_done(tmp_path, "sub-05")
    status.write_text("#@# Tal\nrecon-all -s sub-05 finished without error at today\n")
    assert batch.recon_done(tmp_path, "sub-05")


def test_heavy_lock_waits_and_breaks_stale(tmp_path: Path) -> None:
    lock = tmp_path / "locks" / "heavy.lock"
    order: list[str] = []

    def second() -> None:
        with batch.heavy_lock(lock, "second", poll_s=0.05):
            order.append("second")

    with batch.heavy_lock(lock, "first", poll_s=0.05):
        thread = threading.Thread(target=second)
        thread.start()
        time.sleep(0.2)
        order.append("first")
    thread.join(5)
    assert order == ["first", "second"] and not lock.exists()

    # a lock left by a dead process on this host is broken
    lock.mkdir(parents=True)
    dead = 2**22 + 12345
    while True:
        try:
            os.kill(dead, 0)
            dead += 1
        except ProcessLookupError:
            break
        except PermissionError:
            dead += 1
    (lock / "owner.json").write_text(json.dumps({"pid": dead, "host": socket.gethostname()}))
    with batch.heavy_lock(lock, "third", poll_s=0.05):
        assert json.loads((lock / "owner.json").read_text())["job"] == "third"
    assert not lock.exists()


def _fake_batch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, log: list[str]) -> object:
    cfg = load_config(
        None,
        bids_root=str(tmp_path / "bids"),
        subjects_dir=str(tmp_path / "fs"),
        output=str(tmp_path / "out"),
    )
    monkeypatch.setattr(batch, "download_subject", lambda *a, **k: {"files": 0})

    def fake_recon(c, threads, extra):
        log.append(f"recon {c.subject}")
        status = c.fs_subjects / c.subject / "scripts" / "recon-all-status.log"
        status.parent.mkdir(parents=True, exist_ok=True)
        status.write_text("recon-all finished without error\n")

    def fake_run(c, make_figures=True):
        log.append(f"pipeline {c.subject}")
        c.out.mkdir(parents=True, exist_ok=True)
        (c.out / "summary.json").write_text("{}")
        (c.out / "regions-conditions.json").write_text("{}")
        return {"wall_s": 1.0}

    monkeypatch.setattr(batch, "run_recon", fake_recon)
    import soma.sourcemap.pipeline as pipeline

    monkeypatch.setattr(pipeline, "run", fake_run)
    return cfg


def test_batch_defers_subject_whose_recon_runs_elsewhere(monkeypatch, tmp_path) -> None:
    log: list[str] = []
    cfg = _fake_batch(monkeypatch, tmp_path, log)
    lock = batch.recon_lock(cfg.fs_subjects, "sub-02")
    lock.mkdir(parents=True)
    (lock / "owner.json").write_text(
        json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "job": "worker"})
    )

    def release_later() -> None:
        time.sleep(0.5)
        (lock / "owner.json").unlink()
        lock.rmdir()

    threading.Thread(target=release_later).start()
    monkeypatch.setattr(batch, "heavy_lock", _fast(batch.heavy_lock))
    batch.run_batch(
        cfg, ["sub-01", "sub-02", "sub-03"], lock_dir=tmp_path / "heavy", group=False, isolate=False
    )
    # sub-02 is skipped first, the others run, then sub-02 is done once the worker lets go
    assert log == [
        "recon sub-01",
        "pipeline sub-01",
        "recon sub-03",
        "pipeline sub-03",
        "recon sub-02",
        "pipeline sub-02",
    ]
    status = json.loads((tmp_path / "out" / "batch-status.json").read_text())
    assert {v["step"] for v in status["subjects"].values()} == {"done"}


def test_recon_worker_skips_done_and_busy(monkeypatch, tmp_path) -> None:
    log: list[str] = []
    cfg = _fake_batch(monkeypatch, tmp_path, log)
    done = cfg.fs_subjects / "sub-03" / "scripts" / "recon-all-status.log"
    done.parent.mkdir(parents=True)
    done.write_text("finished without error\n")
    busy = batch.recon_lock(cfg.fs_subjects, "sub-02")
    busy.mkdir(parents=True)
    (busy / "owner.json").write_text(
        json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "job": "batch"})
    )
    status = batch.run_recon_worker(cfg, ["sub-03", "sub-02", "sub-01"])
    assert log == ["recon sub-01"]
    assert status["subjects"]["sub-01"]["step"] == "done"


def _fast(original):
    def wrapper(lock_dir, job, poll_s=30.0, *, wait=True):
        return original(lock_dir, job, 0.05, wait=wait)

    return wrapper


def test_group_rescales_unequal_trial_counts(tmp_path: Path) -> None:
    """No real effect, but faces averaged twice as many trials: dSPM is sqrt(2) larger."""
    rng = np.random.default_rng(3)
    names = [f"sub-{i:02d}" for i in range(1, 11)]
    for name in names:
        _subject(tmp_path, name, effect=0.0, rng=rng, draws=2)
        folder = tmp_path / name
        summary = json.loads((folder / "summary.json").read_text())
        summary["eeg"]["epochs_kept"] = {"faces": 580, "scrambled": 290}
        (folder / "summary.json").write_text(json.dumps(summary))
        for path in [
            folder / "regions-conditions.json",
            *(folder / "uncertainty").glob("draw-v3-*.json"),
        ]:
            data = json.loads(path.read_text())
            cond = data.get("condition_regions", data)
            cond["faces"]["aparc"] = {k: v * np.sqrt(2) for k, v in cond["faces"]["aparc"].items()}
            path.write_text(json.dumps(data))
    raw = group.run_group(tmp_path, names, ["aparc"], equalize=False, folder_name="raw")
    fixed = group.run_group(tmp_path, names, ["aparc"])
    raw_sig = [n for n, v in raw["atlases"]["aparc"]["regions"].items() if v["p_fwe"] < 0.05]
    fixed_sig = [n for n, v in fixed["atlases"]["aparc"]["regions"].items() if v["p_fwe"] < 0.05]
    assert len(raw_sig) >= 3 and fixed_sig == []
    scale = fixed["atlases"]["aparc"]["trial_count_scaling"]["sub-01"]
    assert scale["faces"] == pytest.approx(np.sqrt(0.5)) and scale["scrambled"] == 1.0
    assert (tmp_path / "raw" / "group.json").exists()


def test_run_isolated_reports_a_failing_child(tmp_path: Path) -> None:
    # no T1 or EEG exists here, so the child pipeline fails; the parent must raise, not hang
    cfg = load_config(None, bids_root=str(tmp_path), output=str(tmp_path / "out"), subject="sub-01")
    with pytest.raises(RuntimeError, match="exited with"):
        batch.run_isolated(cfg, make_figures=False)
