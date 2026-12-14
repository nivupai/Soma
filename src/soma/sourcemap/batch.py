"""Run the source-map pipeline over many subjects, resumably and one heavy job at a time.

Per subject: download (OpenNeuro S3, no account needed) -> FreeSurfer recon-all -> ``soma
sourcemap run``. Each step leaves a marker, so the batch can be killed and started again and
only unfinished work is redone. A failing subject is recorded and the batch moves on.

Heavy steps (recon-all and the pipeline itself) take a machine-wide lock: a directory created
atomically next to the data. Other jobs on the same machine (for example another validation
run) can take the same lock to avoid running at the same time. A lock whose owner process is
gone is broken automatically.
"""

import json
import os
import re
import shlex
import socket
import subprocess
import time
import traceback
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from soma.sourcemap.config import SourceMapConfig, expand

S3 = "https://s3.amazonaws.com/openneuro.org"


def log(message: str) -> None:
    print(f"[sourcemap-batch {time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


# --- machine-wide lock for heavy jobs ------------------------------------------------------


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class LockBusy(RuntimeError):
    """Raised by ``heavy_lock(..., wait=False)`` when someone else holds the lock."""


@contextmanager
def heavy_lock(
    lock_dir: Path, job: str, poll_s: float = 30.0, *, wait: bool = True
) -> Iterator[None]:
    """Hold ``lock_dir`` while the block runs; wait (polling) while someone else holds it.

    With ``wait=False`` a lock held by a live process raises ``LockBusy`` instead."""
    lock_dir.parent.mkdir(parents=True, exist_ok=True)
    owner = lock_dir / "owner.json"
    announced = False
    while True:
        try:
            lock_dir.mkdir()
            break
        except FileExistsError:
            try:
                info = json.loads(owner.read_text())
            except (OSError, ValueError):
                info = {}
            same_host = info.get("host") == socket.gethostname()
            pid = int(info.get("pid", 0) or 0)
            if same_host and pid and not _alive(pid):
                log(f"Breaking stale lock left by pid {pid} ({info.get('job')})")
                owner.unlink(missing_ok=True)
                lock_dir.rmdir()
                continue
            if not wait:
                raise LockBusy(str(info.get("job", "unknown"))) from None
            if not announced:
                log(f"Waiting for the heavy-job lock held by {info.get('job', 'unknown')}")
                announced = True
            time.sleep(poll_s)
    owner.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "job": job,
                "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            }
        )
    )
    try:
        yield
    finally:
        owner.unlink(missing_ok=True)
        try:
            lock_dir.rmdir()
        except OSError:
            pass


# --- download ------------------------------------------------------------------------------


def s3_list(dataset: str, prefix: str) -> list[tuple[str, int]]:
    """(key, size) of every object under ``dataset/prefix`` in the public OpenNeuro bucket."""
    out: list[tuple[str, int]] = []
    token = None
    while True:
        query = {"list-type": "2", "prefix": f"{dataset}/{prefix}"}
        if token:
            query["continuation-token"] = token
        url = f"{S3}?{urllib.parse.urlencode(query)}"
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 (fixed host)
            body = response.read().decode()
        for key, size in re.findall(r"<Key>(.*?)</Key>.*?<Size>(\d+)</Size>", body, re.S):
            out.append((key, int(size)))
        match = re.search(r"<NextContinuationToken>(.*?)</NextContinuationToken>", body)
        if not match:
            return out
        token = match.group(1)


def wanted(key: str, subject: str, runs: tuple[int, ...]) -> bool:
    name = key.rsplit("/", 1)[-1]
    if f"/{subject}/ses-mri/anat/" in key:
        return name.endswith(("_T1w.nii.gz", "_T1w.json"))
    if f"/{subject}/ses-meg/" not in key:
        return False
    match = re.search(r"_run-(\d+)_", name)
    return match is None or int(match.group(1)) in runs


def download_subject(
    bids_root: Path, dataset: str, subject: str, runs: tuple[int, ...], retries: int = 4
) -> dict[str, Any]:
    keys = [
        (k, s)
        for prefix in (f"{subject}/ses-mri/anat/", f"{subject}/ses-meg/")
        for k, s in s3_list(dataset, prefix)
        if wanted(k, subject, runs)
    ]
    fetched, total = 0, 0
    for key, size in keys:
        target = bids_root / key.split("/", 1)[1]
        total += size
        if target.exists() and target.stat().st_size == size:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(f"{target.name}.{os.getpid()}.part")  # two workers may race
        for attempt in range(retries):
            try:
                url = f"{S3}/{urllib.parse.quote(key)}"
                with urllib.request.urlopen(url, timeout=120) as response, part.open("wb") as fh:  # noqa: S310
                    while chunk := response.read(1 << 22):
                        fh.write(chunk)
                if part.stat().st_size != size:
                    raise OSError(f"{key}: got {part.stat().st_size} bytes, expected {size}")
                part.replace(target)
                fetched += 1
                break
            except OSError as error:
                log(f"Download {key} failed ({error}); retry {attempt + 1} of {retries}")
                time.sleep(5 * 2**attempt)
        else:
            raise RuntimeError(f"Could not download {key}")
    for name in ("dataset_description.json", "participants.tsv"):
        target = bids_root / name
        if not target.exists():
            urllib.request.urlretrieve(f"{S3}/{dataset}/{name}", target)  # noqa: S310
    return {"files": len(keys), "downloaded": fetched, "bytes": total}


# --- recon-all -----------------------------------------------------------------------------


def recon_done(subjects_dir: Path, subject: str) -> bool:
    status = subjects_dir / subject / "scripts" / "recon-all-status.log"
    if not status.exists():
        return False
    lines = status.read_text(errors="replace").strip().splitlines()
    return bool(lines) and "finished without error" in lines[-1]


def recon_command(config: SourceMapConfig, threads: int, extra: str) -> list[str]:
    cmd = [
        "recon-all",
        "-s",
        config.subject,
        "-sd",
        str(config.fs_subjects),
        "-all",
        "-threads",
        str(threads),
    ]
    if not (config.fs_subjects / config.subject / "mri" / "orig" / "001.mgz").exists():
        cmd[3:3] = ["-i", str(config.t1)]
    return cmd + shlex.split(extra)


def run_recon(config: SourceMapConfig, threads: int, extra: str) -> None:
    from soma.sourcemap.headmodel import freesurfer_env

    env = freesurfer_env(config.skull.freesurfer_home, config.skull.fs_license)
    # keep FreeSurfer's scratch files next to the data (external drive), not on the system disk
    scratch = config.fs_subjects / ".soma-tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(scratch)
    subject_dir = config.fs_subjects / config.subject
    if subject_dir.exists() and not recon_done(config.fs_subjects, config.subject):
        # an interrupted run: restart cleanly (recon-all refuses -i on an existing subject)
        lock = subject_dir / "scripts" / "IsRunning.lh+rh"
        lock.unlink(missing_ok=True)
    config.fs_subjects.mkdir(parents=True, exist_ok=True)
    cmd = recon_command(config, threads, extra)
    log("recon-all: " + " ".join(shlex.quote(c) for c in cmd))
    subprocess.run(cmd, env=env, check=True)
    if not recon_done(config.fs_subjects, config.subject):
        raise RuntimeError(f"recon-all for {config.subject} did not finish without error")


def recon_lock(subjects_dir: Path, subject: str) -> Path:
    """Per-subject lock so two processes never run recon-all on the same subject."""
    return subjects_dir / ".soma-locks" / f"recon-{subject}.lock"


def run_recon_worker(
    config: SourceMapConfig,
    subjects: list[str],
    *,
    dataset: str = "ds000117",
    recon_threads: int = 4,
    recon_extra: str = "-no-v8",
) -> dict[str, Any]:
    """Extra worker: download + recon-all only, outside the heavy-job lock.

    Runs next to ``run_batch`` to get recon-all done ahead of it. Subjects whose recon is done
    or running elsewhere are skipped; the batch then finds the recon finished. Status goes to
    ``recon-worker-status.json`` (the batch keeps ``batch-status.json``).
    """
    root = expand(config.output)
    root.mkdir(parents=True, exist_ok=True)
    status_path = root / "recon-worker-status.json"
    status: dict[str, Any] = {"pid": os.getpid(), "subjects": {}}

    def save(subject: str, **fields: Any) -> None:
        status["subjects"].setdefault(subject, {}).update(
            fields, updated=time.strftime("%Y-%m-%dT%H:%M:%S%z")
        )
        status_path.write_text(json.dumps(status, indent=1))

    for subject in subjects:
        cfg = replace(config, subject=subject)
        if recon_done(cfg.fs_subjects, subject):
            continue
        try:
            with heavy_lock(
                recon_lock(cfg.fs_subjects, subject), f"recon worker {subject}", wait=False
            ):
                if recon_done(cfg.fs_subjects, subject):
                    continue
                log(f"recon worker {subject}: download")
                download_subject(cfg.bids, dataset, subject, cfg.eeg.runs)
                save(subject, step="recon-all")
                started = time.time()
                run_recon(cfg, recon_threads, recon_extra)
                save(subject, step="done", recon_hours=round((time.time() - started) / 3600, 2))
        except LockBusy:
            log(f"recon worker {subject}: recon-all already running elsewhere; skipping")
        except Exception as error:  # noqa: BLE001
            log(f"recon worker {subject}: FAILED: {error}")
            save(subject, step="failed", error=f"{type(error).__name__}: {error}")
    return status


def _run_child(config: SourceMapConfig, make_figures: bool) -> None:
    from soma.sourcemap.pipeline import run

    run(config, make_figures=make_figures)


def run_isolated(config: SourceMapConfig, make_figures: bool) -> dict[str, Any]:
    """Run one subject's pipeline in a fresh (spawned) process and return its summary."""
    import multiprocessing

    process = multiprocessing.get_context("spawn").Process(
        target=_run_child, args=(config, make_figures)
    )
    process.start()
    process.join()
    if process.exitcode != 0:
        raise RuntimeError(f"pipeline process for {config.subject} exited with {process.exitcode}")
    summary: dict[str, Any] = json.loads((config.out / "summary.json").read_text())
    return summary


# --- the batch -----------------------------------------------------------------------------


def run_batch(
    config: SourceMapConfig,
    subjects: list[str],
    *,
    dataset: str = "ds000117",
    lock_dir: Path | None = None,
    recon_threads: int = 4,
    recon_extra: str = "-no-v8",
    make_figures: bool = True,
    group: bool = True,
    isolate: bool = True,
) -> dict[str, Any]:
    """``isolate`` runs each subject's pipeline in a fresh process, so memory held by MNE and
    the plotting libraries is returned between subjects (a long batch otherwise grows)."""
    from soma.sourcemap.pipeline import run

    root = expand(config.output)
    root.mkdir(parents=True, exist_ok=True)
    status_path = root / "batch-status.json"
    status: dict[str, Any] = (
        json.loads(status_path.read_text()) if status_path.exists() else {"subjects": {}}
    )
    lock = lock_dir or (config.bids.parent / "locks" / "heavy-job.lock")

    def save(subject: str, **fields: Any) -> None:
        entry = status["subjects"].setdefault(subject, {})
        entry.update(fields, updated=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        status_path.write_text(json.dumps(status, indent=1))

    def process(subject: str, wait_for_recon: bool) -> bool:
        """Run one subject; False when its recon-all is busy elsewhere and it was deferred."""
        cfg = replace(config, subject=subject)
        if (cfg.out / "summary.json").exists() and (cfg.out / "regions-conditions.json").exists():
            save(subject, step="done")
            return True
        try:
            save(subject, step="download", error=None)
            log(f"{subject}: download")
            save(subject, download=download_subject(cfg.bids, dataset, subject, cfg.eeg.runs))
            if not recon_done(cfg.fs_subjects, subject):
                try:
                    with heavy_lock(
                        recon_lock(cfg.fs_subjects, subject),
                        f"sourcemap recon-all {subject}",
                        wait=wait_for_recon,
                    ):
                        if not recon_done(cfg.fs_subjects, subject):
                            save(subject, step="recon-all")
                            with heavy_lock(lock, f"sourcemap recon-all {subject}"):
                                started = time.time()
                                run_recon(cfg, recon_threads, recon_extra)
                                save(subject, recon_hours=round((time.time() - started) / 3600, 2))
                except LockBusy as busy:
                    log(f"{subject}: recon-all is running elsewhere ({busy}); coming back later")
                    save(subject, step="waiting for recon-all elsewhere")
                    return False
            save(subject, step="pipeline")
            with heavy_lock(lock, f"sourcemap pipeline {subject}"):
                log(f"{subject}: source-map pipeline")
                summary = (
                    run_isolated(cfg, make_figures)
                    if isolate
                    else run(cfg, make_figures=make_figures)
                )
            save(subject, step="done", wall_min=round(summary["wall_s"] / 60, 1))
        except Exception as error:  # noqa: BLE001 (record and move on to the next subject)
            log(f"{subject}: FAILED: {error}")
            save(subject, step="failed", error=f"{type(error).__name__}: {error}")
            (root / subject).mkdir(parents=True, exist_ok=True)
            (root / subject / "batch-error.txt").write_text(traceback.format_exc())
        return True

    deferred = [s for s in subjects if not process(s, wait_for_recon=False)]
    for subject in deferred:
        process(subject, wait_for_recon=True)

    result: dict[str, Any] = {"status": status}
    if group:
        from soma.sourcemap.group import run_group
        from soma.sourcemap.group_figures import group_figures

        log("Group: paired faces vs scrambled test across subjects")
        group_result = run_group(root, subjects, list(config.regions.atlases))
        result["group"] = {
            "subjects": group_result["subjects"],
            "missing": group_result["missing"],
        }
        if make_figures:
            result["figures"] = group_figures(group_result, root / "group" / "figures", config)
    return result


__all__ = [
    "LockBusy",
    "download_subject",
    "heavy_lock",
    "recon_command",
    "recon_done",
    "recon_lock",
    "run_batch",
    "run_isolated",
    "run_recon_worker",
    "s3_list",
    "wanted",
]
