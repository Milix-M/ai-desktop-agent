"""Check the Android image's readiness command without booting a guest."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "android" / "entrypoint.sh"


@pytest.fixture
def probe(tmp_path):
    for tool, script in {
        "nc": 'echo "$*" >> "$VNC_LOG"; exit "${VNC_RC:-0}"',
        "adb": (
            'echo "$ADB_SERVER_SOCKET $*" >> "$ADB_LOG"\n'
            'if [ "$1" = connect ]; then exit 0; fi\n'
            'echo "${BOOT_COMPLETED:-}"; exit "${ADB_RC:-0}"'
        ),
    }.items():
        binary = tmp_path / tool
        binary.write_text("#!/bin/sh\n" + script + "\n")
        binary.chmod(0o755)
    kernel = tmp_path / "kernel"
    initrd = tmp_path / "initrd.img"
    kernel.touch()
    initrd.touch()
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ANDROID_KERNEL": str(kernel),
        "ANDROID_INITRD": str(initrd),
        "ANDROID_VNC_PORT": "5902",
        "ANDROID_ADB_PORT": "5557",
        "VNC_LOG": str(tmp_path / "vnc.log"),
        "ADB_LOG": str(tmp_path / "adb.log"),
    }

    def run(**overrides):
        return subprocess.run(["bash", str(ENTRYPOINT), "healthcheck"], env=env | overrides)

    return run


@pytest.mark.parametrize(
    ("completed", "rc", "ready"), [("", "0", False), ("1", "1", False), ("1", "0", True)]
)
def test_direct_guest_waits_for_android_framework(tmp_path, probe, completed, rc, ready):
    result = probe(BOOT_COMPLETED=completed, ADB_RC=rc)
    assert (result.returncode == 0) is ready
    assert (tmp_path / "vnc.log").read_text().splitlines() == ["-z 127.0.0.1 5902"]
    socket = "localfilesystem:/run/android-health-adb.sock"
    assert (tmp_path / "adb.log").read_text().splitlines() == [
        f"{socket} connect 127.0.0.1:5557",
        f"{socket} -s 127.0.0.1:5557 shell getprop sys.boot_completed",
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"ANDROID_ADB_FORWARD": "0"},
        {"ANDROID_ADB_TCP": "0"},
        {"ANDROID_VIRT_WIFI": "1"},
        {"ANDROID_KERNEL": "/no-such-kernel"},
        {"ANDROID_APPEND": "ADB_TCP=0 VIRT_WIFI=0"},
    ],
)
def test_manual_boot_modes_use_vnc_readiness(tmp_path, probe, options):
    assert probe(**options).returncode == 0
    assert probe(**options, VNC_RC="1").returncode != 0
    assert not (tmp_path / "adb.log").exists()


def test_unavailable_display_is_not_ready_even_after_boot(tmp_path, probe):
    assert probe(VNC_RC="1", BOOT_COMPLETED="1").returncode != 0
    assert not (tmp_path / "adb.log").exists()


def test_direct_boot_retries_format_after_interrupted_first_start(tmp_path):
    mkfs = shutil.which("mkfs.ext4")
    blkid = shutil.which("blkid")
    if not mkfs or not blkid:
        pytest.skip("requires e2fsprogs and util-linux")
    disk = tmp_path / "data.img"
    assets = tmp_path / "boot"
    assets.touch()
    qemu = tmp_path / "qemu-system-x86_64"
    qemu.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$GUEST_ARGS"\n')
    qemu.chmod(0o755)
    broken_mkfs = tmp_path / "mkfs.ext4"
    broken_mkfs.write_text('#!/bin/bash\nprintf incomplete > "${!#}"\nexit 1\n')
    broken_mkfs.chmod(0o755)
    args = tmp_path / "qemu-args"
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "USE_KVM": "false",
        "ALLOW_TCG_VM": "true",
        "ANDROID_VNC_PORT": "5900",
        "ANDROID_KERNEL": str(assets),
        "ANDROID_INITRD": str(assets),
        "ANDROID_ISO": str(assets),
        "ANDROID_APKS_DIR": str(tmp_path),
        "ANDROID_DATA_IMG": str(disk),
        "ANDROID_DATA_SIZE_MB": "8",
        "GUEST_ARGS": str(args),
    }
    assert subprocess.run(["bash", ENTRYPOINT], env=env).returncode != 0
    assert not args.exists()
    assert not disk.exists()
    broken_mkfs.unlink()
    subprocess.run(["bash", ENTRYPOINT], env=env, check=True)
    assert f"file={disk},if=virtio,format=raw" in args.read_text().splitlines()
    probe_type = [blkid, "-p", "-s", "TYPE", "-o", "value", str(disk)]
    assert subprocess.check_output(probe_type, text=True).strip() == "ext4"
    uuid = [blkid, "-p", "-s", "UUID", "-o", "value", str(disk)]
    identity = subprocess.check_output(uuid)
    subprocess.run(["bash", ENTRYPOINT], env=env, check=True)
    assert subprocess.check_output(uuid) == identity
