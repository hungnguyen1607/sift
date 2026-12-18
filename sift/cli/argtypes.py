"""argparse value types shared by the CLIs (`sift` and `python -m sift.seeds`):
reject nonsense numbers up front instead of misbehaving later (a rate of 0 or
less used to spin a CPU core; a page budget of 0 claimed every site was done)."""

from __future__ import annotations

import argparse


def positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return n


def positive_float(value: str) -> float:
    x = float(value)
    if not x > 0:  # also rejects NaN
        raise argparse.ArgumentTypeError(f"must be greater than 0, got {value}")
    return x


def non_negative_float(value: str) -> float:
    x = float(value)
    if not x >= 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {value}")
    return x
