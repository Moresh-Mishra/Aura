import time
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

def get_screen_context(
    min_confidence=40,
    include_taskbar=True,
    include_desktop_icons=True,
):
    """
    Collect information about the current screen and return it as a unified context
    """
    active_window = get_active_window_info()

    screenshot = capture_screen()

    screenshot_path = "screenshot.png"

    ui_elements = detect_active_window_elements()
    if include_taskbar:
        ui_elements.extend(detect_taskbar_elements())
    if include_desktop_icons:
        ui_elements.extend(detect_desktop_icon_elements())
    ui_elements = filter_ui_elements(ui_elements)

    # Analyze UI relationships
    relationships = analyze_ui_relationships(ui_elements)
    observation = extract_observations(screenshot_path)

    filtered_observations = filter_obeservation(
        observation,
        min_confidence
    )

    group = group_words_into_lines(filtered_observations)
    ocr_lines = reconstruct_lines(group)

    width, height = screenshot.size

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
    }

    return screen_context

if __name__ == "__main__":
    print("change screen now")
    time.sleep(5)
    context = get_screen_context()

    print("\n========== SCREEN CONTEXT ==========")
    print("Total ui elements  detected:", len(context["ui_elements"]))
    
    print(context["ui_elements"])