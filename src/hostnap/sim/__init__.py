"""A simulated Proxmox VE host with everything around it: cluster, guests, BMC, smart plug,
SSH targets and mains power.

``world.World`` holds the truth. Each interface module shows its own, possibly wrong, view of it
through the ports of ``hostnap.ports`` (in process, on a fake clock) or through real sockets
(``servers``). ``crash`` cuts the controller off at any side effect and ``invariants`` compares
what hostnap claims with what is true.
"""
