"""Test gfo version properties and functions."""

import geofileops as gfo


def test_version():
    assert "\n" not in gfo.__version__
