import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def select(tmp_path, mode="auto", arch="x86_64", kvm=True, prepared=True):
    device = tmp_path / "kvm"
    if kvm:
        device.touch()
    vm = tmp_path / "vm"
    vm.mkdir(exist_ok=True)
    if prepared:
        for name in ("desktop.qcow2", "vmlinuz", "initrd.img", "cmdline.txt"):
            (vm / name).write_text("prepared")
    return subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; choose_profile "$2" "$3" "$4"',
            "bash",
            str(ROOT / "scripts/up.sh"),
            mode,
            str(device),
            arch,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "mode,arch,kvm,prepared,profile",
    [
        ("auto", "x86_64", True, True, "kvm"),
        ("auto", "x86_64", False, True, "container"),
        ("auto", "aarch64", True, True, "container"),
        ("auto", "x86_64", True, False, "container"),
        ("false", "x86_64", True, True, "container"),
    ],
)
def test_startup_chooses_a_usable_environment(tmp_path, mode, arch, kvm, prepared, profile):
    result = select(tmp_path, mode, arch, kvm, prepared)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == profile


@pytest.mark.parametrize(
    "arch,kvm,prepared", [("aarch64", True, True), ("x86_64", False, True), ("x86_64", True, False)]
)
def test_explicit_kvm_never_silently_starts_an_unusable_guest(tmp_path, arch, kvm, prepared):
    result = select(tmp_path, "true", arch, kvm, prepared)
    assert result.returncode != 0
    assert "USE_KVM=false" in result.stderr


def test_kvm_selection_only_needs_the_disk_with_its_own_boot_files(tmp_path):
    assert select(tmp_path).returncode == 0
    for name in ("vmlinuz", "initrd.img", "cmdline.txt"):
        (tmp_path / "vm" / name).unlink()
    result = select(tmp_path, prepared=False)
    assert result.returncode == 0 and result.stdout.strip() == "kvm"


@pytest.mark.parametrize("mode,expected_kvm", [("false", "false"), ("auto", "true")])
def test_container_primary_passes_host_kvm_policy_to_backend(tmp_path, mode, expected_kvm):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    startup = scripts / "up.sh"
    startup.write_bytes((ROOT / "scripts/up.sh").read_bytes())
    (tmp_path / ".env").write_text(f'USE_KVM="{mode}"\n')
    tools = tmp_path / "bin"
    tools.mkdir()
    docker = tools / "docker"
    docker.write_text("""#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
if sys.argv[1:]==['compose','version','--short']: print('2.34.0')
elif sys.argv[1:2]==['version']: print('1.48')
elif sys.argv[1:]==['compose','config','--environment']:
    print(Path('.env').read_text().replace('"', '').strip())
    print('OPENAI_API_KEY=never-print-this-value')
elif 'ai_desktop_agent.server.workspace_migration' in sys.argv:
    print('WORKSPACE_READY',flush=True)
    assert sys.stdin.readline().strip()=='commit'
else:
    Path(os.environ['STARTUP_RECORD']).write_text(json.dumps({'args':sys.argv[1:],'vnc':os.environ.get('VNC_HOST'),'kvm':os.environ.get('USE_KVM')}))
""")
    docker.chmod(0o755)
    output = tmp_path / "record.json"
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; host_has_kvm() { return 0; }; main', "bash", str(startup)],
        env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "STARTUP_RECORD": str(output)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "never-print-this-value" not in result.stdout + result.stderr
    record = json.loads(output.read_text())
    assert record["vnc"] == "desktop" and record["kvm"] == expected_kvm
    assert record["args"][-3:] == ["desktop", "backend", "frontend"]
    assert "container" in record["args"]
    assert "--wait" in record["args"]
    assert int(record["args"][record["args"].index("--wait-timeout") + 1]) > 0


def guarded_startup(tmp_path, failure=""):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    startup = scripts / "up.sh"
    startup.write_bytes((ROOT / "scripts/up.sh").read_bytes())
    (tmp_path / ".env").write_text("USE_KVM=false\n")
    tools = tmp_path / "bin"
    tools.mkdir()
    docker = tools / "docker"
    docker.write_text("""#!/usr/bin/env python3
import fcntl,json,os,sys,time
from pathlib import Path
args=sys.argv[1:]
def log(event):
    with Path(os.environ['STARTUP_EVENTS']).open('a') as out: out.write(event+'\\n')
if args==['compose','version','--short']: print(os.getenv('TEST_COMPOSE_VERSION','2.34.0'))
elif args[:1]==['version']: print(os.getenv('TEST_ENGINE_API','1.48'))
elif args==['compose','config','--environment']:
    print('USE_KVM=false')
    if os.environ.get('STARTUP_RUNTIME'): print('DESKTOP_RUNTIME='+os.environ['STARTUP_RUNTIME'])
elif args[:1]==['info']:
    assert 'runsc' in args[-1]
    log('runtime')
    if os.environ.get('STARTUP_RUNTIME_REGISTERED'): print('yes')
elif 'build' in args:
    Path(os.environ['STARTUP_EVENTS']+'.build').write_text(json.dumps(args))
    if os.environ.get('STARTUP_FAILURE')=='build':sys.exit(1)
elif 'ai_desktop_agent.server.workspace_migration' in args:
    with Path(os.environ['STARTUP_EVENTS']+'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        log('prepare')
        if os.environ.get('STARTUP_FAILURE')=='backup':sys.exit(1)
        print('WORKSPACE_READY',flush=True)
        log('commit' if sys.stdin.readline().strip()=='commit' else 'rollback')
elif 'stop' in args:
    assert args[-2:]==['stop','frontend']
    log('stop frontend')
elif 'up' in args:
    Path(os.environ['STARTUP_EVENTS']+'.up').write_text(json.dumps(args))
    log('up')
    time.sleep(.15)
    if os.environ.get('STARTUP_FAILURE')=='up':sys.exit(1)
""")
    docker.chmod(0o755)
    events = tmp_path / "events"
    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "STARTUP_EVENTS": str(events),
        "STARTUP_FAILURE": failure,
    }
    return startup, events, env


@pytest.mark.parametrize(
    "setting,value,message",
    [
        ("TEST_COMPOSE_VERSION", "2.33.1", "Docker Compose 2.34.0"),
        ("TEST_ENGINE_API", "1.47", "Docker Engine API 1.48"),
    ],
)
def test_unsupported_network_configuration_is_rejected_before_migration(
    tmp_path, setting, value, message
):
    startup, events, env = guarded_startup(tmp_path)
    env[setting] = value
    result = subprocess.run(
        ["bash", str(startup)], env=env, capture_output=True, text=True, timeout=10
    )
    assert result.returncode != 0 and message in result.stderr
    assert not events.exists() and not Path(str(events) + ".build").exists()


def test_update_refreshes_base_images_and_os_packages_before_migration(tmp_path):
    startup, events, env = guarded_startup(tmp_path, "build")
    before = datetime.now(UTC).date().isoformat()
    result = subprocess.run(
        ["bash", str(startup)], env=env, capture_output=True, text=True, timeout=10
    )
    after = datetime.now(UTC).date().isoformat()
    args = json.loads(Path(str(events) + ".build").read_text())
    assert "--pull" in args
    refresh = args[args.index("--build-arg") + 1]
    assert refresh in {f"PACKAGE_REFRESH={before}", f"PACKAGE_REFRESH={after}"}
    assert args[-3:] == ["desktop", "backend", "frontend"]
    assert result.returncode != 0
    assert not events.exists()


@pytest.mark.parametrize(
    "runtime,registered,events_expected,error",
    [
        ("invalid", False, [], "DESKTOP_RUNTIME"),
        ("runsc", False, ["runtime"], "requires the runsc runtime"),
        ("runsc", True, ["runtime", "prepare", "up", "commit"], ""),
    ],
)
def test_startup_validates_runtime_before_updating(
    tmp_path, runtime, registered, events_expected, error
):
    startup, events, env = guarded_startup(tmp_path)
    env["STARTUP_RUNTIME"] = runtime
    env["STARTUP_RUNTIME_REGISTERED"] = "1" if registered else ""
    result = subprocess.run(
        ["bash", str(startup)], env=env, capture_output=True, text=True, timeout=10
    )
    assert (result.returncode == 0) == (not error)
    assert error in result.stderr
    assert (events.read_text().splitlines() if events.exists() else []) == events_expected
    assert Path(str(events) + ".build").exists() == (not error)


@pytest.mark.parametrize(
    "failure,expected",
    [("build", []), ("backup", ["prepare"]), ("up", ["prepare", "up", "rollback"])],
)
def test_failed_update_never_commits_a_partial_migration(tmp_path, failure, expected):
    startup, events, env = guarded_startup(tmp_path, failure)
    result = subprocess.run(
        ["bash", str(startup)], env=env, capture_output=True, text=True, timeout=10
    )
    assert result.returncode != 0
    assert (events.read_text().splitlines() if events.exists() else []) == expected


@pytest.mark.parametrize(
    "option",
    ["--no-recreate", "--no-recreate=true", "--no-recreate=1", "--no-start", "--no-start=TRUE"],
)
def test_update_rejects_options_that_skip_migration_before_stopping_anything(tmp_path, option):
    startup, events, env = guarded_startup(tmp_path)
    result = subprocess.run(
        ["bash", str(startup), option], env=env, capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 2
    assert "Remove --no-recreate and --no-start" in result.stderr
    assert not events.exists()


def test_update_lock_stays_held_until_compose_finishes(tmp_path):
    startup, events, env = guarded_startup(tmp_path)
    processes = [
        subprocess.Popen(
            ["bash", str(startup)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    for process in processes:
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, stdout + stderr
    assert events.read_text().splitlines() == ["prepare", "up", "commit"] * 2


def guest_env(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    qemu = tools / "qemu-system-x86_64"
    qemu.write_text("""#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
Path(os.environ['QEMU_RECORD']).write_text(json.dumps(sys.argv[1:]))
""")
    qemu.chmod(0o755)
    base = tmp_path / "base.qcow2"
    base.write_bytes(b"original-template")
    for name in ("kernel", "initrd", "cmdline"):
        (tmp_path / name).write_text("prepared")
    return {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "USE_KVM": "false",
        "ALLOW_TCG_VM": "true",
        "VM_BASE_IMAGE": str(base),
        "VM_IMAGE": str(tmp_path / "work/default.qcow2"),
        "VM_KERNEL": str(tmp_path / "kernel"),
        "VM_INITRD": str(tmp_path / "initrd"),
        "CMDLINE_FILE": str(tmp_path / "cmdline"),
        "QMP_SOCK": str(tmp_path / "qmp.sock"),
        "QGA_SOCK": str(tmp_path / "qga.sock"),
        "QEMU_RECORD": str(tmp_path / "qemu.json"),
    }


def boot(env):
    return subprocess.run(
        ["bash", str(ROOT / "vm/entrypoint.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_fixed_guest_uses_private_disk_and_preserves_work_on_restart(tmp_path):
    env = guest_env(tmp_path)
    assert boot(env).returncode == 0
    work = Path(env["VM_IMAGE"])
    assert work.read_bytes() == b"original-template"
    work.write_bytes(b"saved-work")
    assert boot(env).returncode == 0
    assert work.read_bytes() == b"saved-work"
    assert Path(env["VM_BASE_IMAGE"]).read_bytes() == b"original-template"
    args = json.loads(Path(env["QEMU_RECORD"]).read_text())
    assert f"file={work},if=virtio,format=qcow2" in args
    assert env["VM_KERNEL"] in args and env["VM_INITRD"] in args


def test_failed_initial_copy_cannot_publish_a_partial_disk(tmp_path):
    env = guest_env(tmp_path)
    cp = tmp_path / "bin/cp"
    cp.write_text('#!/bin/bash\nprintf partial > "${@: -1}"\nexit 1\n')
    cp.chmod(0o755)
    assert boot(env).returncode != 0
    assert not Path(env["VM_IMAGE"]).exists()
    assert not list((tmp_path / "work").glob("*.??????"))
    cp.unlink()
    assert boot(env).returncode == 0
    assert Path(env["VM_IMAGE"]).read_bytes() == b"original-template"


def test_invalid_guest_files_fail_before_qemu_runs(tmp_path):
    env = guest_env(tmp_path)
    Path(env["VM_KERNEL"]).unlink()
    result = boot(env)
    assert result.returncode != 0
    assert "missing or invalid VM file" in result.stdout
    assert not Path(env["QEMU_RECORD"]).exists()


def test_guest_command_uses_the_requested_display_memory_boot_and_monitors(tmp_path):
    env = {**guest_env(tmp_path), "VM_MEMORY": "768", "VM_VNC_PORT": "5917"}
    result = boot(env)
    assert result.returncode == 0, result.stderr
    args = json.loads(Path(env["QEMU_RECORD"]).read_text())
    options = dict(zip(args[::2], args[1::2], strict=True))
    assert options["-m"] == "768"
    assert options["-vnc"] == "0.0.0.0:17"
    assert options["-cpu"] == "qemu64"
    assert options["-smp"] == "1"
    assert options["-kernel"] == env["VM_KERNEL"]
    assert options["-initrd"] == env["VM_INITRD"]
    assert options["-append"] == "prepared"
    assert options["-drive"] == f"file={env['VM_IMAGE']},if=virtio,format=qcow2"
    assert options["-serial"] == "stdio" and options["-display"] == "none"
    assert options["-mon"] == "chardev=qmp0,mode=control"
    assert f"socket,path={env['QMP_SOCK']},server=on,wait=off,id=qmp0" in args
    assert f"socket,path={env['QGA_SOCK']},server=on,wait=off,id=qga0" in args
    assert "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0" in args


def test_guest_never_launches_software_emulation_without_explicit_permission(tmp_path):
    env = {**guest_env(tmp_path), "ALLOW_TCG_VM": "false"}
    result = boot(env)
    assert result.returncode != 0
    assert not Path(env["QEMU_RECORD"]).exists()
    assert not Path(env["VM_IMAGE"]).exists()


def test_headless_keeps_the_scheduler_and_guest_but_stops_existing_ui(tmp_path):
    startup, events, env = guarded_startup(tmp_path)
    result = subprocess.run(
        ["bash", str(startup), "--headless", "--force-recreate"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    for phase in ("build", "up"):
        args = json.loads(Path(str(events) + "." + phase).read_text())
        assert args[-2:] == ["desktop", "backend"]
        assert "frontend" not in args and "--headless" not in args
        assert ("--force-recreate" in args) == (phase == "up")
    assert events.read_text().splitlines() == ["prepare", "up", "stop frontend", "commit"]
