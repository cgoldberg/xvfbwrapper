# Copyright (c) 2012-2026 Corey Goldberg
# SPDX-License-Identifier: MIT

"""Manage headless displays with Xvfb (X virtual framebuffer).

This module provides a wrapper around Xvfb (X Virtual Framebuffer) for managing
virtual X displays.

- Releases: https://pypi.org/project/xvfbwrapper
- Development: https://github.com/cgoldberg/xvfbwrapper
"""

import os
import platform
import shutil
import subprocess
import tempfile
import time
from collections.abc import MutableMapping, Sequence
from contextlib import suppress
from pathlib import Path
from random import randint
from types import TracebackType
from typing import Self, TextIO

try:
    import fcntl
except ImportError as e:
    system = platform.system()
    raise OSError(f"xvfbwrapper is not supported on this platform: {system}") from e


class Xvfb:
    """Manage an Xvfb (X Virtual Framebuffer) process.

    Provides an interface for configuring and controlling a virtual X display.
    """

    # Maximum value to use for a display. 32-bit maxint is the
    # highest Xvfb currently supports
    MAX_DISPLAY: int = 2147483647

    def __init__(
        self,
        width: int = 800,
        height: int = 680,
        colordepth: int = 24,
        tempdir: Path | str | None = None,
        display: int | None = None,
        set_xdg_session_type: bool = False,
        environ: MutableMapping[str, str] | None = None,
        extra_args: Sequence[str] | None = None,
        timeout: float | None = 10,
        **kwargs: str,
    ) -> None:
        """Initialize the Xvfb configuration and process state."""
        self.width: int = width
        self.height: int = height
        self.colordepth: int = colordepth
        self._tempdir: Path | str = tempdir or tempfile.gettempdir()
        self._timeout: float | None = timeout
        self.new_display: int | None = display
        self.environ: MutableMapping[str, str] = (
            environ if environ is not None else os.environ
        )
        if set_xdg_session_type:
            os.environ["XDG_SESSION_TYPE"] = "x11"
            self.environ["XDG_SESSION_TYPE"] = "x11"
        if not self._xvfb_exists():
            raise FileNotFoundError(
                "Could not find Xvfb. Please install it and try again"
            )
        self.xvfb_cmd: list[str] = []
        if not extra_args:
            extra_args = []
        self.extra_xvfb_args: list[str] = [
            "-screen",
            "0",
            f"{self.width}x{self.height}x{self.colordepth}",
            *extra_args,
        ]
        for key, value in kwargs.items():
            self.extra_xvfb_args += [f"-{key}", value]
        self.orig_display_var: str | None
        if "DISPLAY" in self.environ:
            self.orig_display_var = self.environ["DISPLAY"]
        else:
            self.orig_display_var = None
        self.proc: subprocess.Popen[bytes] | None = None
        self._lock_display_file: TextIO | None = None

    def __enter__(self) -> Self:
        """Start Xvfb when entering a context."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop Xvfb when exiting a context."""
        self.stop()

    def start(self) -> None:
        """Start Xvfb."""
        if self.proc is not None:
            raise RuntimeError(
                f"Xvfb is already running (PID: {self.proc.pid})",
            )
        if not os.access(self._tempdir, os.W_OK):
            raise RuntimeError(
                f"Could not access writable temp directory: {self._tempdir}"
            )
        if self.new_display is not None:
            if not self._get_lock_for_display(self.new_display):
                raise RuntimeError(f"Could not lock display: {self.new_display}")
        else:
            self.new_display = self._get_next_unused_display()
        display_var = f":{self.new_display}"
        self.xvfb_cmd = ["Xvfb", display_var, *self.extra_xvfb_args]
        try:
            self.proc = subprocess.Popen(
                self.xvfb_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                env=dict(self.environ),
            )
        except Exception:
            self._cleanup_lock_file()
            raise
        start = time.monotonic()
        while not self._local_display_exists(self.new_display):
            ret_code = self.proc.poll()
            if ret_code is not None:
                self.stop()
                raise RuntimeError(f"Xvfb display did not open: {self.xvfb_cmd}")
            time.sleep(1e-3)
            elapsed = time.monotonic() - start
            if self._timeout is not None and elapsed > self._timeout:
                self.stop()
                raise RuntimeError(f"Xvfb display did not open: {self.xvfb_cmd}")
        ret_code = self.proc.poll()
        if ret_code is None:
            self._set_display(display_var)
        else:
            self._cleanup_lock_file()
            raise RuntimeError(f"Xvfb did not start ({ret_code}): {self.xvfb_cmd}")

    def stop(self) -> None:
        """Stop Xvfb and clean up its resources.

        Terminate the process, escalating to kill if it does not exit within the
        timeout. If the process has already exited, termination is treated as
        successful. If `self._timeout` is set, wait up to that duration for termination
        and, if necessary, an additional duration of the same length after killing the
        process. If `self._timeout` is `None`, wait indefinitely for the process to
        exit and be reaped.
        """
        if self.proc is None:
            return
        try:
            if self.orig_display_var is None:
                self.environ.pop("DISPLAY", None)
            else:
                self._set_display(self.orig_display_var)
            with suppress(ProcessLookupError):
                self.proc.terminate()
            try:
                self.proc.wait(self._timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(self._timeout)
        finally:
            self.proc = None
            self._cleanup_lock_file()

    def _xvfb_exists(self) -> bool:
        """Check that Xvfb is available on PATH and is executable."""
        return shutil.which("Xvfb") is not None

    def _cleanup_lock_file(self) -> None:
        """Delete lock files when stopping.

        This gets called if the process exits safely with Xvfb.stop(),
        whether called explicitly, or by __exit__.

        If you are ending up with /tmp/X123-lock files when Xvfb is not
        running, then Xvfb is not exiting cleanly. Always either call
        Xvfb.stop() in a finally block, or use Xvfb as a context manager
        to ensure lock files are purged.
        """
        if self._lock_display_file is None:
            return
        self._lock_display_file.close()
        with suppress(OSError):
            Path(self._lock_display_file.name).unlink()

    def _get_lock_for_display(self, display: int) -> bool:
        """Attempt to acquire an exclusive lock for a display.

        In order to ensure multi-process safety, this method attempts
        to acquire an exclusive lock on a temporary file whose name
        contains the display number for Xvfb.
        """
        tempfile_path = Path(self._tempdir, f".X{display}-lock")
        try:
            lock_file = tempfile_path.open("w")
        except PermissionError:
            return False
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            return False
        else:
            self._lock_display_file = lock_file
            return True

    def _get_next_unused_display(self) -> int:
        """Randomly choose a display number and try to acquire a lock for it.

        If the lock could be acquired, return the display number, otherwise
        choose a new one.
        """
        while True:
            rand = randint(1, self.__class__.MAX_DISPLAY)
            if self._get_lock_for_display(rand):
                return rand

    def _local_display_exists(self, display: int) -> bool:
        """Check whether the local X11 socket exists for a display."""
        tempdir = "/tmp"
        # We need read access to the real system temp directory
        if not os.access(tempdir, os.R_OK):
            raise RuntimeError(f"Could not access {tempdir} directory: {self._tempdir}")
        return Path(tempdir, ".X11-unix", f"X{display}").exists()

    def _set_display(self, display_var: str) -> None:
        """Set the `DISPLAY` environment variable."""
        self.environ["DISPLAY"] = display_var
