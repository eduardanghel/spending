"""`job_lock` lives in `spending.locks` so the ledger can try a lock without importing ops."""

from spending.locks import job_lock

__all__ = ["job_lock"]
