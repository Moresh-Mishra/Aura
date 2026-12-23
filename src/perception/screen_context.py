import time
import ctypes
from .screenshot import capture_screen
from .text_details import (
    extract_observations,
    filter_obeservation,
    group_words_into_lines,
    reconstruct_lines
)

from .ui_detection import (
    get_active_window_info,
    detect_active_window_elements,
    detect_desktop_icon_elements,
    detect_taskbar_elements,
    filter_ui_elements
)

from .ui_relationship import analyze_ui_relationships
from .ui_structurer import build_structured_ui_with_lookup
from src.tools.window_manager import list_open_windows

_VALID_OCR_MODES = ("supplementary", "always", "off")


def _get_screen_dimensions() -> tuple[int, int]:
    """Fast user-mode fallback for desktop dimensions without taking a full screenshot."""
    try:
        user32 = ctypes.windll.user32
        return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
    except Exception:
        return 1920, 1080


def _count_usable_foreground_elements(elements) -> int:
    count = 0
    for elem in elements:
        attrs = getattr(elem, "attributes", {}) or {}
        if not attrs.get("visible", True):
            continue
        if getattr(elem, "text", None) or attrs.get("automation_id") or attrs.get("patterns"):
            count += 1
    return count


def _collect_open_window_titles() -> list[str]:
    try:
        return [
            w["title"]
            for w in list_open_windows()
            if isinstance(w, dict) and isinstance(w.get("title"), str) and w["title"].strip()
        ]
    except Exception:
        return []


def get_screen_context(
    min_confidence=40,
    include_taskbar=True,
    include_desktop_icons=True,
    ocr_mode="supplementary",
    include_relationships=False,
    include_open_windows=True,
    max_structured_elements=45,
):
    """
    Collect foreground UI Automation context first, filter/structure it for LLM reasoning,
    and run OCR as a supplementary source when needed.
    """
    if ocr_mode not in _VALID_OCR_MODES:
        raise ValueError(f"ocr_mode must be one of {_VALID_OCR_MODES}.")

    active_window = get_active_window_info()

    active_elements = detect_active_window_elements()
    ui_elements = list(active_elements)

    if include_taskbar:
        ui_elements.extend(detect_taskbar_elements())
    if include_desktop_icons:
        ui_elements.extend(detect_desktop_icon_elements())
    ui_elements = filter_ui_elements(ui_elements)

    relationships = (
        analyze_ui_relationships(ui_elements)
        if include_relationships
        else {}
    )

    usable_active_count = _count_usable_foreground_elements(active_elements)
    should_run_ocr = (
        ocr_mode == "always"
        or (ocr_mode == "supplementary" and usable_active_count < 5)
    )

    screenshot_path = "screenshot.png"
    if should_run_ocr:
        screenshot = capture_screen()
        width, height = screenshot.size
        observation = extract_observations(screenshot_path)
        filtered_observations = filter_obeservation(
            observation,
            min_confidence
        )
        group = group_words_into_lines(filtered_observations)
        ocr_lines = reconstruct_lines(group)
    else:
        width, height = _get_screen_dimensions()
        filtered_observations = []
        ocr_lines = []

    open_windows = _collect_open_window_titles() if include_open_windows else []

    screen_context = {
        "active_window": active_window,

        "screenshot": {
            "path": screenshot_path,
            "width": width,
            "height": height
        },

        "ui_elements": [
            element.to_dict()
            for element in ui_elements
        ],

        "ocr_observations": filtered_observations,

        "ocr_lines": ocr_lines,

        "relationships": relationships,

        "open_windows": open_windows,
    }

    structured_ui, structured_lookup = build_structured_ui_with_lookup(
        screen_context,
        max_elements=max_structured_elements,
        open_windows=open_windows,
        include_supplementary_ocr=True,
    )
    screen_context["structured_ui"] = structured_ui
    screen_context["structured_element_lookup"] = structured_lookup

    return screen_context

if __name__ == "__main__":
    print("change screen now")
    time.sleep(5)
    context = get_screen_context()

    print("\n========== SCREEN CONTEXT ==========")
    print("Total ui elements  detected:", len(context["ui_elements"]))
    
    print(context["ui_elements"])