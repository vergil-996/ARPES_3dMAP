"""Unified three-level confirmation policy and operation classes (no Qt).

The policy only decides how much confirmation an operation needs. It never
grants a resource scope, never widens data/directory reach and never lets a
model approve a scientific criterion or a pending plan on the user's behalf.
"""
from __future__ import annotations

ASK = "ask"
AUTO = "auto"
ALWAYS = "always"
LEVELS = (ASK, AUTO, ALWAYS)
DEFAULT_LEVEL = AUTO

READ = "read"
SENSITIVE = "sensitive"
EXPORT = "export"
CHOICE = "choice"
ONESHOT = "oneshot"
COMMIT = "commit"
PROJECT_EDIT = "project_edit"
PROJECT_CHECK = "project_check"
SYNTHETIC_TEST = "synthetic_test"
FIX_CODE = "fix_code"
FIRST_LOAD = "first_load"
RELOAD = "reload"
INSTALL = "install"

OP_CLASSES = (
    READ, SENSITIVE, EXPORT, CHOICE, ONESHOT, COMMIT, PROJECT_EDIT, PROJECT_CHECK,
    SYNTHETIC_TEST, FIX_CODE, FIRST_LOAD, RELOAD, INSTALL,
)

_DECISIONS = {
    READ: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    SENSITIVE: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    EXPORT: {ASK: "ask", AUTO: "ask", ALWAYS: "auto"},
    CHOICE: {ASK: "user", AUTO: "user", ALWAYS: "user"},
    ONESHOT: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    COMMIT: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    PROJECT_EDIT: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    PROJECT_CHECK: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    SYNTHETIC_TEST: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    FIX_CODE: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    FIRST_LOAD: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    RELOAD: {ASK: "ask", AUTO: "auto", ALWAYS: "auto"},
    INSTALL: {ASK: "click", AUTO: "click", ALWAYS: "click"},
}

_FORCED = frozenset({CHOICE, INSTALL})

_INTERACTION = frozenset({"ask_user", "present_plan", "update_goal", "propose_skill"})
_READ = frozenset({
    "get_workspace", "describe_page", "measure", "inspect_controls", "task_status",
    "task_stop", "preview", "manage_view", "create_result", "run_selection_edc",
    "list_plugin_actions", "describe_plugin_action", "query_plugin_api",
    "list_projects", "find_project", "read_project_file", "diff_project",
    "check_project",
})
_SENSITIVE = frozenset({
    "observe_plot", "export_1d", "export_map", "operate_control", "run_plugin_action",
    "manage_view",
})
_COMMIT = frozenset({"commit_result"})
_EDIT = frozenset({"write_project_file", "delete_project_file"})
_RETIRED = frozenset({"save_draft", "validate_draft", "test_algorithm", "run_volume_action"})


def classify(name, args):
    """Operation class of one concrete call. Never raises for retired names."""
    args = args if isinstance(args, dict) else {}
    if name in _INTERACTION:
        return CHOICE
    if name == "run_oneshot_code":
        outputs = args.get("outputs")
        if isinstance(outputs, list) and any(
            isinstance(item, dict) and item.get("filename") for item in outputs
        ):
            return EXPORT
        return ONESHOT
    if name in _COMMIT:
        return COMMIT
    if name == "write_project_file":
        return FIX_CODE if args.get("fix_of") else PROJECT_EDIT
    if name == "delete_project_file":
        return PROJECT_EDIT
    if name == "test_project":
        return SYNTHETIC_TEST
    if name == "load_project":
        return FIRST_LOAD
    if name == "reload_project":
        return RELOAD
    if name in ("export_1d", "export_map"):
        return EXPORT
    if name in ("operate_control", "run_plugin_action", "observe_plot"):
        return SENSITIVE
    if name == "preview":
        return SENSITIVE if args.get("image") else READ
    if name == "manage_view":
        return SENSITIVE if args.get("action") == "delete_page" else READ
    if name in _READ:
        return READ
    # A retired or otherwise undeclared name is never auto-approved.
    if name in _RETIRED:
        return SENSITIVE
    from bandscope.agent.tools import TOOLS
    spec = TOOLS.get(name)
    if spec is not None:
        if spec.interaction:
            return CHOICE
        return spec.op_class or READ
    return SENSITIVE


def decide(level, op_class):
    """Confirmation decision for a level and operation class."""
    if level not in LEVELS:
        raise ValueError("Unknown policy level: " + str(level))
    row = _DECISIONS.get(op_class)
    if row is None:
        raise ValueError("Unknown operation class: " + str(op_class))
    return row[level]


def forced(op_class):
    """True when no authorization level can bypass the user's explicit decision."""
    return op_class in _FORCED
