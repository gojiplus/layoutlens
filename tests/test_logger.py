"""Tests for logging configuration."""

import logging

import pytest

from layoutlens.logger import (
    _initialize_default_logging,
    configure_from_env,
    setup_logging,
)


@pytest.fixture(autouse=True)
def restore_logger():
    """Put the package logger back as it was, closing handlers a test added."""
    logger = logging.getLogger("layoutlens")
    handlers, level = logger.handlers[:], logger.level
    yield
    for handler in logger.handlers[:]:
        if handler not in handlers:
            handler.close()
        logger.removeHandler(handler)
    for handler in handlers:
        logger.addHandler(handler)
    logger.setLevel(level)


def test_a_misspelled_option_is_an_error():
    # It used to accept and discard any keyword, so this configured nothing.
    with pytest.raises(TypeError, match="levle"):  # codespell:ignore
        setup_logging(levle="DEBUG")  # codespell:ignore


@pytest.mark.parametrize(
    "option",
    [
        {"level": "WARNNG"},
        {"file_level": "verbose"},
        {"format_type": "json"},
    ],  # codespell:ignore
)
def test_an_unknown_value_is_an_error(option):
    # Each used to fall back to a default without a word.
    with pytest.raises(ValueError, match=next(iter(option.values()))):
        setup_logging(console=False, **option)


def test_each_destination_filters_at_its_own_level(tmp_path, capsys):
    log_file = tmp_path / "layoutlens.log"

    setup_logging(level="ERROR", file_path=str(log_file), file_level="WARNING")
    log = logging.getLogger("layoutlens.test")
    log.info("info line")
    log.warning("warning line")
    log.error("error line")

    console = capsys.readouterr().err
    assert "error line" in console
    assert "warning line" not in console
    written = log_file.read_text()
    assert "warning line" in written
    assert "info line" not in written


def test_console_false_writes_nothing_to_the_console(capsys, monkeypatch):
    # With no handler anywhere, Python's last-resort handler prints warnings
    # and errors to stderr. pytest's root handlers hide that, so remove them.
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    setup_logging(console=False)
    logging.getLogger("layoutlens.test").error("error line")

    assert capsys.readouterr().err == ""


def test_a_bad_environment_value_is_logged_on_import_instead_of_raising(
    monkeypatch, capsys
):
    # Import-time configuration must not raise: layoutlens is a pytest plugin.
    monkeypatch.setenv("LAYOUTLENS_LOG_LEVEL", "verbose")
    # Auto-configuration only runs when nothing else has configured logging;
    # pytest's own capture handlers sit on the root logger.
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    logger = logging.getLogger("layoutlens")
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)

    _initialize_default_logging()

    # The documented defaults: console at INFO, and the bad value reported
    # through that console, since a Python warning can be made an error.
    assert [h.level for h in logger.handlers] == [logging.INFO]
    assert "verbose" in capsys.readouterr().err


def test_a_bad_environment_value_raises_when_asked_for_directly(monkeypatch):
    monkeypatch.setenv("LAYOUTLENS_LOG_LEVEL", "verbose")

    with pytest.raises(ValueError, match="verbose"):
        configure_from_env()
