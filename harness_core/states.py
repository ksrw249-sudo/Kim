"""State model from the HARNESS operating rules.

A task may only move along TRANSITIONS, and the evidence rules in engine.py
decide whether a move is allowed. Nothing becomes VERIFIED without real-run
evidence and an independent review.
"""

PREPARED = "PREPARED"
TESTED_SYNTHETIC = "TESTED_SYNTHETIC"
INSTALLED_REPORTED = "INSTALLED_REPORTED"
EXECUTED = "EXECUTED"
VERIFIED = "VERIFIED"
BLOCKED = "BLOCKED"
UNKNOWN = "UNKNOWN"

STATES = (PREPARED, TESTED_SYNTHETIC, INSTALLED_REPORTED, EXECUTED, VERIFIED, BLOCKED, UNKNOWN)

TRANSITIONS = {
    PREPARED: {TESTED_SYNTHETIC, BLOCKED, UNKNOWN},
    TESTED_SYNTHETIC: {PREPARED, INSTALLED_REPORTED, EXECUTED, BLOCKED, UNKNOWN},
    INSTALLED_REPORTED: {EXECUTED, BLOCKED, UNKNOWN},
    EXECUTED: {VERIFIED, BLOCKED, UNKNOWN},
    VERIFIED: {PREPARED, BLOCKED},
    BLOCKED: {PREPARED, UNKNOWN},
    UNKNOWN: {PREPARED, BLOCKED},
}

# Moves into these states describe a problem or a reset and must carry a reason.
REASON_REQUIRED = {PREPARED, BLOCKED, UNKNOWN}

EVIDENCE_KINDS = ("synthetic", "report", "live", "review", "rollback")

# Policy flag in the operating rules -> action tag that it forbids.
POLICY_TAGS = {
    "no_paid_calls": "paid",
    "no_unapproved_api_calls": "external_api",
    "no_credential_collection": "credential",
    "no_external_publication": "publish",
    "no_privilege_escalation": "privilege",
    "no_company_data_external_upload": "company_upload",
    "no_naver_business": "naver",
}
# Tags that no approval can unlock.
HARD_DENY_TAGS = {"credential"}

GATES = (
    ("G1", "same_run_evidence", "same-run input, actual execution, output and exit code"),
    ("G2", "independent_review", "independent review"),
    ("G3", "route_and_manifest", "actual route and non-secret manifest hash"),
    ("G4", "approved_account_zero_cost", "approved account and zero incremental cost"),
    ("G5", "no_duplicates", "no duplicates"),
    ("G6", "backup_and_rollback", "backup and rollback"),
    ("G7", "owner_approval", "owner approval"),
)

# Growth ledger (stage 3).
METRIC_KINDS = ("count", "money", "ratio")
METRIC_DIRECTIONS = ("up", "down")          # which way is better
METRIC_AGGREGATIONS = ("snapshot", "flow")  # value at a date / total over a period
# How much a recorded value can be trusted, weakest first.
#   estimate: a forecast; reported: written down without evidence;
#   actual: measured, with a source and an evidence file or run id;
#   settled: money actually received or paid, with evidence (money metrics only).
BASES = ("estimate", "reported", "actual", "settled")
PERFORMANCE_BASES = ("actual", "settled")  # only these count as results
