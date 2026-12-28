# SPDX-License-Identifier: AGPL-3.0-only
"""Cursor-on-Target events: parse CoT XML, write it back, and read the fields
the gateway decides on (uid, type, time, stale).

The event is kept as typed attributes plus the inner XML of ``<detail>`` as a
string, so a detail the gateway does not understand passes through unchanged.
"""

from __future__ import annotations

import math
import re
import time as _time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from xml.sax.saxutils import escape, quoteattr

from defusedxml import ElementTree as SafeET

#: The value CoT uses for an unknown height or error.
UNKNOWN = 9999999.0

#: The detail element the gateway stamps on events it emits, so another
#: gateway (or this one) can tell that an event already crossed the mesh.
FLOW_TAGS = "_flow-tags_"
FLOW_TAG_PREFIX = "opTak"

#: Deepest element nesting accepted in an event (``<event>`` is level 1).
#: Real CoT nests a handful of levels; this keeps a crafted event from
#: exhausting the recursion limit of the XML serializer.
MAX_DEPTH = 32
#: Largest magnitude accepted for hae, ce and le (metres). The CoT
#: "unknown" value 9999999 fits.
MAX_METRES = 1e8
#: Longest uid accepted. Real uids are UUIDs, device ids and GeoChat ids
#: of about 100 characters; the bound keeps a hostile sender from filling
#: memory through the per-uid caches.
MAX_UID_CHARS = 1024
#: Longest type, how, access, qos and opex accepted.
MAX_TYPE_CHARS = 128
MAX_ATTR_CHARS = 256
#: Times outside this range (ms since the epoch, up to the year 9999) are refused.
MAX_TIME_MS = 253_402_300_799_999


class CotError(ValueError):
    """The input is not a usable CoT event."""


#: XML whitespace. str.strip() with no argument also removes U+00A0 and the
#: other Unicode spaces, which are content in XML.
XML_SPACE = " \t\r\n"


def now_ms() -> int:
    return int(_time.time() * 1000)


def parse_time(value: str | None, attr: str) -> int:
    """CoT time (W3C dateTime, normally UTC with a ``Z``) to ms since the epoch."""
    if not value:
        raise CotError(f"event has no {attr} attribute")
    text = value.strip()
    try:
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        # Python accepts at most 6 fractional digits; CoT writers sometimes send more.
        if "." in text:
            head, _, rest = text.partition(".")
            digits = ""
            i = 0
            while i < len(rest) and rest[i].isdigit():
                digits += rest[i]
                i += 1
            text = f"{head}.{(digits + '000000')[:6]}{rest[i:]}"
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise CotError(f"{attr}={value!r} is not a CoT time") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(round(parsed.timestamp() * 1000))


def format_time(ms: int) -> str:
    """ms since the epoch to the CoT form ATAK writes: ``2020-02-08T18:10:44.000Z``."""
    moment = datetime.fromtimestamp(ms / 1000, tz=UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def _num(value: float) -> str:
    """Shortest text that reads back as the same float."""
    value = float(value)
    if math.isfinite(value) and abs(value) < 1e15 and value == int(value):
        return f"{value:.1f}"
    return repr(value)


def _float_attr(elem: ET.Element, name: str, default: float | None) -> float:
    raw = elem.get(name)
    if raw is None or raw.strip() == "":
        if default is None:
            raise CotError(f"point has no {name}")
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise CotError(f"point {name}={raw!r} is not a number") from exc


def check_point(lat: float, lon: float, hae: float, ce: float, le: float) -> None:
    """Refuse coordinates no TAK client can place: NaN, infinity, latitude
    outside [-90, 90], longitude outside [-180, 180], or a height or error
    of absurd size."""
    for name, value in (("lat", lat), ("lon", lon), ("hae", hae), ("ce", ce), ("le", le)):
        if not math.isfinite(value):
            raise CotError(f"point {name}={value!r} is not a finite number")
    if not -90.0 <= lat <= 90.0:
        raise CotError(f"point lat={lat!r} is outside -90..90")
    if not -180.0 <= lon <= 180.0:
        raise CotError(f"point lon={lon!r} is outside -180..180")
    for name, value in (("hae", hae), ("ce", ce), ("le", le)):
        if abs(value) > MAX_METRES:
            raise CotError(f"point {name}={value!r} is out of range")


def check_times(time_ms: int, start_ms: int, stale_ms: int) -> None:
    for name, value in (("time", time_ms), ("start", start_ms), ("stale", stale_ms)):
        if not 0 <= value <= MAX_TIME_MS:
            raise CotError(f"event {name} is out of range")
    if stale_ms == 0:
        # TAK protobuf cannot carry a stale time of 0 (it reads as "none").
        raise CotError("event has no stale time")


#: Characters XML 1.0 cannot hold, even escaped. TAK protobuf strings can
#: carry them, so they are refused where protobuf enters.
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def check_xml_text(value: str | None, name: str) -> None:
    if value and _NOT_XML.search(value):
        raise CotError(f"{name} holds a character XML cannot carry")


def check_identity(event: CotEvent) -> None:
    """Bounds on the event's own strings, for XML and protobuf alike."""
    if len(event.uid) > MAX_UID_CHARS:
        raise CotError(f"uid is longer than {MAX_UID_CHARS} characters")
    if len(event.type) > MAX_TYPE_CHARS:
        raise CotError(f"type is longer than {MAX_TYPE_CHARS} characters")
    for name in ("how", "access", "qos", "opex", "version"):
        value = getattr(event, name)
        if value and len(value) > MAX_ATTR_CHARS:
            raise CotError(f"{name} is longer than {MAX_ATTR_CHARS} characters")


def element_depth(root: ET.Element) -> int:
    """Nesting depth of an element tree, without recursion."""
    deepest = 0
    stack = [(root, 1)]
    while stack:
        elem, depth = stack.pop()
        deepest = max(deepest, depth)
        if depth > MAX_DEPTH:
            return depth
        stack.extend((child, depth + 1) for child in elem)
    return deepest


def check_detail_xml(detail_xml: str | None) -> None:
    """The inner XML of a detail must be well-formed and not too deep."""
    if not detail_xml:
        return
    try:
        detail = SafeET.fromstring(f"<detail>{detail_xml}</detail>")
    except ET.ParseError as exc:
        raise CotError(f"detail is not well-formed XML: {exc}") from exc
    except RecursionError as exc:
        raise CotError("detail is nested too deeply") from exc
    except Exception as exc:  # defusedxml refusals (entities, DTDs)
        raise CotError(f"refused detail XML: {exc}") from exc
    # +1: the detail sits under <event> in the full event.
    if element_depth(detail) + 1 > MAX_DEPTH:
        raise CotError(f"detail is nested deeper than {MAX_DEPTH} levels")


@dataclass
class CotEvent:
    uid: str
    type: str
    time_ms: int
    start_ms: int
    stale_ms: int
    how: str = "m-g"
    lat: float = 0.0
    lon: float = 0.0
    hae: float = UNKNOWN
    ce: float = UNKNOWN
    le: float = UNKNOWN
    access: str | None = None
    qos: str | None = None
    opex: str | None = None
    version: str = "2.0"
    #: Inner XML of ``<detail>`` (the children, serialized), or None when the
    #: event has no detail element.
    detail_xml: str | None = None
    #: Size of the encoding this event arrived in, for the size limit.
    wire_size: int = field(default=0, compare=False)

    # -- identity -----------------------------------------------------------

    @property
    def dedup_key(self) -> tuple[str, int]:
        """Two copies of one event share uid and time; an update changes time."""
        return (self.uid, self.time_ms)

    def is_stale(self, now: int | None = None, margin_ms: int = 0) -> bool:
        return self.stale_ms <= (now_ms() if now is None else now) + margin_ms

    # -- detail helpers -----------------------------------------------------

    def detail_element(self) -> ET.Element:
        """The detail as an element (an empty one when there is none)."""
        if not self.detail_xml:
            return ET.Element("detail")
        try:
            return SafeET.fromstring(f"<detail>{self.detail_xml}</detail>")
        except ET.ParseError as exc:
            raise CotError(f"detail is not well-formed XML: {exc}") from exc

    def flow_tags(self) -> dict[str, str]:
        if not self.detail_xml or FLOW_TAGS not in self.detail_xml:
            return {}
        tags = self.detail_element().find(FLOW_TAGS)
        return dict(tags.attrib) if tags is not None else {}

    def addressed(self) -> bool:
        """Whether the event is meant for particular people rather than everyone:
        a ``<marti><dest>`` list, or a GeoChat to a person or a team rather than
        All Chat Rooms. The gateway cannot route those, so by default it keeps
        them off the mesh and off its other local clients."""
        if not self.detail_xml or ("marti" not in self.detail_xml and "__chat" not in self.detail_xml):
            return False
        detail = self.detail_element()
        if detail.find("marti/dest") is not None:
            return True
        chat = detail.find("__chat")
        return chat is not None and chat.get("chatroom", "All Chat Rooms") != "All Chat Rooms"

    def crossed_gateway(self) -> bool:
        """Whether an Offline Protocol TAK gateway already emitted this event."""
        return any(k.startswith(FLOW_TAG_PREFIX) for k in self.flow_tags())

    def with_flow_tag(self, gateway_id: str, at_ms: int | None = None) -> CotEvent:
        """A copy whose detail carries this gateway's flow tag."""
        key = FLOW_TAG_PREFIX + "".join(c if c.isalnum() else "_" for c in gateway_id)[:48]
        detail = self.detail_element()
        tags = detail.find(FLOW_TAGS)
        if tags is None:
            tags = ET.SubElement(detail, FLOW_TAGS)
        tags.set(key, format_time(now_ms() if at_ms is None else at_ms))
        return replace(self, detail_xml=_inner_xml(detail))

    # -- XML ----------------------------------------------------------------

    def to_xml(self, declaration: bool = True) -> bytes:
        attrs = [
            ("version", self.version or "2.0"),
            ("uid", self.uid),
            ("type", self.type),
        ]
        for name in ("access", "qos", "opex"):
            value = getattr(self, name)
            if value:
                attrs.append((name, value))
        attrs += [
            ("time", format_time(self.time_ms)),
            ("start", format_time(self.start_ms)),
            ("stale", format_time(self.stale_ms)),
            ("how", self.how or "m-g"),
        ]
        head = "<event " + " ".join(f"{k}={quoteattr(v)}" for k, v in attrs) + ">"
        point = (
            f'<point lat="{_num(self.lat)}" lon="{_num(self.lon)}" hae="{_num(self.hae)}" '
            f'ce="{_num(self.ce)}" le="{_num(self.le)}"/>'
        )
        detail = f"<detail>{self.detail_xml}</detail>" if self.detail_xml is not None else ""
        body = head + point + detail + "</event>"
        if declaration:
            body = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + body
        return body.encode("utf-8")


def _inner_xml(elem: ET.Element) -> str:
    # The text before the first child is escaped here; ET.tostring escapes
    # each child and the text after it.
    parts = [escape(elem.text)] if elem.text and elem.text.strip(XML_SPACE) else []
    for child in elem:
        parts.append(ET.tostring(child, encoding="unicode"))
    return "".join(parts)


def parse_xml(data: bytes | str) -> CotEvent:
    """Parse one CoT XML event. Raises CotError for anything unusable."""
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    try:
        root = SafeET.fromstring(raw)
    except ET.ParseError as exc:
        raise CotError(f"not well-formed XML: {exc}") from exc
    except RecursionError as exc:
        raise CotError("event is nested too deeply") from exc
    except Exception as exc:  # defusedxml refusals (entities, DTDs)
        raise CotError(f"refused XML: {exc}") from exc
    if element_depth(root) > MAX_DEPTH:
        raise CotError(f"event is nested deeper than {MAX_DEPTH} levels")
    if root.tag != "event":
        raise CotError(f"root element is <{root.tag}>, not <event>")
    # Never forward an event with handling instructions stripped on conversion.
    for attr in root.attrib:
        name = attr.rsplit("}", 1)[-1].lower().replace("_", "").replace("-", "")
        if name in ("caveat", "releasableto"):
            raise CotError("unsupported event handling attribute")
    uid = root.get("uid")
    etype = root.get("type")
    if not uid:
        raise CotError("event has no uid")
    if not etype:
        raise CotError("event has no type")
    time_ms = parse_time(root.get("time"), "time")
    start_raw = root.get("start")
    start_ms = parse_time(start_raw, "start") if start_raw else time_ms
    stale_ms = parse_time(root.get("stale"), "stale")
    point = root.find("point")
    if point is None:
        raise CotError("event has no point")
    detail = root.find("detail")
    check_times(time_ms, start_ms, stale_ms)
    lat = _float_attr(point, "lat", None)
    lon = _float_attr(point, "lon", None)
    hae = _float_attr(point, "hae", UNKNOWN)
    ce = _float_attr(point, "ce", UNKNOWN)
    le = _float_attr(point, "le", UNKNOWN)
    check_point(lat, lon, hae, ce, le)
    try:
        detail_xml = _inner_xml(detail) if detail is not None else None
    except RecursionError as exc:  # depth is checked above; belt and braces
        raise CotError("event is nested too deeply") from exc
    event = CotEvent(
        uid=uid,
        type=etype,
        time_ms=time_ms,
        start_ms=start_ms,
        stale_ms=stale_ms,
        how=root.get("how") or "m-g",
        lat=lat,
        lon=lon,
        hae=hae,
        ce=ce,
        le=le,
        access=root.get("access"),
        qos=root.get("qos"),
        opex=root.get("opex"),
        version=root.get("version") or "2.0",
        detail_xml=detail_xml,
        wire_size=len(raw),
    )
    check_identity(event)
    return event


def make_event(
    uid: str,
    etype: str,
    lat: float,
    lon: float,
    *,
    stale_s: float = 120.0,
    how: str = "m-g",
    detail_xml: str | None = None,
    at_ms: int | None = None,
) -> CotEvent:
    """Build an event stamped now (used for the gateway's own SA and control)."""
    t = now_ms() if at_ms is None else at_ms
    return CotEvent(
        uid=uid,
        type=etype,
        time_ms=t,
        start_ms=t,
        stale_ms=t + int(stale_s * 1000),
        how=how,
        lat=lat,
        lon=lon,
        detail_xml=detail_xml,
    )
