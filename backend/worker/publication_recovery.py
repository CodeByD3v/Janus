"""Finish an interrupted patch publication and report its verified outcome."""

from __future__ import annotations

from backend.accounts.tenants import account_enabled
from backend.github.auto_merge import execute_auto_merge
from backend.github.publication import publication_summary, recover_next_publication
from backend.notifications.service import notify_debate_outcome
from backend.runtime.observability import get_logger
from storage.db import get_session
from storage.models import DebateSession, GithubWebhookDelivery

logger = get_logger(__name__)


def recover_and_report(session_id: str) -> None:
    if recover_next_publication(session_id) is None:
        return

    with get_session() as db:
        session = db.get(DebateSession, session_id)
        publication = publication_summary(session_id, db=db)
        delivery = db.query(GithubWebhookDelivery).filter_by(debate_id=session_id).first()
        if session is None or publication is None or delivery is None or not session.tenant_id:
            return
        repo, number, tenant = session.pr_repo, session.pr_number, session.tenant_id
        installation = session.github_installation_id
        sha = publication["published_sha"]
        gate = publication["gate"]
        passed = (
            publication["status"] == "validated" and bool(sha) and bool(gate) and gate.get("passed") is True
            and session.reviewer_verdict == "PASS" and session.merged is True
            and not session.needs_human_review and delivery.apply_patch_allowed
        )
        auto_merge = delivery.auto_merge_allowed and passed
        details = {
            "debate_id": session_id, "merged": passed, "rounds": [round_.to_dict() for round_ in session.rounds],
            "final_gate": gate, "pr_repo": repo, "pr_number": number, "webhook_url": session.webhook_url,
            "installation_id": installation, "tenant_id": tenant, "commit_sha": sha or session.commit_sha,
            "needs_human_review": not passed and not gate, "patch_published": bool(sha), "target_file": session.target_file,
        }
    if not account_enabled(tenant):
        return
    notify_debate_outcome(**details)
    if auto_merge and repo and number and sha:
        merged = execute_auto_merge(repo, number, commit_sha=sha, installation_id=installation, tenant_id=tenant)
        logger.info("recovered_publication_merge_outcome", debate_id=session_id, merged=merged)
