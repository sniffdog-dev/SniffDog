"""Click's usage errors, whichever click raised them.

Typer 0.29 bundles its own copy of click (``typer._click``): a command group built by typer raises that copy's
``UsageError``, which is not ``click.UsageError``. Code that catches a usage error to say something more helpful
(an unknown command, a missing add-on) catches both, and raises a new one of the same class it caught, so typer
still prints it as a usage error.
"""

from __future__ import annotations

import click

try:  # typer >= 0.29
    from typer._click.exceptions import UsageError as _TyperUsageError
except ImportError:  # older typer uses click itself
    _TyperUsageError = click.UsageError

USAGE_ERRORS: tuple[type[Exception], ...] = tuple({click.UsageError, _TyperUsageError})
