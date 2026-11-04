"""Tests for logging to the journal (python3-systemd) and to stderr."""

import logging
import os

import pytest

from tsupdate import configure_logging, journal
from tsupdate.journal import stderr_is_journal


class FakeJournalHandler(logging.Handler):
    """Stands in for python3-systemd's JournalHandler, which does not install off the station."""

    def __init__(self, **fields):
        super().__init__()
        self.fields = fields


@pytest.fixture
def root_logger():
    """Restore the root logger's handlers and level after configure_logging replaced them."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield root
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


def test_stderr_is_journal(monkeypatch, tmp_path):
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    assert not stderr_is_journal()

    with open(tmp_path / "stderr", "w") as stderr:
        stat = os.fstat(stderr.fileno())
        monkeypatch.setattr(journal.sys, "stderr", stderr)
        monkeypatch.setenv("JOURNAL_STREAM", f"{stat.st_dev}:{stat.st_ino}")
        assert stderr_is_journal()
        monkeypatch.setenv("JOURNAL_STREAM", f"{stat.st_dev}:{stat.st_ino + 1}")
        assert not stderr_is_journal()
        monkeypatch.setenv("JOURNAL_STREAM", "garbage")
        assert not stderr_is_journal()


def test_configure_logging_uses_journal_under_systemd(monkeypatch, root_logger):
    monkeypatch.setattr(journal, "stderr_is_journal", lambda: True)
    monkeypatch.setattr(journal, "JournalHandler", FakeJournalHandler)

    configure_logging("tsupdated")
    (handler,) = root_logger.handlers
    record = logging.makeLogRecord({"name": "tsupdate.daemon", "levelname": "INFO", "msg": "Started"})

    assert isinstance(handler, FakeJournalHandler)
    assert handler.fields == {"SYSLOG_IDENTIFIER": "tsupdated"}
    assert handler.format(record) == "tsupdate.daemon: Started"


def test_configure_logging_on_terminal(monkeypatch, capsys, root_logger):
    monkeypatch.setattr(journal, "stderr_is_journal", lambda: False)
    monkeypatch.setattr(journal, "JournalHandler", FakeJournalHandler)

    configure_logging("tsupdate")
    logging.getLogger("tsupdate.x").warning("Careful")

    assert capsys.readouterr().err == "WARNING: Careful\n"


def test_configure_logging_without_python_systemd(monkeypatch, capsys, root_logger):
    monkeypatch.setattr(journal, "stderr_is_journal", lambda: True)
    monkeypatch.setattr(journal, "JournalHandler", None)

    configure_logging("tsupdate")
    logging.getLogger("tsupdate.x").warning("Careful")

    assert capsys.readouterr().err == "WARNING: Careful\n"


def test_journal_fields(monkeypatch, root_logger):
    """The fields python3-systemd sends; runs where it is installed (on a station)."""
    pytest.importorskip("systemd.journal")
    monkeypatch.setattr(journal, "stderr_is_journal", lambda: True)
    configure_logging("tsupdated")
    (handler,) = root_logger.handlers
    sent = []
    handler.send = lambda MESSAGE, **fields: sent.append({"MESSAGE": MESSAGE, **fields})

    logging.getLogger("tsupdate.daemon").warning("Cannot read %s", "/dev/x")
    try:
        raise ValueError("broken")
    except ValueError:
        logging.getLogger("tsupdate.daemon").exception("Failed")
    warning, error = sent

    assert warning["MESSAGE"] == "tsupdate.daemon: Cannot read /dev/x"
    assert warning["PRIORITY"] == "4"
    assert warning["SYSLOG_IDENTIFIER"] == "tsupdated"
    assert warning["CODE_FILE"] == __file__
    assert warning["CODE_FUNC"] == "test_journal_fields"
    assert warning["CODE_LINE"] > 0
    # A traceback is part of MESSAGE, one entry
    assert error["PRIORITY"] == "3"
    assert error["MESSAGE"].startswith("tsupdate.daemon: Failed\nTraceback")
    assert error["MESSAGE"].endswith("ValueError: broken")
