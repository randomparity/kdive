"""Tests for the local-libvirt fault-injection inspector (ADR-0825, ADR-0822)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.debug import fault_inject as mod
from kdive.providers.local_libvirt.debug.fault_inject import (
    LocalLibvirtFaultInjection,
    parse_helper_state,
)
from kdive.providers.local_libvirt.debug.live_introspect import _live_ssh_argv
from kdive.providers.ports.fault_injection import (
    ARMING_BOUNDS,
    FAULT_KNOB_PARAMETERS,
    FAULT_PARAMETER_BOUNDS,
    READ_WORST_CASE_SECONDS,
    FaultKnobState,
)
from kdive.providers.ports.lifecycle import TransportHandleData
from kdive.security.secrets.secret_registry import SecretRegistry

_HANDLE = TransportHandleData(kind="ssh", host="127.0.0.1", port=2222).encode()
_HELPER = Path(__file__).parents[3] / "deploy/remote-libvirt-guest-helpers/kdive-faultinject"


def _knob(names: tuple[str, ...], **override: object) -> dict[str, object]:
    return {"present": True, **{name: 0 for name in names}, **override}


def _reply(**knobs: object) -> str:
    base: dict[str, object] = {
        "failslab": _knob(FAULT_KNOB_PARAMETERS["failslab"]),
        "fail_page_alloc": _knob(FAULT_KNOB_PARAMETERS["fail_page_alloc"]),
    }
    return json.dumps({"knobs": {**base, **knobs}})


def _inspector(
    exit_status: int,
    stdout: str | bytes,
    registry: SecretRegistry | None = None,
    argv: list[list[str]] | None = None,
):
    raw = stdout.encode() if isinstance(stdout, str) else stdout

    def run(handle: str, key: str, args: list[str]) -> tuple[int, bytes]:
        if argv is not None:
            argv.append(args)
        return exit_status, raw

    return LocalLibvirtFaultInjection(secret_registry=registry or SecretRegistry(), run_helper=run)


def _error(inspector: LocalLibvirtFaultInjection) -> CategorizedError:
    with pytest.raises(CategorizedError) as caught:
        inspector.read_state(transport_handle=_HANDLE, key_path="/k")
    return caught.value


def test_read_state_returns_validated_integers_for_both_knobs() -> None:
    state = _inspector(0, _reply()).read_state(transport_handle=_HANDLE, key_path="/k")
    assert set(state) == {"failslab", "fail_page_alloc"}
    assert state["failslab"].present is True
    assert state["fail_page_alloc"].parameters["min-order"] == 0


def test_one_absent_knob_is_a_successful_read() -> None:
    state = parse_helper_state(_reply(fail_page_alloc={"present": False}))
    assert state["fail_page_alloc"] == FaultKnobState(present=False, parameters={})
    assert state["failslab"].present is True


def test_every_knob_absent_is_fault_injection_unsupported() -> None:
    reply = _reply(failslab={"present": False}, fail_page_alloc={"present": False})
    err = _error(_inspector(0, reply))
    assert err.category is ErrorCategory.CONFIGURATION_ERROR
    assert err.details["reason"] == "fault_injection_unsupported"
    assert "CONFIG_FAULT_INJECTION" in str(err)


@pytest.mark.parametrize(
    ("exit_status", "reason"),
    [
        (3, "debugfs_not_mounted"),
        (4, "fault_injection_unsupported"),
        (127, "helper_not_installed"),
    ],
)
def test_helper_exit_maps_to_a_configuration_error(exit_status: int, reason: str) -> None:
    err = _error(_inspector(exit_status, ""))
    assert err.category is ErrorCategory.CONFIGURATION_ERROR
    assert err.details["reason"] == reason


@pytest.mark.parametrize("exit_status", [1, 2, 5, 126])
def test_other_exit_is_an_infrastructure_failure_without_guest_text(exit_status: int) -> None:
    err = _error(_inspector(exit_status, "secret-guest-text"))
    assert err.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert err.details == {"reason": "helper_failed", "exit_status": exit_status}
    assert "secret-guest-text" not in str(err)


def test_reply_over_the_cap_is_refused_not_truncated() -> None:
    err = _error(_inspector(0, b"x" * 4097))
    assert err.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert err.details["reason"] == "helper_output_too_large"


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        "[]",
        json.dumps({"knobs": {"failslab": {"present": False}}}),
        json.dumps({"knobs": {}, "extra": 1}),
        _reply(failslab=_knob(FAULT_KNOB_PARAMETERS["failslab"], probability=True)),
        _reply(failslab={"present": True, "probability": 1}),
        _reply(failslab={**_knob(FAULT_KNOB_PARAMETERS["failslab"]), "task-filter": 1}),
        _reply(failslab={"present": False, "probability": 1}),
        _reply(failslab=_knob(FAULT_KNOB_PARAMETERS["failslab"], probability="1")),
    ],
)
def test_invalid_reply_shape_is_an_infrastructure_failure(reply: str) -> None:
    err = _error(_inspector(0, reply))
    assert err.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert err.details["reason"] == "helper_output_invalid"


def test_registered_secret_in_the_reply_is_redacted_before_parsing() -> None:
    registry = SecretRegistry()
    registry.register("0", scope=None)
    err = _error(_inspector(0, _reply(), registry))
    assert err.details["reason"] == "helper_output_invalid"


@pytest.mark.parametrize(
    ("probability", "times", "armed"),
    [(0, 1, False), (5, 0, False), (5, 1, True), (5, -1, True)],
)
def test_armed_requires_probability_and_nonzero_times(
    probability: int, times: int, armed: bool
) -> None:
    state = FaultKnobState(present=True, parameters={"probability": probability, "times": times})
    assert state.armed is armed
    assert FaultKnobState(present=False, parameters={}).armed is False


def test_knob_parameter_table_matches_the_helper_text() -> None:
    text = _HELPER.read_text(encoding="utf-8")
    for knob, names in FAULT_KNOB_PARAMETERS.items():
        match = re.search(rf'{knob}\) echo "([^"]+)"', text)
        assert match is not None, knob
        assert tuple(match.group(1).split()) == names


def test_argv_runs_the_helper_with_the_fixed_read_argument() -> None:
    argv = _live_ssh_argv(
        _HANDLE, SecretRegistry(), ["read"], "/k", program="/usr/local/sbin/kdive-faultinject"
    )
    assert argv[-3:] == ["--", "/usr/local/sbin/kdive-faultinject", "read"]
    assert mod._HELPER == "/usr/local/sbin/kdive-faultinject"


def test_argv_refuses_a_non_loopback_handle() -> None:
    handle = TransportHandleData(kind="ssh", host="10.0.0.5", port=22).encode()
    with pytest.raises(CategorizedError) as caught:
        _live_ssh_argv(handle, SecretRegistry(), ["read"], "/k", program=mod._HELPER)
    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_worst_case_call_time_matches_the_documented_figure() -> None:
    assert mod._SSH_TIMEOUT_S + mod._SSH_RETRY.deadline_s == READ_WORST_CASE_SECONDS


def _single(knob: str, **override: object) -> str:
    return json.dumps({"knobs": {knob: _knob(FAULT_KNOB_PARAMETERS[knob], **override)}})


def test_bounds_table_matches_the_helper_text() -> None:
    text = _HELPER.read_text(encoding="utf-8")
    for name, (low, high) in FAULT_PARAMETER_BOUNDS.items():
        match = re.search(rf"\b{name}\) echo \"(-?\d+) (\d+) -?\d+\"", text)
        assert match is not None, name
        assert (int(match.group(1)), int(match.group(2))) == (low, high)


def test_set_knob_sends_a_fixed_argv_in_table_order() -> None:
    argv: list[list[str]] = []
    reply = _single("fail_page_alloc", probability=5, times=3, **{"min-order": 2})
    state = _inspector(0, reply, argv=argv).set_knob(
        transport_handle=_HANDLE,
        key_path="/k",
        knob="fail_page_alloc",
        parameters={"min-order": 2, "times": 3, "probability": 5},
    )
    assert argv == [["set", "fail_page_alloc", "probability=5", "times=3", "min-order=2"]]
    assert set(state) == {"fail_page_alloc"}
    assert state["fail_page_alloc"].parameters["times"] == 3


@pytest.mark.parametrize(
    ("knob", "parameters", "reason"),
    [
        ("slab", {"probability": 1, "times": 1}, "unknown_knob"),
        ("failslab", {"probability": 1, "times": -1}, "parameter_out_of_range"),
        ("failslab", {"probability": 1, "times": 0}, "parameter_out_of_range"),
        ("failslab", {"probability": 1, "times": 1_000_001}, "parameter_out_of_range"),
        ("failslab", {"probability": 0, "times": 1}, "parameter_out_of_range"),
        ("failslab", {"probability": 101, "times": 1}, "parameter_out_of_range"),
        ("failslab", {"probability": 1, "times": 1, "interval": 0}, "parameter_out_of_range"),
        ("failslab", {"probability": 1, "times": 1, "space": 2**30 + 1}, "parameter_out_of_range"),
        ("failslab", {"probability": 1, "times": 1, "verbose": 3}, "parameter_out_of_range"),
        ("failslab", {"probability": 1, "times": 1, "min-order": 1}, "parameter_not_applicable"),
        (
            "fail_page_alloc",
            {"probability": 1, "times": 1, "min-order": 11},
            "parameter_out_of_range",
        ),
        ("failslab", {"probability": 1}, "parameter_out_of_range"),
        ("failslab", {"times": 1}, "parameter_out_of_range"),
        ("failslab", {"probability": True, "times": 1}, "parameter_out_of_range"),
    ],
)
def test_set_knob_rejects_before_the_helper_runs(
    knob: str, parameters: dict[str, int], reason: str
) -> None:
    argv: list[list[str]] = []
    with pytest.raises(CategorizedError) as caught:
        _inspector(0, "", argv=argv).set_knob(
            transport_handle=_HANDLE, key_path="/k", knob=knob, parameters=parameters
        )
    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert caught.value.details["reason"] == reason
    assert argv == []


def test_arming_bounds_accept_each_edge() -> None:
    for name, (low, high) in ARMING_BOUNDS.items():
        knob = "fail_page_alloc"
        for value in (low, high):
            base = {"probability": 1, "times": 1} | {name: value}
            _inspector(0, _single(knob), argv=[]).set_knob(
                transport_handle=_HANDLE, key_path="/k", knob=knob, parameters=base
            )


def test_set_of_a_knob_the_kernel_lacks_is_knob_absent() -> None:
    with pytest.raises(CategorizedError) as caught:
        _inspector(4, "").set_knob(
            transport_handle=_HANDLE,
            key_path="/k",
            knob="failslab",
            parameters={"probability": 1, "times": 1},
        )
    assert caught.value.details["reason"] == "knob_absent"
    assert "CONFIG_FAILSLAB" in str(caught.value)


def test_reset_one_knob_and_all_knobs_send_the_expected_argv() -> None:
    argv: list[list[str]] = []
    one = _inspector(0, _single("failslab"), argv=argv).reset(
        transport_handle=_HANDLE, key_path="/k", knob="failslab"
    )
    every = _inspector(0, _reply(), argv=argv).reset(
        transport_handle=_HANDLE, key_path="/k", knob=None
    )
    assert argv == [["reset", "failslab"], ["reset"]]
    assert set(one) == {"failslab"} and set(every) == {"failslab", "fail_page_alloc"}


def test_reset_rejects_an_unknown_knob_before_the_helper_runs() -> None:
    argv: list[list[str]] = []
    with pytest.raises(CategorizedError) as caught:
        _inspector(0, "", argv=argv).reset(transport_handle=_HANDLE, key_path="/k", knob="../x")
    assert caught.value.details["reason"] == "unknown_knob"
    assert argv == []


def test_reset_of_every_absent_knob_is_fault_injection_unsupported() -> None:
    reply = _reply(failslab={"present": False}, fail_page_alloc={"present": False})
    with pytest.raises(CategorizedError) as caught:
        _inspector(0, reply).reset(transport_handle=_HANDLE, key_path="/k", knob=None)
    assert caught.value.details["reason"] == "fault_injection_unsupported"


def test_a_reply_for_the_wrong_knob_is_invalid() -> None:
    with pytest.raises(CategorizedError) as caught:
        _inspector(0, _single("fail_page_alloc")).reset(
            transport_handle=_HANDLE, key_path="/k", knob="failslab"
        )
    assert caught.value.details["reason"] == "helper_output_invalid"


def test_fault_helper_charges_stderr_to_capture_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    argv = [sys.executable, "-c", "import os; os.write(2, b'four')"]
    monkeypatch.setattr(mod, "_live_ssh_argv", lambda *args, **kwargs: argv)
    monkeypatch.setattr(mod, "REPLY_BYTE_CAP", 3)
    with pytest.raises(CategorizedError) as info:
        mod._real_run_helper(_HANDLE, "/unused", SecretRegistry(), ["read"])
    assert info.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert info.value.details == {"reason": "helper_output_too_large", "max_output_bytes": 3}
