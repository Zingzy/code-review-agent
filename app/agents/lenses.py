"""
Per-file review lenses.

Each lens is one focused pass over a file's diff. The analyze stage fans
out files × configured lenses and merges the findings per file; overlap
between lenses is deduplicated later by the consistency stage, so lenses
never hedge to avoid repeating each other.
"""

LENSES = {
    "correctness": (
        "Hunt for defects the diff introduces: broken logic, wrong "
        "boundary conditions, unhandled errors or None values, race "
        "conditions, and behavior that contradicts the pull request's "
        "stated intent. Trace the changed code paths end to end before "
        "flagging anything."
    ),
    "security": (
        "Hunt for vulnerabilities the diff introduces or worsens: "
        "injection, path traversal, unsafe deserialization, secrets in "
        "code, missing authentication or authorization checks, and "
        "unvalidated input crossing a trust boundary."
    ),
    "tests": (
        "Judge the change's test story: does the diff change behavior "
        "without a covering test, delete or weaken existing assertions, "
        "or leave the new edge cases it creates unexercised? Name the "
        "missing test concretely, not just its absence."
    ),
    "clarity": (
        "First state what the change does and why, in your own words. "
        "Then report the friction you hit getting there: names that "
        "mislead, indirection that hides the point, cleverness a plainer "
        "version would avoid. Phrase these findings as questions to the "
        "author (is_question=true) unless you found a concrete defect."
    ),
}

__all__ = ["LENSES"]
