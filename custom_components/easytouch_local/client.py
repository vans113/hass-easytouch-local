"""Connection to the EasyTouch through an RS-485-to-TCP bridge (Elfin EW11 etc.).

The client owns one TCP connection and keeps it healthy on its own:

* The EasyTouch broadcasts its status about every 2 seconds, so a healthy link
  is never quiet. If no valid controller frame arrives for
  ``heartbeat_timeout`` seconds the socket is treated as dead (even if the OS
  still thinks it is open), closed, and reopened with back-off. No integration
  reload is ever needed.
* Every command is confirmed against what the controller actually reports:
  circuit changes against the next status broadcasts, schedule writes by
  reading the slot back from the controller, clock writes against the time in
  the broadcasts. Unconfirmed commands are resent a few times, then raise.
* Commands go out one at a time, spaced apart, and only into a quiet moment on
  the bus, because the EasyTouch silently drops writes that arrive too close
  together.
* In read-only mode nothing is ever written to the bus.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
from datetime import datetime
import ipaddress
import logging
import socket
import time
from typing import Any

from .protocol import (
    CONTROLLER_ADDR,
    DEFAULT_SOURCE_ADDR,
    MAX_CIRCUIT_ID,
    MAX_SCHEDULE_SLOTS,
    OUT_SUB_BYTE,
    Action,
    ChlorPacket,
    ChlorState,
    CircuitInfo,
    ClockConfig,
    FrameParser,
    Packet,
    ScheduleSlot,
    Status,
    WantedSchedule,
    build_command,
    cmd_get_schedule,
    cmd_set_chlor,
    cmd_set_circuit,
    cmd_set_clock,
    cmd_set_schedule,
    decode_chlor_frame,
    decode_chlor_status,
    decode_circuit_config,
    decode_clock_config,
    decode_custom_name,
    decode_schedule,
    decode_status,
)

_LOGGER = logging.getLogger(__name__)


def normalize_ip(value: str) -> str:
    """Canonical text form of an IP; IPv4-mapped IPv6 (::ffff:a.b.c.d) becomes a.b.c.d."""
    try:
        ip = ipaddress.ip_address(str(value).strip().split("%", 1)[0])
    except ValueError:
        return str(value).strip()
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


class EasyTouchError(Exception):
    """Base error."""


class NotConnectedError(EasyTouchError):
    """No live link to the controller."""


class ReadOnlyError(EasyTouchError):
    """The integration is set to listen only."""


class CommandNotConfirmedError(EasyTouchError):
    """The controller never showed the change we asked for."""


@dataclass(slots=True)
class Timing:
    """All the timing knobs in one place (tests shrink them)."""

    connect_timeout: float = 5.0
    heartbeat_timeout: float = 10.0  # no valid frame this long -> reconnect
    stale_after: float = 30.0  # no status this long -> entities unavailable
    ack_timeout: float = 1.5
    confirm_timeout: float = 7.0  # long enough for 3 status broadcasts
    schedule_read_timeout: float = 2.5
    command_gap: float = 1.0  # minimum time between commands
    bus_quiet: float = 0.05  # wait for this much silence before sending
    bus_quiet_max: float = 0.6
    attempts: int = 3
    backoff: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)


@dataclass(slots=True)
class LinkStats:
    connects: int = 0
    reconnects: int = 0
    watchdog_trips: int = 0
    frames: int = 0
    bad_checksums: int = 0
    commands_sent: int = 0
    commands_retried: int = 0
    commands_failed: int = 0
    last_error: str | None = None
    last_connected: float | None = None  # wall clock
    last_disconnected: float | None = None
    rejected_peers: int = 0  # listen mode: connections from the wrong address
    last_rejected_peer: str | None = None


@dataclass(slots=True)
class _Waiter:
    match: Callable[[Packet], bool]
    future: asyncio.Future[Packet] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )


class EasyTouchClient:
    """One self-healing connection to the pool controller."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        source_addr: int = DEFAULT_SOURCE_ADDR,
        read_only: bool = True,
        listen: bool = False,
        allowed_peer: str | None = None,
        timing: Timing | None = None,
    ) -> None:
        """``listen=False``: connect to the bridge at host:port.

        ``listen=True``: open a TCP server on host:port (host "0.0.0.0" for all
        interfaces) and let the bridge connect to us, the way an EW11 in TCP
        client mode connects to its server. Only connections from
        ``allowed_peer`` (the bridge's IP address) are accepted; anything else
        is closed straight away and never replaces the bridge's connection.
        Among connections from the bridge, the newest wins.
        """
        self.host = host
        self.port = port
        self.listen = listen
        self.allowed_peer = normalize_ip(allowed_peer) if allowed_peer else None
        self.source_addr = source_addr
        self.read_only = read_only
        self.sub_byte = OUT_SUB_BYTE  # replaced by the controller's own on first status
        self.timing = timing or Timing()
        self.clock_config: ClockConfig | None = None  # panel's DST/adjust, as last read
        self.stats = LinkStats()

        self.status: Status | None = None
        self.status_at: float | None = None  # monotonic
        self.chlor = ChlorState()
        self.schedules: dict[int, ScheduleSlot] = {}
        self.schedules_read_at: float | None = None
        self.circuits: dict[int, CircuitInfo] = {}
        self.custom_names: dict[int, str] = {}
        self.peer: str | None = None

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._socket_open = False
        self._last_frame_at = 0.0
        self._last_rx_at = 0.0
        self._last_cmd_at = 0.0
        self._parser = FrameParser()
        self._waiters: list[_Waiter] = []
        self._listeners: list[Callable[[], None]] = []
        self._run_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._cmd_lock = asyncio.Lock()
        self._status_event = asyncio.Event()
        self._server: asyncio.Server | None = None
        self._incoming: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
            asyncio.Queue()
        )

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if self._run_task is None or self._run_task.done():
            self._stopping = False
            self._run_task = asyncio.get_running_loop().create_task(
                self._run(), name=f"easytouch {self.host}:{self.port}"
            )

    async def stop(self) -> None:
        self._stopping = True
        if self._run_task is not None:
            self._run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._run_task
            self._run_task = None
        await self._close("stopped")
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2)
            self._server = None
        while not self._incoming.empty():
            _, writer = self._incoming.get_nowait()
            writer.close()

    async def wait_for_status(self, wait: float) -> bool:
        """Wait until a status broadcast has arrived (setup and config flow)."""
        if self.status is not None and self.available:
            return True
        self._status_event.clear()
        try:
            await asyncio.wait_for(self._status_event.wait(), wait)
        except TimeoutError:
            return False
        return True

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(callback)

        return remove

    # ------------------------------------------------------------------ #
    # Health
    # ------------------------------------------------------------------ #
    @property
    def connected(self) -> bool:
        """Socket open and frames arriving."""
        return (
            self._socket_open
            and time.monotonic() - self._last_frame_at < self.timing.heartbeat_timeout
        )

    @property
    def available(self) -> bool:
        """Recent controller status we can trust."""
        return (
            self.status is not None
            and self.status_at is not None
            and time.monotonic() - self.status_at < self.timing.stale_after
        )

    @property
    def status_age(self) -> float | None:
        return None if self.status_at is None else time.monotonic() - self.status_at

    # ------------------------------------------------------------------ #
    # Connection loop
    # ------------------------------------------------------------------ #
    async def _run(self) -> None:
        if self.listen:
            await self._run_listen()
            return
        failures = 0
        while not self._stopping:
            try:
                await self._connect()
                failures = 0
                await self._read_until_dead()
            except asyncio.CancelledError:
                raise
            except (OSError, TimeoutError, EasyTouchError) as err:
                self.stats.last_error = f"{type(err).__name__}: {err}"
                _LOGGER.debug("EasyTouch link %s:%s: %s", self.host, self.port, err)
            except Exception:  # never let the loop die
                _LOGGER.exception("Unexpected error on the EasyTouch link")
                self.stats.last_error = "unexpected error (see log)"
            await self._close("link lost")
            if self._stopping:
                break
            delay = self.timing.backoff[min(failures, len(self.timing.backoff) - 1)]
            failures += 1
            self.stats.reconnects += 1
            await asyncio.sleep(delay)

    async def _run_listen(self) -> None:
        """Server mode: wait for the bridge to connect, read until dead, repeat."""
        failures = 0
        while not self._stopping:
            if self._server is None:
                try:
                    self._server = await asyncio.start_server(
                        self._accept, self.host, self.port, reuse_address=True
                    )
                    _LOGGER.info("Waiting for the EasyTouch bridge on port %s", self.port)
                    failures = 0
                except OSError as err:
                    self.stats.last_error = f"can't listen on port {self.port}: {err}"
                    _LOGGER.error("EasyTouch Local %s", self.stats.last_error)
                    await asyncio.sleep(
                        self.timing.backoff[min(failures, len(self.timing.backoff) - 1)]
                    )
                    failures += 1
                    continue
            reader, writer = await self._incoming.get()
            if writer.is_closing():
                continue  # replaced by a newer connection before we got to it
            try:
                self._attach(reader, writer)
                await self._read_until_dead()
            except asyncio.CancelledError:
                raise
            except (OSError, TimeoutError, EasyTouchError) as err:
                self.stats.last_error = f"{type(err).__name__}: {err}"
                _LOGGER.debug("EasyTouch link from %s: %s", self.peer, err)
            except Exception:
                _LOGGER.exception("Unexpected error on the EasyTouch link")
                self.stats.last_error = "unexpected error (see log)"
            # Closing the socket makes the bridge reconnect on its own.
            await self._close("link lost")
            self.stats.reconnects += 1

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        peer_ip = normalize_ip(peer[0]) if peer else None
        if self.allowed_peer is not None and peer_ip != self.allowed_peer:
            # Not the bridge: drop it without touching the bridge's connection.
            self.stats.rejected_peers += 1
            self.stats.last_rejected_peer = peer_ip
            _LOGGER.warning(
                "Refused a connection on port %s from %s (only the bridge at %s may connect)",
                self.port,
                peer_ip,
                self.allowed_peer,
            )
            writer.close()
            return
        _LOGGER.debug("Bridge connected from %s", peer)
        if self._writer is not None and not self._writer.is_closing():
            # A new connection means the bridge gave up on the old one.
            self._writer.close()
        # Drop anything still waiting in the queue; only the newest matters.
        while not self._incoming.empty():
            _, old = self._incoming.get_nowait()
            old.close()
        self._incoming.put_nowait((reader, writer))

    async def _connect(self) -> None:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self.timing.connect_timeout
        )
        self._attach(reader, writer)

    def _attach(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError, AttributeError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 10)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        self._reader, self._writer = reader, writer
        self._parser = FrameParser()
        self._socket_open = True
        now = time.monotonic()
        self._last_frame_at = now  # grace period for the first frame
        self._last_rx_at = now
        self.stats.connects += 1
        self.stats.last_connected = time.time()
        peer = writer.get_extra_info("peername")
        self.peer = f"{peer[0]}:{peer[1]}" if peer else f"{self.host}:{self.port}"
        _LOGGER.info("Connected to EasyTouch bridge %s", self.peer)
        self._notify()

    async def _read_until_dead(self) -> None:
        """Read frames until the link closes or goes quiet."""
        assert self._reader is not None
        while not self._stopping:
            remaining = self.timing.heartbeat_timeout - (time.monotonic() - self._last_frame_at)
            if remaining <= 0:
                self.stats.watchdog_trips += 1
                raise EasyTouchError(
                    f"no valid frame for {self.timing.heartbeat_timeout:.0f}s; reconnecting"
                )
            try:
                data = await asyncio.wait_for(self._reader.read(4096), remaining)
            except TimeoutError:
                continue  # loop re-checks and trips the watchdog
            if not data:
                raise EasyTouchError("bridge closed the connection")
            self._last_rx_at = time.monotonic()
            frames = self._parser.feed(data)
            self.stats.bad_checksums = self._parser.bad_checksums
            for frame in frames:
                self._handle_frame(frame)

    async def _close(self, reason: str) -> None:
        was_open = self._socket_open
        self._socket_open = False
        writer, self._writer, self._reader = self._writer, None, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 2)
        for waiter in self._waiters:
            if not waiter.future.done():
                waiter.future.set_exception(NotConnectedError(reason))
                waiter.future.exception()  # mark retrieved; awaiters still see it
        self._waiters.clear()
        if was_open:
            self.stats.last_disconnected = time.time()
            _LOGGER.info("EasyTouch bridge %s disconnected (%s)", self.peer, reason)
            self._notify()

    # ------------------------------------------------------------------ #
    # Incoming frames
    # ------------------------------------------------------------------ #
    def _handle_frame(self, frame: Packet | ChlorPacket) -> None:
        self.stats.frames += 1
        if isinstance(frame, ChlorPacket):
            before = (self.chlor.salt_ppm, self.chlor.status_byte, self.chlor.output_pct)
            decode_chlor_frame(frame, self.chlor)
            if before != (self.chlor.salt_ppm, self.chlor.status_byte, self.chlor.output_pct):
                self._notify()
            return
        if frame.source == self.source_addr:
            return  # our own transmission echoed back by the bridge
        if frame.source == CONTROLLER_ADDR:
            self._last_frame_at = time.monotonic()
        changed = False
        if frame.action == Action.STATUS and frame.source == CONTROLLER_ADDR:
            if frame.sub != self.sub_byte:
                _LOGGER.debug("Using header byte %s from the controller's broadcasts", frame.sub)
                self.sub_byte = frame.sub
            status = decode_status(frame.payload)
            if status is not None:
                changed = self.status is None or status.raw != self.status.raw or not self.available
                self.status = status
                self.status_at = time.monotonic()
                self._status_event.set()
        elif frame.action == Action.SCHEDULE_CONFIG and frame.source == CONTROLLER_ADDR:
            slot = decode_schedule(frame.payload)
            if slot is not None and 1 <= slot.slot <= MAX_SCHEDULE_SLOTS:
                changed = self.schedules.get(slot.slot) != slot
                self.schedules[slot.slot] = slot
        elif frame.action == Action.CIRCUIT_CONFIG and frame.source == CONTROLLER_ADDR:
            info = decode_circuit_config(frame.payload)
            if info is not None:
                changed = self.circuits.get(info.circuit) != info
                self.circuits[info.circuit] = info
        elif frame.action == Action.CUSTOM_NAME and frame.source == CONTROLLER_ADDR:
            named = decode_custom_name(frame.payload)
            if named is not None:
                changed = self.custom_names.get(named[0]) != named[1]
                self.custom_names[named[0]] = named[1]
        elif frame.action == Action.CHLOR_STATUS and frame.source == CONTROLLER_ADDR:
            before = (self.chlor.salt_ppm, self.chlor.status_byte, self.chlor.super_chlor_hours)
            decode_chlor_status(frame.payload, self.chlor)
            changed = before != (
                self.chlor.salt_ppm,
                self.chlor.status_byte,
                self.chlor.super_chlor_hours,
            )
        for waiter in list(self._waiters):
            if not waiter.future.done() and waiter.match(frame):
                waiter.future.set_result(frame)
        if changed:
            self._notify()

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("EasyTouch listener failed")

    # ------------------------------------------------------------------ #
    # Sending
    # ------------------------------------------------------------------ #
    def _check_can_send(self) -> None:
        if self.read_only:
            raise ReadOnlyError("listen-only mode is on; nothing is sent to the controller")
        if self._writer is None or not self.connected:
            raise NotConnectedError("no live connection to the controller")

    async def _send(self, action: int, payload: bytes) -> None:
        self._check_can_send()
        # Space commands out; the EasyTouch drops writes that come too fast.
        wait = self.timing.command_gap - (time.monotonic() - self._last_cmd_at)
        if wait > 0:
            await asyncio.sleep(wait)
        # Slip into a quiet moment on the bus rather than over a broadcast.
        deadline = time.monotonic() + self.timing.bus_quiet_max
        while time.monotonic() < deadline:
            if time.monotonic() - self._last_rx_at >= self.timing.bus_quiet:
                break
            await asyncio.sleep(self.timing.bus_quiet / 2)
        self._check_can_send()
        assert self._writer is not None
        self._writer.write(build_command(action, payload, self.source_addr, self.sub_byte))
        await self._writer.drain()
        self._last_cmd_at = time.monotonic()
        self.stats.commands_sent += 1
        _LOGGER.debug("Sent action %s payload %s", action, payload.hex(" "))

    async def _send_or_drop(self, waiter: _Waiter, action: int, payload: bytes) -> None:
        try:
            await self._send(action, payload)
        except BaseException:
            with contextlib.suppress(ValueError):
                self._waiters.remove(waiter)
            waiter.future.cancel()
            raise

    def _expect(self, match: Callable[[Packet], bool]) -> _Waiter:
        waiter = _Waiter(match)
        self._waiters.append(waiter)
        return waiter

    async def _await(self, waiter: _Waiter, wait: float) -> Packet | None:
        try:
            return await asyncio.wait_for(asyncio.shield(waiter.future), wait)
        except TimeoutError:
            return None
        finally:
            with contextlib.suppress(ValueError):
                self._waiters.remove(waiter)
            if not waiter.future.done():
                waiter.future.cancel()

    def _ack_for(self, action: int) -> Callable[[Packet], bool]:
        return lambda p: (
            p.action == Action.ACK
            and p.source == CONTROLLER_ADDR
            and p.dest == self.source_addr
            and len(p.payload) >= 1
            and p.payload[0] == action
        )

    async def _wait_status(self, check: Callable[[Status], bool], wait: float) -> bool:
        """Wait for a status broadcast newer than now that passes ``check``."""
        start = time.monotonic()
        while time.monotonic() - start < wait:
            waiter = self._expect(
                lambda p: p.action == Action.STATUS and p.source == CONTROLLER_ADDR
            )
            pkt = await self._await(waiter, wait - (time.monotonic() - start))
            if pkt is None:
                return False
            status = decode_status(pkt.payload)
            if status is not None and check(status):
                return True
        return False

    # ------------------------------------------------------------------ #
    # Commands (all confirmed)
    # ------------------------------------------------------------------ #
    async def set_circuit(self, circuit: int, on: bool) -> None:
        """Turn a circuit on/off and wait until the controller reports it."""
        async with self._cmd_lock:
            if self.available and self.status and self.status.is_on(circuit) == on:
                return
            for attempt in range(1, self.timing.attempts + 1):
                if attempt > 1:
                    self.stats.commands_retried += 1
                    _LOGGER.warning(
                        "Circuit %s %s not confirmed; resending (try %s)",
                        circuit,
                        "on" if on else "off",
                        attempt,
                    )
                ack = self._expect(self._ack_for(Action.SET_CIRCUIT))
                await self._send_or_drop(ack, Action.SET_CIRCUIT, cmd_set_circuit(circuit, on))
                await self._await(ack, self.timing.ack_timeout)
                if await self._wait_status(
                    lambda s: s.is_on(circuit) == on, self.timing.confirm_timeout
                ):
                    return
            self.stats.commands_failed += 1
            raise CommandNotConfirmedError(
                f"the controller never showed circuit {circuit} {'on' if on else 'off'} "
                f"after {self.timing.attempts} tries"
            )

    async def read_schedule(self, slot: int) -> ScheduleSlot:
        """Ask the controller for one schedule slot."""
        async with self._cmd_lock:
            return await self._read_schedule(slot)

    async def _read_schedule(self, slot: int) -> ScheduleSlot:
        for _ in range(self.timing.attempts):
            waiter = self._expect(
                lambda p: (
                    p.action == Action.SCHEDULE_CONFIG
                    and p.source == CONTROLLER_ADDR
                    and len(p.payload) >= 1
                    and p.payload[0] == slot
                )
            )
            await self._send_or_drop(waiter, Action.GET_SCHEDULE, cmd_get_schedule(slot))
            pkt = await self._await(waiter, self.timing.schedule_read_timeout)
            if pkt is not None:
                decoded = decode_schedule(pkt.payload)
                if decoded is not None:
                    return decoded
        raise CommandNotConfirmedError(f"the controller didn't answer for schedule slot {slot}")

    async def read_all_schedules(self) -> dict[int, ScheduleSlot]:
        async with self._cmd_lock:
            result: dict[int, ScheduleSlot] = {}
            for slot in range(1, MAX_SCHEDULE_SLOTS + 1):
                result[slot] = await self._read_schedule(slot)
            self.schedules = dict(result)
            self.schedules_read_at = time.monotonic()
        self._notify()
        return result

    async def read_circuits(self) -> dict[int, CircuitInfo]:
        """Ask the controller how each circuit is set up, plus any custom names."""
        async with self._cmd_lock:
            for cid in range(1, MAX_CIRCUIT_ID + 1):
                pkt = await self._request(
                    Action.GET_CIRCUIT,
                    bytes([cid]),
                    lambda p, cid=cid: (
                        p.action == Action.CIRCUIT_CONFIG
                        and p.source == CONTROLLER_ADDR
                        and len(p.payload) >= 3
                        and p.payload[0] == cid
                    ),
                )
                info = decode_circuit_config(pkt.payload)
                if info is not None:
                    self.circuits[cid] = info
            wanted_names = {
                i.custom_name_slot
                for i in self.circuits.values()
                if i.in_use and i.custom_name_slot is not None
            }
            for slot in sorted(wanted_names):
                pkt = await self._request(
                    Action.GET_CUSTOM_NAME,
                    bytes([slot]),
                    lambda p, slot=slot: (
                        p.action == Action.CUSTOM_NAME
                        and p.source == CONTROLLER_ADDR
                        and len(p.payload) >= 1
                        and p.payload[0] == slot
                    ),
                )
                named = decode_custom_name(pkt.payload)
                if named is not None:
                    self.custom_names[named[0]] = named[1]
        self._notify()
        return dict(self.circuits)

    async def _request(
        self, action: int, payload: bytes, match: Callable[[Packet], bool]
    ) -> Packet:
        """Send a config request and wait for the matching answer (with retries)."""
        for _ in range(self.timing.attempts):
            waiter = self._expect(match)
            await self._send_or_drop(waiter, action, payload)
            pkt = await self._await(waiter, self.timing.schedule_read_timeout)
            if pkt is not None:
                return pkt
        raise CommandNotConfirmedError(
            f"the controller didn't answer request {action} {payload.hex()}"
        )

    async def read_chlorinator(self) -> ChlorState:
        """Ask the controller for its chlorinator setup (setpoints, super-chlorinate)."""
        async with self._cmd_lock:
            return await self._read_chlorinator()

    async def _read_chlorinator(self) -> ChlorState:
        await self._request(
            Action.GET_CHLOR,
            b"\x00",
            lambda p: p.action == Action.CHLOR_STATUS and p.source == CONTROLLER_ADDR,
        )
        self._notify()
        return self.chlor

    async def set_super_chlorinate(self, on: bool, hours: int = 8) -> None:
        """Start or stop super-chlorinate, then read it back to prove it took."""
        async with self._cmd_lock:
            if self.chlor.pool_setpoint is None:
                await self._read_chlorinator()  # we must resend the current setpoints
            if not self.chlor.present:
                raise CommandNotConfirmedError("the controller has no chlorinator set up")
            for attempt in range(1, self.timing.attempts + 1):
                if attempt > 1:
                    self.stats.commands_retried += 1
                payload = cmd_set_chlor(
                    self.chlor.pool_setpoint or 0,
                    self.chlor.spa_setpoint or 0,
                    hours if on else 0,
                )
                ack = self._expect(self._ack_for(Action.SET_CHLOR))
                await self._send_or_drop(ack, Action.SET_CHLOR, payload)
                await self._await(ack, self.timing.ack_timeout)
                await self._read_chlorinator()
                if (self.chlor.super_chlor_hours > 0) == on:
                    return
            self.stats.commands_failed += 1
            raise CommandNotConfirmedError(
                f"the controller didn't {'start' if on else 'stop'} super-chlorinate"
            )

    async def set_chlor_output(self, pct: int) -> None:
        """Set the pool output %, keeping any super-chlorinate running; read back to confirm."""
        async with self._cmd_lock:
            await self._read_chlorinator()
            if not self.chlor.present:
                raise CommandNotConfirmedError("the controller has no chlorinator set up")
            for attempt in range(1, self.timing.attempts + 1):
                if attempt > 1:
                    self.stats.commands_retried += 1
                payload = cmd_set_chlor(
                    pct, self.chlor.spa_setpoint or 0, self.chlor.super_chlor_hours
                )
                ack = self._expect(self._ack_for(Action.SET_CHLOR))
                await self._send_or_drop(ack, Action.SET_CHLOR, payload)
                await self._await(ack, self.timing.ack_timeout)
                await self._read_chlorinator()
                if self.chlor.pool_setpoint == pct:
                    return
            self.stats.commands_failed += 1
            raise CommandNotConfirmedError(f"the controller didn't take {pct}% output")

    async def write_schedule(self, slot: int, wanted: WantedSchedule | None) -> ScheduleSlot:
        """Write (or clear) a slot, then read it back from the controller to prove it stuck."""
        async with self._cmd_lock:
            for attempt in range(1, self.timing.attempts + 1):
                if attempt > 1:
                    self.stats.commands_retried += 1
                    _LOGGER.warning(
                        "Schedule slot %s didn't stick; rewriting (try %s)", slot, attempt
                    )
                ack = self._expect(self._ack_for(Action.SET_SCHEDULE))
                await self._send_or_drop(ack, Action.SET_SCHEDULE, cmd_set_schedule(slot, wanted))
                await self._await(ack, self.timing.ack_timeout)
                readback = await self._read_schedule(slot)
                self.schedules[slot] = readback
                ok = readback.empty if wanted is None else readback.same_schedule(wanted)
                if ok:
                    self._notify()
                    return readback
            self.stats.commands_failed += 1
            what = "clear" if wanted is None else wanted.describe()
            raise CommandNotConfirmedError(f"schedule slot {slot} wouldn't take '{what}'")

    async def read_clock_config(self) -> ClockConfig:
        """Ask the panel for its date/time settings (clock adjust, auto-DST)."""
        async with self._cmd_lock:
            return await self._read_clock_config()

    async def _read_clock_config(self) -> ClockConfig:
        pkt = await self._request(
            Action.GET_DATETIME,
            b"\x00",
            lambda p: (
                p.action == Action.DATETIME
                and p.source == CONTROLLER_ADDR
                and decode_clock_config(p.payload) is not None
            ),
        )
        config = decode_clock_config(pkt.payload)
        assert config is not None  # the matcher checked
        self.clock_config = config
        return config

    async def set_clock(self, now: datetime) -> None:
        """Set the controller's clock and wait for the broadcasts to show it.

        The panel's own DST and clock-adjust settings are read first and written
        back as reported; if they can't be read, the clock is left alone.
        """
        async with self._cmd_lock:
            config = await self._read_clock_config()
            for attempt in range(1, self.timing.attempts + 1):
                if attempt > 1:
                    self.stats.commands_retried += 1
                ack = self._expect(self._ack_for(Action.SET_CLOCK))
                await self._send_or_drop(ack, Action.SET_CLOCK, cmd_set_clock(now, config))
                await self._await(ack, self.timing.ack_timeout)
                target = now.hour * 60 + now.minute

                def matches(s: Status, target: int = target) -> bool:
                    diff = (s.hour * 60 + s.minute - target) % 1440
                    return diff <= 2  # same minute or the next couple

                if await self._wait_status(matches, self.timing.confirm_timeout):
                    return
            self.stats.commands_failed += 1
            raise CommandNotConfirmedError("the controller clock didn't change")

    # ------------------------------------------------------------------ #
    def diagnostics(self) -> dict[str, Any]:
        s = self.status
        return {
            "connected": self.connected,
            "available": self.available,
            "read_only": self.read_only,
            "clock_auto_dst": None if self.clock_config is None else self.clock_config.auto_dst,
            "header_byte": self.sub_byte,
            "mode": "listen" if self.listen else "connect",
            "peer": self.peer,
            "allowed_peer": self.allowed_peer,
            "circuits": {k: str(v) for k, v in sorted(self.circuits.items())},
            "custom_names": self.custom_names,
            "status_age_s": None if self.status_age is None else round(self.status_age, 1),
            "status_raw": s.raw.hex(" ") if s else None,
            "schedules": {k: str(v) for k, v in sorted(self.schedules.items())},
            "chlorinator": {
                "salt_ppm": self.chlor.salt_ppm,
                "status_byte": self.chlor.status_byte,
                "output_pct": self.chlor.output_pct,
            },
            "stats": {k: getattr(self.stats, k) for k in self.stats.__dataclass_fields__},
        }
