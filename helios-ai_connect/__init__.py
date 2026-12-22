"""Helios-Ai Connect subsystem.

This package adds the local gateway, device registry, pairing flow, and
protocol definitions used by Helios-Ai to reach companion devices.
"""

from .service import Helios-AiConnectService, get_service

__all__ = ["Helios-AiConnectService", "get_service"]
