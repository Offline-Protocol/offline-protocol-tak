# CoT test vectors

[TAK Gateway](../../README.md) · [Test coverage](../../README.md#what-is-tested) · [Contributing](../../CONTRIBUTING.md) · [License](../../LICENSE)

These events are used by the unit, end-to-end and interop tests. Their shapes
follow published examples:

- [`pli-atak.xml`](pli-atak.xml): a position report modelled on the worked example in the
  TAK Protocol Version 1 description that ships with ATAK-CIV
  (`commoncommo/core/impl/protobuf/protocol.txt`). It exercises every typed protobuf detail field (`takv`,
  `contact`, `precisionlocation`, `__group`, `status`, `track`) plus an
  element with no typed field (`uid`).
- [`geochat-all.xml`](geochat-all.xml): a GeoChat message to All Chat Rooms in the form ATAK
  writes it (the `__chat`, `chatgrp`, `link` and `remarks` elements that taky
  and FreeTAKServer parse).
- [`marker-spot.xml`](marker-spot.xml), [`route.xml`](route.xml), [`drawing-circle.xml`](drawing-circle.xml), [`emergency-911.xml`](emergency-911.xml):
  a spot-map marker, a three-point route, a circle and a 911 alert, in the
  element layout ATAK uses for those types.
- [`ping.xml`](ping.xml): the keep-alive ATAK sends to a server; the gateway never
  forwards it.

The times are from 2020. Tests move them to the present (keeping the gap
between time and stale) before use, so stale handling is tested on purpose
rather than by accident.
