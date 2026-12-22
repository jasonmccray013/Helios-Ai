"""Helios-Ai Connect subsystem.

This package adds the local gateway, device registry, pairing flow, and
protocol definitions used by Helios-Ai to reach companion devices.
"""

from .service import HeliosAiConnectService, get_service

__all__ = ["HeliosAiConnectService", "get_service"]
