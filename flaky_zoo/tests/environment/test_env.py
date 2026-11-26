from pathlib import Path

from zoo import fmt, state


def test_default_environment_is_dev():  # CI sets ZOO_ENV=ci
    assert state.app_env() == "dev"


def test_loads_sample_file():  # bug: path relative to the current folder
    assert Path("data/sample.txt").read_text().strip() == "hello zoo"


def test_banner_fits_80_columns():  # depends on the terminal width (COLUMNS)
    assert len(fmt.banner()) == 80
