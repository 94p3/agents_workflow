"""Self-contained Hypothesis property-based tests for core agent tooling in ~/.agents."""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

from hypothesis import given, settings, strategies as st

AGENTS_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENTS_ROOT / "skills"))
sys.path.insert(0, str(AGENTS_ROOT / "skills/kimi-review/scripts"))
sys.path.insert(0, str(AGENTS_ROOT / "scripts"))

import _review_common as common  # noqa: E402
import kimi_usage  # noqa: E402
import mutation_check as mc  # noqa: E402


def _load_harness() -> Any:
    spec = importlib.util.spec_from_file_location("_test_harness_mod", AGENTS_ROOT / "harness/harness.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


harness_mod: Any = _load_harness()


@given(st.binary(min_size=1, max_size=64), st.integers(min_value=1, max_value=2048))
@settings(max_examples=30)
def test_load_packet_always_rejects_oversized_raw_bytes(chunk: bytes, extra: int) -> None:
    target_len = common.MAX_PACKET_BYTES + extra
    payload = (chunk * ((target_len // len(chunk)) + 1))[:target_len]
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "p.md"
        p.write_bytes(payload)
        try:
            common.load_packet(p)
        except SystemExit:
            return
        raise AssertionError("Oversized packet was unexpectedly accepted")


@given(st.text(min_size=1, max_size=500).filter(lambda s: bool(s.strip())))
@settings(max_examples=40)
def test_wrap_packet_uses_unique_nonce_delimiters_and_preserves_content(packet: str) -> None:
    w1 = common.wrap_packet("PRE\n", packet)
    w2 = common.wrap_packet("PRE\n", packet)
    m1 = re.search(r"<(review_packet_[0-9a-f]{12})>", w1)
    m2 = re.search(r"<(review_packet_[0-9a-f]{12})>", w2)
    assert m1 is not None and m2 is not None
    assert m1.group(1) != m2.group(1)
    assert f"</{m1.group(1)}>" in w1
    assert packet in w1


@given(
    st.dictionaries(
        keys=st.text(min_size=1, max_size=16),
        values=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=5,
    )
)
@settings(max_examples=40)
def test_quota_windows_valid_ratios_always_map_to_0_100(ratios: dict[str, float]) -> None:
    envelope = {
        "code": 0,
        "data": {"kind": "ok", "quota": {"usages": {k: {"usedRatio": v, "resetAt": None} for k, v in ratios.items()}}},
    }
    parsed = kimi_usage.quota_windows(envelope)
    assert set(parsed.keys()) == set(ratios.keys())
    for k, v in ratios.items():
        assert math.isclose(parsed[k]["used_percent"], v * 100.0, rel_tol=1e-9, abs_tol=1e-12)


@given(st.one_of(st.floats(max_value=-1e-9), st.floats(min_value=1.000001), st.just(float("nan")), st.just(float("inf")), st.booleans(), st.text()))
@settings(max_examples=40)
def test_quota_windows_rejects_any_invalid_ratio(bad_ratio: object) -> None:
    envelope = {"code": 0, "data": {"kind": "ok", "quota": {"usages": {"limit5h": {"usedRatio": bad_ratio}}}}}
    try:
        kimi_usage.quota_windows(envelope)
    except ValueError:
        return
    raise AssertionError(f"Invalid ratio {bad_ratio!r} was accepted")


@given(
    st.lists(st.integers(min_value=0, max_value=8), min_size=1, max_size=6),
    st.integers(min_value=1, max_value=20),
)
@settings(max_examples=40)
def test_round_robin_selection_never_exceeds_limit_and_covers_all_nonempty_buckets(sizes: list[int], limit: int) -> None:
    buckets = [
        [mc.Mutant(f"f{i}.py", j + 1, "op", f"x={j}\n") for j in range(sz)]
        for i, sz in enumerate(sizes)
    ]
    selected = mc.select_round_robin(buckets, limit)
    total_available = sum(sizes)
    assert len(selected) == min(total_available, limit)
    nonempty = sum(1 for sz in sizes if sz > 0)
    covered_files = len({m.rel_path for m in selected})
    assert covered_files == min(nonempty, limit)



@given(
    st.sampled_from(["T0", "T1", "T2", "т0", "т1", "т2"]),
    st.sampled_from(["T0", "T1", "T2", "т0", "т1", "т2"]),
    st.text(alphabet="abcde абвгд 01234 :,.-/", min_size=0, max_size=25),
)
@settings(max_examples=40)
def test_owner_tier_parser_never_locks_conflicting_tier_tokens(tok1: str, tok2: str, mid: str) -> None:
    if harness_mod.normalize_tier_token(tok1) == harness_mod.normalize_tier_token(tok2):
        return
    assert harness_mod.parse_owner_tier_directive(f"{tok1} {mid} {tok2}") is None


@given(
    st.sampled_from(["BLOCK", "CONCERNS", "CLEAN"]),
    st.sampled_from(["", "**", "### ", "• **Вердикт: ", "Verdict: **"]),
)
@settings(max_examples=30)
def test_parse_verdict_extracts_all_canonical_verdicts_through_markdown(verdict: str, prefix: str) -> None:
    suffix = "**" if "**" in prefix else ""
    text = f"\n{prefix}{verdict}{suffix}\nDetails here.\n"
    assert common.parse_verdict(text) == verdict


@given(st.sampled_from(["BLOCK", "CONCERNS", "CLEAN"]))
@settings(max_examples=10)
def test_parse_verdict_ignores_blockquotes_and_stops_at_unknown(verdict: str) -> None:
    assert common.parse_verdict(f"> {verdict}\n") == "UNKNOWN"
    assert common.parse_verdict(f"UNKNOWN\n> {verdict}\n") == "UNKNOWN"


@given(
    st.sampled_from(["BLOCK", "CONCERNS", "CLEAN"]),
    st.lists(st.text(alphabet="abcde абвгд 01234 :,.-/", min_size=5, max_size=40), min_size=5, max_size=8),
)
@settings(max_examples=30)
def test_parse_verdict_extracts_trailing_verdict_after_evidence(verdict: str, body: list[str]) -> None:
    text = "\n".join(f"- {line}" for line in body) + f"\n\nVERDICT: {verdict}\n"
    assert common.parse_verdict(text) == verdict


@given(
    st.sampled_from(["BLOCK", "CONCERNS", "CLEAN"]),
    st.sampled_from(["BLOCK", "CONCERNS", "CLEAN"]),
)
@settings(max_examples=20)
def test_parse_verdict_fails_closed_on_contradicting_open_and_close(v1: str, v2: str) -> None:
    if v1 == v2:
        return
    text = f"{v1}\n1. Evidence line one.\n2. Evidence line two.\n3. Scope note.\nVERDICT: {v2}\n"
    expected = "BLOCK" if "BLOCK" in (v1, v2) else "UNKNOWN"
    assert common.parse_verdict(text) == expected
