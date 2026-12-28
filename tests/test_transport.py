"""Exercise the real CR-framed request and push reader using in-memory streams."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.davinci_fireplace import coordinator as transport
from custom_components.davinci_fireplace.const import DOMAIN
from custom_components.davinci_fireplace.diagnostics import async_get_config_entry_diagnostics
from custom_components.davinci_fireplace.light import DaVinciLEDLight
from custom_components.davinci_fireplace.switch import DaVinciFlameSwitch

COLOR = "RED: 30 GREEN: 0 BLUE: 0 WHITE: 0"


@pytest.fixture(autouse=True)
async def stop_coordinator(coordinator):
    yield
    await coordinator.async_stop()


class FakeTransport:
    def __init__(self, replies):
        self.reader = asyncio.StreamReader()
        self.writes = []
        self.replies = iter(replies)
        self.closed = False
        self.closed_event = asyncio.Event()

    def write(self, data):
        self.writes.append(data)
        for line in next(self.replies):
            self.reader.feed_data(line.encode() + b"\r")

    async def drain(self):
        pass

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True
        self.closed_event.set()


@asynccontextmanager
async def connect(coordinator, monkeypatch, replies, *, clock=None):
    fake = FakeTransport(replies)
    background = []
    monkeypatch.setattr(transport, "COMMAND_DELAY", 0)
    monkeypatch.setattr(transport, "RESPONSE_TIMEOUT", 0.05)

    def start(coro, *, name):
        background.append(asyncio.create_task(coro, name=name))

    coordinator._hass.async_create_background_task = start
    coordinator._hass.loop = clock if clock is not None else asyncio.get_running_loop()
    coordinator._reader = fake.reader
    coordinator._writer = fake
    coordinator._running = True
    coordinator._session_ready.set()
    listener = asyncio.create_task(coordinator._read_responses())
    try:
        yield fake, background
    finally:
        if coordinator._writer is fake:
            coordinator._session_ready.clear()
        fake.close()
        fake.reader.feed_eof()
        for task in [listener, *background]:
            if not task.done():
                task.cancel()
        await asyncio.gather(listener, *background, return_exceptions=True)


async def test_poll_retained_color_cannot_turn_on_led(coordinator, monkeypatch):
    observed = []
    coordinator.register_callback(lambda: observed.append(coordinator.state.led_on))
    coordinator.state.led_on = True
    async with connect(coordinator, monkeypatch, [["OFF"], [COLOR]]) as (fake, _):
        await coordinator.async_refresh_property("LED", "LEDCOLOR")
    assert fake.writes == [b"GET LED\r", b"GET LEDCOLOR\r"]
    assert observed == [False, False]
    assert coordinator.state.led_rgbw == (30, 0, 0, 0)


@pytest.mark.parametrize(("push", "property_name", "power", "answer"), [
    (f"LEDCOLOR {COLOR}", "LED", "led_on", "OFF"),
    (f"LEDCOLOR {COLOR}", "LED", "led_on", "ON"),
    ("LAMPLEVEL 5", "LAMP", "lamp_on", "ON"),
    ("HEATFANSPEED 4", "HEATFAN", "fan_on", "ON"),
])
async def test_color_level_or_speed_push_requires_power_confirmation(
    coordinator, monkeypatch, push, property_name, power, answer
):
    # A push during a pending read still cannot become that request's answer.
    async with connect(coordinator, monkeypatch, [[f"HEY {push}", f"HEY {push}", "OFF"], [answer]]) as (fake, checks):
        await coordinator.async_refresh_property("FLAME")
        assert len(checks) == 1
        await checks[0]
    assert fake.writes == [b"GET FLAME\r", f"GET {property_name}\r".encode()]
    assert getattr(coordinator.state, power) is (answer == "ON")


@pytest.mark.parametrize("reply", ["OFF", "RED: 0 GREEN: 0 BLUE: 0 WHITE: 0"])
async def test_unlit_color_does_not_set_power_off(coordinator, monkeypatch, reply):
    coordinator.state.led_on = True
    coordinator.state.led_rgbw = (1, 2, 3, 4)
    async with connect(coordinator, monkeypatch, [[reply]]) as (_, checks):
        await coordinator.async_refresh_property("LEDCOLOR")
        assert not checks
    assert coordinator.state.led_on
    assert coordinator.state.led_rgbw == ((1, 2, 3, 4) if reply == "OFF" else (0, 0, 0, 0))


@pytest.mark.parametrize(("prop", "level", "power_attr"), [
    ("LAMP", "LAMPLEVEL", "lamp_on"),
    ("HEATFAN", "HEATFANSPEED", "fan_on"),
])
async def test_nonzero_or_zero_level_is_not_power(coordinator, monkeypatch, prop, level, power_attr):
    observed = []
    coordinator.register_callback(lambda: observed.append(getattr(coordinator.state, power_attr)))
    async with connect(coordinator, monkeypatch, [["OFF"], ["6"], ["ON"], ["0"]]):
        await coordinator.async_refresh_property(prop, level, prop, level)
    assert observed == [False, False, True, True]


async def test_repeated_off_sends_absolute_off_and_reads_power(coordinator, monkeypatch):
    led = DaVinciLEDLight(coordinator)
    async with connect(coordinator, monkeypatch, [["OK"], ["OFF"]] * 2) as (fake, actions):
        for _ in range(2):
            await led.async_turn_off()
            await actions[-1]
    assert fake.writes == [b"SET LED OFF\r", b"GET LED\r"] * 2
    assert led.is_on is False


async def test_wrong_reply_does_not_publish_off(coordinator, monkeypatch):
    coordinator.state.led_on = True
    updates = []
    coordinator.register_callback(lambda: updates.append(coordinator.state.led_on))
    async with connect(coordinator, monkeypatch, [["9", "OK", "ON"]]) as (fake, _):
        await coordinator.async_refresh_property("LED")
    assert fake.writes == [b"GET LED\r"]
    assert updates == [True]


async def test_missing_reply_fences_late_on_until_fresh_connection(coordinator, monkeypatch):
    monkeypatch.setattr(transport, "GET_RETRY_DELAYS", (0,))
    coordinator.state.led_on = True
    updates = []
    coordinator.register_callback(lambda: updates.append(coordinator.state.led_on))
    async with connect(coordinator, monkeypatch, [[]]) as (old, _):
        await coordinator.async_refresh_property("LED")
        assert old.closed
        assert updates == [] and coordinator.state.led_on
        await coordinator.async_refresh_property("LED")
        assert old.writes == [b"GET LED\r"]

        # A belated untagged ON on the old connection cannot satisfy a fresh GET.
        old.reader.feed_data(b"ON\r")
        async with connect(coordinator, monkeypatch, [["OFF"]]) as (fresh, _):
            await coordinator.async_refresh_property("LED")
        assert fresh.writes == [b"GET LED\r"]
        assert updates == [False]
    assert [frame["line"] for frame in coordinator.wire_history()] == ["GET LED", "GET LED", "ON", "OFF"]


async def test_flame_wire_bytes_match_v1_1_0(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    async with connect(coordinator, monkeypatch, [["OK"], ["ON"], ["OK"], ["OFF"]]) as (fake, actions):
        await flame.async_turn_on()
        await actions[-1]
        assert flame.is_on is True
        await flame.async_turn_off()
        await actions[-1]
        assert flame.is_on is False
    assert fake.writes == [b"SET FLAME ON\r", b"GET FLAME\r", b"SET FLAME OFF\r", b"GET FLAME\r"]


async def test_diagnostics_keeps_60_safe_timestamped_lines(coordinator, monkeypatch):
    secret = "private-fixture-value"
    coordinator._last_error = f"Connection failed at example.invalid: {secret}"
    async with connect(coordinator, monkeypatch, [[secret, "OFF"]] * 21) as (_, _tasks):
        for _ in range(21):
            await coordinator.async_refresh_property("LED")
    entry = SimpleNamespace(entry_id=coordinator.entry_id, data={"host": "example.invalid", "token": secret},
                            options={"secret": secret})
    hass = Mock(data={DOMAIN: {entry.entry_id: coordinator}})
    result = await async_get_config_entry_diagnostics(hass, entry)
    lines = result["wire_history"]
    assert len(lines) == 60
    assert [(r["direction"], r["line"]) for r in lines] == [
        ("tx", "GET LED"), ("rx", "<redacted>"), ("rx", "OFF"),
    ] * 20
    times = [datetime.fromisoformat(r["time"]) for r in lines]
    assert all(t.utcoffset().total_seconds() == 0 for t in times)
    assert times == sorted(times)
    assert "example.invalid" not in str(result) and secret not in str(result)


async def test_get_reply_is_applied_before_a_newer_push(coordinator, monkeypatch):
    seen = []
    coordinator.register_callback(lambda: seen.append(coordinator.state.led_on))
    async with connect(coordinator, monkeypatch, [["ON", "HEY LED OFF"]]) as (fake, _):
        # Keep the request task behind pacing until the real reader handles both frames.
        monkeypatch.setattr(transport, "COMMAND_DELAY", 0.01)
        await coordinator.async_refresh_property("LED")
    assert fake.writes == [b"GET LED\r"]
    assert seen == [True, False]
    assert not coordinator.state.led_on


async def test_color_push_after_get_reply_requests_followup(coordinator, monkeypatch):
    replies = [[f"HEY LEDCOLOR {COLOR}", "OFF"], ["OFF", f"HEY LEDCOLOR {COLOR}"], ["ON"]]
    async with connect(coordinator, monkeypatch, replies) as (fake, checks):
        monkeypatch.setattr(transport, "COMMAND_DELAY", 0.01)
        await coordinator.async_refresh_property("FLAME")
        assert not coordinator.state.led_on
        assert len(checks) == 1
        await checks[0]
    assert fake.writes == [b"GET FLAME\r", b"GET LED\r", b"GET LED\r"]
    assert coordinator.state.led_on


async def test_waiting_set_sends_once_after_session_returns(coordinator, monkeypatch):
    led = DaVinciLEDLight(coordinator)
    async with connect(coordinator, monkeypatch, [[]]) as (old, actions):
        await coordinator.async_refresh_property("HEATFAN")
        assert old.closed
        fake_commands = [b"SET LED OFF\r", b"GET LED\r"]
        await led.async_turn_off()
        await asyncio.sleep(0)
        assert not actions[-1].done()
        async with connect(coordinator, monkeypatch, [["OK"], ["OFF"]]) as (fresh, _):
            await actions[-1]
        assert fresh.writes == fake_commands
    assert old.writes == [b"GET HEATFAN\r"]


async def test_flame_off_supersedes_waiting_on(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    async with connect(coordinator, monkeypatch, [[]]) as (old, actions):
        await coordinator.async_refresh_property("HEATFAN")
        await flame.async_turn_on()
        await asyncio.sleep(0)
        assert not actions[-1].done()
        await flame.async_turn_off()
        async with connect(coordinator, monkeypatch, [["OK"], ["OFF"]]) as (fresh, _):
            await asyncio.gather(*actions)
        assert fresh.writes == [b"SET FLAME OFF\r", b"GET FLAME\r"]
    assert old.writes == [b"GET HEATFAN\r"]


async def test_flame_on_expires_without_being_sent_late(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    monkeypatch.setattr(transport, "FLAME_ON_WAIT", 0.02)
    async with connect(coordinator, monkeypatch, [[]]) as (old, actions):
        await coordinator.async_refresh_property("HEATFAN")
        await flame.async_turn_on()
        await actions[-1]
        async with connect(coordinator, monkeypatch, []) as (fresh, _):
            await asyncio.sleep(0)
            assert fresh.writes == []
    assert old.writes == [b"GET HEATFAN\r"]


async def test_flame_off_without_reply_is_repeated_after_reconnect(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    async with connect(coordinator, monkeypatch, [[]]) as (old, actions):
        await flame.async_turn_off()
        await asyncio.wait_for(old.closed_event.wait(), 1)
        assert not actions[-1].done()
        async with connect(coordinator, monkeypatch, [["OK"], ["OFF"]]) as (fresh, _):
            await actions[-1]
        assert fresh.writes == [b"SET FLAME OFF\r", b"GET FLAME\r"]
    assert old.writes == [b"SET FLAME OFF\r"]


async def test_flame_on_without_reply_is_never_repeated(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    async with connect(coordinator, monkeypatch, [[]]) as (old, actions):
        await flame.async_turn_on()
        await actions[-1]
        async with connect(coordinator, monkeypatch, []) as (fresh, _):
            await asyncio.sleep(0)
            assert fresh.writes == []
    assert old.writes == [b"SET FLAME ON\r"]


async def test_flame_off_survives_multiple_waits_and_exits_on_stop(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    monkeypatch.setattr(transport, "SET_WAIT", 0.01)
    async with connect(coordinator, monkeypatch, [[]]) as (old, actions):
        await coordinator.async_refresh_property("HEATFAN")
        await flame.async_turn_off()
        await asyncio.sleep(0.03)
        assert not actions[-1].done()
        await coordinator.async_stop()
        await asyncio.wait_for(actions[-1], 0.1)
    assert old.writes == [b"GET HEATFAN\r"]


class RetryClock:
    def __init__(self):
        self.now = 0
        self.callbacks = []

    def time(self):
        return self.now

    def call_at(self, deadline, callback):
        handle = Mock()
        self.callbacks.append((deadline, callback, handle))
        return handle

    def advance(self, now, *, run=False):
        self.now = now
        if run:
            due = [item for item in self.callbacks if item[0] <= now]
            self.callbacks = [item for item in self.callbacks if item[0] > now]
            for _, callback, handle in due:
                if not handle.cancel.called:
                    callback()


async def test_silent_fan_probe_keeps_retrying_without_starving_flame_off(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    clock = RetryClock()
    async with connect(coordinator, monkeypatch, [[]], clock=clock) as (first, actions):
        await coordinator.async_refresh_property("HEATFAN")
        assert first.closed
        await flame.async_turn_off()
        async with connect(coordinator, monkeypatch, [["OK"], ["OFF"], []], clock=clock) as (second, _):
            await actions[-1]
            clock.advance(29)
            await coordinator.async_refresh_property("HEATFAN")
            assert not second.closed
            clock.advance(30)
            await coordinator.async_refresh_property("HEATFAN")
            assert second.closed
        assert second.writes == [b"SET FLAME OFF\r", b"GET FLAME\r", b"GET HEATFAN\r"]
    async with connect(coordinator, monkeypatch, [[]], clock=clock) as (third, _):
        clock.advance(89)
        await coordinator.async_refresh_property("HEATFAN")
        assert third.writes == []
        clock.advance(90)
        await coordinator.async_refresh_property("HEATFAN")
        assert third.closed
    async with connect(coordinator, monkeypatch, [["OK"], ["OFF"], []], clock=clock) as (fourth, actions):
        clock.advance(389)
        await coordinator.async_refresh_property("HEATFAN")
        await flame.async_turn_off()
        await actions[-1]
        clock.advance(390)
        await coordinator.async_refresh_property("HEATFAN")
        assert fourth.writes == [b"SET FLAME OFF\r", b"GET FLAME\r", b"GET HEATFAN\r"]
        assert fourth.closed
        assert coordinator._get_failures["HEATFAN"] == (3, 690)


async def test_flame_state_recovers_after_ten_minutes_without_replies(coordinator, monkeypatch):
    from custom_components.davinci_fireplace.const import REFRESH_PROPERTIES

    clock = RetryClock()
    flame = DaVinciFlameSwitch(coordinator)
    # The adapter keeps accepting sockets but every GET on each replacement times out.
    for now in (0, 30, 90, 390):
        clock.advance(now)
        for prop in REFRESH_PROPERTIES:
            async with connect(coordinator, monkeypatch, [[]], clock=clock) as (silent, _):
                assert not silent.closed
                await coordinator.async_refresh_property(prop)
                assert silent.closed
                assert silent.writes == [f"GET {prop}\r".encode()]
        assert not flame.is_on

    # The physical remote lit the flame while transport was silent. No HEY reaches HA.
    clock.advance(600)
    answers = {"FLAME": "ON", "LAMPLEVEL": "0", "LEDCOLOR": "OFF", "HEATFANSPEED": "0"}
    replies = [[answers.get(prop, "OFF")] for prop in REFRESH_PROPERTIES]
    async with connect(coordinator, monkeypatch, replies, clock=clock) as (healthy, checks):
        clock.advance(689, run=True)
        assert not checks and not flame.is_on
        clock.advance(690, run=True)
        await asyncio.gather(*checks)
        assert healthy.writes == [f"GET {prop}\r".encode() for prop in REFRESH_PROPERTIES]
        assert flame.is_on and not healthy.closed
        assert not coordinator._get_failures


async def test_expired_newer_on_cannot_erase_waiting_off(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    monkeypatch.setattr(transport, "FLAME_ON_WAIT", 0.02)
    async with connect(coordinator, monkeypatch, [[]]) as (old, actions):
        await coordinator.async_refresh_property("HEATFAN")
        await flame.async_turn_off()
        await flame.async_turn_on()
        await actions[-1]
        assert not actions[0].done()
        async with connect(coordinator, monkeypatch, [["OK"], ["OFF"]]) as (fresh, _):
            await actions[0]
        assert fresh.writes == [b"SET FLAME OFF\r", b"GET FLAME\r"]
    assert old.writes == [b"GET HEATFAN\r"]


async def test_old_request_timeout_cannot_clear_replacement_readiness(coordinator, monkeypatch):
    flame = DaVinciFlameSwitch(coordinator)
    async with connect(coordinator, monkeypatch, [[]]) as (old, _):
        old_request = asyncio.create_task(coordinator.async_refresh_property("HEATFAN"))
        while not old.writes:
            await asyncio.sleep(0)
        async with connect(coordinator, monkeypatch, [["OK"], ["OFF"]]) as (fresh, actions):
            assert not old_request.done()
            await old_request
            assert old.closed and not fresh.closed
            assert coordinator._session_ready.is_set()
            await flame.async_turn_off()
            await asyncio.wait_for(actions[-1], 1)
        assert fresh.writes == [b"SET FLAME OFF\r", b"GET FLAME\r"]


async def test_unacknowledged_set_cannot_reset_deferred_polling(coordinator, monkeypatch):
    led = DaVinciLEDLight(coordinator)
    clock = RetryClock()
    coordinator._get_failures["LED"] = (3, 300)
    async with connect(coordinator, monkeypatch, [[]], clock=clock) as (old, actions):
        await led.async_turn_off()
        await actions[-1]
    assert old.writes == [b"SET LED OFF\r"]
    async with connect(coordinator, monkeypatch, [["OK"], ["OFF"]], clock=clock) as (fresh, actions):
        await coordinator.async_refresh_property("LED")
        assert fresh.writes == []
        await led.async_turn_off()
        await actions[-1]
    assert fresh.writes == [b"SET LED OFF\r", b"GET LED\r"]
    assert "LED" not in coordinator._get_failures


async def test_valid_push_invalidates_queued_retry_before_it_can_send(coordinator, monkeypatch):
    clock = RetryClock()
    async with connect(coordinator, monkeypatch, [[]], clock=clock) as (fake, checks):
        coordinator._defer_get("HEATFAN")
        received = asyncio.Event()
        coordinator.register_callback(received.set)
        async with coordinator._command_lock:
            clock.advance(30, run=True)
            assert len(checks) == 1
            await asyncio.sleep(0)
            fake.reader.feed_data(b"HEY HEATFAN OFF\r")
            await asyncio.wait_for(received.wait(), 1)
            assert "HEATFAN" not in coordinator._get_failures
        await checks[0]
        assert fake.writes == [] and not fake.closed
