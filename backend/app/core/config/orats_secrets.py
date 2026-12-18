# Copyright 2026 ChakraOps
# SPDX-License-Identifier: MIT
"""ORATS API token resolution — environment only.

No token value is stored in source. The token is read from the
``ORATS_API_TOKEN`` environment variable (``ORATS_API_KEY`` is accepted as an
alias and is used only when ``ORATS_API_TOKEN`` is unset). A whitespace-only
value is treated as unset so it falls through instead of blocking the alias.
Configure the token locally via a gitignored ``.env`` (see ``.env.example``).

``ORATS_API_TOKEN`` remains exposed as a module attribute for backward
compatibility with existing importers and test patches
(``patch("app.core.config.orats_secrets.ORATS_API_TOKEN", ...)``). Its value is
resolved from the environment at import time and is ``None`` when unset, so a
missing credential fails loudly downstream rather than silently degrading.
"""
import os


def _nonblank(value: object) -> str | None:
    """Return a stripped token, or None when the value is missing or whitespace-only."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _read_token_from_env() -> str | None:
    """Prefer ``ORATS_API_TOKEN``. Whitespace-only values fall through to ``ORATS_API_KEY``."""
    return _nonblank(os.environ.get("ORATS_API_TOKEN")) or _nonblank(os.environ.get("ORATS_API_KEY"))


# Backward-compatible module-level constant (env-resolved; never hardcoded).
ORATS_API_TOKEN = _read_token_from_env()


def get_orats_token(required: bool = False) -> str | None:
    """Return the ORATS token. The value is never logged.

    Resolution order:
    1. The module-level ``ORATS_API_TOKEN`` attribute when it contains a
       non-whitespace token. This is the env-resolved value at import time and
       is the hook used by existing test patches
       (``patch("...orats_secrets.ORATS_API_TOKEN", ...)``), so runtime
       consumers migrated to this function stay patch-compatible. A
       whitespace-only attribute is treated as unset.
    2. A live environment read. ``ORATS_API_TOKEN`` wins over ``ORATS_API_KEY``.
       Each value is stripped, and a whitespace-only value falls through
       instead of being returned.

    When ``required`` is True, raise a clear error if the token is missing so
    callers fail loudly instead of silently falling back to no/alternate data.
    Never logs or returns the token value in error messages.
    """
    token = _nonblank(ORATS_API_TOKEN) or _read_token_from_env()
    if required and not token:
        raise RuntimeError(
            "ORATS_API_TOKEN is not set. Configure it in the environment "
            "(see chakraops/.env.example). No hardcoded token is provided and "
            "no fallback data source is used."
        )
    return token
