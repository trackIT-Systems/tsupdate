"""Tryboot tool for switching boot partitions."""

import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple

from tsupdate import slot
from tsupdate.errors import UpdateError
from tsupdate.status import is_tryboot_active, get_booted_partition, get_inactive_partition

logger = logging.getLogger(__name__)


# Boot files directory
BOOT_DIR = Path("/boot/firmware")
CMDLINE_FILE = BOOT_DIR / "cmdline.txt"
TRYLINE_FILE = BOOT_DIR / "tryline.txt"
CONFIG_FILE = BOOT_DIR / "config.txt"
TRYBOOT_CONFIG_FILE = BOOT_DIR / "tryboot.txt"

# Where the inactive root partition is mounted to build its boot slot
SLOT_SOURCE_MOUNT = Path("/media/tsupdate-slot-source")


def write_file_atomic(path: Path, content: str, preserve_times: bool = False) -> None:
    """
    Replace the contents of a file atomically.

    The new content is written to a temporary file in the same directory,
    flushed to disk and then renamed over the target, so a power cut leaves
    either the complete old or the complete new file - never a truncated one.
    This matters for cmdline.txt: a truncated file leaves the device unbootable.

    Args:
        path: File to write
        content: New file content
        preserve_times: Keep the atime/mtime of the existing file (if there is one)

    Raises:
        OSError: If the file could not be written (the original is left untouched)
    """
    old_times = None
    if preserve_times:
        try:
            st = path.stat()
            old_times = (st.st_atime, st.st_mtime)
        except FileNotFoundError:
            pass

    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if old_times is not None:
            os.utime(tmp_path, old_times)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    # Persist the rename itself
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def is_regular_boot() -> bool:
    """
    Check if system is booted regularly (not via tryboot).
    
    Returns:
        True if regular boot, False if trybooted
    """
    return not is_tryboot_active()


def get_current_root_partition() -> Optional[int]:
    """
    Get current root partition number from booted system.
    
    Returns:
        Partition number (2 for rootfs, 3 for clonefs) or None
    """
    booted = get_booted_partition()
    if not booted:
        return None
    
    _, partition_num, _ = booted
    return partition_num


def get_target_partition() -> Optional[int]:
    """
    Determine target partition for tryboot.
    
    Returns:
        Target partition number (2 for rootfs, 3 for clonefs) or None
    """
    current = get_current_root_partition()
    if current is None:
        return None
    
    # If current is rootfs (p2), target is clonefs (p3)
    if current == 2:
        return 3
    
    # If current is clonefs (p3), target is rootfs (p2)
    if current == 3:
        return 2
    
    return None


def read_cmdline_file() -> Optional[str]:
    """
    Read cmdline.txt file.
    
    Returns:
        Contents of cmdline.txt as string, or None if file doesn't exist
    """
    if not CMDLINE_FILE.exists():
        return None
    
    try:
        with open(CMDLINE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, IOError):
        return None


def modify_cmdline_root(cmdline: str, target_device: str) -> str:
    """
    Modify cmdline string to use target root device.

    Args:
        cmdline: Original cmdline string
        target_device: Target root device (e.g., '/dev/mmcblk0p3')

    Returns:
        Modified cmdline string with the root parameter replaced. Unchanged if
        there is no root= parameter.
    """
    return re.sub(r"(?<!\S)root=\S+", lambda _: f"root={target_device}", cmdline)


def copy_and_modify_cmdline(target_device: str, target_partition: int, target_label: str) -> None:
    """
    Copy cmdline.txt to tryline.txt and modify partition.
    
    Args:
        target_device: Target root device (e.g., '/dev/mmcblk0p3')
        target_partition: Target partition number (2 or 3)
        target_label: Target partition label (e.g., "clonefs" or "rootfs")
        
    Raises:
        UpdateError: cmdline.txt cannot be read, has no root= or tryline.txt cannot be written.
    """
    cmdline_content = read_cmdline_file()
    if cmdline_content is None:
        raise UpdateError(f"Could not read {CMDLINE_FILE}")
    
    # Modify the cmdline to use target partition
    modified_cmdline = modify_cmdline_root(cmdline_content, target_device)
    logger.debug("Modified cmdline for partition %s: %s", target_partition, modified_cmdline)
    if f"root={target_device}" not in modified_cmdline.split():
        raise UpdateError(f"No root= parameter in {CMDLINE_FILE}; cannot point tryboot at {target_device}")
    
    # Write to tryline.txt
    try:
        write_file_atomic(TRYLINE_FILE, modified_cmdline + "\n")
    except (OSError, IOError) as e:
        raise UpdateError(f"Could not write {TRYLINE_FILE}: {e}") from e
    logger.info("Writing tryline.txt to boot partition %s (p%s)", target_label, target_partition)


def copy_config_to_tryboot() -> None:
    """
    Copy config.txt to tryboot.txt.
    
    Raises:
        UpdateError: config.txt does not exist or cannot be copied.
    """
    if not CONFIG_FILE.exists():
        raise UpdateError(f"{CONFIG_FILE} does not exist")
    
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            config_content = f.read()
        
        write_file_atomic(TRYBOOT_CONFIG_FILE, config_content)
    except (OSError, IOError) as e:
        raise UpdateError(f"Could not copy {CONFIG_FILE} to {TRYBOOT_CONFIG_FILE}: {e}") from e
    logger.debug("Copied %s to %s", CONFIG_FILE, TRYBOOT_CONFIG_FILE)


def add_cmdline_entry() -> None:
    """
    Add cmdline=tryline.txt entry to tryboot.txt.
    
    Raises:
        UpdateError: tryboot.txt does not exist or cannot be written.
    """
    if not TRYBOOT_CONFIG_FILE.exists():
        raise UpdateError(f"{TRYBOOT_CONFIG_FILE} does not exist")
    
    try:
        # Read existing content
        with open(TRYBOOT_CONFIG_FILE, "r", encoding="utf-8") as f:
            content = f.read()
        
        # The entry goes into an [all] section: config.txt can end inside a model filter such as
        # [pi5] (tsOS-audio's downclock), and the firmware ignores lines in a section that doesn't
        # match. On a Pi 3 or 4 the tryboot then read cmdline.txt and booted the old partition.
        entry = "[all]\ncmdline=tryline.txt\n"
        if content.endswith(entry):
            logger.debug("Cmdline entry already present in %s", TRYBOOT_CONFIG_FILE)
            return
        lines = [line for line in content.splitlines() if line.strip() != "cmdline=tryline.txt"]
        content = "\n".join(lines) + "\n" if lines else ""
        content += entry
        write_file_atomic(TRYBOOT_CONFIG_FILE, content)
        logger.debug("Added cmdline entry to %s", TRYBOOT_CONFIG_FILE)
    except (OSError, IOError) as e:
        raise UpdateError(f"Could not add cmdline entry to {TRYBOOT_CONFIG_FILE}: {e}") from e


def read_tryline_file() -> Optional[str]:
    """
    Read tryline.txt file.
    
    Returns:
        Contents of tryline.txt as string, or None if file doesn't exist
    """
    if not TRYLINE_FILE.exists():
        return None
    
    try:
        with open(TRYLINE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, IOError):
        return None


def is_tryboot_persisted() -> bool:
    """
    Check if tryboot configuration is persisted by comparing tryline.txt and cmdline.txt.
    
    Returns:
        True if tryboot is persisted (files match), False otherwise
    """
    tryboot_label = read_tryboot_slot()
    if tryboot_label is not None:
        try:
            return TRYBOOT_CONFIG_FILE.read_text(encoding="utf-8") == CONFIG_FILE.read_text(encoding="utf-8")
        except OSError:
            return False

    if not TRYLINE_FILE.exists() or not CMDLINE_FILE.exists():
        return False
    
    try:
        with open(TRYLINE_FILE, "r", encoding="utf-8") as f:
            tryline_content = f.read().strip()
        
        with open(CMDLINE_FILE, "r", encoding="utf-8") as f:
            cmdline_content = f.read().strip()
        
        return tryline_content == cmdline_content
    except (OSError, IOError):
        return False


def persist_boot_configuration() -> None:
    """
    Persist the current boot configuration.

    With boot slots, tryboot.txt is a dispatcher for the tried slot: it atomically replaces
    config.txt, which switches kernel set and root partition at once. Without slots,
    tryline.txt is copied to cmdline.txt.
    
    Raises:
        UpdateError: tryline.txt does not exist or cmdline.txt cannot be written.
    """
    tryboot_label = read_tryboot_slot()
    if tryboot_label is not None:
        try:
            write_file_atomic(CONFIG_FILE, TRYBOOT_CONFIG_FILE.read_text(encoding="utf-8"))
        except OSError as e:
            raise UpdateError(f"Could not write {CONFIG_FILE}: {e}") from e
        logger.info("Persisted boot slot %s: %s now boots it", slot.slot_name(tryboot_label), CONFIG_FILE)
        return

    tryline_content = read_tryline_file()
    if tryline_content is None:
        raise UpdateError(f"{TRYLINE_FILE} does not exist")
    
    try:
        write_file_atomic(CMDLINE_FILE, tryline_content + "\n", preserve_times=True)
    except (OSError, IOError) as e:
        raise UpdateError(f"Could not write {CMDLINE_FILE}: {e}") from e
    logger.debug("Copied %s to %s", TRYLINE_FILE, CMDLINE_FILE)


def execute_persist(reboot: bool = False) -> int:
    """
    Execute the persist process to save current boot configuration.
    
    Args:
        reboot: If True, automatically reboot the system after persisting
        
    Returns:
        0 (success)

    Raises:
        UpdateError: The system is not booted via tryboot, or persisting or rebooting failed.
    """
    # Check if tryboot is active
    if is_regular_boot():
        raise UpdateError("System is not booted via tryboot; persist can only be used when booted via tryboot")
    
    # Get current partition info
    booted = get_booted_partition()
    if not booted:
        raise UpdateError("Could not determine current boot partition")
    
    _, partition_num, label = booted
    
    logger.info("Current partition: %s (p%s)", label, partition_num)
    
    # Persist configuration
    persist_boot_configuration()
    
    logger.info("Boot configuration persisted")
    
    if reboot:
        logger.info("Rebooting system")
        try:
            subprocess.run(["reboot"], check=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            raise UpdateError(f"Could not reboot system, please reboot manually: {e}") from e
    else:
        logger.info("Reboot to complete the persistence process")
    
    return 0


def rollback_tryboot(reboot: bool = True) -> int:
    """
    Rollback from tryboot to the previous partition.
    
    This command restores the boot configuration to the previous partition
    and removes tryboot configuration files. Used when booted via tryboot
    but something went wrong and you want to go back.
    
    Args:
        reboot: If True, automatically reboot the system after rollback (default: True)
        
    Returns:
        0 (success)

    Raises:
        UpdateError: The system is not booted via tryboot, or the rollback or reboot failed.
    """
    # Check if tryboot is active
    if is_regular_boot():
        raise UpdateError("System is not booted via tryboot; rollback can only be used when booted via tryboot")
    
    # Get current partition (the one we're trying to rollback from)
    booted = get_booted_partition()
    if not booted:
        raise UpdateError("Could not determine current boot partition")
    
    _, current_partition_num, current_label = booted
    
    # Get the previous partition (the one we want to go back to)
    previous = get_inactive_partition()
    if not previous:
        raise UpdateError("Could not determine previous partition")
    
    previous_device, previous_partition_num, previous_label = previous
    
    logger.info("Current partition (tryboot): %s (p%s)", current_label, current_partition_num)
    logger.info("Rolling back to: %s (p%s)", previous_label, previous_partition_num)

    if read_tryboot_slot() is not None:
        # config.txt still boots the previous slot; dropping tryboot.txt is all it takes
        if is_tryboot_persisted():
            write_file_atomic(CONFIG_FILE, slot.dispatcher_config(previous_label))
            logger.info("Restored %s to boot %s", CONFIG_FILE, slot.slot_name(previous_label))
        TRYBOOT_CONFIG_FILE.unlink(missing_ok=True)
        logger.info("Removed %s, rollback complete", TRYBOOT_CONFIG_FILE)
        return _reboot_after_rollback(reboot)
    
    # Read current cmdline.txt to get base content
    cmdline_content = read_cmdline_file()
    if cmdline_content is None:
        raise UpdateError(f"Could not read {CMDLINE_FILE}")
    
    # Modify cmdline to point to previous partition
    modified_cmdline = modify_cmdline_root(cmdline_content, previous_device)
    if f"root={previous_device}" not in modified_cmdline.split():
        raise UpdateError(f"No root= parameter in {CMDLINE_FILE}; cannot point it at {previous_device}")
    
    # Write restored cmdline.txt
    try:
        write_file_atomic(CMDLINE_FILE, modified_cmdline + "\n", preserve_times=True)
    except (OSError, IOError) as e:
        raise UpdateError(f"Could not write {CMDLINE_FILE}: {e}") from e
    logger.info("Restored %s to point to %s (p%s)", CMDLINE_FILE, previous_label, previous_partition_num)
    
    # Remove tryboot configuration files
    removed_files = []
    
    if TRYBOOT_CONFIG_FILE.exists():
        try:
            TRYBOOT_CONFIG_FILE.unlink()
            removed_files.append(TRYBOOT_CONFIG_FILE.name)
            logger.debug("Removed %s", TRYBOOT_CONFIG_FILE)
        except OSError as e:
            logger.warning("Could not remove %s: %s", TRYBOOT_CONFIG_FILE, e)
    
    if TRYLINE_FILE.exists():
        try:
            TRYLINE_FILE.unlink()
            removed_files.append(TRYLINE_FILE.name)
            logger.debug("Removed %s", TRYLINE_FILE)
        except OSError as e:
            logger.warning("Could not remove %s: %s", TRYLINE_FILE, e)
    
    if removed_files:
        logger.info("Removed tryboot configuration files: %s", ', '.join(removed_files))
    
    logger.info("Rollback complete")
    return _reboot_after_rollback(reboot)


def _reboot_after_rollback(reboot: bool) -> int:
    if reboot:
        logger.info("Rebooting system to complete rollback")
        try:
            subprocess.run(["reboot"], check=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            raise UpdateError(f"Could not reboot system, please reboot manually: {e}") from e
    else:
        logger.info("Reboot to complete the rollback process")
    
    return 0


def execute_tryboot(reboot: bool = True) -> int:
    """
    Execute the tryboot process.
    
    Args:
        reboot: If True, automatically reboot the system after configuration (default: True)
        
    Returns:
        0 (success)

    Raises:
        UpdateError: The system is booted via an unpersisted tryboot, the partitions cannot be
            determined, the boot files cannot be written, or rebooting failed.
    """
    # Check if already trybooted
    if not is_regular_boot():
        # Allow another tryboot if config has been persisted
        if is_tryboot_persisted():
            logger.info("System is booted via tryboot, but config is persisted; allowing another tryboot")
        else:
            raise UpdateError(
                "System is already booted via tryboot; the config needs to be persisted before doing another tryboot"
            )
    
    # Get current and target partitions
    current_partition = get_current_root_partition()
    if current_partition is None:
        raise UpdateError("Could not determine current boot partition")
    
    target_partition = get_target_partition()
    target = get_inactive_partition()
    if target_partition is None or target is None:
        raise UpdateError("Could not determine target partition")
    target_device = target[0]
    
    # Get partition labels for user feedback
    booted = get_booted_partition()
    current_label = booted[2] if booted else f"p{current_partition}"
    target_label = "clonefs" if target_partition == 3 else "rootfs"
    
    logger.info("Current partition: %s (p%s)", current_label, current_partition)
    logger.info("Target partition: %s (p%s)", target_label, target_partition)

    if slot.is_slotted(BOOT_DIR):
        prepare_slot_tryboot(target_device, target_label)
        return _reboot_tryboot(reboot)
    
    copy_and_modify_cmdline(target_device, target_partition, target_label)
    copy_config_to_tryboot()
    add_cmdline_entry()
    
    logger.info("Tryboot configuration complete, tryboot.txt written with cmdline reference")
    return _reboot_tryboot(reboot)


def _reboot_tryboot(reboot: bool) -> int:
    if reboot:
        logger.info("Rebooting system to activate tryboot")
        try:
            subprocess.run(["reboot", "0 tryboot"], check=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as e:
            raise UpdateError(f'Could not reboot system, please reboot manually using reboot "0 tryboot": {e}') from e
    else:
        logger.info("To activate tryboot, reboot using: sudo reboot \"0 tryboot\"")
    
    return 0




# ============================================================================
# Boot slots (tsOS-base#38)
# ============================================================================

def read_tryboot_slot() -> Optional[str]:
    """Label of the slot tryboot.txt points at, or None (no tryboot.txt, or a flat one)."""
    try:
        return slot.slot_label_in(TRYBOOT_CONFIG_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def active_slot_cmdline() -> str:
    """Kernel command line of the slot config.txt boots (operator settings live there)."""
    label = slot.configured_slot(BOOT_DIR)
    path = BOOT_DIR / slot.slot_name(label) / "cmdline.txt" if label else CMDLINE_FILE
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as e:
        raise UpdateError(f"Could not read {path}: {e}") from e


def write_slot_tryboot(label: str) -> None:
    """Point tryboot.txt at a built slot and mark the slot as tried."""
    slot_dir = BOOT_DIR / slot.slot_name(label)
    if not (slot_dir / "config.txt").is_file():
        raise UpdateError(f"{slot_dir} is not a complete boot slot")
    slot.mark_tryboot(slot_dir)
    write_file_atomic(TRYBOOT_CONFIG_FILE, slot.dispatcher_config(label))
    logger.info("Wrote %s for %s", TRYBOOT_CONFIG_FILE, slot.slot_name(label))


def prepare_slot_tryboot(target_device: str, target_label: str) -> None:
    """Build the inactive partition's slot from that partition and point tryboot.txt at it.

    Also drops the flat kernel set left over from the conversion (nothing boots it once
    config.txt is a dispatcher) and updates firmware blobs that differ.
    """
    from tsupdate.syncroot import mount_context

    slot.remove_flat_kernel_set(BOOT_DIR)
    station_cmdline = active_slot_cmdline()
    with mount_context(target_device, SLOT_SOURCE_MOUNT) as root:
        default = slot.read_release_cmdline(root)
        if default is not None:
            cmdline = slot.release_cmdline(default, station_cmdline, target_device)
        else:
            logger.warning("%s has no default cmdline; carrying over the active one", target_device)
            cmdline = slot.set_cmdline_root(station_cmdline, target_device)
        base_config = None
        extra_overlays: tuple = ()
        if not (root / slot.BOOT_SLOT_SOURCE / "config.txt").is_file():
            active_dir = BOOT_DIR / slot.slot_name(slot.configured_slot(BOOT_DIR))
            logger.warning(
                "%s has no %s; deriving the slot config and own overlays from %s",
                target_device,
                slot.BOOT_SLOT_SOURCE / "config.txt",
                active_dir,
            )
            base_config = (active_dir / "config.txt").read_text(encoding="utf-8")
            extra_overlays = (active_dir / "overlays",)
        slot.build_slot(
            root, BOOT_DIR, target_label, cmdline, base_config=base_config, extra_overlay_dirs=extra_overlays
        )
        slot.update_firmware(root, BOOT_DIR)
    write_slot_tryboot(target_label)


def execute_convert(reboot: bool = True, force: bool = False) -> int:
    """Convert a flat boot partition into boot slots (tsupdate#10).

    Builds the slot of the running root partition from that partition, with the release's slot
    config (usr/lib/tsos/boot-slot) and the station's cmdline.txt, and tryboots into it. The daemon persists the slot like any
    other tryboot, which turns config.txt into the dispatcher. The flat kernel set stays until
    the next slot update, so a power cut at any step leaves a bootable station.

    Args:
        reboot: Reboot into the slot with tryboot
        force: Convert even if this root partition has no boot slot support
            (usr/lib/tsos/boot-slot) or an earlier conversion tryboot failed

    Returns:
        0 if converted or already slotted.

    Raises:
        UpdateError: The conversion is not possible (see message).
    """
    if slot.is_slotted(BOOT_DIR):
        logger.info("%s already boots from %s", CONFIG_FILE, slot.slot_name(slot.configured_slot(BOOT_DIR)))
        return 0
    if not is_regular_boot() and not is_tryboot_persisted():
        raise UpdateError("System is booted via an unpersisted tryboot; persist it before converting to boot slots")

    booted = get_booted_partition()
    if not booted:
        raise UpdateError("Could not determine current boot partition")
    device, _, label = booted
    if label not in ("rootfs", "clonefs"):
        raise UpdateError(f"Unexpected root partition label {label!r} on {device}")

    slot_dir = BOOT_DIR / slot.slot_name(label)
    if not force:
        if not (Path("/") / slot.BOOT_SLOT_SOURCE).is_dir():
            raise UpdateError(f"/{slot.BOOT_SLOT_SOURCE} is missing; this release has no boot slot support")
        if slot.was_trybooted(slot_dir):
            raise UpdateError(
                f"A tryboot into {slot_dir} already failed; not retrying automatically (use --force)"
            )

    cmdline = read_cmdline_file()
    if cmdline is None:
        raise UpdateError(f"Could not read {CMDLINE_FILE}")

    # The slot config is the release's (usr/lib/tsos/boot-slot), not the station's top-level
    # config.txt: deltas never updated the boot partition, so its config.txt can lag behind
    # the release, and hand edits are not kept (decided 2026-12-14). Only a forced conversion
    # of a release without boot slot support falls back to the station's files.
    base_config = None
    extra_overlays: tuple = ()
    if not (Path("/") / slot.BOOT_SLOT_SOURCE / "config.txt").is_file():
        logger.warning("No /%s; using the station's %s and overlays", slot.BOOT_SLOT_SOURCE, CONFIG_FILE)
        try:
            base_config = CONFIG_FILE.read_text(encoding="utf-8")
        except OSError as e:
            raise UpdateError(f"Could not read {CONFIG_FILE}: {e}") from e
        extra_overlays = (BOOT_DIR / "overlays",)

    slot.build_slot(
        Path("/"),
        BOOT_DIR,
        label,
        (
            slot.release_cmdline(default, cmdline, device)
            if (default := slot.read_release_cmdline(Path("/"))) is not None
            else slot.set_cmdline_root(cmdline, device)
        ),
        base_config=base_config,
        extra_overlay_dirs=extra_overlays,
    )
    write_slot_tryboot(label)
    logger.info("Boot partition prepared for %s; tryboot into it to finish the conversion", slot.slot_name(label))
    return _reboot_tryboot(reboot)
