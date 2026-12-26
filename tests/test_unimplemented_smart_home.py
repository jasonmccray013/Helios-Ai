from unittest.mock import Mock

import pytest

from smart_home.providers.builtin import (
    DaikinProvider, HueProvider, LgProvider, NestProvider, SmartThingsProvider, TuyaProvider,
)
from smart_home.service import SmartHomeService


@pytest.mark.parametrize("provider_class", [
    HueProvider, LgProvider, DaikinProvider, TuyaProvider, NestProvider, SmartThingsProvider,
])
def test_unimplemented_provider_fails_without_devices(provider_class):
    provider = provider_class()
    assert not provider.available
    assert provider.coming_soon
    for call in (
        lambda: provider.authenticate({}),
        lambda: provider.discover_devices({}),
        lambda: provider.execute({}, "power", {}),
        lambda: provider.get_status({}),
    ):
        with pytest.raises(NotImplementedError, match="not implemented yet"):
            call()


@pytest.mark.parametrize("key", ["hue", "lg", "daikin", "tuya", "nest", "smartthings"])
def test_service_cannot_preview_or_save_unimplemented_devices(key):
    storage = Mock()
    service = SmartHomeService(storage=storage)
    platform = next(item for item in service.list_platforms() if item.key == key)
    assert not platform.available and platform.coming_soon
    with pytest.raises(NotImplementedError, match="not implemented yet"):
        service.preview_discovery(key, {})
    with pytest.raises(NotImplementedError, match="not implemented yet"):
        service.connect_devices(key, "", {}, ["anything"])
    storage.save_provider_account.assert_not_called()
    storage.save_devices.assert_not_called()


def test_unimplemented_platform_cards_are_disabled(monkeypatch):
    pytest.importorskip("PyQt6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QLabel
    from smart_home_page_new import AddDeviceDialog

    app = QApplication.instance() or QApplication([])
    dialog = AddDeviceDialog(SmartHomeService(storage=Mock()))
    cards = {card.objectName().removeprefix("PlatformCard_"): card for card in dialog._platform_buttons}
    for key in ("hue", "lg", "daikin", "tuya", "nest", "smartthings"):
        assert not cards[key].isEnabled()
        assert any(label.text() == "Not implemented yet" for label in cards[key].findChildren(QLabel))
    assert cards["atomberg"].isEnabled()
    assert cards["kasa"].isEnabled()
    assert cards["home_assistant"].isEnabled()
    dialog.close()
    assert app is not None
