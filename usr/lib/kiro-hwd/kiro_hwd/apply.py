"""Turn a Choice into a package list and the system changes that go with it."""

import json
import re
import subprocess
from pathlib import Path

from .profiles import Choice, Prime

ETC = Path("/etc")
MKINITCPIO_DIR = ETC / "mkinitcpio.conf.d"
MODPROBE_DIR = Path("/etc/modprobe.d")
MODPROBE_FILE = "10-kiro-hwd-nvidia.conf"
# Fine-grained runtime D3: Turing laptops need it set; Ampere+ get it from the driver default, older cards
# and desktops don't support it.
TURING_POWER = "options nvidia NVreg_DynamicPowerManagement=0x02\n"
FLIP_FILE = "11-kiro-hwd-flip.conf"
# NVIDIA bug 7126445 (open-gpu-kernel-modules #1553): on 620.x a Wayland compositor gets "Flip event timeout" and a
# black screen at login with 2+ screens. This option cleared it on riker (RTX 2060, 2 screens, 17 tests). The file
# follows the installed nvidia-utils version: drop a branch here once NVIDIA ships a fixed driver in it.
FLIP_BRANCHES = ("620.",)
FLIP_FIX = (
    "# NVIDIA 620.x: black screen at the Wayland login with 2+ screens (NVIDIA bug 7126445).\n"
    "options nvidia_modeset opportunistic_flip_sync=0\n"
)
STATE_FILE = Path("/var/lib/kiro-hwd/state")
DROP_KMS_HOOK = "HOOKS=(${HOOKS[@]/kms/})\n"
HEADER = "# Written by kiro-hwd. Removed or rewritten on the next kiro-hwd install.\n"
# The display manager waits for nvidia_drm instead of the modules going into the initramfs (no early KMS): the same
# idea as CachyOS's drm-module-awaiter (chwd ea6252d, 2026-09-27) and the Arch wiki's "Xorg fails during boot".
# Early KMS breaks hibernation and adds ~30 MB to every initramfs. Before this, SDDM's X server could start while the
# driver was still loading and crash ("Failed to read display number from pipe", riker 2026-11-30).
DRM_WAIT_TARGET = "kiro-hwd-nvidia-drm.target"
DRM_WAIT_TIMEOUT = 60  # seconds: a driver that never loads must not hold the login screen back for long
DRM_WAIT_MARK = Path("/var/lib/kiro-hwd/drm-wait-done")  # `drm-wait --once` ran: a removed file stays removed
OLD_EARLY_KMS = "10-kiro-hwd.conf"  # MODULES+=(nvidia …) written by kiro-hwd up to 26.11-06
# Driver packages of another NVIDIA branch block an install; kiro-hwd never removes them itself.
DRIVER_PREFIXES = ("nvidia", "lib32-nvidia", "opencl-nvidia", "lib32-opencl-nvidia")
# Kiro installs no lib32 itself (multilib is off). When the user turned multilib on and set up Steam (Gaming Tweak
# Tool does), a driver install must bring the 32-bit half of the new driver, or Steam loses its Vulkan driver.
LIB32_FOR = {
    "nvidia-utils": "lib32-nvidia-utils",
    "opencl-nvidia": "lib32-opencl-nvidia",
    "nvidia-580xx-utils": "lib32-nvidia-580xx-utils",
    "opencl-nvidia-580xx": "lib32-opencl-nvidia-580xx",
}
STEAM_MARKERS = ("steam", "lib32-vulkan-icd-loader")


def kernel_headers(modules: Path = Path("/usr/lib/modules")) -> list[str]:
    """<pkgbase>-headers for every installed kernel."""
    names = {f.read_text().strip() for f in modules.glob("*/pkgbase") if f.is_file()}
    return [f"{name}-headers" for name in sorted(names)]


def package_list(choice: Choice, prime: Prime, headers: list[str], lib32: bool = False) -> list[str]:
    """Every package the choice needs, in a stable order without duplicates; lib32 adds the 32-bit halves."""
    profile = choice.profile
    pkgs = list(profile.packages)
    if profile.headers:
        pkgs += headers
    if choice.prime:
        pkgs += prime.packages
    if lib32:
        pkgs += [LIB32_FOR[p] for p in profile.packages if p in LIB32_FOR]
    return list(dict.fromkeys(pkgs))


def wants_lib32(installed: set[str], enabled: list[str]) -> bool:
    """True when multilib is on and Steam (or its 32-bit Vulkan loader) is installed."""
    return "multilib" in enabled and any(p in installed for p in STEAM_MARKERS)


def remove_command(conflicts: list[str]) -> str:
    """The command that removes another branch, 32-bit halves included, in one go."""
    # -dd: Steam depends on a lib32 Vulkan driver; the next kiro-hwd install brings the new branch's one
    return "pacman -Rdd " + " ".join(conflicts)


def conflicting_drivers(installed: set[str], wanted: list[str]) -> list[str]:
    """Installed NVIDIA driver packages that are not part of this install (another branch)."""
    return sorted(p for p in installed if p.startswith(DRIVER_PREFIXES) and p not in wanted and p != "nvidia-prime")


def control_library_to_swap(installed: set[str], wanted: list[str]) -> str:
    """The installed libxnvctrl of another branch, which the new nvidia-settings replaces; "" when there is none."""
    # Kiro ships libxnvctrl without a driver, for xfce4-sensors-plugin. libxnvctrl-580xx conflicts with it and provides
    # it, and pacman --noconfirm answers "no" to that swap: no driver at all on Pascal (MSI laptop, 2026-12-31).
    own = "libxnvctrl-580xx" if "nvidia-580xx-settings" in wanted else "libxnvctrl"
    return next((p for p in ("libxnvctrl", "libxnvctrl-580xx") if p in installed and p != own), "")


def initramfs_command(cmdline: Path = Path("/proc/cmdline")) -> list[str]:
    """The command that rebuilds the initramfs this machine boots from."""
    # systemd-boot entries made by kernel-install boot <ESP>/<machine-id>/<kernel>/initrd. mkinitcpio -P only writes
    # /boot/initramfs-*.img, so the booted copy stayed old (riker, 2026-12-31). systemd-boot passes such an entry's
    # initrd on the kernel command line with backslashes; GRUB, limine and refind don't.
    if cmdline.is_file() and "initrd=\\" in cmdline.read_text():
        return ["kernel-install", "add-all"]
    return ["mkinitcpio", "-P"]


def rebuild_initramfs() -> None:
    """Rebuild the initramfs this machine boots from."""
    subprocess.run(initramfs_command(), check=True)


def installed_packages() -> set[str]:
    """Names of all installed packages."""
    out = subprocess.run(["pacman", "-Qq"], capture_output=True, text=True, check=False).stdout
    return set(out.split())


def drm_wait_files(etc: Path = ETC) -> dict[Path, str]:
    """The files that make the display manager wait for nvidia_drm, with their text."""
    return {
        # udev turns the loaded module into a systemd device unit: sys-module-nvidia_drm.device
        etc / "udev/rules.d/71-kiro-hwd-nvidia-drm.rules":
            HEADER + 'ACTION=="add", SUBSYSTEM=="module", KERNEL=="nvidia_drm", TAG+="systemd"\n',
        # load it during early boot (systemd-modules-load), not only when udev gets to the card
        etc / "modules-load.d/kiro-hwd-nvidia.conf": HEADER + "nvidia_drm\n",
        etc / f"systemd/system/{DRM_WAIT_TARGET}": (
            HEADER + "[Unit]\nDescription=Wait for the NVIDIA DRM driver before the login screen (kiro-hwd)\n"
            "Wants=sys-module-nvidia_drm.device\nAfter=sys-module-nvidia_drm.device\n"
            f"JobTimeoutSec={DRM_WAIT_TIMEOUT}s\n"),
        # Wants (soft): when the driver never loads, the target times out and the login screen starts anyway
        etc / "systemd/system/display-manager.service.d/10-kiro-hwd-nvidia.conf":
            HEADER + f"[Unit]\nWants={DRM_WAIT_TARGET}\nAfter={DRM_WAIT_TARGET}\n",
    }


def write_drm_wait(choice: Choice, etc: Path = ETC) -> tuple[list[Path], list[Path], bool]:
    """Make the display manager wait for nvidia_drm; on a desktop drop the kms hook so nouveau stays out of the
    initramfs. Return (written, removed, initramfs_changed). kiro-hwd's own old early-KMS file goes."""
    written, removed = [], []
    for path, text in drm_wait_files(etc).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        written.append(path)
    conf_dir = etc / "mkinitcpio.conf.d"
    conf_dir.mkdir(parents=True, exist_ok=True)
    old = conf_dir / OLD_EARLY_KMS
    if old.is_file() and old.read_text().startswith(HEADER):
        old.unlink()
        removed.append(old)
    kms = conf_dir / "10-kiro-hwd-kms.conf"
    before = kms.read_text() if kms.is_file() else None
    if choice.prime:
        kms.unlink(missing_ok=True)
        if before is not None:
            removed.append(kms)
    else:
        kms.write_text(HEADER + DROP_KMS_HOOK)
        written.append(kms)
    after = kms.read_text() if kms.is_file() else None
    return written, removed, bool(removed) or before != after


def remove_drm_wait(etc: Path = ETC) -> list[Path]:
    """Remove kiro-hwd's own drm-wait files and kms drop-in (header-marked only); return what was removed."""
    removed = []
    for path in [*drm_wait_files(etc), etc / "mkinitcpio.conf.d" / "10-kiro-hwd-kms.conf"]:
        if path.is_file() and path.read_text().startswith(HEADER):
            path.unlink()
            removed.append(path)
    return removed


def nvidia_driver_installed(installed: set[str]) -> bool:
    """True when a proprietary NVIDIA driver is installed (nvidia-utils or a legacy nvidia-NNNxx-utils)."""
    return any(re.fullmatch(r"nvidia(-\d+xx)?-utils", pkg) for pkg in installed)


def drm_wait_skip_reason(choice: Choice, installed: set[str]) -> str | None:
    """Why `kiro-hwd drm-wait` writes nothing, or None when it should write its files."""
    if not nvidia_driver_installed(installed):
        return "no NVIDIA driver installed"
    if not choice.profile or not choice.profile.packages:
        return "no GPU here needs the NVIDIA driver"
    return None


def needs_turing_power(choice: Choice, turing_ids: set[str]) -> bool:
    """True on a PRIME laptop whose NVIDIA GPU is Turing."""
    return bool(choice.prime and choice.gpu and choice.gpu.device in turing_ids)


def write_modprobe(choice: Choice, turing_ids: set[str], conf_dir: Path = MODPROBE_DIR) -> list[Path]:
    """Write the Turing laptop power option, or remove a stale one on any other machine."""
    conf = conf_dir / MODPROBE_FILE
    if not needs_turing_power(choice, turing_ids):
        conf.unlink(missing_ok=True)
        return []
    conf_dir.mkdir(parents=True, exist_ok=True)
    conf.write_text(HEADER + TURING_POWER)
    return [conf]


def nvidia_utils_version() -> str | None:
    """Installed nvidia-utils version, or None when it is not installed."""
    out = subprocess.run(["pacman", "-Q", "nvidia-utils"], capture_output=True, text=True, check=False)
    parts = out.stdout.split()
    return parts[1] if out.returncode == 0 and len(parts) == 2 else None


def needs_flip_fix(version: str | None) -> bool:
    """True for an nvidia-utils version on a branch with the flip-timeout bug."""
    return bool(version and version.startswith(FLIP_BRANCHES))


def write_flip_fix(version: str | None, conf_dir: Path = MODPROBE_DIR) -> tuple[Path | None, bool]:
    """Write or remove the flip-timeout option; return the file written (or None) and whether anything changed."""
    conf = conf_dir / FLIP_FILE
    if not needs_flip_fix(version):
        existed = conf.exists()
        conf.unlink(missing_ok=True)
        return None, existed
    text = HEADER + FLIP_FIX
    if conf.is_file() and conf.read_text() == text:
        return conf, False
    conf_dir.mkdir(parents=True, exist_ok=True)
    conf.write_text(text)
    return conf, True


def enable_services(services: list[str]) -> None:
    """Enable systemd units (works in a chroot: no running systemd needed)."""
    for unit in services:
        subprocess.run(["systemctl", "enable", unit], check=True)


def write_state(choice: Choice, packages: list[tuple[str, str]], version: str, path: Path = STATE_FILE) -> None:
    """Record what was installed, for kiro-audit and support."""
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "version": version,
        "profile": choice.profile.name,
        "prime": choice.prime,
        "gpu": choice.gpu.label(),
        "packages": [f"{repo}/{pkg}" for repo, pkg in packages],
    }
    path.write_text(json.dumps(state, indent=2) + "\n")
