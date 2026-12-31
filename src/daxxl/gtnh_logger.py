import logging
import os
import typing

import structlog


class _ConsoleLogger(structlog.PrintLogger):
    def msg(self, message: str) -> None:
        try:
            super().msg(message)
        except UnicodeEncodeError as error:
            super().msg(message.encode(error.encoding, errors="backslashreplace").decode(error.encoding))

    log = debug = info = warn = warning = msg
    fatal = failure = err = error = critical = exception = msg


def get_logger(name: str) -> structlog.BoundLogger:
    if not structlog.is_configured():
        LOG_LEVEL = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper())
        structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(LOG_LEVEL), logger_factory=lambda *_: _ConsoleLogger())
    return typing.cast(structlog.BoundLogger, structlog.get_logger(name))
