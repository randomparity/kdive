"""gdb-MI engine tests — every op driven against a scripted fake `MiController` (no gdb).

The engine surface ported for issue #21 (breakpoints, read_registers, read_memory cap +
bytes-verbatim, continue/interrupt) is exercised directly; the real `PygdbmiController` and
the real `attach()` subprocess remains live-only; its orchestration uses a fake controller.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, cast

import pytest

from kdive.artifacts.catalog.read_model import ArtifactReadRef
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.tools.debug.sessions.registry import GdbMiSessionRegistry
from kdive.providers.ports.debug import (
    GdbFrame,
    GdbMiAttachFailure,
    GdbMiAttachment,
    GdbModule,
    GdbStopRecord,
    GdbVariable,
)
from kdive.providers.shared.debug_common.gdbmi.commands.disassembly import (
    MAX_DISASSEMBLE_INSTRUCTIONS,
)
from kdive.providers.shared.debug_common.gdbmi.commands.modules import (
    _module_build_id,
    _module_eval_optional,
)
from kdive.providers.shared.debug_common.gdbmi.commands.stack import MAX_BACKTRACE_FRAMES
from kdive.providers.shared.debug_common.gdbmi.commands.threads import MAX_THREADS
from kdive.providers.shared.debug_common.gdbmi.core import engine as gdbmi
from kdive.providers.shared.debug_common.gdbmi.core.engine import (
    MAX_MEMORY_READ_BYTES,
    GdbMiEngine,
    MiRecord,
    PygdbmiController,
    parse_mi_records,
)
from kdive.providers.shared.debug_common.gdbmi.core.execution import ExecutionControl
from kdive.providers.shared.debug_common.gdbmi.core.mi_controller import timeout_error
from kdive.providers.shared.debug_common.gdbmi.core.mi_protocol import (
    disassembly_rows,
    evaluate_value,
    stack_frames,
)
from kdive.providers.shared.debug_common.gdbmi.core.transcript import append_transcript
from kdive.providers.shared.debug_common.gdbmi.policy.debuginfo import DebuginfoResolver
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry


class _FakeMiController:
    """Maps each MI command to a canned list of pygdbmi record dicts; scripts async reads."""

    def __init__(
        self,
        *,
        responses: dict[str, list[dict[str, object]]] | None = None,
        reads: list[list[dict[str, object]]] | None = None,
        response_timeout: bool = False,
    ) -> None:
        self._responses = responses or {}
        self._reads = list(reads or [])
        self._response_timeout = response_timeout
        self.written: list[str] = []
        self.write_timeouts: list[float] = []
        self.read_timeouts: list[float] = []
        self.exited = False

    def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
        self.write_timeouts.append(timeout_sec)
        self.written.append(command)
        return self._responses.get(
            command, [{"type": "result", "message": "done", "payload": None}]
        )

    def read(self, *, timeout_sec: float) -> list[dict[str, object]]:
        self.read_timeouts.append(timeout_sec)
        return self._reads.pop(0) if self._reads else []

    def get_gdb_response(
        self, *, timeout_sec: float, raise_error_on_timeout: bool = True
    ) -> list[dict[str, object]]:
        if self._response_timeout and raise_error_on_timeout:
            raise gdbmi._timeout_error("get_gdb_response", timeout_sec)
        return []

    def exit(self) -> None:
        self.exited = True

    def kill(self) -> None:
        self.exit()


class _TimeoutGdbController:
    def get_gdb_response(
        self, *, timeout_sec: float, raise_error_on_timeout: bool = True
    ) -> list[dict[str, object]]:
        from pygdbmi.constants import GdbTimeoutError

        del timeout_sec, raise_error_on_timeout
        raise GdbTimeoutError("timed out")

    def exit(self) -> None:
        pass


def _pygdbmi_controller(controller: object) -> PygdbmiController:
    wrapped = object.__new__(PygdbmiController)
    wrapped._controller = controller  # ty: ignore[invalid-assignment]
    return wrapped


def _attachment(controller: _FakeMiController, tmp_path: Path) -> GdbMiAttachment:
    return GdbMiAttachment(
        controller=controller,
        rsp_host="127.0.0.1",
        rsp_port=1234,
        transcript_path=tmp_path / "transcript.jsonl",
    )


def _engine(redactor: Redactor | None = None) -> GdbMiEngine:
    return GdbMiEngine(redactor=redactor or Redactor(registry=SecretRegistry()))


class _ExecutionEngine:
    """Minimal engine fake for ExecutionControl's direct helper behavior."""

    def __init__(self) -> None:
        self.executed: list[str] = []
        self.transcript_commands: list[str] = []

    def records_from(self, raw: list[dict[str, object]]) -> list[MiRecord]:
        return [MiRecord.from_raw(record) for record in raw]

    def append_transcript(
        self, transcript_path: Path, command: str, records: list[MiRecord]
    ) -> None:
        del transcript_path, records
        self.transcript_commands.append(command)

    def execute_mi_command(self, attachment: GdbMiAttachment, command: str) -> list[MiRecord]:
        del attachment
        self.executed.append(command)
        return [MiRecord(type="result", message="running")]

    def stop_record_from(self, record: MiRecord) -> GdbStopRecord:
        payload = record.payload if isinstance(record.payload, dict) else {}
        reason = payload.get("reason")
        bkptno = payload.get("bkptno")
        return GdbStopRecord(
            reason=reason if isinstance(reason, str) else None,
            bkptno=bkptno if isinstance(bkptno, str) else None,
        )

    def redact_stop(self, stop: GdbStopRecord) -> GdbStopRecord:
        return stop


# --- parsing -------------------------------------------------------------------------------


def test_parse_mi_records_skips_blank_and_prompt() -> None:
    records = parse_mi_records("\n(gdb)\n^done\n")
    assert [r.type for r in records] == ["result"]


def test_mi_record_from_raw_whitelists_keys() -> None:
    record = MiRecord.from_raw({"type": "result", "message": "done", "extra": "dropped"})
    assert record.type == "result"
    assert record.message == "done"


def test_pygdbmi_response_timeout_raises_by_default() -> None:
    controller = _pygdbmi_controller(_TimeoutGdbController())

    with pytest.raises(CategorizedError) as exc:
        controller.get_gdb_response(timeout_sec=0.25)

    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert exc.value.details["code"] == "transport_stall"


def test_pygdbmi_response_timeout_can_return_empty_when_requested() -> None:
    controller = _pygdbmi_controller(_TimeoutGdbController())

    assert controller.get_gdb_response(timeout_sec=0.25, raise_error_on_timeout=False) == []


# --- breakpoints ---------------------------------------------------------------------------


def test_set_breakpoint_uses_software_insert_and_parses_ref(tmp_path: Path) -> None:
    # Software breakpoint (no -h): QEMU's gdbstub honors software breakpoints reliably, whereas
    # hardware breakpoints over the stub can silently never fire (#711).
    controller = _FakeMiController(
        responses={
            "-break-insert panic": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"bkpt": {"number": "1", "func": "panic"}},
                }
            ]
        }
    )
    ref = _engine().set_breakpoint(_attachment(controller, tmp_path), "panic")
    assert ref.number == "1"
    assert ref.func == "panic"
    assert "-break-insert panic" in controller.written
    assert "-break-insert -h panic" not in controller.written


def test_set_breakpoint_rejects_non_identifier(tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().set_breakpoint(_attachment(controller, tmp_path), "panic; rm -rf /")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details == {"code": "bad_location", "location": "panic; rm -rf /"}
    assert (
        str(exc.value) == "breakpoint location must be a bare C identifier, got 'panic; rm -rf /'"
    )
    assert controller.written == []


def test_clear_breakpoint_requires_numeric_id(tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().clear_breakpoint(_attachment(controller, tmp_path), "abc")
    assert exc.value.details == {"code": "bad_breakpoint_id", "number": "abc"}
    assert str(exc.value) == "breakpoint id must be numeric, got 'abc'"
    assert controller.written == []


def test_clear_breakpoint_deletes(tmp_path: Path) -> None:
    controller = _FakeMiController()
    _engine().clear_breakpoint(_attachment(controller, tmp_path), "3")
    assert "-break-delete 3" in controller.written


def test_list_breakpoints_parses_table_body(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-break-list": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {
                        "BreakpointTable": {
                            "body": [
                                {
                                    "bkpt": {
                                        "number": "1",
                                        "type": "hw breakpoint",
                                        "addr": "0xffffffff81000000",
                                        "func": "panic",
                                        "what": "in panic",
                                    }
                                },
                                {"bkpt": {"number": "2", "func": "oops"}},
                            ]
                        }
                    },
                }
            ]
        }
    )
    refs = _engine().list_breakpoints(_attachment(controller, tmp_path))
    assert [r.number for r in refs] == ["1", "2"]
    first = refs[0]
    assert first.type == "hw breakpoint"
    assert first.addr == "0xffffffff81000000"
    assert first.func == "panic"
    assert first.what == "in panic"


# --- registers -----------------------------------------------------------------------------


def _register_controller() -> _FakeMiController:
    return _FakeMiController(
        responses={
            "-data-list-register-names": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"register-names": ["rax", "rbx", "rcx"]},
                }
            ],
            "-data-list-register-values x": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {
                        "register-values": [
                            {"number": "0", "value": "0xdead"},
                            {"number": "1", "value": "0xbeef"},
                            {"number": "2", "value": "0xcafe"},
                        ]
                    },
                }
            ],
        }
    )


def test_read_registers_maps_names_to_values(tmp_path: Path) -> None:
    result = _engine().read_registers(_attachment(_register_controller(), tmp_path), ["rax", "rcx"])
    assert result == {"rax": "0xdead", "rcx": "0xcafe"}


def test_read_registers_rejects_empty_list(tmp_path: Path) -> None:
    with pytest.raises(CategorizedError) as exc:
        _engine().read_registers(_attachment(_FakeMiController(), tmp_path), [])
    assert exc.value.details["code"] == "bad_register"
    assert str(exc.value) == "registers must be a non-empty list"


def test_read_registers_rejects_bad_name(tmp_path: Path) -> None:
    with pytest.raises(CategorizedError) as exc:
        _engine().read_registers(_attachment(_FakeMiController(), tmp_path), ["rax; drop"])
    assert exc.value.details["code"] == "bad_register"
    assert str(exc.value) == "invalid register name 'rax; drop'"


def test_read_registers_rejects_empty_gdb_payload(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-list-register-names": [
                {"type": "result", "message": "done", "payload": {"register-names": ["rax"]}}
            ],
            "-data-list-register-values x": [
                {"type": "result", "message": "done", "payload": {"register-values": []}}
            ],
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().read_registers(_attachment(controller, tmp_path), ["rax"])
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details == {
        "code": "missing_registers",
        "requested": ["rax"],
        "missing": ["rax"],
    }
    assert str(exc.value) == "gdb/MI omitted requested register data"


def test_read_registers_rejects_partial_gdb_payload(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-list-register-names": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"register-names": ["rax", "rbx", "rcx"]},
                }
            ],
            "-data-list-register-values x": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {
                        "register-values": [
                            {"number": "0", "value": "0xdead"},
                            {"number": "2", "value": "0xcafe"},
                        ]
                    },
                }
            ],
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().read_registers(_attachment(controller, tmp_path), ["rax", "rbx", "rcx"])
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "missing_registers"
    assert exc.value.details["requested"] == ["rax", "rbx", "rcx"]
    assert exc.value.details["missing"] == ["rbx"]


# --- read_memory: cap + bytes verbatim -----------------------------------------------------


def _memory_controller(address: int, byte_count: int, hex_contents: str) -> _FakeMiController:
    return _FakeMiController(
        responses={
            f"-data-read-memory-bytes 0x{address:x} {byte_count}": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"memory": [{"contents": hex_contents}]},
                }
            ]
        }
    )


def test_read_memory_returns_concatenated_bytes(tmp_path: Path) -> None:
    controller = _memory_controller(0x1000, 4, "deadbeef")
    blob = _engine().read_memory(_attachment(controller, tmp_path), address=0x1000, byte_count=4)
    assert blob == bytes.fromhex("deadbeef")


def test_read_memory_accepts_exactly_4096(tmp_path: Path) -> None:
    payload = "ab" * MAX_MEMORY_READ_BYTES
    controller = _memory_controller(0x2000, MAX_MEMORY_READ_BYTES, payload)
    blob = _engine().read_memory(
        _attachment(controller, tmp_path), address=0x2000, byte_count=MAX_MEMORY_READ_BYTES
    )
    assert len(blob) == MAX_MEMORY_READ_BYTES


def test_read_memory_rejects_over_4096_without_command(tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().read_memory(
            _attachment(controller, tmp_path), address=0x3000, byte_count=MAX_MEMORY_READ_BYTES + 1
        )
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details == {
        "code": "bad_read_range",
        "byte_count": MAX_MEMORY_READ_BYTES + 1,
    }
    assert str(exc.value) == f"byte_count must be between 1 and {MAX_MEMORY_READ_BYTES}"
    assert controller.written == []  # no MI command was issued


def test_read_memory_rejects_non_int_address(tmp_path: Path) -> None:
    with pytest.raises(CategorizedError) as exc:
        _engine().read_memory(
            _attachment(_FakeMiController(), tmp_path),
            address="0x10",  # ty: ignore[invalid-argument-type]
            byte_count=4,
        )
    assert exc.value.details["code"] == "bad_read_range"
    assert str(exc.value) == "address and byte_count must be integers"


def test_read_memory_rejects_non_int_byte_count(tmp_path: Path) -> None:
    with pytest.raises(CategorizedError) as exc:
        _engine().read_memory(
            _attachment(_FakeMiController(), tmp_path),
            address=0x10,
            byte_count="4",  # ty: ignore[invalid-argument-type]
        )
    assert exc.value.details["code"] == "bad_read_range"
    assert str(exc.value) == "address and byte_count must be integers"


def test_read_memory_concatenates_multiple_segments_without_separator(
    tmp_path: Path,
) -> None:
    controller = _FakeMiController(
        responses={
            "-data-read-memory-bytes 0x4000 4": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"memory": [{"contents": "dead"}, {"contents": "beef"}]},
                }
            ]
        }
    )
    blob = _engine().read_memory(_attachment(controller, tmp_path), address=0x4000, byte_count=4)
    assert blob == bytes.fromhex("deadbeef")


def test_read_memory_treats_segment_without_contents_as_empty(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-read-memory-bytes 0x4100 2": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"memory": [{"contents": "abcd"}, {"addr": "0x4102"}]},
                }
            ]
        }
    )
    blob = _engine().read_memory(_attachment(controller, tmp_path), address=0x4100, byte_count=2)
    assert blob == bytes.fromhex("abcd")


def test_read_memory_accepts_address_zero(tmp_path: Path) -> None:
    controller = _memory_controller(0x0, 1, "ff")
    blob = _engine().read_memory(_attachment(controller, tmp_path), address=0x0, byte_count=1)
    assert blob == b"\xff"


def test_read_memory_accepts_single_byte(tmp_path: Path) -> None:
    controller = _memory_controller(0x10, 1, "aa")
    blob = _engine().read_memory(_attachment(controller, tmp_path), address=0x10, byte_count=1)
    assert blob == b"\xaa"


def test_read_memory_rejects_zero_byte_count(tmp_path: Path) -> None:
    with pytest.raises(CategorizedError) as exc:
        _engine().read_memory(
            _attachment(_FakeMiController(), tmp_path), address=0x10, byte_count=0
        )
    assert exc.value.details == {"code": "bad_read_range", "byte_count": 0}
    assert str(exc.value) == f"byte_count must be between 1 and {MAX_MEMORY_READ_BYTES}"


def test_read_memory_rejects_non_hex_contents(tmp_path: Path) -> None:
    controller = _memory_controller(0x6000, 4, "nothex!!")
    with pytest.raises(CategorizedError) as exc:
        _engine().read_memory(_attachment(controller, tmp_path), address=0x6000, byte_count=4)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "bad_memory_contents"
    assert str(exc.value) == "gdb/MI returned non-hex memory contents"


def test_read_memory_rejects_short_contents(tmp_path: Path) -> None:
    controller = _memory_controller(0x6000, 4, "dead")
    with pytest.raises(CategorizedError) as exc:
        _engine().read_memory(_attachment(controller, tmp_path), address=0x6000, byte_count=4)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details == {
        "code": "short_memory_read",
        "address": 0x6000,
        "requested": 4,
        "actual": 2,
    }
    assert str(exc.value) == "gdb/MI returned fewer memory bytes than requested"


def test_read_memory_rejects_missing_memory_payload(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-read-memory-bytes 0x6000 4": [
                {"type": "result", "message": "done", "payload": {}}
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().read_memory(_attachment(controller, tmp_path), address=0x6000, byte_count=4)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "short_memory_read"
    assert exc.value.details["requested"] == 4
    assert exc.value.details["actual"] == 0


def test_read_memory_rejects_out_of_range_address(tmp_path: Path) -> None:
    with pytest.raises(CategorizedError) as exc:
        _engine().read_memory(
            _attachment(_FakeMiController(), tmp_path),
            address=0x1_0000_0000_0000_0000,
            byte_count=4,
        )
    assert exc.value.details == {
        "code": "bad_read_range",
        "address": 0x1_0000_0000_0000_0000,
    }
    assert str(exc.value) == "address out of range"


def test_read_memory_accepts_max_address(tmp_path: Path) -> None:
    controller = _memory_controller(0xFFFFFFFFFFFFFFFF, 1, "5a")
    blob = _engine().read_memory(
        _attachment(controller, tmp_path), address=0xFFFFFFFFFFFFFFFF, byte_count=1
    )
    assert blob == b"\x5a"


def test_read_memory_bytes_are_verbatim_not_redacted(tmp_path: Path) -> None:
    secret = "supersecrettoken"  # pragma: allowlist secret - fake test value
    secret_hex = secret.encode().hex()
    byte_count = len(secret)
    controller = _memory_controller(0x4000, byte_count, secret_hex)
    engine = _engine(Redactor(secret_values=[secret], registry=SecretRegistry()))
    blob = engine.read_memory(
        _attachment(controller, tmp_path), address=0x4000, byte_count=byte_count
    )
    assert blob == secret.encode()  # bytes returned verbatim, NOT masked


def test_read_memory_transcript_line_is_redacted(tmp_path: Path) -> None:
    secret = "transcriptsecret"  # pragma: allowlist secret - fake test value
    attachment = _attachment(_memory_controller(0x5000, 4, "00112233"), tmp_path)
    engine = _engine(Redactor(secret_values=[secret], registry=SecretRegistry()))
    engine.append_transcript(
        attachment.transcript_path,
        "-break-insert panic",
        [MiRecord(type="console", payload=f"loaded {secret}")],
    )
    transcript = attachment.transcript_path.read_text(encoding="utf-8")
    assert secret not in transcript
    assert "[REDACTED]" in transcript


def test_transcript_redactor_sees_secrets_registered_after_engine_creation(
    tmp_path: Path,
) -> None:
    secret = "lateprocesssecret"  # pragma: allowlist secret - fake test value
    scope = object()
    registry = SecretRegistry()
    engine = GdbMiEngine(redactor_factory=lambda: Redactor(registry=registry))
    attachment = _attachment(_memory_controller(0x5000, 4, "00112233"), tmp_path)
    registry.register(secret, scope=scope)
    try:
        engine.append_transcript(
            attachment.transcript_path,
            "-break-insert panic",
            [MiRecord(type="console", payload=f"loaded {secret}")],
        )
    finally:
        registry.release(scope)

    transcript = attachment.transcript_path.read_text(encoding="utf-8")
    assert secret not in transcript
    assert "[REDACTED]" in transcript


def test_append_transcript_creates_parent_and_redacts_jsonl(tmp_path: Path) -> None:
    secret = "helpertranscriptsecret"  # pragma: allowlist secret - fake test value
    transcript_path = tmp_path / "nested" / "debug" / "transcript.jsonl"

    append_transcript(
        transcript_path=transcript_path,
        command="<read>",
        records=[MiRecord(type="console", payload=f"loaded {secret}")],
        redactor=Redactor(secret_values=[secret], registry=SecretRegistry()),
    )

    line = transcript_path.read_text(encoding="utf-8").strip()
    entry = json.loads(line)
    assert entry["command"] == "<read>"
    assert secret not in line
    assert "[REDACTED]" in line
    # The entry carries the canonical keys, and the timestamp is UTC-aware (offset present).
    assert set(entry) == {"observed_at", "command", "records"}
    assert isinstance(entry["records"], list)
    assert entry["records"][0]["type"] == "console"
    observed = datetime.fromisoformat(entry["observed_at"])
    assert observed.tzinfo is not None
    assert observed.utcoffset() == timedelta(0)


# --- continue / interrupt ------------------------------------------------------------------


@pytest.mark.parametrize("timeout_sec", [-1.0, math.inf, math.nan])
def test_execution_control_rejects_bad_timeout_before_resume(
    timeout_sec: float, tmp_path: Path
) -> None:
    engine = _ExecutionEngine()
    control = ExecutionControl(engine, command_timeout_sec=1.0)

    with pytest.raises(CategorizedError) as exc:
        control.resume(
            _attachment(_FakeMiController(), tmp_path),
            "-exec-continue",
            timeout_sec=timeout_sec,
        )

    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_resume_timeout"
    reported = exc.value.details["timeout_sec"]
    assert isinstance(reported, float)
    assert reported == timeout_sec or (math.isnan(reported) and math.isnan(timeout_sec))
    assert str(exc.value) == "gdb/MI resume timeout must be a finite non-negative number"
    assert engine.executed == []


def test_execution_control_wait_for_stop_floor_is_one_slice(
    tmp_path: Path,
) -> None:
    engine = _ExecutionEngine()
    control = ExecutionControl(engine, command_timeout_sec=1.0)
    controller = _FakeMiController(reads=[])
    attachment = _attachment(controller, tmp_path)

    stop = control.wait_for_stop(attachment, timeout_sec=0.0)

    assert stop is None
    # max(1, int(0.0 / 0.5) + 1) == max(1, 1) == 1 -> exactly one poll slice at the slice timeout.
    # This case pins the max() floor: a floor-of-2 mutant (max(2, ...)) would poll twice here.
    assert controller.read_timeouts == [0.5]


def test_execution_control_wait_for_stop_counts_slices_for_positive_timeout(
    tmp_path: Path,
) -> None:
    engine = _ExecutionEngine()
    control = ExecutionControl(engine, command_timeout_sec=1.0)
    controller = _FakeMiController(reads=[])
    attachment = _attachment(controller, tmp_path)

    stop = control.wait_for_stop(attachment, timeout_sec=1.0)

    assert stop is None
    # max(1, int(1.0 / 0.5) + 1) == max(1, 3) == 3 poll slices. A positive timeout is required to
    # pin the +1 term: at timeout=0.0 both the real arithmetic and the +1-dropped mutant collapse to
    # max(1, 0(+1)) == 1. At 1.0 the dropped-+1 mutant yields 2 slices and the +2 mutant 4, so the
    # exact 3-slice count distinguishes the off-by-one slice arithmetic in either direction.
    assert controller.read_timeouts == [0.5, 0.5, 0.5]


def test_execution_control_wait_for_stop_records_reads_and_transcript(
    tmp_path: Path,
) -> None:
    engine = _ExecutionEngine()
    control = ExecutionControl(engine, command_timeout_sec=1.0)
    attachment = _attachment(
        _FakeMiController(
            reads=[
                [{"type": "notify", "message": "running", "payload": None}],
                [
                    {
                        "type": "notify",
                        "message": "stopped",
                        "payload": {"reason": "breakpoint-hit", "bkptno": "1"},
                    }
                ],
            ]
        ),
        tmp_path,
    )

    stop = control.wait_for_stop(attachment, timeout_sec=1.0)

    assert stop is not None
    assert stop.reason == "breakpoint-hit"
    assert stop.bkptno == "1"
    messages = [record.message for record in attachment.records if isinstance(record, MiRecord)]
    assert messages == ["running", "stopped"]
    assert engine.transcript_commands == ["<read>", "<read>"]


def test_execution_control_resume_raises_transport_stall_after_interrupt_timeout(
    tmp_path: Path,
) -> None:
    engine = _ExecutionEngine()
    control = ExecutionControl(engine, command_timeout_sec=1.0)
    controller = _FakeMiController(
        responses={"-exec-interrupt": [{"type": "result", "message": "done"}]},
    )
    attachment = _attachment(
        controller,
        tmp_path,
    )

    with pytest.raises(CategorizedError) as exc:
        control.resume(attachment, "-exec-continue", timeout_sec=1.0)

    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert exc.value.details["code"] == "transport_stall"
    assert exc.value.details["verb"] == "-exec-continue"
    assert (
        str(exc.value)
        == "gdb/MI RSP went silent: interrupt issued but no *stopped arrived; link stalled"
    )
    assert engine.executed == ["-exec-continue"]
    assert controller.written == ["-exec-interrupt"]
    # interrupt issues its write at the configured command timeout and transcribes the verb.
    assert controller.write_timeouts == [1.0]
    assert "-exec-interrupt" in engine.transcript_commands


class _CaptureStopEngine(_ExecutionEngine):
    """An engine whose continue command itself returns an early ``*stopped`` (#711)."""

    def execute_mi_command(self, attachment: GdbMiAttachment, command: str) -> list[MiRecord]:
        del attachment
        self.executed.append(command)
        return [
            MiRecord(type="result", message="running"),
            MiRecord(
                type="notify",
                message="stopped",
                payload={"reason": "breakpoint-hit", "bkptno": "1"},
            ),
        ]


def test_resume_returns_stop_captured_by_continue_command(tmp_path: Path) -> None:
    # Test A (#711): the breakpoint fires within milliseconds, so the continue command's own
    # reader captures ^running AND the *stopped. resume() must surface that stop without polling
    # the stream afresh (where the already-consumed *stopped would be gone -> false stall).
    engine = _CaptureStopEngine()
    control = ExecutionControl(engine, command_timeout_sec=1.0)
    controller = _FakeMiController(reads=[])
    attachment = _attachment(controller, tmp_path)

    stop = control.resume(attachment, "-exec-continue", timeout_sec=1.0)

    assert stop.reason == "breakpoint-hit"
    assert stop.bkptno == "1"
    assert engine.executed == ["-exec-continue"]
    # No fresh stream poll and no interrupt: the stop came from the continue records.
    assert controller.read_timeouts == []
    assert controller.written == []


def test_resume_falls_through_to_wait_when_continue_has_no_stop(tmp_path: Path) -> None:
    # Test B (#711 regression guard): a slow breakpoint leaves the continue command with only
    # ^running, so resume() must still poll wait_for_stop for the later *stopped.
    engine = _ExecutionEngine()
    control = ExecutionControl(engine, command_timeout_sec=1.0)
    controller = _FakeMiController(
        reads=[
            [{"type": "notify", "message": "stopped", "payload": {"reason": "breakpoint-hit"}}],
        ],
    )
    attachment = _attachment(controller, tmp_path)

    stop = control.resume(attachment, "-exec-continue", timeout_sec=1.0)

    assert stop.reason == "breakpoint-hit"
    assert engine.executed == ["-exec-continue"]
    # The fall-through poll ran (at least one read slice) and no interrupt was needed.
    assert controller.read_timeouts == [0.5]
    assert controller.written == []


def test_continue_returns_stop_on_breakpoint_hit(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={"-exec-continue": [{"type": "result", "message": "running", "payload": None}]},
        reads=[
            [
                {
                    "type": "notify",
                    "message": "stopped",
                    "payload": {"reason": "breakpoint-hit", "bkptno": "1"},
                }
            ]
        ],
    )
    stop = _engine().continue_(_attachment(controller, tmp_path), timeout_sec=1)
    assert stop.reason == "breakpoint-hit"
    assert stop.bkptno == "1"
    assert stop.timed_out is False


def test_continue_interrupts_on_timeout(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-exec-continue": [{"type": "result", "message": "running", "payload": None}],
            "-exec-interrupt": [{"type": "result", "message": "done", "payload": None}],
        },
        # The resume wait (3 slices for timeout_sec=1) yields nothing; the post-interrupt wait
        # then yields the SIGINT stop.
        reads=[
            [],
            [],
            [],
            [{"type": "notify", "message": "stopped", "payload": {"reason": "signal-received"}}],
        ],
    )
    stop = _engine().continue_(_attachment(controller, tmp_path), timeout_sec=1)
    assert stop.timed_out is True
    assert "-exec-interrupt" in controller.written


def test_continue_zero_timeout_uses_interactive_wait_cap(tmp_path: Path) -> None:
    resume_reads = int(gdbmi.MAX_INTERACTIVE_WAIT_SEC / gdbmi._STOP_POLL_SLICE_SEC) + 1
    controller = _FakeMiController(
        responses={
            "-exec-continue": [{"type": "result", "message": "running", "payload": None}],
            "-exec-interrupt": [{"type": "result", "message": "done", "payload": None}],
        },
        reads=[
            *([] for _ in range(resume_reads)),
            [{"type": "notify", "message": "stopped", "payload": {"reason": "signal-received"}}],
        ],
    )

    stop = _engine().continue_(_attachment(controller, tmp_path), timeout_sec=0.0)

    assert stop.timed_out is True
    assert controller.written == ["-exec-continue", "-exec-interrupt"]
    assert len(controller.read_timeouts) == resume_reads + 1


@pytest.mark.parametrize("timeout_sec", [-1.0, math.inf, math.nan])
def test_continue_rejects_invalid_timeout(timeout_sec: float, tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={"-exec-continue": [{"type": "result", "message": "running", "payload": None}]},
    )

    with pytest.raises(CategorizedError) as exc:
        _engine().continue_(_attachment(controller, tmp_path), timeout_sec=timeout_sec)

    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_resume_timeout"
    assert controller.written == []


def test_continue_raises_transport_stall_on_silent_link(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-exec-continue": [{"type": "result", "message": "running", "payload": None}],
            "-exec-interrupt": [{"type": "result", "message": "done", "payload": None}],
        },
        reads=[],  # never any stop, even after interrupt -> silent link
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().continue_(_attachment(controller, tmp_path), timeout_sec=1)
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert exc.value.details["code"] == "transport_stall"


@pytest.mark.parametrize("operation", ["interrupt", "continue", "step"])
def test_interrupt_consumes_stop_from_own_reply(operation: str, tmp_path: Path) -> None:
    secret = "synthetic-secret-function"  # pragma: allowlist secret — redaction test value
    controller = _FakeMiController(
        responses={
            "-exec-continue": [{"type": "result", "message": "running"}],
            "-exec-step": [{"type": "result", "message": "running"}],
            "-exec-interrupt": [
                {"type": "result", "message": "done"},
                {
                    "type": "notify",
                    "message": "stopped",
                    "payload": {
                        "reason": "signal-received",
                        "signal-name": "SIGINT",
                        "frame": {"func": secret, "addr": "0x1000"},
                    },
                },
            ],
        },
        reads=[[], [], []],
    )
    attachment = _attachment(controller, tmp_path)
    engine = _engine(Redactor(secret_values=[secret], registry=SecretRegistry()))

    if operation == "interrupt":
        attachment.execution = "running"
        halt = engine.interrupt(attachment)
        assert halt.halted_by == "interrupt"
        stop = halt.stop
    elif operation == "continue":
        stop = engine.continue_(attachment, timeout_sec=1)
    else:
        stop = engine.step(attachment, timeout_sec=1)

    assert stop is not None
    assert stop.reason == "signal-received"
    assert stop.timed_out is (operation != "interrupt")
    assert stop.frame is not None and stop.frame.addr == "0x1000"
    assert stop.frame.func is not None and secret not in stop.frame.func
    assert len(controller.read_timeouts) == (0 if operation == "interrupt" else 3)
    assert controller.written[-1] == "-exec-interrupt"
    assert any(
        isinstance(record, MiRecord) and record.message == "stopped"
        for record in attachment.records
    )
    transcript = attachment.transcript_path.read_text()
    assert "-exec-interrupt" in transcript and "stopped" in transcript
    assert secret not in transcript


def _stopped(reason: str, **extra: object) -> dict[str, object]:
    return {"type": "notify", "message": "stopped", "payload": {"reason": reason, **extra}}


def _running_attachment(controller: _FakeMiController, tmp_path: Path) -> GdbMiAttachment:
    attachment = _attachment(controller, tmp_path)
    attachment.execution = "running"
    return attachment


_INTERRUPT_DONE: dict[str, list[dict[str, object]]] = {
    "-exec-interrupt": [{"type": "result", "message": "done", "payload": None}]
}
_CONTINUE_RUNNING: dict[str, list[dict[str, object]]] = {
    "-exec-continue": [{"type": "result", "message": "running"}]
}


def test_interrupt_returns_stop(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses=_INTERRUPT_DONE,
        reads=[[_stopped("signal-received", **{"signal-name": "SIGINT"})]],
    )
    attachment = _running_attachment(controller, tmp_path)
    halt = _engine().interrupt(attachment)
    assert halt.halted_by == "interrupt"
    assert halt.stop is not None and halt.stop.reason == "signal-received"
    assert halt.stop.signal_name == "SIGINT"
    assert attachment.execution == "halted"
    # interrupt drives its write through ExecutionControl at the engine's command timeout.
    assert controller.write_timeouts == [10.0]


@pytest.mark.parametrize(
    "stop",
    [
        _stopped("breakpoint-hit", bkptno="1"),
        _stopped("signal-received", **{"signal-name": "SIGTRAP"}),
        _stopped("signal-received"),
    ],
)
def test_interrupt_attributes_any_other_stop_to_a_stop_event(
    stop: dict[str, object], tmp_path: Path
) -> None:
    # A stop that races the interrupt is not the interrupt's own halt (#3244).
    controller = _FakeMiController(
        responses={"-exec-interrupt": [{"type": "result", "message": "done"}, stop]}
    )
    halt = _engine().interrupt(_running_attachment(controller, tmp_path))
    assert halt.halted_by == "stop_event"
    assert halt.stop is not None and halt.stop.reason == cast(dict, stop["payload"])["reason"]


def test_interrupt_without_a_stop_is_a_transport_stall_and_stays_running(tmp_path: Path) -> None:
    controller = _FakeMiController(responses=_INTERRUPT_DONE, reads=[])
    attachment = _running_attachment(controller, tmp_path)
    with pytest.raises(CategorizedError) as exc:
        _engine().interrupt(attachment)
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert exc.value.details == {"code": "transport_stall", "verb": "-exec-interrupt"}
    assert attachment.execution == "running"


def test_a_refused_interrupt_fails_at_once_and_stays_running(tmp_path: Path) -> None:
    error: dict[str, object] = {
        "type": "result",
        "message": "error",
        "payload": {"msg": "Remote connection closed"},
    }
    controller = _FakeMiController(responses={"-exec-interrupt": [error]})
    attachment = _running_attachment(controller, tmp_path)
    with pytest.raises(CategorizedError) as exc:
        _engine().interrupt(attachment)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "interrupt_refused"
    assert controller.read_timeouts == []  # no stop wait after a refusal
    assert attachment.execution == "running"


@pytest.mark.parametrize(
    ("execution", "halted_by"), [("attach_halted", "attach"), ("halted", "already_halted")]
)
def test_interrupt_on_a_halted_guest_sends_nothing(
    execution: Literal["attach_halted", "halted"], halted_by: str, tmp_path: Path
) -> None:
    controller = _FakeMiController()
    attachment = _attachment(controller, tmp_path)
    attachment.execution = execution
    halt = _engine().interrupt(attachment)
    assert (halt.halted_by, halt.stop) == (halted_by, None)
    assert attachment.execution == "halted"
    assert controller.written == [] and controller.read_timeouts == []


def test_a_command_ends_the_attach_halt(tmp_path: Path) -> None:
    controller = _FakeMiController()
    attachment = _attachment(controller, tmp_path)
    attachment.execution = "attach_halted"
    _engine().execute_mi_command(attachment, "-break-list")
    assert attachment.execution == "halted"


def test_continue_background_leaves_the_guest_running(tmp_path: Path) -> None:
    controller = _FakeMiController(responses=_CONTINUE_RUNNING)
    attachment = _attachment(controller, tmp_path)
    assert _engine().continue_background(attachment) is None
    assert attachment.execution == "running"
    assert controller.written == ["-exec-continue"] and controller.read_timeouts == []


def test_continue_background_reports_a_stop_its_reply_carried(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-exec-continue": [
                {"type": "result", "message": "running"},
                _stopped("breakpoint-hit", bkptno="1"),
            ]
        }
    )
    attachment = _attachment(controller, tmp_path)
    stop = _engine().continue_background(attachment)
    assert stop is not None and stop.reason == "breakpoint-hit"
    assert attachment.execution == "halted"


def test_continue_background_on_a_running_guest_sends_nothing(tmp_path: Path) -> None:
    controller = _FakeMiController()
    attachment = _running_attachment(controller, tmp_path)
    assert _engine().continue_background(attachment) is None
    assert controller.written == [] and controller.read_timeouts == []
    assert attachment.execution == "running"


def test_continue_on_a_running_guest_waits_without_resuming_again(tmp_path: Path) -> None:
    controller = _FakeMiController(reads=[[], [_stopped("breakpoint-hit", bkptno="1")]])
    attachment = _running_attachment(controller, tmp_path)
    stop = _engine().continue_(attachment, timeout_sec=1)
    assert stop.reason == "breakpoint-hit" and not stop.timed_out
    assert controller.written == []
    assert attachment.execution == "halted"


def test_continue_on_a_running_guest_interrupts_back_on_timeout(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses=_INTERRUPT_DONE,
        reads=[[], [], [], [_stopped("signal-received", **{"signal-name": "SIGINT"})]],
    )
    attachment = _running_attachment(controller, tmp_path)
    stop = _engine().continue_(attachment, timeout_sec=1)
    assert stop.timed_out
    assert controller.written == ["-exec-interrupt"]
    assert attachment.execution == "halted"


@pytest.mark.parametrize("method", ["step", "next", "step_instruction", "finish"])
def test_a_step_on_a_running_guest_is_refused_before_any_write(method: str, tmp_path: Path) -> None:
    controller = _FakeMiController()
    attachment = _running_attachment(controller, tmp_path)
    with pytest.raises(CategorizedError) as exc:
        getattr(_engine(), method)(attachment, timeout_sec=1)
    assert exc.value.details["code"] == "inferior_running"
    assert controller.written == []
    assert attachment.execution == "running"


_RESUME_VERBS = [
    ("continue_", "-exec-continue"),
    ("step", "-exec-step"),
    ("next", "-exec-next"),
    ("step_instruction", "-exec-step-instruction"),
    ("finish", "-exec-finish"),
]


@pytest.mark.parametrize(("method", "verb"), _RESUME_VERBS)
def test_a_stalled_resume_leaves_the_guest_running(method: str, verb: str, tmp_path: Path) -> None:
    # The resume ran, its wait and the interrupt-back saw no stop: the guest may still run, so
    # the next interrupt must write -exec-interrupt rather than report a halt (#3244).
    controller = _FakeMiController(
        responses={verb: [{"type": "result", "message": "running"}], **_INTERRUPT_DONE}
    )
    attachment = _attachment(controller, tmp_path)
    engine = _engine()
    with pytest.raises(CategorizedError) as exc:
        getattr(engine, method)(attachment, timeout_sec=1)
    assert exc.value.details["code"] == "transport_stall"
    assert attachment.execution == "running"
    with pytest.raises(CategorizedError):
        engine.interrupt(attachment)
    assert controller.written == [verb, "-exec-interrupt", "-exec-interrupt"]


class _WriteTimeoutController(_FakeMiController):
    def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
        super().write(command, timeout_sec=timeout_sec)
        raise gdbmi._timeout_error(command, timeout_sec)


@pytest.mark.parametrize(("method", "verb"), _RESUME_VERBS)
def test_a_resume_write_timeout_leaves_the_guest_running(
    method: str, verb: str, tmp_path: Path
) -> None:
    attachment = _attachment(_WriteTimeoutController(), tmp_path)
    with pytest.raises(CategorizedError) as exc:
        getattr(_engine(), method)(attachment, timeout_sec=1)
    assert exc.value.details["code"] == "transport_stall"
    assert attachment.execution == "running"


@pytest.mark.parametrize(("method", "verb"), _RESUME_VERBS)
def test_a_refused_resume_keeps_the_guest_halted(method: str, verb: str, tmp_path: Path) -> None:
    error: dict[str, object] = {
        "type": "result",
        "message": "error",
        "payload": {"msg": "Cannot find bounds"},
    }
    attachment = _attachment(_FakeMiController(responses={verb: [error]}), tmp_path)
    with pytest.raises(CategorizedError) as exc:
        getattr(_engine(), method)(attachment, timeout_sec=1)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert attachment.execution == "halted"


# --- stepping (#1255): step / next / step_instruction / finish over the resume family --------


@pytest.mark.parametrize(
    ("method", "verb", "reason"),
    [
        ("step", "-exec-step", "end-stepping-range"),
        ("next", "-exec-next", "end-stepping-range"),
        ("step_instruction", "-exec-step-instruction", "end-stepping-range"),
        ("finish", "-exec-finish", "function-finished"),
    ],
)
def test_stepping_verb_returns_stop(method: str, verb: str, reason: str, tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={verb: [{"type": "result", "message": "running", "payload": None}]},
        reads=[[{"type": "notify", "message": "stopped", "payload": {"reason": reason}}]],
    )
    stop = getattr(_engine(), method)(_attachment(controller, tmp_path), timeout_sec=1)
    assert stop.reason == reason
    assert stop.timed_out is False
    assert controller.written == [verb]


def test_finish_raises_on_outermost_frame(tmp_path: Path) -> None:
    # gdb refuses -exec-finish in the outermost frame with a synchronous ^error; the resume path
    # must surface it as DEBUG_ATTACH_FAILURE *before* waiting (no 60s hang), so no read poll runs.
    controller = _FakeMiController(
        responses={
            "-exec-finish": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": '"finish" not meaningful in the outermost frame.'},
                }
            ]
        },
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().finish(_attachment(controller, tmp_path), timeout_sec=1)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert controller.read_timeouts == []


def test_step_raises_on_missing_function_bounds(tmp_path: Path) -> None:
    # Symbol-poor sub-case (b): a PC with no function-bounds symbol makes -exec-step return a
    # synchronous ^error -> DEBUG_ATTACH_FAILURE (not timed_out=True), before any wait poll.
    controller = _FakeMiController(
        responses={
            "-exec-step": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Cannot find bounds of current function"},
                }
            ]
        },
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().step(_attachment(controller, tmp_path), timeout_sec=1)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert controller.read_timeouts == []
    # Only a watchpoint insert failure is coded on resume; any other ^error passes through.
    assert str(exc.value) == "gdb/MI command failed: -exec-step"
    assert "code" not in exc.value.details


# gdb's resume-time insert failure text (#2739 proof record section 3; gdb breakpoint.c). The
# same text comes from a stub that cannot insert one and from exhausted x86 debug registers.
_WATCH_INSERT_FAILED_MSG = (
    "Warning:\nCould not insert hardware watchpoint 2.\n"
    "Could not insert hardware breakpoints:\n"
    "You may have requested too many hardware breakpoints/watchpoints.\n"
)


@pytest.mark.parametrize(
    ("method", "verb"),
    [("continue_", "-exec-continue"), ("step_instruction", "-exec-step-instruction")],
)
def test_resume_classifies_watchpoint_insert_failure(
    method: str, verb: str, tmp_path: Path
) -> None:
    controller = _FakeMiController(
        responses={
            verb: [
                {"type": "result", "message": "error", "payload": {"msg": _WATCH_INSERT_FAILED_MSG}}
            ]
        },
    )
    with pytest.raises(CategorizedError) as exc:
        getattr(_engine(), method)(_attachment(controller, tmp_path), timeout_sec=1)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "watchpoint_insert_failed"
    assert exc.value.details["verb"] == verb
    assert exc.value.details["watchpoint"] == "2"
    assert exc.value.details["command"] == verb
    assert "debug.clear_watchpoint" in str(exc.value)
    assert "too many are armed" in str(exc.value)
    # The failed resume never ran the target, so there is nothing to wait for or interrupt.
    assert controller.written == [verb]
    assert controller.read_timeouts == []


def test_finish_interrupts_on_timeout(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-exec-finish": [{"type": "result", "message": "running", "payload": None}],
            "-exec-interrupt": [{"type": "result", "message": "done", "payload": None}],
        },
        reads=[
            [],
            [],
            [],
            [{"type": "notify", "message": "stopped", "payload": {"reason": "signal-received"}}],
        ],
    )
    stop = _engine().finish(_attachment(controller, tmp_path), timeout_sec=1)
    assert stop.timed_out is True
    assert "-exec-interrupt" in controller.written


@pytest.mark.parametrize(
    ("method", "verb"),
    [
        ("step", "-exec-step"),
        ("next", "-exec-next"),
        ("step_instruction", "-exec-step-instruction"),
    ],
)
def test_step_interrupts_on_timeout(method: str, verb: str, tmp_path: Path) -> None:
    # Symbol-poor sub-case (a) (ADR-0379): with function bounds but no line table, gdb
    # single-steps until a line with info; over such code it can run past the bounded wait, so
    # the op interrupts back and returns timed_out=True (the documented step/next degradation).
    controller = _FakeMiController(
        responses={
            verb: [{"type": "result", "message": "running", "payload": None}],
            "-exec-interrupt": [{"type": "result", "message": "done", "payload": None}],
        },
        reads=[
            [],
            [],
            [],
            [{"type": "notify", "message": "stopped", "payload": {"reason": "signal-received"}}],
        ],
    )
    stop = getattr(_engine(), method)(_attachment(controller, tmp_path), timeout_sec=1)
    assert stop.timed_out is True
    assert stop.reason == "signal-received"
    assert "-exec-interrupt" in controller.written


@pytest.mark.parametrize(
    ("method", "verb"),
    [
        ("step", "-exec-step"),
        ("next", "-exec-next"),
        ("step_instruction", "-exec-step-instruction"),
    ],
)
def test_step_verb_without_interrupt_stop_keeps_transport_stall(
    method: str, verb: str, tmp_path: Path
) -> None:
    # #2739 proof record section 4: on ppc64le KVM-HV the step verb resumed and neither the step
    # nor the interrupt stopped the vCPU. That is the same on the wire as a real RSP stall, so it
    # keeps transport_stall (ADR 0712 amendment of 2026-09-30).
    controller = _FakeMiController(
        responses={
            verb: [{"type": "result", "message": "running", "payload": None}],
            "-exec-interrupt": [{"type": "result", "message": "done", "payload": None}],
        },
    )
    with pytest.raises(CategorizedError) as exc:
        getattr(_engine(), method)(_attachment(controller, tmp_path), timeout_sec=1)
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert exc.value.details == {"code": "transport_stall", "verb": verb}
    assert controller.written == [verb, "-exec-interrupt"]


@pytest.mark.parametrize("timeout_sec", [-1.0, math.inf, math.nan])
def test_step_rejects_invalid_timeout(timeout_sec: float, tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={"-exec-step": [{"type": "result", "message": "running", "payload": None}]},
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().step(_attachment(controller, tmp_path), timeout_sec=timeout_sec)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_resume_timeout"
    assert controller.written == []


# --- evaluate_value helper -----------------------------------------------------------------


def test_evaluate_value_returns_value_string() -> None:
    records = [MiRecord(type="result", message="done", payload={"value": "(int *) 0x10 <s>"})]
    assert evaluate_value(records) == "(int *) 0x10 <s>"


def test_evaluate_value_returns_none_without_value_key() -> None:
    assert evaluate_value([MiRecord(type="result", message="done", payload={})]) is None


def test_evaluate_value_returns_none_for_non_result_records() -> None:
    assert evaluate_value([MiRecord(type="notify", message="stopped")]) is None


def test_evaluate_value_returns_none_for_non_string_value() -> None:
    records = [MiRecord(type="result", message="done", payload={"value": 16})]
    assert evaluate_value(records) is None


# --- stack_frames helper -------------------------------------------------------------------


def test_stack_frames_extracts_frame_rows() -> None:
    records = [
        MiRecord(
            type="result",
            message="done",
            payload={
                "stack": [
                    {
                        "frame": {
                            "level": "0",
                            "func": "panic",
                            "addr": "0xffffffff81000000",
                            "file": "kernel/panic.c",
                            "line": "42",
                        }
                    },
                    {"frame": {"level": "1", "func": "do_exit"}},
                ]
            },
        )
    ]
    rows = stack_frames(records)
    assert [row.get("func") for row in rows] == ["panic", "do_exit"]


def test_stack_frames_extracts_bare_frame_rows() -> None:
    # Real gdb/pygdbmi emits ``stack=[frame={...},...]`` flattened to bare frame dicts
    # (no ``"frame"`` wrapper) — the shape observed in a live gdbstub transcript. The parser
    # must read these directly, not only the wrapped form.
    records = [
        MiRecord(
            type="result",
            message="done",
            payload={
                "stack": [
                    {
                        "level": "0",
                        "func": "schedule",
                        "addr": "0xffffffff82455b20",
                        "file": "kernel/sched/core.c",
                        "line": "6999",
                    },
                    {"level": "1", "func": "worker_thread", "addr": "0xffffffff81328350"},
                ]
            },
        )
    ]
    rows = stack_frames(records)
    assert [row.get("func") for row in rows] == ["schedule", "worker_thread"]


def test_stack_frames_empty_for_missing_or_non_list_stack() -> None:
    assert stack_frames([MiRecord(type="result", message="done", payload={})]) == []
    assert stack_frames([MiRecord(type="result", message="done", payload={"stack": "oops"})]) == []
    assert stack_frames([MiRecord(type="result", message="done", payload={"stack": []})]) == []


# --- disassembly_rows helper (ADR-0276) ----------------------------------------------------


def test_disassembly_rows_extracts_instruction_rows() -> None:
    records = [
        MiRecord(
            type="result",
            message="done",
            payload={
                "asm_insns": [
                    {
                        "address": "0xffffffff81000000",
                        "func-name": "panic",
                        "offset": "0",
                        "inst": "push %rbp",
                    },
                    {"address": "0xffffffff81000001", "inst": "mov %rsp,%rbp"},
                ]
            },
        )
    ]
    rows = disassembly_rows(records)
    assert [r.get("inst") for r in rows] == ["push %rbp", "mov %rsp,%rbp"]


def test_disassembly_rows_empty_for_missing_or_non_list_asm_insns() -> None:
    assert disassembly_rows([MiRecord(type="result", message="done", payload={})]) == []
    assert (
        disassembly_rows([MiRecord(type="result", message="done", payload={"asm_insns": "oops"})])
        == []
    )


# --- symbol resolution ---------------------------------------------------------------------


def test_resolve_symbol_returns_data_global_address(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &d_hash_shift": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"value": "(int *) 0xffffffff82a1b3c0 <d_hash_shift>"},
                }
            ]
        }
    )
    address = _engine().resolve_symbol(_attachment(controller, tmp_path), "d_hash_shift")
    assert address == 0xFFFFFFFF82A1B3C0
    # The only expression ever sent is &<identifier> (address-of-a-name); non-injectable.
    assert "-data-evaluate-expression &d_hash_shift" in controller.written


def test_resolve_symbol_returns_function_address(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &panic": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"value": "(void (*)(void)) 0xffffffff81000000 <panic>"},
                }
            ]
        }
    )
    # &name resolves a function too, unlike -break-insert (a code location only).
    address = _engine().resolve_symbol(_attachment(controller, tmp_path), "panic")
    assert address == 0xFFFFFFFF81000000


def test_resolve_symbol_accepts_zero_address(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &weak_sym": [
                {"type": "result", "message": "done", "payload": {"value": "0x0"}}
            ]
        }
    )
    # A weak/absent symbol resolving to 0x0 is a valid address, not an error.
    assert _engine().resolve_symbol(_attachment(controller, tmp_path), "weak_sym") == 0


def test_resolve_symbol_parses_plain_hex_without_cast(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &x": [
                {"type": "result", "message": "done", "payload": {"value": "0xdead"}}
            ]
        }
    )
    assert _engine().resolve_symbol(_attachment(controller, tmp_path), "x") == 0xDEAD


def test_resolve_symbol_rejects_non_identifier(tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().resolve_symbol(_attachment(controller, tmp_path), "d_hash_shift; rm -rf /")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details == {"code": "bad_symbol_name", "name": "d_hash_shift; rm -rf /"}
    assert str(exc.value) == "symbol name must be a bare C identifier, got 'd_hash_shift; rm -rf /'"
    assert controller.written == []  # no MI command issued for a bad name


def test_resolve_symbol_rejects_empty_name(tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().resolve_symbol(_attachment(controller, tmp_path), "")
    assert exc.value.details["code"] == "bad_symbol_name"
    assert controller.written == []


def test_resolve_symbol_unknown_symbol_is_symbol_not_found(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &nope": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": 'No symbol "nope" in current context.'},
                }
            ]
        }
    )
    # An inlined / optimized-away / unknown symbol is a clean not-found (ADR-0307), not an attach
    # failure: the session is fine, so it is non-retryable and carries the inline hint.
    with pytest.raises(CategorizedError) as exc:
        _engine().resolve_symbol(_attachment(controller, tmp_path), "nope")
    assert exc.value.category is ErrorCategory.SYMBOL_NOT_FOUND
    assert exc.value.details["code"] == "symbol_not_found"
    assert exc.value.details["name"] == "nope"
    assert "inlined or optimized away" in str(exc.value.details["hint"])


def test_resolve_symbol_addressless_enum_is_symbol_not_found(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &FOO": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Attempt to take address of value not located in memory."},
                }
            ]
        }
    )
    # An addressless enum/macro constant has no address either — same clean not-found (ADR-0307).
    with pytest.raises(CategorizedError) as exc:
        _engine().resolve_symbol(_attachment(controller, tmp_path), "FOO")
    assert exc.value.category is ErrorCategory.SYMBOL_NOT_FOUND
    assert exc.value.details["name"] == "FOO"


def test_resolve_symbol_other_gdb_error_stays_attach_failure(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &nope": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": 'No symbol table is loaded.  Use the "file" command.'},
                }
            ]
        }
    )
    # A genuine attach-level fault (debuginfo never loaded) is NOT a per-symbol miss — it stays
    # DEBUG_ATTACH_FAILURE (retryable), proving the reclassification is anchored, not a bare
    # "No symbol" substring match.
    with pytest.raises(CategorizedError) as exc:
        _engine().resolve_symbol(_attachment(controller, tmp_path), "nope")
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["command"] == "-data-evaluate-expression &nope"


def test_resolve_symbol_rejects_missing_value(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &s": [{"type": "result", "message": "done", "payload": {}}]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().resolve_symbol(_attachment(controller, tmp_path), "s")
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "bad_symbol_value"
    assert exc.value.details["name"] == "s"


def test_resolve_symbol_rejects_unparseable_value_and_redacts_it(tmp_path: Path) -> None:
    secret = "supersecretvalue"  # pragma: allowlist secret - fake test value
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &s": [
                {"type": "result", "message": "done", "payload": {"value": f"void {secret}"}}
            ]
        }
    )
    engine = _engine(Redactor(secret_values=[secret], registry=SecretRegistry()))
    with pytest.raises(CategorizedError) as exc:
        engine.resolve_symbol(_attachment(controller, tmp_path), "s")
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "bad_symbol_value"
    assert secret not in str(exc.value.details["value"])  # echoed value is redacted


# --- stack walking: backtrace / read_frame -------------------------------------------------


def _stack_controller(
    frames: list[dict[str, object]], command: str = "-stack-list-frames"
) -> _FakeMiController:
    # Bare frame dicts — the shape real gdb/pygdbmi emits (live-verified), not a ``{"frame": ...}``
    # wrapper. ``test_stack_frames_extracts_frame_rows`` covers the wrapped form separately.
    return _FakeMiController(
        responses={
            command: [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"stack": list(frames)},
                }
            ]
        }
    )


def test_backtrace_returns_structured_frames(tmp_path: Path) -> None:
    controller = _stack_controller(
        [
            {
                "level": "0",
                "func": "panic",
                "addr": "0xffffffff81000000",
                "file": "kernel/panic.c",
                "line": "42",
            },
            {"level": "1", "func": "do_exit", "addr": "0xffffffff81001000"},
        ]
    )
    bt = _engine().backtrace(_attachment(controller, tmp_path), max_frames=64)
    assert bt.truncated is False
    assert [frame.level for frame in bt.frames] == [0, 1]
    assert bt.frames[0].func == "panic"
    assert bt.frames[0].file == "kernel/panic.c"
    assert bt.frames[0].line == 42
    assert "-stack-list-frames" in controller.written


def test_backtrace_truncates_to_max_frames(tmp_path: Path) -> None:
    frames: list[dict[str, object]] = [{"level": str(i), "func": f"f{i}"} for i in range(5)]
    bt = _engine().backtrace(_attachment(_stack_controller(frames), tmp_path), max_frames=3)
    assert bt.truncated is True
    assert [frame.level for frame in bt.frames] == [0, 1, 2]


@pytest.mark.parametrize("bad", [0, MAX_BACKTRACE_FRAMES + 1])
def test_backtrace_rejects_bad_max_frames_before_command(bad: int, tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().backtrace(_attachment(controller, tmp_path), max_frames=bad)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_frame_count"
    assert controller.written == []


def test_backtrace_raises_no_frames_on_empty_stack(tmp_path: Path) -> None:
    with pytest.raises(CategorizedError) as exc:
        _engine().backtrace(_attachment(_stack_controller([]), tmp_path), max_frames=64)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_frames"


def test_backtrace_raises_no_frames_on_malformed_stack(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-stack-list-frames": [
                {"type": "result", "message": "done", "payload": {"stack": "garbage"}}
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().backtrace(_attachment(controller, tmp_path), max_frames=64)
    assert exc.value.details["code"] == "no_frames"


def test_backtrace_classifies_running_inferior(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-stack-list-frames": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Cannot execute this command while the target is running."},
                }
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().backtrace(_attachment(controller, tmp_path), max_frames=64)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "inferior_running"


def test_backtrace_classifies_no_stack_error(tmp_path: Path) -> None:
    # Real gdb answers an unwindable target with `^error,"No stack."`, not an empty `^done`.
    controller = _FakeMiController(
        responses={
            "-stack-list-frames": [
                {"type": "result", "message": "error", "payload": {"msg": "No stack."}}
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().backtrace(_attachment(controller, tmp_path), max_frames=64)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_frames"


def test_backtrace_passes_through_other_gdb_errors(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-stack-list-frames": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Cannot access memory at address 0x0"},
                }
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().backtrace(_attachment(controller, tmp_path), max_frames=64)
    # An unrelated gdb error keeps the generic command-failure shape, not a stack-walk code.
    assert exc.value.details["command"] == "-stack-list-frames"
    assert exc.value.details.get("code") not in {"inferior_running", "no_frames"}


def test_backtrace_redacts_registered_secret_in_func(tmp_path: Path) -> None:
    secret = "topsecretfunc"  # pragma: allowlist secret - fake test value
    controller = _stack_controller([{"level": "0", "func": secret}])
    engine = _engine(Redactor(secret_values=[secret], registry=SecretRegistry()))
    bt = engine.backtrace(_attachment(controller, tmp_path), max_frames=64)
    assert bt.frames[0].func is not None
    assert secret not in bt.frames[0].func


def _done(payload: dict[str, object] | None) -> list[dict[str, object]]:
    return [{"type": "result", "message": "done", "payload": payload}]


def _frame_controller(
    level: int,
    variables: list[dict[str, object]] | None,
    *,
    thread: str | None = "1",
    frame: dict[str, object] | None = None,
) -> _FakeMiController:
    """Script read_frame's three commands; ``None`` variables/thread omit gdb's payload key."""
    row = frame or {"level": str(level), "func": "schedule", "addr": "0xffffffff8100a000"}
    command = f"-stack-list-variables --thread {thread} --frame {level} --simple-values"
    return _FakeMiController(
        responses={
            f"-stack-list-frames {level} {level}": _done({"stack": [row]}),
            "-thread-list-ids": _done(None if thread is None else {"current-thread-id": thread}),
            command: _done(None if variables is None else {"variables": variables}),
        }
    )


def test_read_frame_returns_single_frame(tmp_path: Path) -> None:
    controller = _frame_controller(2, [])
    frame = _engine().read_frame(_attachment(controller, tmp_path), level=2)
    assert frame.level == 2
    assert frame.func == "schedule"
    assert "-stack-list-frames 2 2" in controller.written


def test_read_frame_returns_args_and_locals(tmp_path: Path) -> None:
    variables: list[dict[str, object]] = [
        {"name": "fd", "arg": "1", "type": "int", "value": "7"},
        {"name": "b", "type": "struct big"},
    ]
    controller = _frame_controller(2, variables, thread="3")
    frame = _engine().read_frame(_attachment(controller, tmp_path), level=2)
    assert frame.args == [GdbVariable(name="fd", type="int", value="7")]
    assert frame.locals == [GdbVariable(name="b", type="struct big")]
    assert frame.truncated is False
    assert "-stack-list-variables --thread 3 --frame 2 --simple-values" in controller.written


def test_read_frame_bounds_variables(tmp_path: Path) -> None:
    variables: list[dict[str, object]] = [
        {"name": "fmt", "arg": "1", "type": "char *", "value": "x" * 300}
    ] + [{"name": f"v{i}", "type": "int", "value": str(i)} for i in range(70)]
    frame = _engine().read_frame(_attachment(_frame_controller(0, variables), tmp_path), level=0)
    assert (len(frame.args), len(frame.locals)) == (1, 63)
    assert frame.args[0].value == "x" * 256
    assert frame.truncated is True


def test_read_frame_redacts_before_cut(tmp_path: Path) -> None:
    secret = "topsecretvalue"  # pragma: allowlist secret - fake test value
    variables: list[dict[str, object]] = [
        {"name": "buf", "arg": "1", "type": "char *", "value": "A" * 250 + secret}
    ]
    engine = _engine(Redactor(secret_values=[secret], registry=SecretRegistry()))
    frame = engine.read_frame(_attachment(_frame_controller(0, variables), tmp_path), level=0)
    assert frame.args[0].value is not None
    assert secret[:6] not in frame.args[0].value


def test_read_frame_raises_no_current_thread(tmp_path: Path) -> None:
    controller = _frame_controller(0, [], thread=None)
    with pytest.raises(CategorizedError) as exc:
        _engine().read_frame(_attachment(controller, tmp_path), level=0)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_current_thread"


def test_read_frame_raises_no_frame_variables(tmp_path: Path) -> None:
    controller = _frame_controller(0, None)
    with pytest.raises(CategorizedError) as exc:
        _engine().read_frame(_attachment(controller, tmp_path), level=0)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_frame_variables"


def test_read_frame_reaches_past_backtrace_cap(tmp_path: Path) -> None:
    controller = _frame_controller(70, [], frame={"level": "70", "func": "deep"})
    frame = _engine().read_frame(_attachment(controller, tmp_path), level=70)
    assert frame.level == 70
    assert "-stack-list-frames 70 70" in controller.written


def test_read_frame_rejects_negative_level_before_command(tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().read_frame(_attachment(controller, tmp_path), level=-1)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_frame_level"
    assert controller.written == []


def test_read_frame_raises_no_frame_at_level(tmp_path: Path) -> None:
    controller = _stack_controller([], command="-stack-list-frames 9 9")
    with pytest.raises(CategorizedError) as exc:
        _engine().read_frame(_attachment(controller, tmp_path), level=9)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_frame_at_level"
    assert exc.value.details["level"] == 9


def test_read_frame_classifies_out_of_range_not_enough_frames(tmp_path: Path) -> None:
    # Real gdb answers `-stack-list-frames N N` past stack depth with
    # `^error,"-stack-list-frames: Not enough frames in stack."` (live-verified over a gdbstub) —
    # not an empty `^done` and not "No frame at level N.". The out-of-range case must still map to
    # no_frame_at_level, so the classifier matches this phrasing too.
    controller = _FakeMiController(
        responses={
            "-stack-list-frames 999 999": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "-stack-list-frames: Not enough frames in stack."},
                }
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().read_frame(_attachment(controller, tmp_path), level=999)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_frame_at_level"
    assert exc.value.details["level"] == 999


def test_read_frame_classifies_no_frame_error(tmp_path: Path) -> None:
    # Real gdb answers an out-of-range level with `^error,"No frame at level N."`, not `^done`.
    controller = _FakeMiController(
        responses={
            "-stack-list-frames 9 9": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "No frame at level 9."},
                }
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().read_frame(_attachment(controller, tmp_path), level=9)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_frame_at_level"
    assert exc.value.details["level"] == 9


def test_read_frame_classifies_running_inferior(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-stack-list-frames 0 0": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Selected thread is running."},
                }
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().read_frame(_attachment(controller, tmp_path), level=0)
    assert exc.value.details["code"] == "inferior_running"


# --- disassembly (ADR-0276) ----------------------------------------------------------------


def _disasm_controller(insns: list[dict[str, object]], command: str) -> _FakeMiController:
    return _FakeMiController(
        responses={
            command: [{"type": "result", "message": "done", "payload": {"asm_insns": list(insns)}}]
        }
    )


def test_disassemble_symbol_resolves_then_disassembles(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &schedule": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"value": "0xffffffff81000000 <schedule>"},
                }
            ],
            "-data-disassemble -s 0xffffffff81000000 -e 0xffffffff81000400 -- 0": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {
                        "asm_insns": [
                            {
                                "address": "0xffffffff81000000",
                                "func-name": "schedule",
                                "offset": "0",
                                "inst": "push %rbp",
                            },
                        ]
                    },
                }
            ],
        }
    )
    result = _engine().disassemble(
        _attachment(controller, tmp_path), symbol="schedule", address=None, instruction_count=64
    )
    assert result.truncated is False
    assert result.instructions[0].inst == "push %rbp"
    assert result.instructions[0].func_name == "schedule"
    assert result.instructions[0].offset == 0


def test_disassemble_address_skips_symbol_resolution(tmp_path: Path) -> None:
    command = "-data-disassemble -s 0x1000 -e 0x1400 -- 0"
    controller = _disasm_controller([{"address": "0x1000", "inst": "nop"}], command)
    result = _engine().disassemble(
        _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=64
    )
    assert result.instructions[0].address == "0x1000"
    assert "-data-evaluate-expression &" not in " ".join(controller.written)


def test_disassemble_truncates_to_instruction_count(tmp_path: Path) -> None:
    insns: list[dict[str, object]] = [
        {"address": f"0x{0x1000 + i:x}", "inst": "nop"} for i in range(5)
    ]
    controller = _disasm_controller(insns, "-data-disassemble -s 0x1000 -e 0x1030 -- 0")
    result = _engine().disassemble(
        _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=3
    )
    assert result.truncated is True
    assert len(result.instructions) == 3


@pytest.mark.parametrize("bad", [0, MAX_DISASSEMBLE_INSTRUCTIONS + 1])
def test_disassemble_rejects_bad_count_before_command(bad: int, tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().disassemble(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=bad
        )
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_instruction_count"
    assert controller.written == []


@pytest.mark.parametrize(("symbol", "address"), [("schedule", 0x1000), (None, None)])
def test_disassemble_rejects_bad_target(
    symbol: str | None, address: int | None, tmp_path: Path
) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().disassemble(
            _attachment(controller, tmp_path),
            symbol=symbol,
            address=address,
            instruction_count=64,
        )
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_target"
    assert controller.written == []


@pytest.mark.parametrize("bad", [-1, 0x1_0000_0000_0000_0000])
def test_disassemble_rejects_out_of_range_address(bad: int, tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().disassemble(
            _attachment(controller, tmp_path), symbol=None, address=bad, instruction_count=64
        )
    assert exc.value.details["code"] == "bad_address"
    assert controller.written == []


def test_disassemble_no_instructions_on_empty_asm_insns(tmp_path: Path) -> None:
    controller = _disasm_controller([], "-data-disassemble -s 0x1000 -e 0x1400 -- 0")
    with pytest.raises(CategorizedError) as exc:
        _engine().disassemble(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=64
        )
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_instructions"


def test_disassemble_no_instructions_on_malformed_asm_insns(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-disassemble -s 0x1000 -e 0x1400 -- 0": [
                {"type": "result", "message": "done", "payload": {"asm_insns": "garbage"}}
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().disassemble(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=64
        )
    assert exc.value.details["code"] == "no_instructions"


def test_disassemble_shrink_retry_returns_prefix(tmp_path: Path) -> None:
    # The full N*16 window is unreadable; the halved window succeeds and still holds >N.
    controller = _FakeMiController(
        responses={
            "-data-disassemble -s 0x1000 -e 0x1400 -- 0": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Cannot access memory at address 0x1400"},
                }
            ],
            "-data-disassemble -s 0x1000 -e 0x1200 -- 0": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {
                        "asm_insns": [
                            {"address": f"0x{0x1000 + i:x}", "inst": "nop"} for i in range(80)
                        ]
                    },
                }
            ],
        }
    )
    result = _engine().disassemble(
        _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=64
    )
    assert len(result.instructions) == 64
    assert result.truncated is True


def test_disassemble_no_instructions_when_floor_window_unreadable(tmp_path: Path) -> None:
    # Every window down to the 16-byte floor errors with a memory-access message.
    controller = _FakeMiController(
        responses={
            f"-data-disassemble -s 0x1000 -e 0x{0x1000 + span:x} -- 0": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Cannot access memory at address 0x1000"},
                }
            ]
            for span in (1024, 512, 256, 128, 64, 32, 16)
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().disassemble(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=64
        )
    assert exc.value.details["code"] == "no_instructions"


def test_disassemble_passes_through_unrelated_gdb_error(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-disassemble -s 0x1000 -e 0x1400 -- 0": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Some other gdb failure"},
                }
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().disassemble(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=64
        )
    assert exc.value.details.get("code") != "no_instructions"
    assert exc.value.details["command"] == "-data-disassemble -s 0x1000 -e 0x1400 -- 0"


def test_disassemble_redacts_registered_secret_in_inst(tmp_path: Path) -> None:
    secret = "topsecretsym"  # pragma: allowlist secret - fake test value
    controller = _disasm_controller(
        [{"address": "0x1000", "inst": "call", "func-name": secret}],
        "-data-disassemble -s 0x1000 -e 0x1400 -- 0",
    )
    engine = _engine(Redactor(secret_values=[secret], registry=SecretRegistry()))
    result = engine.disassemble(
        _attachment(controller, tmp_path), symbol=None, address=0x1000, instruction_count=64
    )
    assert result.instructions[0].func_name is not None
    assert secret not in result.instructions[0].func_name


# --- watchpoints (ADR-0277) ----------------------------------------------------------------


def _watch_set_controller(command: str) -> _FakeMiController:
    return _FakeMiController(
        responses={
            command: [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"wpt": {"number": "2", "exp": "*(char(*)[8])0x1000"}},
                }
            ]
        }
    )


def test_set_watchpoint_symbol_resolves_then_watches(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-data-evaluate-expression &d_hash_shift": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"value": "0xffffffff81000000 <d_hash_shift>"},
                }
            ],
            "-break-watch *(char(*)[8])0xffffffff81000000": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"wpt": {"number": "3", "exp": "*(char(*)[8])0xffffffff81000000"}},
                }
            ],
        }
    )
    ref = _engine().set_watchpoint(
        _attachment(controller, tmp_path), symbol="d_hash_shift", address=None, byte_count=8
    )
    assert ref.number == "3"
    assert ref.expr == "*(char(*)[8])0xffffffff81000000"


def test_set_watchpoint_address_skips_symbol_resolution(tmp_path: Path) -> None:
    command = "-break-watch *(char(*)[4])0x1000"
    controller = _watch_set_controller(command)
    ref = _engine().set_watchpoint(
        _attachment(controller, tmp_path), symbol=None, address=0x1000, byte_count=4
    )
    assert ref.number == "2"
    assert "-data-evaluate-expression &" not in " ".join(controller.written)
    assert command in controller.written


@pytest.mark.parametrize("bad", [0, 3, 16])
def test_set_watchpoint_rejects_bad_byte_count_before_command(bad: int, tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().set_watchpoint(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, byte_count=bad
        )
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_byte_count"
    assert exc.value.details["supported"] == [1, 2, 4, 8]
    assert controller.written == []


@pytest.mark.parametrize(("symbol", "address"), [("d_hash_shift", 0x1000), (None, None)])
def test_set_watchpoint_rejects_bad_target(
    symbol: str | None, address: int | None, tmp_path: Path
) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().set_watchpoint(
            _attachment(controller, tmp_path), symbol=symbol, address=address, byte_count=8
        )
    assert exc.value.details["code"] == "bad_target"
    assert controller.written == []


@pytest.mark.parametrize("bad", [-1, 0x1_0000_0000_0000_0000])
def test_set_watchpoint_rejects_out_of_range_address(bad: int, tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().set_watchpoint(
            _attachment(controller, tmp_path), symbol=None, address=bad, byte_count=8
        )
    assert exc.value.details["code"] == "bad_address"
    assert controller.written == []


def test_set_watchpoint_unsupported_target_is_categorized(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-break-watch *(char(*)[8])0x1000": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Target does not support hardware watchpoints."},
                }
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().set_watchpoint(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, byte_count=8
        )
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "watchpoint_unsupported"


def test_set_watchpoint_running_target_is_inferior_running(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-break-watch *(char(*)[8])0x1000": [
                {
                    "type": "result",
                    "message": "error",
                    "payload": {"msg": "Cannot insert watchpoints while the target is running."},
                }
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().set_watchpoint(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, byte_count=8
        )
    assert exc.value.details["code"] == "inferior_running"


def test_set_watchpoint_malformed_result_is_categorized(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-break-watch *(char(*)[8])0x1000": [
                {"type": "result", "message": "done", "payload": {"no-wpt": {}}}
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().set_watchpoint(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, byte_count=8
        )
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "no_watchpoint_record"


def test_set_watchpoint_passes_through_unrelated_gdb_error(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-break-watch *(char(*)[8])0x1000": [
                {"type": "result", "message": "error", "payload": {"msg": "Some other failure"}}
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().set_watchpoint(
            _attachment(controller, tmp_path), symbol=None, address=0x1000, byte_count=8
        )
    assert exc.value.details.get("code") not in {"watchpoint_unsupported", "inferior_running"}


def test_list_watchpoints_filters_watchpoint_rows(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-break-list": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {
                        "BreakpointTable": {
                            "body": [
                                {"bkpt": {"number": "1", "type": "breakpoint", "func": "panic"}},
                                {
                                    "bkpt": {
                                        "number": "2",
                                        "type": "hw watchpoint",
                                        "what": "*(char(*)[8])0x1000",
                                        "enabled": "y",
                                    }
                                },
                            ]
                        }
                    },
                }
            ]
        }
    )
    refs = _engine().list_watchpoints(_attachment(controller, tmp_path))
    assert [r.number for r in refs] == ["2"]
    assert refs[0].expr == "*(char(*)[8])0x1000"
    assert refs[0].enabled is True


def test_list_watchpoints_parses_bare_body_rows(tmp_path: Path) -> None:
    # Live gdbstub `-break-list` (ground truth from a real KVM run, #922) flattens body rows to
    # bare dicts with no `bkpt` wrapper; the watchpoint row carries `what`, no `addr`.
    controller = _FakeMiController(
        responses={
            "-break-list": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {
                        "BreakpointTable": {
                            "body": [
                                {
                                    "number": "1",
                                    "type": "breakpoint",
                                    "enabled": "y",
                                    "addr": "0xffffffff82455b20",
                                    "func": "schedule",
                                },
                                {
                                    "number": "2",
                                    "type": "hw watchpoint",
                                    "enabled": "y",
                                    "what": "*(char(*)[8])0xffffffff83009a00",
                                },
                            ]
                        }
                    },
                }
            ]
        }
    )
    refs = _engine().list_watchpoints(_attachment(controller, tmp_path))
    assert [r.number for r in refs] == ["2"]
    assert refs[0].expr == "*(char(*)[8])0xffffffff83009a00"
    assert refs[0].enabled is True


def test_list_breakpoints_parses_bare_body_rows(tmp_path: Path) -> None:
    # Same live `-break-list` bare-row shape (#922): the shared `breakpoint_rows` fix must also
    # keep `list_breakpoints` working when pygdbmi does not wrap rows in `bkpt`.
    controller = _FakeMiController(
        responses={
            "-break-list": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {
                        "BreakpointTable": {
                            "body": [
                                {
                                    "number": "1",
                                    "type": "breakpoint",
                                    "addr": "0xffffffff82455b20",
                                    "func": "schedule",
                                }
                            ]
                        }
                    },
                }
            ]
        }
    )
    refs = _engine().list_breakpoints(_attachment(controller, tmp_path))
    assert [r.number for r in refs] == ["1"]
    assert refs[0].func == "schedule"


def test_clear_watchpoint_requires_numeric_id(tmp_path: Path) -> None:
    controller = _FakeMiController()
    with pytest.raises(CategorizedError) as exc:
        _engine().clear_watchpoint(_attachment(controller, tmp_path), "abc")
    assert exc.value.details["code"] == "bad_watchpoint_id"
    assert controller.written == []


def test_clear_watchpoint_deletes(tmp_path: Path) -> None:
    controller = _FakeMiController()
    _engine().clear_watchpoint(_attachment(controller, tmp_path), "2")
    assert "-break-delete 2" in controller.written


def test_set_watchpoint_redacts_registered_secret_in_expr(tmp_path: Path) -> None:
    secret = "topsecretexpr"  # pragma: allowlist secret - fake test value
    controller = _FakeMiController(
        responses={
            "-break-watch *(char(*)[8])0x1000": [
                {
                    "type": "result",
                    "message": "done",
                    "payload": {"wpt": {"number": "2", "exp": secret}},
                }
            ]
        }
    )
    engine = _engine(Redactor(secret_values=[secret], registry=SecretRegistry()))
    ref = engine.set_watchpoint(
        _attachment(controller, tmp_path), symbol=None, address=0x1000, byte_count=8
    )
    assert ref.expr is not None
    assert secret not in ref.expr


# --- error mapping ------------------------------------------------------------------------


def test_run_maps_mi_error_to_debug_attach_failure(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-break-insert panic": [
                {"type": "result", "message": "error", "payload": {"msg": "no symbol"}}
            ]
        }
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().set_breakpoint(_attachment(controller, tmp_path), "panic")
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["command"] == "-break-insert panic"
    assert exc.value.details["payload"] == {"msg": "no symbol"}
    assert str(exc.value) == "gdb/MI command failed: -break-insert panic"


def test_execute_mi_command_passes_command_timeout_to_write(tmp_path: Path) -> None:
    controller = _FakeMiController()
    _engine().execute_mi_command(_attachment(controller, tmp_path), "-break-list")
    assert controller.write_timeouts == [10.0]


def test_execute_mi_command_returns_records_when_no_error(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={"-break-list": [{"type": "result", "message": "done", "payload": None}]}
    )
    records = _engine().execute_mi_command(_attachment(controller, tmp_path), "-break-list")
    assert [r.message for r in records] == ["done"]


def test_continue_raises_session_exited_on_terminal_stop(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={"-exec-continue": [{"type": "result", "message": "running", "payload": None}]},
        reads=[
            [{"type": "notify", "message": "stopped", "payload": {"reason": "exited-normally"}}]
        ],
    )
    with pytest.raises(CategorizedError) as exc:
        _engine().continue_(_attachment(controller, tmp_path), timeout_sec=1)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details == {"code": "session_exited", "reason": "exited-normally"}
    assert str(exc.value) == "gdb/MI inferior exited (exited-normally); the debug session is dead"


def test_stop_record_from_extracts_frame_thread_and_bkptno(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={"-exec-continue": [{"type": "result", "message": "running", "payload": None}]},
        reads=[
            [
                {
                    "type": "notify",
                    "message": "stopped",
                    "payload": {
                        "reason": "breakpoint-hit",
                        "bkptno": "1",
                        "stopped-threads": "all",
                        "frame": {
                            "level": "0",
                            "func": "panic",
                            "addr": "0xffffffff81000000",
                            "file": "kernel/panic.c",
                            "line": "42",
                        },
                    },
                }
            ]
        ],
    )
    stop = _engine().continue_(_attachment(controller, tmp_path), timeout_sec=1)
    assert stop.reason == "breakpoint-hit"
    assert stop.bkptno == "1"
    assert stop.stopped_thread == "all"
    assert stop.frame is not None
    assert stop.frame.func == "panic"
    assert stop.frame.line == 42


def test_redact_stop_masks_registered_secret_in_frame() -> None:
    registry = SecretRegistry()
    registry.register("topsecretfunc", scope=object())
    engine = _engine(Redactor(registry=registry))
    stop = GdbStopRecord(
        reason="breakpoint-hit",
        frame=GdbFrame(level=0, func="topsecretfunc", addr=None, file=None, line=1),
    )
    redacted = engine.redact_stop(stop)
    assert redacted.frame is not None
    assert redacted.frame.func is not None
    assert "topsecretfunc" not in redacted.frame.func
    assert redacted.reason == "breakpoint-hit"


# --- transcript ----------------------------------------------------------------------------


def test_execute_mi_command_appends_one_transcript_line_per_command(tmp_path: Path) -> None:
    attachment = _attachment(_FakeMiController(), tmp_path)
    _engine().execute_mi_command(attachment, "-break-list")
    lines = attachment.transcript_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["command"] == "-break-list"


# --- session registry ----------------------------------------------------------------------


def test_registry_register_get_reap(tmp_path: Path) -> None:
    registry = GdbMiSessionRegistry()
    attachment = _attachment(_FakeMiController(), tmp_path)
    registry.register("s1", attachment)
    assert registry.get("s1") is attachment
    assert registry.reap("s1") is attachment
    assert registry.get("s1") is None


def test_registry_reap_missing_returns_none() -> None:
    assert GdbMiSessionRegistry().reap("never-registered") is None


def test_registry_require_returns_registered_attachment(tmp_path: Path) -> None:
    registry = GdbMiSessionRegistry()
    attachment = _attachment(_FakeMiController(), tmp_path)
    registry.register("s1", attachment)
    assert registry.require("s1") is attachment


def test_registry_require_raises_no_live_session() -> None:
    with pytest.raises(CategorizedError) as exc:
        GdbMiSessionRegistry().require("missing")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "no_live_session"
    assert exc.value.details["debug_session_id"] == "missing"
    assert (
        str(exc.value)
        == "no live gdb/MI session; the engine is gone (server restarted or session reaped)"
    )


# --- debuginfo resolver --------------------------------------------------------------------


class _RecordingFetch:
    """A fake object-store fetch that records its ref args and returns canned bytes (or raises)."""

    def __init__(self, data: bytes = b"", error: CategorizedError | None = None) -> None:
        self._data = data
        self._error = error
        self.refs: list[str] = []

    def __call__(self, ref: str) -> bytes:
        self.refs.append(ref)
        if self._error is not None:
            raise self._error
        return self._data


def test_resolve_fetches_present_ref_to_dest(tmp_path: Path) -> None:
    fetch = _RecordingFetch(data=b"ELFDATA")
    resolver = DebuginfoResolver(
        read_debuginfo_ref=lambda run_id: ArtifactReadRef("local/runs/r1/vmlinux", None),
        fetch_object=fetch,
    )
    dest = tmp_path / "vmlinux"
    result = resolver.resolve("r1", dest)
    assert result == dest
    assert dest.read_bytes() == b"ELFDATA"
    assert fetch.refs == ["local/runs/r1/vmlinux"]


def test_resolve_none_ref_raises_no_debuginfo_before_fetch(tmp_path: Path) -> None:
    fetch = _RecordingFetch(data=b"unused")
    resolver = DebuginfoResolver(read_debuginfo_ref=lambda run_id: None, fetch_object=fetch)
    dest = tmp_path / "vmlinux"
    with pytest.raises(CategorizedError) as exc:
        resolver.resolve("r1", dest)
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details == {"run_id": "r1", "reason": "no_debuginfo"}
    assert str(exc.value) == (
        "the Run has no published debuginfo object; build the kernel before attaching gdb"
    )
    assert fetch.refs == []  # the absent debuginfo is caught before any fetch
    assert not dest.exists()


def test_resolve_propagates_fetch_error(tmp_path: Path) -> None:
    boom = CategorizedError(
        "object store unreachable", category=ErrorCategory.INFRASTRUCTURE_FAILURE
    )
    fetch = _RecordingFetch(error=boom)
    resolver = DebuginfoResolver(
        read_debuginfo_ref=lambda run_id: ArtifactReadRef("local/runs/r1/vmlinux", None),
        fetch_object=fetch,
    )
    dest = tmp_path / "vmlinux"
    with pytest.raises(CategorizedError) as exc:
        resolver.resolve("r1", dest)
    assert exc.value is boom  # re-raised unchanged
    assert not dest.exists()


def test_resolve_writes_to_dest_not_run_id_derived_path(tmp_path: Path) -> None:
    # The resolver writes where it is told; it computes no run_id-derived path itself (the private
    # per-attach staging dir is the seam's responsibility). A hostile run_id never reaches the path.
    fetch = _RecordingFetch(data=b"SYMBOLS")
    resolver = DebuginfoResolver(
        read_debuginfo_ref=lambda run_id: ArtifactReadRef("key", None), fetch_object=fetch
    )
    dest = tmp_path / "custom-name"
    resolver.resolve("../../etc/passwd", dest)
    assert dest.read_bytes() == b"SYMBOLS"
    assert dest.parent == tmp_path


# --- list_modules (#923, ADR-0278) ----------------------------------------------------------


def _eval(value: object) -> list[dict[str, object]]:
    return [{"type": "result", "message": "done", "payload": {"value": value}}]


def _eval_error(msg: str) -> list[dict[str, object]]:
    return [{"type": "result", "message": "error", "payload": {"msg": msg}}]


# A two-module walk: offset 8, head 0x1000, module1 ("ext4") at 0x2000 (node 0x2008),
# module2 ("btrfs") at 0x3000 (node 0x3008), terminating back at the head.
def _de(expr: str) -> str:
    """The MI command the engine must emit: the expression double-quoted as one MI arg.

    gdb/MI tokenizes the command line on whitespace, so a module cast such as
    ``(struct module *)0x...`` (which contains spaces) must be quoted or MI rejects it.
    """
    return f'-data-evaluate-expression "{expr}"'


_OFF = _de("&((struct module *)0)->list")
_HEAD = _de("&modules")
_FIRST = _de("modules.next")


def _name_cmd(ptr: str) -> str:
    return _de(f"((struct module *){ptr})->name")


def _base_cmd(ptr: str, field: str = "mem[0].base") -> str:
    return _de(f"((struct module *){ptr})->{field}")


def _next_cmd(node: str) -> str:
    return _de(f"((struct list_head *){node})->next")


def _two_module_responses() -> dict[str, list[dict[str, object]]]:
    return {
        _OFF: _eval("(struct list_head *) 0x8"),
        _HEAD: _eval("(struct list_head *) 0x1000"),
        _FIRST: _eval("(struct list_head *) 0x2008"),
        _name_cmd("0x2000"): _eval("\"ext4\", '\\000'"),
        _base_cmd("0x2000"): _eval("(void *) 0x2000"),
        _next_cmd("0x2008"): _eval("(struct list_head *) 0x3008"),
        _name_cmd("0x3000"): _eval('"btrfs"'),
        _base_cmd("0x3000"): _eval("0x3000"),
        _next_cmd("0x3008"): _eval("(struct list_head *) 0x1000"),
    }


def test_list_modules_walks_two_modules(tmp_path: Path) -> None:
    controller = _FakeMiController(responses=_two_module_responses())
    attachment = _attachment(controller, tmp_path)
    attachment.loaded_modules.add("ext4")
    result = _engine().list_modules(attachment)
    assert [m.name for m in result.modules] == ["ext4", "btrfs"]
    assert [m.base_address for m in result.modules] == ["0x2000", "0x3000"]
    assert [m.symbols_loaded for m in result.modules] == [True, False]
    assert result.truncated is False
    assert result.decode_errors == 0


def test_list_modules_truncates_at_max(tmp_path: Path) -> None:
    controller = _FakeMiController(responses=_two_module_responses())
    result = _engine().list_modules(_attachment(controller, tmp_path), max_modules=1)
    assert len(result.modules) == 1
    assert result.truncated is True


def test_list_modules_skips_garbage_row_and_counts(tmp_path: Path) -> None:
    responses = _two_module_responses()
    responses[_name_cmd("0x2000")] = _eval_error("Cannot access memory at address 0x2000")
    controller = _FakeMiController(responses=responses)
    result = _engine().list_modules(_attachment(controller, tmp_path))
    assert [m.name for m in result.modules] == ["btrfs"]
    assert result.decode_errors == 1


def test_list_modules_running_target_is_inferior_running(tmp_path: Path) -> None:
    responses = _two_module_responses()
    responses[_OFF] = _eval_error("Cannot execute this command while the target is running.")
    controller = _FakeMiController(responses=responses)
    with pytest.raises(CategorizedError) as exc:
        _engine().list_modules(_attachment(controller, tmp_path))
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "inferior_running"


def test_list_modules_base_probe_failure_is_decode_failed(tmp_path: Path) -> None:
    responses = _two_module_responses()
    responses[_base_cmd("0x2000")] = _eval_error("no member named mem")
    responses[_base_cmd("0x2000", "core_layout.base")] = _eval_error("no member named core_layout")
    controller = _FakeMiController(responses=responses)
    with pytest.raises(CategorizedError) as exc:
        _engine().list_modules(_attachment(controller, tmp_path))
    assert exc.value.details["code"] == "module_decode_failed"


def test_list_modules_core_layout_fallback(tmp_path: Path) -> None:
    responses = _two_module_responses()
    # Kernel without mem[]: mem[0].base errors, core_layout.base resolves.
    for ptr in ("0x2000", "0x3000"):
        responses[_base_cmd(ptr)] = _eval_error("no member named mem")
        responses[_base_cmd(ptr, "core_layout.base")] = _eval(f"(void *) {ptr}")
    controller = _FakeMiController(responses=responses)
    result = _engine().list_modules(_attachment(controller, tmp_path))
    assert [m.base_address for m in result.modules] == ["0x2000", "0x3000"]


def test_module_optional_eval_preserves_infrastructure_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine()
    attachment = _attachment(_FakeMiController(), tmp_path)

    def fail(_attachment: GdbMiAttachment, _command: str) -> list[MiRecord]:
        raise CategorizedError("transport stalled", category=ErrorCategory.INFRASTRUCTURE_FAILURE)

    monkeypatch.setattr(engine, "execute_mi_command", fail)
    with pytest.raises(CategorizedError) as excinfo:
        _module_eval_optional(engine, attachment, "modules.next")
    assert excinfo.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE


def test_module_build_id_preserves_memory_transport_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine()
    controller = _FakeMiController(
        responses={_de("&((struct module *)0x2000)->build_id"): _eval("0x2010")}
    )
    attachment = _attachment(controller, tmp_path)

    def fail_memory(_attachment: GdbMiAttachment, *, address: int, byte_count: int) -> bytes:
        del address, byte_count
        raise CategorizedError("rsp dropped", category=ErrorCategory.TRANSPORT_FAILURE)

    monkeypatch.setattr(engine, "read_memory", fail_memory)
    with pytest.raises(CategorizedError) as excinfo:
        _module_build_id(engine, attachment, 0x2000)
    assert excinfo.value.category is ErrorCategory.TRANSPORT_FAILURE


# --- load_module_symbols (#923, ADR-0278) ---------------------------------------------------

from kdive.providers.shared.debug_common.gdbmi.policy.debuginfo import ModuleDebuginfo  # noqa: E402


def _srcversion_cmd(ptr: str) -> str:
    return _de(f"((struct module *){ptr})->srcversion")


def _engine_with_resolver(info: ModuleDebuginfo | CategorizedError) -> GdbMiEngine:
    def resolver(attachment: GdbMiAttachment, module: str) -> ModuleDebuginfo:
        if isinstance(info, CategorizedError):
            raise info
        return info

    return GdbMiEngine(
        redactor=Redactor(registry=SecretRegistry()), module_debuginfo_resolver=resolver
    )


def _add_symbol_cmd(path: str, base: str) -> str:
    return f'-interpreter-exec console "add-symbol-file {path} {base}"'


def _load(
    engine: GdbMiEngine, attachment: GdbMiAttachment, module: str, expected_base: int | None = None
) -> GdbModule:
    return engine.load_module_symbols(attachment, module=module, expected_base=expected_base)


def test_load_module_symbols_loads_at_fresh_base(tmp_path: Path) -> None:
    responses = _two_module_responses()
    responses[_srcversion_cmd("0x2000")] = _eval('"SRC123"')
    controller = _FakeMiController(responses=responses)
    engine = _engine_with_resolver(
        ModuleDebuginfo(path=Path("/x/ext4.ko"), srcversion="SRC123", build_id=None)
    )
    attachment = _attachment(controller, tmp_path)
    result = engine.load_module_symbols(attachment, module="ext4", expected_base=None)
    assert result.symbols_loaded is True
    assert result.identity_verified is True
    assert result.base_address == "0x2000"
    assert "ext4" in attachment.loaded_modules
    assert _add_symbol_cmd("/x/ext4.ko", "0x2000") in controller.written


def test_load_module_symbols_bad_name_issues_no_command(tmp_path: Path) -> None:
    controller = _FakeMiController(responses=_two_module_responses())
    engine = _engine_with_resolver(ModuleDebuginfo(Path("/x.ko"), None, None))
    with pytest.raises(CategorizedError) as exc:
        _load(engine, _attachment(controller, tmp_path), "foo;rm")
    assert exc.value.details["code"] == "bad_module_name"
    assert controller.written == []


def test_load_module_symbols_absent_module_is_not_loaded(tmp_path: Path) -> None:
    controller = _FakeMiController(responses=_two_module_responses())
    engine = _engine_with_resolver(ModuleDebuginfo(Path("/x.ko"), "S", None))
    with pytest.raises(CategorizedError) as exc:
        _load(engine, _attachment(controller, tmp_path), "xfs")
    assert exc.value.details["code"] == "module_not_loaded"
    assert not any("add-symbol-file" in c for c in controller.written)


def test_load_module_symbols_stale_base_is_rejected(tmp_path: Path) -> None:
    controller = _FakeMiController(responses=_two_module_responses())
    engine = _engine_with_resolver(ModuleDebuginfo(Path("/x.ko"), "S", None))
    with pytest.raises(CategorizedError) as exc:
        _load(engine, _attachment(controller, tmp_path), "ext4", 0x9999)
    assert exc.value.details["code"] == "stale_module_address"
    assert not any("add-symbol-file" in c for c in controller.written)


def test_load_module_symbols_missing_debuginfo_propagates(tmp_path: Path) -> None:
    controller = _FakeMiController(responses=_two_module_responses())
    boom = CategorizedError(
        "no .ko",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": "no_module_debuginfo", "module": "ext4"},
    )
    engine = _engine_with_resolver(boom)
    with pytest.raises(CategorizedError) as exc:
        _load(engine, _attachment(controller, tmp_path), "ext4")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["reason"] == "no_module_debuginfo"


def test_load_module_symbols_binary_mismatch_is_rejected(tmp_path: Path) -> None:
    responses = _two_module_responses()
    responses[_srcversion_cmd("0x2000")] = _eval('"LIVE_SRC"')
    controller = _FakeMiController(responses=responses)
    engine = _engine_with_resolver(ModuleDebuginfo(Path("/x.ko"), "ARTIFACT_SRC", None))
    with pytest.raises(CategorizedError) as exc:
        _load(engine, _attachment(controller, tmp_path), "ext4")
    assert exc.value.details["code"] == "module_binary_mismatch"
    assert not any("add-symbol-file" in c for c in controller.written)


def test_load_module_symbols_identity_unavailable_loads_unverified(tmp_path: Path) -> None:
    responses = _two_module_responses()
    responses[_srcversion_cmd("0x2000")] = _eval_error("no member named srcversion")
    responses[_de("&((struct module *)0x2000)->build_id")] = _eval_error("no member named build_id")
    controller = _FakeMiController(responses=responses)
    engine = _engine_with_resolver(ModuleDebuginfo(Path("/x/ext4.ko"), None, None))
    result = _load(engine, _attachment(controller, tmp_path), "ext4")
    assert result.identity_verified is False
    assert result.symbols_loaded is True


def test_load_module_symbols_build_id_fallback_matches(tmp_path: Path) -> None:
    responses = _two_module_responses()
    responses[_srcversion_cmd("0x2000")] = _eval_error("no member named srcversion")
    responses[_de("&((struct module *)0x2000)->build_id")] = _eval("(unsigned char (*)[20]) 0x2010")
    responses["-data-read-memory-bytes 0x2010 20"] = [
        {"type": "result", "message": "done", "payload": {"memory": [{"contents": "de" * 20}]}}
    ]
    controller = _FakeMiController(responses=responses)
    engine = _engine_with_resolver(ModuleDebuginfo(Path("/x/ext4.ko"), None, "de" * 20))
    result = _load(engine, _attachment(controller, tmp_path), "ext4")
    assert result.identity_verified is True


def test_load_module_symbols_idempotent_reload(tmp_path: Path) -> None:
    responses = _two_module_responses()
    responses[_srcversion_cmd("0x2000")] = _eval('"SRC123"')
    controller = _FakeMiController(responses=responses)
    attachment = _attachment(controller, tmp_path)
    attachment.loaded_modules.add("ext4")
    engine = _engine_with_resolver(ModuleDebuginfo(Path("/x/ext4.ko"), "SRC123", None))
    out = _load(engine, attachment, "ext4")
    assert out.symbols_loaded is True
    assert not any("add-symbol-file" in c for c in controller.written)


@pytest.mark.parametrize("connect_error", [False, True])
def test_actual_attach_validates_target_and_cleans_up_failure(
    tmp_path: Path, connect_error: bool
) -> None:
    target = "-target-select remote 127.0.0.1:4242"
    response: dict[str, object] = {
        "type": "result",
        "message": "error" if connect_error else "connected",
        "payload": {"msg": "target connection refused"} if connect_error else {},
    }
    controller = _FakeMiController(responses={target: [response]})
    engine = GdbMiEngine(
        controller_factory=lambda command: controller,
        gdb_path_finder=lambda name: "/test/gdb",
        host_arch_finder=lambda: "x86_64",
        sleep=lambda seconds: None,
    )
    symbols = tmp_path / "vmlinux"
    symbols.write_bytes(b"test symbols")
    if connect_error:
        with pytest.raises(GdbMiAttachFailure) as failure:
            engine.attach(
                host="127.0.0.1",
                port=4242,
                vmlinux_path=symbols,
                transcript_path=tmp_path / "transcript.jsonl",
            )
        cause = failure.value.cause
        assert isinstance(cause, CategorizedError) and "target-select remote" in str(cause)
        assert cause.category is ErrorCategory.DEBUG_ATTACH_FAILURE
        # The attachment's owner, not the engine, exits gdb before removing its symbols (ADR-0799).
        assert failure.value.attachment is not None
        assert failure.value.attachment.controller is controller
        assert not controller.exited and not failure.value.attachment.failed
    else:
        attachment = engine.attach(
            host="127.0.0.1",
            port=4242,
            vmlinux_path=symbols,
            transcript_path=tmp_path / "transcript.jsonl",
        )
        assert attachment.controller is controller
        assert not controller.exited
    assert target in controller.written


def _thread_row(thread: str, cpu: int) -> dict[str, object]:
    """A QEMU gdbstub ``-thread-info`` row as gdb 17.2 prints it: CPU only in ``details``."""
    return {
        "id": thread,
        "target-id": f"Thread 1.{thread}",
        "details": f"CPU#{cpu} [halted ]",
        "state": "stopped",
        "frame": {"level": "0", "addr": "0x000000000000fff0", "func": "??"},
    }


def _thread_controller(*rows: dict[str, object]) -> _FakeMiController:
    return _FakeMiController(
        responses={
            "-thread-info": _done({"threads": list(rows), "current-thread-id": "2"}),
            "-thread-info 2": _done({"threads": [_thread_row("2", 1)]}),
            "-thread-info 9": _done({"threads": []}),
        }
    )


def test_list_threads_returns_threads_and_current(tmp_path: Path) -> None:
    controller = _thread_controller(_thread_row("1", 0), _thread_row("2", 1))
    listing = _engine().list_threads(_attachment(controller, tmp_path))
    assert [t.id for t in listing.threads] == ["1", "2"]
    assert listing.threads[1].details == "CPU#1 [halted ]"
    assert listing.threads[1].func == "??"
    assert (listing.current_thread_id, listing.selected_thread_id) == ("2", None)
    assert listing.truncated is False


def test_list_threads_truncates_at_max(tmp_path: Path) -> None:
    rows = [_thread_row(str(n), n - 1) for n in range(1, MAX_THREADS + 3)]
    listing = _engine().list_threads(_attachment(_thread_controller(*rows), tmp_path))
    assert len(listing.threads) == MAX_THREADS
    assert listing.truncated is True


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (None, "malformed_thread_info"),
        ({"threads": "not-a-list"}, "malformed_thread_info"),
        ({"threads": [{"id": "x"}]}, "malformed_thread_info"),
        ({"threads": []}, "no_threads"),
    ],
)
def test_list_threads_malformed(
    payload: dict[str, object] | None, code: str, tmp_path: Path
) -> None:
    controller = _FakeMiController(responses={"-thread-info": _done(payload)})
    with pytest.raises(CategorizedError) as exc:
        _engine().list_threads(_attachment(controller, tmp_path))
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == code


def test_select_thread_records_selection(tmp_path: Path) -> None:
    attachment = _attachment(_thread_controller(_thread_row("2", 1)), tmp_path)
    thread = _engine().select_thread(attachment, thread_id=2)
    assert thread is not None
    assert thread.id == "2"
    assert attachment.selected_thread == "2"
    listing = _engine().list_threads(attachment)
    assert listing.selected_thread_id == "2"


def test_select_thread_none_clears_without_an_mi_command(tmp_path: Path) -> None:
    controller = _thread_controller(_thread_row("2", 1))
    attachment = _attachment(controller, tmp_path)
    engine = _engine()
    engine.select_thread(attachment, thread_id=2)
    written = list(controller.written)
    assert engine.select_thread(attachment, thread_id=None) is None
    assert attachment.selected_thread is None
    assert controller.written == written
    assert engine.list_threads(attachment).selected_thread_id is None
    assert engine.select_thread(attachment, thread_id=None) is None


def test_reads_after_a_clear_omit_thread(tmp_path: Path) -> None:
    controller = _register_controller()
    controller._responses.update({"-thread-info 2": _done({"threads": [_thread_row("2", 1)]})})
    attachment = _attachment(controller, tmp_path)
    engine = _engine()
    engine.select_thread(attachment, thread_id=2)
    engine.select_thread(attachment, thread_id=None)
    assert engine.read_registers(attachment, ["rax"]) == {"rax": "0xdead"}
    assert "-data-list-register-values x" in controller.written
    assert not any("--thread" in command for command in controller.written)


def test_read_thread_id_prefers_the_selection_else_asks_gdb(tmp_path: Path) -> None:
    controller = _FakeMiController(
        responses={
            "-thread-list-ids": _done({"thread-ids": {"thread-id": "3"}, "current-thread-id": "3"})
        }
    )
    attachment = _attachment(controller, tmp_path)
    assert _engine().read_thread_id(attachment) == "3"
    assert controller.written == ["-thread-list-ids"]
    attachment.selected_thread = "2"
    assert _engine().read_thread_id(attachment) == "2"
    assert controller.written == ["-thread-list-ids"]


def test_read_thread_id_without_a_current_thread(tmp_path: Path) -> None:
    controller = _FakeMiController(responses={"-thread-list-ids": _done({})})
    with pytest.raises(CategorizedError) as exc:
        _engine().read_thread_id(_attachment(controller, tmp_path))
    assert exc.value.details["code"] == "no_current_thread"


@pytest.mark.parametrize("bad", [0, -1, True, "2"])
def test_select_thread_rejects_bad_id(bad: object, tmp_path: Path) -> None:
    controller = _thread_controller()
    with pytest.raises(CategorizedError) as exc:
        _engine().select_thread(_attachment(controller, tmp_path), thread_id=cast("int", bad))
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["code"] == "bad_thread_id"
    assert controller.written == []


def test_select_thread_unknown_thread(tmp_path: Path) -> None:
    attachment = _attachment(_thread_controller(), tmp_path)
    with pytest.raises(CategorizedError) as exc:
        _engine().select_thread(attachment, thread_id=9)
    assert exc.value.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert exc.value.details["code"] == "unknown_thread"
    assert attachment.selected_thread is None


def test_select_thread_then_reads_pass_thread(tmp_path: Path) -> None:
    controller = _register_controller()
    controller._responses.update(
        {
            "-thread-info 2": _done({"threads": [_thread_row("2", 1)]}),
            "-data-list-register-values --thread 2 x": controller._responses[
                "-data-list-register-values x"
            ],
            "-stack-list-frames --thread 2": _done({"stack": [{"level": "0", "func": "f"}]}),
            "-stack-list-frames --thread 2 0 0": _done({"stack": [{"level": "0", "func": "f"}]}),
            "-stack-list-variables --thread 2 --frame 0 --simple-values": _done({"variables": []}),
        }
    )
    attachment = _attachment(controller, tmp_path)
    engine = _engine()
    engine.select_thread(attachment, thread_id=2)
    assert engine.read_registers(attachment, ["rax"]) == {"rax": "0xdead"}
    assert engine.backtrace(attachment, max_frames=4).frames[0].func == "f"
    assert engine.read_frame(attachment, level=0).func == "f"
    assert controller.written.index("-thread-info 2") < controller.written.index(
        "-data-list-register-values --thread 2 x"
    )
    assert "-thread-list-ids" not in controller.written


def test_read_with_stale_selection_is_unknown_thread(tmp_path: Path) -> None:
    error: list[dict[str, object]] = [
        {"type": "result", "message": "error", "payload": {"msg": "Invalid thread id: 3"}}
    ]
    controller = _register_controller()
    controller._responses.update(
        {
            "-data-list-register-values --thread 3 x": error,
            "-stack-list-frames --thread 3": error,
        }
    )
    attachment = _attachment(controller, tmp_path)
    attachment.selected_thread = "3"
    for read in (
        lambda: _engine().read_registers(attachment, ["rax"]),
        lambda: _engine().backtrace(attachment, max_frames=4),
    ):
        with pytest.raises(CategorizedError) as exc:
            read()
        assert exc.value.details["code"] == "unknown_thread"
    assert attachment.selected_thread == "3"


@pytest.mark.parametrize(
    "silent", ["-target-select remote 127.0.0.1:4242", "-gdb-set remotetimeout 30"]
)
def test_an_attach_that_gdb_does_not_answer_is_not_tried_again(tmp_path: Path, silent: str) -> None:
    """The answer to the first try would be taken for the answer to the second."""

    class Silent(_FakeMiController):
        def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
            records = super().write(command, timeout_sec=timeout_sec)
            if command == silent:
                raise timeout_error(command, timeout_sec)
            return records

    controller = Silent()
    engine = GdbMiEngine(
        controller_factory=lambda command: controller,
        gdb_path_finder=lambda name: "/test/gdb",
        host_arch_finder=lambda: "x86_64",
        sleep=lambda seconds: None,
    )
    symbols = tmp_path / "vmlinux"
    symbols.write_bytes(b"test symbols")
    with pytest.raises(GdbMiAttachFailure) as failure:
        engine.attach(
            host="127.0.0.1",
            port=4242,
            vmlinux_path=symbols,
            transcript_path=tmp_path / "transcript.jsonl",
        )
    cause = failure.value.cause
    assert isinstance(cause, CategorizedError)
    assert cause.category is ErrorCategory.DEBUG_ATTACH_FAILURE
    assert cause.details["stalled"] is True and cause.details["command"] == silent
    assert controller.written.count(silent) == 1 and controller.written[-1] == silent
    assert failure.value.attachment is not None and failure.value.attachment.failed


def test_gdb_reports_a_refused_port_before_the_limit_for_one_command(tmp_path: Path) -> None:
    """Otherwise it would count as a gdb that does not answer, with an unknown result."""
    connect = "-target-select remote 127.0.0.1:4242"
    refused: list[dict[str, object]] = [
        {"type": "result", "message": "error", "payload": {"msg": "Connection refused."}}
    ]
    controller = _FakeMiController(responses={connect: refused})
    engine = GdbMiEngine(
        controller_factory=lambda command: controller,
        gdb_path_finder=lambda name: "/test/gdb",
        host_arch_finder=lambda: "x86_64",
        sleep=lambda seconds: None,
    )
    symbols = tmp_path / "vmlinux"
    symbols.write_bytes(b"test symbols")
    with pytest.raises(GdbMiAttachFailure) as failure:
        engine.attach(
            host="127.0.0.1",
            port=4242,
            vmlinux_path=symbols,
            transcript_path=tmp_path / "transcript.jsonl",
        )
    before = controller.written[: controller.written.index(connect)]
    limits = [c.split()[-1] for c in before if c.startswith("-gdb-set tcp connect-timeout ")]
    assert len(limits) == 1 and int(limits[0]) < 10
    assert controller.written.count(connect) == 3
    assert failure.value.attachment is not None and not failure.value.attachment.failed
    assert isinstance(failure.value.cause, CategorizedError)
    assert "stalled" not in failure.value.cause.details


def test_a_stall_in_the_module_commands_stays_a_stall(tmp_path: Path) -> None:
    """Otherwise the session would go on, and take the late answer for the next one."""

    class Silent(_FakeMiController):
        silent = ""

        def write(self, command: str, *, timeout_sec: float) -> list[dict[str, object]]:
            if self.silent in command:
                raise timeout_error(command, timeout_sec)
            return super().write(command, timeout_sec=timeout_sec)

    responses = _two_module_responses()
    responses[_srcversion_cmd("0x2000")] = _eval('"SRC123"')
    controller = Silent(responses=responses)
    engine = _engine_with_resolver(ModuleDebuginfo(Path("/x/ext4.ko"), "SRC123", None))
    for silent in ("-data-evaluate-expression", "add-symbol-file"):
        controller.silent = silent
        with pytest.raises(CategorizedError) as exc:
            _load(engine, _attachment(controller, tmp_path), "ext4")
        assert exc.value.details["code"] == "transport_stall"
        assert silent in str(exc.value.details["command"])
