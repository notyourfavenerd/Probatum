"""Runs a case through the platform or a single-prompt baseline, in process. Used by the benchmark and the workflow tests."""
from probatum.harness.runner import SEEDED, Counting, run_baseline, run_platform

__all__ = ["SEEDED", "Counting", "run_baseline", "run_platform"]
