"""Panel configuration for the Visonic integration (PowerMaster installer settings).

The package talks to the panel over the same ESP serial stream the integration uses and
exposes reading and writing of panel settings, device enrolment and device removal.

Layout:

* ``frames``       wire frames: build, parse, stream reassembly, log redaction
* ``transport``    asyncio TCP link to the ESP stream
* ``settings_map`` the per-panel settings map (a JSON description of the panel's settings)
* ``engine``       sessions, verified reads and writes, enrol and remove flows
* ``hass_*``       Home Assistant glue (the only modules that import Home Assistant)

Everything except ``hass_*`` is standard library only, so it also runs from a CLI and
under pytest without Home Assistant.

This file must stay free of imports. The base integration only reaches into this package
from guarded hooks, so a fault in here can never stop the alarm integration loading.
"""
