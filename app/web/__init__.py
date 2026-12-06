"""HTTP and WebSocket layer.

* ``schemas``    - request bodies accepted by the JSON API.
* ``services``   - shared operations used by more than one router (alerts, pairing, settings).
* ``templating`` - Jinja2 environment and the common page context.
* ``api``        - JSON API (``/healthz``, ``/api/...``).
* ``ingest``     - WebSocket ingestion (``/ws/ingest``) for phones and the simulator.
* ``dashboard``  - server-rendered guardian dashboard (Jinja2 + HTMX).

Detection and alerting only: no route replies to, contacts or engages the other party, and no
route submits reports anywhere automatically.
"""
