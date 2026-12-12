"""Finite, invocation-local document allowance for already-authorized pending work.

No reads or renewed authority: preparation still runs under 256. This is a
candidate cost policy, not a promise of completion or speaker coverage.
"""

from dataclasses import replace
import json

from utils.conversations import audio_inventory
from utils.conversations.speaker_source_inventory import InventoryRefusal

DOCUMENT_CEILING = 16384
MAX_PLAN_OBJECT_VISITS = 65536


def selected_objects(authority, *, bounds_for=None, check=lambda: None):
    """Same float-clock overlap predicate used by Clips.ready, not new authority."""
    if bounds_for is None:
        bounds_for = audio_inventory.chunk_actual_bounds
    for key in authority.route.objects:
        check()
        metadata = json.loads(key.metadata_json)
        bounds = bounds_for(metadata)
        if bounds is not None and bounds[0] < authority.window[1] and authority.window[0] < bounds[1]:
            yield metadata


def install_document_allowance(sources, authorities, pending, *, bounds_for=None):
    """One trusted setup after structural preparation; never refill/reset counters.

    Validate every pending ID/binding even after saturating the ceiling. Bound
    metadata work separately: sparse/quadratic plans conservatively receive the
    ceiling rather than scanning millions of intersections. No IO is performed.
    """
    inventory = sources.inventory
    budget = inventory.budget
    try:
        budget.check()
        if hasattr(inventory, '_speaker_document_plan_installed'):
            raise InventoryRefusal('document_plan_already_installed')
        inventory._speaker_document_plan_installed = True
        snapshots = len(sources.snapshots)
        if not 1 <= snapshots <= 9 or budget.limits.documents != 256 or budget.documents > 256:
            raise InventoryRefusal('invalid_document_plan_setup')
        work, objects, visits = 0, 0, 0
        seen = set()
        saturated = False
        for segment in pending:
            budget.check()
            work += 1
            sid = segment.id
            if work > min(1500, budget.limits.authorities) or not sid or sid in seen:
                raise InventoryRefusal('invalid_document_plan_work')
            seen.add(sid)
            authority = authorities.get(sid)
            if authority is None or authority.segment_id != sid:
                raise InventoryRefusal('invalid_document_plan_binding')
            keys = inventory.chunks_for(authority)  # Issued identity, live inventory; no refresh elided.
            if len(keys) > min(4096, budget.limits.inspected_objects):
                raise InventoryRefusal('invalid_document_plan_objects')
            if saturated:
                continue

            def check_object():
                nonlocal visits
                budget.check()
                visits += 1
                if visits > MAX_PLAN_OBJECT_VISITS:
                    raise _PlanSaturated

            try:
                for _ in selected_objects(authority, bounds_for=bounds_for, check=check_object):
                    objects += 1
                    if budget.documents + snapshots * (4 * work + 4 * objects + 2) >= DOCUMENT_CEILING:
                        saturated = True
                        break
            except _PlanSaturated:
                saturated = True
        budget.check()
        # Empty work must not finance even terminal refreshes beyond the old cap.
        target = (
            256
            if not work
            else min(
                DOCUMENT_CEILING,
                max(256, budget.documents + snapshots * (4 * work + 4 * objects + 2)),
            )
        )
        if saturated:
            target = DOCUMENT_CEILING
        budget.limits = replace(budget.limits, documents=target)
    except Exception:
        inventory.revoke()
        raise


class _PlanSaturated(Exception):
    """Local bounded-planning signal; never a runtime read fallback."""
