
from src.verification.action_request import ActionRequest

# Actions that can execute without an additional confirmation
AUTO_ALLOWED_ACTIONS = {
    "scroll",
    "hover",
    "arrow_up",
    "arrow_down",
    "wait_for",
    "show_desktop",
    "open_application",
    "launch_application",
    "activate_window",
    "set_window_state",
}

# Actions requiring explicit user approval
CONFIRMATION_REQUIRED_ACTIONS = {
    "click",
    "double_click",
    "click_and_observe",
    "type_text",
    "press_key",
    "hotkey",
    "drag",
    "navigate_url",
}

# Permanently prohibited operation types
PROHIBITED_ACTIONS = {
    "kernel_operation",
    "execute_kernel_code",
    "load_kernel_driver",
    "install_kernel_driver",
    "kernel_memory_access",
}


def evaluate_action(request: ActionRequest) -> dict:
    """
    Evaluate whether an ActionRequest is allowed, requires approval,
    or is prohibited.
    """

    if not isinstance(request, ActionRequest):
        return {
            "decision": "blocked",
            "reason": "Expected an ActionRequest object.",
            "action": None,
        }

    action = request.action

    if not isinstance(action, str) or not action.strip():
        return {
            "decision": "blocked",
            "reason": "Invalid action name.",
            "action": action
        }

    action = action.strip().casefold()

    # 1. Permanent restrictions
    if (
        action in PROHIBITED_ACTIONS
        or "kernel" in action
    ):
        return {
            "decision": "blocked",
            "reason": "Kernel-level operations are prohibited.",
            "action": action,
        }

    # 2. Actions requiring user confirmation
    if action in CONFIRMATION_REQUIRED_ACTIONS:
        return {
            "decision": "confirmation_required",
            "reason": "This action requires explicit user approval.",
            "action": action,
        }

    # 3. Automatically permitted actions
    if action in AUTO_ALLOWED_ACTIONS:
        return {
            "decision": "allowed",
            "reason": "Action is permitted by the current policy.",
            "action": action,
        }

    # 4. Fail closed for unknown actions
    return {
        "decision": "blocked",
        "reason": "Action is not registered in the safety policy.",
        "action": action,
    }


if __name__ == "__main__":

    test_requests = [
        ActionRequest(action="scroll", parameters={"amount": -3}),
        ActionRequest(action="click", target={"text": "Save"}),
        ActionRequest(action="type_text", target={"text": "Search"}, parameters={"text": "hello"}),
        ActionRequest(action="hotkey", parameters={"keys": ["ctrl", "c"]}),
        ActionRequest(action="open_application", parameters={"application": "notepad"}),
        ActionRequest(action="load_kernel_driver"),
        ActionRequest(action="unknown_action"),
    ]

    for request in test_requests:
        print(
            request.action,
            "->",
            evaluate_action(request),
        )
