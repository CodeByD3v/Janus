"""Execute a claimed debate and deliver its outcome."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path

from backend.runtime.config import ModelConfig, settings
from backend.runtime.observability import get_logger
from backend.worker.state import (
    _load_session_details,
    _mark_session_error,
    _outcome_is_persisted,
    _verified_pr_delivery,
)
from storage.workflow import NodeEvent, parent

logger = get_logger(__name__)


async def execute_debate(session_id: str, *, worker_id: str) -> None:
    """Run the review, then publish any authorized GitHub and webhook updates."""
    # Load immutable session details off the event loop.
    session_data = await asyncio.to_thread(_load_session_details, session_id)
    if session_data is None:
        logger.error("debate_session_not_found", debate_id=session_id)
        return

    repo_ref = session_data["repo_ref"]
    target_file = session_data["target_file"]
    ticket = session_data["ticket"]
    tenant_id = session_data["tenant_id"]
    if tenant_id:
        from backend.accounts.tenants import account_enabled

        if not await asyncio.to_thread(account_enabled, tenant_id):
            await asyncio.to_thread(_mark_session_error, session_id, "Tenant account is disabled")
            return
    pr_repo = session_data["pr_repo"]
    pr_number = session_data["pr_number"]
    commit_sha = session_data["commit_sha"]
    github_installation_id = session_data["github_installation_id"]
    webhook_url = session_data["webhook_url"]
    model_provider = session_data["model_provider"]
    model_name = session_data["model_name"]
    model_api_key_encrypted = session_data["model_api_key_encrypted"]

    logger.info(
        "debate_running",
        debate_id=session_id,
        repo_ref=repo_ref,
        target_file=target_file,
    )

    materialized_repo: Path | None = None
    effective_repo_ref = repo_ref
    workflow = None
    graph_status = None
    try:
        from backend.review.orchestrator.events import WorkflowRecorder

        workflow = WorkflowRecorder(session_id)
        entry = {"source": f"GitHub PR #{pr_number}" if pr_repo and pr_number else "API", "file": target_file}
        if pr_repo:
            entry["repository"] = pr_repo
        workflow.emit(NodeEvent("trigger", "trigger", "Entry point", "succeeded", summary=entry))

        verified_pr, auto_merge_allowed = (
            await asyncio.to_thread(_verified_pr_delivery, session_id)
            if pr_repo and pr_number else (False, False)
        )
        # GitHub webhook rows carry a slug, not a local filesystem path.
        # Materialize the exact reviewed commit before sandbox_copy().
        if pr_repo and pr_number and (verified_pr or not Path(repo_ref).is_dir()):
            if not settings.USE_CONTAINERIZED_GATE:
                raise RuntimeError("GitHub reviews require the containerized validation gate")
            if not commit_sha:
                raise RuntimeError("GitHub review is missing a commit SHA")
            from backend.github.materializer import materialize_github_repo
            materialized_repo = await asyncio.to_thread(
                materialize_github_repo,
                pr_repo,
                commit_sha,
                installation_id=github_installation_id,
                tenant_id=tenant_id,
            )
            effective_repo_ref = str(materialized_repo)

        # Import here to avoid circular imports at module level
        from backend.review.orchestrator import run_debate
        from backend.review.repo_config import load_repo_config

        repo_config = await asyncio.to_thread(load_repo_config, effective_repo_ref)
        model_config = None
        if model_provider and model_name:
            model_api_key = ""
            if model_api_key_encrypted:
                from backend.accounts.credentials import decrypt_secret
                model_api_key = decrypt_secret(model_api_key_encrypted)
            model_config = ModelConfig(
                provider=model_provider,
                model=model_name,
                api_key=model_api_key,
            )
        else:
            model_config = repo_config.to_model_config()

        result = await run_debate(
            repo_dir=effective_repo_ref,
            target_file=target_file,
            ticket=ticket,
            debate_id=session_id,
            tenant_id=tenant_id,
            model_config=model_config,
            workflow=workflow,
        )

        logger.info(
            "debate_completed_by_worker",
            worker_id=worker_id,
            debate_id=session_id,
            merged=result.merged,
            rounds=len(result.rounds),
        )

        # GAP 17 / TASK 18: optional side effects, fired only if a
        # PR reference and/or webhook was set on this session — a
        # no-op otherwise. Failures here are logged and swallowed
        # inside notify_debate_outcome(); they must never affect
        # the already-completed, already-persisted debate result.
        from backend.notifications.service import notify_debate_outcome

        if not await asyncio.to_thread(_outcome_is_persisted, session_id, result.merged):
            logger.warning("debate_outcome_not_persisted", debate_id=session_id)
            await asyncio.to_thread(_mark_session_error, session_id, "Review outcome could not be persisted")
            return

        merge_sha = commit_sha if len(result.rounds) == 1 else None
        notification_sha = commit_sha
        notification_passed = result.merged
        notification_gate = result.final_gate
        notification_needs_human_review = result.needs_human_review
        patch_published = False
        if getattr(result, "proposed_files", None):
            from backend.github.publication import (
                publication_summary,
                publish_and_validate,
            )

            with workflow.node(
                "patch.publish", "publish", "Apply patch and validate commit",
                parents=(parent(workflow.last_stage),),
            ) as patch_publish:
                merge_sha = await asyncio.to_thread(publish_and_validate, session_id)
                publication = await asyncio.to_thread(publication_summary, session_id)
                patch_publish.status = "succeeded" if merge_sha else (
                    "skipped" if publication and publication["status"] == "proposed" else "failed"
                )
                patch_publish.summary["result"] = (publication or {}).get("status", "unavailable")
                if publication and publication["status"] in {"publishing", "unknown", "published"}:
                    patch_publish.status = "skipped"
                    return
                if publication:
                    published_sha = publication.get("published_sha")
                    patch_published = bool(published_sha)
                    notification_sha = published_sha or commit_sha
                    notification_gate = publication.get("gate") or {"passed": False, "checks": []}
                notification_passed = merge_sha is not None
                # A real failed gate calls for changes. A proposal that
                # never reached its published gate needs human review.
                if not notification_passed and not (publication and publication.get("gate")):
                    notification_needs_human_review = True

        if (pr_repo and (pr_number or commit_sha)) or webhook_url or settings.DEFAULT_WEBHOOK_URL:
            with workflow.node(
                "publish", "publish", "Publish results", parents=(parent(workflow.last_stage),),
            ) as publish:
                report = await asyncio.to_thread(
                    notify_debate_outcome,
                    debate_id=session_id,
                    merged=notification_passed,
                    rounds=[asdict(r) for r in result.rounds],
                    final_gate=notification_gate,
                    pr_repo=pr_repo,
                    pr_number=pr_number,
                    webhook_url=webhook_url,
                    installation_id=github_installation_id,
                    tenant_id=tenant_id,
                    commit_sha=notification_sha,
                    needs_human_review=notification_needs_human_review,
                    patch_published=patch_published,
                    target_file=target_file,
                )
                delivered = report.get("delivered", False)
                publish.summary["delivery"] = "Delivered" if delivered else "Delivery failed"
                publish.detail.update(report)
                publish.status = "succeeded" if delivered else "failed"

        # Phase 7: Auto-merge if all conditions are met.
        # Best-effort — a failed merge never retroactively fails
        # the debate. Only attempted when there's a PR to merge.
        if (pr_repo and pr_number and auto_merge_allowed and result.merged
                and not result.needs_human_review and result.reviewer_verdict == "PASS"
                and merge_sha):
            try:
                from backend.github.auto_merge import execute_auto_merge

                with workflow.node(
                    "merge", "merge", "Auto-merge", parents=(parent(workflow.last_stage),),
                ) as merge:
                    merged = await asyncio.to_thread(
                        execute_auto_merge,
                        pr_repo=pr_repo,
                        pr_number=pr_number,
                        commit_sha=merge_sha,
                        installation_id=github_installation_id,
                        tenant_id=tenant_id,
                    )
                    merge.status = "succeeded" if merged else "failed"
                    merge.summary["result"] = "Merged on GitHub" if merged else "Merge did not complete"
            except Exception as e:
                logger.warning(
                    "auto_merge_error",
                    debate_id=session_id,
                    error=str(e),
                )
        elif pr_repo and pr_number:
            workflow.emit(NodeEvent(
                "merge", "merge", "Auto-merge", "skipped", parents=(parent(workflow.last_stage),),
                summary={"result": "Auto-merge requirements were not met"},
            ))

    except asyncio.CancelledError:
        graph_status = "cancelled"
        raise
    except Exception as e:
        logger.error(
            "debate_failed",
            debate_id=session_id,
            error=str(e),
            exc_info=True,
        )
        # Mark session as errored without blocking the event loop.
        await asyncio.to_thread(_mark_session_error, session_id, "Review execution failed. See worker logs for details.")
    finally:
        if workflow is not None:
            await workflow.finish(graph_status)
        if materialized_repo is not None:
            from backend.github.materializer import cleanup_materialized_repo
            await asyncio.to_thread(cleanup_materialized_repo, materialized_repo)
