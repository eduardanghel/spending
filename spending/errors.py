"""Exceptions whose messages are safe to log."""


class SafeError(Exception):
    """Base for exceptions whose message holds only ids, codes and counts.

    JSON logs redact the message of every other exception, because messages from Postgres,
    parsers and HTTP clients can quote the failing row or response body.
    """
