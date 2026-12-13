"""prepare_eeg on two synthetic BIDS runs with different bad channels (no participant data)."""

import mne
import numpy as np

from soma.sourcemap.config import EegConfig
from soma.sourcemap.eeg import prepare_eeg, regress_eog


def _write_run(folder, subject, run, rng, *, noisy):
    sfreq, n = 250.0, 250 * 60
    names = [f"EEG{i:03d}" for i in range(1, 17)] + ["EEG061", "STI101"]
    types = ["eeg"] * 16 + ["eog", "stim"]
    info = mne.create_info(names, sfreq, types)
    montage = mne.channels.make_standard_montage("colin27_1020")
    pos = montage.get_positions()["ch_pos"]
    picked = [
        "Fp1",
        "Fp2",
        "F3",
        "F4",
        "C3",
        "C4",
        "P3",
        "P4",
        "O1",
        "O2",
        "F7",
        "F8",
        "T7",
        "T8",
        "Cz",
        "Pz",
    ]
    dig = mne.channels.make_dig_montage(
        {f"EEG{i:03d}": pos[c] for i, c in enumerate(picked, 1)},
        nasion=[0, 0.1, 0],
        lpa=[-0.07, 0, 0],
        rpa=[0.07, 0, 0],
        coord_frame="head",
    )
    blink = np.convolve(rng.standard_normal(n) > 2.5, np.hanning(60), "same") * 1e-4
    data = rng.standard_normal((18, n)) * 5e-6
    data[16] = blink
    data[:16] += np.linspace(1.0, 0.1, 16)[:, None] * blink  # frontal channels see blinks
    onsets = np.arange(2.0, 58.0, 1.0)
    values = np.where(np.arange(len(onsets)) % 3 == 0, 17, 5)
    t = np.arange(n) / sfreq
    for onset, value in zip(onsets, values, strict=True):
        bump = np.exp(-((t - onset - 0.17) ** 2) / (2 * 0.02**2)) * (4e-6 if value == 5 else 1e-6)
        data[8:10] += bump  # occipital face response
    data[17] = 0
    for i, ch in enumerate(noisy):
        data[names.index(ch)] *= 50.0 + i
    raw = mne.io.RawArray(data, info, verbose="ERROR")
    raw.set_montage(dig)
    stem = f"{subject}_ses-meg_task-faces_run-{run:02d}"
    raw.save(folder / f"{stem}_meg.fif", overwrite=True, verbose="ERROR")
    rows = ["onset\tduration\ttrial_type\tvalue"] + [
        f"{o}\t0\tx\t{v}" for o, v in zip(onsets, values, strict=True)
    ]
    (folder / f"{stem}_events.tsv").write_text("\n".join(rows) + "\n")
    (folder / f"{stem}_channels.tsv").write_text(
        "name\ttype\tstatus\n"
        + "".join(f"{c}\tEEG\tgood\n" for c in names[:16])
        + "EEG061\tEOG\tgood\nSTI101\tTRIG\tgood\n"
    )


def test_two_runs_with_different_bads_pool_and_concatenate(tmp_path) -> None:
    subject = "sub-01"
    folder = tmp_path / subject / "ses-meg" / "meg"
    folder.mkdir(parents=True)
    rng = np.random.default_rng(5)
    _write_run(folder, subject, 1, rng, noisy=["EEG012"])
    _write_run(folder, subject, 2, rng, noisy=["EEG012", "EEG013"])
    cfg = EegConfig(
        task="faces",
        runs=(1, 2),
        resample_hz=125.0,
        reject_peak_to_peak_uV=400.0,
        conditions={"faces": (5,), "scrambled": (17,)},
    )
    result = prepare_eeg(tmp_path, subject, cfg)
    assert result.receipt["bad_channels"] == ["EEG012", "EEG013"]
    assert "EEG001" not in result.receipt["bad_channels"]  # blinks regressed, not flagged
    contrast = result.evokeds["contrast"]
    assert len(contrast.ch_names) == 14
    assert any(p["desc"] == "Average EEG reference" and p["active"] for p in contrast.info["projs"])
    occipital = contrast.copy().pick(["EEG009", "EEG010"]).data.mean(0)
    assert abs(contrast.times[np.argmax(occipital)] - 0.17) < 0.02


def test_regress_eog_removes_blink_leakage() -> None:
    rng = np.random.default_rng(6)
    info = mne.create_info(["E1", "E2", "EOG"], 100.0, ["eeg", "eeg", "eog"])
    blink = rng.standard_normal((20, 1, 100))
    neural = rng.standard_normal((20, 2, 100)) * 0.1
    data = np.concatenate([neural + np.array([[[3.0], [0.5]]]) * blink, blink], axis=1)
    epochs = mne.EpochsArray(data, info, verbose="ERROR")
    cleaned = regress_eog(epochs).get_data()
    centred = neural - neural.mean(-1, keepdims=True)
    got = cleaned[:, :2] - cleaned[:, :2].mean(-1, keepdims=True)
    assert np.abs(got - centred).max() < 0.05
