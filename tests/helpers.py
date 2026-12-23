"""Shared assertions for the end-to-end tests."""

from __future__ import annotations

# `link_count_at_least_558` asserts the production link count and therefore
# cannot hold on a fixture of a dozen activities. It is a guard against the
# real join silently collapsing, so it stays in production rather than being
# weakened for tests — the fixtures simply acknowledge it as out of scope and
# `test_only_the_scale_guard_fails_on_a_small_fixture` pins that set so a
# genuinely broken check cannot hide behind this exemption.
SCALE_DEPENDENT = frozenset({"link_count_at_least_558"})


def failing_checks(results: list[dict]) -> set[str]:
    return {r["check"] for r in results if not r["passed"]}


def assert_invariants_hold(con, links) -> list[dict]:
    """
    Every invariant except the production-scale guard must pass.

    Returns the full result list so a caller can make further assertions.
    """
    results = links.check_invariants(con, strict=False)
    unexpected = failing_checks(results) - SCALE_DEPENDENT
    assert not unexpected, f"invariants failed unexpectedly: {sorted(unexpected)}"
    return results


def check_value(results: list[dict], name: str):
    for r in results:
        if r["check"] == name:
            return r["value"]
    raise AssertionError(f"no such check: {name}")
