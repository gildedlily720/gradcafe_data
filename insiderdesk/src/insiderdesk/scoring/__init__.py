"""CONVERGENCE scoring: rubric loading, evidence gathering and the scoring functions."""

from __future__ import annotations

from .rubric import Rubric, load_rubric
from .score import score_signal

__all__ = ["Rubric", "load_rubric", "score_signal"]
