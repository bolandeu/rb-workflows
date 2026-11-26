"""Where a step's key comes from: 9router's stored keys are taken as they are, its verdicts are not trusted.

9router tests a key once and then repeats that answer, so `status` (and `pick`, which filters on it) goes stale.
A key marked `invalid` may well work; only the service's own answer to a real call decides.
"""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from rb_workflows import credentials


class _Key:
    """One credential as `rb_ninerouter` hands it out: the key is only readable through `reveal()`."""

    def __init__(self, name: str, api_key: str, proxy: str | None = None, status: str = "invalid") -> None:
        self.name = name
        self.api_key = api_key
        self.proxy = proxy
        self.status = status

    @property
    def usable(self) -> bool:
        return self.status == "ok"

    def reveal(self) -> str:
        return self.api_key


def _router(monkeypatch: pytest.MonkeyPatch, stored: list[_Key], rotated: _Key | None = None) -> None:
    module: Any = types.ModuleType("rb_ninerouter")
    module.bindings = lambda service: [key for key in stored if service == "exa"]
    module.pick = lambda service: rotated if rotated is not None else (_ for _ in ()).throw(LookupError("dead"))
    monkeypatch.setitem(sys.modules, "rb_ninerouter", module)


def test_a_key_9router_calls_invalid_is_used_anyway(monkeypatch: pytest.MonkeyPatch) -> None:
    _router(monkeypatch, [_Key("dead", "sk-dead", "socks5://p:1")])

    assert credentials._from_ninerouter("exa", None) == ("sk-dead", "socks5://p:1")


def test_the_rotation_wins_while_9router_still_sees_a_live_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _router(monkeypatch, [_Key("first", "sk-1"), _Key("second", "sk-2")], rotated=_Key("second", "sk-2", status="ok"))

    assert credentials._from_ninerouter("exa", None) == ("sk-2", None)


def test_a_named_key_is_the_one_asked_for_and_a_stranger_is_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _router(monkeypatch, [_Key("dead", "sk-dead"), _Key("other", "sk-other")])

    assert credentials._from_ninerouter("exa", "other") == ("sk-other", None)
    assert credentials._from_ninerouter("exa", "absent") == (None, None)
    assert credentials._from_ninerouter("tavily", None) == (None, None)


def test_a_service_9router_does_not_know_falls_through_to_the_next_source(monkeypatch: pytest.MonkeyPatch) -> None:
    _router(monkeypatch, [])
    monkeypatch.setenv(credentials.SERVICE_ENV, "9router")
    monkeypatch.setattr(credentials, "_from_token_cli", lambda service: ("sk-token", "socks5://t:1"))

    assert credentials.binding("tavily") == ("sk-token", "socks5://t:1")
