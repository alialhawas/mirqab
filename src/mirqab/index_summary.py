"""The same index comparisons for PR descriptions and Slack."""
import math

from mirqab.index_evidence import representative
from mirqab.models import HYPO_WOULD_USE, TRIAL_CONFIRMED, TRIAL_SMALL_GAIN, Finding


def comparison(before: float, after: float) -> str:
    def number(value):
        return f"{value:,.3f}".rstrip("0").rstrip(".")

    pair = f"{number(before)} → {number(after)}"
    if before == after:
        return f"{pair} (unchanged)"
    if before == 0:
        return pair
    change = abs(after - before) / before
    percent = "under 0.1%" if change < .0005 else f"{change:.1%}"
    return f"{pair} ({percent} {'lower' if after < before else 'higher'})"


def summary(cost_before, cost_after, blocks_before, blocks_after, staging, production) -> str:
    def valid(*values):
        return all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in values)

    # Match the review JSON precision used by the PR publisher.
    lines = []
    if valid(cost_before, cost_after) and round(cost_before, 3) > 0:
        cost = comparison(round(cost_before, 3), round(cost_after, 3))
        lines.append(f"HypoPG estimated planner cost · {cost}")
    if valid(blocks_before, blocks_after):
        blocks = comparison(round(blocks_before, 3), round(blocks_after, 3))
        lines.append(f"Measured staging blocks/call · {blocks}")
        if valid(staging, production) and production > 0:
            staging, production = round(staging), round(production)
            size = f"{staging:,.0f} staging rows vs ~{production:,.0f} in production"
            if not representative(staging, production):
                size += " · too small to project savings"
            lines.append(size)
        else:
            lines.append("Staging coverage unknown")
    return "\n".join(lines)


def finding_summary(f: Finding) -> str:
    if not f.candidate_index:
        return ""
    h, t = f.hypothetical, f.trial
    cost = h and h.status == HYPO_WOULD_USE
    before = t.measured_before if t else None
    after = t.measured_after if t else None
    paired = (t and t.status in (TRIAL_CONFIRMED, TRIAL_SMALL_GAIN) and before and after
              and not before.timed_out and not after.timed_out)
    return summary(h.cost_before if cost else None, h.cost_after if cost else None,
                   before.blocks if paired else None, after.blocks if paired else None,
                   t.trial_rows if t else None, t.production_rows if t else None)
