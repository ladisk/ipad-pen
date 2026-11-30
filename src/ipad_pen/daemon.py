"""Connect to the iPad and feed its frames to the virtual tablet."""

import asyncio
import contextlib
import logging
import math
import os
from pathlib import Path

from ipad_pen.hyprland import NAME_RE
from ipad_pen.ink import InkTracker, default_path, watch_ink
from ipad_pen.protocol import (
    Gesture,
    Hello,
    ProtocolError,
    Scroll,
    Tap,
    Zoom,
    encode_video,
    encode_video_config,
    encode_video_ink,
    encode_video_scroll_model,
    encode_video_size,
    read_frame,
)
from ipad_pen.tablet import Mapper
from ipad_pen.video import fit_size, stream_encoder
from ipad_pen.wheel import FLUTTER_PX_PER_DETENT, scroll_gain_1to1

log = logging.getLogger("ipad_pen")


def state_path() -> Path:
    """File that remembers the lecture output: ``$XDG_STATE_HOME/ipad-pen/output``."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "ipad-pen" / "output"


def load_saved_output(path: Path | None) -> str | None:
    """Output name saved by an earlier run; None if there is none or it is unreadable."""
    if path is None:
        return None
    try:
        name = path.read_text().strip()
    except OSError:
        return None
    return name if NAME_RE.match(name) else None


def save_output(path: Path | None, name: str) -> None:
    """Remember ``name`` as the lecture output; a write error is logged, not raised."""
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name + "\n")
    except OSError as exc:
        log.warning("cannot save the output choice to %s: %s", path, exc)


class NoDevice(Exception):
    """No matching iPad is attached over USB."""


async def open_usbmux(port: int, udid: str | None = None):
    """Open a TCP connection to a port on the iPad through usbmuxd.

    Parameters
    ----------
    port : int
        TCP port the iPad app listens on (device loopback).
    udid : str, optional
        Device to use; default is the first USB device.

    Returns
    -------
    reader, writer : asyncio.StreamReader, asyncio.StreamWriter
        The connection.
    """
    from pymobiledevice3.usbmux import select_device

    device = await select_device(udid, connection_type="USB")
    if device is None:
        raise NoDevice("no iPad found over USB" + (f" with UDID {udid}" if udid else ""))
    # MuxDevice.connect(port) returns a non-blocking socket already
    # forwarded to the device port (it does the htons itself).
    sock = await device.connect(port)
    return await asyncio.open_connection(sock=sock)


async def open_tcp(host: str, port: int):
    """Open a plain TCP connection (for testing without an iPad).

    Parameters
    ----------
    host : str
        Host name or address.
    port : int
        TCP port.

    Returns
    -------
    reader, writer : asyncio.StreamReader, asyncio.StreamWriter
        The connection.
    """
    return await asyncio.open_connection(host, port)


class Display:
    """Show a laptop output on the iPad: video stream plus tablet mapping.

    Lecture mode mirrors a real output (the projector); desk mode creates a
    headless output (a virtual monitor) for the iPad.

    Parameters
    ----------
    hypr : Hyprland
        Queries outputs, creates the headless one, maps the tablet.
    connect_video : coroutine function
        Returns ``(reader, writer)`` of the video connection to the iPad.
    encoder_argv : callable
        ``encoder_argv(output_name, size)`` returns the encoder command (FLV on
        stdout); ``size`` is the picture size to scale to, or None.
    fallback_argv : callable, optional
        Same signature; the encoder to use when ``encoder_argv`` exits at once.
    mode : str, optional
        ``"lecture"`` or ``"desk"``.
    output : str, optional
        Lecture mode: output to mirror, ``"auto"`` = the focused output when the
        iPad connects.
    max_width : int, optional
        Lecture mode: scale the picture down to at most this width.
    desk_name : str, optional
        Desk mode: name of the headless output.
    desk_size : (int, int), optional
        Desk mode: size of the headless output in pixels.
    desk_scale : float, optional
        Desk mode: Hyprland scale of the headless output.
    local_ink : bool, optional
        Tell the iPad to draw the current stroke itself until the video shows it.
    ink_file : Path, optional
        Saber's ink style file; default ``$XDG_RUNTIME_DIR/saber-ink.json``.
    wheel : WheelMapper, optional
        When given, its scroll gain is set for the current output and the iPad
        gets the scroll model (kind 5) after every size message.
    scroll_gain : float, optional
        Fixed gain (hi-res units per point) instead of the 1:1 gain; the model
        ratio sent to the iPad is then scaled accordingly.
    px_per_detent : float, optional
        Logical pixels one wheel detent scrolls in the app.
    latency_ms : float, optional
        Video round trip sent to the iPad in the scroll model.
    state_file : Path, optional
        Where ``--output auto`` remembers its choice; default
        ``$XDG_STATE_HOME/ipad-pen/output``.
    """

    def __init__(self, hypr, connect_video, encoder_argv, mode: str = "lecture", output: str = "auto",
                 max_width: int = 1920, desk_name: str = "IPAD", desk_size: tuple[int, int] = (1366, 1024),
                 desk_scale: float = 1.0, local_ink: bool = True, fallback_argv=None, ink_file=None,
                 state_file=None, wheel=None, scroll_gain: float | None = None,
                 px_per_detent: float = FLUTTER_PX_PER_DETENT, latency_ms: float = 100.0):
        if mode not in ("lecture", "desk"):
            raise ValueError(f"unknown mode {mode!r}")
        self.hypr = hypr
        self.connect_video = connect_video
        self.encoder_argv = encoder_argv
        self.fallback_argv = fallback_argv
        self.mode = mode
        self.output = output
        self.max_width = max_width
        self.desk_name = desk_name
        self.desk_size = desk_size
        self.desk_scale = desk_scale
        self.local_ink = local_ink
        self.ink_file = ink_file
        self.wheel = wheel
        self.scroll_gain = scroll_gain
        self.px_per_detent = px_per_detent
        self.latency_ms = latency_ms
        self._view = (0.0, 0.0)
        self.state_file = state_file if state_file is not None else state_path()
        self._current: str | None = None  # output shown right now (a display session is active)
        self._switch_target: str | None = None
        self._switch_event: asyncio.Event | None = None

    def _prepare(self) -> tuple[str, tuple[int, int], tuple[int, int] | None]:
        """Pick or create the output. Returns (name, picture size, encoder scale size or None)."""
        if self.mode == "desk":
            w, h = self.desk_size
            pos = self.hypr.create_output(self.desk_name, w, h, self.desk_scale)
            log.info("desk mode: virtual monitor %s %dx%d scale %g at %s", self.desk_name, w, h,
                     self.desk_scale, pos)
            return self.desk_name, (w, h), None
        name = self.output
        why = ""
        if name == "auto":
            saved = load_saved_output(self.state_file)
            if saved is not None and self._exists(saved):
                name, why = saved, " [saved]"
            else:
                name, why = self.hypr.focused_output(), " [focused output]"
                save_output(self.state_file, name)
        native = self.hypr.output_size(name)
        size = fit_size(*native, self.max_width)
        log.info("lecture mode: mirroring %s (%dx%d, sent as %dx%d)%s", name, *native, *size,
                 why)
        return name, size, (size if size != native else None)

    def _exists(self, name: str) -> bool:
        try:
            return any(m["name"] == name and not m.get("disabled") for m in self.hypr.monitors())
        except Exception as exc:  # noqa: BLE001 - treat as missing
            log.warning("cannot list outputs: %s", exc)
            return False

    async def switch_to_focused(self) -> None:
        """Switch lecture mode to the focused output (SIGUSR1): save it, restart a running capture.

        Does nothing in desk mode, with an explicit ``--output``, or when the
        focused output is already the one shown. Never raises.
        """
        if self.mode != "lecture":
            log.info("switch request ignored: desk mode")
            return
        if self.output != "auto":
            log.info("switch request ignored: --output %s is fixed", self.output)
            return
        try:
            name = await asyncio.to_thread(self.hypr.focused_output)
        except Exception as exc:  # noqa: BLE001 - keep running
            log.warning("switch request: cannot find the focused output: %s", exc)
            return
        if name == (self._current or load_saved_output(self.state_file)):
            log.info("switch request: %s is already the lecture output", name)
            return
        save_output(self.state_file, name)
        if self._current is None or self._switch_event is None:
            log.info("switch request: lecture output is now %s (saved; no iPad connected)", name)
            return
        log.info("switch request: moving the iPad display to %s", name)
        self._switch_target = name
        self._switch_event.set()

    async def run(self, hello: Hello, mapper: Mapper) -> None:
        """Show the output on the iPad until the video connection or the encoder ends.

        Parameters
        ----------
        hello : Hello
            Version 2 hello.
        mapper : Mapper
            Its aspect crop is turned off while the display runs (the iPad
            sends pen positions relative to the picture).
        """
        try:
            reader, writer = await self.connect_video()
        except Exception as exc:  # noqa: BLE001 - old app without video port, unplugged, usbmux errors
            log.info("no video connection (%s); pen only", exc)
            return
        aspect = mapper.aspect
        self._view = (hello.width, hello.height)
        watcher = None
        ink_task = None
        stream = None
        closed = None
        switch_wait = None
        try:
            name, size, scale_to = self._prepare()
            self.hypr.set_tablet_output(name)
            self._current = name
            self._switch_event = asyncio.Event()
            watcher = asyncio.create_task(self._keep_mapping(name))
            mapper.aspect = None
            writer.write(encode_video_config(self.local_ink))
            writer.write(encode_video_size(*size))
            writer.write(self._scroll_model(name, size))
            if self.local_ink:
                writer.write(encode_video_ink(0, (0, 0, 0, 0), 0.0))
            ink_task = self._start_ink(writer, name, size)

            async def send(au: bytes) -> None:
                writer.write(encode_video(au))
                await writer.drain()

            async def ipad_closed() -> None:
                while await reader.read(4096):
                    pass

            def start_stream(name, scale_to):
                fallback = self.fallback_argv(name, scale_to) if self.fallback_argv else None
                return asyncio.create_task(
                    stream_encoder(self.encoder_argv(name, scale_to), send, fallback_argv=fallback))

            stream = start_stream(name, scale_to)
            closed = asyncio.create_task(ipad_closed())
            while True:
                switch_wait = asyncio.create_task(self._switch_event.wait())
                done, _ = await asyncio.wait({stream, closed, switch_wait}, return_when=asyncio.FIRST_COMPLETED)
                switch_wait.cancel()
                if stream in done or closed in done:
                    for task in done - {switch_wait}:
                        task.result()  # raise encoder errors
                    log.info("video connection closed")
                    break
                self._switch_event.clear()
                target = self._switch_target
                try:
                    native = self.hypr.output_size(target)
                    new_size = fit_size(*native, self.max_width)
                    self.hypr.set_tablet_output(target)
                except Exception as exc:  # noqa: BLE001 - keep showing the old output
                    log.warning("cannot switch to %s: %s", target, exc)
                    continue
                for task in (stream, watcher, ink_task):
                    if task is not None:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task
                name, size = target, new_size
                scale_to = size if size != native else None
                self._current = name
                log.info("lecture mode: now mirroring %s (%dx%d, sent as %dx%d) [switch request]", name,
                         *native, *size)
                watcher = asyncio.create_task(self._keep_mapping(name))
                writer.write(encode_video_size(*size))
                writer.write(self._scroll_model(name, size))
                if self.local_ink:
                    writer.write(encode_video_ink(0, (0, 0, 0, 0), 0.0))
                ink_task = self._start_ink(writer, name, size)
                stream = start_stream(name, scale_to)
        finally:
            mapper.aspect = aspect
            writer.close()
            self._current = None
            self._switch_event = None
            for task in (stream, closed, switch_wait, watcher, ink_task):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            self._teardown()

    def _scroll_model(self, name: str, size: tuple[int, int]) -> bytes:
        """Set the wheel gain for this output; return the scroll model message (empty if no wheel)."""
        if self.wheel is None:
            return b""
        try:
            gain_1to1 = scroll_gain_1to1(self._view, size, self.hypr.output_size(name)[0],
                                         self.hypr.output_scale(name), self.px_per_detent)
        except Exception as exc:  # noqa: BLE001 - keep the default gain, no prediction
            log.warning("cannot compute the 1:1 scroll gain: %s", exc)
            return b""
        gain = gain_1to1 if self.scroll_gain is None else self.scroll_gain
        self.wheel.scroll_gain = gain
        ratio = gain / gain_1to1
        log.info("scroll gain %.3f wheel units per point (content moves %.2f x the finger)", gain, ratio)
        return encode_video_scroll_model(ratio, self.latency_ms)

    def _start_ink(self, writer, name: str, size: tuple[int, int]):
        """Follow Saber's pen style and send it to the iPad; None if the local ink is off."""
        path = self.ink_file if self.ink_file is not None else default_path()
        if not self.local_ink or path is None:
            return None

        def scale() -> tuple[float, int]:
            return self.hypr.output_scale(name), self.hypr.output_size(name)[0]

        tracker = InkTracker(path, scale, size[0])

        def send(style) -> None:
            log.info("ink style: tool %d rgba %s width %.2f video px", style.tool, style.rgba, style.width)
            writer.write(encode_video_ink(style.tool, style.rgba, style.width))

        return asyncio.create_task(watch_ink(tracker, send))

    async def _keep_mapping(self, name: str) -> None:
        """Map the tablet to ``name`` again after every Hyprland config reload.

        A reload resets ``input.tablet.output`` to the value in the user's config.
        """

        def reapply() -> None:
            try:
                self.hypr.set_tablet_output(name)
                log.info("Hyprland reloaded its config; tablet mapped to %s again", name)
            except Exception as exc:  # noqa: BLE001 - keep watching
                log.warning("could not map the tablet again: %s", exc)

        await self.hypr.watch_reload(reapply)

    def _teardown(self) -> None:
        steps = [lambda: self.hypr.set_tablet_output("current")]
        if self.mode == "desk":
            steps.append(lambda: self.hypr.remove_output(self.desk_name))
        for step in steps:
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - best effort, also during shutdown
                log.warning("cleanup failed: %s", exc)
        log.info("display stopped, tablet mapped to the focused monitor again")


CLICK_DELAY = 0.015  # s between moving the cursor, the click and leaving proximity


async def click_at(mapper: Mapper, wheel, tap: Tap, delay: float = CLICK_DELAY) -> None:
    """Left click at the tap position: hover the tablet pen there, click on the wheel device.

    The pen only hovers (pressure 0, no ``BTN_TOUCH``), so nothing is drawn.
    Skipped while a pinch holds Ctrl.

    Parameters
    ----------
    mapper : Mapper
        Moves the cursor and scales the position like a pen sample.
    wheel : WheelMapper
        Its sink gets ``BTN_LEFT``.
    tap : Tap
        One-finger tap with its position.
    delay : float, optional
        Seconds between the steps.
    """
    if wheel.ctrl_down or not (math.isfinite(tap.x) and math.isfinite(tap.y)):
        return
    entered = mapper.hover(tap.x, tap.y)
    try:
        await asyncio.sleep(delay)
        wheel.click_press()
        try:
            await asyncio.sleep(delay)
        finally:
            wheel.click_release()
    finally:
        mapper.unhover(entered)


async def _run_display(display: Display, hello: Hello, mapper: Mapper) -> None:
    try:
        await display.run(hello, mapper)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - keep the pen session running
        log.error("display mode failed: %s", exc)


async def run_session(reader, mapper: Mapper, display: Display | None = None, wheel=None) -> None:
    """Read frames until the iPad closes the connection.

    Parameters
    ----------
    reader : asyncio.StreamReader
        Stream from the iPad.
    mapper : Mapper
        Receives every frame.
    display : Display, optional
        Started on the first version 2 hello; None means pen only.
    wheel : WheelMapper, optional
        Receives the finger gesture and tap frames; None ignores them.
    """
    display_task = None
    try:
        while True:
            frame = await read_frame(reader)
            if frame is None:
                return
            if isinstance(frame, Hello):
                log.info("iPad view %.0f x %.0f pt (%d x %d px), protocol v%d", frame.width, frame.height,
                         frame.width_px, frame.height_px, frame.version)
                if display is not None and display_task is None and frame.has_display:
                    display_task = asyncio.create_task(_run_display(display, frame, mapper))
            if isinstance(frame, Tap) and frame.fingers == 1:
                if wheel is not None and wheel.taps:
                    await click_at(mapper, wheel, frame)
            elif isinstance(frame, (Gesture, Scroll, Zoom, Tap)):
                if wheel is not None:
                    wheel.handle(frame)
            else:
                mapper.handle(frame)
    finally:
        mapper.lift()
        if wheel is not None:
            wheel.release()
        if display_task is not None:
            display_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await display_task


async def serve(connect, mapper: Mapper, once: bool = False, display: Display | None = None,
                wheel=None) -> None:
    """Connect, run a session, and reconnect with backoff forever.

    Parameters
    ----------
    connect : callable
        Coroutine function returning ``(reader, writer)``.
    mapper : Mapper
        Receives the frames.
    once : bool, optional
        Return after the first session (used by tests).
    display : Display, optional
        Virtual monitor for version 2 iPads; None means pen only.
    wheel : WheelMapper, optional
        Scroll and zoom from two-finger gestures; None ignores them.
    """
    delay = 0.5
    while True:
        try:
            reader, writer = await connect()
        except Exception as exc:  # unplugged, app not running, usbmuxd down
            log.debug("connect failed: %s", exc)
            if once:
                raise
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5.0)
            continue
        log.info("connected")
        delay = 0.5
        try:
            await run_session(reader, mapper, display, wheel)
        except (ProtocolError, asyncio.IncompleteReadError, ConnectionError) as exc:
            log.warning("session ended: %s", exc)
        finally:
            writer.close()
        log.info("disconnected")
        if once:
            return
        await asyncio.sleep(delay)
