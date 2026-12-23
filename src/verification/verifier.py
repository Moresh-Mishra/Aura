
import math
import re
from dataclasses import asdict, is_dataclass

VALID_MATCH_MODES = ("exact", "partial", "contains")
_TITLE_SEPARATOR_RE = re.compile(r"\s+(?:-|–|—|\|)\s+")


def _is_valid_number(value):
    """Return True if value is a finite int or float (excluding bool)."""
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _extract_axis_position(element, axis):
    """Safely extract a numeric coordinate for the given axis from element bounds."""
    if not isinstance(element, dict):
        return None

    bounds = element.get("bounds")
    if not isinstance(bounds, dict):
        return None

    position = bounds.get(axis)
    if not _is_valid_number(position):
        return None

    return position


def _has_valid_ui_elements(context):
    """Return True if context is a dict containing a ui_elements list."""
    return isinstance(context, dict) and isinstance(context.get("ui_elements"), list)


def _has_valid_ocr_lines(context):
    """Return True if context is a dict containing an ocr_lines list."""
    return isinstance(context, dict) and isinstance(context.get("ocr_lines"), list)


def _tokenize_text(text: str) -> list[str]:
    """Extract normalized alphanumeric tokens from UI text."""
    return re.findall(r"[a-z0-9]+", text.casefold())


def match_ui_text(element_text: str, query_text: str, match_mode: str = "partial"):
    """
    Compare an element's accessible text against a query string.

    Returns:
        "exact" for normalized exact equality,
        "partial" for token/base-segment partial matches,
        or None if there is no match.
    """
    if not isinstance(element_text, str) or not isinstance(query_text, str):
        return None

    if match_mode not in VALID_MATCH_MODES:
        raise ValueError(f"Unsupported match_mode: {match_mode}")

    norm_element = " ".join(element_text.split()).casefold()
    norm_query = " ".join(query_text.split()).casefold()

    if not norm_element or not norm_query:
        return None

    if norm_element == norm_query:
        return "exact"

    if match_mode == "exact":
        return None

    if match_mode == "contains":
        return "partial" if norm_query in norm_element else None

    elem_tokens = _tokenize_text(norm_element)
    query_tokens = _tokenize_text(norm_query)

    if not elem_tokens or not query_tokens:
        return None

    # Contiguous whole-word token match (e.g. "Brave" -> "Brave Beta", "Brave - 1 running window pinned")
    if len(query_tokens) <= len(elem_tokens):
        for i in range(len(elem_tokens) - len(query_tokens) + 1):
            if elem_tokens[i:i + len(query_tokens)] == query_tokens:
                return "partial"

    # Base-name prefix match (e.g. "Brave Browser" -> "Brave - 1 running window pinned" or "Brave")
    base_segment = _TITLE_SEPARATOR_RE.split(element_text.strip(), maxsplit=1)[0]
    base_tokens = _tokenize_text(base_segment)
    if base_tokens and len(base_tokens) <= len(query_tokens):
        if query_tokens[:len(base_tokens)] == base_tokens:
            return "partial"

    return None


def _validate_target_config(expected):
    """Validate target_text, optional element_type, and optional match options."""
    if not isinstance(expected, dict):
        return None, None, "partial", None, {
            "status": "uncertain",
            "reason": "Invalid expected outcome",
        }

    target_text = expected.get("target_text")
    element_type = expected.get("element_type")

    if not isinstance(target_text, str) or not target_text.strip():
        return None, None, "partial", None, {
            "status": "uncertain",
            "reason": "Target text is missing",
        }

    if element_type is not None and (
        not isinstance(element_type, str) or not element_type.strip()
    ):
        return None, None, "partial", None, {
            "status": "uncertain",
            "reason": "Invalid element_type",
        }

    options = expected.get("options")
    if options is None:
        options = {}
    elif not isinstance(options, dict):
        return None, None, "partial", None, {
            "status": "uncertain",
            "reason": "Invalid verification options.",
        }

    match_mode = options.get("match_mode", "partial")
    if match_mode not in VALID_MATCH_MODES:
        return None, None, "partial", None, {
            "status": "uncertain",
            "reason": f"Invalid match_mode: must be one of {VALID_MATCH_MODES}.",
        }

    scope = options.get("scope")
    if scope is not None and (not isinstance(scope, str) or not scope.strip()):
        return None, None, "partial", None, {
            "status": "uncertain",
            "reason": "Invalid target scope.",
        }

    return target_text, element_type, match_mode, scope, None


def find_matching_elements(
    context,
    text,
    element_type=None,
    match_mode="partial",
    scope=None,
):
    """
    Find all UI elements matching accessible text (and optional element_type/scope).
    """

    if not isinstance(context, dict):
        return []

    if not isinstance(text, str) or not text.strip():
        return []

    if match_mode not in VALID_MATCH_MODES:
        raise ValueError(f"Unsupported match_mode: {match_mode}")

    ui_elements = context.get("ui_elements")
    if not isinstance(ui_elements, list):
        return []

    matches = []

    for element in ui_elements:
        if not isinstance(element, dict):
            continue

        element_text = element.get("text")
        if not isinstance(element_text, str) or not element_text.strip():
            continue

        if match_ui_text(element_text, text, match_mode=match_mode) is None:
            continue

        if element_type and element.get("element_type") != element_type:
            continue

        if scope:
            attributes = element.get("attributes")
            if not isinstance(attributes, dict) or attributes.get("scope") != scope:
                continue

        matches.append(element)

    return matches


def find_unique_element(
    context,
    text,
    element_type=None,
    match_mode="partial",
    scope=None,
):
    """
    Find exactly one UI element by its accessible text.
    """

    matches = find_matching_elements(
        context,
        text,
        element_type,
        match_mode=match_mode,
        scope=scope,
    )

    if len(matches) != 1:
        return None

    return matches[0]

def verify_element_disappeared(before_context, after_context, expected):
    """
    Verify whether a previously existing UI element disappeared.
    """

    target_text, element_type, match_mode, scope, error = _validate_target_config(expected)
    if error is not None:
        return error

    if not _has_valid_ui_elements(before_context):
        return {
            "status": "uncertain",
            "reason": "Before-context UI elements are missing or malformed.",
        }

    if not _has_valid_ui_elements(after_context):
        return {
            "status": "uncertain",
            "reason": "After-context UI elements are missing or malformed.",
        }

    before_matches = find_matching_elements(
        before_context, target_text, element_type, match_mode=match_mode, scope=scope
    )

    after_matches = find_matching_elements(
        after_context, target_text, element_type, match_mode=match_mode, scope=scope
    )

    if len(before_matches) != 1:
        return {
            "status": "uncertain",
            "reason": "Target was missing or ambiguous before the action."
        }

    if len(after_matches) == 0:
        return {
            "status": "verified",
            "expected": "element_disappeared",
            "target": target_text
        }

    if len(after_matches) == 1:
        return {
            "status": "failed",
            "expected": "element_disappeared",
            "target": target_text,
            "reason": "Target is still present."
        }

    return {
        "status": "uncertain",
        "reason": "Target became ambiguous after the action."
    }
    
def verify_element_position_changed(
    before_context,
    after_context,
    expected
):
    """
    Verify whether a UI element moved between two observations.
    """

    target_text, element_type, match_mode, scope, error = _validate_target_config(expected)
    if error is not None:
        return error

    if not _has_valid_ui_elements(before_context):
        return {
            "status": "uncertain",
            "reason": "Before-context UI elements are missing or malformed.",
        }

    if not _has_valid_ui_elements(after_context):
        return {
            "status": "uncertain",
            "reason": "After-context UI elements are missing or malformed.",
        }

    options = expected.get("options") or {}

    axis = options.get("axis", "y")
    minimum_delta = options.get("minimum_delta", 1)
    direction = options.get("direction", "any")

    if axis not in ("x", "y"):
        return {
            "status": "uncertain",
            "reason": "Invalid position axis"
        }

    if not _is_valid_number(minimum_delta) or minimum_delta <= 0:
        return {
            "status": "uncertain",
            "reason": "Invalid minimum_delta: must be a positive number."
        }

    if direction not in ("positive", "negative", "any"):
        return {
            "status": "uncertain",
            "reason": "Invalid movement direction: must be positive, negative, or any."
        }

    before_element = find_unique_element(
        before_context,
        target_text,
        element_type,
        match_mode=match_mode,
        scope=scope,
    )

    after_element = find_unique_element(
        after_context,
        target_text,
        element_type,
        match_mode=match_mode,
        scope=scope,
    )

    if before_element is None or after_element is None:
        return {
            "status": "uncertain",
            "reason": "Target was missing or ambiguous"
        }

    before_position = _extract_axis_position(before_element, axis)
    after_position = _extract_axis_position(after_element, axis)

    if before_position is None or after_position is None:
        return {
            "status": "uncertain",
            "reason": "Element bounds are missing or malformed."
        }

    delta = after_position - before_position

    if direction == "positive":
        verified = delta >= minimum_delta
    elif direction == "negative":
        verified = delta <= -minimum_delta
    else:
        verified = abs(delta) >= minimum_delta

    return {
        "status": "verified" if verified else "failed",
        "expected": "element_position_changed",
        "target": target_text,
        "axis": axis,
        "direction": direction,
        "before": before_position,
        "after": after_position,
        "delta": delta,
        "minimum_delta": minimum_delta
    }


def verify_outcome(
    before_context,
    after_context,
    expected_outcome
):
    """
    Main verification dispatcher.
    """

    if is_dataclass(expected_outcome):
        expected_outcome = asdict(expected_outcome)

    if not isinstance(expected_outcome, dict):
        return {
            "status": "uncertain",
            "reason": "Invalid expected outcome"
        }

    if not isinstance(after_context, dict):
        return {
            "status": "uncertain",
            "reason": "Invalid after_context: expected a dictionary."
        }

    if before_context is not None and not isinstance(before_context, dict):
        return {
            "status": "uncertain",
            "reason": "Invalid before_context: expected a dictionary."
        }

    kind = expected_outcome.get("kind")

    if kind in ("element_position_changed", "element_disappeared", "screen_changed"):
        if not isinstance(before_context, dict):
            return {
                "status": "uncertain",
                "reason": "Invalid before_context: expected a dictionary."
            }

    if kind == "element_position_changed":

        return verify_element_position_changed(
            before_context,
            after_context,
            expected_outcome
        )

    if kind == "element_present":
        return verify_element_present(
            after_context,
            expected_outcome
        )

    if kind == "element_disappeared":
        return verify_element_disappeared(
            before_context,
            after_context,
            expected_outcome
        )

    if kind == "text_present":
        return verify_text_present(
            after_context,
            expected_outcome
        )

    if kind == "element_value_equals":
        return verify_element_value_equals(
            after_context,
            expected_outcome
        )

    if kind == "screen_changed":
        return verify_screen_change(
            before_context,
            after_context
        )

    return {
        "status": "uncertain",
        "reason": f"Unsupported verification strategy: {kind}"
    }


def verify_element_present(after_context, expected):
    """
    Verify that exactly one matching UI element exists in after_context.
    """

    target_text, element_type, match_mode, scope, error = _validate_target_config(expected)
    if error is not None:
        return error

    if not _has_valid_ui_elements(after_context):
        return {
            "status": "uncertain",
            "reason": "After-context UI elements are missing or malformed."
        }

    matches = find_matching_elements(
        after_context,
        target_text,
        element_type,
        match_mode=match_mode,
        scope=scope,
    )

    if len(matches) == 1:
        return {
            "status": "verified",
            "expected": "element_present",
            "target": target_text,
            "element_type": matches[0].get("element_type"),
            "match_count": 1,
        }

    if not matches:
        return {
            "status": "failed",
            "expected": "element_present",
            "target": target_text,
            "element_type": element_type,
            "match_count": 0,
            "reason": "Expected element was not found.",
        }

    return {
        "status": "uncertain",
        "expected": "element_present",
        "target": target_text,
        "element_type": element_type,
        "match_count": len(matches),
        "reason": "Multiple matching elements were found.",
    }

def verify_text_present(after_context, expected):
    """Verify whether expected text is detected in after_context UIA elements or OCR lines."""

    if not isinstance(expected, dict):
        return {
            "status": "uncertain",
            "reason": "Invalid expected outcome"
        }

    expected_text = expected.get("expected_value")

    if not isinstance(expected_text, str) or not expected_text.strip():
        return {
            "status": "uncertain",
            "reason": "Expected text is missing"
        }

    has_ui = _has_valid_ui_elements(after_context)
    has_ocr = _has_valid_ocr_lines(after_context)
    if not has_ui and not has_ocr:
        return {
            "status": "uncertain",
            "expected_text": expected_text,
            "reason": "After-context UI elements and OCR lines are missing or malformed."
        }

    expected_text = " ".join(
        expected_text.split()
    ).casefold()

    if has_ui:
        for elem in after_context["ui_elements"]:
            if not isinstance(elem, dict):
                continue
            attrs = elem.get("attributes") if isinstance(elem.get("attributes"), dict) else {}
            for candidate in (elem.get("text"), attrs.get("value")):
                if isinstance(candidate, str) and match_ui_text(candidate, expected_text, match_mode="contains"):
                    return {
                        "status": "verified",
                        "expected_text": expected_text,
                        "evidence": "accessibility"
                    }

    if has_ocr:
        for line in after_context["ocr_lines"]:
            if not isinstance(line, dict):
                continue

            line_text = line.get("text")
            if not isinstance(line_text, str):
                continue

            detected_text = " ".join(
                line_text.split()
            ).casefold()

            if expected_text in detected_text:
                return {
                    "status": "verified",
                    "expected_text": expected_text,
                    "evidence": "ocr"
                }

    return {
        "status": "uncertain",
        "expected_text": expected_text,
        "reason": "Expected text was not detected in UI elements or OCR"
    }


def verify_element_value_equals(after_context, expected):
    """
    Verify that a target input element (or exact OCR fallback) holds expected_value.
    """
    if not isinstance(expected, dict):
        return {
            "status": "uncertain",
            "reason": "Invalid expected outcome",
        }

    expected_value = expected.get("expected_value")
    if not isinstance(expected_value, str) or not expected_value.strip():
        return {
            "status": "uncertain",
            "reason": "Expected value is missing",
        }

    expected_trimmed = expected_value.strip()
    target_text = expected.get("target_text")
    element_type = expected.get("element_type")

    if _has_valid_ui_elements(after_context):
        candidates = (
            find_matching_elements(after_context, target_text, element_type)
            if isinstance(target_text, str) and target_text.strip()
            else [
                elem
                for elem in after_context["ui_elements"]
                if isinstance(elem, dict)
                and (not element_type or elem.get("element_type") == element_type)
            ]
        )

        valued_candidates = [
            elem
            for elem in candidates
            if isinstance(elem.get("attributes"), dict)
            and isinstance(elem["attributes"].get("value"), str)
        ]

        if len(valued_candidates) == 1:
            actual_value = valued_candidates[0]["attributes"]["value"].strip()
            if actual_value == expected_trimmed:
                return {
                    "status": "verified",
                    "expected": "element_value_equals",
                    "expected_value": expected_trimmed,
                    "actual_value": actual_value,
                    "evidence": "uia_value",
                }
            return {
                "status": "failed",
                "expected": "element_value_equals",
                "expected_value": expected_trimmed,
                "actual_value": actual_value,
                "reason": f"Expected '{expected_trimmed}', found '{actual_value}'.",
            }

    if _has_valid_ocr_lines(after_context):
        pattern = re.compile(rf"(?:^|\s){re.escape(expected_trimmed)}(?:\s|$)")
        for line in after_context["ocr_lines"]:
            if not isinstance(line, dict):
                continue
            line_text = line.get("text")
            if isinstance(line_text, str) and pattern.search(line_text.strip()):
                return {
                    "status": "verified",
                    "expected": "element_value_equals",
                    "expected_value": expected_trimmed,
                    "evidence": "ocr",
                }
        if after_context["ocr_lines"]:
            return {
                "status": "failed",
                "expected": "element_value_equals",
                "expected_value": expected_trimmed,
                "reason": f"Exact value '{expected_trimmed}' was not found.",
            }

    return {
        "status": "uncertain",
        "expected": "element_value_equals",
        "expected_value": expected_trimmed,
        "reason": "Unable to read element value from UIA or OCR.",
    }


def verify_screen_change(before_context, after_context):
    """
    Compare two screen contexts and identify observable changes.
    This detects changes, not whether the intended action succeeded.
    """

    if not _has_valid_ui_elements(before_context) or not _has_valid_ocr_lines(before_context):
        return {
            "status": "uncertain",
            "reason": "Before-context UI elements or OCR lines are missing or malformed.",
        }

    if not _has_valid_ui_elements(after_context) or not _has_valid_ocr_lines(after_context):
        return {
            "status": "uncertain",
            "reason": "After-context UI elements or OCR lines are missing or malformed.",
        }

    def get_ui_signature(context):
        signatures = set()
        for element in context["ui_elements"]:
            if not isinstance(element, dict):
                continue
            bounds = element.get("bounds")
            if not isinstance(bounds, dict):
                continue
            element_text = element.get("text")
            text_value = element_text.strip() if isinstance(element_text, str) else ""
            attrs = element.get("attributes") if isinstance(element.get("attributes"), dict) else {}
            signatures.add(
                (
                    element.get("element_type"),
                    text_value,
                    bounds.get("x"),
                    bounds.get("y"),
                    bounds.get("width"),
                    bounds.get("height"),
                    attrs.get("is_focused"),
                    attrs.get("value"),
                )
            )
        return signatures

    def get_ocr_signature(context):
        lines = set()
        for line in context["ocr_lines"]:
            if not isinstance(line, dict):
                continue
            line_text = line.get("text")
            if isinstance(line_text, str):
                lines.add(line_text.strip())
        return lines

    before_ui = get_ui_signature(before_context)
    after_ui = get_ui_signature(after_context)

    added_elements = after_ui - before_ui
    removed_elements = before_ui - after_ui

    before_ocr = get_ocr_signature(before_context)
    after_ocr = get_ocr_signature(after_context)

    added_lines = after_ocr - before_ocr
    removed_lines = before_ocr - after_ocr

    screen_changed = bool(
        added_elements
        or removed_elements
        or added_lines
        or removed_lines
    )

    return {
        "status": (
            "screen_changed"
            if screen_changed
            else "no_detectable_change"
        ),
        "ui_elements_added": len(added_elements),
        "ui_elements_removed": len(removed_elements),
        "ocr_lines_added": len(added_lines),
        "ocr_lines_removed": len(removed_lines),
    }

if __name__ == "__main__":

    before_context = {
        "ui_elements": [
            {
                "element_type": "button",
                "text": "Timeline Section",
                "bounds": {"y": 602}
            }
        ]
    }

    after_context = {
        "ui_elements": [
            {
                "element_type": "button",
                "text": "Timeline Section",
                "bounds": {"y": 752}
            }
        ]
    }

    expected = {
        "kind": "element_position_changed",
        "target_text": "Timeline Section",
        "options": {
            "minimum_delta": 20
        }
    }

    result = verify_outcome(
        before_context,
        after_context,
        expected
    )

    print(result)