"""Abstract base class for extensible global filter rules."""

from __future__ import annotations

from abc import ABC, abstractmethod

from .models import FilterContext, FilterDecision, FilterStage


class BaseFilterRule(ABC):
    """Base contract for any rule plugged into GlobalFilterEngine."""

    name: str
    stage: FilterStage
    priority: int

    @abstractmethod
    def evaluate(self, ctx: FilterContext) -> FilterDecision:
        """Evaluate ctx and return FilterDecision.allow() if not matched."""
