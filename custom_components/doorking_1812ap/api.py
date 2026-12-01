"""Sample API Client."""

from __future__ import annotations

import asyncio
import socket
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .const import LOGGER

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class Doorking1812APApiClientError(Exception):
    """Exception to indicate a general API error."""


class Doorking1812APApiClientCommunicationError(
    Doorking1812APApiClientError,
):
    """Exception to indicate a communication error."""


class Doorking1812APCommandNotAppliedError(Doorking1812APApiClientError):
    """Command was written but the controller never read it back."""


UNEXPECTED_DATA_ERROR = "Unexpected data received: {}"

CONNECT_TIMEOUT = 3.0


@dataclass(frozen=True)
class ActuationPolicy:
    """Bounds for verified open/close commands."""

    attempts: int = 3
    reads_per_attempt: int = 3
    first_read_delay: float = 0.8
    read_delay: float = 1.5
    deadline: float = 20.0


DEFAULT_POLICY = ActuationPolicy()


class _MonotonicClock:
    """Wall clock used by the verification loop."""

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    def now(self) -> float:
        return time.monotonic()


_CLOCK = _MonotonicClock()


def _raise_unexpected_data_error(data: bytes) -> None:
    """Raise a ValueError for unexpected data."""
    error_message = UNEXPECTED_DATA_ERROR.format(data)
    raise ValueError(error_message)


async def _verify_actuation(
    *,
    send: Callable[[], Awaitable[None]],
    read: Callable[[], Awaitable[bool | None]],
    target: bool,
    policy: ActuationPolicy = DEFAULT_POLICY,
    clock: _MonotonicClock = _CLOCK,
) -> None:
    """
    Send a command until the controller's own readback reports the target.

    The module occasionally accepts a connection, acknowledges the bytes and
    never acts on them, so actuation is defined by readback, never by a
    completed write. A resend happens only while the readback disagrees with
    the target: under hold-flag semantics that re-asserts the flag instead of
    retriggering the motor. If Doorking firmware ever toggles per command
    instead of holding, this loop becomes unsafe.
    """
    label = "open" if target else "closed"
    deadline = clock.now() + policy.deadline
    attempts_used = 0
    for attempt in range(1, policy.attempts + 1):
        if clock.now() >= deadline:
            break
        attempts_used = attempt
        await send()
        await clock.sleep(policy.first_read_delay)
        for read_no in range(policy.reads_per_attempt):
            if read_no:
                await clock.sleep(policy.read_delay)
            if await read() is target:
                if attempt > 1:
                    LOGGER.info("gate read %s only after resend", label)
                return
            LOGGER.warning(
                "gate still not reporting %s after send attempt %s of %s",
                label,
                attempt,
                policy.attempts,
            )
    msg = f"gate never confirmed {label} after {attempts_used} attempts"
    raise Doorking1812APCommandNotAppliedError(msg)


class Doorking1812APApiClient:
    """Sample API Client."""

    PORT = 1030

    def __init__(
        self,
        ip_address: str,
    ) -> None:
        """Sample API Client."""
        self._ip_address = ip_address
        self._command_lock = asyncio.Lock()

    async def connect_to_server(
        self,
        *,
        retries: int = 5,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to the Doorking 1812AP."""
        delay = 1
        for attempt in range(1, retries + 1):
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self._ip_address, self.PORT),
                    CONNECT_TIMEOUT,
                )
            except (TimeoutError, OSError, socket.gaierror) as e:
                LOGGER.debug(f"Attempt {attempt} failed: {e}")
                if attempt < retries:
                    LOGGER.debug(f"Retrying in {delay} seconds...")
                    await asyncio.sleep(delay)
                else:
                    LOGGER.debug("All retries failed.")
                    msg = f"Timeout connecting to server - {e}"
                    raise Doorking1812APApiClientCommunicationError(
                        msg,
                    ) from e
            else:
                LOGGER.debug(
                    f"Connected to {self._ip_address}:{self.PORT} on attempt {attempt}"
                )
                return reader, writer
        raise Exception  # noqa: TRY002, unreachable

    async def async_get_data(self, *, retries: int = 5) -> Any:
        """Get open status from gate controller."""
        try:
            LOGGER.debug("getting state")
            state = {}
            reader, writer = await self.connect_to_server(retries=retries)
            # This byte sequence requests status
            message = b"\x01\x10\x03"
            writer.write(message)
            await writer.drain()

            # Read 7 bytes of data from the server
            data = await reader.readexactly(7)

            writer.close()
            await writer.wait_closed()

            if data == b"\x10\x10\x07\x80\x00\x80\x00":
                LOGGER.debug("gate is open")
                state["open"] = True
                return state

            if data == b"\x10\x10\x07\x00\x00\x00\x00":
                state["open"] = False
                LOGGER.debug("gate is closed")
                return state

            LOGGER.debug("gate is unknown")
            _raise_unexpected_data_error(data)

        except Doorking1812APApiClientCommunicationError:
            raise
        except Exception as exception:  # pylint: disable=broad-except
            msg = f"Something really wrong happened! - {exception}"
            raise Doorking1812APApiClientError(
                msg,
            ) from exception

    async def async_set_open(
        self,
        *,
        is_open: bool,
        policy: ActuationPolicy = DEFAULT_POLICY,
    ) -> None:
        """
        Move the gate hold flag to the target, verified by status readback.

        Commands are sent on fresh connections; the readback loop is the
        retry mechanism. One actuation runs at a time per device so rapid
        calls cannot interleave sends and leave an arbitrary final flag.
        """
        message = b"\x01\x11\x05\x01\x80" if is_open else b"\x01\x11\x05\x00\x80"

        async def _send() -> None:
            try:
                _, writer = await self.connect_to_server(retries=1)
                LOGGER.debug("set gate open/close: %s", not is_open)
                writer.write(message)
                await writer.drain()
                writer.close()
                await writer.wait_closed()
            except Doorking1812APApiClientCommunicationError:
                raise
            except Exception as exception:  # pylint: disable=broad-except
                msg = f"Something really wrong happened! - {exception}"
                raise Doorking1812APApiClientError(
                    msg,
                ) from exception

        async def _read() -> bool | None:
            try:
                data = await self.async_get_data(retries=1)
            except Doorking1812APApiClientError:
                return None
            value = data.get("open")
            return value if isinstance(value, bool) else None

        async with self._command_lock:
            await _verify_actuation(
                send=_send,
                read=_read,
                target=is_open,
                policy=policy,
            )
