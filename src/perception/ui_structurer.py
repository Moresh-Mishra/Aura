from __future__ import annotations

import re
from typing import Any, Optional

_INTERACTIVE_CONTROL_TYPES = {
    "Button",
    "Edit",
    "Document",
    "CheckBox",
    "RadioButton",
    "ComboBox",
    "ListItem",
    "DataItem",
    "TreeItem",
    "MenuItem",
    "TabItem",
    "SplitButton",
    "Hyperlink",
}
_INPUT_CONTROL_TYPES = {"Edit", "Document", "ComboBox"}
_STRUCTURAL_SKIP_TYPES = {"Window", "ToolBar", "List", "Image"}
_GOAL_STOPWORDS = {
    "the", "and", "for", "with", "from", "into", "onto", "that", "this",
    "open", "play", "click", "select", "find", "search", "press", "show",
    "use", "scroll", "move", "hover", "app", "window", "screen",
}


def _extract_goal_tokens(goal: Optional[str]) -> list[str]:
    if not isinstance(goal, str) or not goal.strip():
        return []
    tokens = re.findall(r"[a-z0-9]+", goal.casefold())
    return [tok for tok in tokens if len(tok) >= 3 and tok not in _GOAL_STOPWORDS]


def _to_ltrb(
    bounds: Any,
    screen_width: Optional[int] = None,
    screen_height: Optional[int] = None,
) -> Optional[list[int]]:
    """Convert {x, y, width, height} or [l, t, r, b] bounds into [left, top, right, bottom]."""
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        try:
            left, top, right, bottom = (int(v) for v in bounds)
        except (TypeError, ValueError):
            return None
    elif isinstance(bounds, dict):
        try:
            left = int(bounds["x"])
            top = int(bounds["y"])
            width = int(bounds["width"])
            height = int(bounds["height"])
        except (KeyError, TypeError, ValueError):
            return None
        if width <= 1 or height <= 1:
            return None
        right = left + width
        bottom = top + height
    else:
        return None

    if right <= left or bottom <= top or right <= 0 or bottom <= 0:
        return None
    if screen_width and left >= screen_width:
        return None
    if screen_height and top >= screen_height:
        return None
    return [left, top, right, bottom]


def _box_contains(outer: list[int], inner: list[int], tolerance: int = 4) -> bool:
    return (
        outer[0] - tolerance <= inner[0]
        and outer[1] - tolerance <= inner[1]
        and outer[2] + tolerance >= inner[2]
        and outer[3] + tolerance >= inner[3]
    )


def _select_candidate_elements(screen_context: dict[str, Any]) -> list[dict[str, Any]]:
    """Prefer active_window elements; fall back to desktop icons or remaining elements if empty."""
    raw_elements = screen_context.get("ui_elements")
    if not isinstance(raw_elements, list):
        return []

    valid = [elem for elem in raw_elements if isinstance(elem, dict)]
    active_window = screen_context.get("active_window") or {}
    active_title = (active_window.get("title") or "").strip()

    active_elements = [
        elem
        for elem in valid
        if isinstance(elem.get("attributes"), dict)
        and elem["attributes"].get("scope") == "active_window"
    ]
    if active_elements:
        return active_elements

    desktop_icons = [
        elem
        for elem in valid
        if isinstance(elem.get("attributes"), dict)
        and elem["attributes"].get("scope") == "desktop_icons"
    ]
    if not active_title and desktop_icons:
        return desktop_icons

    non_taskbar = [
        elem
        for elem in valid
        if not (
            isinstance(elem.get("attributes"), dict)
            and elem["attributes"].get("scope") == "taskbar"
        )
    ]
    return non_taskbar or desktop_icons or valid


def _is_relevant_element(element: dict[str, Any]) -> bool:
    attributes = element.get("attributes")
    if not isinstance(attributes, dict):
        return False

    if not attributes.get("visible", True):
        return False

    bounds = _to_ltrb(element.get("bounds"))
    if bounds is None:
        return False

    control_type = attributes.get("control_type") or element.get("element_type") or ""
    if control_type in _STRUCTURAL_SKIP_TYPES and not attributes.get("is_focused"):
        return False

    name = element.get("text")
    has_name = isinstance(name, str) and bool(name.strip())
    automation_id = attributes.get("automation_id")
    has_auto_id = isinstance(automation_id, str) and bool(automation_id.strip())
    value = attributes.get("value")
    has_value = isinstance(value, str) and bool(value.strip())
    patterns = attributes.get("patterns") or []

    # Keep inputs even without a label, and interactive controls with name/id/patterns
    if control_type in _INPUT_CONTROL_TYPES or element.get("element_type") in ("input", "text_editor", "dropdown"):
        return True

    if control_type in _INTERACTIVE_CONTROL_TYPES:
        return has_name or has_auto_id or bool(patterns)

    if control_type == "Text" or element.get("element_type") == "text":
        return has_name or has_value

    return has_name or has_auto_id


def _priority_key(
    item: tuple[int, dict[str, Any], list[int]],
    goal_tokens: list[str],
) -> tuple[int, int, int, int, int]:
    orig_idx, element, ltrb = item
    attrs = element.get("attributes") or {}
    control_type = attrs.get("control_type") or ""
    is_focused = 0 if attrs.get("is_focused") else 1

    goal_rank = 1
    if goal_tokens:
        haystack = " ".join(
            str(part)
            for part in (element.get("text"), attrs.get("automation_id"), attrs.get("value"))
            if isinstance(part, str) and part
        ).casefold()
        if haystack and any(tok in haystack for tok in goal_tokens):
            goal_rank = 0

    if control_type in _INPUT_CONTROL_TYPES:
        tier = 0
    elif control_type in _INTERACTIVE_CONTROL_TYPES:
        tier = 1
    else:
        tier = 2
    return (is_focused, goal_rank, tier, ltrb[1], orig_idx)


def build_structured_ui_with_lookup(
    screen_context: dict[str, Any],
    *,
    max_elements: int = 45,
    open_windows: Optional[list[str]] = None,
    include_supplementary_ocr: bool = True,
    max_ocr_items: int = 20,
    max_text_elements: int = 8,
    goal: Optional[str] = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """
    Filter noisy accessibility nodes and build the Stage 3 structured UI JSON
    alongside a lookup dictionary mapping short IDs ('element_1', ...) back to
    the full UIElement dictionaries for Stage 5 execution.
    """
    if isinstance(max_elements, bool) or not isinstance(max_elements, int) or max_elements < 1:
        raise ValueError("max_elements must be a positive integer.")

    active_window = screen_context.get("active_window")
    if not isinstance(active_window, dict):
        active_window = {}

    title = str(active_window.get("title") or "")
    application = str(active_window.get("application") or "").strip()
    if not application:
        application = title.split(" - ")[-1].strip() if title else "Desktop"

    window_info: dict[str, Any] = {
        "title": title or application,
        "is_foreground": bool(active_window.get("is_foreground", bool(active_window.get("handle")))),
    }
    if open_windows:
        clean_windows = [w.strip() for w in open_windows if isinstance(w, str) and w.strip()]
        if clean_windows:
            window_info["open_windows"] = clean_windows[:6]

    screenshot = screen_context.get("screenshot")
    screen_w = screenshot.get("width") if isinstance(screenshot, dict) else None
    screen_h = screenshot.get("height") if isinstance(screenshot, dict) else None
    if not isinstance(screen_w, int) or screen_w <= 0:
        screen_w = None
    if not isinstance(screen_h, int) or screen_h <= 0:
        screen_h = None

    candidates = _select_candidate_elements(screen_context)

    filtered_items: list[tuple[int, dict[str, Any], list[int]]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    interactive_boxes: list[tuple[str, list[int]]] = []

    for idx, element in enumerate(candidates):
        if not _is_relevant_element(element):
            continue

        attrs = element.get("attributes") or {}
        ltrb = _to_ltrb(element.get("bounds"), screen_width=screen_w, screen_height=screen_h)
        if ltrb is None:
            continue

        control_type = attrs.get("control_type") or str(element.get("element_type") or "Unknown")
        raw_name = element.get("text")
        name = " ".join(raw_name.split()) if isinstance(raw_name, str) and raw_name.strip() else None
        automation_id = attrs.get("automation_id")
        if isinstance(automation_id, str):
            automation_id = automation_id.strip() or None
        else:
            automation_id = None

        dedup_key = (
            control_type,
            name.casefold() if name else None,
            automation_id,
            tuple(ltrb),
        )
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        filtered_items.append((idx, element, ltrb))
        if control_type in _INTERACTIVE_CONTROL_TYPES and name:
            interactive_boxes.append((name.casefold(), ltrb))

    # Drop static Text labels that duplicate an interactive container with the same text
    pruned_items: list[tuple[int, dict[str, Any], list[int]]] = []
    for idx, element, ltrb in filtered_items:
        attrs = element.get("attributes") or {}
        control_type = attrs.get("control_type") or ""
        raw_name = element.get("text")
        norm_name = " ".join(raw_name.split()).casefold() if isinstance(raw_name, str) else ""

        if control_type == "Text" and norm_name and not attrs.get("patterns"):
            duplicated_by_interactive = any(
                inter_name == norm_name and _box_contains(inter_box, ltrb)
                for inter_name, inter_box in interactive_boxes
            )
            if duplicated_by_interactive:
                continue

        pruned_items.append((idx, element, ltrb))

    goal_tokens = _extract_goal_tokens(goal)
    pruned_items.sort(key=lambda item: _priority_key(item, goal_tokens))
    selected_items: list[tuple[int, dict[str, Any], list[int]]] = []
    text_count = 0
    for item in pruned_items:
        attrs = item[1].get("attributes") or {}
        control_type = attrs.get("control_type") or ""
        if control_type == "Text" and not attrs.get("patterns"):
            if text_count >= max_text_elements:
                continue
            text_count += 1
        selected_items.append(item)
        if len(selected_items) >= max_elements:
            break

    structured_elements: list[dict[str, Any]] = []
    element_lookup: dict[str, dict[str, Any]] = {}

    for seq, (_, element, ltrb) in enumerate(selected_items, start=1):
        attrs = element.get("attributes") or {}
        short_id = f"element_{seq}"
        control_type = attrs.get("control_type") or str(element.get("element_type") or "Unknown")
        raw_name = element.get("text")
        name = " ".join(raw_name.split())[:80] if isinstance(raw_name, str) and raw_name.strip() else None

        entry: dict[str, Any] = {
            "id": short_id,
            "name": name,
            "control_type": control_type,
        }

        automation_id = attrs.get("automation_id")
        if isinstance(automation_id, str) and automation_id.strip():
            entry["automation_id"] = automation_id.strip()

        patterns = attrs.get("patterns")
        if isinstance(patterns, list) and patterns:
            entry["patterns"] = list(patterns)

        value = attrs.get("value")
        if isinstance(value, str) and value.strip():
            entry["value"] = value.strip()[:80]

        if not bool(attrs.get("enabled", True)):
            entry["is_enabled"] = False
        if bool(attrs.get("is_focused", False)):
            entry["is_focused"] = True
        entry["bounds"] = ltrb

        structured_elements.append(entry)
        element_lookup[short_id] = element

    structured_ui: dict[str, Any] = {
        "application": application,
        "window": window_info,
        "elements": structured_elements,
    }

    if include_supplementary_ocr and len(interactive_boxes) < 8:
        ocr_lines = screen_context.get("ocr_lines")
        if isinstance(ocr_lines, list) and ocr_lines:
            supplementary: list[dict[str, Any]] = []
            seen_ocr: set[str] = set()
            for line in ocr_lines:
                if not isinstance(line, dict):
                    continue
                text = line.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                clean_text = " ".join(text.split())
                lowered = clean_text.casefold()
                if lowered in seen_ocr:
                    continue
                seen_ocr.add(lowered)

                item: dict[str, Any] = {"text": clean_text}
                box = _to_ltrb(line.get("bounds"))
                if box is not None:
                    item["bounds"] = box
                supplementary.append(item)
                if len(supplementary) >= max_ocr_items:
                    break

            if supplementary:
                structured_ui["supplementary_ocr"] = supplementary

    return structured_ui, element_lookup


def structure_foreground_ui(
    screen_context: dict[str, Any],
    *,
    max_elements: int = 45,
    open_windows: Optional[list[str]] = None,
    include_supplementary_ocr: bool = True,
    goal: Optional[str] = None,
) -> dict[str, Any]:
    """Build only the Stage 3 structured UI JSON dictionary ready for LLM prompts."""
    structured_ui, _ = build_structured_ui_with_lookup(
        screen_context,
        max_elements=max_elements,
        open_windows=open_windows,
        include_supplementary_ocr=include_supplementary_ocr,
        goal=goal,
    )
    return structured_ui
