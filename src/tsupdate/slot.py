"""Boot slots: one kernel set per root partition on the shared boot partition.

The Raspberry Pi firmware prepends ``os_prefix`` to the kernel, initramfs, cmdline file,
DTBs and overlays. Each root partition gets its own directory on the boot partition, named
after its partition label (``slot-rootfs/`` for p2, ``slot-clonefs/`` for p3). A small
dispatcher ``config.txt`` at the top level selects the slot:

    [all]
    arm_64bit=1
    os_prefix=slot-rootfs/
    include slot-rootfs/config.txt

``tryboot.txt`` is the same dispatcher pointing at the slot being tried, so switching kernel
set and root partition is a single atomic rename of ``config.txt`` on persist.

A slot is always built from the root partition it belongs to (kernels in ``/boot``, DTBs and
overlays in ``/usr/lib/linux-image-*``, the slot's ``config.txt`` and our own overlays in
``/usr/lib/tsos/boot-slot``), so an update needs no slot payload. The image build, the kernel
hook and tsupdate share this module (``tsupdate slot build``).

See trackIT-Systems/tsOS-base#38 and the wiki page "Raspberry Pi boot slots".
"""

import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from tsupdate.errors import UpdateError

logger = logging.getLogger(__name__)

SLOT_PREFIX = "slot-"

# Relative to a root partition: what the image ships for the slot (tsOS-base#67).
BOOT_SLOT_SOURCE = Path("usr/lib/tsos/boot-slot")
FIRMWARE_SOURCE = Path("usr/lib/raspi-firmware")

# Kernel flavours with a 64-bit kernel set, and the suffix of their boot file names
# (kernel8.img / initramfs8, kernel_2712.img / initramfs_2712), as z50-raspi-firmware names them.
FLAVOUR_SUFFIX = {"v8": "8", "2712": "_2712"}

# Which config.txt filter loads which flavour. The firmware picks kernel_2712.img on the
# Pi 5 family and kernel8.img everywhere else (with arm_64bit=1). The initramfs has to be
# named explicitly: auto_initramfs together with os_prefix hangs the Pi 3 and Pi 4 firmware.
FLAVOUR_FILTER = {"v8": "all", "2712": "pi5"}

# Marker written into a slot right before its first tryboot, so a failed conversion is
# not retried on every boot.
TRYBOOT_MARKER = ".tryboot-attempted"

SLOT_BLOCK_BEGIN = "# --- boot slot (tsupdate) ---"
SLOT_BLOCK_END = "# --- end of boot slot (tsupdate) ---"


@dataclass(frozen=True)
class KernelSet:
    """One installed kernel flavour in a root partition."""

    flavour: str
    version: str
    image: Path
    initrd: Path
    lib_dir: Path

    @property
    def suffix(self) -> str:
        return FLAVOUR_SUFFIX[self.flavour]

    @property
    def dtb_dir(self) -> Path:
        return self.lib_dir / "broadcom"

    @property
    def overlay_dir(self) -> Path:
        return self.lib_dir / "overlays"


def slot_name(label: str) -> str:
    """Directory name of the slot for a root partition label (``rootfs`` -> ``slot-rootfs``)."""
    if not label or "/" in label or label.startswith("."):
        raise UpdateError(f"Invalid partition label for a boot slot: {label!r}")
    return f"{SLOT_PREFIX}{label}"


def _version_key(version: str) -> List[object]:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", version)]


def find_kernel_sets(root: Path) -> Dict[str, KernelSet]:
    """Find the newest kernel of each supported flavour in a root partition.

    Raises:
        UpdateError: No supported kernel, or a kernel without initramfs or DTBs.
    """
    newest: Dict[str, str] = {}
    boot = root / "boot"
    # Sorted ascending, so the newest version per flavour wins
    for image in sorted(boot.glob("vmlinuz-*"), key=lambda p: _version_key(p.name)):
        version = image.name[len("vmlinuz-"):]
        flavour = version.rsplit("-rpi-", 1)[-1] if "-rpi-" in version else ""
        if flavour not in FLAVOUR_SUFFIX:
            logger.debug("Skipping kernel %s (flavour %r has no boot slot support)", image.name, flavour)
            continue
        newest[flavour] = version
    found: Dict[str, KernelSet] = {}
    for flavour, version in newest.items():
        initrd = boot / f"initrd.img-{version}"
        lib_dir = root / "usr" / "lib" / f"linux-image-{version}"
        if not initrd.is_file():
            raise UpdateError(f"Kernel {version} in {root} has no initramfs ({initrd})")
        if not (lib_dir / "broadcom").is_dir():
            raise UpdateError(f"Kernel {version} in {root} has no DTBs ({lib_dir / 'broadcom'})")
        found[flavour] = KernelSet(flavour, version, boot / f"vmlinuz-{version}", initrd, lib_dir)
    if not found:
        raise UpdateError(f"No 64-bit Raspberry Pi kernel (v8, 2712) found in {boot}")
    return found


def initramfs_block(kernels: Dict[str, KernelSet]) -> str:
    """The explicit initramfs lines of a slot config, with model filters."""
    lines = []
    for flavour in sorted(kernels, key=lambda f: FLAVOUR_FILTER[f] != "all"):
        lines.append(f"[{FLAVOUR_FILTER[flavour]}]")
        lines.append(f"initramfs initramfs{kernels[flavour].suffix} followkernel")
    lines.append("[all]")
    return "\n".join(lines)


# Lines a slot config must not keep from a flat config: the slot block sets them itself,
# and os_prefix/include must only ever come from the dispatcher.
_STRIP_RE = re.compile(r"^\s*(auto_initramfs\s*=|initramfs\s|os_prefix\s*=|include\s|cmdline\s*=)")


def make_slot_config(base_config: str, kernels: Dict[str, KernelSet]) -> str:
    """Turn a config.txt into the config of a slot.

    Drops ``auto_initramfs``, ``initramfs``, ``os_prefix``, ``include`` and ``cmdline`` lines and
    any previous slot block, then puts a slot block with explicit initramfs lines per model and
    ``cmdline=cmdline.txt`` (resolved inside the slot through ``os_prefix``) at the top. Lines a
    variant appends to the slot config later stay outside the block.
    """
    kept = [line for line in strip_slot_block(base_config).splitlines() if not _STRIP_RE.match(line)]
    while kept and not kept[0].strip():
        kept.pop(0)
    block = [SLOT_BLOCK_BEGIN, initramfs_block(kernels), "cmdline=cmdline.txt", SLOT_BLOCK_END]
    return "\n".join(block + kept) + "\n"


def dispatcher_config(label: str) -> str:
    """The top-level config.txt / tryboot.txt that boots the slot of ``label``."""
    name = slot_name(label)
    return (
        "# Boot slot dispatcher, written by tsupdate. Edit the slot's config.txt instead.\n"
        "[all]\n"
        "arm_64bit=1\n"
        f"os_prefix={name}/\n"
        f"include {name}/config.txt\n"
    )


_OS_PREFIX_RE = re.compile(rf"^\s*os_prefix\s*=\s*{SLOT_PREFIX}([^/\s]+)/\s*$", re.MULTILINE)


def slot_label_in(config_text: str) -> Optional[str]:
    """The slot label a dispatcher config points at, or None for a flat config."""
    matches = _OS_PREFIX_RE.findall(config_text)
    return matches[-1] if matches else None


def configured_slot(boot_dir: Path) -> Optional[str]:
    """Label of the slot that the regular boot (config.txt) uses, None if the layout is flat."""
    try:
        return slot_label_in((boot_dir / "config.txt").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def is_slotted(boot_dir: Path) -> bool:
    return configured_slot(boot_dir) is not None


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_file(src: Path, dst: Path) -> None:
    """Copy file contents (no metadata: the boot partition is vfat) and fsync."""
    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        shutil.copyfileobj(fsrc, fdst, 1024 * 1024)
        fdst.flush()
        os.fsync(fdst.fileno())


def _write_text(dst: Path, content: str) -> None:
    with open(dst, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())


def _overlay_files(directory: Path) -> List[Path]:
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.is_file() and (".dtb" in p.name or p.name == "README"))


def plan_slot_files(
    root: Path,
    kernels: Dict[str, KernelSet],
    extra_overlay_dirs: Tuple[Path, ...] = (),
) -> Dict[str, Path]:
    """Map each file of a slot (relative path inside the slot) to its source file."""
    files: Dict[str, Path] = {}
    for ks in kernels.values():
        files[f"kernel{ks.suffix}.img"] = ks.image
        files[f"initramfs{ks.suffix}"] = ks.initrd
        for dtb in sorted(ks.dtb_dir.glob("bcm27*.dtb")):
            files.setdefault(dtb.name, dtb)
        for ov in _overlay_files(ks.overlay_dir):
            files.setdefault(f"overlays/{ov.name}", ov)
    # Our own overlays (wittypi4.dtbo) and, during a conversion, overlays the flat layout
    # carried that the kernel package doesn't have. Kernel package overlays win.
    for directory in (root / BOOT_SLOT_SOURCE / "overlays", *extra_overlay_dirs):
        for ov in _overlay_files(directory):
            files.setdefault(f"overlays/{ov.name}", ov)
    return files


def build_slot(
    root: Path,
    boot_dir: Path,
    label: str,
    cmdline: str,
    base_config: Optional[str] = None,
    extra_overlay_dirs: Tuple[Path, ...] = (),
    allow_configured: bool = False,
) -> Path:
    """Build ``slot-<label>/`` on the boot partition from a mounted root partition.

    The slot is assembled in a hidden staging directory and renamed into place, so an
    interrupted build never leaves a half-written slot under the real name.

    Args:
        root: Mount point of the root partition the slot belongs to ("/" for the running one)
        boot_dir: The boot partition (/boot/firmware)
        label: Partition label of ``root`` (rootfs or clonefs)
        cmdline: Kernel command line for the slot, with root= pointing at ``root``
        base_config: config.txt to derive the slot config from. Default: the root partition's
            ``usr/lib/tsos/boot-slot/config.txt``.
        extra_overlay_dirs: More overlay directories to carry over (conversion: the flat
            ``overlays/``)
        allow_configured: Allow replacing the slot that config.txt boots (image build, kernel
            hook). tsupdate never rewrites the slot the running system falls back to.

    Returns:
        The slot directory.

    Raises:
        UpdateError: Missing sources, not enough space, or the slot is the one config.txt boots.
    """
    name = slot_name(label)
    slot_dir = boot_dir / name
    if not allow_configured and configured_slot(boot_dir) == label:
        raise UpdateError(f"Refusing to rewrite {slot_dir}: config.txt boots from it")

    kernels = find_kernel_sets(root)
    if base_config is None:
        source = root / BOOT_SLOT_SOURCE / "config.txt"
        try:
            base_config = source.read_text(encoding="utf-8")
        except FileNotFoundError as e:
            raise UpdateError(f"{source} is missing; this root partition has no boot slot support") from e
    config = make_slot_config(base_config, kernels)

    cmdline = cmdline.strip()
    if not re.search(r"(?<!\S)root=\S+", cmdline):
        raise UpdateError("Slot cmdline has no root= parameter")

    files = plan_slot_files(root, kernels, extra_overlay_dirs)
    needed = sum(src.stat().st_size for src in files.values()) + len(config) + len(cmdline) + 1024 * 1024
    staging = boot_dir / f".{name}.tmp"
    if staging.exists():
        shutil.rmtree(staging)
    free = shutil.disk_usage(boot_dir).free
    if free < needed:
        raise UpdateError(
            f"Not enough space on {boot_dir} for {name}: need {needed // 2**20} MiB, {free // 2**20} MiB free"
        )

    logger.info(
        "Building %s from %s (%s, %d files, %d MiB)",
        slot_dir,
        root,
        ", ".join(f"{k.flavour} {k.version}" for k in kernels.values()),
        len(files),
        needed // 2**20,
    )
    try:
        (staging / "overlays").mkdir(parents=True)
        for rel, src in files.items():
            _copy_file(src, staging / rel)
        _write_text(staging / "config.txt", config)
        _write_text(staging / "cmdline.txt", cmdline + "\n")
        _fsync_dir(staging / "overlays")
        _fsync_dir(staging)
        if slot_dir.exists():
            shutil.rmtree(slot_dir)
        os.rename(staging, slot_dir)
        _fsync_dir(boot_dir)
    except OSError as e:
        shutil.rmtree(staging, ignore_errors=True)
        raise UpdateError(f"Could not build {slot_dir}: {e}") from e
    return slot_dir


# Kernel parameters that belong to the station, not to the release (tsconfig's
# CONFIGURABLE_PARAMETERS). Everything else in a slot's cmdline comes from the release.
OPERATOR_PARAMETERS = ("systemd.hostname", "timezone", "cfg80211.ieee80211_regdom")

# Never carried into a slot: one-shot first-boot parameters
DROPPED_PARAMETERS = ("repartition",)


def _param_key(token: str) -> str:
    return token.split("=", 1)[0]


def release_cmdline(release_default: str, station_cmdline: str, root_device: str) -> str:
    """The cmdline of a new slot: the release's default with the station's operator parameters.

    Starts from ``release_default`` (``usr/lib/tsos/boot-slot/cmdline.txt`` of the partition the
    slot belongs to), takes ``systemd.hostname``, ``timezone`` and
    ``cfg80211.ieee80211_regdom`` from ``station_cmdline`` where the station has them, drops
    one-shot parameters and points ``root=`` at ``root_device``. So a station keeps its name and
    time zone across releases but gets each release's own kernel parameters (tsupdate#11).
    """
    station = {_param_key(t): t for t in station_cmdline.split() if _param_key(t) in OPERATOR_PARAMETERS}
    tokens = []
    for token in release_default.split():
        key = _param_key(token)
        if key in DROPPED_PARAMETERS:
            continue
        tokens.append(station.pop(key, token))
    tokens.extend(station.values())  # operator parameters the release default doesn't have
    return set_cmdline_root(" ".join(tokens), root_device)


def read_release_cmdline(root: Path) -> Optional[str]:
    """The release's default cmdline in a root partition, or None for releases without one."""
    try:
        return (root / BOOT_SLOT_SOURCE / "cmdline.txt").read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def set_cmdline_root(cmdline: str, root_device: str) -> str:
    """Replace the root= parameter of a kernel command line."""
    return re.sub(r"(?<!\S)root=\S+", lambda _: f"root={root_device}", cmdline.strip())


def update_firmware(root: Path, boot_dir: Path) -> List[str]:
    """Copy firmware blobs from a root partition to the top level of the boot partition.

    Only files that differ are replaced, each through temp file + fsync + rename. The blobs
    are loaded before config.txt, so they are shared by both slots; 2026 and 2027 blobs boot
    both kernel generations (measured on Pi 3 and Pi 4). The Pi 5 keeps its firmware in EEPROM.

    Returns:
        Names of the replaced files.
    """
    source = root / FIRMWARE_SOURCE
    if not source.is_dir():
        logger.info("No firmware in %s, leaving the boot partition's firmware as it is", source)
        return []
    replaced = []
    for src in sorted(source.iterdir()):
        if not src.is_file():
            continue
        dst = boot_dir / src.name
        if dst.is_file() and dst.stat().st_size == src.stat().st_size and dst.read_bytes() == src.read_bytes():
            continue
        tmp = boot_dir / f".{src.name}.tmp"
        _copy_file(src, tmp)
        os.replace(tmp, dst)
        replaced.append(src.name)
    if replaced:
        _fsync_dir(boot_dir)
        logger.info("Updated firmware on %s: %s", boot_dir, ", ".join(replaced))
    return replaced


def mark_tryboot(slot_dir: Path) -> None:
    _write_text(slot_dir / TRYBOOT_MARKER, "")


def was_trybooted(slot_dir: Path) -> bool:
    return (slot_dir / TRYBOOT_MARKER).exists()


def remove_flat_kernel_set(boot_dir: Path) -> List[str]:
    """Remove the flat layout's kernel set from the top level once a slot boots for good.

    Only call this when config.txt is a dispatcher. Keeps firmware and operator files.
    """
    if not is_slotted(boot_dir):
        raise UpdateError("Refusing to remove the top-level kernel set: config.txt is not a slot dispatcher")
    removed = []
    for pattern in ("kernel*.img", "initramfs*", "bcm27*.dtb"):
        for f in sorted(boot_dir.glob(pattern)):
            if f.is_file():
                f.unlink()
                removed.append(f.name)
    overlays = boot_dir / "overlays"
    if overlays.is_dir():
        shutil.rmtree(overlays)
        removed.append("overlays/")
    if removed:
        _fsync_dir(boot_dir)
        logger.info("Removed the flat kernel set from %s (%d entries)", boot_dir, len(removed))
    return removed


def strip_slot_block(config_text: str) -> str:
    """A slot config without the block tsupdate puts at its top (initramfs lines, cmdline=)."""
    kept = []
    inside = False
    for line in config_text.splitlines():
        if line.strip() == SLOT_BLOCK_BEGIN:
            inside = True
        elif line.strip() == SLOT_BLOCK_END:
            inside = False
        elif not inside:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept) + "\n" if kept else ""


def export_slot_source(root: Path, boot_dir: Path) -> Path:
    """Copy the boot partition's config, cmdline and own overlays into the rootfs (``usr/lib/tsos/boot-slot``).

    Runs as the last step of every image build (Pifile), after all config.txt edits, so the
    rootfs carries the release's slot config: updates only carry the rootfs, and the next
    slot is built from it. Takes the configured slot's files on a slotted boot partition,
    the top-level ones on a flat one. Own overlays are those the kernel packages don't ship.

    Returns:
        The export directory.
    """
    label = configured_slot(boot_dir)
    source = boot_dir / slot_name(label) if label else boot_dir
    try:
        config = strip_slot_block((source / "config.txt").read_text(encoding="utf-8"))
    except OSError as e:
        raise UpdateError(f"Could not read {source / 'config.txt'}: {e}") from e

    # Every installed kernel package counts (also armhf's v7 flavours, which have no slots)
    kernel_overlays = set()
    for overlay_dir in (root / "usr" / "lib").glob("linux-image-*/overlays"):
        kernel_overlays.update(p.name for p in _overlay_files(overlay_dir))
    own = [p for p in _overlay_files(source / "overlays") if p.name not in kernel_overlays]

    dest = root / BOOT_SLOT_SOURCE
    if (dest / "overlays").exists():
        shutil.rmtree(dest / "overlays")
    (dest / "overlays").mkdir(parents=True)
    _write_text(dest / "config.txt", config)
    try:
        cmdline = (source / "cmdline.txt").read_text(encoding="utf-8").split()
    except FileNotFoundError:
        cmdline = None
    if cmdline is not None:
        default = " ".join(t for t in cmdline if _param_key(t) not in DROPPED_PARAMETERS)
        _write_text(dest / "cmdline.txt", default + "\n")
    else:
        (dest / "cmdline.txt").unlink(missing_ok=True)
    for ov in own:
        _copy_file(ov, dest / "overlays" / ov.name)
    logger.info(
        "Exported %s and %d own overlays (%s) to %s",
        source / "config.txt",
        len(own),
        ", ".join(p.name for p in own) or "-",
        dest,
    )
    return dest
