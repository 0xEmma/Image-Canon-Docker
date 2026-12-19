from __future__ import annotations

import pytest

from image_canon import login
from image_canon.auth import AuthError


def test_windows_host_headed_login_needs_no_display(monkeypatch):
    monkeypatch.setattr(login.os, "name", "nt")
    monkeypatch.delenv("DISPLAY", raising=False)

    login._require_display(False)


def test_posix_headed_login_requires_display(monkeypatch):
    monkeypatch.setattr(login.os, "name", "posix")
    monkeypatch.delenv("DISPLAY", raising=False)

    with pytest.raises(AuthError):
        login._require_display(False)