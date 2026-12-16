"""Tests for logging configuration."""

import logging

import pytest

from layoutlens.logger import setup_logging


def test_a_misspelled_option_is_an_error():
    # It used to accept and discard any keyword, so this configured nothing.
    with pytest.raises(TypeError, match="levle"):  # codespell:ignore
        setup_logging(levle="DEBUG")  # codespell:ignore


def test_documented_options_still_apply(tmp_path):
    log_file = tmp_path / "layoutlens.log"

    setup_logging(level="ERROR", console=False, file_path=str(log_file))
    logging.getLogger("layoutlens.test").error("written")

    assert "written" in log_file.read_text()
