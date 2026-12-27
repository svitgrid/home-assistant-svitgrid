"""Matter Wi-Fi sockets served through Home Assistant's own Matter integration.

Svitgrid runs no Matter controller here. It asks Home Assistant's `matter`
integration to commission, read and switch the devices, so a socket joins Home
Assistant's fabric and the user sees it there too.

- `clusters.py`: the clusters read, their units, the choice of endpoints and
  the check of a setup code. No Home Assistant import.
- `adapter.py`: the only module that touches the `matter` integration.
- `host.py`: `MatterHost`, the socket list, the readings and the pairing.
- `setup.py`: builds the host for a config entry.
"""
