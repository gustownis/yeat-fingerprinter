"""The iPhone number pad has no colon, so "Start at" needs the normal keyboard for 1:30."""

from __future__ import annotations

import re
from pathlib import Path

import yeat_fp


def test_start_at_opens_a_keyboard_with_a_colon():
    html = (Path(yeat_fp.__file__).parent / "web" / "index.html").read_text(encoding="utf-8")
    field = re.search(r'<input\s[^>]*id="opt-timestamp"[^>]*>', html).group(0)
    assert 'inputmode="text"' in field
