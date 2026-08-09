#!/usr/bin/env python3
"""True cold-box proof: run the real install in a fresh QEMU VM.

The bwrap matrix (scripts/bootstrap_smoke.py) shares the host userland and only
exercises the staging path. This is the higher-fidelity tier: it boots a genuinely
fresh Ubuntu 24.04 aarch64 cloud image (no Python 3.14, no CPython build-libs, a
real apt) under KVM, stubs nvidia-smi (QEMU has no GPU), clones the PUBLIC
meetingscribe release exactly as a customer would, and runs `./bootstrap.sh`. It
proves on THIS machine that the published install actually works on a cold box
before we ask the customer to re-run.

Stop point: `MEETING_SCRIBE_STAGE_ONLY=1` (mise precompiled python + staging venv
+ console self-check), which stops before the operator handoff. The full operator
clone + k3s + GPU provision tail cannot run under QEMU (no GPU); that needs real
hardware. The VM signals PASS/FAIL over the serial console.

Usage:
    bootstrap_qemu_smoke.py [--mem 4096] [--timeout 1800] [--keep]

Needs: qemu-system-aarch64, KVM (/dev/kvm), AAVMF UEFI firmware, xorriso, and the
cloud image (auto-downloaded + cached under ~/.cache/sddc/bootstrap-qemu).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

CACHE = Path(
    os.environ.get("SDDC_QEMU_SMOKE_CACHE", str(Path.home() / ".cache" / "sddc" / "bootstrap-qemu"))
)
IMG_URL = "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-arm64.img"
BASE_IMG = CACHE / "noble-server-cloudimg-arm64.img"
PUBLIC_REPO = "https://github.com/sddcinfo/meetingscribe.git"

_FW_CODE_CANDIDATES = ("/usr/share/AAVMF/AAVMF_CODE.fd", "/usr/share/qemu-efi-aarch64/QEMU_EFI.fd")
_FW_VARS_CANDIDATES = ("/usr/share/AAVMF/AAVMF_VARS.fd",)

SENTINEL = "QEMU_SMOKE_RESULT="


def _log(m: str) -> None:
    print(f"[qemu-smoke] {m}", flush=True)


def _need(tool: str) -> str:
    p = shutil.which(tool)
    if not p:
        raise SystemExit(f"required tool not found: {tool}")
    return p


def _firmware() -> tuple[str, str]:
    code = next((c for c in _FW_CODE_CANDIDATES if Path(c).exists()), None)
    varsf = next((v for v in _FW_VARS_CANDIDATES if Path(v).exists()), None)
    if not code or not varsf:
        raise SystemExit("AAVMF UEFI firmware not found (install qemu-efi-aarch64)")
    return code, varsf


def _ensure_image() -> None:
    if BASE_IMG.exists():
        return
    CACHE.mkdir(parents=True, exist_ok=True)
    _log(f"downloading cloud image -> {BASE_IMG}")
    tmp = BASE_IMG.with_suffix(".tmp")
    r = subprocess.run(["curl", "-fsSL", "-o", str(tmp), IMG_URL])
    if r.returncode != 0:
        raise SystemExit("cloud image download failed")
    tmp.rename(BASE_IMG)


def _user_data() -> str:
    # Clone the PUBLIC release, exactly as a customer would.
    clone = (
        "git clone --depth 1 " + PUBLIC_REPO + " /opt/src || "
        '{ echo "' + SENTINEL + 'FAIL stage=clone" > /dev/console; poweroff; }'
    )
    run = "\n".join(
        [
            "#!/bin/bash",
            "exec > >(tee /dev/console) 2>&1",
            "set -x",
            'echo "QEMU_SMOKE: cold-box bootstrap staging proof starting"',
            "export DEBIAN_FRONTEND=noninteractive",
            "apt-get update -y && apt-get install -y git curl ca-certificates rsync",
            "command -v python3 && python3 --version || true",
            clone,
            "cd /opt/src",
            # the actual customer command, GPU-stubbed and stopped at staging.
            # STAGE_SKIP_DEPS keeps the in-VM install light (mise python + venv +
            # editable install, no gigabyte CUDA lockfile) so a small VM cannot
            # OOM; the real-lockfile install is proven separately by the bwrap
            # harness --full-deps. The recurring bugs are in venv creation, which
            # this fully exercises on a genuinely fresh OS.
            "MEETING_SCRIBE_SKIP_GPU_CHECK=1 MEETING_SCRIBE_STAGE_ONLY=1 "
            "MEETING_SCRIBE_STAGE_SKIP_DEPS=1 MEETING_SCRIBE_NO_SELF_UPDATE=1 ./bootstrap.sh",
            "rc=$?",
            'if [ "$rc" -eq 0 ]; then echo "' + SENTINEL + 'PASS rc=0" > /dev/console; '
            'else echo "' + SENTINEL + 'FAIL rc=$rc" > /dev/console; fi',
            "sync; poweroff",
        ]
    )
    indented = "\n".join("      " + line for line in run.splitlines())
    return "\n".join(
        [
            "#cloud-config",
            "hostname: smokebox",
            "write_files:",
            "  - path: /usr/local/bin/nvidia-smi",
            "    permissions: '0755'",
            "    content: |",
            "      #!/bin/sh",
            '      echo "stub nvidia-smi (QEMU smoke; no GPU)"',
            "      exit 0",
            "  - path: /root/run-smoke.sh",
            "    permissions: '0755'",
            "    content: |",
            indented,
            "runcmd:",
            "  - [ bash, /root/run-smoke.sh ]",
            "",
        ]
    )


def _make_seed(workdir: Path) -> Path:
    (workdir / "user-data").write_text(_user_data())
    (workdir / "meta-data").write_text("instance-id: smokebox-001\nlocal-hostname: smokebox\n")
    seed = workdir / "seed.iso"
    subprocess.run(
        [
            _need("xorriso"),
            "-as",
            "mkisofs",
            "-V",
            "CIDATA",
            "-J",
            "-r",
            "-quiet",
            "-o",
            str(seed),
            str(workdir / "user-data"),
            str(workdir / "meta-data"),
        ],
        check=True,
    )
    return seed


def run(mem: int, timeout: int, keep: bool) -> int:
    for t in ("qemu-system-aarch64", "qemu-img", "xorriso", "curl"):
        _need(t)
    if not Path("/dev/kvm").exists():
        raise SystemExit("/dev/kvm not present - KVM required")
    code_fw, vars_fw = _firmware()
    _ensure_image()

    CACHE.mkdir(parents=True, exist_ok=True)
    workdir = CACHE / f"run-{int(time.time())}"
    workdir.mkdir(parents=True, exist_ok=True)
    serial = workdir / "serial.log"
    try:
        overlay = workdir / "overlay.qcow2"
        subprocess.run(
            [
                "qemu-img",
                "create",
                "-f",
                "qcow2",
                "-F",
                "qcow2",
                "-b",
                str(BASE_IMG),
                str(overlay),
                "20G",
            ],
            check=True,
            capture_output=True,
        )
        nvram = workdir / "vars.fd"
        shutil.copy(vars_fw, nvram)
        seed = _make_seed(workdir)

        argv = [
            "qemu-system-aarch64",
            "-machine",
            "virt",
            "-cpu",
            "host",
            "-accel",
            "kvm",
            "-smp",
            "4",
            "-m",
            str(mem),
            "-drive",
            f"if=pflash,format=raw,readonly=on,file={code_fw}",
            "-drive",
            f"if=pflash,format=raw,file={nvram}",
            "-drive",
            f"file={overlay},format=qcow2,if=virtio",
            "-drive",
            f"file={seed},format=raw,if=virtio,media=cdrom",
            "-netdev",
            "user,id=n0",
            "-device",
            "virtio-net-pci,netdev=n0",
            "-serial",
            f"file:{serial}",
            "-display",
            "none",
            "-no-reboot",
        ]
        _log(f"booting fresh Ubuntu 24.04 aarch64 ({mem}MB); serial -> {serial}")
        proc = subprocess.Popen(argv)
        result = _poll_serial(proc, serial, timeout)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
        return result
    finally:
        if keep:
            _log(f"workdir kept: {workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


def _poll_serial(proc: subprocess.Popen, serial: Path, timeout: int) -> int:
    deadline = time.monotonic() + timeout
    last = 0
    while time.monotonic() < deadline:
        if serial.exists():
            text = serial.read_text(errors="replace")
            if SENTINEL in text:
                line = next(ln for ln in text.splitlines() if SENTINEL in ln)
                _log(f"result line: {line.strip()}")
                ok = f"{SENTINEL}PASS" in text
                _log("COLD-BOX INSTALL: PASS" if ok else "COLD-BOX INSTALL: FAIL")
                tail = "\n".join(text.splitlines()[-30:])
                _log(f"serial tail:\n{tail}")
                return 0 if ok else 1
            if len(text) > last:
                last = len(text)
        if proc.poll() is not None and SENTINEL not in (
            serial.read_text(errors="replace") if serial.exists() else ""
        ):
            _log("VM exited before emitting a result")
            tail = "\n".join(
                (serial.read_text(errors="replace").splitlines() if serial.exists() else [])[-40:]
            )
            _log(f"serial tail:\n{tail}")
            return 1
        time.sleep(5)
    _log(f"timed out after {timeout}s waiting for the install result")
    tail = "\n".join(
        (serial.read_text(errors="replace").splitlines() if serial.exists() else [])[-40:]
    )
    _log(f"serial tail:\n{tail}")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--mem", type=int, default=4096, help="VM memory in MB")
    ap.add_argument(
        "--timeout", type=int, default=1800, help="seconds to wait for the install result"
    )
    ap.add_argument(
        "--keep", action="store_true", help="keep the run workdir (serial log, overlay)"
    )
    ap.add_argument(
        "--dump-cloud-init",
        action="store_true",
        help="print the generated cloud-init user-data and exit",
    )
    args = ap.parse_args()
    if args.dump_cloud_init:
        print(_user_data())
        return 0
    return run(args.mem, args.timeout, args.keep)


if __name__ == "__main__":
    sys.exit(main())
