"""Tests for the machine-usable argument schema returned by ``get_process``.

The schema is derived from the argx actions pipen-args builds for
``pipen run <ns> <proc>`` (the same objects that render the CLI help), so these
tests pin down both the payload shape a client validates against and the
agreement between that payload and the process declarations.
"""
import asyncio
import inspect
import json

import pytest

from . import example_pipeline, example_procs
from .example_pipeline import ExampleProcGroup
from .example_procs import P1
from pipen_mcp.introspect import (
    _parse_input_channels,
    _parse_output_channels,
    get_argument_schema,
    get_process_detail,
)
from pipen_mcp.server import build_server


def _arg(schema, flag):
    return next(arg for arg in schema.arguments if arg.flag == flag)


# ---------------------------------------------------------------------------
# Schema derivation (process with a single, flattened process)
# ---------------------------------------------------------------------------

@pytest.mark.forked
def test_argument_schema_proc_is_derived_from_declarations():
    schema = get_argument_schema("exm_procs", "P1", P1)

    assert schema.source == "pipen-args"
    assert schema.kind == "proc"
    assert schema.processes == ["P1"]
    # single-process pipeline: flags are not prefixed with the process name
    assert schema.flatten_proc_args is True
    assert schema.description == "The first process"

    # -- P1.input = "infile:file" -------------------------------------------
    infile = _arg(schema, "--in.infile")
    assert infile.group == "in"
    assert infile.proc == "P1"
    assert infile.required is True
    assert infile.has_default is False
    assert infile.default is None
    assert infile.type == "file"  # the declared channel type, not "str"
    assert infile.type_source == "declaration"
    assert infile.description == "The input file"
    assert infile.dest == "in.infile"

    # -- P1.envs = {"a": 1}, documented in the Envs section ------------------
    env_a = _arg(schema, "--envs.a")
    assert env_a.group == "envs"
    assert env_a.proc == "P1"
    assert env_a.required is False
    assert env_a.has_default is True
    assert env_a.default == 1
    assert env_a.type == "int"
    assert env_a.type_source == "declaration"
    assert env_a.description == "Environment variable A"

    # -- P1.output = "outfile:file:out.txt" ---------------------------------
    outfile = _arg(schema, "--out.outfile")
    assert outfile.group == "out"
    assert outfile.type == "file"
    assert outfile.default == "out.txt"

    # -- pipeline-level arguments -------------------------------------------
    outdir = _arg(schema, "--outdir")
    assert outdir.group == "pipeline"
    assert outdir.proc == ""
    assert outdir.default == "P1-output"
    assert outdir.type == "anypath"


@pytest.mark.forked
def test_argument_schema_covers_every_declared_channel_and_env():
    """No declared argument may be missing from the schema (and vice versa)."""
    schema = get_argument_schema("exm_procs", "P1", P1)
    flags = {arg.flag for arg in schema.arguments}

    expected = set()
    for name, _type in _parse_input_channels(P1.input):
        expected.add(f"--in.{name}")
    for name, _type in _parse_output_channels(P1.output):
        expected.add(f"--out.{name}")
    for key in P1.envs:
        expected.add(f"--envs.{key}")

    assert expected, "fixture declares arguments"
    assert expected <= flags
    # nothing hardcoded sneaks in: every in/envs/out flag belongs to a declared
    # argument (the `--envs` namespace carrier is pipen-args' own, not the
    # process's declaration)
    for arg in schema.arguments:
        if arg.group in ("in", "envs", "out") and arg.action != "NamespaceAction":
            assert arg.flag in expected, arg.flag


@pytest.mark.forked
def test_argument_schema_group_keeps_process_prefixes():
    schema = get_argument_schema("exm_pipes", "ExampleProcGroup", ExampleProcGroup)

    assert schema.kind == "group"
    assert schema.flatten_proc_args is False
    assert schema.processes == ["P1", "P2"]

    # the pipeline's own Args (declared on the ProcGroup) are pipeline-level
    group_input = _arg(schema, "--ExampleProcGroup.input")
    assert group_input.group == "pipeline"
    assert group_input.proc == ""
    assert group_input.has_default is True
    assert group_input.default == ["100"]  # DEFAULTS
    assert group_input.description == "The input"

    # process arguments carry the process name in this (multi-process) pipeline
    p2_out = _arg(schema, "--P2.out.outfile")
    assert p2_out.group == "out"
    assert p2_out.proc == "P2"
    assert p2_out.type == "file"


@pytest.mark.forked
def test_every_argument_carries_the_contract_fields():
    schema = get_argument_schema("exm_procs", "P1", P1)
    assert schema.arguments, "schema must not be empty"

    for arg in schema.arguments:
        assert arg.flag.startswith("--")
        assert arg.group in ("in", "envs", "out", "pipeline")
        assert isinstance(arg.required, bool)
        assert isinstance(arg.has_default, bool)
        assert isinstance(arg.description, str)
        assert arg.type and isinstance(arg.type, str)
        assert arg.type_source in ("declaration", "cli")
        assert arg.cli_type
        if not arg.has_default:
            assert arg.default is None
    # group 'in' arguments are both required (no default) and flagged as such
    for arg in schema.arguments:
        if arg.group == "in" and not arg.has_default:
            assert arg.required is True


# ---------------------------------------------------------------------------
# The get_process tool result: legacy text plus structured schema
# ---------------------------------------------------------------------------

@pytest.mark.forked
def test_get_process_returns_legacy_text_and_structured_schema():
    server = build_server({"exm_procs": example_procs})
    tool = next(
        t for t in server._tool_manager.list_tools() if t.name == "get_process"
    )
    result = asyncio.run(tool.fn(ns="exm_procs", proc="P1"))

    # the legacy human-readable rendering is unchanged
    text = result.content[0].text
    assert text.startswith("Process: P1  (namespace: exm_procs)")
    assert "--in.infile" in text
    assert "run_process" in text  # example in output

    # ... and the same information is available in structured form
    schema = result.structured_content["argument_schema"]
    assert schema["source"] == "pipen-args"
    flags = {arg["flag"] for arg in schema["arguments"]}
    assert {"--in.infile", "--envs.a", "--out.outfile", "--outdir"} <= flags

    infile = next(a for a in schema["arguments"] if a["flag"] == "--in.infile")
    assert infile["required"] is True
    assert infile["has_default"] is False
    assert infile["type"] == "file"
    assert infile["group"] == "in"
    assert infile["description"] == "The input file"

    assert result.structured_content["error"] is None
    assert result.is_error is False
    json.dumps(result.structured_content)  # must be JSON-serializable

    # clients can see the response contract up front
    assert tool.output_schema is not None
    assert "argument_schema" in tool.output_schema["properties"]


@pytest.mark.forked
def test_get_process_unknown_namespace_and_process_report_errors():
    server = build_server({"exm_procs": example_procs})
    tool = next(
        t for t in server._tool_manager.list_tools() if t.name == "get_process"
    )

    unknown_ns = asyncio.run(tool.fn(ns="nonexistent", proc="P1"))
    assert unknown_ns.is_error is True
    assert "Unknown namespace" in unknown_ns.content[0].text
    assert unknown_ns.structured_content["argument_schema"] is None

    unknown_proc = asyncio.run(tool.fn(ns="exm_procs", proc="Nonexistent"))
    assert unknown_proc.is_error is True
    assert "Unknown process" in unknown_proc.content[0].text
    assert unknown_proc.structured_content["argument_schema"] is None
    assert "Unknown process" in unknown_proc.structured_content["error"]


@pytest.mark.forked
def test_process_detail_keeps_text_identical_to_legacy_renderer():
    from pipen_mcp.introspect import format_process_detail

    detail = get_process_detail("exm_procs", "P1", P1)
    assert detail.text == format_process_detail("exm_procs", "P1", P1)
    assert detail.argument_schema is not None


@pytest.mark.forked
def test_process_detail_falls_back_without_cli_parser(monkeypatch):
    """If the CLI parser cannot be built, the schema is labelled as a fallback."""
    import pipen_mcp.introspect as introspect

    def boom(*args, **kwargs):
        raise RuntimeError("no parser for you")

    monkeypatch.setattr(introspect, "get_argument_schema", boom)
    detail = introspect.get_process_detail("exm_procs", "P1", P1)

    assert "--in.infile" in detail.text
    schema = detail.argument_schema
    assert schema is not None
    assert schema.source == "annotations"
    assert "may not match the CLI" in (schema.notes or "")
    assert "--in.infile" in {arg.flag for arg in schema.arguments}
    # inputs without a default stay required in the fallback too
    infile = next(arg for arg in schema.arguments if arg.flag == "--in.infile")
    assert infile.required is True
    assert infile.group == "in"


@pytest.mark.forked
def test_schema_build_leaves_the_pipen_args_singleton_untouched():
    """Building a schema must not pollute pipen-args' process-wide parser."""
    from pipen_args.parser_ import Parser

    before = vars(Parser).get("_INST")
    first = get_argument_schema("exm_procs", "P1", P1)
    after = vars(Parser).get("_INST")
    assert after is before

    # ... and repeated inspections (one MCP session can call get_process many
    # times) must keep working and keep agreeing
    second = get_argument_schema("exm_procs", "P1", P1)
    third = get_argument_schema("exm_pipes", "ExampleProcGroup", ExampleProcGroup)
    assert [a.flag for a in second.arguments] == [a.flag for a in first.arguments]
    assert third.kind == "group"
    assert vars(Parser).get("_INST") is before


@pytest.mark.forked
def test_example_pipeline_module_is_introspectable():
    """The group in the repo's own fixtures works through the public API."""
    detail = get_process_detail("exm_pipes", "ExampleProcGroup", ExampleProcGroup)
    assert "ExampleProcGroup" in detail.text
    assert detail.argument_schema is not None
    assert detail.argument_schema.kind == "group"
    assert inspect.isclass(example_pipeline.ExampleProcGroup)
