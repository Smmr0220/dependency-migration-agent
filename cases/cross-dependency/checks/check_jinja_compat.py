"""Exercise Jinja's public compatibility helper as a caller with already-safe HTML."""

import pytest
from jinja2.utils import soft_unicode
from markupsafe import Markup, escape


def test_legacy_helper_preserves_safe_html():
    safe = Markup("<b>hello</b>")
    with pytest.warns(DeprecationWarning):
        rendered = soft_unicode(safe)
    assert isinstance(rendered, Markup)
    assert escape(rendered) == safe
