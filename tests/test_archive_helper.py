import io
import json
import os
import select
import struct
import subprocess
import tarfile
from pathlib import Path
from typing import Optional

import pytest


pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="unroot-util descriptor tests require POSIX"
)


@pytest.mark.parametrize("mode", [0o775, 0o700, 0o555])
@pytest.mark.parametrize("root_last", [False, True])
@pytest.mark.parametrize("mask", [0o002, 0o022])
def test_unpack_restores_precreated_root_metadata(tmp_path, mode, root_last, mask):
    helper = Path(__file__).parents[1] / "bin" / "unroot-util"
    root = tmp_path / "root"
    root.mkdir(mode=0o755)
    (root / "existing").write_bytes(b"keep")
    archive_path = tmp_path / "input.tar"
    directory = tarfile.TarInfo("./")
    directory.type, directory.mode = tarfile.DIRTYPE, mode
    directory.uid, directory.gid = os.getuid(), os.getgid()
    directory.mtime = 1234567890
    directory.pax_headers = {"SCHILY.xattr.user.root": "saved"}
    payload = tarfile.TarInfo("child")
    payload.uid, payload.gid = os.getuid(), os.getgid()
    payload.size = 2
    existing = tarfile.TarInfo("existing")
    existing.uid, existing.gid = os.getuid(), os.getgid()
    existing.size = 2
    with tarfile.open(archive_path, "w", format=tarfile.PAX_FORMAT) as archive:
        if not root_last:
            archive.addfile(directory)
        archive.addfile(payload, io.BytesIO(b"ok"))
        archive.addfile(existing, io.BytesIO(b"no"))
        if root_last:
            archive.addfile(directory)
    try:
        with archive_path.open("rb") as source:
            result = subprocess.run(
                [str(helper), "archive", "unpack", "--fd", str(source.fileno())],
                cwd=root, pass_fds=(source.fileno(),), capture_output=True, text=True, umask=mask,
            )
        assert result.returncode == 0, result.stderr
        assert root.stat().st_mode & 0o777 == mode
        assert int(root.stat().st_mtime) == directory.mtime
        assert os.getxattr(root, "user.root") == b"saved"
        assert (root / "child").read_bytes() == b"ok"
        assert (root / "existing").read_bytes() == b"keep"
    finally:
        root.chmod(0o700)


@pytest.mark.parametrize("operation", ["unpack", "apply-layer"])
@pytest.mark.parametrize("root_name", [".", "./", "././", "././/"])
def test_archive_preserves_root_directory_metadata(tmp_path: Path, root_name: str, operation: str) -> None:
    helper = Path(__file__).parents[1] / "bin" / "unroot-util"
    root = tmp_path / "root"
    root.mkdir(mode=0o755)
    (root / ".unroot").mkdir()
    (root / ".unroot" / "keep").write_text("metadata", encoding="utf-8")
    for index, mode in enumerate((0o750, 0o700)):
        archive_path = tmp_path / f"layer-{index}.tar"
        timestamp = 1234567890 + index
        with tarfile.open(archive_path, "w", format=tarfile.PAX_FORMAT) as archive:
            entry = tarfile.TarInfo(root_name)
            entry.type = tarfile.DIRTYPE
            entry.mode = mode
            entry.uid, entry.gid = os.getuid(), os.getgid()
            entry.mtime = timestamp
            entry.pax_headers = {"SCHILY.xattr.user.layer": str(index)}
            mask = "r-x" if index == 0 else "---"
            entry.pax_headers["SCHILY.acl.access"] = (
                f"user::rwx,user:{12345 + index}:r--,group::{mask},"
                f"mask::{mask},other::---"
            )
            archive.addfile(entry)
            payload = tarfile.TarInfo(f"file-{index}")
            payload.size = 2
            payload.uid, payload.gid = os.getuid(), os.getgid()
            archive.addfile(payload, io.BytesIO(b"ok"))
        with archive_path.open("rb") as source:
            result = _run_helper(helper, [operation], source.fileno(), root)
        assert result.returncode == 0, result.stderr
        info = root.stat()
        assert info.st_mode & 0o777 == mode
        assert (info.st_uid, info.st_gid) == (os.getuid(), os.getgid())
        assert int(info.st_mtime) == timestamp
        assert os.getxattr(root, "user.layer") == str(index).encode()
        acl = os.getxattr(root, "system.posix_acl_access")
        assert (2, 4, 12345 + index) in list(struct.iter_unpack("<HHI", acl[4:]))
        assert (root / f"file-{index}").read_bytes() == b"ok"
    assert (root / ".unroot" / "keep").read_text() == "metadata"


@pytest.mark.parametrize("root_name,kind", [
    (".", tarfile.REGTYPE),
    *[(name, kind) for name in (".", "./", "././")
      for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE)],
])
def test_oci_layer_rejects_non_directory_root_before_writing(
    tmp_path: Path, root_name: str, kind: bytes
) -> None:
    helper = Path(__file__).parents[1] / "bin" / "unroot-util"
    root = tmp_path / "root"
    root.mkdir()
    archive_path = tmp_path / "layer.tar"
    with tarfile.open(archive_path, "w") as archive:
        payload = tarfile.TarInfo("should-not-be-written")
        archive.addfile(payload)
        entry = tarfile.TarInfo(root_name)
        entry.type = kind
        if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            entry.linkname = "should-not-be-written"
        archive.addfile(entry)
    with archive_path.open("rb") as source:
        result = _run_helper(helper, ["apply-layer"], source.fileno(), root)
    assert result.returncode != 0
    assert not list(root.iterdir())


def test_oci_root_permissions_are_applied_after_children(tmp_path: Path) -> None:
    helper = Path(__file__).parents[1] / "bin" / "unroot-util"
    root = tmp_path / "root"
    root.mkdir()
    archive_path = tmp_path / "layer.tar"
    with tarfile.open(archive_path, "w") as archive:
        directory = tarfile.TarInfo("./")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o555
        directory.uid, directory.gid = os.getuid(), os.getgid()
        archive.addfile(directory)
        payload = tarfile.TarInfo("child")
        payload.uid, payload.gid = os.getuid(), os.getgid()
        payload.size = 2
        archive.addfile(payload, io.BytesIO(b"ok"))
    try:
        with archive_path.open("rb") as source:
            result = _run_helper(helper, ["apply-layer"], source.fileno(), root)
        assert result.returncode == 0, result.stderr
        assert root.stat().st_mode & 0o777 == 0o555
        assert (root / "child").read_bytes() == b"ok"
    finally:
        root.chmod(0o700)


def _run_helper(
    helper: Path, arguments: list[str], descriptor: int, cwd: Path
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["LC_ALL"] = "C"
    return subprocess.run(
        [
            str(helper), "archive", arguments[0], "--fd", str(descriptor),
            *arguments[1:],
        ],
        cwd=cwd,
        env=environment,
        pass_fds=(descriptor,),
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _inspect_filesystem(
    helper: Path, directory: Path
) -> subprocess.CompletedProcess[str]:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return subprocess.run(
            [str(helper), "filesystem", "inspect", "--fd", str(descriptor)],
            pass_fds=(descriptor,),
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    finally:
        os.close(descriptor)


def _run_with_terminal(
    command: list[str],
    cwd: Path,
    pass_fds: tuple[int, ...] = (),
    progress_option: bool = False,
    progress_style: str = "ascii-color",
    environment: Optional[dict[str, str]] = None,
    columns: int = 80,
) -> tuple[subprocess.CompletedProcess[str], str]:
    import fcntl
    import pty
    import struct
    import termios

    master, slave = pty.openpty()
    fcntl.ioctl(
        slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0)
    )
    if progress_option:
        command = [
            *command,
            "--progress-fd",
            str(slave),
            "--progress-style",
            progress_style,
        ]
    child_environment = {**os.environ, "LC_ALL": "C"}
    if environment:
        child_environment.update(environment)
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=child_environment,
        pass_fds=(*pass_fds, slave),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if progress_option else slave,
    )
    os.close(slave)
    progress = bytearray()
    while process.poll() is None:
        readable, _, _ = select.select([master], [], [], 0.1)
        if readable:
            try:
                progress.extend(os.read(master, 4096))
            except OSError:
                break
    stdout, stderr = process.communicate()
    while True:
        try:
            data = os.read(master, 4096)
        except OSError:
            break
        if not data:
            break
        progress.extend(data)
    os.close(master)
    result = subprocess.CompletedProcess(
        command, process.returncode, stdout, stderr or ""
    )
    return result, progress.decode(errors="replace")


def _run_helper_with_progress(
    helper: Path,
    arguments: list[str],
    descriptor: int,
    cwd: Path,
    progress_style: str = "ascii-color",
    environment: Optional[dict[str, str]] = None,
    columns: int = 80,
) -> tuple[subprocess.CompletedProcess[str], str]:
    command = [
        str(helper),
        "archive",
        arguments[0],
        "--fd",
        str(descriptor),
        *arguments[1:],
    ]
    return _run_with_terminal(
        command,
        cwd,
        pass_fds=(descriptor,),
        progress_option=True,
        progress_style=progress_style,
        environment=environment,
        columns=columns,
    )


def test_filesystem_helper_verifies_archive_metadata_support(tmp_path: Path) -> None:
    root = Path(__file__).parents[1]
    helper = root / "bin" / "unroot-util"
    assert helper.is_file(), "build unroot-util before running helper tests"

    result = _inspect_filesystem(helper, tmp_path)

    assert result.returncode == 0, result.stderr
    protocol, report = result.stdout.split(" ", 1)
    assert protocol == "unroot-filesystem-v1"
    contents = json.loads(report)
    assert contents["posix_acl"] == {"detail": "", "supported": True}
    assert contents["xattr"] == {"detail": "", "supported": True}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("filter_name", "archive_name", "expected_filters"),
    [
        ("none", "output.tar", []),
        ("xz", "output.tar.xz", ["xz"]),
    ],
)
def test_archive_helper_packs_sparse_tree(
    tmp_path: Path,
    filter_name: str,
    archive_name: str,
    expected_filters: list[str],
) -> None:
    root = Path(__file__).parents[1]
    helper = root / "bin" / "unroot-util"
    assert helper.is_file(), "build unroot-util before running helper tests"

    source = tmp_path / "source"
    source.mkdir()
    (source / "payload").write_text("payload\n", encoding="utf-8")
    (source / "NetLock_Arany_Fotanúsítvány").write_text(
        "utf-8 pathname\n", encoding="utf-8"
    )
    with (source / "sparse").open("wb") as sparse:
        sparse.seek(1024 * 1024)
        sparse.write(b"x")

    archive = tmp_path / archive_name
    with archive.open("wb") as output:
        packed = _run_helper(
            helper,
            ["pack", "--filter", filter_name],
            output.fileno(),
            source,
        )
    assert packed.returncode == 0, packed.stderr

    with archive.open("rb") as input_file:
        inspected = _run_helper(
            helper, ["inspect"], input_file.fileno(), root
        )
    assert inspected.returncode == 0, inspected.stderr
    protocol, report = inspected.stdout.split(" ", 1)
    assert protocol == "unroot-archive-v1"
    contents = json.loads(report)
    assert contents["filters"] == expected_filters
    assert contents["members"] == 4
    assert contents["metadata"]["sparse_files"]["count"] == 1


def test_archive_helper_reports_interactive_progress(tmp_path: Path) -> None:
    root = Path(__file__).parents[1]
    helper = root / "bin" / "unroot-util"
    assert helper.is_file(), "build unroot-util before running helper tests"

    source = tmp_path / "source"
    source.mkdir()
    (source / "payload").write_bytes(bytes(range(256)) * 16384)
    archive = tmp_path / "rootfs.tar"
    with archive.open("wb") as output:
        packed, pack_progress = _run_helper_with_progress(
            helper, ["pack", "--filter", "none"], output.fileno(), source
        )
    assert packed.returncode == 0, packed.stderr
    assert "Packing rootfs" in pack_progress
    assert "done" in pack_progress
    assert " in " in pack_progress
    assert "MiB/s" in pack_progress
    assert "=" in pack_progress
    assert "\x1b[36m" in pack_progress

    with archive.open("rb") as input_file:
        inspected, inspect_progress = _run_helper_with_progress(
            helper, ["inspect"], input_file.fileno(), root
        )
    assert inspected.returncode == 0, inspected.stderr
    assert inspected.stdout.startswith("unroot-archive-v1 ")
    assert "Inspecting archive" in inspect_progress
    assert "done" in inspect_progress
    assert "MiB/s" in inspect_progress

    destination = tmp_path / "destination"
    destination.mkdir()
    with archive.open("rb") as input_file:
        unpacked, unpack_progress = _run_helper_with_progress(
            helper, ["unpack"], input_file.fileno(), destination
        )
    assert unpacked.returncode == 0, unpacked.stderr
    assert "Extracting rootfs" in unpack_progress
    assert "done" in unpack_progress
    assert "MiB/s" in unpack_progress
    assert (destination / "payload").read_bytes() == (
        source / "payload"
    ).read_bytes()


def test_archive_progress_style_survives_sanitized_helper_locale(
    tmp_path: Path,
) -> None:
    root = Path(__file__).parents[1]
    helper = root / "bin" / "unroot-util"
    source = tmp_path / "source"
    source.mkdir()
    (source / "payload").write_bytes(bytes(range(256)) * 16384)
    archive = tmp_path / "rootfs.tar"

    with tarfile.open(archive, "w") as output:
        output.add(source / "payload", arcname="payload")

    destination = tmp_path / "destination"
    destination.mkdir()
    with archive.open("rb") as input_file:
        unpacked, progress = _run_helper_with_progress(
            helper,
            ["unpack"],
            input_file.fileno(),
            destination,
            progress_style="unicode",
            environment={"LC_ALL": "C"},
        )

    assert unpacked.returncode == 0, unpacked.stderr
    assert "░" in progress
    assert "\x1b[36m" not in progress
    assert (destination / "payload").read_bytes() == (
        source / "payload"
    ).read_bytes()


def test_archive_pack_progress_animates_during_compression(
    tmp_path: Path,
) -> None:
    root = Path(__file__).parents[1]
    helper = root / "bin" / "unroot-util"
    source = tmp_path / "source"
    source.mkdir()
    (source / "payload").write_bytes(os.urandom(4 * 1024 * 1024))
    archive = tmp_path / "rootfs.tar.xz"

    with archive.open("wb") as output:
        packed, progress = _run_helper_with_progress(
            helper,
            ["pack", "--filter", "xz"],
            output.fileno(),
            source,
            progress_style="unicode",
        )

    assert packed.returncode == 0, packed.stderr
    frames = progress.split("\r")
    assert sum("Packing rootfs" in frame for frame in frames) >= 4


def test_archive_progress_compacts_for_narrow_terminals(tmp_path: Path) -> None:
    import re

    root = Path(__file__).parents[1]
    helper = root / "bin" / "unroot-util"
    source = tmp_path / "source"
    source.mkdir()
    (source / "payload").write_bytes(bytes(range(256)) * 16384)
    archive = tmp_path / "rootfs.tar"

    with archive.open("wb") as output:
        packed, progress = _run_helper_with_progress(
            helper,
            ["pack", "--filter", "none"],
            output.fileno(),
            source,
            environment={"NO_COLOR": "1"},
            columns=36,
        )

    assert packed.returncode == 0, packed.stderr
    frames = progress.replace("\n", "\r").split("\r")
    visible = [re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", frame) for frame in frames]
    assert all(len(frame) <= 36 for frame in visible)


def test_unroot_enables_progress_only_for_terminal_output(tmp_path: Path) -> None:
    root = Path(__file__).parents[1]
    unroot = root / "bin" / "unroot"
    assert unroot.is_file(), "build unroot before running archive progress tests"

    archive = tmp_path / "rootfs.tar"
    with archive.open("wb") as output:
        with tarfile.open(fileobj=output, mode="w") as tar:
            payload = tmp_path / "payload"
            payload.write_text("payload\n", encoding="utf-8")
            tar.add(payload, arcname="payload")

    piped = subprocess.run(
        [str(unroot), "inspect", "archive", str(archive), "--json"],
        cwd=root,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert piped.returncode == 0, piped.stderr
    assert "Inspecting archive" not in piped.stderr

    interactive, progress = _run_with_terminal(
        [str(unroot), "inspect", "archive", str(archive), "--json"],
        root,
        environment={"LC_ALL": "C.UTF-8", "NO_COLOR": "1"},
    )
    assert interactive.returncode == 0
    assert json.loads(interactive.stdout)["members"] == 1
    assert "Inspecting archive" in progress
    assert "done" in progress
    assert "░" in progress
    assert "\x1b[36m" not in progress
