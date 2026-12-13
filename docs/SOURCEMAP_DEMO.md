# MRI + EEG in, brain map out: the Soma source-map demo

`soma sourcemap run` turns one person's T1 MRI and EEG recording into maps of brain activity on
standard atlases, and says how far each region's value can be trusted given Soma's measured
skull and scalp error.

```
T1 MRI ──► Soma head model ──► 3-layer BEM ─┐
           (skull, scalp)                    ├─► forward model ─► dSPM inverse ─► atlas regions ─► yabplot maps
EEG + digitized electrodes ─► coregistration ┘                        ▲
EEG ─► epochs, evoked, noise covariance ──────────────────────────────┘
Soma surface error ─► 20 perturbed head models ─► per-region spread ("how much to trust it")
```

Not a clinical tool. The skull model's readiness is NOT_READY until the independent CERMEP test;
every output records that.

## What each stage does

| Stage | Module | What it does |
|---|---|---|
| Head model | `soma.sourcemap.headmodel` | Crops the T1 to the top 220 mm of the head, runs the FreeSurfer watershed, shifts each surface by the sealed v2 calibration, runs SynthSeg, computes the MRI-only per-vertex features and averages the three leave-one-centre-out fold models of the improved inner-skull model (development error 1.35 mm). The fold spread is kept as a per-vertex disagreement. Surfaces move into the recon-all frame, are downsampled to ico-4 and forced to nest (inner skull ≥ 1 mm inside outer skull ≥ 1 mm inside scalp; the scalp never moves). |
| Coregistration | `soma.sourcemap.coreg` | BIDS T1 landmarks (LPA/NAS/RPA) give the starting fit; trimmed rigid ICP on the digitized head-shape and EEG points refines it against the dense (≈1 mm) Soma scalp. Points below the fiducial plane are ignored because the ds000117 T1s are defaced. The fiducial-only fit and ICP at fiducial weights 2 and 10 are all reported; the best one with mean landmark error ≤ 5 mm is used. |
| EEG | `soma.sourcemap.eeg` | 1–40 Hz, epochs −200…800 ms, least-squares EOG regression, bad channels found after the regression and pooled over runs, one average-reference projector for all runs, 150 µV rejection, shrunk pre-stimulus noise covariance. Faces (famous + unfamiliar) vs scrambled. |
| Inverse | `soma.sourcemap.inverse` | `oct6` cortical source space on the subject's white surface, MNE BEM forward model (σ = 0.3 / 0.006 / 0.3 S/m), dSPM (SNR 3, loose 0.2, depth 0.8), mean over 130–200 ms (the face-sensitive N170). |
| Regions | `soma.sourcemap.regions` | Desikan-Killiany (`aparc`) on the subject's own annotation; Schaefer 2018 (200 and 400 parcels, 7 networks) after morphing to fsaverage. Region names match yabplot (`L_bankssts`, `7Networks_LH_Vis_1`, …). |
| Uncertainty | `soma.sourcemap.uncertainty` | 20 head models, each surface displaced along its normal by a smooth random field with Soma's mean error (inner skull 1.35 mm, shaped by the bundled per-vertex error map; outer skull 1.58 mm; scalp 1.13 mm), re-nested, re-solved and re-inverted with the same settings. Per region: SD, SD / value, and how often a top-10 % region stays top-10 %. Plus one deterministic rerun with the outer skull 2.5 mm further in. |
| Figures | `soma.sourcemap.figures` | yabplot region maps (value, uncertainty, regions moving < 10 %), the map on the subject's inflated surface, the head model with electrodes, evoked responses, top regions with error bars. |

## Running it

Needs FreeSurfer (recon-all on the subject, and its fsaverage), SynthSeg (`~/soma-tools`), the
trained M33 inner-skull models (`reports/milestone33/...` in a Soma checkout), and
`pip install -e ".[sourcemap]"` for pyvista + yabplot.

```bash
recon-all -s sub-01 -i sub-01_ses-mri_T1w.nii.gz -sd <subjects_dir> -all -no-v8   # 16 GB Macs: -no-v8
SOMA_CHECKOUT=$PWD soma sourcemap run --config configs/sourcemap-ds000117.yaml
```

Every stage caches its result under `<output>/<subject>/`; rerunning resumes. `summary.json`
holds every number, `regions.json` the per-region values and their uncertainty.

## Notes from the ds000117 run

- The BIDS `events.tsv` onsets already sit ~34 ms after the trigger (projector delay included),
  so no extra shift is applied.
- MNE's `EOGRegression` requires an average reference first; here the bad channels of all runs
  must be known before the reference, so the pipeline uses its own (equivalent) regression.
- FreeSurfer 8's `mri_synthstrip` tried to use 34 GB on a 16 GB Mac; `-no-v8` avoids it.
- On sub-01 the T1 bone band ends about 2.5 mm inside the calibrated outer skull over the upper
  head, which is why the outer-skull sensitivity rerun is there.
- Most electrodes sit ~2 mm inside the modelled scalp after coregistration; the digitized
  ear-to-ear distance (149 mm) is shorter than on the scan (157 mm). MNE projects electrodes onto
  the scalp, so this is reported, not tuned away.

## Group run (all 16 subjects)

```bash
SOMA_CHECKOUT=$PWD soma sourcemap batch --config configs/sourcemap-ds000117-group.yaml --subjects 1-16
```

For each subject the batch downloads the T1 and all six runs from the public OpenNeuro bucket
(about 5.3 GB per subject, so about 84 GB for all 16), runs FreeSurfer `recon-all -no-v8`, then
the full pipeline. Every step is resumable, and a failing subject is recorded in
`batch-status.json` and skipped. recon-all and the pipeline take a machine-wide lock
(`<bids parent>/locks/heavy-job.lock`, a directory with `owner.json`), so other heavy jobs on the
same machine can wait their turn by taking the same lock.

`soma sourcemap group` (also run at the end of the batch) compares faces and scrambled source
strength per atlas region across subjects with a paired, exact sign-flip permutation test
(family-wise corrected with max-|t|, and FDR). dSPM magnitudes are positive, so the contrast map
itself is shown as a group mean, not tested against zero. The test is repeated with every
subject's head-model draw `k`, and each region reports in what share of head models it stays
significant. Output: `group/group.json` and `group/figures/`.
