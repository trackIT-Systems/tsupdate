"""The state systemd and the dynamic linker derive from /usr is regenerated after an update (#12)."""

import os
import subprocess
from types import SimpleNamespace

import pytest

from tsupdate import daemon, usrupdate


@pytest.fixture
def booted(monkeypatch):
    """Fake the booted release: booted("tsOS VHF 2026.12.5", "abc", 3)."""

    def _set(pretty_name, commit, partition=2):
        os_release = SimpleNamespace(pretty_name=pretty_name, version_commit=commit)
        monkeypatch.setattr(usrupdate, "read_booted_os_release", lambda: os_release)
        monkeypatch.setattr(usrupdate, "get_booted_partition", lambda: (f"/dev/mmcblk0p{partition}", partition, "x"))

    return _set


class TestMarkUsrUpdated:
    def test_sets_mtime_of_usr_to_now(self, tmp_path):
        usr = tmp_path / "usr"
        usr.mkdir()
        os.utime(usr, (0, 0))
        usrupdate.mark_usr_updated(tmp_path)
        assert usr.stat().st_mtime > 1_700_000_000

    def test_missing_usr_is_a_warning_not_an_error(self, tmp_path, caplog):
        usrupdate.mark_usr_updated(tmp_path)
        assert [r.levelname for r in caplog.records] == ["WARNING"]


class TestRefreshLinkerCache:
    def test_runs_ldconfig_once_per_release(self, booted, linker_cache):
        booted("tsOS VHF 2026.12.5", "abc")
        assert usrupdate.refresh_linker_cache()
        assert not usrupdate.refresh_linker_cache()
        linker_cache.assert_called_once()
        assert linker_cache.call_args.args[0] == [usrupdate.LDCONFIG]

    @pytest.mark.parametrize(
        "after",
        [
            ("tsOS VHF 2026.9.1", "old", 2),  # rollback / failed tryboot
            ("tsOS VHF 2026.12.5", "rebuilt", 3),  # same version, other build
            ("tsOS VHF 2026.12.5", "abc", 2),  # same release on the other partition
        ],
    )
    def test_runs_again_when_the_booted_release_changes(self, booted, linker_cache, after):
        booted("tsOS VHF 2026.12.5", "abc", 3)
        usrupdate.refresh_linker_cache()
        booted(*after)
        assert usrupdate.refresh_linker_cache()
        assert linker_cache.call_count == 2

    def test_failed_ldconfig_is_retried_on_the_next_start(self, booted, linker_cache, caplog):
        booted("tsOS VHF 2026.12.5", "abc")
        linker_cache.side_effect = subprocess.CalledProcessError(1, ["ldconfig"], stderr="boom")
        assert not usrupdate.refresh_linker_cache()
        assert not usrupdate.LINKER_CACHE_MARKER.exists()
        assert "boom" in caplog.text
        linker_cache.side_effect = None
        assert usrupdate.refresh_linker_cache()

    def test_unknown_release_does_nothing(self, monkeypatch, linker_cache):
        monkeypatch.setattr(usrupdate, "read_booted_os_release", lambda: None)
        monkeypatch.setattr(usrupdate, "get_booted_partition", lambda: None)
        assert not usrupdate.refresh_linker_cache()
        linker_cache.assert_not_called()


def test_finalize_boot_refreshes_before_the_persist_wait(monkeypatch):
    calls = []
    monkeypatch.setattr(daemon, "refresh_linker_cache", lambda: calls.append("ldconfig"))
    monkeypatch.setattr(daemon, "handle_tryboot_persist", lambda timeout: calls.append("persist") or False)
    daemon.finalize_boot(600)
    assert calls == ["ldconfig", "persist"]
