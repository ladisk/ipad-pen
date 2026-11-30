"""Command line entry point ``ipad-pen``."""

import argparse
import asyncio
import contextlib
import functools
import logging
import shutil
import signal

from ipad_pen.daemon import Display, open_tcp, open_usbmux, serve
from ipad_pen.hyprland import Hyprland
from ipad_pen.protocol import DEFAULT_PORT, VIDEO_PORT
from ipad_pen.tablet import Mapper
from ipad_pen.video import find_render_node, gsr_argv, wf_recorder_argv
from ipad_pen.wheel import DEVICE_SLUG, FLUTTER_PX_PER_DETENT, PINCH_GAIN, SCROLL_GAIN, WheelMapper

log = logging.getLogger("ipad_pen")


def parse_aspect(text: str) -> float:
    """Parse ``W:H`` (for example ``16:9``) to a ratio.

    Parameters
    ----------
    text : str
        Aspect ratio as ``W:H`` or a plain number.

    Returns
    -------
    float
        Width divided by height.
    """
    if ":" in text:
        w, h = text.split(":", 1)
        return float(w) / float(h)
    return float(text)


def parse_size(text: str) -> tuple[int, int]:
    """Parse ``WxH`` (for example ``2732x2048``).

    Parameters
    ----------
    text : str
        Size as ``WxH``.

    Returns
    -------
    (int, int)
        Width and height.
    """
    w, h = text.lower().split("x", 1)
    return int(w), int(h)


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    p = argparse.ArgumentParser(prog="ipad-pen", description="iPad + Apple Pencil as a USB pen tablet.")
    p.add_argument("--udid", help="iPad UDID (default: first iPad on USB)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"app port on the iPad (default {DEFAULT_PORT})")
    p.add_argument("--tcp", metavar="HOST:PORT", help="connect to a plain TCP endpoint instead (testing)")
    p.add_argument("--aspect", type=parse_aspect, metavar="W:H",
                   help="pen-only mode: use the centred part of the iPad with this aspect ratio, e.g. 16:9")
    p.add_argument("--pressure", action="store_true",
                   help="send the Pencil's pressure (default: constant full pressure, constant line width)")
    p.add_argument("--mode", choices=("lecture", "desk"), default="lecture",
                   help="lecture: mirror a real output (default); desk: the iPad is an extra virtual monitor")
    p.add_argument("--output", default="auto",
                   help="lecture mode: output to mirror (default auto = the focused output when the iPad connects)")
    p.add_argument("--max-width", type=int, default=1920, help="lecture mode: scale the picture to at most this width")
    p.add_argument("--desk-size", type=parse_size, default=(1366, 1024), metavar="WxH",
                   help="desk mode: virtual monitor size (default 1366x1024; 2732x2048 is sharp)")
    p.add_argument("--desk-scale", type=float,
                   help="desk mode: monitor scale (default: width / 1366, so the layout stays 1366x1024)")
    p.add_argument("--desk-name", default="IPAD", help="desk mode: name of the virtual monitor (default IPAD)")
    p.add_argument("--scroll-gain", type=float, default=None,
                   help="two-finger scroll: wheel units (120 = one detent) per iPad point (default: computed so the "
                        "content moves exactly as far as the fingers; negative inverts; an explicit value "
                        "breaks the 1:1 and the iPad shift is scaled to it)")
    p.add_argument("--scroll-px-per-detent", type=float, default=FLUTTER_PX_PER_DETENT,
                   help="logical pixels one wheel detent scrolls in the app, for the 1:1 gain "
                        f"(default {FLUTTER_PX_PER_DETENT:g}, Flutter/Saber)")
    p.add_argument("--scroll-latency-ms", type=float, default=100.0,
                   help="video round trip the iPad bridges with its local scroll shift (default 100)")
    p.add_argument("--pinch-gain", type=float, default=PINCH_GAIN,
                   help=f"pinch zoom: wheel units per unit of ln(scale) (default {PINCH_GAIN:g}; negative inverts)")
    p.add_argument("--no-gestures", action="store_true", help="ignore two-finger scroll and pinch")
    p.add_argument("--no-taps", action="store_true",
                   help="ignore two-finger (undo) and three-finger (redo) taps")
    p.add_argument("--no-display", action="store_true", help="pen only: no video on the iPad")
    p.add_argument("--no-local-ink", action="store_true",
                   help="the iPad does not draw the current stroke itself (only the video shows it)")
    p.add_argument("--video-port", type=int, default=VIDEO_PORT, help=f"video port on the iPad (default {VIDEO_PORT})")
    p.add_argument("--bitrate", type=float, default=20.0, help="video bit rate in Mbit/s (default 20)")
    p.add_argument("--render-node", help="VAAPI device (default: the Intel GPU)")
    p.add_argument("--recorder", default="wf-recorder", help="wf-recorder executable")
    p.add_argument("--capture", choices=("gpu-screen-recorder", "wf-recorder"), default="gpu-screen-recorder",
                   help="lecture mode capture program (default gpu-screen-recorder: light for Hyprland; "
                        "falls back to wf-recorder if missing or failing). Desk mode always uses wf-recorder")
    p.add_argument("--gsr", default="gpu-screen-recorder", help="gpu-screen-recorder executable")
    p.add_argument("--once", action="store_true", help="exit after the first connection ends")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def make_display(args: argparse.Namespace, connect_video, hypr=None, encoder_argv=None, wheel=None) -> Display | None:
    """Build the display mode, or None for pen only.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command line.
    connect_video : coroutine function
        Opens the video connection.
    hypr : Hyprland, optional
        Default is a real ``Hyprland``.
    encoder_argv : callable, optional
        ``encoder_argv(output_name, size)``; default runs wf-recorder with VAAPI.
    wheel : WheelMapper, optional
        Gets the computed scroll gain; the iPad gets the scroll model.
    """
    if args.no_display:
        return None
    fallback_argv = None
    if encoder_argv is None:
        use_gsr = args.capture == "gpu-screen-recorder" and args.mode == "lecture"
        if use_gsr and shutil.which(args.gsr) is None:
            log.warning("%s not found; using wf-recorder", args.gsr)
            use_gsr = False
        if not use_gsr and shutil.which(args.recorder) is None:
            log.error("%s not found; pen only (install it: sudo pacman -S wf-recorder)", args.recorder)
            return None
        node = args.render_node or find_render_node()

        def wf_argv(output: str, size: tuple[int, int] | None) -> list[str]:
            return wf_recorder_argv(output, render_node=node, bitrate_mbit=args.bitrate, program=args.recorder,
                                    size=size)

        if use_gsr:
            def encoder_argv(output: str, size: tuple[int, int] | None) -> list[str]:
                return gsr_argv(output, bitrate_mbit=args.bitrate, size=size, program=args.gsr)

            if shutil.which(args.recorder) is not None:
                fallback_argv = wf_argv
        else:
            encoder_argv = wf_argv
    if hypr is None:
        from ipad_pen.hyprland import Hyprland

        hypr = Hyprland()
    desk_scale = args.desk_scale or max(1.0, round(args.desk_size[0] / 1366 * 4) / 4)
    return Display(hypr, connect_video, encoder_argv, mode=args.mode, output=args.output,
                   max_width=args.max_width, desk_name=args.desk_name, desk_size=args.desk_size,
                   desk_scale=desk_scale, local_ink=not args.no_local_ink, fallback_argv=fallback_argv, wheel=wheel,
                   scroll_gain=args.scroll_gain, px_per_detent=args.scroll_px_per_detent,
                   latency_ms=args.scroll_latency_ms)


async def keep_layout(hypr, device: str, layout: str = "us") -> None:
    """Pin the US keyboard layout of the virtual device, now and after every config reload.

    The taps send the key code of Z; on a Slovenian layout that key is Y.
    Errors are logged, never raised.

    Parameters
    ----------
    hypr : Hyprland
        Applies the per-device setting and reports config reloads.
    device : str
        Hyprland name of the virtual keyboard.
    layout : str, optional
        XKB layout name.
    """

    def apply() -> None:
        try:
            hypr.set_device_layout(device, layout)
        except Exception as exc:  # noqa: BLE001 - keep running
            log.warning("could not pin the %s layout of %s: %s", layout, device, exc)

    await asyncio.to_thread(apply)
    await hypr.watch_reload(apply)


async def run(args: argparse.Namespace, sink=None, hypr=None, encoder_argv=None, wheel_sink=None) -> None:
    """Run the daemon.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command line.
    sink : object, optional
        Event sink; default is a new ``UInputSink``.
    hypr : Hyprland, optional
        For tests; default is a real ``Hyprland``.
    encoder_argv : callable, optional
        For tests; default runs wf-recorder.
    wheel_sink : object, optional
        For tests; default is a new ``WheelSink`` (only when ``sink`` is also
        the default), so a test with a fake tablet never creates a real device.
    """
    # SIGTERM (systemctl stop) cancels the main task, so the virtual monitor is removed.
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, main_task.cancel)
    display = None
    switch_tasks: set = set()

    def on_usr1() -> None:
        if display is None:
            log.info("switch request ignored: no display")
            return
        task = asyncio.create_task(display.switch_to_focused())
        switch_tasks.add(task)
        task.add_done_callback(switch_tasks.discard)

    loop.add_signal_handler(signal.SIGUSR1, on_usr1)
    own_sink = sink is None
    own_wheel = False
    if own_sink:
        from ipad_pen.tablet import UInputSink

        sink = UInputSink()
        if wheel_sink is None and not args.no_gestures:
            from ipad_pen.wheel import WheelSink

            try:
                wheel_sink = WheelSink()
                own_wheel = True
            except Exception as exc:  # noqa: BLE001 - the pen works without it
                log.error("cannot create the scroll device (%s); two-finger gestures are off", exc)
    wheel = None
    if wheel_sink is not None and not args.no_gestures:
        wheel = WheelMapper(wheel_sink, SCROLL_GAIN if args.scroll_gain is None else args.scroll_gain, args.pinch_gain, taps=not args.no_taps)
    if args.tcp:
        host, port = args.tcp.rsplit(":", 1)
        connect = functools.partial(open_tcp, host, int(port))
        connect_video = functools.partial(open_tcp, host, args.video_port)
    else:
        connect = functools.partial(open_usbmux, args.port, args.udid)
        connect_video = functools.partial(open_usbmux, args.video_port, args.udid)
    if hypr is None:
        hypr = Hyprland()
    display = make_display(args, connect_video, hypr, encoder_argv, wheel=wheel)
    pin_task = None
    if wheel is not None and wheel.taps:
        pin_task = asyncio.create_task(keep_layout(hypr, DEVICE_SLUG))
    try:
        await serve(connect, Mapper(sink, args.aspect, pressure=args.pressure), once=args.once, display=display, wheel=wheel)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        loop.remove_signal_handler(signal.SIGUSR1)
        if pin_task is not None:
            pin_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pin_task
        if wheel is not None:
            wheel.release()
        if own_wheel:
            wheel_sink.close()
        if own_sink:
            sink.close()


def main(argv: list[str] | None = None) -> None:
    """Entry point."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(run(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
