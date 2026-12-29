"""Execution auditors (blueprint 6.15). NOT IMPLEMENTED in this build.

The blueprint's auditor checks the execution trace against process rules: legal state transitions,
required gates run, retries within bounds, artifact lineage intact. The data it needs already exists
(the events table and hashed artifacts); the checker itself has not been written.
"""
