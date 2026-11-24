"""The package's messages: what it did, through Python's `logging`.

Calls that change something report it to a module logger under
`"wled_conductor"`: every command `Device.update()` sends at `DEBUG`,
and summaries and progress (`sync_save()`, `push_palette()`,
`bisect_boundary()`) at `INFO`. What each fetch returned logs at
`TRACE`, below `DEBUG`. Nothing is shown unless you ask, so a
script, a server or a background task stays quiet. Configure them as
any other library's loggers, or call `show_log()` in a notebook to see
them as plain lines. Display methods (`show()`, reports, `print_cfg()`)
print regardless: printing is what they're for.
"""

from __future__ import annotations

import logging
import sys
from typing import Optional, Union

PACKAGE_LOGGER = "wled_conductor"
"""The name of the logger every module's logger sits under."""

TRACE = logging.DEBUG - 5
"""The level below `DEBUG` that fetch diagnostics log at.

What each request to a controller returned, summarized: for debugging
the package rather than following what it does. `show_log(TRACE)` shows
them too.
"""


class _StdoutHandler(logging.StreamHandler):
    """A handler writing to whatever `sys.stdout` is when it emits.

    A notebook (and pytest's capture) can swap `sys.stdout`; a plain
    `StreamHandler` would keep writing to the stream it was made with.
    """

    def __init__(self):
        """Build the handler, formatting each record as its message alone."""
        super().__init__(sys.stdout)
        self.setFormatter(logging.Formatter("%(message)s"))

    @property
    def stream(self):
        """The current `sys.stdout`."""
        return sys.stdout

    @stream.setter
    def stream(self, _value) -> None:
        """Ignore the stream `StreamHandler` sets; see `stream`."""


_handler: Optional[_StdoutHandler] = None


def show_log(level: Union[int, str, None] = "DEBUG") -> None:
    """Print the package's messages as plain lines, from now on.

    For notebooks: with the default, every command a push sends and
    every summary appears under the cell, exactly as text. `"INFO"`
    shows the summaries and progress without the commands. Calling it
    again changes the level; it never adds a second handler. Messages
    from a background task land under whichever cell ran last.

    Args:
        level: The lowest level shown, as a `logging` level, its name,
            or `TRACE`; `None` stops showing them.

    Raises:
        ValueError: If `level` isn't a `logging` level name.

    Example:
        ```python
        from wled_conductor import show_log

        show_log()        # commands and summaries
        show_log("INFO")  # summaries only
        show_log(None)    # quiet again
        ```

    See Also:
        - [Queue, sync and history](../concepts/sync.md#what-a-push-reports)
    """
    global _handler
    logger = logging.getLogger(PACKAGE_LOGGER)
    if level is None:
        if _handler is not None:
            logger.removeHandler(_handler)
            _handler = None
        logger.setLevel(logging.NOTSET)
        return
    if isinstance(level, str):
        named = logging.getLevelName(level.upper())
        if not isinstance(named, int):
            raise ValueError(f"unknown logging level {level!r}; use e.g. 'DEBUG' or 'INFO'")
        level = named
    if _handler is None:
        _handler = _StdoutHandler()
        logger.addHandler(_handler)
    logger.setLevel(level)
