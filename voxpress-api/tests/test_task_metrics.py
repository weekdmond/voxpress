from voxpress.task_metrics import asr_usage, llm_usage_from_dashscope, merge_usage


def test_llm_usage_from_dashscope_known_model() -> None:
    usage = llm_usage_from_dashscope(
        "qwen3.6-plus",
        {"prompt_tokens": 3500, "completion_tokens": 1500, "total_tokens": 5000},
    )
    assert usage["input_tokens"] == 3500
    assert usage["output_tokens"] == 1500
    assert usage["total_tokens"] == 5000
    assert usage["cost_cny"] == 0.0250


def test_llm_usage_from_dashscope_versioned_model() -> None:
    usage = llm_usage_from_dashscope(
        "qwen3.6-plus-2026-04-02",
        {"prompt_tokens": 3500, "completion_tokens": 1500, "total_tokens": 5000},
    )
    assert usage["input_tokens"] == 3500
    assert usage["output_tokens"] == 1500
    assert usage["total_tokens"] == 5000
    assert usage["cost_cny"] == 0.0250


def test_llm_usage_from_dashscope_unknown_model_pending() -> None:
    usage = llm_usage_from_dashscope(
        "unknown-model", {"prompt_tokens": 120, "completion_tokens": 30}
    )
    assert usage["input_tokens"] == 120
    assert usage["output_tokens"] == 30
    assert usage["total_tokens"] == 150
    assert usage["cost_pending"] is True


def test_asr_usage_uses_duration_seconds() -> None:
    usage = asr_usage("qwen3-asr-flash-filetrans", duration_sec=300)
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert usage["total_tokens"] == 0
    assert usage["cost_cny"] == 0.066


def test_merge_usage_sums_values() -> None:
    merged = merge_usage(
        {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "cost_cny": 0.1},
        {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60, "cost_cny": 0.02},
    )
    assert merged == {
        "input_tokens": 150,
        "output_tokens": 30,
        "total_tokens": 180,
        "cost_cny": 0.12,
        "cost_pending": False,
    }


def test_missing_prices_and_incomplete_usage_preserve_known_subtotals():
    for usage in [
        asr_usage("unknown", duration_sec=300),
        asr_usage("qwen3-asr-flash-filetrans", duration_sec=0),
        llm_usage_from_dashscope("qwen3.6-plus", {"total_tokens": 10}),
        llm_usage_from_dashscope("qwen3.6-plus", None),
    ]:
        merged = merge_usage(usage, {"cost_cny": 0.12})
        assert merged["cost_pending"] is True
        assert merged["cost_cny"] == 0.12


def test_audio_31_per_region_prices_do_not_fall_back_to_audio_seconds():
    from voxpress.config import AUDIO_31

    tokens = {"input_tokens": 714, "output_tokens": 199, "total_tokens": 913, "duration": 57}
    beijing = asr_usage(AUDIO_31, duration_sec=57, usage=tokens, region="cn-beijing")
    assert beijing["cost_cny"] == 0.0011085 and not beijing["cost_pending"]
    assert merge_usage(beijing, beijing)["cost_cny"] == 0.002217
    abroad = asr_usage(AUDIO_31, duration_sec=57, usage=tokens, region="ap-southeast-1")
    assert abroad["cost_cny"] == round((714 * 1.094 + 199 * 3.427) / 1e6, 9)
    assert asr_usage(AUDIO_31, duration_sec=57, usage=tokens)["cost_pending"]
    for incomplete in (
        None,
        {},
        {"input_tokens": 714},
        dict(tokens, total_tokens=2),
        dict(tokens, output_tokens=-1),
    ):
        result = asr_usage(AUDIO_31, duration_sec=57, usage=incomplete, region="cn-beijing")
        assert result["cost_pending"] and result["cost_cny"] == 0
