"""The five bots. Each is a small class with one job; :mod:`insiderdesk.engine` schedules them.

``BOT_CLASSES`` maps a bot name to ``"module:Class"`` and is resolved lazily, so a bot whose
dependencies are missing cannot stop the others from loading.
"""

from __future__ import annotations

from importlib import import_module

from ..models import BOT_BRIEF, BOT_CONGRESS, BOT_CONVERGENCE, BOT_FORM4, BOT_WHALES
from .base import Bot, Check, Context

BOT_PATHS: dict[str, str] = {
    BOT_FORM4: "insiderdesk.bots.form4:Form4Watch",
    BOT_CONGRESS: "insiderdesk.bots.congress:CongressRadar",
    BOT_WHALES: "insiderdesk.bots.whales:WhaleTracker",
    BOT_CONVERGENCE: "insiderdesk.bots.convergence:Convergence",
    BOT_BRIEF: "insiderdesk.bots.brief:Brief",
}


def get_bot_class(name: str) -> type[Bot]:
    try:
        module_name, class_name = BOT_PATHS[name].split(":")
    except KeyError as exc:
        raise KeyError(f"unknown bot {name!r}; choose from {', '.join(BOT_PATHS)}") from exc
    return getattr(import_module(module_name), class_name)


__all__ = ["BOT_PATHS", "Bot", "Check", "Context", "get_bot_class"]
