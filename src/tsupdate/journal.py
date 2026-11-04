"""Logging to the systemd journal.

Follows tsOS-base's logging convention (docs/logging.md). Under systemd, every
record goes to the journal through python3-systemd's JournalHandler, with its
priority, the program's SYSLOG_IDENTIFIER and the source location as separate
fields; the message itself is only `<logger name>: <message>`. On a terminal,
in tests, or without python3-systemd (a C extension from Debian that does not
install on macOS) records go to stderr in the format the caller chooses.
"""

import logging
import os
import sys

try:
    from systemd.journal import JournalHandler
except ImportError:
    JournalHandler = None


def stderr_is_journal() -> bool:
    """
    Check whether systemd connected stderr to the journal.

    systemd sets JOURNAL_STREAM to the device and inode of that stream; a
    process whose stderr was redirected since (or a child that inherited the
    variable) has a different stderr. See systemd.exec(5).

    Returns:
        True if stderr is the journal stream, False otherwise
    """
    stream = os.environ.get("JOURNAL_STREAM")
    if not stream:
        return False
    try:
        dev, ino = (int(part) for part in stream.split(":"))
        stat = os.fstat(sys.stderr.fileno())
    except (ValueError, OSError, AttributeError):
        return False
    return (stat.st_dev, stat.st_ino) == (dev, ino)


def log_handler(identifier: str, formatter: logging.Formatter) -> logging.Handler:
    """
    Create the handler for the program's log records.

    Under systemd this is the journal handler; otherwise, or without
    python3-systemd, a handler writing to stderr with the given formatter.

    Args:
        identifier: SYSLOG_IDENTIFIER in the journal, the program's name
        formatter: Formatter for stderr (the journal always uses `<logger name>: <message>`)

    Returns:
        The handler
    """
    if JournalHandler is not None and stderr_is_journal():
        handler: logging.Handler = JournalHandler(SYSLOG_IDENTIFIER=identifier)
        handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        return handler
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    return handler
