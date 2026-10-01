"""Schema introspection for Proc and ProcGroup classes.

Two views are produced for a process:

* :func:`format_process_detail` renders the legacy human-readable text, and
* :func:`get_argument_schema` returns a machine-usable argument schema derived
  from the *same* argx parser objects pipen-args builds for
  ``pipen run <ns> <proc>``, so the schema cannot drift from the CLI.
"""
from __future__ import annotations

import argparse
import inspect
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from pydantic import BaseModel, Field


@dataclass
class FieldDef:
    name: str        # Python identifier used as parameter name
    cli_arg: str     # CLI flag, e.g. "--in.infile", "--GroupName.input"
    type_: Any       # Python type annotation
    default: Any     # inspect.Parameter.empty means required
    description: str


_STANDARD_FIELDS: list[FieldDef] = [
    FieldDef("outdir", "--outdir", str, None,
             "Output directory of the pipeline"),
    FieldDef("forks", "--forks", int, None,
             "Number of jobs to run simultaneously"),
    FieldDef("scheduler", "--scheduler", str, None,
             "Scheduler to run the jobs"),
    FieldDef("profile", "--profile", str, None,
             "Configuration profile to use"),
    FieldDef("cache", "--cache", str, None,
             "Cache strategy: true/false/force"),
]


def _parse_input_channels(input_spec: str | list | None) -> list[tuple[str, str]]:
    """Parse proc.input into (channel_name, channel_type) pairs."""
    if not input_spec:
        return []
    if isinstance(input_spec, (list, tuple)):
        spec_str = ",".join(input_spec)
    else:
        spec_str = str(input_spec)
    channels = []
    for part in spec_str.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            name, ch_type = part.split(":", 1)
        else:
            name, ch_type = part, "var"
        channels.append((name.strip(), ch_type.strip()))
    return channels


def _parse_output_channels(output_spec: str | list | None) -> list[tuple[str, str]]:
    """Parse proc.output into (channel_name, channel_type) pairs.

    ``"bam:file:{{in.infile}}.bam"`` -> ``("bam", "file")``. The third part
    (the output filename template) may contain colons, so only the first two
    parts are read. Outputs without an explicit type default to ``var``.
    """
    if not output_spec:
        return []
    if isinstance(output_spec, (list, tuple)):
        spec_str = ",".join(output_spec)
    else:
        spec_str = str(output_spec)
    channels = []
    for part in spec_str.split(","):
        part = part.strip()
        if not part:
            continue
        pieces = part.split(":")
        name = pieces[0].strip()
        ch_type = pieces[1].strip() if len(pieces) > 1 and pieces[1].strip() else "var"
        if name:
            channels.append((name, ch_type))
    return channels


_SAFE_TYPES = (int, float, bool, str, list, dict)


def _normalize_default(default: Any) -> Any:
    """Coerce non-JSON-serializable defaults to a plain Python equivalent."""
    if default is inspect.Parameter.empty or default is None:
        return default
    if isinstance(default, dict):
        return dict(default)
    if isinstance(default, list):
        return list(default)
    if isinstance(default, (int, float, bool, str)):
        return default
    # Anything else (custom objects, etc.) — drop the default
    return None


def _anno_type_to_python(attrs: dict, default: Any) -> Any:
    """Derive a Python type from pipen_annotate attrs and a default value."""
    type_map = {"int": int, "float": float, "bool": bool, "str": str}
    raw_type = attrs.get("type")
    if raw_type:
        py_type = type_map.get(str(raw_type), str)
    elif default is not inspect.Parameter.empty and default is not None:
        raw = type(default)
        if raw in _SAFE_TYPES:
            py_type = raw
        elif isinstance(default, dict):
            py_type = dict
        elif isinstance(default, list):
            py_type = list
        else:
            py_type = str
    else:
        py_type = str

    if attrs.get("array") or attrs.get("list") or isinstance(default, list):
        return list[str]
    return py_type


def get_proc_schema(proc_cls: type) -> list[FieldDef]:
    """Return FieldDefs for an eligible Proc class."""
    try:
        from pipen_annotate import annotate
        anno = annotate(proc_cls)
        input_anno = getattr(anno, "Input", {})
        envs_anno = getattr(anno, "Envs", {})
    except Exception:
        input_anno = {}
        envs_anno = {}

    fields: list[FieldDef] = []

    # Input channels — one parameter per channel, all required
    for ch_name, ch_type in _parse_input_channels(proc_cls.input):
        help_text = ""
        if ch_name in input_anno:
            help_text = getattr(input_anno[ch_name], "help", "") or ""
        if not help_text:
            help_text = f"Input channel '{ch_name}' (type: {ch_type})"
        field_name = re.sub(r"[^a-zA-Z0-9_]", "_", f"in_{ch_name}")
        fields.append(FieldDef(
            name=field_name,
            cli_arg=f"--in.{ch_name}",
            type_=str,
            default=inspect.Parameter.empty,
            description=help_text,
        ))

    # Documented envs only (avoids polluting the schema)
    for env_name, env_val in envs_anno.items():
        env_default = _normalize_default((proc_cls.envs or {}).get(env_name))
        help_text = getattr(env_val, "help", "") or f"Env var: {env_name}"
        attrs = getattr(env_val, "attrs", {})
        py_type = _anno_type_to_python(attrs, env_default)
        field_name = re.sub(r"[^a-zA-Z0-9_]", "_", f"envs_{env_name}")
        fields.append(FieldDef(
            name=field_name,
            cli_arg=f"--envs.{env_name}",
            type_=py_type,
            default=env_default,
            description=help_text,
        ))

    fields.extend(_STANDARD_FIELDS)
    return fields


def get_group_schema(group_cls: type) -> list[FieldDef]:
    """Return FieldDefs for an eligible ProcGroup class."""
    group_name = getattr(group_cls, "name", None) or group_cls.__name__
    defaults = getattr(group_cls, "DEFAULTS", None) or {}

    try:
        from pipen_annotate import annotate
        anno = annotate(group_cls)
        args_anno = getattr(anno, "Args", {})
    except Exception:
        args_anno = {}

    fields: list[FieldDef] = []

    for key, val in args_anno.items():
        help_text = getattr(val, "help", "") or ""
        attrs = getattr(val, "attrs", {})
        default = _normalize_default(defaults.get(key, inspect.Parameter.empty))
        py_type = _anno_type_to_python(attrs, default)
        field_name = re.sub(r"[^a-zA-Z0-9_]", "_", key)
        fields.append(FieldDef(
            name=field_name,
            cli_arg=f"--{group_name}.{key}",
            type_=py_type,
            default=default,
            description=help_text,
        ))

    fields.extend(_STANDARD_FIELDS)
    return fields


# ---------------------------------------------------------------------------
# Progressive-disclosure helpers
# ---------------------------------------------------------------------------

def _type_label(t: Any) -> str:
    """Return a short human-readable type label."""
    if hasattr(t, "__name__"):
        return t.__name__
    # e.g. list[str]
    return str(t).replace("typing.", "")


def get_eligible_items(nsmod: Any) -> list[tuple[str, type, str]]:
    """Return (proc_name, cls, kind) for all eligible Proc/ProcGroup in *nsmod*.

    *proc_name* is the name used when calling ``pipen run ns proc_name``:
    - For Proc: ``cls.name``
    - For ProcGroup: the attribute name in the module
    *kind* is ``"proc"`` or ``"group"``.
    """
    from pipen import Proc, ProcGroup
    from pipen_args import ProcGroup as ArgsProcGroup

    items: list[tuple[str, type, str]] = []
    for attrname in dir(nsmod):
        try:
            attrval = getattr(nsmod, attrname)
        except Exception:
            continue
        if not isinstance(attrval, type):
            continue
        if (
            issubclass(attrval, ProcGroup)
            and attrval is not ProcGroup
            and attrval is not ArgsProcGroup
        ):
            items.append((attrname, attrval, "group"))
        elif issubclass(attrval, Proc) and getattr(attrval, "input", None):
            items.append((getattr(attrval, "name", attrname), attrval, "proc"))
    return items


def format_process_listing(ns: str, nsmod: Any) -> str:
    """Return a human-readable listing of all eligible processes in a namespace."""
    from pipen_cli_run.entry import get_short_summary

    items = get_eligible_items(nsmod)
    if not items:
        return f"No eligible processes found in namespace '{ns}'."

    ns_desc = (
        get_short_summary(getattr(nsmod, "__doc__", None)) or f"Namespace {ns}"
    )
    lines = [
        f"Namespace: {ns}",
        f"Description: {ns_desc}",
        "",
        "Available processes:",
    ]
    for name, cls, kind in items:
        desc = get_short_summary(cls.__doc__) or "No description"
        lines.append(f"  {name} ({kind}): {desc}")
    lines += [
        "",
        f"Use get_process('{ns}', '<process_name>') to see detailed arguments.",
    ]
    return "\n".join(lines)


def format_process_detail(ns: str, name: str, cls: type) -> str:
    """Return a human-readable argument schema for a Proc or ProcGroup class."""
    from pipen import Proc
    from pipen_cli_run.entry import get_short_summary

    if issubclass(cls, Proc):
        fields = get_proc_schema(cls)
    else:
        fields = get_group_schema(cls)

    desc = get_short_summary(cls.__doc__) or "No description"
    lines = [
        f"Process: {name}  (namespace: {ns})",
        f"Description: {desc}",
        "",
        "Arguments:",
    ]

    required = [f for f in fields if f.default is inspect.Parameter.empty]
    optional = [f for f in fields if f.default is not inspect.Parameter.empty]

    if required:
        lines.append("  Required:")
        for f in required:
            lines.append(
                f"    {f.cli_arg} <{_type_label(f.type_)}>  {f.description}"
            )

    if optional:
        lines.append("  Optional:")
        for f in optional:
            default_str = "" if f.default is None else f" (default: {f.default!r})"
            lines.append(
                f"    {f.cli_arg} <{_type_label(f.type_)}>{default_str}"
                f"  {f.description}"
            )

    # Build a minimal example using only the first required arg (if any)
    lines.append("")
    lines.append("Example:")
    example_parts = []
    for f in required[:1]:
        example_parts += [f'"{f.cli_arg}"', '"<value>"']
    args_repr = "[" + ", ".join(example_parts) + "]" if example_parts else "[]"
    lines.append(f'  run_process("{ns}", "{name}", {args_repr})')

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Machine-usable argument schema
#
# Every value below is read off the argx actions pipen-args builds for the very
# same command line (`pipen run <ns> <proc>`), i.e. the objects that render
# `pipen run <ns> <proc> -h+`. Flags, types, requirement, defaults, choices and
# grouping therefore cannot drift from the CLI. The process's own
# input/output/envs declarations are used (a) to name the group an argument
# belongs to and (b) to sharpen the reported type; no flag name is hardcoded.
# ---------------------------------------------------------------------------

# pipen-args namespaces process arguments as `--<proc>.in.<channel>`,
# `--<proc>.envs.<key>` and `--<proc>.out.<channel>`; the `<proc>.` part is
# dropped when a single-process pipeline is flattened. These three tokens are
# pipen-args' own namespace names (they also title the `-h+` sections), so the
# schema groups arguments by them instead of re-deriving names itself.
_CHANNEL_GROUPS = ("in", "envs", "out")

# Docstring attribute markers understood by pipen-annotate/pipen for envs and
# ProcGroup args, mapped to the type label reported by the schema.
_TYPE_ATTRS: dict[str, str] = {
    "int": "int",
    "float": "float",
    "str": "str",
    "bool": "bool",
    "flag": "bool",
    "json": "json",
    "ns": "namespace",
    "namespace": "namespace",
    "list": "list",
    "array": "list",
}


class ProcessArgument(BaseModel):
    """One command-line argument accepted by ``pipen run <ns> <proc>``."""

    flag: str = Field(
        description="Primary CLI flag, e.g. '--envs.min_length'.",
    )
    aliases: list[str] = Field(
        default_factory=list,
        description="Alternative spellings of the same flag (hyphenated variants).",
    )
    dest: str = Field(
        description=(
            "Argument destination path as built by pipen-args, e.g. "
            "'envs.min_length' (dotted paths address nested namespaces)."
        ),
    )
    type: str = Field(
        description=(
            "Machine-usable type. Taken from the process's own declaration when "
            "it has one (channel type for in/out, docstring attribute or the "
            "declared default value for envs/args); otherwise the CLI/argx type."
        ),
    )
    type_source: str = Field(
        description=(
            "Where 'type' came from: 'declaration' (the process's "
            "input/output/envs declaration) or 'cli' (the argx type)."
        ),
    )
    cli_type: str = Field(
        description=(
            "Type the CLI uses to coerce the value (argx/pipen-args), e.g. "
            "'str', 'int', 'anypath', 'json'; 'bool' for flags."
        ),
    )
    required: bool = Field(
        description=(
            "True when the argument must be supplied: either the CLI marks it "
            "required, or it is an input channel with no default (pipen cannot "
            "run without input data)."
        ),
    )
    has_default: bool = Field(
        description="True when a default value exists (see 'default').",
    )
    default: Any = Field(
        default=None,
        description="Default value used when the flag is omitted (None if none).",
    )
    description: str = Field(
        description="Description of the argument, from the process docstring.",
    )
    group: str = Field(
        description=(
            "Argument group: 'in', 'envs' or 'out' for process arguments, "
            "'pipeline' for pipeline-level arguments."
        ),
    )
    proc: str = Field(
        description=(
            "Process owning the argument; empty string for pipeline-level "
            "arguments."
        ),
    )
    action: str = Field(
        description=(
            "argx/argparse action used for the flag, e.g. 'StoreAction', "
            "'StoreTrueAction', 'ClearExtendAction', 'NamespaceAction'."
        ),
    )
    nargs: int | str | None = Field(
        default=None,
        description="argparse nargs ('+' for list arguments, 0 for flags).",
    )
    choices: list[Any] | None = Field(
        default=None,
        description="Allowed values, when the argument is restricted to a set.",
    )


class ProcessArgumentSchema(BaseModel):
    """Machine-usable argument schema for one process or pipeline."""

    ns: str = Field(description="Namespace the process is registered under.")
    proc: str = Field(description="Process or pipeline name.")
    kind: str = Field(description="'proc' for a process, 'group' for a pipeline.")
    description: str = Field(description="Short description of the process.")
    source: str = Field(
        description=(
            "Where the schema was derived from: 'pipen-args' means the argx "
            "actions of the real CLI parser built for `pipen run <ns> <proc>`; "
            "'annotations' means a degraded fallback off pipen-annotate only."
        ),
    )
    notes: str | None = Field(
        default=None,
        description="Extra notes, e.g. why a fallback source was used.",
    )
    flatten_proc_args: bool = Field(
        description=(
            "True when the pipeline exposes a single process' arguments "
            "unprefixed (`--in.x`); False when they carry the process name "
            "(`--P1.in.x`)."
        ),
    )
    processes: list[str] = Field(
        default_factory=list,
        description="Processes of the pipeline this schema applies to.",
    )
    arguments: list[ProcessArgument] = Field(
        description="Every CLI argument, in CLI order.",
    )


class ProcessDetail(BaseModel):
    """Result of the ``get_process`` tool: legacy text plus structured schema."""

    text: str = Field(
        description=(
            "Human-readable rendering of the process argument schema "
            "(the legacy `get_process` output, unchanged)."
        ),
    )
    argument_schema: ProcessArgumentSchema | None = Field(
        default=None,
        description=(
            "Machine-usable argument schema for validating arguments before "
            "calling run_process; null when the process could not be inspected."
        ),
    )
    error: str | None = Field(
        default=None,
        description="Set when the process/namespace could not be resolved.",
    )


@contextmanager
def _pipen_args_parser(description: str) -> Iterator[Any]:
    """Yield a fresh pipen-args argx parser, isolated from global state.

    ``pipen_args.parser_.Parser`` is a process-wide singleton and its
    ``ProcGroup`` constructor grabs whatever instance it finds, so the
    singleton (and the MCP server's own ``sys.argv``, which pipen-args would
    otherwise parse) are detached while the schema is built, then restored.
    """
    from pipen_args.parser_ import Parser

    had_singleton = "_INST" in vars(Parser)
    saved_singleton = vars(Parser).get("_INST")
    saved_argv = sys.argv
    Parser._INST = None
    try:
        parser = Parser(description=description)
        sys.argv = [saved_argv[0] if saved_argv else "pipen"]
        yield parser
    finally:
        sys.argv = saved_argv
        if had_singleton:
            Parser._INST = saved_singleton
        else:
            try:
                del Parser._INST
            except AttributeError:  # pragma: no cover
                pass


def _build_pipeline(name: str, cls: type) -> Any:
    """Build the pipeline exactly as ``pipen run <ns> <name>`` does."""
    from pipen import Pipen, ProcGroup
    from pipen_args import ProcGroup as ArgsProcGroup

    if issubclass(cls, ProcGroup) and cls not in (ProcGroup, ArgsProcGroup):
        return cls().as_pipen(name, desc="")
    return Pipen(name, desc="").set_start(cls)


def _is_group(cls: type) -> bool:
    """Whether *cls* is a pipen ProcGroup (pipeline) rather than a Proc."""
    from pipen import ProcGroup
    from pipen_args import ProcGroup as ArgsProcGroup

    return (
        isinstance(cls, type)
        and issubclass(cls, ProcGroup)
        and cls not in (ProcGroup, ArgsProcGroup)
    )


def _channel_type_label(ch_type: str) -> str:
    """Map a channel type from an input/output spec to a type label."""
    # pipen's `var` channel type is a plain (string) value.
    return "str" if ch_type in ("var", "") else ch_type


def _python_type_label(value: Any) -> str:
    """Type label of a declared default value."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, dict):
        return "dict"
    if isinstance(value, (list, tuple, set, frozenset)):
        if value:
            return f"list[{_python_type_label(next(iter(value)))}]"
        return "list"
    return type(value).__name__


def _declared_type_from_attrs(attrs: Any, default: Any) -> tuple[str, str]:
    """Type label implied by an annotation's attributes / declared default."""
    attrs = attrs if hasattr(attrs, "get") else {}
    explicit = attrs.get("type")
    if explicit:
        return str(explicit), "declaration"
    for attr, label in _TYPE_ATTRS.items():
        if attrs.get(attr):
            return label, "declaration"
    if default is not None and default is not inspect.Parameter.empty:
        return _python_type_label(default), "declaration"
    return "str", "cli"


def _cli_type_label(action: Any) -> str:
    """Type label of an argx action: what the CLI coerces the value to."""
    action_name = type(action).__name__
    if action_name in (
        "StoreTrueAction",
        "StoreFalseAction",
        "StoreConstAction",
        "CountAction",
    ):
        return "bool"
    if action_name in (
        "AppendAction",
        "AppendConstAction",
        "ExtendAction",
        "ClearAppendAction",
        "ClearExtendAction",
    ):
        return f"list[{_scalar_type_label(action.type)}]"
    if action_name.endswith("NamespaceAction"):
        return "namespace"
    return _scalar_type_label(action.type)


def _scalar_type_label(arg_type: Any) -> str:
    """Label of an argx/argparse `type` value."""
    if arg_type is None:
        return "str"
    if isinstance(arg_type, str):
        return arg_type
    if isinstance(arg_type, type):
        return arg_type.__name__
    if callable(arg_type):
        return getattr(arg_type, "__qualname__", None) or repr(arg_type)
    return str(arg_type)


def _jsonable(value: Any) -> Any:
    """Coerce a parser default to a JSON-serializable value."""
    if value is None or value is inspect.Parameter.empty:
        return None
    if isinstance(value, str) and value == argparse.SUPPRESS:
        return None
    if isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "__fspath__"):
        return str(value)
    if hasattr(value, "items"):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    return str(value)


def _declaration_index(pipeline: Any, cls: type) -> dict[str, tuple[str, str]]:
    """Map declared argument paths to (type_label, type_source).

    Keys mirror the CLI paths pipen-args builds, e.g. ``P1.in.infile``,
    ``P1.envs.a``, ``P1.out.outfile`` and ``<GroupName>.<arg>``.
    """
    from pipen_annotate import annotate

    index: dict[str, tuple[str, str]] = {}
    for proc in pipeline.procs:
        pname = proc.name
        for ch_name, ch_type in _parse_input_channels(getattr(proc, "input", None)):
            index[f"{pname}.in.{ch_name}"] = (
                _channel_type_label(ch_type),
                "declaration",
            )
        for ch_name, ch_type in _parse_output_channels(getattr(proc, "output", None)):
            index[f"{pname}.out.{ch_name}"] = (
                _channel_type_label(ch_type),
                "declaration",
            )
        envs = getattr(proc, "envs", None) or {}
        envs_anno = getattr(annotate(proc), "Envs", {}) or {}
        for key, value in envs.items():
            item = envs_anno.get(key)
            index[f"{pname}.envs.{key}"] = _declared_type_from_attrs(
                getattr(item, "attrs", None), value
            )
    if _is_group(cls):
        group_name = getattr(cls, "name", None) or cls.__name__
        defaults = getattr(cls, "DEFAULTS", None) or {}
        args_anno = getattr(annotate(cls), "Args", {}) or {}
        for key in args_anno:
            item = args_anno.get(key)
            index[f"{group_name}.{key}"] = _declared_type_from_attrs(
                getattr(item, "attrs", None), defaults.get(key)
            )
    return index


def _classify_argument(
    dest: str,
    proc_names: list[str],
) -> tuple[str, str]:
    """Return (group, owner_proc) for a pipen-args destination path."""
    parts = [part for part in (dest or "").split(".") if part]
    owner = ""
    if len(parts) > 1 and parts[0] in proc_names:
        owner, parts = parts[0], parts[1:]
    if parts and parts[0] in _CHANNEL_GROUPS:
        if not owner and len(proc_names) == 1:
            # Flattened single-process pipeline: `--in.x` has no proc prefix.
            owner = proc_names[0]
        return parts[0], owner
    return "pipeline", owner


def get_argument_schema(ns: str, proc: str, cls: type) -> ProcessArgumentSchema:
    """Return the machine-usable argument schema of *cls*.

    The schema is read off the argx actions pipen-args builds for
    ``pipen run <ns> <proc>`` -- the same objects that render the CLI help --
    so it cannot drift from the command line the tool actually runs.
    """
    from pipen_cli_run.entry import get_short_summary

    kind = "group" if _is_group(cls) else "proc"
    description = get_short_summary(cls.__doc__) or "No description"

    with _pipen_args_parser(f"pipen-mcp argument schema for {ns}/{proc}") as parser:
        pipeline = _build_pipeline(proc, cls)
        parser.init(pipeline)

        proc_names = [p.name for p in pipeline.procs]
        declared = _declaration_index(pipeline, cls)

        arguments: list[ProcessArgument] = []
        for action in parser._actions:
            if not action.option_strings or action.dest in ("help",):
                # positional arguments are not part of the tool contract and
                # the help action is not an argument of the process
                continue
            long_flags = [opt for opt in action.option_strings if opt.startswith("--")]
            if not long_flags:
                continue

            flag = long_flags[0]
            group, owner = _classify_argument(action.dest, proc_names)
            default = _jsonable(action.default)
            has_default = default is not None

            type_label, type_source = declared.get(action.dest, (None, None))
            if not type_label and owner:
                # Flattened pipelines drop the process prefix from the dest.
                type_label, type_source = declared.get(f"{owner}.{action.dest}", (None, None))
            if not type_label:
                type_label, type_source = _cli_type_label(action), "cli"

            choices = _jsonable(action.choices)

            arguments.append(
                ProcessArgument(
                    flag=flag,
                    aliases=[opt for opt in action.option_strings if opt != flag],
                    dest=action.dest,
                    type=type_label,
                    type_source=type_source,
                    cli_type=_cli_type_label(action),
                    required=bool(action.required)
                    or (group == "in" and not has_default),
                    has_default=has_default,
                    default=default,
                    description=action.help or "",
                    group=group,
                    proc=owner,
                    action=type(action).__name__,
                    nargs=getattr(action, "nargs", None),
                    choices=choices if isinstance(choices, list) else None,
                )
            )

        return ProcessArgumentSchema(
            ns=ns,
            proc=proc,
            kind=kind,
            description=description,
            source="pipen-args",
            flatten_proc_args=bool(parser.flatten_proc_args),
            processes=proc_names,
            arguments=arguments,
        )


def _fallback_argument_schema(
    ns: str,
    proc: str,
    cls: type,
    error: Exception,
) -> ProcessArgumentSchema:
    """Degraded schema built from pipen-annotate only (no CLI parser)."""
    from pipen_cli_run.entry import get_short_summary

    from pipen import Proc

    fields = get_proc_schema(cls) if issubclass(cls, Proc) else get_group_schema(cls)
    arguments = []
    for field in fields:
        dest = field.cli_arg.lstrip("-")
        parts = [part for part in dest.split(".") if part]
        if parts and parts[0] in _CHANNEL_GROUPS:
            group = parts[0]
        else:
            group = "pipeline"
        default = _jsonable(field.default)
        arguments.append(
            ProcessArgument(
                flag=field.cli_arg,
                aliases=[],
                dest=dest,
                type=_scalar_type_label(field.type_),
                type_source="declaration",
                cli_type=_scalar_type_label(field.type_),
                required=field.default is inspect.Parameter.empty
                or (group == "in" and default is None),
                has_default=default is not None,
                default=default,
                description=field.description,
                group=group,
                proc="",
                action="unknown",
                nargs=None,
                choices=None,
            )
        )

    return ProcessArgumentSchema(
        ns=ns,
        proc=proc,
        kind="group" if _is_group(cls) else "proc",
        description=get_short_summary(cls.__doc__) or "No description",
        source="annotations",
        notes=(
            "The pipen-args CLI parser could not be built, so this schema is "
            f"derived from pipen-annotate only and may not match the CLI: {error}"
        ),
        flatten_proc_args=True,
        processes=[],
        arguments=arguments,
    )


def get_process_detail(ns: str, proc: str, cls: type) -> ProcessDetail:
    """Return the legacy text plus the machine-usable schema for *cls*."""
    text = format_process_detail(ns, proc, cls)
    try:
        schema = get_argument_schema(ns, proc, cls)
    except Exception as error:  # pragma: no cover - defensive
        schema = _fallback_argument_schema(ns, proc, cls, error)
    return ProcessDetail(text=text, argument_schema=schema)

