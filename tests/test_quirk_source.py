"""Tests for quirk source provenance."""

import inspect
from unittest.mock import patch

import pytest

from zha.quirks import QuirkSource


class ExampleQuirk:
    """A class with a source definition available to inspect."""


@pytest.mark.skipif(
    "__firstlineno__" not in ExampleQuirk.__dict__, reason="Requires Python 3.13+"
)
def test_from_class_uses_firstlineno() -> None:
    """Avoid retrieving and tokenizing source on supported Python versions."""
    with patch("zha.quirks.inspect.getsourcelines", side_effect=AssertionError):
        source = QuirkSource.from_class(ExampleQuirk)

    assert source.module == __name__
    assert source.file == inspect.getsourcefile(ExampleQuirk)
    assert source.line == ExampleQuirk.__dict__["__firstlineno__"]
    assert source.label == "ExampleQuirk"


def test_from_class_falls_back_without_firstlineno() -> None:
    """Preserve provenance for dynamically defined classes and Python 3.12."""
    dynamic = type("DynamicQuirk", (), {"__module__": __name__})
    assert "__firstlineno__" not in dynamic.__dict__

    with patch("zha.quirks.inspect.getsourcelines", return_value=([], 123)):
        source = QuirkSource.from_class(dynamic)

    assert source.line == 123
    assert source.label == "DynamicQuirk"
