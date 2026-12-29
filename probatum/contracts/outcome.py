"""Check results and final outcome statuses (blueprint 7.9)."""
from enum import Enum


class Check(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"  # not run, or could not be determined


class Outcome(str, Enum):
    VERIFIED_COMPLETE = "VERIFIED_COMPLETE"
    COMPLETE_WITH_LIMITATIONS = "COMPLETE_WITH_LIMITATIONS"
    PARTIAL = "PARTIAL"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
