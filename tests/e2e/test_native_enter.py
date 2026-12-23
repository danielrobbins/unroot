from __future__ import annotations

import json
import os
import shutil
import struct
import sys
from pathlib import Path
from typing import Callable, Optional

import pytest

from .support import (
    UnrootRunner,
    create_rootfs,
    find_static_busybox,
    probe_private_binfmt,
    run_command,
)


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.name != "posix" or not sys.platform.startswith("linux"),
        reason="Unroot E2E requires Linux",
    ),
]


def test_public_help_surface(unroot: UnrootRunner) -> None:
    global_help = unroot.run("--help").assert_ok()
    assert "[-- COMMAND [ARGUMENTS...]]" in global_help.stdout
    assert "--debug" in global_help.stdout
    assert "pack ROOT ARCHIVE" in global_help.stdout
    assert "unpack ARCHIVE ROOT" in global_help.stdout
    assert "inject OPERATION ROOT" in global_help.stdout
    assert "inspect SUBJECT" in global_help.stdout
    assert "prepare" not in global_help.stdout

    enter_help = unroot.run("enter", "--help").assert_ok()
    assert "enter enter" not in enter_help.stdout
    assert "[-- COMMAND [ARGUMENTS...]]" in enter_help.stdout
    assert "--native" in enter_help.stdout
    assert "--cwd" in enter_help.stdout
    assert "--env" in enter_help.stdout
    assert "--no-default-env" in enter_help.stdout
    assert "--emulation" in enter_help.stdout
    assert "--qemu" in enter_help.stdout
    assert "--qemu-cpu" in enter_help.stdout
    assert "--single" in enter_help.stdout
    assert "--inject" not in enter_help.stdout
    assert "--subarch" not in enter_help.stdout
    assert "experimental" not in enter_help.stdout

    pack_help = unroot.run("pack", "--help").assert_ok()
    assert "pack ROOT ARCHIVE" in pack_help.stdout
    unpack_help = unroot.run("unpack", "--help").assert_ok()
    assert "unpack ARCHIVE [ARCHIVE ...] ROOT" in unpack_help.stdout
    assert "--native" in unpack_help.stdout
    assert "--inject" in unpack_help.stdout
    inject_help = unroot.run("inject", "--help").assert_ok()
    assert "inject OPERATION ROOT" in inject_help.stdout
    assert "list, add, remove, or clear" in inject_help.stdout
    inspect_help = unroot.run("inspect", "--help").assert_ok()
    assert "inspect SUBJECT" in inspect_help.stdout
    assert "--json" in inspect_help.stdout


def test_inspect_host_reports_runtime_capabilities(unroot: UnrootRunner) -> None:
    result = unroot.run("inspect", "host", "--json").assert_ok()
    report = json.loads(result.stdout)

    assert report["kernel"]["release"]
    assert report["kernel"]["machine"]
    assert report["namespaces"]["user"]["status"] in {
        "available", "unavailable", "unknown",
    }
    assert report["helpers"]["unroot_util"]["status"] == "available"
    assert report["archives"]["libarchive"]["status"] == "available"

@pytest.mark.parametrize("arguments", [("unknown-action",), ("unknown-action", "--help")])
def test_unknown_action_is_usage_error(
    unroot: UnrootRunner, arguments: tuple[str, ...]
) -> None:
    result = unroot.run(*arguments)

    assert result.returncode == 2, result.diagnostic()
    assert "unknown action: unknown-action" in result.stderr


@pytest.mark.parametrize("action", ["fs", "fs.mkdir", "unroot-internal-fs"])
def test_deferred_filesystem_actions_are_not_public(
    unroot: UnrootRunner, action: str
) -> None:
    result = unroot.run(action)

    assert result.returncode != 0, result.diagnostic()
    assert f"unknown action: {action}" in result.stderr


def test_standalone_single_action_is_not_public(unroot: UnrootRunner) -> None:
    result = unroot.run("single", "--", "/bin/true")

    assert result.returncode == 2, result.diagnostic()
    assert "unknown action: single" in result.stderr


def test_enter_single_changes_root_with_one_id_mapping(
    unroot: UnrootRunner,
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for rooted single-ID entry coverage",
        "single_rootfs",
    )
    root = create_rootfs(tmp_path / "single-root", busybox)
    (root / "inside-root").write_text("rooted-single-ok", encoding="utf-8")

    result = unroot.run(
        "enter",
        "--single",
        str(root),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        'printf "%s:" "$(id -u)"; cat /inside-root; '
        'printf ":%s" "$(cat /proc/self/setgroups)"',
    ).assert_ok()

    assert result.stdout == "0:rooted-single-ok:deny"


@pytest.mark.parametrize("root", ["/", "//"])
def test_enter_rejects_the_host_root(unroot: UnrootRunner, root: str) -> None:
    result = unroot.run("enter", "--single", root, "--", "/bin/true")

    assert result.returncode == 2, result.diagnostic()
    assert "ROOT resolves to host /" in result.stderr


def test_enter_rejects_a_symlink_to_the_host_root(
    unroot: UnrootRunner, tmp_path: Path
) -> None:
    root = tmp_path / "host-root"
    root.symlink_to("/")

    result = unroot.run("enter", "--single", str(root), "--", "/bin/true")

    assert result.returncode == 2, result.diagnostic()
    assert "ROOT resolves to host /" in result.stderr


def test_unmanaged_rootfs_rejects_injection_management(
    unroot: UnrootRunner,
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for rooted single-ID entry coverage",
        "single_rootfs",
    )
    root = create_rootfs(tmp_path / "unmanaged", busybox)

    result = unroot.run("inject", "add", str(root), "hosts")

    assert result.returncode != 0, result.diagnostic()
    assert "inject requires a managed rootfs" in result.stderr


def test_enter_single_has_usable_procfs(
    unroot: UnrootRunner,
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for rooted single-ID entry coverage",
        "single_rootfs",
    )
    root = create_rootfs(tmp_path / "single-proc", busybox)

    result = unroot.run(
        "enter",
        "--single",
        str(root),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        "test -r /proc/self/status; "
        "test \"$(stat -c %u /proc/self/status)\" = 0; "
        "grep -q '^Uid:[[:space:]]*0' /proc/self/status; "
        "printf proc-ok",
    ).assert_ok()

    assert result.stdout == "proc-ok"


def test_enter_single_has_root_mount_entry(
    unroot: UnrootRunner,
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for root mount coverage",
        "single_rootfs",
    )
    root = create_rootfs(tmp_path / "single-mount", busybox)

    result = unroot.run(
        "enter",
        "--single",
        str(root),
        "--",
        "/bin/busybox",
        "awk",
        '$2 == "/" { found = 1 } END { exit !found }',
        "/proc/self/mounts",
    )

    result.assert_ok()


def test_enter_single_has_readonly_sysfs_and_inherited_term(
    unroot: UnrootRunner,
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for rooted single-ID entry coverage",
        "single_rootfs",
    )
    root = create_rootfs(tmp_path / "single-sysfs", busybox)

    result = unroot.run(
        "enter",
        "--single",
        str(root),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        'test -d /sys/devices/system/cpu && '
        'mount_line="$(/bin/busybox grep " /sys " /proc/mounts)" && '
        'case "$mount_line" in *" ro,"*|*" ro "*) : ;; *) exit 1 ;; esac && '
        'printf "%s" "$TERM"',
        env={"TERM": "xterm-256color"},
    ).assert_ok()

    assert result.stdout == "xterm-256color"


def test_enter_single_parent_paths_see_mounted_top_level_filesystems(
    unroot: UnrootRunner,
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for rooted single-ID entry coverage",
        "single_rootfs",
    )
    root = create_rootfs(tmp_path / "single-parent-mounts", busybox)

    result = unroot.run(
        "enter",
        "--single",
        str(root),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        "test -r /etc/../proc/self/status; "
        "test -c /etc/../dev/null; "
        "test -d /etc/../run; "
        "test -d /etc/../sys/devices/system/cpu; "
        "printf parent-mounts-ok",
    ).assert_ok()

    assert result.stdout == "parent-mounts-ok"


def test_enter_single_does_not_inject_host_network_files(
    unroot: UnrootRunner,
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for rooted single-ID entry coverage",
        "single_rootfs",
    )
    root = create_rootfs(tmp_path / "single-network", busybox)
    (root / "etc" / "resolv.conf").write_text(
        "rootfs resolver\n", encoding="utf-8"
    )
    (root / "etc" / "hosts").write_text("rootfs hosts\n", encoding="utf-8")

    result = unroot.run(
        "enter",
        "--single",
        str(root),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        "cat /etc/resolv.conf; cat /etc/hosts",
    ).assert_ok()

    assert result.stdout == "rootfs resolver\nrootfs hosts\n"
    assert not (root / ".unroot").exists()


def test_enter_single_rejects_managed_ownership(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter", "--single", str(managed_rootfs), "--", "/bin/busybox", "true"
    )

    assert result.returncode != 0, result.diagnostic()
    assert (
        "--single conflicts with the ownership mode recorded for ROOT"
        in result.stderr
    )


def test_enter_single_does_not_require_host_helper(
    unroot: UnrootRunner, tmp_path: Path
) -> None:
    busybox = find_static_busybox()
    if busybox is None:
        pytest.skip("a static BusyBox is required for rooted single-ID entry")
    root = create_rootfs(tmp_path / "single-root", busybox)
    standalone = tmp_path / "standalone" / "unroot"
    standalone.parent.mkdir()
    shutil.copy2(unroot.binary, standalone)
    isolated = UnrootRunner(standalone, unroot.repo, unroot.sudo_guard)

    result = isolated.run(
        "enter", "--single", str(root), "--", "/bin/busybox", "id", "-u"
    ).assert_ok()

    assert result.stdout.strip() == "0"




def test_managed_rooted_execution(unroot: UnrootRunner, managed_rootfs: Path) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--cwd",
        "/tmp",
        "--env",
        "E2E_VALUE=ok",
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        'printf "%s:%s:%s" "$(id -u)" "$PWD" "$E2E_VALUE"',
    ).assert_ok()
    assert result.stdout == "0:/tmp:ok"


def test_managed_rootfs_has_root_mount_entry(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "awk",
        '$2 == "/" { found = 1 } END { exit !found }',
        "/proc/self/mounts",
    )

    result.assert_ok()


def test_managed_rootfs_can_allocate_pty(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        "test -L /dev/ptmx && exec 3<>/dev/ptmx",
    )

    result.assert_ok()


def test_native_rootfs_has_usable_minimal_devices(
    unroot: UnrootRunner,
    tmp_path: Path,
    privileged_prefix: tuple[str, ...],
) -> None:
    rootfs = create_rootfs(tmp_path / "minimal-dev", find_static_busybox())
    result = run_command(
        [
            *privileged_prefix,
            str(unroot.binary),
            "enter",
            "--native",
            str(rootfs),
            "--",
            "/bin/busybox",
            "sh",
            "-c",
            """
set -eu
test -c /dev/null
test -c /dev/full
test -L /dev/fd
test -L /dev/stdin
test -L /dev/stdout
test -L /dev/stderr
test -L /dev/ptmx
exec 3</dev/null
exec 4<>/dev/ptmx
cat /dev/fd/3
printf minimal-dev-ok >/dev/stdout
""",
        ]
    ).assert_ok()

    assert result.stdout == "minimal-dev-ok"


def test_unmanaged_native_rootfs_does_not_inject_host_network_files(
    unroot: UnrootRunner,
    tmp_path: Path,
    privileged_prefix: tuple[str, ...],
) -> None:
    rootfs = create_rootfs(tmp_path / "resolver-files", find_static_busybox())
    (rootfs / "etc" / "resolv.conf").write_text(
        "rootfs resolver\n", encoding="utf-8"
    )
    (rootfs / "etc" / "hosts").write_text("rootfs hosts\n", encoding="utf-8")
    for name in ("resolv.conf", "hosts"):
        result = run_command(
            [
                *privileged_prefix,
                str(unroot.binary),
                "enter",
                "--native",
                str(rootfs),
                "--",
                "/bin/busybox",
                "cat",
                f"/etc/{name}",
            ]
        ).assert_ok()

        assert result.stdout == (rootfs / "etc" / name).read_text(encoding="utf-8")


def test_managed_rootfs_has_default_injections(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        "test \"$(stat -c %u:%g /etc/resolv.conf)\" = 0:0; "
        "test \"$(stat -c %u:%g /etc/hosts)\" = 0:0; "
        "cat /etc/resolv.conf; cat /etc/hosts",
    ).assert_ok()

    assert result.stdout == (
        Path("/etc/resolv.conf").read_text(encoding="utf-8")
        + Path("/etc/hosts").read_text(encoding="utf-8")
    )
    assert (managed_rootfs / "etc" / "mtab").readlink() == Path(
        "/proc/self/mounts"
    )
    registry = json.loads(
        (managed_rootfs / ".unroot" / "injections" / "registry.json").read_text(
            encoding="utf-8"
        )
    )
    assert {
        (item["name"], item["destination"], item["original"])
        for item in registry["entries"]
    } == {
        ("resolv.conf", "/etc/resolv.conf", "absent"),
        ("hosts", "/etc/hosts", "absent"),
        ("mtab", "/etc/mtab", "absent"),
    }

    listed = json.loads(
        unroot.run("inject", "list", str(managed_rootfs), "--json")
        .assert_ok()
        .stdout
    )
    assert {item["name"] for item in listed["entries"]} == {
        "resolv.conf",
        "hosts",
        "mtab",
    }
    mtab = next(item for item in listed["entries"] if item["name"] == "mtab")
    assert mtab["mode"] == "0777"
    assert mtab["current"] == "symlink"


def test_managed_rootfs_relative_mtab_symlink_remains_usable(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    unroot.run("inject", "remove", str(managed_rootfs), "mtab").assert_ok()
    mtab = managed_rootfs / "etc" / "mtab"
    if mtab.exists() or mtab.is_symlink():
        mtab.unlink()
    mtab.symlink_to("../proc/self/mounts")
    assert mtab.readlink() == Path("../proc/self/mounts")

    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        "/bin/busybox head -n 1 /etc/mtab >/dev/null; "
        "/bin/busybox grep -q ' /proc ' /etc/mtab; "
        "printf relative-mtab-ok",
    ).assert_ok()

    assert result.stdout == "relative-mtab-ok"


def test_inject_clear_restores_defaults_and_add_reenables_one(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    unroot.run("inject", "clear", str(managed_rootfs)).assert_ok()

    assert not (managed_rootfs / "etc" / "hosts").exists()
    assert not (managed_rootfs / "etc" / "resolv.conf").exists()
    assert not (managed_rootfs / "etc" / "mtab").exists()
    assert (
        unroot.run("inject", "list", str(managed_rootfs)).assert_ok().stdout
        == "No injections registered.\n"
    )

    unroot.run("inject", "add", str(managed_rootfs), "hosts").assert_ok()
    assert (managed_rootfs / "etc" / "hosts").read_text(
        encoding="utf-8"
    ) == Path("/etc/hosts").read_text(encoding="utf-8")

    unroot.run("inject", "add", str(managed_rootfs), "mtab").assert_ok()
    assert (managed_rootfs / "etc" / "mtab").readlink() == Path(
        "/proc/self/mounts"
    )


def test_inject_remove_validates_all_targets_before_restoring(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "inject", "remove", str(managed_rootfs), "hosts", "not-registered"
    )

    assert result.returncode != 0, result.diagnostic()
    assert "injection is not registered: not-registered" in result.stderr
    assert (managed_rootfs / "etc" / "hosts").read_text(
        encoding="utf-8"
    ) == Path("/etc/hosts").read_text(encoding="utf-8")


def test_custom_refresh_of_builtin_destination_preserves_builtin_name(
    unroot: UnrootRunner, managed_rootfs: Path, tmp_path: Path
) -> None:
    source = tmp_path / "alternate-hosts"
    source.write_text("alternate hosts\n", encoding="utf-8")

    unroot.run(
        "inject", "add", str(managed_rootfs), f"{source}:/etc/hosts"
    ).assert_ok()
    listed = json.loads(
        unroot.run("inject", "list", str(managed_rootfs), "--json")
        .assert_ok()
        .stdout
    )
    hosts = next(
        item for item in listed["entries"]
        if item["destination"] == "/etc/hosts"
    )
    assert hosts["name"] == "hosts"

    unroot.run("inject", "remove", str(managed_rootfs), "hosts").assert_ok()
    assert not (managed_rootfs / "etc" / "hosts").exists()


def test_custom_injection_follows_source_symlink_and_is_durable(
    unroot: UnrootRunner, managed_rootfs: Path, tmp_path: Path
) -> None:
    source = tmp_path / "injected-source"
    source.write_text("injected content\n", encoding="utf-8")
    source_link = tmp_path / "source-link"
    source_link.symlink_to(source.name)
    portable = managed_rootfs / "tmp" / "portable-config"
    portable.write_text("portable content\n", encoding="utf-8")
    destination = managed_rootfs / "etc" / "custom.conf"
    destination.symlink_to("../tmp/portable-config")
    spec = f"{source_link}:/etc/custom.conf:1:1:0600"

    unroot.run("inject", "add", str(managed_rootfs), spec).assert_ok()
    for _ in range(2):
        result = unroot.run(
            "enter",
            str(managed_rootfs),
            "--",
            "/bin/busybox",
            "sh",
            "-c",
            "stat -c %u:%g:%a /etc/custom.conf; cat /etc/custom.conf",
        ).assert_ok()
        assert result.stdout == "1:1:600\ninjected content\n"

    assert destination.is_file()
    assert not destination.is_symlink()

    source.write_text("refreshed content\n", encoding="utf-8")
    unroot.run("inject", "add", str(managed_rootfs), spec).assert_ok()
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "cat",
        "/etc/custom.conf",
    ).assert_ok()
    assert result.stdout == "refreshed content\n"

    unroot.run(
        "inject", "remove", str(managed_rootfs), "/etc/custom.conf"
    ).assert_ok()
    assert destination.is_symlink()
    assert destination.readlink() == Path("../tmp/portable-config")
    assert destination.read_text(encoding="utf-8") == "portable content\n"


def test_custom_injection_requires_existing_destination_directory(
    unroot: UnrootRunner, managed_rootfs: Path, tmp_path: Path
) -> None:
    source = tmp_path / "injection-source"
    source.write_text("content\n", encoding="utf-8")

    result = unroot.run(
        "inject", "add", str(managed_rootfs), f"{source}:/missing/config"
    )

    assert result.returncode != 0, result.diagnostic()
    assert "injection destination directory does not exist" in result.stderr
    assert "create the parent directory" in result.stderr
    assert "--inject='-*'" in result.stderr


def test_injection_helper_explains_missing_parent(
    unroot: UnrootRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = unroot.binary.with_name("unroot-util")
    monkeypatch.chdir(tmp_path)
    result = run_command([
        str(helper), "injection", "install", "--target", "/proc/mounts",
        "--destination", "/missing/mtab", "--backup", "/.unroot/backup",
        "--absent", "/.unroot/absent", "--original", "capture",
        "--uid", str(os.getuid()), "--gid", str(os.getgid()), "--mode", "420",
    ])
    assert result.returncode == 1, result.diagnostic()
    assert "create the parent directory" in result.stderr
    assert "--inject='-*'" in result.stderr
    assert not list(tmp_path.iterdir())


def test_custom_injection_restores_an_absent_destination(
    unroot: UnrootRunner, managed_rootfs: Path, tmp_path: Path
) -> None:
    source = tmp_path / "injection-source"
    source.write_text("temporary\n", encoding="utf-8")
    destination = managed_rootfs / "etc" / "temporary.conf"

    unroot.run(
        "inject", "add", str(managed_rootfs),
        f"{source}:/etc/temporary.conf",
    ).assert_ok()
    assert destination.read_text(encoding="utf-8") == "temporary\n"

    unroot.run(
        "inject", "remove", str(managed_rootfs), "/etc/temporary.conf"
    ).assert_ok()
    assert not destination.exists()


def test_custom_injection_rejects_directory_destination(
    unroot: UnrootRunner, managed_rootfs: Path, tmp_path: Path
) -> None:
    source = tmp_path / "injection-source"
    source.write_text("content\n", encoding="utf-8")

    result = unroot.run(
        "inject", "add", str(managed_rootfs), f"{source}:/etc"
    )

    assert result.returncode != 0, result.diagnostic()
    assert "destination is not a regular file, symlink, or absent" in result.stderr


def test_custom_injection_rejects_non_regular_source(
    unroot: UnrootRunner, managed_rootfs: Path, tmp_path: Path
) -> None:
    result = unroot.run(
        "inject", "add", str(managed_rootfs),
        f"{tmp_path}:/etc/custom.conf",
    )

    assert result.returncode != 0, result.diagnostic()
    assert "does not resolve to a regular file" in result.stderr


def test_custom_injection_rejects_fifo_source_without_blocking(
    unroot: UnrootRunner, managed_rootfs: Path, tmp_path: Path
) -> None:
    source = tmp_path / "source.fifo"
    os.mkfifo(source)

    result = unroot.run(
        "inject", "add", str(managed_rootfs),
        f"{source}:/etc/custom.conf",
        timeout=2,
    )

    assert result.returncode != 0, result.diagnostic()
    assert "does not resolve to a regular file" in result.stderr


def test_qemu_overrides_reject_native_targets(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter", str(managed_rootfs), "--qemu", "/bin/true", "--",
        "/bin/busybox", "true",
    )
    assert result.returncode != 0, result.diagnostic()
    assert "require a foreign-architecture target" in result.stderr


def test_managed_rootfs_records_rich_ownership(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    metadata = json.loads(
        (managed_rootfs / ".unroot" / "meta.json").read_text(encoding="utf-8")
    )
    assert metadata["idmap"]["mode"] == "rich"
    assert len(metadata["idmap"]["uid_map"]) == 2


def test_unmanaged_rootfs_requires_explicit_native_mode(
    unroot: UnrootRunner, tmp_path: Path
) -> None:
    root = create_rootfs(tmp_path / "plain", find_static_busybox())
    result = unroot.run("enter", str(root), "--", "/bin/busybox", "true")
    assert result.returncode != 0
    assert "has no Unroot ownership metadata" in result.stderr
    assert not (root / ".unroot").exists()

    native = unroot.run(
        "enter", "--native", str(root), "--", "/bin/busybox", "true"
    )
    assert native.returncode != 0
    assert "requires host root privileges" in native.stderr


def test_explicit_native_entry_does_not_adopt_an_unmanaged_rootfs(
    unroot: UnrootRunner,
    tmp_path: Path,
    privileged_prefix: tuple[str, ...],
) -> None:
    busybox = find_static_busybox()
    if busybox is None:
        pytest.skip("a static BusyBox is required for native entry coverage")
    root = create_rootfs(tmp_path / "plain-native", busybox)
    command = [
        str(unroot.binary),
        "enter",
        "--native",
        str(root),
        "--",
        "/bin/busybox",
        "id",
        "-u",
    ]
    command = [*privileged_prefix, *command]

    result = run_command(command).assert_ok()

    assert result.stdout.strip() == "0"
    assert not (root / ".unroot").exists()


def test_host_environment_is_not_inherited(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        'test -z "${E2E_HOST_ONLY+x}"',
        env={"E2E_HOST_ONLY": "must-not-leak"},
    )
    result.assert_ok()


def test_persist_env_selectively_inherits_host_value(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--persist-env",
        "E2E_PERSISTED",
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        'printf "%s" "$E2E_PERSISTED"',
        env={"E2E_PERSISTED": "selected"},
    ).assert_ok()
    assert result.stdout == "selected"


def test_rooted_path_resolves_executable(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--env",
        "PATH=/bin",
        "--",
        "busybox",
        "printf",
        "path-ok",
    ).assert_ok()
    assert result.stdout == "path-ok"


@pytest.mark.parametrize("path", [".", ":/bin"])
def test_path_resolves_from_working_directory(
    unroot: UnrootRunner, managed_rootfs: Path, path: str
) -> None:
    work = managed_rootfs / "work"
    work.mkdir()
    tool = work / "e2e-tool"
    tool.write_text("#!/bin/sh\nprintf path-cwd-ok\n", encoding="utf-8")
    tool.chmod(0o755)

    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--cwd",
        "/work",
        "--env",
        f"PATH={path}",
        "--",
        "e2e-tool",
    ).assert_ok()
    assert result.stdout == "path-cwd-ok"


def test_relative_executable_resolves_from_working_directory(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    work = managed_rootfs / "src"
    work.mkdir()
    configure = work / "configure"
    configure.write_text("#!/bin/sh\nprintf relative-ok\n", encoding="utf-8")
    configure.chmod(0o755)

    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--cwd",
        "/src",
        "--",
        "./configure",
    ).assert_ok()
    assert result.stdout == "relative-ok"


def test_bare_command_uses_default_path(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter", str(managed_rootfs), "--", "busybox", "printf", "default-path-ok"
    ).assert_ok()
    assert result.stdout == "default-path-ok"


def test_no_default_env_requires_path_for_bare_command(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter", str(managed_rootfs), "--no-default-env", "--", "busybox", "true"
    )

    assert result.returncode != 0, result.diagnostic()
    assert "bare commands require PATH via --env or --persist-env" in result.stderr


def test_absolute_command_receives_default_path(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        'printf "%s" "$PATH"',
    ).assert_ok()
    assert result.stdout == "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def test_explicit_path_wins_over_persisted_and_default_path(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--persist-env",
        "PATH",
        "--env",
        "PATH=/bin",
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        'printf "%s" "$PATH"',
        env={"PATH": "/host-only"},
    ).assert_ok()
    assert result.stdout == "/bin"


def test_missing_command_in_explicit_path(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--env",
        "PATH=/bin",
        "--",
        "missing-e2e-command",
    )

    assert result.returncode == 12, result.diagnostic()
    assert "enter failed: exec failed" in result.stderr, result.diagnostic()
    assert "No such file or directory" in result.stderr, result.diagnostic()


@pytest.mark.parametrize("failure,reason", [
    ("missing", "No such file or directory"),
    ("permissions", "Permission denied"),
    ("interpreter", "No such file or directory"),
])
def test_exec_failure_reports_operating_system_reason(
    unroot: UnrootRunner, tmp_path: Path, failure: str, reason: str
) -> None:
    root = create_rootfs(tmp_path / "root")
    command = root / "bin" / "broken-script"
    if failure != "missing":
        command.write_text("#!/missing-interpreter\n", encoding="utf-8")
        command.chmod(0o644 if failure == "permissions" else 0o755)
    result = unroot.run("enter", "--single", str(root), "--", "/bin/broken-script")
    assert result.returncode == 12, result.diagnostic()
    assert f"exec failed: {reason}" in result.stderr, result.diagnostic()


def test_qemu_options_explain_an_unrecognized_command(
    unroot: UnrootRunner, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    result = unroot.run("enter", "--single", str(root), "--qemu-cpu", "max",
                        "--", "/missing-command")
    assert result.returncode != 0
    assert "cannot apply QEMU options" in result.stderr
    assert "check the command and its interpreter" in result.stderr


@pytest.mark.parametrize("explicit", [False, True])
def test_missing_emulator_names_match_the_lookup(
    unroot: UnrootRunner, tmp_path: Path, explicit: bool
) -> None:
    root = create_rootfs(tmp_path / "root")
    header = bytearray(unroot.binary.read_bytes()[:64])
    order = "<" if header[5] == 1 else ">"
    host = struct.unpack_from(order + "H", header, 18)[0]
    target, qemu = (62, "qemu-x86_64") if host == 183 else (183, "qemu-aarch64")
    struct.pack_into(order + "H", header, 18, target)
    (root / "bin" / "foreign").write_bytes(header)
    (root / "bin" / "foreign").chmod(0o755)
    missing = str(tmp_path / "missing-qemu")
    options = ["--qemu", missing] if explicit else []
    result = unroot.run("enter", "--single", str(root), *options,
                        "--", "/bin/foreign", env={"PATH": str(tmp_path / "empty")})
    assert result.returncode != 0, result.diagnostic()
    expected = f"'{missing}'" if explicit else f"'{qemu}-static' or '{qemu}'"
    assert expected in result.stderr, result.diagnostic()


@pytest.mark.parametrize("status", [0, 37, 106])
def test_single_target_exit_is_not_an_exec_failure(
    unroot: UnrootRunner, tmp_path: Path, status: int
) -> None:
    busybox = find_static_busybox()
    if busybox is None:
        pytest.skip("a static BusyBox is required")
    root = create_rootfs(tmp_path / "root", busybox)
    result = unroot.run("enter", "--single", str(root), "--",
                        "/bin/busybox", "sh", "-c", f"exit {status}")
    assert result.returncode == status, result.diagnostic()
    assert "exec failed" not in result.stderr


def test_rooted_shebang_script(unroot: UnrootRunner, managed_rootfs: Path) -> None:
    script = managed_rootfs / "bin" / "e2e-script"
    script.write_text(
        "#!/bin/sh\nprintf 'shebang-ok:%s' \"$E2E_VALUE\"\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--env",
        "E2E_VALUE=inside",
        "--",
        "/bin/e2e-script",
    ).assert_ok()
    assert result.stdout == "shebang-ok:inside"


def test_rooted_absolute_executable_symlink(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    (managed_rootfs / "bin" / "printf").symlink_to("/bin/busybox")

    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/printf",
        "absolute-link-ok",
    ).assert_ok()

    assert result.stdout == "absolute-link-ok"


def test_readonly_file_map_rejects_writes(
    unroot: UnrootRunner,
    tmp_path: Path,
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for read-only mapping coverage",
    )
    root = create_rootfs(tmp_path / "single-root", busybox)
    source = tmp_path / "mapped-source"
    source.write_text("host-content\n", encoding="utf-8")

    unroot.run(
        "enter",
        "--single",
        str(root),
        "--map-ro",
        str(source),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        'test "$(cat "$1")" = host-content && ! printf changed > "$1"',
        "sh",
        str(source),
    ).assert_ok()

    assert source.read_text(encoding="utf-8") == "host-content\n"


def test_readonly_directory_map_protects_nested_mounts(
    unroot: UnrootRunner,
    tmp_path: Path,
    privileged_prefix: tuple[str, ...],
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    unshare = shutil.which("unshare")
    mount = shutil.which("mount")
    if unshare is None or mount is None:
        pytest.skip("unshare and mount are required for nested-mount coverage")

    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for nested-mount coverage",
    )
    root = create_rootfs(tmp_path / "native-root", busybox)
    source = tmp_path / "mapped-directory"
    nested = source / "nested"
    nested.mkdir(parents=True)
    script = r"""
set -eu
mount --make-rprivate /
mount -t tmpfs tmpfs "$1/nested"
printf original > "$1/nested/value"
"$3" enter --native "$2" --map-ro "$1:/tmp/mapped" -- \
  /bin/busybox sh -c '! printf changed > /tmp/mapped/nested/value'
test "$(cat "$1/nested/value")" = original
"""
    result = run_command(
        [
            *privileged_prefix,
            unshare,
            "--mount",
            "sh",
            "-c",
            script,
            "sh",
            str(source),
            str(root),
            str(unroot.binary),
        ]
    )

    assert result.returncode == 0, result.diagnostic()


def test_root_mount_preserves_existing_submount(
    unroot: UnrootRunner,
    tmp_path: Path,
    privileged_prefix: tuple[str, ...],
    require_capability: Callable[[bool, str, Optional[str]], None],
) -> None:
    unshare = shutil.which("unshare")
    mount = shutil.which("mount")
    require_capability(
        unshare is not None and mount is not None,
        "unshare and mount are required for nested rootfs mount coverage",
    )
    busybox = find_static_busybox()
    require_capability(
        busybox is not None,
        "a static BusyBox is required for nested rootfs mount coverage",
    )
    root = create_rootfs(tmp_path / "native-root", busybox)
    (root / "tmp" / "nested").mkdir()
    script = r"""
set -eu
mount --make-rprivate /
mount -t tmpfs tmpfs "$1/tmp/nested"
trap 'umount "$1/tmp/nested"' EXIT
printf visible > "$1/tmp/nested/marker"
test "$("$2" enter --native "$1" -- /bin/busybox cat /tmp/nested/marker)" = visible
"""
    result = run_command(
        [
            *privileged_prefix,
            unshare,
            "--mount",
            "sh",
            "-c",
            script,
            "sh",
            str(root),
            str(unroot.binary),
        ]
    )

    assert result.returncode == 0, result.diagnostic()


def test_bind_staging_rejects_symlinked_directory(
    unroot: UnrootRunner, managed_rootfs: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside-dev"
    outside.mkdir()
    (managed_rootfs / "dev").rmdir()
    (managed_rootfs / "dev").symlink_to(outside, target_is_directory=True)

    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "true",
    )

    assert result.returncode != 0, result.diagnostic()
    assert list(outside.iterdir()) == []


def test_child_exit_status_propagates(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        "exit 37",
    )
    assert result.returncode == 37, result.diagnostic()


def test_command_help_arguments_cross_the_separator_unchanged(
    unroot: UnrootRunner, managed_rootfs: Path
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        '[ "$1" = --help ] && [ "$2" = -h ] && exit 37',
        "sh",
        "--help",
        "-h",
    )

    assert result.returncode == 37, result.diagnostic()
    assert "Usage: unroot enter" not in result.stdout


@pytest.mark.parametrize(
    "status",
    [100, 101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111, 112, 201],
)
def test_child_exit_status_does_not_collide_with_setup_failures(
    unroot: UnrootRunner, managed_rootfs: Path, status: int
) -> None:
    result = unroot.run(
        "enter",
        str(managed_rootfs),
        "--",
        "/bin/busybox",
        "sh",
        "-c",
        f"exit {status}",
    )
    assert result.returncode == status, result.diagnostic()


@pytest.mark.private_binfmt
def test_binfmt_mount_is_private_and_writable(
    require_capability: Callable[[bool, str, Optional[str]], None],
    tmp_path: Path,
) -> None:
    name = f"unroot-e2e-{os.getpid()}"
    probe = probe_private_binfmt(tmp_path / "binfmt-probe", name)
    require_capability(
        probe.returncode == 0,
        "private binfmt_misc mounts are unavailable\n" + probe.diagnostic(),
        "private_binfmt",
    )
    assert probe.stdout.startswith("private-binfmt-ok:")
