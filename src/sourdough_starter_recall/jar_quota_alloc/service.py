"""Hamilton largest-remainder jar quota allocator with exact Decimal conservation."""

from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR, getcontext
from typing import Sequence

from .contracts import QuotaAllocationResult, QuotaSlotRequest, SlotAllocation


class QuotaConservationError(RuntimeError):
    """Raised when post-allocation sum violates conservation of available jars."""


class JarQuotaAllocatorService:
    """Allocates integer starter jars across flavor slots using the largest-remainder method."""

    def allocate(
        self,
        total_jars: int,
        slots: Sequence[QuotaSlotRequest],
    ) -> QuotaAllocationResult:
        """Distribute total_jars across slots so sum(allocated_jars) == effective_target_jars."""
        if total_jars < 0:
            raise ValueError("total_jars must be >= 0")
        if not slots:
            return QuotaAllocationResult(
                requested_total_jars=total_jars,
                effective_target_jars=0,
                allocated_total_jars=0,
                conserved=True,
                allocations=(),
                shortfall_jars=total_jars,
                notes=("NO_ELIGIBLE_SLOTS",),
            )

        for slot in slots:
            if slot.min_jars < 0 or slot.max_jars < 0 or slot.min_jars > slot.max_jars:
                raise ValueError(f"Invalid bounds for slot {slot.slot_id}")
            if slot.weight < 0:
                raise ValueError(f"Negative weight for slot {slot.slot_id}")

        total_capacity = sum(slot.max_jars for slot in slots)
        effective_target = min(total_jars, total_capacity)
        shortfall = max(0, total_jars - total_capacity)
        notes: list[str] = []
        if shortfall > 0:
            notes.append(f"DEPOT_CAPACITY_CAPPED_BY_{shortfall}")

        if effective_target == 0:
            zero_allocs = tuple(
                SlotAllocation(
                    slot_id=s.slot_id,
                    starter_id=s.starter_id,
                    strain_family=s.strain_family,
                    weight=s.weight,
                    exact_quota="0",
                    base_jars=0,
                    remainder="0",
                    allocated_jars=0,
                    capped=(s.max_jars == 0),
                )
                for s in slots
            )
            return QuotaAllocationResult(
                requested_total_jars=total_jars,
                effective_target_jars=0,
                allocated_total_jars=0,
                conserved=True,
                allocations=zero_allocs,
                shortfall_jars=shortfall,
                notes=tuple(notes),
            )

        ctx = getcontext()
        old_prec = ctx.prec
        ctx.prec = 40
        try:
            alloc_map, exact_map, base_map, rem_map = self._hamilton_with_caps(
                effective_target=effective_target,
                slots=slots,
            )
        finally:
            ctx.prec = old_prec

        total_allocated = sum(alloc_map.values())
        if total_allocated != effective_target:
            raise QuotaConservationError(
                f"Conservation violated: allocated={total_allocated}, target={effective_target}"
            )

        slot_outputs = tuple(
            SlotAllocation(
                slot_id=s.slot_id,
                starter_id=s.starter_id,
                strain_family=s.strain_family,
                weight=round(s.weight, 6),
                exact_quota=str(exact_map[s.slot_id].quantize(Decimal("0.0001"))),
                base_jars=base_map[s.slot_id],
                remainder=str(rem_map[s.slot_id].quantize(Decimal("0.0001"))),
                allocated_jars=alloc_map[s.slot_id],
                capped=(alloc_map[s.slot_id] >= s.max_jars),
            )
            for s in slots
        )

        return QuotaAllocationResult(
            requested_total_jars=total_jars,
            effective_target_jars=effective_target,
            allocated_total_jars=total_allocated,
            conserved=(total_allocated == effective_target),
            allocations=slot_outputs,
            shortfall_jars=shortfall,
            notes=tuple(notes),
        )

    def _hamilton_with_caps(
        self,
        effective_target: int,
        slots: Sequence[QuotaSlotRequest],
    ) -> tuple[dict[str, int], dict[str, Decimal], dict[str, int], dict[str, Decimal]]:
        alloc_map: dict[str, int] = {s.slot_id: 0 for s in slots}
        exact_map: dict[str, Decimal] = {s.slot_id: Decimal(0) for s in slots}
        base_map: dict[str, int] = {s.slot_id: 0 for s in slots}
        rem_map: dict[str, Decimal] = {s.slot_id: Decimal(0) for s in slots}

        # Step 1: satisfy min_jars first if total min_jars fits within effective_target
        total_min = sum(s.min_jars for s in slots)
        if total_min <= effective_target:
            for s in slots:
                alloc_map[s.slot_id] = s.min_jars
        else:
            # Proportional floor when requested jars cannot even cover all minimums
            scale_slots = [
                QuotaSlotRequest(
                    slot_id=s.slot_id,
                    starter_id=s.starter_id,
                    strain_family=s.strain_family,
                    weight=float(s.min_jars),
                    min_jars=0,
                    max_jars=s.max_jars,
                )
                for s in slots
            ]
            return self._hamilton_with_caps(effective_target=effective_target, slots=scale_slots)

        remaining = effective_target - sum(alloc_map.values())
        active_slots = [s for s in slots if alloc_map[s.slot_id] < s.max_jars]

        # Iterative water-filling + Hamilton largest remainder to handle max_jars caps cleanly
        first_pass = True
        while remaining > 0 and active_slots:
            weight_sum = sum(Decimal(str(s.weight)) for s in active_slots)
            if weight_sum <= Decimal(0):
                # Uniform fallback when all remaining weights are zero
                eff_weights = {s.slot_id: Decimal(1) for s in active_slots}
                weight_sum = Decimal(len(active_slots))
            else:
                eff_weights = {s.slot_id: Decimal(str(s.weight)) for s in active_slots}

            step_rem_target = remaining
            step_base: dict[str, int] = {}
            step_rem: dict[str, Decimal] = {}
            capped_any = False

            for s in active_slots:
                headroom = s.max_jars - alloc_map[s.slot_id]
                exact = Decimal(step_rem_target) * eff_weights[s.slot_id] / weight_sum
                if first_pass:
                    exact_map[s.slot_id] = Decimal(alloc_map[s.slot_id]) + exact
                floored = int(exact.to_integral_value(rounding=ROUND_FLOOR))
                if floored >= headroom:
                    alloc_map[s.slot_id] += headroom
                    if first_pass:
                        base_map[s.slot_id] = alloc_map[s.slot_id]
                        rem_map[s.slot_id] = Decimal(0)
                    remaining -= headroom
                    capped_any = True
                else:
                    step_base[s.slot_id] = floored
                    step_rem[s.slot_id] = exact - Decimal(floored)
                    if first_pass:
                        base_map[s.slot_id] = alloc_map[s.slot_id] + floored
                        rem_map[s.slot_id] = step_rem[s.slot_id]

            first_pass = False
            if capped_any:
                active_slots = [s for s in active_slots if alloc_map[s.slot_id] < s.max_jars]
                continue

            for s in active_slots:
                inc = step_base[s.slot_id]
                alloc_map[s.slot_id] += inc
                remaining -= inc

            if remaining > 0:
                eligible_for_rem = [s for s in active_slots if alloc_map[s.slot_id] < s.max_jars]
                eligible_for_rem.sort(
                    key=lambda s: (
                        -step_rem[s.slot_id],
                        -Decimal(str(s.weight)),
                        s.slot_id,
                    )
                )
                for s in eligible_for_rem:
                    if remaining <= 0:
                        break
                    alloc_map[s.slot_id] += 1
                    remaining -= 1
            break

        return alloc_map, exact_map, base_map, rem_map
