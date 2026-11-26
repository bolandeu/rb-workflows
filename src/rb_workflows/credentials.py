"""A step's credential and proxy: the local store, 9router's database, or Windmill's own resources.

Which backend answers is decided by where the code runs, never by the workflow: locally there is no Windmill and no
`~/.9router` on the server. A workflow only says which service it is talking to.

- inside a Windmill job (`WM_TOKEN` set) → `wmill.get_resource` for `u/me/<service>`, then `f/rb_workflows/<service>`;
- `RB_WORKFLOWS_SOURCE=9router` → keys, proxies and rotation from `rb_ninerouter` (this machine only);
- otherwise → `rb_credentials.Store("workflows")`: `WORKFLOWS_<SERVICE>_API_KEY` and `WORKFLOWS_<SERVICE>_PROXY`.
"""

from __future__ import annotations

import contextlib
import importlib
import os
import shutil
import subprocess

__all__ = ["binding", "in_windmill"]

SERVICE_ENV = "RB_WORKFLOWS_SOURCE"


def in_windmill() -> bool:
    """Whether this code runs as a Windmill job (its client is then the only credential source)."""
    return bool(os.environ.get("WM_TOKEN") or os.environ.get("WM_JOB_ID"))


def _from_windmill(service: str) -> tuple[str | None, str | None]:
    wmill = importlib.import_module("wmill")
    for path in (f"u/me/{service}", f"f/rb_workflows/{service}"):
        with contextlib.suppress(Exception):  # the resource may not exist; the next path or the store may
            resource = wmill.get_resource(path)
            if isinstance(resource, dict):
                return resource.get("api_key"), resource.get("proxy")
    return None, None


def _from_ninerouter(service: str, key: str | None) -> tuple[str | None, str | None]:
    """The key 9router holds, its proxy, and its rotation when it can rotate.

    9router's own verdict on a key (`status`, and so `pick`) goes stale: it tests a key once and then repeats the
    old answer, so a key marked `invalid` may well work. The statuses are therefore not a filter here — a stored key
    is taken as it is, and only its own answer to a real call decides whether the step moves on.
    """
    router = importlib.import_module("rb_ninerouter")
    stored = router.bindings(service)
    if key is not None:  # an explicit key is named, not rotated
        chosen = next((candidate for candidate in stored if candidate.name == key), None)
        return (chosen.reveal(), chosen.proxy) if chosen else (None, None)
    if not stored:
        return None, None
    with contextlib.suppress(LookupError):  # the rotation, while 9router still sees a live key
        rotated = router.pick(service)
        return rotated.reveal(), rotated.proxy
    first = next((candidate for candidate in stored if candidate.api_key), None)
    return (first.reveal(), first.proxy) if first else (None, None)


def _from_token_cli(service: str) -> tuple[str | None, str | None]:
    """The generic token store of this machine: `token get <service>` (keychain, Doppler as the fallback)."""
    exe = shutil.which("token")
    if exe is None:
        return None, None
    try:
        found = subprocess.run(  # noqa: S603 - the path is resolved here, not built from input
            [exe, "get", service], capture_output=True, text=True, check=False, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    value = found.stdout.strip() if found.returncode == 0 else ""
    return (value or None), None


def _from_store(service: str) -> tuple[str | None, str | None]:
    from rb_credentials import Store

    store = Store("workflows")
    return store.get_secret(service), store.get_secret(service, "proxy")


def binding(service: str, *, key: str | None = None, proxy: str | None = None) -> tuple[str | None, str | None]:
    """(api_key, proxy) for a service. An explicit `proxy` wins; otherwise the backend's own binding is used."""
    api_key, found_proxy = (None, None)
    if in_windmill():
        api_key, found_proxy = _from_windmill(service)
    elif os.environ.get(SERVICE_ENV) == "9router":
        try:
            api_key, found_proxy = _from_ninerouter(service, key or os.environ.get("RB_WORKFLOWS_KEY"))
        except ModuleNotFoundError:  # the package is optional: fall back to the store
            api_key, found_proxy = _from_store(service)
    else:
        api_key, found_proxy = _from_store(service)
    if api_key is None:  # the package's own store said nothing: ask the machine-wide token store
        api_key, found_proxy = _from_token_cli(service)
    return api_key, proxy or found_proxy
