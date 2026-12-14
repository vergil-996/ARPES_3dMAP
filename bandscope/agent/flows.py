"""Declarations of personal plugins: parameterized flows and algorithm contracts.

A flow never names a data source, a page or a revision. It binds to the run's source
and page, to its own parameters and to the receipts of earlier steps, so one revision
can be re-run on another dataset with other selections and another directory. Nothing
in this module executes anything: checking a declaration is static, and an algorithm's
source is only parsed, never imported or run.
"""
from __future__ import annotations

import ast
import math
import re

from bandscope.agent.personal import USABLE, parse_action

SCHEMA = 1
FLOW_ACTIONS = ("describe_page", "run_selection_edc", "export_1d", "export_map", "measure")
ALGORITHM_OUTPUTS = ("curve_1d", "curves_1d", "map_2d", "volume_3d", "volume_4d")
#: Axis roles of a volume, and the rank of each volume output kind.
ROLES = ("X", "Y", "E", "T")
VOLUME_KINDS = {"volume_3d": 3, "volume_4d": 4}
PARAM_TYPES = ("text", "filename", "integer", "number", "boolean", "selection_ids", "quantity")
INPUTS = ("source", "page", "directory")
WRITES = ("page", "directory")
MAX_STEPS = 16
MAX_PARAMETERS = 16
MAX_SAMPLES = 8
MAX_SOURCE = 64 * 1024
ALLOWED_IMPORTS = ("numpy", "scipy", "math", "typing", "functools", "itertools", "collections")
FORBIDDEN_NAMES = ("eval", "exec", "compile", "open", "__import__", "input", "breakpoint")
FORBIDDEN_ATTRIBUTES = ("__class__", "__bases__", "__mro__", "__subclasses__", "__globals__",
                        "__builtins__", "__dict__", "__code__")

_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
_SELECTION_ID = re.compile(r"[1-9][0-9]{0,7}")
_FILENAME = re.compile(r"[\w-][\w -]{0,95}\.[A-Za-z0-9]{1,8}")
_STEP_IDS = {"describe_page": "describe", "run_selection_edc": "edc", "measure": "measure"}


class FlowError(ValueError):
    """A declaration or a binding the host refuses; the code is stable."""

    def __init__(self, code, field="", **details):
        self.code = code
        self.field = field
        self.details = details
        super().__init__(code)


def _reference(value):
    return value if isinstance(value, str) and len(value) > 1 and value.startswith("$") else None


def _walk(value, path=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _walk(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk(item, f"{path}[{index}]")
    else:
        yield path, value


def _value_ok(value, kind) -> bool:
    if kind == "text":
        return isinstance(value, str) and 0 < len(value.strip()) <= 128
    if kind == "filename":
        return isinstance(value, str) and bool(_FILENAME.fullmatch(value)) and "." in value
    if kind == "integer":
        return type(value) is int and 0 <= value <= 10 ** 9
    if kind in ("number", "quantity"):
        return type(value) in (int, float) and math.isfinite(value)
    if kind == "boolean":
        return type(value) is bool
    if kind == "selection_ids":
        return (isinstance(value, list) and 1 <= len(value) <= 128
                and all(isinstance(item, str) and _SELECTION_ID.fullmatch(item) for item in value)
                and len(set(value)) == len(value))
    return False


def _numeric(value) -> bool:
    """A finite number or a non-empty nested list of them: what a synthetic sample may hold."""
    if type(value) in (int, float):
        return math.isfinite(value)
    return isinstance(value, list) and bool(value) and all(_numeric(item) for item in value)


def _shape(value):
    """The shape of a nested list of numbers, or None when it is not one."""
    if isinstance(value, list):
        return (len(value),) + (_shape(value[0]) if value else ())
    return () if type(value) in (int, float) else None


def _expected_ok(value) -> bool:
    """A sample's expected values: one output's fields, or several outputs by name."""
    if not isinstance(value, dict) or not value:
        return False
    if all(_numeric(item) for item in value.values()):
        return True
    return all(isinstance(item, dict) and item and all(_numeric(inner) for inner in item.values())
               for item in value.values())


def _check_parameters(payload, bad) -> dict:
    raw = payload.get("parameters", [])
    if not isinstance(raw, list) or len(raw) > MAX_PARAMETERS:
        bad("invalid_parameters", "parameters")
        return {}
    found = {}
    for index, item in enumerate(raw):
        field = f"parameters[{index}]"
        if not isinstance(item, dict):
            bad("invalid_parameter", field)
            continue
        name, kind, unit = item.get("name"), item.get("type"), item.get("unit", "")
        if (not isinstance(name, str) or not _NAME.fullmatch(name) or name in found
                or name in INPUTS or name == "run"):
            bad("invalid_parameter_name", field)
            continue
        if kind not in PARAM_TYPES:
            bad("invalid_parameter_type", field)
            continue
        if not isinstance(unit, str):
            bad("invalid_unit", field)
            continue
        if kind == "quantity" and not unit.strip():
            bad("missing_unit", field)
        if "default" in item and not _value_ok(item["default"], kind):
            bad("invalid_default", field)
        choices = item.get("choices")
        if choices is not None and (not isinstance(choices, list) or not choices
                                    or not all(_value_ok(choice, kind) for choice in choices)):
            bad("invalid_choices", field)
        found[name] = kind
    return found


def _check_header(payload, kind, bad) -> bool:
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA or payload.get("kind") != kind:
        bad("not_a_" + kind, "schema")
        return False
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        bad("invalid_name", "name")
    if not isinstance(payload.get("description", ""), str) or len(payload.get("description", "")) > 500:
        bad("invalid_description", "description")
    return True


def _check_inputs(payload, bad) -> list:
    inputs = payload.get("inputs")
    if (not isinstance(inputs, list) or any(item not in INPUTS for item in inputs)
            or len(set(inputs)) != len(inputs)):
        bad("invalid_inputs", "inputs")
        return []
    return inputs


def check_flow(payload, *, resolve=None) -> list:
    """Static problems of a flow declaration; an empty list means it is well formed.

    resolve(action_reference) returns the bound library action as a mapping with its
    digest, or None when the library does not offer it.
    """
    problems = []

    def bad(code, field, **details):
        problems.append({"code": code, "field": field, **details})

    if not _check_header(payload, "flow", bad):
        return problems
    parameters = _check_parameters(payload, bad)
    inputs = _check_inputs(payload, bad)
    writes = payload.get("writes")
    if (not isinstance(writes, list) or any(item not in WRITES for item in writes)
            or len(set(writes)) != len(writes)):
        bad("invalid_writes", "writes")
        writes = []
    steps = payload.get("steps")
    if not isinstance(steps, list) or not steps or len(steps) > MAX_STEPS:
        bad("invalid_steps", "steps")
        steps = []
    seen, needs = {}, {"target": False, "page": False, "directory": False}
    for index, step in enumerate(steps):
        field = f"steps[{index}]"
        if not isinstance(step, dict):
            bad("invalid_step", field)
            continue
        step_id, action, args = step.get("id"), step.get("action"), step.get("args")
        if (not isinstance(step_id, str) or not _NAME.fullmatch(step_id) or step_id in seen
                or step_id in INPUTS or step_id == "run"):
            bad("invalid_step_id", field)
            continue
        if not isinstance(args, dict):
            bad("invalid_args", field)
            continue
        if not isinstance(action, str):
            bad("unknown_action", field)
            continue
        bound = parse_action(action)
        if bound:
            if bound[1] is None:
                bad("unbound_action", field, action=action)
            elif resolve is not None:
                found = resolve(action)
                if found is None:
                    bad("unknown_action", field, action=action)
                elif step.get("digest") != found.get("digest"):
                    bad("content_mismatch", field, action=action)
            needs["target"] = needs["page"] = True
        elif action not in FLOW_ACTIONS:
            bad("unknown_action", field, action=action)
        else:
            needs["target"] = True
            if action in ("export_1d", "export_map"):
                needs["directory"] = True
            elif action == "run_selection_edc" and args.get("register") is True:
                needs["page"] = True
        for path, value in _walk(args):
            reference = _reference(value)
            if reference is None:
                continue
            head, _, name = reference[1:].partition(".")
            where = f"{field}.{path}"
            if head == "run":
                if not name or not _NAME.fullmatch(name):
                    bad("invalid_reference", where, reference=reference)
            elif head in INPUTS:
                if head not in inputs:
                    bad("undeclared_input", where, reference=reference)
            elif head in parameters:
                if name:
                    bad("invalid_reference", where, reference=reference)
                elif (action == "measure" and args.get("units") == "physical"
                      and path.startswith(("ranges", "boxes")) and parameters[head] != "quantity"):
                    bad("missing_unit", where, reference=reference)
            elif head == step_id:
                bad("circular_reference", where, reference=reference)
            elif head in seen:
                if not name:
                    bad("invalid_reference", where, reference=reference)
            else:
                bad("unknown_reference", where, reference=reference)
        for key in ("source_id", "page_id", "revision"):
            if key in args and _reference(args[key]) is None:
                bad("literal_target", f"{field}.{key}", key=key)
        if action in ("run_selection_edc", "export_1d", "export_map"):
            request = args.get("request_id")
            if not (isinstance(request, str) and request.startswith("$run.")):
                bad("missing_request_id", f"{field}.request_id")
        seen[step_id] = step
    if needs["target"] and not {"source", "page"} <= set(inputs):
        bad("missing_input", "inputs", input="page" if "source" in inputs else "source")
    if needs["page"] and "page" not in writes:
        bad("undeclared_write", "writes", write="page")
    if needs["directory"]:
        if "directory" not in writes:
            bad("undeclared_write", "writes", write="directory")
        if "directory" not in inputs:
            bad("missing_input", "inputs", input="directory")
    return problems


def _check_source(source, entry, bad) -> None:
    """Read the source without running it: entry point, imports, escape-prone names.

    Defence in depth for drafts that are only stored and reviewed. It is not a boundary:
    only the isolated process decides what may actually run.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        bad("source_syntax", "source")
        return
    if entry not in {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}:
        bad("missing_entry", "source", entry=entry)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module = alias.name.split(".")[0]
                if module not in ALLOWED_IMPORTS:
                    bad("forbidden_import", "source", module=module)
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if node.level or module not in ALLOWED_IMPORTS:
                bad("forbidden_import", "source", module=module or ".")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            bad("forbidden_name", "source", name=node.id)
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRIBUTES:
            bad("forbidden_attribute", "source", name=node.attr)


def check_algorithm(payload) -> list:
    """Static problems of an algorithm declaration. The source is parsed, never run."""
    problems = []

    def bad(code, field, **details):
        problems.append({"code": code, "field": field, **details})

    if not _check_header(payload, "algorithm", bad):
        return problems
    _check_parameters(payload, bad)
    inputs = _check_inputs(payload, bad)
    volume = any(isinstance(item, dict) and item.get("kind") in VOLUME_KINDS
                 for item in payload.get("outputs") or ())
    if volume:
        # A volume algorithm reads the source itself, never one page.
        if inputs != ["source"]:
            bad("invalid_inputs", "inputs")
    elif not {"source", "page"} <= set(inputs):
        bad("missing_input", "inputs", input="page" if "source" in inputs else "source")
    outputs = payload.get("outputs")
    if not isinstance(outputs, list) or not outputs or len(outputs) > 8:
        bad("invalid_outputs", "outputs")
    else:
        names = set()
        for index, item in enumerate(outputs):
            field = f"outputs[{index}]"
            if not isinstance(item, dict) or item.get("kind") not in ALGORITHM_OUTPUTS:
                bad("invalid_output", field)
                continue
            if not isinstance(item.get("name"), str) or not _NAME.fullmatch(item["name"]) or item["name"] in names:
                bad("invalid_output_name", field)
                continue
            if not isinstance(item.get("unit"), str):
                bad("missing_unit", field)
            for key in ("label", "axis_unit", "axis2_unit", "axis_label", "axis2_label"):
                if key in item and not isinstance(item[key], str):
                    bad("invalid_output", field, key=key)
            labels = item.get("labels")
            if labels is not None and (item.get("kind") != "curves_1d" or not isinstance(labels, list)
                                       or not 1 <= len(labels) <= 64
                                       or not all(isinstance(text, str) and text.strip() and len(text) <= 64
                                                  for text in labels)):
                bad("invalid_labels", field)
            if item.get("kind") in VOLUME_KINDS:
                axes = item.get("axes")
                if (not isinstance(axes, list) or len(axes) != VOLUME_KINDS[item["kind"]]
                        or len(set(axes)) != len(axes) or any(role not in ROLES for role in axes)):
                    bad("invalid_output_axes", field)
            names.add(item["name"])
    for index, item in enumerate(payload.get("parameters") or ()):
        if isinstance(item, dict) and "axis" in item and item["axis"] not in ("x", "y"):
            bad("invalid_axis", f"parameters[{index}]")
    if volume:
        chunking = payload.get("chunking")
        halo = chunking.get("halo", {}) if isinstance(chunking, dict) else None
        if (not isinstance(chunking, dict) or not isinstance(chunking.get("axes"), list)
                or not chunking["axes"] or any(role not in ROLES for role in chunking["axes"])
                or len(set(chunking["axes"])) != len(chunking["axes"])
                # A joint calculation needs the whole approved scan sequence at every position.
                or (payload.get("joint") is True and "T" in chunking["axes"])
                or not isinstance(halo, dict)
                or any(role not in ROLES or type(size) is not int or not 0 <= size <= 64
                       for role, size in halo.items())):
            bad("invalid_chunking", "chunking")
    samples = payload.get("samples", [])
    if not isinstance(samples, list) or len(samples) > MAX_SAMPLES:
        bad("invalid_samples", "samples")
    else:
        for index, sample in enumerate(samples):
            if (not isinstance(sample, dict) or not isinstance(sample.get("inputs"), dict)
                    or not isinstance(sample.get("expected"), dict)
                    or not sample["inputs"] or not sample["expected"]
                    or not all(_numeric(value) for value in sample["inputs"].values())
                    or not _expected_ok(sample["expected"])):
                bad("invalid_sample", f"samples[{index}]")
            elif volume:
                roles, shape = sample.get("axes"), _shape(sample["inputs"].get("data"))
                if (not isinstance(roles, list) or any(role not in ROLES for role in roles)
                        or len(set(roles)) != len(roles) or shape is None or len(shape) != len(roles)
                        or set(sample["inputs"]) - {"reference", "reference_T"} != {"data", *roles}
                        or ("reference" in sample["inputs"]) != ("reference_T" in sample["inputs"])
                        or any(len(sample["inputs"][role]) != size for role, size in zip(roles, shape))):
                    bad("invalid_sample", f"samples[{index}]")
    source = payload.get("source")
    entry = payload.get("entry", "run")
    if not isinstance(entry, str) or not entry.isidentifier():
        bad("invalid_entry", "entry")
        entry = "run"
    if not isinstance(source, str) or not source.strip() or len(source) > MAX_SOURCE:
        bad("invalid_source", "source")
    else:
        _check_source(source, entry, bad)
    return problems


def parameter_values(payload, given) -> dict:
    """Check supplied parameters against the declaration and fill in the defaults."""
    values, supplied = {}, given if isinstance(given, dict) else {}
    declared = {item["name"]: item for item in payload.get("parameters") or () if isinstance(item, dict)}
    unknown = sorted(set(supplied) - set(declared))
    if unknown:
        raise FlowError("unknown_parameter", "params", parameters=unknown)
    for name, item in declared.items():
        if name in supplied:
            value = supplied[name]
        elif "default" in item:
            value = item["default"]
        elif item.get("required", True):
            raise FlowError("missing_parameter", f"params.{name}", parameter=name)
        else:
            continue
        if not _value_ok(value, item.get("type")):
            raise FlowError("invalid_parameter", f"params.{name}", parameter=name)
        if item.get("choices") is not None and value not in item["choices"]:
            raise FlowError("invalid_parameter", f"params.{name}", parameter=name)
        values[name] = value
    return values


def _resolve(value, *, inputs, params, outputs, run_id, step_id, known):
    reference = _reference(value)
    if reference is not None:
        head, _, field = reference[1:].partition(".")
        if head == "run":
            return f"{run_id}-{field or step_id}"
        if head in inputs:
            return inputs[head]
        if head in params:
            return params[head]
        if head in outputs:
            receipt = outputs[head]
            if not field or not isinstance(receipt, dict):
                raise FlowError("missing_output", f"steps.{step_id}", step=head, output=field)
            # A dotted path walks the receipt's own mappings, e.g. $step.pages.<output name>.
            value = receipt
            for part in field.split("."):
                if not isinstance(value, dict) or part not in value or value[part] is None:
                    raise FlowError("missing_output", f"steps.{step_id}", step=head, output=field)
                value = value[part]
            return value
        if head in known:
            raise FlowError("missing_output", f"steps.{step_id}", step=head, output=field)
        raise FlowError("unknown_reference", f"steps.{step_id}", reference=reference)
    if isinstance(value, list):
        return [_resolve(item, inputs=inputs, params=params, outputs=outputs, run_id=run_id,
                         step_id=step_id, known=known) for item in value]
    if isinstance(value, dict):
        return {key: _resolve(item, inputs=inputs, params=params, outputs=outputs, run_id=run_id,
                             step_id=step_id, known=known) for key, item in value.items()}
    return value


def bind_step(step, *, inputs, params, outputs, run_id, known=()) -> dict:
    """Concrete arguments of one step for this run; known names the flow's step ids."""
    return _resolve(step.get("args") or {}, inputs=inputs, params=params, outputs=outputs,
                    run_id=run_id, step_id=str(step.get("id")), known=frozenset(known))


def upgrade_binding(declaration, plugin_id, library):
    """A copy of a flow that binds the library's current default version of one algorithm.

    The old revision keeps its binding; the caller saves this copy as a new revision,
    shows the difference and validates it again before publishing.
    """
    entry, revision = library.entry(plugin_id), library.default(plugin_id)
    if (entry is None or revision is None or revision.state != USABLE
            or not revision.enabled or not entry.enabled):
        raise FlowError("dependency_unavailable", plugin_id=plugin_id)
    steps, changed = [], False
    for step in declaration.get("steps") or ():
        parsed = parse_action(step.get("action")) if isinstance(step, dict) else None
        if parsed and parsed[0] == plugin_id:
            step = {**step, "action": "library:" + plugin_id + "@" + str(revision.version),
                    "digest": revision.digest}
            changed = True
        steps.append(step)
    if not changed:
        raise FlowError("not_bound", plugin_id=plugin_id)
    return {**declaration, "steps": steps}


def _step_id(action, args, count, used):
    base = str(args.get("fmt") or "export") if action == "export_1d" else _STEP_IDS.get(action, action)
    step_id, suffix = base, 1
    while step_id in used:
        suffix += 1
        step_id = f"{base}{suffix}"
    return step_id


def draft_from_calls(calls, *, name="", description="") -> dict:
    """Turn a finished task's successful calls into a parameterized flow draft."""
    kept = [(str(call.get("name")), dict(call.get("args") or {}), call.get("result") or {})
            for call in calls if isinstance(call, dict) and call.get("name") in FLOW_ACTIONS
            and isinstance(call.get("result"), dict) and call["result"].get("ok")]
    if not kept:
        raise FlowError("no_calls")
    if len({str(args.get("source_id")) for _, args, _ in kept}) != 1:
        raise FlowError("mixed_sources")
    base_page = str(kept[0][1].get("page_id", ""))
    steps, parameters, produced, described, counts, outputs = [], [], {}, {}, {}, []
    for action, args, result in kept:
        counts[action] = counts.get(action, 0) + 1
        step_id = _step_id(action, args, counts[action], {step["id"] for step in steps})
        page = str(args.get("page_id", ""))
        if page != base_page and page not in produced:
            raise FlowError("unknown_page", step=step_id)
        if "revision" in args and page not in described:
            raise FlowError("undescribed_page", step=step_id)
        bound = {}
        for key, value in args.items():
            if key == "source_id":
                bound[key] = "$source"
            elif key == "page_id":
                bound[key] = "$page" if page == base_page else "$" + produced[page] + ".result_page_id"
            elif key == "revision":
                bound[key] = "$" + described[page] + ".revision"
            elif key == "request_id":
                bound[key] = "$run." + step_id
            elif key == "selection_ids":
                if not any(item["name"] == "selection_ids" for item in parameters):
                    parameters.append({"name": "selection_ids", "type": "selection_ids", "label": "选区编号",
                                       "unit": "", "required": True})
                bound[key] = "$selection_ids"
            elif key == "filename":
                parameter = str(args.get("fmt", "file")) + "_name"
                if not any(item["name"] == parameter for item in parameters):
                    parameters.append({"name": parameter, "type": "filename",
                                       "label": str(args.get("fmt", "file")).upper() + " 文件名", "unit": "",
                                       "default": value, "required": True})
                bound[key] = "$" + parameter
            else:
                bound[key] = value
        steps.append({"id": step_id, "action": action, "args": bound})
        if action == "describe_page":
            described.setdefault(page, step_id)
        new_page = result.get("result_page_id")
        if new_page:
            produced[str(new_page)] = step_id
            outputs.append({"step": step_id, "kind": "page"})
        if action == "export_1d":
            outputs.append({"step": step_id, "kind": "file"})
    writes = []
    if any(step["action"] == "run_selection_edc" and step["args"].get("register") is True for step in steps):
        writes.append("page")
    if any(step["action"] == "export_1d" for step in steps):
        writes.append("directory")
    return {
        "schema": SCHEMA, "kind": "flow", "name": str(name or "未命名流程")[:80],
        "description": str(description or "")[:500], "parameters": parameters,
        "inputs": ["source", "page"] + (["directory"] if "directory" in writes else []),
        "steps": steps, "writes": writes, "outputs": outputs,
    }
