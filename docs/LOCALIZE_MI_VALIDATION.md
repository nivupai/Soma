# EEG source localization against ground truth: Localize-MI

**Status: interim, 2 of 7 people (17 of 61 sessions).** Paused on 2026-12-13 to free the machine
for another run. No head-model uncertainty (Monte Carlo) draws exist yet. Do not quote these
numbers as a final result. Research use only; the skull model's readiness label stays NOT_READY.

## Question

When the true source is known, how far off is Soma's EEG source estimate, and how much does
Soma's own head model matter compared with the dataset's head model and a generic template?

## Data

Localize-MI (Mikulan et al. 2020, Sci Data 7:127, doi:10.12751/g-node.1cc1ae, CC BY-NC-SA 4.0):
256-channel EEG recorded while a pair of adjacent intracerebral contacts delivered single pulses;
7 people, 61 sessions. No data or per-person derived files are stored in this repository.

**The archive needs a correction.** The DOI zip holds the same electrode file for all seven people.
The authors fixed this in their own repository (commit `d7a123d`): electrode files of sub-02 to
sub-07, all seven forward models and one transform. We use those files. After the correction,
electrodes agree with the authors' forward models within 0.01 mm in all seven people.

## Method

* Average the epochs; take the stimulation-artifact peak (largest global field power within 2 ms).
* Localize that instant with one free dipole, and with the MNE, dSPM and eLORETA maximum on a 5 mm
  volume grid and on the dataset's cortical surface. One fixed setting for every session.
* Error: distance in mm to the midpoint of the stimulated contact pair, in the person's MRI space.
* Head models: Soma (from the defaced T1), the dataset's own surfaces (from the original MRI), and
  fsaverage scaled to the electrodes only. All are 3-layer BEMs with the same conductivities.
* All head models pass the same exact nesting check as `soma sourcemap`.

Check of the physics: with the dataset's surfaces, our forward solution for sub-01 matches the
authors' (correlation 1.000, gain ratio 1.000).

## Interim results

Error in mm, mean / median. Equal channel weighting (main results).

| Method | Person | Dataset model | Soma model | Template |
|---|---|---|---|---|
| Dipole | sub-01 (11 sessions) | 9.1 / 7.2 | 10.6 / 8.4 | 12.9 / 12.8 |
| Dipole | sub-02 (6 sessions) | 13.9 / 12.8 | 15.1 / 15.5 | 17.7 / 17.4 |
| **Dipole** | **both (17)** | **10.8 / 12.2** | **12.2 / 12.2** | **14.6 / 13.7** |
| Volume MNE | both | 32.0 / 30.2 | 27.2 / 27.8 | 32.5 / 31.6 |
| Volume dSPM | both | 31.0 / 29.9 | 34.1 / 35.2 | 35.3 / 34.4 |
| Volume eLORETA | both | 24.0 / 24.0 | 23.7 / 18.2 | 27.2 / 22.7 |
| Surface MNE | both | 32.3 / 33.3 | 27.7 / 26.9 | not run |
| Surface dSPM | both | 25.9 / 25.3 | 23.0 / 23.3 | not run |
| Surface eLORETA | both | 25.6 / 23.5 | 22.2 / 22.2 | not run |

The nearest grid point is on average 2.6 mm (volume) and 1.8 mm (surface) from the site.

Same sessions, whitened with the pre-stimulus noise covariance as in the paper (secondary):

| Method | Dataset model | Soma model | Template |
|---|---|---|---|
| Dipole | 20.9 / 18.2 | 20.7 / 16.6 | 25.8 / 24.2 |
| Volume MNE | 37.2 / 37.4 | 32.4 / 29.6 | 36.1 / 31.6 |
| Volume dSPM | 21.5 / 22.6 | 24.1 / 24.9 | 22.6 / 22.8 |
| Volume eLORETA | 34.3 / 25.8 | 31.7 / 27.8 | 38.0 / 34.3 |
| Surface MNE | 36.7 / 36.5 | 41.6 / 38.2 | not run |
| Surface dSPM | 20.2 / 21.9 | 22.2 / 22.9 | not run |
| Surface eLORETA | 34.0 / 30.1 | 27.7 / 25.4 | not run |

What this suggests so far, in two people:

* The single dipole is the closest method. Its mean error is smallest with the dataset's model,
  1.4 mm larger with Soma's and 3.8 mm larger with the template, in the same order in both people.
* For the distributed methods no head model wins consistently.

## Limits

* **Two people are not a sample.** Sessions repeat the same sites at different currents (sub-01: 11
  sessions, 6 sites; sub-02: 6 sessions, 3 sites), so 17 sessions are not 17 independent tests.
* **The channel weighting was chosen after seeing errors.** The first run used whitening, and one
  dipole explained only about 60 % of the whitened field. Equal weighting was then made the main
  analysis on goodness of fit, after the first errors of sub-01 and sub-04 had been seen. It helps
  the dipole and eLORETA and hurts volume dSPM. Both versions are reported for that reason.
* **The template is not a fully independent rival.** It is fitted to the electrodes, which sit about
  10 mm above the scalp in the other two models, so it is probably somewhat too large.
* **sub-02 misses in one direction** (about 9 mm in x and 10 mm in y with the dataset's model) under
  every head model. That may point to electrode/MRI registration; it has not been tested.

## The paper's 5.4 mm

The paper's figure is the best of 4,800 settings per session, chosen with the true location, with
the search limited to the stimulated hemisphere. It is not comparable with the tables above. The
nearest equivalent here is an oracle: the best of 84 settings, whitened, stimulated side only.

| Oracle (whole 2 ms window) | Dataset model | Soma model |
|---|---|---|
| sub-01 | 11.5 / 9.5 | 10.8 / 10.2 |
| sub-02 | 36.1 / 19.0 | 34.3 / 17.1 |
| both | 20.2 / 14.9 | 19.1 / 13.7 |

**The sub-02 mean is distorted by an instant-selection problem.** At site X'1-X'2 (two sessions, 71
and 73 mm) the window maximum falls at 0.62 ms, on the switch between the two pulse phases. A check
of the 71 mm session at the artifact peak, with the authors' forward model, gives 18.7 mm. The code
now also reports `oracle-at-peak`, which uses the same instant as every other method. This was added
after seeing the result, so both will be reported; sub-01 and sub-02 must be rerun to fill it in.

## Resume

```
soma validate localize-mi --subjects 1-7 --draws 20
```

Finished people, head models and draws are skipped. To add `oracle-at-peak` for sub-01 and sub-02,
first move their `dataset.json` and `soma.json` aside. Remaining: sub-03 to sub-07, then 20 Monte
Carlo head-model draws for all seven, then the final table.
