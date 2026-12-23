
import pyautogui

# Safety configuration
pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.2


def press_key(key, presses=1):
    """Press a single keyboard key one or more times."""

    if key not in pyautogui.KEYBOARD_KEYS:
        raise ValueError(f"Unsupported key: {key}")

    if isinstance(presses, bool) or not isinstance(presses, int) or presses <= 0:
        raise ValueError("presses must be a positive integer.")

    pyautogui.press(key, presses=presses, interval=0.05)

    return {
        "action": "press",
        "key": key,
        "presses": presses,
        "success": True
    }


def type_text(text, interval=0.08):
    """Type text with a configurable delay between characters."""

    if not isinstance(text, str):
        raise TypeError("Text must be a string.")

    pyautogui.write(text, interval=interval)

    return {
        "action": "type",
        "text": text,
        "success": True
    }

def press_hotkey(*keys):
    """Press a combination of keys."""

    if not keys:
        raise ValueError("At least one key is required.")

    for key in keys:
        if key not in pyautogui.KEYBOARD_KEYS:
            raise ValueError(f"Unsupported key: {key}")

    pyautogui.hotkey(*keys)

    return {
        "action": "hotkey",
        "keys": list(keys),
        "success": True
    }


import time

if __name__ == "__main__":

    print("Switch to Notepad in 5 seconds...")
    time.sleep(5)

    type_text("Hello! I am Aura.")
    press_key("enter")
    type_text("My keyboard controller is working.")

    print("Keyboard test completed.")