"""MRI + EEG in, brain map out: Soma head model -> EEG inverse -> atlas region maps.

The pipeline has five stages, each cached on disk so a run can be stopped and resumed:

1. ``headmodel``: Soma's skull and scalp surfaces from the T1 (FreeSurfer watershed, the sealed
   v2 calibration offsets, and the learned inner-skull refinement), turned into a 3-layer BEM.
2. ``coreg``: digitized EEG electrodes registered to the MRI (BIDS fiducials, then ICP on the
   scalp).
3. ``eeg``: preprocessing, epochs, evoked responses and the noise covariance.
4. ``inverse``: forward model and minimum-norm inverse (dSPM by default) on the cortex.
5. ``regions`` / ``uncertainty`` / ``figures``: source values per atlas region (FreeSurfer aparc
   and Schaefer 2018), how much each region moves when the skull and scalp are perturbed by
   Soma's measured surface error, and yabplot figures.

Nothing here is a clinical tool. The skull model's readiness label is NOT_READY until the
independent CERMEP test is done; every output says so.
"""

from soma.sourcemap.config import SourceMapConfig, load_config

__all__ = ["SourceMapConfig", "load_config"]
