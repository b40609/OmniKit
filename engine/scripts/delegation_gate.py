# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""獨立 PreToolUse 入口，僅交給新派工事件，保留 Q18 原 matcher。"""
import sys

MATCHER = (
    r"^(?:(?:mcp__t3(?:[-_]code(?:_direct)?)?__|mcp_t3(?:[-_]code(?:_direct)?)?_)?"
    r"(?:delegate_task|create_threads|tool_call)|Agent|Task|spawn_agent|invoke_subagent)$"
)


def selftest() -> int:
    import re

    assert re.fullmatch(MATCHER, "mcp__t3_code_direct__delegate_task")
    assert re.fullmatch(MATCHER, "invoke_subagent")
    assert not re.fullmatch(MATCHER, "t3_thread_handoff")
    assert not re.fullmatch(MATCHER, "Bash")
    print("delegation_gate selftest OK")
    return 0


if __name__ == "__main__":
    import harness_hooks

    sys.exit(selftest() if "--selftest" in sys.argv else harness_hooks.main(delegation_only=True))
