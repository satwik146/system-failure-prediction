"""Subprocess execution helpers.

Two rules drive this module:

1. `smartctl` exit codes are a bitmask, not a success/failure boolean. Bit 3
   ("some prefail attribute is below threshold") is a *finding*, not an error;
   treating any non-zero exit as failure throws away the most valuable signal
   the tool produces. Only bits 0-1 mean "we could not talk to the device".

2. `ipmitool` over the local KCS interface is slow (~0.5-3s) and the interface
   is effectively single-threaded. Concurrent invocations serialise at best and
   return garbage at worst, so callers must serialise them with `ipmi_lock`.
"""

from __future__ import annotations

import asyncio
import logging
import shutil

log = logging.getLogger(__name__)

# Serialises every ipmitool invocation process-wide. KCS cannot be shared.
ipmi_lock = asyncio.Lock()

# smartctl exit bitmask (see smartctl(8) RETURN VALUES)
SMART_CMDLINE_ERROR = 0x01  # bit 0: usage/CLI error
SMART_DEVICE_OPEN_ERROR = 0x02  # bit 1: could not open device
SMART_HEALTH_FAILED = 0x08  # bit 3: SMART says disk failing
SMART_PREFAIL_BELOW = 0x10  # bit 4: prefail attr below threshold
SMART_PREFAIL_PAST = 0x20  # bit 5: attr was below threshold in the past
SMART_FATAL = SMART_CMDLINE_ERROR | SMART_DEVICE_OPEN_ERROR


class CommandError(RuntimeError):
    def __init__(self, argv: list[str], rc: int, stderr: str) -> None:
        super().__init__(f"{argv[0]} exited {rc}: {stderr.strip()[:300]}")
        self.argv = argv
        self.rc = rc
        self.stderr = stderr


class CommandTimeout(RuntimeError):
    pass


async def run(
    argv: list[str],
    timeout: float,
    ok_codes: tuple[int, ...] = (0,),
    mask_ok: int | None = None,
) -> tuple[int, str, str]:
    """Run a command with a hard timeout. Returns (rc, stdout, stderr).

    Args:
        ok_codes: exit codes accepted verbatim.
        mask_ok: if set, an exit code is accepted when `rc & mask_ok == 0`.
            Used for smartctl, where informational bits must not raise.

    Raises:
        CommandTimeout: the process exceeded `timeout` and was killed.
        CommandError: the exit code was not acceptable.
    """
    log.debug("exec: %s", " ".join(argv))
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise CommandError(argv, 127, f"not found: {exc}") from exc

    try:
        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        # A wedged ipmitool will ignore SIGTERM; escalate rather than leak it.
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 3.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        raise CommandTimeout(f"{argv[0]} timed out after {timeout}s") from None

    rc = proc.returncode or 0
    out = raw_out.decode("utf-8", "replace")
    err = raw_err.decode("utf-8", "replace")

    acceptable = rc in ok_codes or (mask_ok is not None and not rc & mask_ok)
    if not acceptable:
        raise CommandError(argv, rc, err)
    return rc, out, err


def which(candidate: str) -> str | None:
    """Resolve a tool path, falling back to PATH lookup by basename."""
    from pathlib import Path

    if Path(candidate).is_file():
        return candidate
    return shutil.which(Path(candidate).name)
