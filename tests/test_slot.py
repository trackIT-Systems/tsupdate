"""Boot slots: building slots, dispatcher configs, slot-aware tryboot/persist/rollback, conversion."""

from pathlib import Path

import pytest

from tsupdate import slot, tryboot
from tsupdate.errors import UpdateError

V = "6.12.47+rpt-rpi"

FLAT_CONFIG = """dtparam=i2c_arm=on
auto_initramfs=1
arm_64bit=1
[pi4]
dtoverlay=wittypi4
[all]
enable_uart=1
"""


def make_root(root: Path, flavours=("v8", "2712"), boot_slot_config: str | None = FLAT_CONFIG) -> Path:
    """A fake root partition with kernels, initramfs, DTBs, overlays and firmware."""
    (root / "boot").mkdir(parents=True)
    for fl in flavours:
        (root / "boot" / f"vmlinuz-{V}-{fl}").write_bytes(b"kernel-" + fl.encode())
        (root / "boot" / f"initrd.img-{V}-{fl}").write_bytes(b"initrd-" + fl.encode())
        lib = root / "usr/lib" / f"linux-image-{V}-{fl}"
        (lib / "broadcom").mkdir(parents=True)
        (lib / "overlays").mkdir()
        (lib / "broadcom" / "bcm2711-rpi-4-b.dtb").write_bytes(b"dtb4")
        (lib / "broadcom" / "bcm2837-rpi-3-b.dtb").write_bytes(b"skip")  # not bcm27*
        (lib / "overlays" / "uart0-pi5.dtbo").write_bytes(b"ov")
        (lib / "overlays" / "README").write_text("readme")
    fw = root / "usr/lib/raspi-firmware"
    fw.mkdir(parents=True)
    (fw / "start4.elf").write_bytes(b"fw-new")
    if boot_slot_config is not None:
        bs = root / slot.BOOT_SLOT_SOURCE
        (bs / "overlays").mkdir(parents=True)
        (bs / "config.txt").write_text(boot_slot_config)
        (bs / "overlays" / "wittypi4.dtbo").write_bytes(b"witty")
    return root


CMDLINE = "console=tty1 root=/dev/mmcblk0p2 rootfstype=ext4 rootwait systemd.hostname=station-7"


def test_find_kernel_sets_picks_newest_per_flavour(tmp_path):
    root = make_root(tmp_path / "root")
    (root / "boot" / "vmlinuz-6.1.0-rpi-v8").write_bytes(b"old")
    kernels = slot.find_kernel_sets(root)
    assert set(kernels) == {"v8", "2712"}
    assert kernels["v8"].version == f"{V}-v8"


def test_find_kernel_sets_without_kernel(tmp_path):
    (tmp_path / "boot").mkdir()
    with pytest.raises(UpdateError):
        slot.find_kernel_sets(tmp_path)


def test_slot_config_replaces_auto_initramfs_and_keeps_operator_lines(tmp_path):
    kernels = slot.find_kernel_sets(make_root(tmp_path / "root"))
    config = slot.make_slot_config(FLAT_CONFIG + "os_prefix=foo/\ninclude x.txt\ncmdline=tryline.txt\n", kernels)
    assert "auto_initramfs" not in config
    assert "os_prefix" not in config and "include" not in config
    assert "dtoverlay=wittypi4" in config and "enable_uart=1" in config
    block = config.split(slot.SLOT_BLOCK_BEGIN)[1].split(slot.SLOT_BLOCK_END)[0]
    assert block.strip().splitlines() == [
        "[all]",
        "initramfs initramfs8 followkernel",
        "[pi5]",
        "initramfs initramfs_2712 followkernel",
        "[all]",
        "cmdline=cmdline.txt",
    ]
    # idempotent: deriving again from a slot config gives the same result
    assert slot.make_slot_config(config, kernels) == config


def test_dispatcher_roundtrip():
    text = slot.dispatcher_config("clonefs")
    assert "os_prefix=slot-clonefs/" in text and "include slot-clonefs/config.txt" in text
    assert slot.slot_label_in(text) == "clonefs"
    assert slot.slot_label_in(FLAT_CONFIG) is None


def test_build_slot(tmp_path):
    root = make_root(tmp_path / "root")
    boot = tmp_path / "boot"
    boot.mkdir()
    slot_dir = slot.build_slot(root, boot, "rootfs", CMDLINE)
    assert slot_dir == boot / "slot-rootfs"
    names = sorted(str(p.relative_to(slot_dir)) for p in slot_dir.rglob("*") if p.is_file())
    assert names == sorted([
        "bcm2711-rpi-4-b.dtb", "cmdline.txt", "config.txt", "initramfs8", "initramfs_2712",
        "kernel8.img", "kernel_2712.img", "overlays/README", "overlays/uart0-pi5.dtbo", "overlays/wittypi4.dtbo",
    ])
    assert (slot_dir / "kernel_2712.img").read_bytes() == b"kernel-2712"
    assert (slot_dir / "cmdline.txt").read_text() == CMDLINE + "\n"
    assert not (boot / ".slot-rootfs.tmp").exists()


def test_build_slot_refuses_configured_slot(tmp_path):
    root = make_root(tmp_path / "root")
    boot = tmp_path / "boot"
    boot.mkdir()
    (boot / "config.txt").write_text(slot.dispatcher_config("rootfs"))
    with pytest.raises(UpdateError, match="boots from it"):
        slot.build_slot(root, boot, "rootfs", CMDLINE)
    slot.build_slot(root, boot, "rootfs", CMDLINE, allow_configured=True)


def test_build_slot_needs_boot_slot_config(tmp_path):
    root = make_root(tmp_path / "root", boot_slot_config=None)
    boot = tmp_path / "boot"
    boot.mkdir()
    with pytest.raises(UpdateError, match="no boot slot support"):
        slot.build_slot(root, boot, "clonefs", CMDLINE)


def test_build_slot_checks_space(tmp_path, monkeypatch):
    root = make_root(tmp_path / "root")
    boot = tmp_path / "boot"
    boot.mkdir()
    monkeypatch.setattr(slot.shutil, "disk_usage", lambda p: type("U", (), {"free": 10})())
    with pytest.raises(UpdateError, match="Not enough space"):
        slot.build_slot(root, boot, "clonefs", CMDLINE)
    assert not (boot / "slot-clonefs").exists()


def test_update_firmware_only_changed(tmp_path):
    root = make_root(tmp_path / "root")
    boot = tmp_path / "boot"
    boot.mkdir()
    (boot / "start4.elf").write_bytes(b"fw-old")
    assert slot.update_firmware(root, boot) == ["start4.elf"]
    assert (boot / "start4.elf").read_bytes() == b"fw-new"
    assert slot.update_firmware(root, boot) == []


def test_remove_flat_kernel_set(tmp_path):
    boot = tmp_path / "boot"
    (boot / "overlays").mkdir(parents=True)
    for f in ("kernel8.img", "initramfs8", "bcm2711-rpi-4-b.dtb", "start4.elf", "tsupdate.yml"):
        (boot / f).write_text("x")
    (boot / "config.txt").write_text(FLAT_CONFIG)
    with pytest.raises(UpdateError):
        slot.remove_flat_kernel_set(boot)
    (boot / "config.txt").write_text(slot.dispatcher_config("rootfs"))
    slot.remove_flat_kernel_set(boot)
    assert sorted(p.name for p in boot.iterdir()) == ["config.txt", "start4.elf", "tsupdate.yml"]


# --- slot-aware tryboot / persist / rollback ---------------------------------


def _convert_env(boot_dir, tmp_path, monkeypatch, boot_slot_config=FLAT_CONFIG):
    root = make_root(tmp_path / "root", boot_slot_config=boot_slot_config)
    (boot_dir / "config.txt").write_text("# station's own\nauto_initramfs=1\ndtoverlay=handmade\n")
    (boot_dir / "overlays").mkdir()
    (boot_dir / "overlays" / "handmade.dtbo").write_bytes(b"c")
    real_build = slot.build_slot
    monkeypatch.setattr(tryboot.slot, "build_slot", lambda r, *a, **k: real_build(root, *a, **k))
    monkeypatch.setattr(tryboot, "Path", lambda p: root if p == "/" else Path(p))
    return root


def test_convert_uses_release_config_and_tryboots(boot_dir, booted_from, tmp_path, monkeypatch):
    booted_from(2)
    _convert_env(boot_dir, tmp_path, monkeypatch)
    station_config = (boot_dir / "config.txt").read_text()

    assert tryboot.execute_convert(reboot=False) == 0
    slot_dir = boot_dir / "slot-rootfs"
    config = (slot_dir / "config.txt").read_text()
    assert "dtoverlay=wittypi4" in config and "handmade" not in config
    assert (slot_dir / "overlays" / "wittypi4.dtbo").exists()
    assert not (slot_dir / "overlays" / "handmade.dtbo").exists()
    assert "root=/dev/mmcblk0p2" in (slot_dir / "cmdline.txt").read_text()
    assert slot.slot_label_in((boot_dir / "tryboot.txt").read_text()) == "rootfs"
    assert (boot_dir / "config.txt").read_text() == station_config  # untouched until persist
    assert slot.was_trybooted(slot_dir)

    # A failed tryboot is not retried without --force
    with pytest.raises(UpdateError, match="already failed"):
        tryboot.execute_convert(reboot=False)


def test_convert_needs_boot_slot_support(boot_dir, booted_from, tmp_path, monkeypatch):
    booted_from(2)
    _convert_env(boot_dir, tmp_path, monkeypatch, boot_slot_config=None)
    with pytest.raises(UpdateError, match="no boot slot support"):
        tryboot.execute_convert(reboot=False)
    # --force falls back to the station's own config and overlays
    assert tryboot.execute_convert(reboot=False, force=True) == 0
    assert "dtoverlay=handmade" in (boot_dir / "slot-rootfs" / "config.txt").read_text()
    assert (boot_dir / "slot-rootfs" / "overlays" / "handmade.dtbo").exists()


def test_export_without_64bit_kernel(tmp_path):
    root = make_root(tmp_path / "root", flavours=(), boot_slot_config=None)
    lib = root / "usr/lib/linux-image-6.12.47+rpt-rpi-v7/overlays"
    lib.mkdir(parents=True)
    (lib / "uart0.dtbo").write_bytes(b"k")
    boot = tmp_path / "boot"
    (boot / "overlays").mkdir(parents=True)
    (boot / "config.txt").write_text(FLAT_CONFIG)
    (boot / "overlays" / "uart0.dtbo").write_bytes(b"k")
    (boot / "overlays" / "wittypi4.dtbo").write_bytes(b"w")
    dest = slot.export_slot_source(root, boot)
    assert [p.name for p in (dest / "overlays").iterdir()] == ["wittypi4.dtbo"]


def test_export_from_flat_and_slotted(tmp_path):
    root = make_root(tmp_path / "root", boot_slot_config=None)
    boot = tmp_path / "boot"
    (boot / "overlays").mkdir(parents=True)
    (boot / "config.txt").write_text(FLAT_CONFIG + "dtoverlay=analog-frontend\n")
    (boot / "overlays" / "uart0-pi5.dtbo").write_bytes(b"ov")  # from the kernel package
    (boot / "overlays" / "analog-frontend.dtbo").write_bytes(b"af")  # our own
    dest = slot.export_slot_source(root, boot)
    assert sorted(p.name for p in (dest / "overlays").iterdir()) == ["analog-frontend.dtbo"]
    assert (dest / "config.txt").read_text() == FLAT_CONFIG + "dtoverlay=analog-frontend\n"

    # Slotted (2027 images): the configured slot's files, without the tsupdate block
    slot.build_slot(root, boot, "rootfs", CMDLINE)
    (boot / "config.txt").write_text(slot.dispatcher_config("rootfs"))
    with open(boot / "slot-rootfs" / "config.txt", "a") as f:
        f.write("dtparam=variant=1\n")  # appended by a variant after the slot block
    dest = slot.export_slot_source(root, boot)
    exported = (dest / "config.txt").read_text()
    assert slot.SLOT_BLOCK_BEGIN not in exported and "initramfs8" not in exported
    assert "analog-frontend" in exported and exported.endswith("dtparam=variant=1\n")
    # and a slot built from the export keeps the variant's line
    rebuilt = slot.make_slot_config(exported, slot.find_kernel_sets(root))
    assert rebuilt.startswith(slot.SLOT_BLOCK_BEGIN) and "dtparam=variant=1" in rebuilt


def test_persist_slot_tryboot(boot_dir, booted_from):
    booted_from(3, tryboot_active=True)
    (boot_dir / "slot-clonefs").mkdir()
    (boot_dir / "config.txt").write_text(slot.dispatcher_config("rootfs"))
    (boot_dir / "tryboot.txt").write_text(slot.dispatcher_config("clonefs"))
    assert not tryboot.is_tryboot_persisted()
    tryboot.persist_boot_configuration()
    assert slot.configured_slot(boot_dir) == "clonefs"
    assert tryboot.is_tryboot_persisted()


def test_rollback_slot_tryboot(boot_dir, booted_from, monkeypatch):
    booted_from(3, tryboot_active=True)
    monkeypatch.setattr(tryboot, "get_inactive_partition", lambda: ("/dev/mmcblk0p2", 2, "rootfs"))
    (boot_dir / "config.txt").write_text(slot.dispatcher_config("rootfs"))
    (boot_dir / "tryboot.txt").write_text(slot.dispatcher_config("clonefs"))
    tryboot.rollback_tryboot(reboot=False)
    assert not (boot_dir / "tryboot.txt").exists()
    assert slot.configured_slot(boot_dir) == "rootfs"


def test_tryboot_on_slotted_layout_builds_inactive_slot(boot_dir, booted_from, tmp_path, monkeypatch):
    booted_from(2)
    root = make_root(tmp_path / "newroot")
    monkeypatch.setattr(tryboot, "get_inactive_partition", lambda: ("/dev/mmcblk0p3", 3, "clonefs"))
    from contextlib import contextmanager

    @contextmanager
    def fake_mount(device, mount_point):
        assert device == "/dev/mmcblk0p3"
        yield root

    monkeypatch.setattr("tsupdate.syncroot.mount_context", fake_mount)
    (boot_dir / "config.txt").write_text(slot.dispatcher_config("rootfs"))
    (boot_dir / "slot-rootfs").mkdir()
    (boot_dir / "slot-rootfs" / "cmdline.txt").write_text(CMDLINE + "\n")
    (boot_dir / "kernel8.img").write_text("flat leftover")

    assert tryboot.execute_tryboot(reboot=False) == 0
    assert not (boot_dir / "kernel8.img").exists()
    cmd = (boot_dir / "slot-clonefs" / "cmdline.txt").read_text()
    assert "root=/dev/mmcblk0p3" in cmd and "systemd.hostname=station-7" in cmd
    assert slot.slot_label_in((boot_dir / "tryboot.txt").read_text()) == "clonefs"
    assert (boot_dir / "start4.elf").read_bytes() == b"fw-new"
    assert not (boot_dir / "tryline.txt").exists()


# --- release cmdline (tsupdate#11) ------------------------------------------------

RELEASE_2027 = (
    "audit=0 psi=1 oops=panic panic=10 root=/dev/mmcblk0p2 rootwait "
    "systemd.hostname=tsos-default-name timezone=Europe/Berlin watchdog.open_timeout=30"
)
STATION_2026 = (
    "audit=0 panic=10 root=/dev/mmcblk0p2 rootwait systemd.hostname=station-7 "
    "timezone=Europe/Lisbon cfg80211.ieee80211_regdom=PT watchdog_core.open_timeout=30"
)


def test_release_cmdline_keeps_operator_parameters_only():
    cmd = slot.release_cmdline(RELEASE_2027, STATION_2026, "/dev/mmcblk0p3").split()
    assert "psi=1" in cmd and "oops=panic" in cmd and "watchdog.open_timeout=30" in cmd
    assert "watchdog_core.open_timeout=30" not in cmd  # 2026's parameter is not carried over
    assert "systemd.hostname=station-7" in cmd and "timezone=Europe/Lisbon" in cmd
    assert "cfg80211.ieee80211_regdom=PT" in cmd  # appended: the release default doesn't set it
    assert "root=/dev/mmcblk0p3" in cmd
    assert cmd.index("systemd.hostname=station-7") < cmd.index("watchdog.open_timeout=30")  # release order


def test_release_cmdline_drops_repartition():
    cmd = slot.release_cmdline("repartition " + RELEASE_2027, "root=/dev/mmcblk0p2", "/dev/mmcblk0p2")
    assert "repartition" not in cmd.split()


def test_export_writes_default_cmdline(tmp_path):
    root = make_root(tmp_path / "root", boot_slot_config=None)
    boot = tmp_path / "boot"
    boot.mkdir()
    (boot / "config.txt").write_text(FLAT_CONFIG)
    (boot / "cmdline.txt").write_text("repartition " + RELEASE_2027 + "\n")
    dest = slot.export_slot_source(root, boot)
    assert (dest / "cmdline.txt").read_text() == RELEASE_2027 + "\n"
    assert slot.read_release_cmdline(root) == RELEASE_2027


def test_tryboot_uses_release_cmdline_of_target(boot_dir, booted_from, tmp_path, monkeypatch):
    booted_from(2)
    root = make_root(tmp_path / "newroot")
    (root / slot.BOOT_SLOT_SOURCE / "cmdline.txt").write_text(RELEASE_2027 + "\n")
    monkeypatch.setattr(tryboot, "get_inactive_partition", lambda: ("/dev/mmcblk0p3", 3, "clonefs"))
    from contextlib import contextmanager

    @contextmanager
    def fake_mount(device, mount_point):
        yield root

    monkeypatch.setattr("tsupdate.syncroot.mount_context", fake_mount)
    (boot_dir / "config.txt").write_text(slot.dispatcher_config("rootfs"))
    (boot_dir / "slot-rootfs").mkdir()
    (boot_dir / "slot-rootfs" / "cmdline.txt").write_text(STATION_2026 + "\n")

    tryboot.execute_tryboot(reboot=False)
    cmd = (boot_dir / "slot-clonefs" / "cmdline.txt").read_text().split()
    assert "psi=1" in cmd and "systemd.hostname=station-7" in cmd and "root=/dev/mmcblk0p3" in cmd
    assert "watchdog_core.open_timeout=30" not in cmd


def test_convert_uses_release_cmdline(boot_dir, booted_from, tmp_path, monkeypatch):
    booted_from(2)
    root = _convert_env(boot_dir, tmp_path, monkeypatch)
    (root / slot.BOOT_SLOT_SOURCE / "cmdline.txt").write_text(RELEASE_2027 + "\n")
    (boot_dir / "cmdline.txt").write_text(STATION_2026 + "\n")
    tryboot.execute_convert(reboot=False)
    cmd = (boot_dir / "slot-rootfs" / "cmdline.txt").read_text().split()
    assert "psi=1" in cmd and "timezone=Europe/Lisbon" in cmd and "root=/dev/mmcblk0p2" in cmd
