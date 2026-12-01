"""Example hook. Copy this file to add a client nuance that config cannot express.

A hook receives the Mapped result, the client WorkItem, and a context dict, and returns
a (possibly changed) Mapped. Keep hooks small and pure: no network calls, no state.
"""
from __future__ import annotations

from ..mapping import Mapped
from ..models import WorkItem


def demo_hook(mapped: Mapped, item: WorkItem, context: dict) -> Mapped:
    title = mapped.fields.get("System.Title")
    if title:
        mapped.fields["System.Title"] = f"[{context['tenant']}] {title}"
    return mapped
