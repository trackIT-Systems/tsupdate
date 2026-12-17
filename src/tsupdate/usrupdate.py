"""Let a new release regenerate the state that systemd and the dynamic linker derive from /usr.

tsOS runs its root partition read-only under an overlay whose upper layer survives updates and
partition switches. Files that are derived from /usr, such as ``/etc/ld.so.cache`` and the
``/etc/.updated`` stamp, end up in the upper layer once and then hide the new release's versions:
after an update, ``ldconfig -p`` still lists libraries of the previous release, and after a
rollback the older release misses those it only finds through ``ld.so.conf.d`` (e.g.
``/usr/local/lib``) (#12).

Two mechanisms fix this:

- ``mark_usr_updated()`` sets the mtime of ``/usr`` on the partition tsupdate just wrote, as
  systemd asks of OS updaters (``ConditionNeedsUpdate=`` in systemd.unit(5)). On the first boot of
  that partition, ``ldconfig.service``, ``systemd-hwdb-update``, ``systemd-sysusers`` and
  ``systemd-journal-catalog-update`` run, and ``systemd-update-done`` stamps ``/etc/.updated``.
- ``refresh_linker_cache()`` runs ``ldconfig`` from the daemon whenever the booted release differs
  from the one it last ran for. That also covers a boot of a partition tsupdate did not just write:
  a failed tryboot, a rollback, or an older partition whose ``/usr`` predates ``/etc/.updated``.
"""

import logging
import os
import subprocess
from pathlib import Path
from typing import Optional

from tsupdate.status import get_booted_partition, read_booted_os_release

logger = logging.getLogger(__name__)

LDCONFIG = "/sbin/ldconfig"

# On the root filesystem, not on /data: the marker belongs to the overlay's upper layer, like the
# cache it describes. If the upper layer is reset, both are gone and ldconfig runs once more.
LINKER_CACHE_MARKER = Path("/var/lib/tsupdate/linker-cache-release")


def mark_usr_updated(root: Path) -> None:
    """Set the mtime of ``root/usr`` to now, so systemd's update units run on its next boot.

    A failure is logged, not raised: the written partition is fine, and the daemon's
    ``refresh_linker_cache()`` still rebuilds the linker cache on its first boot.
    """
    usr = root / "usr"
    try:
        os.utime(usr)
    except OSError as e:
        logger.warning("Could not mark %s as updated, systemd's update units won't run on its first boot: %s", usr, e)
        return
    logger.info("Marked %s as updated for systemd's update units", usr)


def booted_release_key() -> Optional[str]:
    """What identifies the booted root filesystem: its release, build commit and partition."""
    os_release = read_booted_os_release()
    booted = get_booted_partition()
    if os_release is None and booted is None:
        return None
    parts = [
        os_release.pretty_name if os_release else None,
        os_release.version_commit if os_release else None,
        booted[0] if booted else None,
    ]
    return "|".join(p or "" for p in parts)


def refresh_linker_cache(marker: Optional[Path] = None) -> bool:
    """Run ldconfig once whenever the booted release changes.

    Returns:
        True if ldconfig ran and succeeded
    """
    marker = marker or LINKER_CACHE_MARKER
    key = booted_release_key()
    if key is None:
        logger.debug("Booted release unknown, not refreshing the linker cache")
        return False
    try:
        if marker.read_text(encoding="utf-8").strip() == key:
            logger.debug("Linker cache is up to date for %s", key)
            return False
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.debug("Could not read %s, refreshing the linker cache: %s", marker, e)

    try:
        subprocess.run([LDCONFIG], check=True, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        detail = getattr(e, "stderr", None) or e
        logger.error("Could not refresh the linker cache with %s: %s", LDCONFIG, detail)
        return False  # no marker: retried on the next start

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker.with_name(marker.name + ".tmp")
        tmp.write_text(key + "\n", encoding="utf-8")
        os.replace(tmp, marker)
    except OSError as e:
        logger.warning("Could not write %s, the linker cache will be refreshed again on the next start: %s", marker, e)
    logger.info("Refreshed the linker cache for %s", key)
    return True
