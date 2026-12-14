"""Five independent authorizations for one grant. No Qt, no data, no implicit grants.

A grant is a set of scopes. Every host action names the scopes it needs and the host
checks each of them at call time, so granting one never implies another:

- `draft`     edit a plugin draft; never reads experimental data
- `synthetic` run generated code against synthetic data only
- `real`      read the authorized data sources and register results from them
- `send`      hand an image or summary to the model or a paired MCP client
- `write`     create files in the directory the user approved

Only what the user selected (sources, directory, image recipient) yields a scope, and
only through :func:`default_scopes`. Entering a mode, a model reply, a session
history or a previous result never adds one.
"""
from __future__ import annotations

DRAFT = "draft"
SYNTHETIC = "synthetic"
REAL = "real"
SEND = "send"
WRITE = "write"

SCOPES = (DRAFT, SYNTHETIC, REAL, SEND, WRITE)
DESCRIPTIONS = {
    DRAFT: "编辑草稿",
    SYNTHETIC: "合成测试",
    REAL: "真实运行",
    SEND: "对外发送",
    WRITE: "写入目录",
}


def checked(scopes) -> frozenset:
    """A validated, immutable scope set; an unknown name is a programming error."""
    values = frozenset(scopes)
    unknown = values - frozenset(SCOPES)
    if unknown:
        raise ValueError("Unknown authorization scope: " + ", ".join(sorted(unknown)))
    return values


def default_scopes(sources, directory, image_recipient) -> frozenset:
    """Scopes implied by what the user selected for an ordinary analysis grant.

    Draft editing and synthetic testing are never implied: each is granted per task.
    """
    scopes = set()
    if sources:
        scopes.add(REAL)
    if directory:
        scopes.add(WRITE)
    if image_recipient:
        scopes.add(SEND)
    return frozenset(scopes)


def missing_scopes(granted, needed) -> tuple:
    """Names of the authorizations this call needs and the grant does not have."""
    return tuple(sorted(frozenset(needed) - frozenset(granted)))


def allows(granted, needed) -> bool:
    return not missing_scopes(granted, needed)
