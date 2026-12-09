"""
Post-processing of the final aggregated forecast: binary forecasts are pulled towards 50% in
log-odds by BINARY_SHRINK (forecaster.py sets another factor for the tournaments it was re-tested on)
and kept within CLIP; multiple-choice options can be sharpened
(sharpen_options) and get a floor.
"""
from __future__ import annotations

import math

BINARY_SHRINK = 0.8
CLIP = (0.01, 0.99)
# forecasting-tools 0.3.5 lets an option go down to 0.1%. If such an option wins, the
# log score against a crowd at a few percent is around -300, so keep every option at 1%.
MC_FLOOR = 0.01


def shrink_binary(p: float, factor: float = BINARY_SHRINK) -> float:
    """Scale the log-odds of p by factor (below 1 pulls towards 50%), then clip."""
    p = min(max(p, CLIP[0]), CLIP[1])
    shrunk = 1 / (1 + math.exp(-factor * math.log(p / (1 - p))))
    return round(min(max(shrunk, CLIP[0]), CLIP[1]), 4)


def floor_probs(probs: list[float], floor: float = MC_FLOOR) -> list[float] | None:
    """Normalise, then raise every option to at least floor, taking the extra mass proportionally
    from the rest. None if nothing needs to change."""
    total = sum(probs)
    probs = [p / total for p in probs]
    low = [p < floor for p in probs]
    if not any(low) or floor * len(probs) >= 1:
        return None
    spare = 1 - floor * sum(low)
    rest = sum(p for p, is_low in zip(probs, low) if not is_low)
    return [floor if is_low else p * spare / rest for p, is_low in zip(probs, low)]


def sharpen_probs(probs: list[float], power: float) -> list[float]:
    """Raise every probability to power and renormalise: above 1 moves weight to the likelier options."""
    raised = [p**power for p in probs]
    total = sum(raised)
    return [p / total for p in raised]


def _with_probs(prediction, probs: list[float]):
    from forecasting_tools import PredictedOption, PredictedOptionList  # kept local so the backtest scorer stays light

    return PredictedOptionList(
        predicted_options=[
            PredictedOption(option_name=o.option_name, probability=p)
            for o, p in zip(prediction.predicted_options, probs)
        ]
    )


def sharpen_options(prediction, power: float):
    """sharpen_probs on a PredictedOptionList; the same list when power is 1."""
    if power == 1:
        return prediction
    return _with_probs(prediction, sharpen_probs([o.probability for o in prediction.predicted_options], power))


def floor_options(prediction, floor: float = MC_FLOOR):
    """Raise every option of a PredictedOptionList to at least floor (see floor_probs)."""
    new = floor_probs([o.probability for o in prediction.predicted_options], floor)
    return prediction if new is None else _with_probs(prediction, new)
