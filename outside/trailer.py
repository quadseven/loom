"""Check a commit message trailer against an outside project's trailer rule.

The trailer must be the last three lines of the message, in this order::

    Agent: <tool>/<model>
    Task: <TASK-nnnnnn or none>
    Signed-off-by: <Name> <email>

Returns the list of format codes that keep the message from meeting the rule,
or an empty list when it meets it.
"""

import re

_AGENT_RE = re.compile(r"^[^\s/]+/[^\s/]+$")
_TASK_RE = re.compile(r"^(TASK-\d{6}|none)$")
_SIGNOFF_RE = re.compile(r"^[^<>\s](?:[^<>]*[^<>\s])? <[^<>\s@]+@[^<>\s@]+>$")

_AGENT_KEY = "Agent: "
_TASK_KEY = "Task: "
_SIGNOFF_KEY = "Signed-off-by: "


def check_message(message: str) -> list[str]:
    lines = message.rstrip().splitlines()

    has_agent = any(line.startswith(_AGENT_KEY) for line in lines)
    has_task = any(line.startswith(_TASK_KEY) for line in lines)
    has_signoff = any(line.startswith(_SIGNOFF_KEY) for line in lines)
    if not (has_agent and has_task and has_signoff):
        return ["trailer-missing"]

    if len(lines) < 3:
        return ["trailer-order"]
    last = lines[-3:]
    if not (
        last[0].startswith(_AGENT_KEY)
        and last[1].startswith(_TASK_KEY)
        and last[2].startswith(_SIGNOFF_KEY)
    ):
        return ["trailer-order"]

    agent = last[0][len(_AGENT_KEY):]
    task = last[1][len(_TASK_KEY):]
    signoff = last[2][len(_SIGNOFF_KEY):]

    codes: list[str] = []
    if not _AGENT_RE.match(agent):
        codes.append("agent-format")
    if not _TASK_RE.match(task):
        codes.append("task-format")
    if not _SIGNOFF_RE.match(signoff):
        codes.append("signoff-format")
    return codes
