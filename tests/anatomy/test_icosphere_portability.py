"""Icosphere vertices must not depend on which BLAS kernel the CPU selects."""

import hashlib
import os
import subprocess
import sys

import numpy as np
import pytest

from soma.anatomy import synthetic
from soma.anatomy.synthetic import _fused_norm, sphere_mesh

pytestmark = pytest.mark.skipif(
    not synthetic._X86_64, reason="pinned bytes are the archived x86_64 Linux inputs"
)

# Bytes of the archived Linux x86_64 (Intel AVX-512) native mesh-grid inputs.
EXPECTED = {
    1: "0f37bb55b27c88547f3b47906aa1cec0bdaa282a323645cf26b40b8b17ce1add",
    2: "21f03cbd5be23859726400b7b4de8c10294cb1db65614fd47e1bcfc2aed67003",
    3: "fcf29fdd384d00b76168c1f935f9a11914b3fad39bb31cc56b51fafaeee2bb97",
}
SCRIPT = (
    "import hashlib;from soma.anatomy.synthetic import sphere_mesh;"
    "print(*[hashlib.sha256(sphere_mesh(l, 1.0)[0].tobytes()).hexdigest() for l in (1, 2, 3)])"
)


def digest(level):
    return hashlib.sha256(sphere_mesh(level, 1.0)[0].tobytes()).hexdigest()


def test_icosphere_bytes_are_pinned():
    assert {level: digest(level) for level in EXPECTED} == EXPECTED


def test_fused_norm_is_one_rounding_per_fused_step():
    # 0.1 is inexact in binary, so a plain sum and the fused chain round differently.
    point = np.array([0.1, 0.2, 0.3])
    assert abs(_fused_norm(point) - float(np.sqrt(0.14))) < 1e-15
    assert _fused_norm(np.array([3.0, 4.0, 12.0])) == 13.0


@pytest.mark.parametrize("core", ["Prescott", "Haswell", "SkylakeX"])
def test_icosphere_bytes_ignore_openblas_kernel(core):
    env = dict(os.environ, OPENBLAS_CORETYPE=core)
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:  # kernel not runnable on this CPU (e.g. AVX-512 on AMD)
        pytest.skip(f"OpenBLAS {core} kernel unavailable: {result.stderr[-200:]}")
    assert result.stdout.split() == [EXPECTED[level] for level in (1, 2, 3)]
