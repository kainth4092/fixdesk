"""
Phase 4 Automated Verification Package
--------------------------------------
Runs Playwright visual + Axe accessibility checks for frontend tickets,
runs before/after API checks for backend tickets, and stores evidence cleanly
in local git-ignored disk storage (`./data/verifications`).
"""

from backend.verification.storage import (
    get_ticket_evidence_dir,
    get_verification_root,
    load_verification_report,
    resolve_evidence_file,
    save_verification_report,
)
from backend.verification.verifier import verify_ticket_fix

__all__ = [
    "get_ticket_evidence_dir",
    "get_verification_root",
    "load_verification_report",
    "resolve_evidence_file",
    "save_verification_report",
    "verify_ticket_fix",
]
