from dataclasses import dataclass, field
from typing import Optional
from pywinauto import Desktop
import win32gui
from .ui_relationship import get_parent_metadata

@dataclass
class UIElement:
    """ Standard repersentation of a detected UI Element 
    """

    element_id: str
    element_type: str

    x: int
    y: int 
    width: int
    height: int 

    text: Optional[str] = None
    confidence: Optional[float] = None

    source: str = "Unknown"

    attributes: dict = field(default_factory=dict)

    @property
    def center(self):
        return (
        self.x + self.width / 2,
        self.y + self.height / 2
        )

    def to_dict(self):
        return {
            "element_id": self.element_id,
            "element_type": self.element_type,
            "text": self.text,
            "bounds": {
                "x": self.x,
                "y": self.y,
                "width": self.width,
                "height": self.height
            },
            "confidence": self.confidence,
            "source": self.source,
            "attributes": self.attributes
        }



# Map Windows control types to Aura element types
CONTROL_TYPE_MAP = {
    "Button": "button",
    "Edit": "input",
    "Document": "text_editor",
    "CheckBox": "checkbox",
    "RadioButton": "radio",
    "ComboBox": "dropdown",
    "List": "list",
    "ListItem": "list_item",
    "MenuItem": "menu_item",
    "TabItem": "tab",
    "Text": "text",
    "Hyperlink": "link",
    "Image": "image",
    "Window": "window",
    "ToolBar": "toolbar"
}

TASKBAR_WINDOW_CLASSES = {
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
}

DESKTOP_SHELL_CLASSES = {
    "Progman",
    "WorkerW",
}


def _extract_window_elements(
    window,
    id_prefix: str,
    scope: str,
    window_title: Optional[str] = None,
    include_parent: bool = True,
    start_index: int = 0,
):
    """Extract mapped UIElement instances from a UIA window wrapper."""

    extracted = []
    title = window_title if window_title is not None else window.window_text()

    for offset, element in enumerate(window.descendants()):
        try:
            info = element.element_info
            rect = info.rectangle

            if rect.width() <= 0 or rect.height() <= 0:
                continue

            control_type = info.control_type
            element_type = CONTROL_TYPE_MAP.get(control_type, "unknown")

            if element_type == "unknown":
                continue

            attributes = {
                "control_type": control_type,
                "enabled": info.enabled,
                "visible": info.visible,
                "window": title,
                "scope": scope,
            }
            if include_parent:
                attributes["parent"] = get_parent_metadata(element)

            ui_element = UIElement(
                element_id=f"{id_prefix}_{start_index + offset}",
                element_type=element_type,
                x=rect.left,
                y=rect.top,
                width=rect.width(),
                height=rect.height(),
                text=info.name or None,
                confidence=None,
                source="desktop_accessibility",
                attributes=attributes,
            )
            extracted.append(ui_element)
        except Exception:
            continue

    return extracted


def detect_desktop_elements():

    detected_elements = []

    desktop = Desktop(backend="uia")

    windows = desktop.windows()

    element_counter = 0

    for window in windows:

        try:
            window_elements = _extract_window_elements(
                window,
                id_prefix="desktop",
                scope="desktop",
                window_title=window.window_text(),
                include_parent=False,
                start_index=element_counter,
            )
            element_counter += len(window_elements)
            detected_elements.extend(window_elements)

        except Exception as error:
            print(f"Window inspection failed: {error}")

    return detected_elements


def detect_desktop_icon_elements():
    """Detect visible desktop icon UI elements from the Windows Desktop shell view."""

    view_handles = []

    def _collect_desktop_view(hwnd, _):
        try:
            if (
                win32gui.IsWindowVisible(hwnd)
                and win32gui.GetClassName(hwnd) in DESKTOP_SHELL_CLASSES
            ):
                shell_view = win32gui.FindWindowEx(
                    hwnd, 0, "SHELLDLL_DefView", None
                )
                if shell_view:
                    folder_view = win32gui.FindWindowEx(
                        shell_view, 0, "SysListView32", None
                    )
                    view_handles.append(folder_view or shell_view)
        except Exception:
            pass

    win32gui.EnumWindows(_collect_desktop_view, None)

    if not view_handles:
        return []

    desktop = Desktop(backend="uia")
    detected_elements = []

    for hwnd in view_handles:
        try:
            window = desktop.window(handle=hwnd).wrapper_object()
            window_elements = _extract_window_elements(
                window,
                id_prefix="desktop_icon",
                scope="desktop_icons",
                window_title="Desktop",
                include_parent=True,
                start_index=len(detected_elements),
            )
            detected_elements.extend(window_elements)
        except Exception:
            continue

    return detected_elements


def filter_ui_elements(elements):
    """
    Remove empty, invisible and invalid UI elements.
    """

    filtered = []

    seen = set()

    for element in elements:

        # Ignore empty labels
        if not element.text and element.element_type == "unknown":
            continue

        # Ignore invisible elements
        if not element.attributes.get("visible", True):
            continue

        # Ignore invalid dimensions
        if element.width <= 0 or element.height <= 0:
            continue

        # Basic duplicate detection
        key = (
            element.element_type,
            element.text,
            element.x,
            element.y,
            element.width,
            element.height
        )

        if key in seen:
            continue

        seen.add(key)

        filtered.append(element)

    return filtered



def get_active_window():
    """
    Return the currently focused window.
    """
    hwnd = win32gui.GetForegroundWindow()

    if not hwnd:
        return None

    return Desktop(backend="uia").window(handle=hwnd)

def get_active_window_info():
    hwnd = win32gui.GetForegroundWindow()

    return {
        "handle": hwnd,
        "title": win32gui.GetWindowText(hwnd)
    }

def detect_active_window_elements():
    hwnd = win32gui.GetForegroundWindow()
    if not hwnd:
        return []

    desktop = Desktop(backend="uia")

    try:
        window_spec = desktop.window(handle=hwnd)
        window = window_spec.wrapper_object()
    except Exception:
        return []

    return _extract_window_elements(
        window,
        id_prefix="active",
        scope="active_window",
        window_title=win32gui.GetWindowText(hwnd),
        include_parent=True,
    )


def detect_taskbar_elements():
    """Detect visible UI elements from Windows taskbar windows."""

    taskbar_handles = []

    def _collect_taskbar(hwnd, _):
        try:
            if (
                win32gui.IsWindowVisible(hwnd)
                and win32gui.GetClassName(hwnd) in TASKBAR_WINDOW_CLASSES
            ):
                taskbar_handles.append(hwnd)
        except Exception:
            pass

    win32gui.EnumWindows(_collect_taskbar, None)

    if not taskbar_handles:
        return []

    desktop = Desktop(backend="uia")
    detected_elements = []

    for hwnd in taskbar_handles:
        try:
            window = desktop.window(handle=hwnd).wrapper_object()
            window_elements = _extract_window_elements(
                window,
                id_prefix="taskbar",
                scope="taskbar",
                window_title=win32gui.GetWindowText(hwnd) or "Taskbar",
                include_parent=True,
                start_index=len(detected_elements),
            )
            detected_elements.extend(window_elements)
        except Exception:
            continue

    return detected_elements


def detect_desktop_icon_elements():
    """Detect visible desktop icon UI elements from the Windows Desktop shell view."""

    view_handles = []

    def _collect_desktop_view(hwnd, _):
        try:
            if (
                win32gui.IsWindowVisible(hwnd)
                and win32gui.GetClassName(hwnd) in DESKTOP_SHELL_CLASSES
            ):
                shell_view = win32gui.FindWindowEx(
                    hwnd, 0, "SHELLDLL_DefView", None
                )
                if shell_view:
                    folder_view = win32gui.FindWindowEx(
                        shell_view, 0, "SysListView32", None
                    )
                    view_handles.append(folder_view or shell_view)
        except Exception:
            pass

    win32gui.EnumWindows(_collect_desktop_view, None)

    if not view_handles:
        return []

    desktop = Desktop(backend="uia")
    detected_elements = []

    for hwnd in view_handles:
        try:
            window = desktop.window(handle=hwnd).wrapper_object()
            window_elements = _extract_window_elements(
                window,
                id_prefix="desktop_icon",
                scope="desktop_icons",
                window_title="Desktop",
                include_parent=True,
                start_index=len(detected_elements),
            )
            detected_elements.extend(window_elements)
        except Exception:
            continue

    return detected_elements

if __name__ == "__main__":

    elements = detect_active_window_elements()
    elements = filter_ui_elements(elements)

    for element in elements:

        if element.text in (
            "Accounts",
            "Manage",
            "Outline",
            "Timeline"
        ):
            print("\nUI ELEMENT:")
            print(element.to_dict())

            print("\nPARENT:")
            print(element.attributes.get("parent"))