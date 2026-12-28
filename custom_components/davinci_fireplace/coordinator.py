"""Coordinator for DaVinci Fireplace integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    BACKOFF_BASE,
    BACKOFF_MAX,
    COMMAND_DELAY,
    DOMAIN,
    FLAME_ON_WAIT,
    GET_RETRY_DELAYS,
    REFRESH_PROPERTIES,
    RESPONSE_TIMEOUT,
    SET_WAIT,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


_POWER = {"LED": "led_on", "LAMP": "lamp_on", "HEATFAN": "fan_on", "FLAME": "flame_on"}
_LEVEL = {"LAMPLEVEL": ("lamp_level", "LAMP"), "HEATFANSPEED": ("fan_speed", "HEATFAN")}
_PROPERTIES = "|".join((*REFRESH_PROPERTIES, "LEDBRIGHTNESS"))
# Keep recognizable protocol lines as received. Unexpected payloads may contain adapter settings.
_CHANNEL = r"RED: +[0-9]{1,3} +GREEN: +[0-9]{1,3} +BLUE: +[0-9]{1,3} +WHITE: +[0-9]{1,3}"
_WIRE_VALUE = rf"(?:ON|OFF|[0-9]{{1,3}}|{_CHANNEL})"
_WIRE_LINE = re.compile(
    rf"(?:OK|ERROR|{_WIRE_VALUE}|GET (?:{_PROPERTIES})|"
    rf"SET (?:{_PROPERTIES}) (?:ON|OFF|[0-9]{{1,3}}(?:,[0-9]{{1,3}}){{0,3}})|"
    rf"HEY (?:{_PROPERTIES}) {_WIRE_VALUE})"
)


class DaVinciEntityMixin:
    """Mixin providing common functionality for DaVinci entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    coordinator: "DaVinciCoordinator"  # Set by subclass __init__

    async def async_added_to_hass(self) -> None:
        """Register callback when entity is added."""
        self.coordinator.register_callback(self.async_write_ha_state)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister callback when entity is removed."""
        self.coordinator.unregister_callback(self.async_write_ha_state)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info to link entity to device."""
        return self.coordinator.device_info

    @property
    def available(self) -> bool:
        """Return True if entity is available (connected to fireplace)."""
        return self.coordinator.state.connected


@dataclass
class FireplaceState:
    """State of the DaVinci fireplace.

    All levels use Home Assistant scales (0-100 or 0-255), not the fireplace's
    native 0-10 scale. Conversion happens in the coordinator and entities.

    Attributes:
        lamp_on: Whether the lamp is powered on.
        lamp_level: Lamp brightness 0-100 (fireplace uses 0-10 internally).
        led_on: Whether the LED is powered on.
        led_rgbw: LED color as (red, green, blue, white), each 0-255.
        flame_on: Whether the flame is on.
        fan_on: Whether the heat fan is powered on.
        fan_speed: Fan speed 0-100 (fireplace uses 0-10 internally).
        connected: Whether we have an active Telnet connection.
    """

    lamp_on: bool = False
    lamp_level: int = 0
    led_on: bool = False
    led_rgbw: tuple[int, int, int, int] = field(default_factory=lambda: (0, 0, 0, 0))
    flame_on: bool = False
    fan_on: bool = False
    fan_speed: int = 0
    connected: bool = False


class DaVinciCoordinator:
    """Coordinator for DaVinci Fireplace Telnet connection.

    This coordinator manages the persistent Telnet connection to the fireplace
    and provides a push-based update model. It does NOT use Home Assistant's
    DataUpdateCoordinator because the fireplace sends unsolicited "HEY" messages
    when state changes (e.g., via physical controls or remote).

    Architecture:
        Two concurrent asyncio tasks run continuously:
        1. _connection_loop: Maintains Telnet connection with auto-reconnect,
           then reads the stream (HEY pushes update state; other lines are
           validated against the single in-flight command).
        2. _periodic_refresh_loop: Polls all properties at the configured interval.

    Request/Response:
        The protocol is synchronous: one command is in flight at a time (guarded
        by a lock). The next matching reply completes it. On timeout, reconnect
        before sending another command. See _request().

    Push Updates:
        The fireplace sends "HEY <property> <value>" messages when state changes.
        These are parsed and trigger immediate state updates via callbacks.

    Entity Integration:
        Entities register callbacks via register_callback() to receive state
        updates. When state changes, all callbacks are invoked, causing entities
        to call async_write_ha_state() and update the UI.

    Protocol Notes:
        - Line terminator is CR (\\r), not LF
        - See PROTOCOL.md for full protocol documentation
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        scan_interval: int,
        entry_id: str,
    ) -> None:
        """Initialize the coordinator."""
        self._hass = hass
        self._host = host
        self._port = port
        self._scan_interval = scan_interval
        self._entry_id = entry_id

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._session_ready = asyncio.Event()
        self._flame_wish = 0
        self._flame_off_wish = 0
        self._flame_off_idle = asyncio.Event()
        self._flame_off_idle.set()
        self._get_failures: dict[str, tuple[int, float]] = {}
        self._get_retries: dict[str, asyncio.TimerHandle] = {}
        self._command_lock = asyncio.Lock()  # one command in flight at a time
        self._response: asyncio.Future[str | None] | None = None
        self._response_writer: asyncio.StreamWriter | None = None
        self._waiting_for: str | None = None
        self._power_checks: set[str] = set()
        self._power_conflicts: set[str] = set()
        self._wire: deque[dict[str, str]] = deque(maxlen=60)
        self._running: bool = False
        self._callbacks: set[Callable[[], None]] = set()
        self._connection_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._reconnect_attempts: int = 0
        self._last_error: str | None = None
        self._scheduled_refresh: asyncio.TimerHandle | None = None

        self.state = FireplaceState()

        _LOGGER.debug(
            "Coordinator initialized for %s:%s (scan_interval=%ds)",
            host,
            port,
            scan_interval,
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for entity registry."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry_id)},
            name="DaVinci Fireplace",
            manufacturer="Travis Industries",
            model="DaVinci Custom Fireplace",
        )

    @property
    def reconnect_attempts(self) -> int:
        """Return number of reconnection attempts."""
        return self._reconnect_attempts

    @property
    def last_error(self) -> str | None:
        """Return last error message."""
        return self._last_error

    @property
    def entry_id(self) -> str:
        """Return the config entry ID."""
        return self._entry_id

    def wire_history(self) -> list[dict[str, str]]:
        """Return the recent sanitized transport frames in chronological order."""
        return [line.copy() for line in self._wire]

    def _record_line(self, direction: str, line: str) -> None:
        self._wire.append({
            "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "direction": direction,
            "line": line if _WIRE_LINE.fullmatch(line) else "<redacted>",
        })

    def register_callback(self, callback: Callable[[], None]) -> None:
        """Register callback to be called on state updates."""
        self._callbacks.add(callback)

    def unregister_callback(self, callback: Callable[[], None]) -> None:
        """Unregister a callback."""
        self._callbacks.discard(callback)

    def _notify_state_update(self) -> None:
        """Notify all registered callbacks of state change."""
        # Iterate over a copy in case a callback modifies the set
        for callback in list(self._callbacks):
            try:
                callback()
            except Exception:
                _LOGGER.exception("Exception in state update callback")

    def update_scan_interval(self, scan_interval: int) -> None:
        """Update the scan interval."""
        self._scan_interval = scan_interval

    async def async_start(self) -> None:
        """Start the coordinator (called from async_setup_entry)."""
        _LOGGER.debug("Starting coordinator tasks for %s:%s", self._host, self._port)
        self._running = True
        self._connection_task = asyncio.create_task(self._connection_loop())
        self._refresh_task = asyncio.create_task(self._periodic_refresh_loop())

    async def async_stop(self) -> None:
        """Stop the coordinator with proper cleanup (called from async_unload_entry)."""
        self._running = False
        self._session_ready.set()  # wake waiting SETs so they can exit
        self._flame_off_idle.set()
        for retry in self._get_retries.values():
            retry.cancel()
        self._get_retries.clear()

        # Cancel scheduled refresh callback
        if self._scheduled_refresh:
            self._scheduled_refresh.cancel()
            self._scheduled_refresh = None

        # Cancel all tasks
        for task in (self._connection_task, self._refresh_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        # Close writer if open
        if self._writer and not self._writer.is_closing():
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()

        # Clear callbacks to prevent memory leaks
        self._callbacks.clear()

        _LOGGER.debug("Coordinator stopped cleanly")

    async def _connection_loop(self) -> None:
        """Main connection loop with exponential backoff."""
        while self._running:
            try:
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_connection(self._host, self._port),
                    timeout=10.0,
                )
                self.state.connected = True
                self._session_ready.set()
                self._reconnect_attempts = 0
                self._last_error = None
                _LOGGER.info("Connected to Telnet interface at %s:%s", self._host, self._port)
                self._notify_state_update()

                # Refresh 10s after connection to allow fireplace to stabilize
                _LOGGER.debug("Scheduling initial state refresh in 10s")
                self._scheduled_refresh = self._hass.loop.call_later(
                    10.0, lambda: asyncio.create_task(self.async_refresh())
                )

                await self._run_session()

                # Session ended - cancel scheduled refresh (prevents stale callback on reconnect)
                if self._scheduled_refresh:
                    self._scheduled_refresh.cancel()
                    self._scheduled_refresh = None

                self._session_ready.clear()
                if self.state.connected:
                    self.state.connected = False
                    self._notify_state_update()

                # Session ended - close writer before reconnecting
                if self._writer and not self._writer.is_closing():
                    self._writer.close()
                    with contextlib.suppress(Exception):
                        await self._writer.wait_closed()

            except (ConnectionError, asyncio.TimeoutError, OSError) as ex:
                self._session_ready.clear()
                self.state.connected = False
                self._last_error = str(ex)
                # Exponential backoff - see PROTOCOL.md "Reconnection Strategy"
                delay = min(BACKOFF_BASE * (2 ** self._reconnect_attempts), BACKOFF_MAX)
                self._reconnect_attempts += 1
                _LOGGER.warning(
                    "Connection failed (attempt %d): %s. Retry in %ds",
                    self._reconnect_attempts,
                    ex,
                    delay,
                )
                self._notify_state_update()
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                _LOGGER.exception("Unexpected error in connection loop: %s", ex)
                self._last_error = str(ex)
                await asyncio.sleep(BACKOFF_BASE)

    async def _run_session(self) -> None:
        """Run a connected session, reading responses."""
        writer = self._writer
        try:
            await self._read_responses()
        finally:
            if writer is self._writer:
                self._session_ready.clear()
            if writer is self._response_writer and self._response is not None and not self._response.done():
                self._response.set_result(None)

    async def _read_responses(self) -> None:
        """Read and parse responses from fireplace."""
        reader, writer = self._reader, self._writer
        while self._running and reader and writer and not writer.is_closing():
            try:
                # NOTE: Fireplace uses CR (\r) as line terminator, not LF
                line = await asyncio.wait_for(
                    reader.readuntil(b"\r"),
                    timeout=30.0,
                )
            except asyncio.TimeoutError:
                continue  # Keep connection alive
            except asyncio.IncompleteReadError:
                _LOGGER.warning("Connection closed by remote")
                break  # Exit loop, trigger reconnect
            except asyncio.CancelledError:
                raise  # Allow clean shutdown
            except Exception as ex:
                _LOGGER.exception("Unexpected error reading: %s", ex)
                break  # Exit loop, trigger reconnect

            raw = line.decode(errors="replace").removesuffix("\r")
            self._record_line("rx", raw)
            if writer.is_closing() or writer is not self._writer:
                break  # discard buffered replies from an expired session
            line_str = raw.strip()
            if not line_str:
                continue

            if line_str.startswith("HEY "):
                # Unsolicited push: "HEY <property> <value>"
                self._handle_hey_message(line_str[4:])
            elif writer is self._response_writer and self._response is not None and not self._response.done():
                if self._matches_response(line_str):
                    self._response.set_result(line_str)
                    if self._waiting_for is not None and line_str != "ERROR":
                        # Apply before reading a newer push, without waiting for command pacing.
                        self._handle_get_response(self._waiting_for, line_str)
            else:
                _LOGGER.debug("Ignoring unsolicited message: %s", line_str)

    def _handle_hey_message(self, message: str) -> None:
        """Handle unsolicited HEY message from fireplace."""
        # Format: "<property> <value>" - split on first space
        parts = message.split(" ", 1)
        if len(parts) == 2:
            _LOGGER.debug("Received push update: HEY %s", message)
            self._apply_response(parts[0], parts[1], pushed=True)
        else:
            _LOGGER.debug("Malformed HEY message: %s", message)

    def _matches_response(self, value: str) -> bool:
        if value == "ERROR":
            return True
        if self._waiting_for is None:
            return value == "OK"
        try:
            self._decode_value(self._waiting_for, value)
        except ValueError:
            return False
        return True

    def _decode_value(self, prop: str, value: str) -> bool | int | tuple[int, int, int, int] | None:
        if prop in _POWER and value in ("ON", "OFF"):
            return value == "ON"
        if prop in _LEVEL and re.fullmatch(r"[0-9]{1,2}", value) and int(value) <= 10:
            return int(value) * 10
        if prop == "LEDCOLOR":
            return None if value == "OFF" else self._parse_ledcolor(value)
        raise ValueError(f"Invalid {prop} response")

    def _handle_get_response(self, property_name: str, value: str) -> None:
        """Apply a reply to the specific GET property."""
        self._apply_response(property_name, value)

    def _apply_response(self, prop: str, value: str, *, pushed: bool = False) -> None:
        if prop == "LEDBRIGHTNESS":
            return  # RGBW values already carry brightness
        try:
            decoded = self._decode_value(prop, value)
        except ValueError:
            return  # Leave the last confirmed values intact.

        self._reset_get_retry(prop)
        if prop in _POWER:
            setattr(self.state, _POWER[prop], decoded)
            self._power_conflicts.discard(prop)
        else:
            if prop == "LEDCOLOR":
                # OFF means no displayed color. Preserve the last color; a zero tuple
                # is a color setting and does not switch off LED power.
                if decoded is not None:
                    self.state.led_rgbw = decoded
                power, output = "LED", decoded is not None and any(decoded)
            else:
                attribute, power = _LEVEL[prop]
                setattr(self.state, attribute, decoded)
                output = bool(decoded)
            if pushed and output != getattr(self.state, _POWER[power]):
                self._check_power(power)
        self._notify_state_update()

    def _check_power(self, prop: str) -> None:
        """Coalesce conflicts up to the next explicit power report."""
        self._power_conflicts.add(prop)
        if prop in self._power_checks:
            return
        self._power_checks.add(prop)

        async def refresh() -> None:
            try:
                while prop in self._power_conflicts:
                    self._power_conflicts.discard(prop)
                    await self.async_refresh_property(prop)
            finally:
                self._power_checks.discard(prop)

        self._hass.async_create_background_task(refresh(), name=f"{DOMAIN}_power_check")

    def _parse_ledcolor(self, value: str) -> tuple[int, int, int, int]:
        """Parse LEDCOLOR response: 'RED: 255 GREEN: 128 BLUE: 0 WHITE: 50'."""
        pattern = r"RED:\s*(\d+)\s+GREEN:\s*(\d+)\s+BLUE:\s*(\d+)\s+WHITE:\s*(\d+)"
        match = re.fullmatch(pattern, value)
        if not match:
            raise ValueError(f"Invalid LEDCOLOR format: {value}")
        r, g, b, w = (int(x) for x in match.groups())
        if max(r, g, b, w) > 255:
            raise ValueError("LEDCOLOR channel out of range")
        return (r, g, b, w)

    def _eligible(self, cmd: str, deadline: float | None, wish: int | None) -> bool:
        latest_wish = self._flame_off_wish if cmd == "SET FLAME OFF" else self._flame_wish
        return (self._running and (wish is None or wish == latest_wish)
                and (deadline is None or asyncio.get_running_loop().time() < deadline))

    def _reset_get_retry(self, prop: str) -> None:
        self._get_failures.pop(prop, None)
        if retry := self._get_retries.pop(prop, None):
            retry.cancel()

    def _defer_get(self, prop: str) -> None:
        misses = min(self._get_failures.get(prop, (0, 0))[0] + 1, len(GET_RETRY_DELAYS))
        loop = self._hass.loop
        retry_at = loop.time() + GET_RETRY_DELAYS[misses - 1]
        self._reset_get_retry(prop)
        retry_state = (misses, retry_at)
        self._get_failures[prop] = retry_state

        def retry() -> None:
            if self._get_failures.get(prop) is not retry_state:
                return
            if loop.time() < retry_at:
                # call_at may fire up to one clock tick early.
                self._get_retries[prop] = loop.call_at(retry_at, retry)
                return
            self._get_retries.pop(prop, None)
            if self._running and self._session_ready.is_set():
                self._hass.async_create_background_task(
                    self._request(f"GET {prop}", expected_retry=retry_state), name=f"{DOMAIN}_get_retry"
                )
            # When disconnected, the normal reconnect refresh asks due properties.

        self._get_retries[prop] = loop.call_at(retry_at, retry)

    async def _request(self, cmd: str, *, deadline: float | None = None,
                       wish: int | None = None,
                       expected_retry: tuple[int, float] | None = None) -> tuple[bool, str | None]:
        """Return whether a write was attempted and the validated reply, if any."""
        async with self._command_lock:
            writer = self._writer
            if not self._eligible(cmd, deadline, wish):
                return False, None
            if writer is None or writer.is_closing():
                self._session_ready.clear()
                return False, None
            prop = cmd[4:] if cmd.startswith("GET ") else None
            if prop:
                retry_state = self._get_failures.get(prop)
                if expected_retry is not None and retry_state is not expected_retry:
                    return False, None
                if retry_state is not None and retry_state[1] > self._hass.loop.time():
                    return False, None
            self._waiting_for = prop
            self._response_writer = writer
            self._response = asyncio.get_running_loop().create_future()
            attempted = False
            try:
                async with asyncio.timeout(RESPONSE_TIMEOUT):
                    attempted = True
                    self._record_line("tx", cmd)
                    writer.write(f"{cmd}\r".encode())
                    await writer.drain()
                    response = await self._response
            except (asyncio.TimeoutError, ConnectionError, OSError) as ex:
                _LOGGER.debug("Request failed for %r: %s", cmd, type(ex).__name__)
                if writer is self._writer:
                    self._session_ready.clear()
                writer.close()
                response = None
            except asyncio.CancelledError:
                # A reply to this abandoned request cannot belong to the next one.
                if writer is self._writer:
                    self._session_ready.clear()
                writer.close()
                raise
            finally:
                self._response = None
                self._response_writer = None
                self._waiting_for = None
            if self._running and prop and response in (None, "ERROR"):
                self._defer_get(prop)
            await asyncio.sleep(COMMAND_DELAY)
            return attempted, response

    async def send_command(self, cmd: str, deadline: float | None, wish: int | None) -> tuple[bool, bool]:
        """Return whether the SET was attempted and acknowledged. Retry unconfirmed flame Off."""
        persistent_off = cmd == "SET FLAME OFF"
        while self._eligible(cmd, deadline, wish):
            wait = SET_WAIT if deadline is None else max(0, deadline - asyncio.get_running_loop().time())
            try:
                if cmd == "SET FLAME ON":
                    # An expired On cannot erase an earlier Off that still needs delivery.
                    await asyncio.wait_for(self._flame_off_idle.wait(), wait)
                    wait = max(0, deadline - asyncio.get_running_loop().time())
                await asyncio.wait_for(self._session_ready.wait(), wait)
            except asyncio.TimeoutError:
                if deadline is not None:
                    break
                continue
            attempted, reply = await self._request(cmd, deadline=deadline, wish=wish)
            if reply == "ERROR":
                _LOGGER.warning("Fireplace returned ERROR for command: %s", cmd)
                return False, False
            if attempted and (reply is not None or not persistent_off):
                return True, reply == "OK"
        if self._running and (wish is None or wish == self._flame_wish):
            _LOGGER.warning("Fireplace command expired waiting for a session: %s", cmd)
        return False, False

    async def async_refresh(self) -> None:
        """Refresh all properties from the fireplace."""
        await self.async_refresh_property(*REFRESH_PROPERTIES)

    async def async_refresh_property(self, *props: str) -> None:
        """Query properties and apply each authoritative response to state.

        Args:
            *props: Property names to refresh. Valid values:
                LAMP, LAMPLEVEL, LED, LEDCOLOR, FLAME, HEATFAN, HEATFANSPEED
        """
        for prop in props:
            await self._request(f"GET {prop}")

    def set_and_refresh(self, *commands: str, refresh: tuple[str, ...] = ()) -> None:
        """Run SET command(s) then read back `refresh`, in the background.

        Lets entity service calls return immediately. The work runs as one
        tracked task, with each command serialized through _request.
        """

        wish = None
        wait = SET_WAIT
        if commands in (("SET FLAME ON",), ("SET FLAME OFF",)):
            self._flame_wish += 1
            wish = self._flame_wish
            if commands == ("SET FLAME OFF",):
                self._flame_off_wish = wish
                self._flame_off_idle.clear()
                wait = None
            else:
                wait = FLAME_ON_WAIT
        deadline = None if wait is None else asyncio.get_running_loop().time() + wait

        async def _run() -> None:
            for cmd in commands:
                sent, acknowledged = await self.send_command(cmd, deadline, wish)
                if cmd == "SET FLAME OFF" and wish == self._flame_off_wish:
                    self._flame_off_idle.set()
                if not sent:
                    return
                if acknowledged:
                    # Only a successful SET earns an immediate read of a deferred property.
                    self._reset_get_retry(cmd.split()[1])
            if refresh:
                await self.async_refresh_property(*refresh)

        self._hass.async_create_background_task(_run(), name=f"{DOMAIN}_action")

    async def _periodic_refresh_loop(self) -> None:
        """Periodically refresh state from fireplace."""
        while self._running:
            try:
                await asyncio.sleep(self._scan_interval)
                if self.state.connected:
                    _LOGGER.debug(
                        "Starting periodic refresh (interval=%ds)", self._scan_interval
                    )
                    await self.async_refresh()
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                _LOGGER.exception("Error in periodic refresh: %s", ex)
