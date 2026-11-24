"""Device-dump verification: bit-level comparison, ordering, OOM, O(1) space."""

from __future__ import annotations

import tracemalloc

import pytest

from memdry.memory import check_tensor_dump, execute_plan, f32_hex
from memdry.model import ValidationError, parse_plan


def run(payload: dict) -> dict:
    return execute_plan(parse_plan(payload))


def bits_of(values: list[float]) -> str:
    return " ".join(f32_hex(value) for value in values)


def base_payload(**overrides) -> dict:
    payload = {
        "capacity": "16",
        "inputs": "x: 1, -2, 3, -4",
        "ops": "v = slice(x, 1, 4)\nr = relu(v)",
        "outputs": "r",
    }
    payload.update(overrides)
    return payload


def test_all_matching_dumps_report_match_in_op_order():
    payload = base_payload(
        dumps="v: c0000000 40400000 c0800000\nr: 00000000 40400000 00000000"
    )
    result = run(payload)
    report = result["diff_check"]
    assert report is not None
    assert report["verdict"] == "match"
    assert report["first_diff"] is None
    assert [item["name"] for item in report["results"]] == ["v", "r"]
    assert report["specified"] == 2
    assert report["checked"] == 2
    assert report["matched"] == 2
    assert report["mismatched"] == 0
    assert report["not_executed"] == 0
    assert all(item["status"] == "match" for item in report["results"])


def test_match_requires_every_specified_result_checked_and_equal():
    # No dumps at all -> no diff_check block; an empty dump field cannot
    # produce a "consistent" verdict.
    result = run(base_payload())
    assert result["diff_check"] is None


def test_first_bit_difference_reports_name_index_and_both_patterns():
    payload = base_payload(
        dumps="v: c0000000 40400000 c0800000\nr: 00000000 40400001 00000000"
    )
    result = run(payload)
    report = result["diff_check"]
    assert report["verdict"] == "mismatch"
    first = report["first_diff"]
    assert first == {
        "name": "r",
        "step": 3,
        "index": 1,
        "simulated": "40400000",
        "device": "40400001",
        "simulated_value": "3",
        "device_value": "3.0000002",
    }
    statuses = {item["name"]: item for item in report["results"]}
    assert statuses["v"]["status"] == "match"
    assert statuses["r"]["status"] == "mismatch"
    assert statuses["r"]["first_diff"]["index"] == 1


def test_first_difference_follows_op_execution_order_across_results():
    # Both results differ; the earlier op (v, step 2) wins as the first spot.
    payload = base_payload(
        dumps="v: c0000001 40400000 c0800000\nr: 00000000 40400001 00000000"
    )
    result = run(payload)
    assert result["diff_check"]["first_diff"]["name"] == "v"
    assert result["diff_check"]["first_diff"]["step"] == 2
    assert result["diff_check"]["first_diff"]["index"] == 0


def test_immediately_reclaimed_slice_is_still_checked():
    # v is consumed by relu and never kept; its storage is released at step 3,
    # but the dump check at step 2 already recorded the verdict.
    payload = base_payload(
        dumps="v: c0000000 40400000 c0800000\nr: 00000000 40400000 00000000"
    )
    result = run(payload)
    slice_step, relu_step = result["steps"][1], result["steps"][2]
    assert slice_step["diff"]["name"] == "v"
    assert slice_step["diff"]["status"] == "match"
    # The view is gone by the end of the relu step.
    assert any(freed["name"] == "v" for freed in relu_step["freed"])
    assert result["diff_check"]["results"][0]["status"] == "match"


def test_out_of_space_keeps_earlier_conclusions_and_marks_rest_not_executed():
    payload = {
        "capacity": "14",
        "inputs": "a: 1, 2, 3, 4\nb: 10, 20, 30, 40",
        "ops": "p = relu(a)\nc = add(a, b)",
        "outputs": "p, c",
        # p is produced and checked; c never gets produced (add needs 4,
        # only 2 elements free) and must be reported as not executed.
        "dumps": (
            "p: " + bits_of([1.0, 2.0, 3.0, 4.0]) + "\n"
            "c: " + bits_of([11.0, 22.0, 33.0, 44.0])
        ),
    }
    result = run(payload)
    assert result["ok"] is False
    report = result["diff_check"]
    assert report["verdict"] == "incomplete"
    assert report["first_diff"] is None
    by_name = {item["name"]: item for item in report["results"]}
    assert by_name["p"]["status"] == "match"
    assert by_name["p"]["step"] == 3
    assert by_name["c"]["status"] == "not_executed"
    assert by_name["c"]["step"] is None
    assert report["checked"] == 1
    assert report["not_executed"] == 1


def test_mismatch_before_out_of_space_is_still_reported():
    payload = {
        "capacity": "14",
        "inputs": "a: 1, 2, 3, 4\nb: 10, 20, 30, 40",
        "ops": "p = relu(a)\nc = add(a, b)",
        "outputs": "p, c",
        "dumps": (
            "p: 00000001 40000000 40400000 40800000\n"  # first word wrong
            "c: " + bits_of([11.0, 22.0, 33.0, 44.0])
        ),
    }
    result = run(payload)
    assert result["ok"] is False
    report = result["diff_check"]
    assert report["verdict"] == "mismatch"
    assert report["first_diff"]["name"] == "p"
    assert report["first_diff"]["index"] == 0
    assert report["not_executed"] == 1


def test_dump_does_not_change_buffer_behaviour():
    plain = run(base_payload())
    checked = run(
        base_payload(
            dumps="v: c0000000 40400000 c0800000\nr: 00000000 40400000 00000000"
        )
    )
    # diff_check and the per-step diff marker are the only new surface.
    assert plain["diff_check"] is None
    assert checked["diff_check"]["verdict"] == "match"
    plain_steps = [
        {key: value for key, value in step.items() if key != "diff"}
        for step in plain["steps"]
    ]
    checked_steps = [
        {key: value for key, value in step.items() if key != "diff"}
        for step in checked["steps"]
    ]
    assert checked_steps == plain_steps
    for key in ("peak", "final_occupancy", "stats", "layout", "outputs"):
        assert checked[key] == plain[key]


def test_dump_validation_rejects_bad_hex_and_wrong_length_and_unknown_name():
    with pytest.raises(ValidationError) as info:
        parse_plan(base_payload(dumps="r: 00000000 40400000 nope"))
    assert any("8 位十六进制" in msg for msg in info.value.messages)

    with pytest.raises(ValidationError) as info:
        parse_plan(base_payload(dumps="r: 00000000 40400000"))
    assert any("元素数" in msg and "不一致" in msg for msg in info.value.messages)

    with pytest.raises(ValidationError) as info:
        parse_plan(base_payload(dumps="x: 3f800000 40000000 40400000 40800000"))
    assert any("不是算子结果名" in msg for msg in info.value.messages)

    with pytest.raises(ValidationError) as info:
        parse_plan(
            base_payload(
                dumps=(
                    "r: 00000000 40400000 00000000\n"
                    "r: 00000000 40400000 00000000"
                )
            )
        )
    assert any("重复" in msg for msg in info.value.messages)


def test_hex_dump_accepts_uppercase_and_matches_case_insensitively():
    payload = base_payload(
        dumps="v: C0000000 40400000 C0800000\nr: 00000000 40400000 00000000"
    )
    result = run(payload)
    assert result["diff_check"]["verdict"] == "match"


def test_negative_zero_and_nan_patterns_are_compared_bitwise():
    # relu of negative values yields +0.0 (00000000); a dump carrying -0.0
    # (80000000) differs only in the sign bit and must be flagged.
    payload = {
        "capacity": "8",
        "inputs": "x: -1, -2",
        "ops": "r = relu(x)",
        "outputs": "r",
        # element 0 wrong (-0 instead of +0); element 1 matches the simulated
        # +0 to isolate the sign-bit divergence.
        "dumps": "r: 80000000 00000000",
    }
    result = run(payload)
    first = result["diff_check"]["first_diff"]
    assert first["name"] == "r"
    assert first["index"] == 0
    assert first["simulated"] == "00000000"
    assert first["device"] == "80000000"


def test_check_tensor_dump_helper_is_constant_space_across_lengths():
    from array import array

    def make(length: int):
        buf = array("f", [float(i) for i in range(length)])
        words = memoryview(buf).cast("B").cast("I")
        bits = tuple(f32_hex(float(i)) for i in range(length))
        return words, bits, buf

    small_words, small_bits, small_buf = make(64)
    big_words, big_bits, big_buf = make(64 * 1024)
    try:
        tracemalloc.start()
        tracemalloc.reset_peak()
        assert check_tensor_dump(small_words, small_bits) is None
        small_peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.reset_peak()
        assert check_tensor_dump(big_words, big_bits) is None
        big_peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        # A 1024x longer tensor must not require proportionally more scratch.
        assert big_peak <= small_peak + 256

        # And a mismatch still points at the first differing element.
        wrong = list(big_bits)
        wrong[1000] = "00000000"
        mismatch = check_tensor_dump(big_words, tuple(wrong))
        assert mismatch["index"] == 1000
        assert mismatch["device"] == "00000000"
    finally:
        small_words.release()
        big_words.release()


def test_add_result_dump_matches_bit_patterns_end_to_end():
    payload = {
        "capacity": "12",
        "inputs": "a: 1, 2, 3\nb: 10, 20, 30",
        "ops": "s = add(a, b)",
        "outputs": "s",
        "dumps": "s: " + bits_of([11.0, 22.0, 33.0]),
    }
    result = run(payload)
    assert result["ok"]
    assert result["diff_check"]["verdict"] == "match"
