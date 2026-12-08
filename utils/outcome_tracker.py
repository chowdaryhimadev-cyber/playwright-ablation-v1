"""Run-owned workflow outcome ledger. A tool call is never outcome proof."""
from dataclasses import dataclass
import re


def _requires_result_assertion(requested: str) -> bool:
    """Separate input/precondition directives from requested result checks.

    An instruction to use a supplied credential, fixture or account is traced as
    an action obligation; it is not itself an application outcome. If the same
    sentence also asks to verify a result, it remains assertion-required.
    """
    text = requested.strip()
    if re.match(r"(?i)^use\b", text) and not re.search(
            r"(?i)\b(verify|check|confirm|assert|ensure|expect|persist|remain|contain|equal)\b", text):
        return False
    return True


@dataclass
class Outcome:
    outcome_id: str
    requested: str
    assertion_required: bool = True
    status: str = "pending"
    action_sequences: tuple[int, ...] = ()
    evidence: tuple[str, ...] = ()


class OutcomeTracker:
    """Keep requested outcomes visible across exploration, synthesis and verdict."""
    def __init__(self, outcomes):
        if not outcomes or any(not isinstance(item, str) or not item.strip() for item in outcomes):
            raise ValueError("Outcome tracker requires non-empty requested outcomes")
        self.outcomes = [Outcome(f"O{index + 1}", item.strip(), _requires_result_assertion(item))
                         for index, item in enumerate(outcomes)]

    def record_action(self, sequence: int, before: str, after: str, target: str,
                      outcome_ids=()):
        if not isinstance(sequence, int) or sequence < 0 or not target:
            raise ValueError("Outcome evidence requires a valid action sequence and target")
        selected = set(outcome_ids)
        known = {item.outcome_id for item in self.outcomes}
        if not selected <= known:
            raise ValueError("Action references an unknown requested outcome")
        changed = before != after
        for outcome in self.outcomes:
            if outcome.outcome_id in selected and outcome.status != "verified":
                outcome.status = "attempted" if not changed else "observed_change"
                outcome.action_sequences += (sequence,)
                if changed:
                    outcome.evidence += (f"action:{sequence}:observed_state_changed",)

    def mark_verified(self, outcome_id: str, evidence: str):
        outcome = next((item for item in self.outcomes if item.outcome_id == outcome_id), None)
        if outcome is None or not evidence or not outcome.evidence or outcome.status != "observed_change":
            raise ValueError("An outcome can be verified only with prior browser state evidence")
        outcome.status = "verified"
        outcome.evidence += (evidence,)

    def verify_covered_requirements(self, coverage: dict, execution_passed: bool, evidence: str):
        """Qualify outcomes only when every request maps to a test and its run passed."""
        if not coverage.get("passed") or not execution_passed or not evidence:
            return
        for outcome in self.outcomes:
            if outcome.status != "pending":
                self.mark_verified(outcome.outcome_id, evidence)

    def export(self):
        return {"version": 1, "outcomes": [item.__dict__.copy() for item in self.outcomes],
                "complete": bool(self.outcomes) and all(item.status == "verified" for item in self.outcomes),
                "unverified": [item.outcome_id for item in self.outcomes if item.status != "verified"]}
