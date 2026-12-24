"""Ordinary archive composition, deliberately separate from OCI layer rules."""

import io
import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux archive helper")
HELPER = Path(__file__).parents[1] / "bin" / "unroot-util"


def entry(name, data=None, **attributes):
    member = tarfile.TarInfo(name)
    member.uid, member.gid = os.getuid(), os.getgid()
    member.mode = 0o644
    member.mtime = 1234567890
    for key, value in attributes.items():
        setattr(member, key, value)
    member.size = len(data) if data is not None else 0
    return member, data


def write_archive(path, entries):
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as output:
        for member, data in entries:
            output.addfile(member, io.BytesIO(data) if data is not None else None)


@pytest.fixture
def root(tmp_path):
    destination = tmp_path / "root"
    destination.mkdir()
    (destination / ".unroot").mkdir()
    (destination / ".unroot/keep").write_bytes(b"metadata")
    return destination


def merge(root, entries, *options, umask=-1):
    archive = root.parent / "incoming.tar.gz"
    write_archive(archive, entries)
    with archive.open("rb") as source:
        result = subprocess.run(
            [str(HELPER), "archive", "merge", "--fd", str(source.fileno()), *options],
            cwd=root, pass_fds=(source.fileno(),), capture_output=True, text=True, umask=umask,
        )
    assert (root / ".unroot/keep").read_bytes() == b"metadata"
    assert not list((root / ".unroot").glob("merge-*"))
    return result


def test_merge_replaces_file_without_modifying_its_other_hard_links(root):
    (root / "file").write_bytes(b"old")
    os.link(root / "file", root / "old-alias")
    result = merge(root, [entry("file", b"new", mode=0o600)])
    assert result.returncode == 0, result.stderr
    assert (root / "file").read_bytes() == b"new"
    assert (root / "old-alias").read_bytes() == b"old"
    assert stat.S_IMODE((root / "file").stat().st_mode) == 0o600
    assert "Replaced: /file" in result.stderr


def test_merge_replaces_symlink_itself_not_outside_target(root):
    outside = root.parent / "outside"
    outside.write_bytes(b"untouched")
    (root / "file").symlink_to(outside)
    result = merge(root, [entry("file", b"new")])
    assert result.returncode == 0, result.stderr
    assert outside.read_bytes() == b"untouched"
    assert not (root / "file").is_symlink()
    result = merge(root, [entry("file", type=tarfile.SYMTYPE, linkname="/missing")])
    assert result.returncode == 0, result.stderr
    assert os.readlink(root / "file") == "/missing"


@pytest.mark.parametrize("reverse", [False, True])
def test_merge_preserves_incoming_hard_links_across_new_and_existing_directories(root, reverse):
    (root / "existing").mkdir()
    (root / "existing/data").write_bytes(b"old")
    data = entry("existing/data", b"linked")
    link = entry("new/alias", type=tarfile.LNKTYPE, linkname="existing/data")
    result = merge(root, [link, data] if reverse else [data, link])
    assert result.returncode == 0, result.stderr
    assert (root / "existing/data").read_bytes() == b"linked"
    assert (root / "existing/data").stat().st_ino == (root / "new/alias").stat().st_ino


def test_merge_combines_directories_and_preserves_existing_timestamps(root):
    (root / "dir").mkdir()
    (root / "dir").chmod(0o755)
    (root / "dir/old").write_bytes(b"keep")
    os.utime(root / "dir", ns=(1234567890000000000, 1234567890000000000))
    result = merge(root, [entry("dir", type=tarfile.DIRTYPE, mode=0o755), entry("dir/new", b"new")])
    assert result.returncode == 0, result.stderr
    assert (root / "dir/old").read_bytes() == b"keep"
    assert (root / "dir/new").read_bytes() == b"new"
    assert (root / "dir").stat().st_mtime_ns == 1234567890000000000


@pytest.mark.parametrize("kind", ["file-directory", "directory-file", "symlink-directory"])
def test_merge_checks_all_conflicts_before_changing_existing_payload(root, kind):
    (root / "existing").write_bytes(b"old")
    if kind == "file-directory":
        (root / "conflict").write_bytes(b"keep")
        conflicting = entry("conflict", type=tarfile.DIRTYPE, mode=0o755)
    elif kind == "symlink-directory":
        outside = root.parent / "outside"
        outside.mkdir()
        (root / "conflict").symlink_to(outside)
        conflicting = entry("conflict/child", b"bad")
    else:
        (root / "conflict").mkdir()
        conflicting = entry("conflict", b"bad")
    result = merge(root, [entry("existing", b"changed"), entry("new", b"bad"), conflicting])
    assert result.returncode != 0
    assert "conflict" in result.stderr
    assert (root / "existing").read_bytes() == b"old"
    assert not (root / "new").exists()
    if kind == "symlink-directory":
        assert not list(outside.iterdir())


@pytest.mark.parametrize("name", ["../outside", "/outside", ".unroot/meta.json", "lib/../../outside"])
def test_merge_rejects_unsafe_paths_before_writing(root, name):
    result = merge(root, [entry("good", b"bad"), entry(name, b"bad")])
    assert result.returncode != 0
    assert not (root / "good").exists()


@pytest.mark.parametrize("entries", [
    [entry("dup", b"first"), entry("./dup", b"last")],
    [entry("link", type=tarfile.LNKTYPE, linkname="old")],
    [entry("a", type=tarfile.LNKTYPE, linkname="b"), entry("b", type=tarfile.LNKTYPE, linkname="a")],
    [entry("link", type=tarfile.SYMTYPE, linkname="/tmp"), entry("link/child", b"bad")],
    [entry(".", type=tarfile.SYMTYPE, linkname="/tmp")],
])
def test_merge_rejects_ambiguous_archive_topology(root, entries):
    (root / "old").write_bytes(b"old")
    result = merge(root, [entry("good", b"bad"), *entries])
    assert result.returncode != 0
    assert not (root / "good").exists()


def test_merge_ordinary_whiteout_names_do_not_delete_files(root):
    (root / "file").write_bytes(b"keep")
    result = merge(root, [entry(".wh.file", b"ordinary")])
    assert result.returncode == 0, result.stderr
    assert (root / "file").read_bytes() == b"keep"
    assert (root / ".wh.file").read_bytes() == b"ordinary"


def test_merge_rejects_active_injection_collision(root):
    (root / "etc").mkdir()
    (root / "etc/hosts").write_bytes(b"injected")
    result = merge(root, [entry("new", b"bad"), entry("etc/hosts", b"replacement")], "--protect", "etc/hosts")
    assert result.returncode != 0
    assert "active injection" in result.stderr
    assert (root / "etc/hosts").read_bytes() == b"injected"
    assert not (root / "new").exists()


@pytest.mark.parametrize("name", ["dev/null", "dev/sub/file"])
def test_merge_defers_dev_contents_without_discarding_existing_sidecar(root, name):
    (root / ".unroot/dev.tar").write_bytes(b"saved original")
    result = merge(root, [entry("new", b"bad"), entry(name, b"bad")])
    assert result.returncode != 0
    assert "additional /dev contents" in result.stderr
    assert (root / ".unroot/dev.tar").read_bytes() == b"saved original"
    assert not (root / "new").exists()


def test_merge_does_not_touch_runtime_dev_directory(root):
    (root / "dev").mkdir(mode=0o700)
    (root / "dev/keep").write_bytes(b"runtime")
    result = merge(root, [entry("dev", type=tarfile.DIRTYPE, mode=0o755), entry("new", b"good")])
    assert result.returncode == 0, result.stderr
    assert (root / "dev/keep").read_bytes() == b"runtime"
    assert stat.S_IMODE((root / "dev").stat().st_mode) == 0o700


def test_merge_replaces_attributes_with_incoming_attributes(root):
    (root / "file").write_bytes(b"old")
    os.setxattr(root / "file", "user.old", b"remove")
    result = merge(root, [entry("file", b"new", pax_headers={"SCHILY.xattr.user.new": "keep"})])
    assert result.returncode == 0, result.stderr
    assert os.getxattr(root / "file", "user.new") == b"keep"
    assert "user.old" not in os.listxattr(root / "file")


def test_merge_replaces_directory_xattrs_with_warning(root):
    (root / "dir").mkdir()
    os.setxattr(root / "dir", "user.policy", b"existing")
    result = merge(root, [entry("dir", type=tarfile.DIRTYPE, mode=0o755,
                               pax_headers={"SCHILY.xattr.user.new": "incoming"}), entry("dir/new", b"good")])
    assert result.returncode == 0, result.stderr
    assert "Warning: /dir ACLs or extended attributes changed" in result.stderr
    assert "user.policy" not in os.listxattr(root / "dir")
    assert os.getxattr(root / "dir", "user.new") == b"incoming"
    assert (root / "dir/new").read_bytes() == b"good"


@pytest.mark.parametrize("path", [".", "dir"])
@pytest.mark.parametrize("mask", [0o002, 0o022])
@pytest.mark.parametrize("directory_last", [False, True])
def test_merge_applies_declared_directory_modes_after_children(root, path, mask, directory_last):
    directory = root / path
    directory.mkdir(exist_ok=True)
    directory.chmod(0o755)
    original_inode = directory.stat().st_ino
    (directory / "keep").write_bytes(b"keep")
    os.utime(directory, (1234500000, 1234500000))
    try:
        entries = [entry(path, type=tarfile.DIRTYPE, mode=0o700), entry(f"{path}/new", b"new")]
        result = merge(root, list(reversed(entries)) if directory_last else entries, umask=mask)
        assert result.returncode == 0, result.stderr
        label = "/" if path == "." else "/dir"
        assert f"Warning: {label} permissions changed from 0755 to 0700" in result.stderr
        assert directory.stat().st_mode & 0o777 == 0o700
        assert directory.stat().st_ino == original_inode
        assert int(directory.stat().st_mtime) == 1234500000
        assert (directory / "new").read_bytes() == b"new"
        assert (directory / "keep").read_bytes() == b"keep"
    finally:
        directory.chmod(0o755)


@pytest.mark.parametrize("mask", [0o002, 0o022])
def test_merge_matching_explicit_root_does_not_depend_on_umask(root, mask):
    root.chmod(0o775)
    result = merge(root, [entry(".", type=tarfile.DIRTYPE, mode=0o775), entry("new", b"new")], umask=mask)
    assert result.returncode == 0, result.stderr
    assert "Warning:" not in result.stderr
    assert root.stat().st_mode & 0o777 == 0o775


def test_merge_implicit_directories_keep_existing_metadata(root):
    root.chmod(0o700)
    (root / "dir").mkdir(mode=0o700)
    os.setxattr(root / "dir", "user.keep", b"keep")
    result = merge(root, [entry("dir/file", b"new")])
    assert result.returncode == 0, result.stderr
    assert "Warning:" not in result.stderr
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / "dir").stat().st_mode & 0o777 == 0o700
    assert os.getxattr(root / "dir", "user.keep") == b"keep"


def test_merge_structural_conflict_leaves_directory_metadata_unchanged(root):
    root.chmod(0o755)
    (root / "conflict").write_bytes(b"keep")
    result = merge(root, [entry(".", type=tarfile.DIRTYPE, mode=0o700), entry("conflict/child", b"bad")])
    assert result.returncode != 0
    assert "Warning:" not in result.stderr
    assert root.stat().st_mode & 0o777 == 0o755
    assert (root / "conflict").read_bytes() == b"keep"


def test_merge_empty_archive_and_repeated_application(root):
    assert merge(root, []).returncode == 0
    for _ in range(2):
        result = merge(root, [entry("dir/file", b"content")])
        assert result.returncode == 0, result.stderr
        assert (root / "dir/file").read_bytes() == b"content"


def test_merge_preserves_sparse_allocation(root):
    source = root.parent / "source"
    source.mkdir()
    sparse = source / "sparse"
    with sparse.open("wb") as output:
        output.seek(32 * 1024 * 1024)
        output.write(b"end")
    archive = root.parent / "sparse.tar"
    subprocess.run(["tar", "--sparse", "-cf", str(archive), "-C", str(source), "sparse"], check=True)
    with archive.open("rb") as input:
        result = subprocess.run(
            [str(HELPER), "archive", "merge", "--fd", str(input.fileno())],
            cwd=root, pass_fds=(input.fileno(),), capture_output=True, text=True,
        )
    assert result.returncode == 0, result.stderr
    info = (root / "sparse").stat()
    assert info.st_size == sparse.stat().st_size
    assert info.st_blocks * 512 < info.st_size // 2
    with (root / "sparse").open("rb") as input:
        input.seek(-3, 2)
        assert input.read() == b"end"


@pytest.mark.parametrize("format", ["newc", "crc", "odc", "bin"])
def test_merge_cpio_hard_links_keep_the_body(root, format):
    cpio = shutil.which("cpio")
    if cpio is None:
        pytest.skip("cpio is required to create the fixture")
    source = root.parent / "cpio-source"
    source.mkdir()
    (source / "first").write_bytes(b"body")
    os.link(source / "first", source / "last")
    archive = root.parent / "input.cpio"
    with archive.open("wb") as output:
        subprocess.run([cpio, "--create", "--format=" + format, "--quiet"],
                       cwd=source, input=b"first\nlast\n", stdout=output, check=True)
    with archive.open("rb") as input:
        result = subprocess.run(
            [str(HELPER), "archive", "merge", "--fd", str(input.fileno())],
            cwd=root, pass_fds=(input.fileno(),), capture_output=True, text=True,
        )
    assert result.returncode == 0, result.stderr
    assert (root / "first").read_bytes() == b"body"
    assert (root / "last").read_bytes() == b"body"
    assert (root / "first").stat().st_ino == (root / "last").stat().st_ino
