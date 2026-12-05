"""Tests for quirk source provenance."""

import inspect
import sys
from unittest.mock import patch

import pytest

from zha.quirks import QuirkSource


class ExampleQuirk:
    """A class with a source definition available to inspect."""


@pytest.mark.skipif(sys.version_info < (3, 13), reason="Requires Python 3.13+")
def test_from_class_uses_firstlineno() -> None:
    """Avoid retrieving and tokenizing source on supported Python versions."""
    with patch("zha.quirks.inspect.getsourcelines", side_effect=AssertionError):
        source = QuirkSource.from_class(ExampleQuirk)

    assert source.module == __name__
    assert source.file == inspect.getsourcefile(ExampleQuirk)
    assert source.line == ExampleQuirk.__firstlineno__
    assert source.label == "ExampleQuirk"


@pytest.mark.skipif(sys.version_info >= (3, 13), reason="Python 3.12 fallback")
def test_from_class_uses_inspect_on_python_312() -> None:
    """Preserve source inspection on Python 3.12."""
    dynamic = type("DynamicQuirk", (), {"__module__": __name__})
    assert "__firstlineno__" not in dynamic.__dict__

    with patch("zha.quirks.inspect.getsourcelines", return_value=([], 123)):
        source = QuirkSource.from_class(dynamic)

    assert source.line == 123
    assert source.label == "DynamicQuirk"
