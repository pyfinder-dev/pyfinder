"""Check the context of diagnostics emitted to a mock logger."""

import logging
import re


def messages(log_method):
    """Render both preformatted messages and lazy logger arguments."""
    return [
        logging.LogRecord("", 0, "", 0, call.args[0], call.args[1:], None).getMessage()
        for call in log_method.call_args_list
    ]


def assert_logged(log_method, *values):
    """Require identifiers and provider values together in a single record."""
    records = messages(log_method)
    # Match complete values. A row index of 0 must not match a reading of 6.0.
    patterns = [
        rf"(?<![\w.-]){re.escape(str(value))}(?!\w|\.\d)"
        if isinstance(value, (int, float)) else rf"(?<!\w){re.escape(value)}(?!\w)"
        for value in values
    ]
    for text in records:
        if all(re.search(pattern, text) for pattern in patterns):
            return
    raise AssertionError(f"No diagnostic containing {values!r} in {records!r}")
