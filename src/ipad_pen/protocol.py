"""Binary frames sent by the iPad app. See PROTOCOL.md."""

import asyncio
import math
import struct
from dataclasses import dataclass

MAGIC = b"IPEN"
VERSION = 4
VERSIONS = (1, 2, 3, 4)
DEFAULT_PORT = 27015
VIDEO_PORT = 27016

TYPE_HELLO = 1
TYPE_SAMPLE = 2
TYPE_BUTTON = 3
TYPE_GESTURE = 4
TYPE_SCROLL = 5
TYPE_ZOOM = 6
TYPE_TAP = 7

GESTURE_SCROLL = 1
GESTURE_ZOOM = 2
GESTURE_BEGIN = 0
GESTURE_END = 1

PHASE_DOWN = 0
PHASE_MOVE = 1
PHASE_UP = 2
PHASE_CANCEL = 3

# Every frame starts with the type byte; the struct includes it.
HELLO_HEAD = struct.Struct("<B4sH")  # type, magic, version
HELLO_V1 = struct.Struct("<B4sHff")  # + width_pt, height_pt
HELLO_V2 = struct.Struct("<B4sHffHHf")  # + width_px, height_px, scale
HELLO_SIZES = {1: HELLO_V1.size, 2: HELLO_V2.size, 3: HELLO_V2.size, 4: HELLO_V2.size}
SAMPLE = struct.Struct("<BBfffffd")  # type, phase, x, y, pressure, altitude, azimuth, t
BUTTON = struct.Struct("<BBd")  # type, button, t

GESTURE = struct.Struct("<BBB")  # type, gesture, phase (version 3)
SCROLL = struct.Struct("<Bff")  # type, dx, dy in points (version 3)
ZOOM = struct.Struct("<Bf")  # type, scale factor since the previous zoom frame (version 3)
TAP = struct.Struct("<BBff")  # type, finger count, x, y (version 4)

FRAME_SIZES = {
    TYPE_SAMPLE: SAMPLE.size, TYPE_BUTTON: BUTTON.size,
    TYPE_GESTURE: GESTURE.size, TYPE_SCROLL: SCROLL.size, TYPE_ZOOM: ZOOM.size,
    TYPE_TAP: TAP.size,
}

# Video connection: u32 length (kind byte + payload), u8 kind, payload.
VIDEO_HEADER = struct.Struct("<IB")
VIDEO_SIZE = struct.Struct("<HH")  # picture width, height in pixels
KIND_SIZE = 1
KIND_AU = 2
KIND_CONFIG = 3
KIND_INK = 4
KIND_SCROLL_MODEL = 5
VIDEO_SCROLL_MODEL = struct.Struct("<ff")  # content points per finger point, latency in ms
VIDEO_INK = struct.Struct("<BBBBBf")  # tool, r, g, b, a, width in video pixels
VIDEO_CONFIG = struct.Struct("<B")  # flags
CONFIG_LOCAL_INK = 0x01
MAX_VIDEO_FRAME = 16 << 20


class ProtocolError(Exception):
    """Raised on an unknown frame type, wrong magic or unsupported version."""


@dataclass(frozen=True)
class Hello:
    """Connection info sent once by the iPad.

    Attributes
    ----------
    version : int
        Protocol version.
    width, height : float
        Size of the drawing view in points.
    width_px, height_px : int
        Size of the view in display pixels (version 2; 0 in version 1).
    scale : float
        Display pixels per point (version 2; 0 in version 1).
    """

    version: int
    width: float
    height: float
    width_px: int = 0
    height_px: int = 0
    scale: float = 0.0

    @property
    def has_display(self) -> bool:
        """True if the iPad can show the video stream (version 2 with a pixel size)."""
        return self.version >= 2 and self.width_px > 0 and self.height_px > 0


@dataclass(frozen=True)
class Sample:
    """One Pencil sample.

    Attributes
    ----------
    phase : int
        One of ``PHASE_DOWN``, ``PHASE_MOVE``, ``PHASE_UP``, ``PHASE_CANCEL``.
    x, y : float
        Position as a fraction of the view width and height (0..1), y down.
    pressure : float
        Normalised force, 0..1.
    altitude : float
        Angle between the Pencil and the screen in radians (pi/2 = upright).
    azimuth : float
        Direction of the Pencil cap in the screen plane in radians, measured
        from the +x axis towards +y (y down).
    timestamp : float
        iPad uptime in seconds.
    """

    phase: int
    x: float
    y: float
    pressure: float
    altitude: float
    azimuth: float
    timestamp: float


@dataclass(frozen=True)
class Button:
    """A momentary button press (Pencil double tap).

    Attributes
    ----------
    button : int
        Button number, 0 = double tap.
    timestamp : float
        iPad uptime in seconds.
    """

    button: int
    timestamp: float


@dataclass(frozen=True)
class Gesture:
    """Start or end of a two-finger gesture (version 3).

    Attributes
    ----------
    gesture : int
        ``GESTURE_SCROLL`` or ``GESTURE_ZOOM``.
    phase : int
        ``GESTURE_BEGIN`` or ``GESTURE_END`` (also sent when the gesture is cancelled).
    """

    gesture: int
    phase: int


@dataclass(frozen=True)
class Scroll:
    """Two-finger pan since the previous scroll frame (version 3).

    Attributes
    ----------
    dx, dy : float
        Finger movement in iPad points, y down. Content follows the fingers.
    """

    dx: float
    dy: float


@dataclass(frozen=True)
class Zoom:
    """Pinch since the previous zoom frame (version 3).

    Attributes
    ----------
    scale : float
        Factor, 1.0 = no change, above 1 = fingers moved apart (zoom in).
    """

    scale: float


@dataclass(frozen=True)
class Tap:
    """A tap of several fingers at once (version 4).

    Attributes
    ----------
    fingers : int
        Number of fingers: 1 (click), 2 (undo) or 3 (redo).
    x, y : float
        Centre of the tap as a fraction of the picture (view without video),
        the same coordinates as a Pencil sample. Only a click uses it.
    """

    fingers: int
    x: float = 0.0
    y: float = 0.0


Frame = Hello | Sample | Button | Gesture | Scroll | Zoom | Tap


def encode(frame: Frame) -> bytes:
    """Encode a frame to bytes.

    Parameters
    ----------
    frame : Hello, Sample, Button, Gesture, Scroll, Zoom or Tap
        Frame to encode.

    Returns
    -------
    bytes
        The wire representation.
    """
    if isinstance(frame, Hello):
        if frame.version == 1:
            return HELLO_V1.pack(TYPE_HELLO, MAGIC, 1, frame.width, frame.height)
        return HELLO_V2.pack(TYPE_HELLO, MAGIC, frame.version, frame.width, frame.height,
                             frame.width_px, frame.height_px, frame.scale)
    if isinstance(frame, Sample):
        return SAMPLE.pack(
            TYPE_SAMPLE, frame.phase, frame.x, frame.y, frame.pressure,
            frame.altitude, frame.azimuth, frame.timestamp,
        )
    if isinstance(frame, Button):
        return BUTTON.pack(TYPE_BUTTON, frame.button, frame.timestamp)
    if isinstance(frame, Gesture):
        return GESTURE.pack(TYPE_GESTURE, frame.gesture, frame.phase)
    if isinstance(frame, Scroll):
        return SCROLL.pack(TYPE_SCROLL, frame.dx, frame.dy)
    if isinstance(frame, Zoom):
        return ZOOM.pack(TYPE_ZOOM, frame.scale)
    if isinstance(frame, Tap):
        return TAP.pack(TYPE_TAP, frame.fingers, frame.x, frame.y)
    raise TypeError(f"not a frame: {frame!r}")


def decode(data: bytes) -> Frame:
    """Decode one complete frame.

    Parameters
    ----------
    data : bytes
        Exactly one frame, starting with the type byte.

    Returns
    -------
    Hello, Sample, Button, Gesture, Scroll, Zoom or Tap
        The decoded frame.

    Raises
    ------
    ProtocolError
        If the type, magic or version is not supported.
    """
    kind = data[0]
    if kind == TYPE_HELLO:
        _, magic, version = HELLO_HEAD.unpack_from(data)
        if magic != MAGIC:
            raise ProtocolError(f"bad magic {magic!r}")
        if version not in VERSIONS:
            raise ProtocolError(f"unsupported protocol version {version}")
        if version == 1:
            return Hello(1, *HELLO_V1.unpack(data)[3:])
        return Hello(version, *HELLO_V2.unpack(data)[3:])
    if kind == TYPE_SAMPLE:
        return Sample(*SAMPLE.unpack(data)[1:])
    if kind == TYPE_BUTTON:
        return Button(*BUTTON.unpack(data)[1:])
    if kind == TYPE_GESTURE:
        return Gesture(*GESTURE.unpack(data)[1:])
    if kind == TYPE_SCROLL:
        return Scroll(*SCROLL.unpack(data)[1:])
    if kind == TYPE_ZOOM:
        return Zoom(*ZOOM.unpack(data)[1:])
    if kind == TYPE_TAP:
        return Tap(*TAP.unpack(data)[1:])
    raise ProtocolError(f"unknown frame type {kind}")


async def read_frame(reader) -> Frame | None:
    """Read one frame from an asyncio stream.

    Parameters
    ----------
    reader : asyncio.StreamReader
        Stream from the iPad.

    Returns
    -------
    Hello, Sample, Button, Gesture, Scroll, Zoom, Tap or None
        The frame, or None at a clean end of stream.
    """
    head = await reader.read(1)
    if not head:
        return None
    if head[0] == TYPE_HELLO:
        # The hello size depends on the version that follows the magic.
        head += await reader.readexactly(HELLO_HEAD.size - 1)
        _, magic, version = HELLO_HEAD.unpack(head)
        if magic != MAGIC:
            raise ProtocolError(f"bad magic {magic!r}")
        if version not in HELLO_SIZES:
            raise ProtocolError(f"unsupported protocol version {version}")
        rest = await reader.readexactly(HELLO_SIZES[version] - HELLO_HEAD.size)
        return decode(head + rest)
    size = FRAME_SIZES.get(head[0])
    if size is None:
        raise ProtocolError(f"unknown frame type {head[0]}")
    rest = await reader.readexactly(size - 1)
    return decode(head + rest)


def encode_video(au: bytes) -> bytes:
    """Frame one access unit for the video connection.

    Parameters
    ----------
    au : bytes
        One H.264 access unit in Annex-B format.

    Returns
    -------
    bytes
        Header (``u32`` length, kind 2) followed by the access unit.
    """
    return VIDEO_HEADER.pack(len(au) + 1, KIND_AU) + au


def encode_video_size(width: int, height: int) -> bytes:
    """Frame the picture size message (sent before the first access unit).

    Parameters
    ----------
    width, height : int
        Picture size in pixels.

    Returns
    -------
    bytes
        Header (``u32`` length, kind 1) followed by ``u16`` width and height.
    """
    return VIDEO_HEADER.pack(VIDEO_SIZE.size + 1, KIND_SIZE) + VIDEO_SIZE.pack(width, height)


def encode_video_config(local_ink: bool = True) -> bytes:
    """Frame the config message (sent once, first, after the video connection opens).

    Parameters
    ----------
    local_ink : bool, optional
        The iPad draws the current stroke itself until the video shows it.

    Returns
    -------
    bytes
        Header (``u32`` length, kind 3) followed by the ``u8`` flags.
    """
    flags = CONFIG_LOCAL_INK if local_ink else 0
    return VIDEO_HEADER.pack(VIDEO_CONFIG.size + 1, KIND_CONFIG) + VIDEO_CONFIG.pack(flags)


async def read_video_frame(reader) -> tuple[int, bytes] | None:
    """Read one message from the video connection.

    Parameters
    ----------
    reader : asyncio.StreamReader
        Video stream.

    Returns
    -------
    (int, bytes) or None
        ``(kind, payload)``, or None at a clean end of stream.

    Raises
    ------
    ProtocolError
        If the length is out of range or the kind is unknown.
    """
    try:
        head = await reader.readexactly(VIDEO_HEADER.size)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise
    size, kind = VIDEO_HEADER.unpack(head)
    if size < 2 or size > MAX_VIDEO_FRAME:
        raise ProtocolError(f"bad video frame length {size}")
    if kind not in (KIND_SIZE, KIND_AU, KIND_CONFIG, KIND_INK, KIND_SCROLL_MODEL):
        raise ProtocolError(f"unknown video message kind {kind}")
    return kind, await reader.readexactly(size - 1)


def encode_video_ink(tool: int, rgba: tuple[int, int, int, int], width: float) -> bytes:
    """Frame the ink style message (kind 4).

    Parameters
    ----------
    tool : int
        0 default grey, 1 pen, 2 highlighter, 3 eraser (no local ink).
    rgba : tuple of int
        Colour, four values 0..255.
    width : float
        Stroke width in video pixels.

    Returns
    -------
    bytes
        Header (``u32`` length, kind 4) followed by ``u8`` tool, ``u8`` r, g, b, a, ``f32`` width.
    """
    return VIDEO_HEADER.pack(VIDEO_INK.size + 1, KIND_INK) + VIDEO_INK.pack(tool, *rgba, width)


def encode_video_scroll_model(ratio_points: float, latency_ms: float = 100.0) -> bytes:
    """Frame the scroll model message (kind 5).

    Parameters
    ----------
    ratio_points : float
        How far the content moves in iPad points per point of finger movement
        (1.0 when the scroll is 1:1).
    latency_ms : float, optional
        Time the real picture needs to show a scroll step.

    Returns
    -------
    bytes
        Header (``u32`` length, kind 5) followed by two ``f32``.
    """
    return (VIDEO_HEADER.pack(VIDEO_SCROLL_MODEL.size + 1, KIND_SCROLL_MODEL)
            + VIDEO_SCROLL_MODEL.pack(ratio_points, latency_ms))


def tilt_degrees(altitude: float, azimuth: float) -> tuple[float, float]:
    """Convert Pencil altitude and azimuth to evdev tilt angles.

    Parameters
    ----------
    altitude : float
        Angle between the Pencil and the screen in radians (pi/2 = upright).
    azimuth : float
        Direction of the Pencil cap in the screen plane in radians, from +x
        towards +y (y down).

    Returns
    -------
    tilt_x, tilt_y : float
        Tilt in degrees, -90..90. Positive when the top of the pen leans
        towards +x (right) or +y (down), as in ``ABS_TILT_X``/``ABS_TILT_Y``.
    """
    c = math.cos(altitude)
    s = max(math.sin(altitude), 1e-6)  # flat pen: avoid atan2(tiny, 0)
    tx = math.degrees(math.atan2(c * math.cos(azimuth), s))
    ty = math.degrees(math.atan2(c * math.sin(azimuth), s))
    return max(-90.0, min(90.0, tx)), max(-90.0, min(90.0, ty))
