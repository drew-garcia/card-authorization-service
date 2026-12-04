"""The simulator's plan: seeded, at the asked rate, with the asked mix."""

import itertools
from collections import Counter

import pytest
from simulator.config import Config
from simulator.plan import Arrival, Planner, Swipe


def _plan(config: Config, seed: int = 7) -> tuple[Planner, list[Arrival]]:
    planner = Planner(config, run_id="abcd1234", seed=seed)
    cards = planner.cards()
    return planner, list(planner.arrivals(cards))


def _swipes(arrivals: list[Arrival]) -> list[Swipe]:
    return [s for a in arrivals for s in a.swipes]


# Big enough that shares settle close to their targets.
LARGE = Config(cards=100, rate=1_000, seconds=20)


def test_same_seed_gives_the_same_plan() -> None:
    a = Planner(LARGE, "abcd1234", seed=1)
    b = Planner(LARGE, "abcd1234", seed=1)
    assert a.cards() == b.cards()
    assert list(a.arrivals(a.cards())) == list(b.arrivals(b.cards()))


def test_a_different_seed_gives_a_different_plan() -> None:
    _, one = _plan(LARGE, seed=1)
    _, two = _plan(LARGE, seed=2)
    assert one != two


def test_ten_percent_of_cards_are_hot() -> None:
    planner = Planner(Config(cards=100), "abcd1234", seed=3)
    assert sum(c.hot for c in planner.cards()) == 10


def test_a_small_run_still_has_a_hot_card() -> None:
    """5 cards * 10% rounds to 0; bursts would silently never happen."""
    planner = Planner(Config(cards=5), "abcd1234", seed=3)
    assert sum(c.hot for c in planner.cards()) == 1


def test_no_hot_cards_when_bursts_are_off() -> None:
    planner = Planner(Config(cards=5, burst_chance=0), "abcd1234", seed=3)
    assert sum(c.hot for c in planner.cards()) == 0


def test_balances_are_whole_cents_in_range() -> None:
    config = Config(cards=200)
    for card in Planner(config, "abcd1234", seed=3).cards():
        assert type(card.initial_balance_cents) is int
        assert (
            config.balance_min_cents
            <= card.initial_balance_cents
            <= config.balance_max_cents
        )


def test_the_offered_rate_matches_the_asked_rate() -> None:
    """Bursts use up their share of time, so the average stays at `rate`."""
    _, arrivals = _plan(LARGE)
    swipes = len(_swipes(arrivals))
    expected = LARGE.rate * LARGE.seconds
    # The last arrival can overshoot by at most one burst.
    assert expected <= swipes <= expected + LARGE.burst_max
    assert all(a.due < LARGE.seconds for a in arrivals)


def test_due_times_advance_by_swipes_over_rate() -> None:
    _, arrivals = _plan(LARGE)
    for prev, nxt in itertools.pairwise(arrivals):
        assert nxt.due == pytest.approx(prev.due + len(prev.swipes) / LARGE.rate)


def test_bursts_hit_one_hot_card_with_a_size_in_range() -> None:
    planner = Planner(LARGE, "abcd1234", seed=5)
    cards = planner.cards()
    bursts = [a for a in planner.arrivals(cards) if len(a.swipes) > 1]
    assert bursts, "no bursts were planned"
    for burst in bursts:
        card_indexes = {s.card_index for s in burst.swipes}
        assert len(card_indexes) == 1
        assert cards[card_indexes.pop()].hot
        assert LARGE.burst_min <= len(burst.swipes) <= LARGE.burst_max


def test_about_five_percent_of_swipes_are_sent_twice() -> None:
    swipes = _swipes(_plan(LARGE)[1])
    share = sum(s.duplicate is not None for s in swipes) / len(swipes)
    assert 0.04 < share < 0.06
    kinds = Counter(
        "concurrent" if s.duplicate == "concurrent" else "later"
        for s in swipes
        if s.duplicate is not None
    )
    assert kinds["concurrent"] > 0 and kinds["later"] > 0
    for s in swipes:
        if isinstance(s.duplicate, float):
            assert 0.05 <= s.duplicate <= 0.5


def test_network_ids_are_unique_and_fit_the_api_limit() -> None:
    _, arrivals = _plan(LARGE)
    ids: list[str] = []
    for s in _swipes(arrivals):
        ids.append(s.network_request_id)
        for maybe in (
            s.settlement.network_capture_id,
            s.settlement.network_reversal_id,
        ):
            if maybe is not None:
                ids.append(maybe)
    assert len(ids) == len(set(ids))
    assert all(len(i) <= 64 and i.startswith("sim-abcd1234-") for i in ids)


def test_amounts_are_whole_cents_from_1_to_150_dollars() -> None:
    for s in _swipes(_plan(LARGE)[1]):
        assert type(s.amount_cents) is int
        assert 100 <= s.amount_cents <= 15_000


def test_settlement_mix_and_capture_amounts() -> None:
    swipes = _swipes(_plan(LARGE)[1])
    kinds = Counter(s.settlement.kind for s in swipes)
    n = len(swipes)
    assert 0.62 < kinds["capture"] / n < 0.68
    assert 0.18 < kinds["reversal"] / n < 0.22
    assert 0.01 < kinds["race"] / n < 0.03
    assert 0.10 < kinds["none"] / n < 0.16

    partial = 0
    for s in swipes:
        plan = s.settlement
        assert LARGE.settle_delay_min <= plan.delay <= LARGE.settle_delay_max
        if plan.kind in ("capture", "race"):
            assert plan.capture_cents is not None
            assert 1 <= plan.capture_cents <= s.amount_cents
            partial += plan.capture_cents < s.amount_cents
        if plan.kind == "race":
            # A full capture racing a reversal, and never sent twice: the
            # race is the thing being tested.
            assert plan.capture_cents == s.amount_cents
            assert plan.capture_duplicate is None and plan.reversal_duplicate is None
    captures = kinds["capture"]
    assert 0.28 < partial / captures < 0.38


@pytest.mark.parametrize(
    "overrides",
    [
        {"cards": 0},
        {"rate": 0},
        {"seconds": -1},
        {"timeout": 0},
        {"max_attempts": 0},
        {"duplicate_rate": 1.5},
        {"burst_min": 10, "burst_max": 5},
        {"settle_delay_min": 5, "settle_delay_max": 1},
        {"capture_share": 0.9, "reversal_share": 0.2},
        {"max_in_flight": 0},
    ],
)
def test_config_rejects_meaningless_settings(overrides: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        Config(**overrides)  # pyright: ignore[reportArgumentType]
