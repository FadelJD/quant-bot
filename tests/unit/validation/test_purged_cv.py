"""Purged k-fold with embargo (spec section 10, method 2), on constructed cases."""

from __future__ import annotations

import inspect

import numpy as np
import pytest

from kestrel.validation.purged_cv import purged_kfold


def as_lists(folds: list[tuple[np.ndarray, np.ndarray]]) -> list[tuple[list[int], list[int]]]:
    return [(train.tolist(), test.tolist()) for train, test in folds]


def test_constructed_case_purges_and_embargoes_by_hand() -> None:
    # 20 samples, 4 folds of 5, labels look 2 bars ahead, embargo defaults to the horizon (2).
    folds = as_lists(purged_kfold(20, 4, label_horizon=2))
    assert folds == [
        # Test 0..4: the embargo drops 5, 6.
        (list(range(7, 20)), [0, 1, 2, 3, 4]),
        # Test 5..9: purge 3, 4 (labels reach 5 and 6), embargo 10, 11.
        ([0, 1, 2, *range(12, 20)], [5, 6, 7, 8, 9]),
        # Test 10..14: purge 8, 9, embargo 15, 16.
        ([0, 1, 2, 3, 4, 5, 6, 7, 17, 18, 19], [10, 11, 12, 13, 14]),
        # Test 15..19: purge 13, 14; nothing after the last fold.
        (list(range(13)), [15, 16, 17, 18, 19]),
    ]


def test_explicit_embargo_differs_from_the_horizon() -> None:
    folds = as_lists(purged_kfold(20, 4, label_horizon=2, embargo=0))
    assert folds[0] == (list(range(5, 20)), [0, 1, 2, 3, 4])
    assert folds[1] == ([0, 1, 2, *range(10, 20)], [5, 6, 7, 8, 9])
    wide = as_lists(purged_kfold(20, 4, label_horizon=1, embargo=4))
    assert wide[1] == ([0, 1, 2, 3, *range(14, 20)], [5, 6, 7, 8, 9])


def test_zero_horizon_and_zero_embargo_is_plain_contiguous_k_fold() -> None:
    folds = purged_kfold(9, 3, label_horizon=0)
    for train, test in folds:
        assert sorted([*train.tolist(), *test.tolist()]) == list(range(9))
        assert not set(train.tolist()) & set(test.tolist())


@pytest.mark.parametrize(("n", "k", "h"), [(100, 5, 5), (101, 4, 3), (37, 6, 0), (12, 12, 1)])
def test_matches_the_brute_force_definition(n: int, k: int, h: int) -> None:
    folds = purged_kfold(n, k, label_horizon=h)
    tests = np.concatenate([t for _, t in folds])
    assert tests.tolist() == list(range(n))  # the test folds tile the samples in order
    for train, test in folds:
        assert train.dtype == np.int64 and test.dtype == np.int64
        assert np.all(np.diff(test) == 1)  # contiguous in time
        t0, t1 = int(test[0]), int(test[-1])
        expected = [i for i in range(n) if not (i <= t1 and i + h >= t0) and not t1 < i <= t1 + h]
        assert train.tolist() == expected
        # No training label window overlaps the test fold.
        assert all(i + h < t0 or i > t1 for i in train.tolist())


@pytest.mark.parametrize(
    ("args", "kwargs", "message"),
    [
        ((10, 1), {"label_horizon": 0}, "at least two folds"),
        ((1, 2), {"label_horizon": 0}, "at least two folds"),
        ((10, 2), {"label_horizon": -1}, "label_horizon must be 0 or more, got -1"),
        ((10, 2), {"label_horizon": 1, "embargo": -2}, "embargo must be 0 or more, got -2"),
    ],
)
def test_bad_arguments_are_value_errors(
    args: tuple[int, int], kwargs: dict[str, int], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        purged_kfold(*args, **kwargs)


def test_signature_is_frozen() -> None:
    assert str(inspect.signature(purged_kfold)) == (
        "(n_samples: 'int', n_splits: 'int', *, label_horizon: 'int', "
        "embargo: 'int | None' = None) -> 'list[tuple[np.ndarray, np.ndarray]]'"
    )
