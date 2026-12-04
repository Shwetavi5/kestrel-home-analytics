import random
from statistics import mean

from orders_generator import per_period, poisson


def test_per_period_matches_daily_rate_for_one_day():
    assert abs(per_period(0.003, 1) - 0.003) < 1e-12


def test_per_period_is_consistent_across_tick_sizes():
    # 24 hourly ticks must give the same daily probability as one daily tick.
    hourly = per_period(0.003, 1 / 24)
    assert abs((1 - (1 - hourly) ** 24) - 0.003) < 1e-12


def test_poisson_mean_is_close_to_lambda():
    rng = random.Random(7)
    for lam in (0.35, 6.25, 125.0):
        draws = [poisson(lam, rng) for _ in range(20_000)]
        assert abs(mean(draws) - lam) / lam < 0.03
        assert min(draws) >= 0


def test_poisson_zero_rate():
    assert poisson(0, random.Random(1)) == 0
