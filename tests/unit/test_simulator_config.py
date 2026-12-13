"""The simulator's final balance-read deadline: scaled with the cards."""

import pytest
from simulator.cli import config_from_args, main
from simulator.config import MIN_FINAL_CHECK_SECONDS, Config


def test_small_runs_keep_the_old_20_second_deadline() -> None:
    assert Config().final_check_deadline == MIN_FINAL_CHECK_SECONDS == 20
    assert Config(cards=1_000).final_check_deadline == 20


def test_the_deadline_grows_with_the_cards() -> None:
    # 3,500 cards at about 300 reads a second needs about 12 s on an idle
    # box; 70 s leaves room for shedding. A fixed 20 s left cards unread.
    assert Config(cards=3_500).final_check_deadline == 70
    assert Config(cards=10_000).final_check_deadline == 200


def test_an_explicit_deadline_wins_either_way() -> None:
    assert Config(cards=10_000, final_check_seconds=5).final_check_deadline == 5
    assert Config(cards=10, final_check_seconds=90).final_check_deadline == 90


def test_the_flag_reaches_the_config() -> None:
    assert config_from_args([]).final_check_seconds is None
    assert config_from_args(["--final-check-seconds", "45"]).final_check_seconds == 45


@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_non_positive_deadline_exits_2(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--final-check-seconds", value])
    assert exc.value.code == 2
    assert "--final-check-seconds must be positive" in capsys.readouterr().err
