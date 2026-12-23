"""The entered root cannot be left.

A probe inside the root tries the classic ways out: an inherited directory
descriptor, chroot into a subdirectory followed by climbing past the root, and
setns into its own mount namespace. None may reach a file above the root.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Callable, Optional

import pytest

from .support import UnrootRunner, create_rootfs, find_static_busybox, run_command


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.name != "posix" or not sys.platform.startswith("linux"),
        reason="Unroot E2E requires Linux",
    ),
]

PROBE_SOURCE = Path(__file__).with_name("helpers") / "root_escape.c"


@pytest.fixture
def escape_probe(
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> Path:
    compiler = shutil.which(os.environ.get("CC", "cc")) or shutil.which("gcc")
    require_capability(
        compiler is not None,
        "a C compiler is required for the root escape probe",
        "root_escape",
    )
    assert compiler is not None
    probe = tmp_path / "root_escape"
    built = run_command(
        [compiler, "-static", "-O1", "-Wall", "-Wextra", "-o", str(probe), str(PROBE_SOURCE)]
    )
    require_capability(
        built.returncode == 0,
        "a static C toolchain is required for the root escape probe:\n"
        + built.diagnostic(),
        "root_escape",
    )
    return probe


def _marker(tmp_path: Path) -> Path:
    marker = tmp_path / "outside-marker"
    marker.write_text("host\n", encoding="utf-8")
    return marker


def test_single_id_root_cannot_be_left(
    unroot: UnrootRunner,
    tmp_path: Path,
    escape_probe: Path,
) -> None:
    root = create_rootfs(tmp_path / "root", find_static_busybox())
    shutil.copy2(escape_probe, root / "root_escape")
    result = unroot.run(
        "enter", "--single", str(root), "--", "/root_escape", str(_marker(tmp_path))
    ).assert_ok()
    assert result.stdout.strip() == "CONTAINED", result.diagnostic()


def test_rich_root_cannot_be_left(
    unroot: UnrootRunner,
    managed_rootfs: Path,
    tmp_path: Path,
    escape_probe: Path,
) -> None:
    shutil.copy2(escape_probe, managed_rootfs / "root_escape")
    result = unroot.run(
        "enter", str(managed_rootfs), "--", "/root_escape", str(_marker(tmp_path))
    ).assert_ok()
    assert result.stdout.strip() == "CONTAINED", result.diagnostic()
