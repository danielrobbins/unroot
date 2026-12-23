from __future__ import annotations

import io
import os
import tarfile

import pytest

from .support import run_command
from .test_archive import _run_unroot

pytestmark = [pytest.mark.e2e, pytest.mark.rich_idmap]


def archive(path, entries):
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as output:
        for name, data, attributes in entries:
            member = tarfile.TarInfo(name)
            member.mode = 0o644
            member.mtime = 1234567890
            for key, value in attributes.items():
                setattr(member, key, value)
            member.size = len(data) if data is not None else 0
            output.addfile(member, io.BytesIO(data) if data is not None else None)
    return str(path)


def unpack(unroot, root, *archives, **kwargs):
    return unroot.run("unpack", *archives, str(root), "--inject=-*", **kwargs)


@pytest.mark.parametrize("incremental", [False, True])
def test_merge_order_and_mapped_metadata_round_trip(unroot, tmp_path, require_rich_idmap, incremental):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [("old", b"keep", {}), ("file", b"base", {})])
    extra = archive(tmp_path / "extra.tar", [
        ("file", b"extra", {"uid": 123, "gid": 456, "mode": 0o640,
                              "pax_headers": {"SCHILY.xattr.user.merge": "preserved",
                                              "SCHILY.acl.access": "user::rw-,user:321:r--,group::r--,mask::r--,other::---"}}),
        ("alias", None, {"type": tarfile.LNKTYPE, "linkname": "file", "uid": 123, "gid": 456, "mode": 0o640}),
        ("dangling", None, {"type": tarfile.SYMTYPE, "linkname": "/missing"}),
    ])
    root = tmp_path / "root"
    if incremental:
        unpack(unroot, root, base).assert_ok()
        before = (root / ".unroot/meta.json").read_bytes()
        dev_before = (root / ".unroot/dev.tar").read_bytes()
        result = unpack(unroot, root, "--merge", extra).assert_ok()
        assert (root / ".unroot/meta.json").read_bytes() == before
        assert (root / ".unroot/dev.tar").read_bytes() == dev_before
    else:
        result = unpack(unroot, root, base, extra).assert_ok()
    assert "Replaced: /file" in result.stderr
    assert (root / "old").read_bytes() == b"keep"
    assert (root / "file").stat().st_ino == (root / "alias").stat().st_ino
    assert os.readlink(root / "dangling") == "/missing"
    packed = tmp_path / "packed.tar"
    unroot.run("pack", str(root), str(packed)).assert_ok()
    with tarfile.open(packed) as output:
        members = {m.name.removeprefix("./"): m for m in output}
        assert members["file"].uid == 123
        assert members["file"].gid == 456
        assert members["file"].mode == 0o640
        assert members["file"].pax_headers["SCHILY.xattr.user.merge"] == "preserved"
        assert ":321" in members["file"].pax_headers["SCHILY.acl.access"]
        assert output.extractfile(members["file"]).read() == b"extra"


def test_populated_root_requires_explicit_merge(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [("file", b"base", {})])
    extra = archive(tmp_path / "extra.tar", [("file", b"extra", {})])
    root = tmp_path / "root"
    unpack(unroot, root, base).assert_ok()
    result = unpack(unroot, root, extra)
    assert result.returncode != 0
    assert "--merge" in result.stderr
    assert (root / "file").read_bytes() == b"base"


def test_merge_refuses_unmanaged_populated_root(unroot, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "file").write_bytes(b"keep")
    extra = archive(tmp_path / "extra.tar", [("file", b"extra", {})])
    result = unpack(unroot, root, "--merge", extra)
    assert result.returncode != 0
    assert "recorded ownership" in result.stderr
    assert (root / "file").read_bytes() == b"keep"


def test_merge_stops_at_conflicting_archive(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [("conflict", b"base", {})])
    extra = archive(tmp_path / "extra.tar", [("new", b"bad", {}), ("conflict/child", b"bad", {})])
    last = archive(tmp_path / "last.tar", [("last", b"not reached", {})])
    root = tmp_path / "root"
    result = unpack(unroot, root, base, extra, last)
    assert result.returncode != 0
    assert "conflict" in result.stderr
    assert (root / "conflict").read_bytes() == b"base"
    assert not (root / "new").exists()
    assert not (root / "last").exists()


def test_merge_rejects_ids_outside_recorded_mapping_before_writes(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [("file", b"base", {})])
    extra = archive(tmp_path / "extra.tar", [("new", b"bad", {}), ("user", b"bad", {"uid": 70000})])
    root = tmp_path / "root"
    unpack(unroot, root, base).assert_ok()
    result = unpack(unroot, root, "--merge", extra)
    assert result.returncode != 0
    assert "exceeds" in result.stderr
    assert not (root / "new").exists()


def test_merge_preserves_saved_dev_and_rejects_later_dev_payload(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [
        ("dev", None, {"type": tarfile.DIRTYPE, "mode": 0o755}),
        ("dev/null", None, {"type": tarfile.CHRTYPE, "devmajor": 1, "devminor": 3}),
    ])
    extra = archive(tmp_path / "extra.tar", [("dev/null", b"bad", {}), ("new", b"bad", {})])
    root = tmp_path / "root"
    unpack(unroot, root, base).assert_ok()
    before = (root / ".unroot/dev.tar").read_bytes()
    result = unpack(unroot, root, "--merge", extra)
    assert result.returncode != 0
    assert "additional /dev" in result.stderr
    assert (root / ".unroot/dev.tar").read_bytes() == before
    assert not (root / "new").exists()


def test_multi_archive_injections_run_after_last_archive(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [("etc", None, {"type": tarfile.DIRTYPE, "mode": 0o755}), ("etc/hosts", b"base", {})])
    extra = archive(tmp_path / "extra.tar", [("etc/hosts", b"last original", {})])
    root = tmp_path / "root"
    unroot.run("unpack", base, extra, str(root)).assert_ok()
    saved = (root / "etc/hosts").read_bytes()
    packed = tmp_path / "packed.tar"
    unroot.run("pack", str(root), str(packed)).assert_ok()
    with tarfile.open(packed) as output:
        member = next(m for m in output if m.name.removeprefix("./") == "etc/hosts")
        assert output.extractfile(member).read() == b"last original"
    result = unpack(unroot, root, "--merge", extra)
    assert result.returncode != 0
    assert "active injection" in result.stderr
    assert (root / "etc/hosts").read_bytes() == saved


def test_merge_inherits_prefix_and_does_not_accept_nested_metadata(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [("bundle/rootfs", None, {"type": tarfile.DIRTYPE, "mode": 0o755}), ("bundle/rootfs/file", b"base", {})])
    extra = archive(tmp_path / "extra.tar", [("bundle/rootfs/file", b"new", {})])
    bad = archive(tmp_path / "bad.tar", [("bundle/rootfs/.unroot/meta.json", b"bad", {})])
    root = tmp_path / "root"
    unpack(unroot, root, "--root-prefix", "bundle/rootfs", base).assert_ok()
    unpack(unroot, root, "--merge", extra).assert_ok()
    assert (root / "bundle/rootfs/file").read_bytes() == b"new"
    result = unpack(unroot, root, "--merge", bad)
    assert result.returncode != 0
    assert "reserved" in result.stderr


def test_merge_flag_can_initialize_an_empty_root(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [("file", b"base", {})])
    root = tmp_path / "root"
    unpack(unroot, root, "--merge", base).assert_ok()
    assert (root / "file").read_bytes() == b"base"
    assert (root / ".unroot/meta.json").is_file()


def test_merge_keeps_restrictive_and_nonroot_directory_metadata(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    directory = {"type": tarfile.DIRTYPE, "mode": 0o500, "uid": 123, "gid": 456}
    base = archive(tmp_path / "base.tar", [("private", None, directory)])
    extra = archive(tmp_path / "extra.tar", [("private", None, directory), ("private/file", b"new", {"uid": 123, "gid": 456})])
    root = tmp_path / "root"
    unpack(unroot, root, base, extra).assert_ok()
    packed = tmp_path / "packed.tar"
    unroot.run("pack", str(root), str(packed)).assert_ok()
    with tarfile.open(packed) as output:
        members = {m.name.removeprefix("./").rstrip("/"): m for m in output}
        assert members["private"].mode == 0o500
        assert members["private"].uid == 123
        assert members["private"].gid == 456
        assert output.extractfile(members["private/file"]).read() == b"new"


def test_merge_reuses_recorded_native_ownership(unroot, tmp_path, privileged_prefix):
    base = archive(tmp_path / "base.tar", [("file", b"base", {})])
    extra = archive(tmp_path / "extra.tar", [("file", b"new", {"uid": 123, "gid": 456})])
    root = tmp_path / "root"
    try:
        _run_unroot(unroot, ["unpack", "--native", base, str(root), "--inject=-*"], {}, privileged_prefix).assert_ok()
        # Omitting --native must not select a different ownership mapping.
        _run_unroot(unroot, ["unpack", "--merge", extra, str(root)], {}, privileged_prefix).assert_ok()
        assert (root / "file").stat().st_uid == 123
        assert (root / "file").stat().st_gid == 456
        assert (root / "file").read_bytes() == b"new"
    finally:
        run_command([*privileged_prefix, "rm", "-rf", "--", str(root)]).assert_ok()


@pytest.mark.parametrize("incremental", [False, True])
def test_merge_root_and_directory_metadata_updates(unroot, tmp_path, require_rich_idmap, incremental):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [
        (".", None, {"type": tarfile.DIRTYPE, "mode": 0o775}),
        ("dir", None, {"type": tarfile.DIRTYPE, "mode": 0o750,
                       "pax_headers": {"SCHILY.xattr.user.old": "remove",
                                       "SCHILY.acl.default": "user::rwx,user:321:r-x,group::r-x,mask::r-x,other::---"}}),
    ])
    extra = archive(tmp_path / "extra.tar", [
        (".", None, {"type": tarfile.DIRTYPE, "mode": 0o700,
                     "pax_headers": {"SCHILY.xattr.user.root": "incoming"}}),
        ("dir", None, {"type": tarfile.DIRTYPE, "mode": 0o750, "uid": 123, "gid": 456,
                       "pax_headers": {"SCHILY.xattr.user.new": "incoming",
                                       "SCHILY.acl.access": "user::rwx,user:321:r--,group::r-x,mask::r-x,other::---"}}),
        ("dir/new", b"new", {"uid": 123, "gid": 456}),
    ])
    root = tmp_path / "root"
    if incremental:
        unpack(unroot, root, base).assert_ok()
        assert root.stat().st_mode & 0o777 == 0o775
        result = unpack(unroot, root, "--merge", extra).assert_ok()
    else:
        result = unpack(unroot, root, base, extra).assert_ok()
    assert "Warning: / permissions changed from 0775 to 0700" in result.stderr
    assert "Warning: /dir ownership changed from 0:0 to 123:456" in result.stderr
    assert "Warning: /dir ACLs or extended attributes changed" in result.stderr
    packed = tmp_path / "packed.tar"
    unroot.run("pack", str(root), str(packed)).assert_ok()
    with tarfile.open(packed) as output:
        members = {m.name.removeprefix("./").rstrip("/"): m for m in output}
        assert members["."].mode == 0o700
        assert members["."].pax_headers["SCHILY.xattr.user.root"] == "incoming"
        directory = members["dir"]
        assert (directory.uid, directory.gid, directory.mode) == (123, 456, 0o750)
        assert directory.pax_headers["SCHILY.xattr.user.new"] == "incoming"
        assert "SCHILY.xattr.user.old" not in directory.pax_headers
        assert ":321" in directory.pax_headers["SCHILY.acl.access"]
        assert "SCHILY.acl.default" not in directory.pax_headers
        assert output.extractfile(members["dir/new"]).read() == b"new"


def test_merge_rejects_a_change_to_recorded_id_count(unroot, tmp_path, require_rich_idmap):
    require_rich_idmap()
    base = archive(tmp_path / "base.tar", [("file", b"base", {})])
    extra = archive(tmp_path / "extra.tar", [("file", b"new", {})])
    root = tmp_path / "root"
    unpack(unroot, root, base).assert_ok()
    result = unpack(unroot, root, "--merge", "--id-count", "20000", extra)
    assert result.returncode != 0
    assert "rich ID count differs" in result.stderr
    assert (root / "file").read_bytes() == b"base"
