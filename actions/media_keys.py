"""Desktop media controls with explicit results."""

import platform


def _press(key):
    if platform.system() != "Windows":
        return {"status": "error", "message": "Media keys are not supported on this platform."}
    try:
        import pyautogui
        pyautogui.press(key)
        return {"status": "success"}
    except Exception as exc:
        return {"status": "error", "message": f"Media key failed: {exc}"}


def volume_up():
    return _press("volumeup")


def volume_down():
    return _press("volumedown")


def volume_mute():
    return _press("volumemute")


def media_play_pause():
    return _press("playpause")


def media_next():
    return _press("nexttrack")


def media_previous():
    return _press("prevtrack")


def volume_set(value):
    if platform.system() != "Windows":
        return {"status": "error", "message": "Setting volume is not supported on this platform."}
    try:
        value = int(value)
        if not 0 <= value <= 100:
            raise ValueError("volume must be between 0 and 100")
        import comtypes
        from pycaw.pycaw import AudioUtilities

        comtypes.CoInitialize()
        try:
            AudioUtilities.GetSpeakers().EndpointVolume.SetMasterVolumeLevelScalar(value / 100, None)
        finally:
            comtypes.CoUninitialize()
        return {"status": "success"}
    except Exception as exc:
        return {"status": "error", "message": f"Setting volume failed: {exc}"}


def execute(action, parameters=None):
    actions = {
        "volume_up": volume_up,
        "volume_down": volume_down,
        "volume_mute": volume_mute,
        "media_play": media_play_pause,
        "media_pause": media_play_pause,
        "media_next": media_next,
        "media_previous": media_previous,
    }
    if action == "volume_set":
        if "value" not in (parameters or {}):
            return {"status": "error", "message": "Volume value is required."}
        return volume_set(parameters["value"])
    if action not in actions:
        return {"status": "error", "message": f"Unsupported media action: {action}"}
    return actions[action]()
