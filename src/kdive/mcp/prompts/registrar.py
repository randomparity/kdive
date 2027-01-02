"""Register canonical lifecycle workflows as MCP prompts (ADR-0202).

`build_app()` registers tools and doc resources but no MCP prompts, so the only
server-authored guidance is the reactive `suggested_next_actions` envelope field
(ADR-0019). This module registers a fixed, code-defined set of three canonical
lifecycle prompts (`start_investigation`, `build_boot_debug`, `triage_panic`) as *thin
pointers* into the real tools: each is an ordered list of registered tool names with a
one-line purpose per step.

Maturity (ADR-0175) is respected by *disclosure*, not omission: rather than dropping a
`partial` step (which could empty a journey), each `partial` step is tagged with its
maturity `reason` so an agent is never silently steered into a not-yet-proven tool. Every
lifecycle step is `implemented` today, but the disclosure survives for any future `partial`
step. A referenced tool that is unknown to
the live registry or marked `planned` (advertised but unavailable) raises at registration
— a fail-fast that also catches an accidental registrar reordering. `register` takes the
maturity map explicitly, so it is pure with respect to FastMCP internals and unit-testable
with a fabricated map; the live map is assembled in `mcp/assembly/app.py` from the registered tool
metas.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from fastmcp import FastMCP
from fastmcp.prompts import Prompt

from kdive.mcp.tools._docmeta import ToolMaturityValue


@dataclass(frozen=True, slots=True)
class ToolMaturity:
    """The live maturity of one referenced tool.

    Attributes:
        maturity: The maturity marker (``implemented`` / ``partial`` / ``planned``).
        reason: The ``maturity_detail.reason`` for a ``partial`` tool, else ``None``.
    """

    maturity: ToolMaturityValue
    reason: str | None


@dataclass(frozen=True, slots=True)
class Step:
    """One step of a journey: a real registered tool and its one-line purpose.

    Preconditions are machine-checkable capability tags, not prose (#1369). A step
    ``requires`` zero or more capabilities that an earlier step in the same journey must
    ``provides``; ``_validate_preconditions`` walks each journey and fails fast if a
    ``requires`` tag is never provided upstream. This catches the ``build_boot_debug``
    stall structurally — ``debug.interrupt`` requires ``gdb-session``, which only
    ``debug.start_session`` provides — instead of relying on a prose note that an agent
    can skip. Capabilities are journey-local: a step's *cross-journey* prerequisite (an
    open investigation, a booted system from an earlier prompt) stays in ``summary`` prose
    and is intentionally not modelled here, so a journey's first step carries no
    ``requires``.

    Attributes:
        tool: The registered tool name this step invokes.
        purpose: The one-line purpose shown in the rendered body.
        requires: Capability tags an earlier step in the same journey must provide.
        provides: Capability tags this step makes available to later steps.
    """

    tool: str
    purpose: str
    requires: tuple[str, ...] = ()
    provides: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PromptSpec:
    """One canonical journey rendered as an MCP prompt.

    Attributes:
        name: The prompt name advertised in ``ListMcpPrompts``.
        title: Human title.
        description: One-line description shown in the listing.
        summary: Orientation rendered at the top of the body (includes any precondition).
        steps: The ordered tool sequence.
    """

    name: str
    title: str
    description: str
    summary: str
    steps: tuple[Step, ...]


_NOTES = (
    "Notes:\n"
    "- Poll long-running steps with jobs.wait; advance after success, and inspect failures.\n"
    "- Read any tool's full contract before calling it; see "
    "resource://kdive/docs/guide/response-envelope.md for how to read results.\n"
    "- [partial] steps are not yet proven end-to-end; check the tool's maturity_detail."
)


CANONICAL_PROMPTS: tuple[PromptSpec, ...] = (
    PromptSpec(
        name="start_investigation",
        title="Start a kdive investigation",
        description="Orient and acquire capacity for a new kernel investigation.",
        summary="Open an investigation and acquire a target system to work on.",
        steps=(
            Step(
                "investigations.open",
                "open an investigation to group related runs",
                provides=("investigation",),
            ),
            Step("resources.list", "see which resources you can allocate", provides=("resource",)),
            Step(
                "allocations.request",
                "request capacity on a resource",
                requires=("resource",),
                provides=("allocation",),
            ),
            Step(
                "allocations.wait",
                "wait until the allocation is granted",
                requires=("allocation",),
                provides=("granted-allocation",),
            ),
            Step(
                "systems.provision",
                "provision the target system to boot/debug on; wait for job success and "
                "read systems.get",
                requires=("granted-allocation",),
                provides=("system",),
            ),
        ),
    ),
    PromptSpec(
        name="build_boot_debug",
        title="Build, boot, and debug a kernel",
        description="Build a kernel, boot it on a system, and inspect it live with GDB.",
        summary=(
            "Build a kernel, boot it, and inspect the live kernel with GDB. Build the kernel "
            "yourself and upload it (ADR-0234): upload a prebuilt artifact via "
            "resource://kdive/contracts/external-build -> artifacts.create_run_upload -> "
            "runs.complete_build. "
            "drgn is for offline analysis of a captured core (introspect.from_vmcore; see "
            "triage_panic). "
            "Prerequisite: an open investigation and a ready System on usable allocated capacity "
            "(see start_investigation), provisioned with gdbstub: true in the profile's debug "
            "mapping."
        ),
        steps=(
            Step(
                "runs.create",
                "create a bound run with its investigation_id, system_id and build_profile; "
                "omit build_ref",
                provides=("run",),
            ),
            Step(
                "artifacts.create_run_upload",
                "declare the complete build manifest, then PUT each file to its upload_url "
                "with required_headers",
                requires=("run",),
            ),
            Step(
                "runs.complete_build",
                "finalize the externally built run",
                requires=("run",),
                provides=("built-run",),
            ),
            Step(
                "runs.install",
                "install the built kernel onto the system",
                requires=("built-run",),
                provides=("installed-kernel",),
            ),
            Step(
                "runs.boot",
                "boot the system into the built kernel",
                requires=("installed-kernel",),
                provides=("booted-system",),
            ),
            Step(
                "debug.start_session",
                'attach GDB to the booted kernel with transport="gdbstub"',
                requires=("booted-system",),
                provides=("gdb-session",),
            ),
            Step(
                "debug.interrupt",
                "halt the running kernel to inspect it",
                requires=("gdb-session",),
                provides=("halted-kernel",),
            ),
            Step(
                "debug.backtrace",
                "read the stack; debug.read_registers and debug.read_memory read more",
                requires=("gdb-session", "halted-kernel"),
            ),
            Step(
                "debug.end_session",
                "detach when done; the guest runs on",
                requires=("gdb-session",),
            ),
        ),
    ),
    PromptSpec(
        name="triage_panic",
        title="Triage a kernel panic",
        description="Turn a crash into a captured vmcore and a postmortem.",
        summary=(
            "Capture and analyze a crash. "
            "Prerequisite: a Run bound to a System with a supported capture method and "
            "required guest/kernel assets. For an observed panic, confirm systems.get "
            "reports crashed before capture; a watch verdict alone does not change that "
            "state. Preserve evidence and ask an operator if it is not crashed."
        ),
        steps=(
            Step(
                "control.force_crash",
                "optional deliberate capture check on a ready System (admin plus profile "
                "opt-in); skip for an already crashed System, never use it to repair state "
                "after an observed panic",
                provides=("crash",),
            ),
            Step(
                "vmcore.fetch",
                "enqueue capture for the Run whose bound System is crashed",
                requires=("crash",),
                provides=("vmcore",),
            ),
            Step(
                "jobs.wait",
                "wait for capture success; refs.result is the captured vmcore artifact id",
                requires=("vmcore",),
            ),
            Step(
                "postmortem.crash",
                "run first-pass triage with the Run ID; omit commands",
                requires=("vmcore",),
            ),
            Step(
                "introspect.from_vmcore",
                "inspect kernel state from the captured vmcore",
                requires=("vmcore",),
            ),
        ),
    ),
)


def _step_line(index: int, step: Step, maturity: Mapping[str, ToolMaturity]) -> str:
    """Render one numbered step line, tagging a partial step with its reason.

    Raises:
        RuntimeError: If the step's tool is unknown to ``maturity`` or marked ``planned``
            — both mean the prompt would steer an agent into a tool it cannot use.
    """
    record = maturity.get(step.tool)
    if record is None:
        raise RuntimeError(
            f"prompt step references unknown tool {step.tool!r}; it is not a registered "
            "tool (ADR-0202)"
        )
    if record.maturity == "planned":
        raise RuntimeError(
            f"prompt step references planned (unavailable) tool {step.tool!r}; prompts "
            "must not steer into planned tools (ADR-0202)"
        )
    line = f"{index}. {step.tool} — {step.purpose}"
    if record.maturity == "partial":
        tag = f"[partial: {record.reason}]" if record.reason else "[partial]"
        line = f"{line}  {tag}"
    return line


def _validate_preconditions(spec: PromptSpec) -> None:
    """Assert every step's precondition is provided by an earlier step in the journey.

    Walks ``spec.steps`` in order, accumulating the capabilities each step ``provides``,
    and fails fast the first time a step ``requires`` a capability no earlier step has
    provided. This is the structural guard for the ``build_boot_debug`` stall (#1369):
    ``debug.interrupt`` requires ``gdb-session``, so reordering it before
    ``debug.start_session`` — or dropping that step — raises here instead of silently
    shipping a journey that stalls an agent.

    Raises:
        RuntimeError: If any step requires a capability that no earlier step provides.
    """
    provided: set[str] = set()
    for step in spec.steps:
        missing = tuple(cap for cap in step.requires if cap not in provided)
        if missing:
            raise RuntimeError(
                f"prompt {spec.name!r} step {step.tool!r} requires {missing!r}, "
                "but no earlier step in the journey provides it (ADR-0409)"
            )
        provided.update(step.provides)


def _render_body(spec: PromptSpec, tool_maturity: Mapping[str, ToolMaturity]) -> str:
    """Render a prompt's markdown body from its spec and the live tool maturity."""
    lines = [_step_line(i, step, tool_maturity) for i, step in enumerate(spec.steps, start=1)]
    sequence = "\n".join(lines)
    return f"{spec.summary}\n\nCanonical tool sequence:\n{sequence}\n\n{_NOTES}"


def _body_prompt(spec: PromptSpec, body: str) -> Prompt:
    """Build a no-argument `FunctionPrompt` whose render returns the pre-rendered body.

    The body is bound as a default argument so the three prompts do not share a
    late-bound closure variable.
    """

    def _render(_body: str = body) -> str:
        return _body

    return Prompt.from_function(
        _render, name=spec.name, title=spec.title, description=spec.description
    )


def register(app: FastMCP, *, tool_maturity: Mapping[str, ToolMaturity]) -> int:
    """Register every canonical lifecycle prompt on ``app``.

    Validates each journey's step preconditions (#1369), then renders its body against
    ``tool_maturity`` (failing fast on an unknown or ``planned`` referenced tool) and
    registers it as a `FunctionPrompt`.

    Args:
        app: The FastMCP app to register prompts on.
        tool_maturity: Live maturity per referenced tool name, assembled from the
            registered tool metas.

    Returns:
        The number of prompts registered.

    Raises:
        RuntimeError: If any step's precondition is unmet, or any referenced tool is
            unknown or ``planned``.
    """
    for spec in CANONICAL_PROMPTS:
        _validate_preconditions(spec)
        body = _render_body(spec, tool_maturity)
        app.add_prompt(_body_prompt(spec, body))
    return len(CANONICAL_PROMPTS)
