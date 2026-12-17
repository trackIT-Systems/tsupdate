# Changelog

Versions follow [CalVer](https://calver.org) as `YYYY.M.N`: year, month (no zero padding) and the
running number of the release within that month. Entries are derived from the git history.

`2025.12.1` was set in the code from the initial commit on; the later versions were tagged
retroactively on the last commit of their month. Everything newer is unreleased.

## Unreleased

### Fixed
- A release no longer runs with the linker cache of the previous one (#12). The overlay's upper layer keeps `/etc/ld.so.cache` and `/etc/.updated` across updates, and systemd's update units never ran, because the images' `/usr` keeps the base image's mtime. `apply`, `restore` and `syncroot` now set the mtime of the written partition's `/usr`, so on its first boot `ldconfig.service`, `systemd-hwdb-update`, `systemd-sysusers` and `systemd-journal-catalog-update` run (`ConditionNeedsUpdate=`). `tsupdated` also runs `ldconfig` at startup whenever the booted release (PRETTY_NAME, VERSION_COMMIT, partition) differs from the last start (marker `/var/lib/tsupdate/linker-cache-release`), which covers a failed tryboot and a rollback as well. Before, a library that moved (librtlsdr from `/usr/local/lib` to `/usr/lib/aarch64-linux-gnu` in tsOS-vhf 2026.12.5) was only found through the loader's default directories, and after a rollback a library known only through `ld.so.conf.d` was not found at all.

## 2026.12.1 - 2026-12-15

### Added
- Boot slots: each root partition gets its own kernel set in `slot-<label>/` on the boot partition (kernels, initramfs, DTBs, overlays, slot `config.txt`), selected through `os_prefix`. On a slotted boot partition, tryboot builds the inactive partition's slot and updates firmware blobs that differ, persist makes it the default, rollback drops it. `tsupdate slot convert` turns a flat boot partition into a slot of the running partition; the daemon does so on a settled boot once the release ships `/usr/lib/tsos/boot-slot` (tsOS-base#67, #10).
- `tsupdate slot export` copies the boot config, the overlays the kernel packages don't ship and the release's default `cmdline.txt` into `/usr/lib/tsos/boot-slot`; every Pifile runs it last. The conversion takes the slot config from there, not from the station's `config.txt`, which deltas never updated.
- Check for updates when the maintenance window opens, not only every `check_interval`.
- Tests for status, tryboot, apply, downloads, releases, daemon and CLI, run in CI.
- Status badges in the README and a published coverage badge.

### Changed
- A new slot starts from the release's kernel command line (e.g. `psi=1`, `oops=panic`) and takes only `systemd.hostname`, the timezone and `cfg80211.ieee80211_regdom` from the station, instead of copying the active `cmdline.txt` with another `root=` (#11).
- Update files may be `.tar.xz`. An update into a new year series (e.g. the one update from the final 2026 release to 2027) is found like any other, but taken only from a release marked stable, never from a pre-release, even with `include_prereleases` (tsOS-base#69).
- A tag `YYYY.M.N` makes a GitHub release: the release workflow runs the tests, checks the tag against `pyproject.toml` and this file, and uses the version's section as notes.
- The version is set only in `pyproject.toml`; `tsupdate.__version__` reads it from the installed package. It was stuck at `2025.12.1`.
- Log to the journal through `python3-systemd`'s `JournalHandler` (Debian package `python3-systemd`) instead of an own implementation of the native protocol; without it (macOS), log to stderr (tsOS-base#44).
- Require Python 3.13 and the dependency versions shipped by Debian trixie; require scheduleparse 2026.10.3.
- Always re-extract the image in `restore` instead of reusing a cached `.img`.
- Scan loopback partitions with `losetup --partscan` instead of relying on `partprobe`.
- Only fetch as many releases as are searched instead of paging through all of them.
- Log the tryboot persist countdown about once a minute.
- Rewrite the README.
- Upgrade `actions/checkout` and `actions/setup-python` to v7.
- Pin update sources to the trackIT-Systems GitHub org, with tests for the org pin and cache verification.
- `tsupdated` logs at WARNING by default (was INFO, which logged every update check); `-v` still gives DEBUG. The `tsupdate` CLI keeps INFO, since its progress messages are its output.
- Under systemd, log to the journal with the syslog priority, `SYSLOG_IDENTIFIER` `tsupdated` and `CODE_FILE`/`CODE_LINE`/`CODE_FUNC`; previously every line was stored as info.
- Follow the tsOS logging convention: `tsupdated` logs changes of state instead of repeating them on every check. An error in the main loop is logged once when it starts or changes and once when it recovers, a pending update once when found, a blocked update once, and the maintenance window when it opens and closes; the per-check messages (checking, no updates, next check, persist countdown) moved to DEBUG. Log calls pass arguments instead of f-strings, tracebacks come from `logger.exception()`, messages are single sentences without trailing periods, and `tsupdated` logs a fatal error (CRITICAL) and a keyboard interrupt instead of printing them.

- Report failures systematically instead of logging them deep inside helpers that then returned `None`. Helpers raise `TransientError` (no network, DNS, timeouts, GitHub 5xx and rate limit, interrupted download), `ConfigurationError` (repository, release or asset not found, access denied, update source not allowed, invalid maintenance window, scheduleparse missing) or `UpdateError` (anything else that failed, e.g. rsync including its timeout, mount, a corrupt archive); `None` now only means "no update". The `tsupdated` main loop is the one place that logs them, per stage (maintenance window, check, download, apply): once when a failure starts or changes, at WARNING for transient and ERROR for other errors and without traceback, the repeats at DEBUG, and "Checking for updates works again" (and so on) at INFO once it recovers. An offline station no longer logs an ERROR on every check. Unexpected exceptions keep their traceback. When and how often the daemon retries is unchanged.
- The `tsupdate` CLI prints the real error instead of a generic one (or "Not found") and exits with 75 for a temporary failure, 78 for one that needs a human, 1 for other failures, 124 for an rsync timeout and rsync's exit code for a failed `apply`. `tsupdate check` on a repository without releases exits 0. Missing local files are reported as "File not found" instead of "Refusing update source".
- The GitHub token is no longer verified with an extra rate-limit request on every check (only logged at DEBUG); an invalid token is reported by the request itself (401).

### Fixed
- Derive the inactive partition (p2 <-> p3) from the booted disk, so NVMe, USB and other drives work and `syncroot`, `apply` and `restore` can no longer target `/dev/mmcblk0` when booted from elsewhere. Tryboot and rollback now fail instead of silently rebooting into the same partition when `cmdline.txt` has no `root=`. `root=PARTUUID=`/`UUID=`/`LABEL=` is not resolved (#3).
- Extract update archives to `/data/tsupdate/extract` instead of `/tmp`, remove the directory when extraction fails, and reject members that would escape it (`filter="data"`) (#7).
- Fix the atime assertion in the persist test.
- Stop re-applying an update that failed to boot (reboot loop).
- Make cancelling an update with SIGTERM stick.
- Write boot files atomically so a power cut cannot leave a truncated `cmdline.txt`.
- Reject unparseable maintenance window times.
- Validate `update_countdown`, `persist_timeout` and `max_releases` in the daemon config.
- Clean up downloads after successful updates.

## 2026.7.1 - 2026-07-20

- Preserve `cmdline.txt` mtime and atime during tryboot operations.

## 2026.4.1 - 2026-04-16

- Verify the syncroot using checksums.
- Add an rsync timeout for better error handling (#1).

## 2026.2.1 - 2026-02-27

- Use GitHub API URLs for private downloads.

## 2026.1.1 - 2026-01-09

- Add `do` / `maintenance_do` config parameters.
- Resumable downloads.
- Respect the maintenance window.
- Disable GitHub retry to fix signal handling.

## 2025.12.1 - 2025-12-23

- Initial version (2025-12-22): tryboot/persist tools, syncroot / apply and restore functionality.
- Add the tsupdate daemon.
- GitHub releases integration; load the GitHub token from the `gh` tool.
- Make rollback similar to tryboot (automatic reboot) and change the tryboot reboot default.
- Fix downloading public assets and image files.
- Add documentation.
