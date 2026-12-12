"""Main debate loop — run_debate and _run_debate_inner.

In production this is called by worker.py (a queue consumer), not run
directly as a script. ``run_debate`` must be safe to call concurrently
across many (repo, ticket) pairs — each gets its own sandbox, its own
agent instances, and its own DB session.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from google.adk.runners import InMemoryRunner

from backend.review.agents import build_patcher, build_reviewer, close_agent_toolsets
from backend.review.language import detect_language
from backend.review.orchestrator.agent_output import PatchOutput, ReviewOutput, parse_agent_output
from backend.review.orchestrator.agent_turn import _ask
from backend.review.orchestrator.counterexample import (
    _check_reviewer_wrote_test,
    _test_snapshot,
    _validate_reviewer_counterexample,
)
from backend.review.orchestrator.events import WorkflowRecorder
from backend.review.orchestrator.models import DebateResult, ReviewerVerdict, RoundLog
from backend.review.orchestrator.persistence import (
    _persist_round,
    _persist_session_end,
    _persist_session_start,
    _persist_with_timeout,
)
from backend.review.orchestrator.verdict import _build_patch_diff
from backend.runtime import diagnostics
from backend.runtime.config import ModelConfig, settings
from backend.runtime.observability import CostTracker, get_logger, metrics
from backend.runtime.sanitizer import clean_llm_text, sanitize_dict
from backend.sandbox.gate import run_full_gate
from backend.sandbox.path_safety import looks_like_path_traversal, validate_repo_ref
from backend.sandbox.workspace import sandbox_copy
from storage.workflow import NodeEvent, parent

logger = get_logger(__name__)


async def run_debate(
    repo_dir: str,
    target_file: str,
    ticket: str,
    debate_id: str | None = None,
    tenant_id: str | None = None,
    model_config: ModelConfig | None = None,
    *,
    workflow: WorkflowRecorder | None = None,
) -> DebateResult:
    """Run a complete adversarial code review debate (Reviewer-first).

    The Reviewer examines the existing code first and returns a verdict:
    - PASS: code is fine → run final gate → merge if it passes
    - INCONCLUSIVE: can't determine → flag for human review, no merge
    - ISSUE_FOUND: concrete bug found → Patcher fixes → iterate

    Only ISSUE_FOUND invokes the Patcher. Good PRs cost exactly one LLM
    call (the initial review), preventing the Patcher from "fixing"
    things that aren't broken.

    model_config: Optional BYOK configuration. If None, uses the
    server-default Google Gemini model. The debate engine treats this
    as opaque configuration (Hard Rule 12).

    Safe to call concurrently — each debate gets its own sandbox,
    agent instances, and DB records.
    """

    debate_id = debate_id or str(uuid.uuid4())
    own_workflow = workflow is None
    workflow = workflow or WorkflowRecorder(debate_id)
    cost_tracker = CostTracker()

    metrics.debates_started.inc()
    logger.info(
        "debate_started",
        debate_id=debate_id,
        repo_dir=repo_dir,
        target_file=target_file,
    )

    # Defense-in-depth: api/schemas.py's field_validator already rejects
    # an out-of-allowlist repo_ref at request time, but this call must not
    # be the ONLY thing standing between an arbitrary repo_dir and
    # shutil.copytree() below — a future caller of run_debate() that
    # doesn't go through the API (a script, a different entrypoint) would
    # otherwise have no protection at all. Same check, re-applied here.
    try:
        validate_repo_ref(repo_dir)
    except ValueError as e:
        error_msg = f"repo_ref rejected: {e}"
        logger.error("debate_failed_repo_ref_validation", debate_id=debate_id, error=error_msg)
        if await _persist_with_timeout(_persist_session_start, debate_id, repo_dir, target_file, ticket, tenant_id):
            await _persist_with_timeout(_persist_session_end, debate_id, False, {}, cost_tracker.to_dict(), None, error_msg)
            if own_workflow:
                await workflow.finish()
        return DebateResult(merged=False, sandbox_path=None)

    # Persist session start
    if not await _persist_with_timeout(_persist_session_start, debate_id, repo_dir, target_file, ticket, tenant_id):
        raise RuntimeError("Unable to persist the start of the debate")


    if own_workflow:
        workflow.emit(NodeEvent("trigger", "trigger", "Entry point", "succeeded", summary={"source": "CLI", "file": target_file}))
    sandbox: Path | None = None
    baseline_sandbox: Path | None = None
    graph_status = None
    try:
        sandbox = await asyncio.to_thread(sandbox_copy, repo_dir)
        baseline_sandbox = await asyncio.to_thread(sandbox_copy, repo_dir)
        result = await _run_debate_inner(
            repo_dir, target_file, ticket, debate_id, tenant_id,
            sandbox, baseline_sandbox, cost_tracker, model_config, workflow=workflow,
        )
        return result
    except asyncio.CancelledError:
        graph_status = "cancelled"
        raise
    except Exception:
        graph_status = "failed"
        raise
    finally:
        if own_workflow:
            await workflow.finish(graph_status)
        for path in (baseline_sandbox, sandbox):
            if path is not None:
                try:
                    await asyncio.to_thread(shutil.rmtree, path)
                except OSError as exc:
                    logger.warning("debate_sandbox_cleanup_failed", debate_id=debate_id, error_type=type(exc).__name__)


async def _run_debate_inner(
    repo_dir: str,
    target_file: str,
    ticket: str,
    debate_id: str,
    tenant_id: str | None,
    sandbox: Path,
    baseline_sandbox: Path,
    cost_tracker: CostTracker,
    model_config: ModelConfig | None = None,
    *,
    workflow: WorkflowRecorder | None = None,
) -> DebateResult:
    """Reviewer-first debate loop (Janus 2.0).

    Flow:
    1. Reviewer examines the EXISTING code (no Patcher yet).
    2. Parse VERDICT: PASS → gate check → done.
       INCONCLUSIVE → flag for human review → done.
       ISSUE_FOUND → proceed to step 3.
    3. Build Patcher, fix the specific issues Reviewer found.
    4. Run validation, Reviewer re-reviews.
    5. Repeat steps 3-4 until PASS, INCONCLUSIVE, or MAX_ROUNDS.
    6. Final gate makes the merge/reject decision.
    """
    # Lazy import to avoid circular dependency at module load time
    from backend.knowledge.repo_context import (
        format_repo_context_for_prompt,
        retrieve_repo_context,
    )
    from backend.knowledge.retrieval import format_examples_for_prompt, retrieve_examples

    workflow = workflow or WorkflowRecorder(debate_id, enabled=False)
    sandbox_resolved = sandbox.resolve()
    invalid_target = looks_like_path_traversal(target_file)
    target_path = (sandbox_resolved / target_file).resolve() if not invalid_target else sandbox_resolved
    if invalid_target or not target_path.is_relative_to(sandbox_resolved):
        error_msg = f"Path traversal denied: {target_file} is outside the sandbox"
        logger.error("debate_failed_path_traversal", debate_id=debate_id, error=error_msg)
        await _persist_with_timeout(_persist_session_end, debate_id, False, {}, cost_tracker.to_dict(), str(sandbox), error_msg)
        return DebateResult(merged=False, sandbox_path=str(sandbox))

    try:
        current_code = await asyncio.to_thread(target_path.read_text, encoding="utf-8")
    except Exception as e:
        error_msg = f"Failed to read target file: {e}"
        logger.error("debate_failed_read_target", debate_id=debate_id, error=error_msg)
        await _persist_with_timeout(_persist_session_end, debate_id, False, {}, cost_tracker.to_dict(), str(sandbox), error_msg)
        return DebateResult(merged=False, sandbox_path=str(sandbox))

    # Detect language from target file for language-agnostic prompts
    language = detect_language(target_file)

    user_id = "service_account"
    result = DebateResult(merged=False, sandbox_path=str(sandbox))
    confirmed_tests: set[str] = set()

    async def record_proposal() -> None:
        if result.merged and confirmed_tests:
            from backend.github.publication import capture_proposal, store_proposal

            result.proposed_files = await asyncio.to_thread(
                capture_proposal, Path(repo_dir), sandbox, target_file, confirmed_tests,
            )
            if result.proposed_files:
                await asyncio.to_thread(store_proposal, debate_id, result.proposed_files)

    async def _save_round(round_log: RoundLog) -> None:
        if not await _persist_with_timeout(_persist_round, debate_id, round_log):
            raise RuntimeError("Unable to persist the completed review round")

    # Snapshot pre-existing test files for counterexample detection
    pre_existing_tests = await asyncio.to_thread(_test_snapshot, sandbox)

    def _normalize_reviewer_verdict(
        verdict: ReviewerVerdict, reviewer_text: str, existing_tests: set[str], round_num: int,
        evidence: dict[str, Any],
    ) -> tuple[ReviewerVerdict, bool]:
        if verdict != ReviewerVerdict.ISSUE_FOUND:
            return verdict, False

        _check_reviewer_wrote_test(sandbox, existing_tests, reviewer_text, verdict=verdict)
        confirmed, reason = _validate_reviewer_counterexample(
            sandbox, existing_tests, reviewer_text, evidence=evidence, verdict=verdict
        )
        evidence["confirmed"] = confirmed
        if not confirmed:
            evidence["reason"] = reason
        if confirmed:
            confirmed_tests.add(reason)
            return verdict, False
        logger.warning(
            "reviewer_issue_without_executable_evidence",
            debate_id=debate_id,
            round_num=round_num,
            evidence_reason=reason,
        )
        return ReviewerVerdict.INCONCLUSIVE, True

    async def _review_decision(
        round_num: int, verdict: ReviewerVerdict, reviewer_text: str, existing_tests: set[str]
    ) -> tuple[ReviewerVerdict, bool]:
        reviewer_id = f"r{round_num}.reviewer"
        counterexample_id = f"r{round_num}.counterexample"
        if verdict == ReviewerVerdict.ISSUE_FOUND:
            evidence: dict[str, Any] = {"written": False, "executed": False, "confirmed": False}
            with workflow.node(
                counterexample_id, "counterexample", "Executable evidence",
                round_num=round_num, parents=(parent(reviewer_id),),
            ) as step:
                verdict, skipped = await asyncio.to_thread(
                    _normalize_reviewer_verdict, verdict, reviewer_text, existing_tests, round_num, evidence
                )
                step.status = "failed" if skipped else "succeeded"
                step.summary.update({key: evidence[key] for key in ("written", "executed", "confirmed")})
                step.detail.update(evidence)
        else:
            skipped = False
            workflow.emit(NodeEvent(
                counterexample_id, "counterexample", "Executable evidence", "skipped",
                round_num, (parent(reviewer_id),), {"evidence": "Not required"},
            ))
        workflow.emit(NodeEvent(
            f"r{round_num}.decision", "decision", "Conditional", "succeeded",
            round_num, (parent(counterexample_id),), {"verdict": verdict.value, "round": round_num},
        ))
        return verdict, skipped

    async def _run_gate(gate_id: str, round_num: int | None, previous: str, branch: str | None = None) -> dict:
        with workflow.node(
            gate_id, "gate", "Final gate" if round_num is None else "Validation gate",
            round_num=round_num, parents=(parent(previous, branch),),
        ) as step:
            options = {"on_check": workflow.check_observer(gate_id, round_num)} if workflow.enabled else {}
            gate = await asyncio.to_thread(
                run_full_gate, str(sandbox), target_file, baseline_repo_dir=str(baseline_sandbox), **options
            )
            checks = gate.get("checks", [])
            step.status = "succeeded" if gate["passed"] else "failed"
            step.summary["checks"] = f"{sum(bool(check.get('passed')) for check in checks)} / {len(checks)} passed"
            step.detail["checks"] = [
                {key: check[key] for key in ("check", "passed", "duration_ms") if key in check}
                for check in checks
            ]
            return gate

    # -- Helper: build and call the Reviewer for a given round -----------

    async def _run_reviewer(
        round_num: int,
        code: str,
        is_initial: bool,
    ) -> tuple[str, ReviewerVerdict, list, dict, dict | None]:
        """Return the verdict, context and optional author-facing review details."""
        with workflow.node(
            f"r{round_num}.context", "context", "Review context", round_num=round_num,
            parents=(parent("trigger" if is_initial else f"r{round_num}.gate"),),
        ) as context_step:
            # Retrieve examples for this round's code
            try:
                examples = await asyncio.to_thread(retrieve_examples, code, top_k=3)
            except Exception as e:
                logger.warning(
                    "retrieval_failed",
                    debate_id=debate_id,
                    round_num=round_num,
                    error=str(e),
                )
                examples = []

            # Repo-context retrieval — re-read from the live sandbox every
            # round so it always reflects the current patch.
            try:
                repo_ctx = await asyncio.to_thread(
                    retrieve_repo_context,
                    str(sandbox),
                    target_file,
                    code,
                    history_repo_dir=repo_dir,
                )
                call_graph = repo_ctx.get("call_graph", {})
                metrics.repo_context_signals.inc(
                    "callers_present" if call_graph.get("callers") else "callers_empty"
                )
                metrics.repo_context_signals.inc(
                    "prior_fixes_present" if repo_ctx.get("prior_fixes") else "prior_fixes_empty"
                )
                metrics.repo_context_signals.inc(
                    "tests_present" if repo_ctx.get("test_conventions") else "tests_empty"
                )

            except Exception as e:
                logger.warning(
                    "repo_context_retrieval_failed",
                    debate_id=debate_id,
                    round_num=round_num,
                    error=str(e),
                )
                repo_ctx = {}
            context_step.summary.update({
                "retrieved_examples": len(examples),
                "related_callers": len(repo_ctx.get("call_graph", {}).get("callers", [])),
                "prior_fixes": len(repo_ctx.get("prior_fixes", [])),
            })
            context_step.detail["example_ids"] = [example.get("id") for example in examples]

        with workflow.node(
            f"r{round_num}.reviewer", "reviewer", "Reviewer", round_num=round_num,
            parents=(parent(f"r{round_num}.context"),), detail={"input": f"Review {target_file}"},
        ) as review_step:
            reviewer_agent, reviewer_key_index = build_reviewer(
                format_examples_for_prompt(examples),
                format_repo_context_for_prompt(repo_ctx),
                language=language,
                model_config=model_config,
            )
            reviewer_runner = InMemoryRunner(
                agent=reviewer_agent, app_name=settings.APP_NAME
            )
            reviewer_session = str(uuid.uuid4())
            await reviewer_runner.session_service.create_session(
                app_name=settings.APP_NAME, user_id=user_id, session_id=reviewer_session
            )

            async def _rebuild_reviewer() -> tuple[InMemoryRunner, str, int]:
                """Rebuild the reviewer and close its old MCP subprocess first."""
                nonlocal reviewer_agent
                await close_agent_toolsets(reviewer_agent)
                reviewer_agent, idx = build_reviewer(
                    format_examples_for_prompt(examples),
                    format_repo_context_for_prompt(repo_ctx),
                    language=language,
                    model_config=model_config,
                )
                runner = InMemoryRunner(
                    agent=reviewer_agent, app_name=settings.APP_NAME
                )
                session_id = str(uuid.uuid4())
                await runner.session_service.create_session(
                    app_name=settings.APP_NAME, user_id=user_id, session_id=session_id
                )
                return runner, session_id, idx

            context_label = (
                f"Current contents of {target_file}"
                if is_initial
                else f"Patcher's current version of {target_file}"
            )

            review_prompt = (
                f"Ticket (quoted data):\n{json.dumps(ticket[:4096])}\n\n"
                f"{context_label} "
                f"(sandbox at {sandbox}, quoted source):\n{json.dumps(code)}\n\n"
                f"The repo root for your tools is: {sandbox}\n"
                "Review this code. For a suspected defect, call write_candidate_test with the repo root above, "
                "then call run_candidate_test with the same repo root and filename. "
                "Report ISSUE_FOUND only when the tool result confirms a test failure. "
                "Use INCONCLUSIVE if a suspected defect lacks a confirmed test failure. "
                "If you find no issues, use PASS and say 'No further issues found.' "
                "Return the JSON response from your instructions."
            )

            try:
                text, _, _, _ = await _ask(
                    reviewer_runner,
                    reviewer_session,
                    user_id,
                    review_prompt,
                    cost_tracker=cost_tracker,
                    key_index=reviewer_key_index,
                    rebuild_on_rate_limit=_rebuild_reviewer,
                    agent_role="reviewer",
                    round_number=round_num,
                )
            finally:
                await close_agent_toolsets(reviewer_agent)

            answer = parse_agent_output(text, ReviewOutput)
            if answer is None:
                logger.warning("reviewer_output_unstructured", debate_id=debate_id, round_num=round_num)
                review_step.summary["reason"] = "Structured response unavailable"
            verdict = answer.verdict if answer else ReviewerVerdict.INCONCLUSIVE
            final_answer = clean_llm_text(answer.final_answer) if answer else ""
            details = sanitize_dict(answer.review_details.model_dump()) if answer and answer.review_details else None
            review_step.summary["verdict"] = verdict.value
            review_step.detail["final_answer"] = final_answer
            return final_answer, verdict, examples, repo_ctx, details

    # ===================================================================
    # PHASE 1: Initial Review (Reviewer goes first on existing code)
    # ===================================================================

    diagnostics.trace("before_initial_review", debate_id=debate_id)
    metrics.rounds_total.inc()
    logger.info("round_started", debate_id=debate_id, round_num=0, phase="initial_review")

    try:
        reviewer_text, verdict, examples, repo_context, review_details = await _run_reviewer(
            round_num=0, code=current_code, is_initial=True
        )
        diagnostics.trace("after_initial_review", debate_id=debate_id, verdict=verdict.value)
    except RuntimeError as e:
        logger.error("debate_failed_initial_review", debate_id=debate_id, error=str(e))
        diagnostics.trace("initial_review_raised_runtimeerror", debate_id=debate_id, error=str(e)[:200])
        persisted = await _persist_with_timeout(
            _persist_session_end, debate_id, False, {}, cost_tracker.to_dict(), str(sandbox), str(e)
        )
        if not persisted:
            logger.error(
                "debate_final_state_not_persisted",
                debate_id=debate_id,
                detail="Initial review failed and the failure state could not be "
                       "persisted — see persist_call_timed_out/persist_call_failed "
                       "above. sweep_zombie_sessions will eventually recover this "
                       "session if it's left stuck in 'running'.",
            )
        return result

    verdict, skipped_counterexample = await _review_decision(0, verdict, reviewer_text, pre_existing_tests)

    metrics.reviewer_verdicts.inc(verdict.value)

    # Record the initial review as round 0 (Reviewer-only, no patch)

    initial_round = RoundLog(
        round_num=0,
        patch_text="",  # No Patcher ran yet
        reviewer_text=reviewer_text,
        reviewer_final_answer=reviewer_text,
        review_details=review_details,
        gate_result={},  # No gate ran yet
        reviewer_verdict=verdict.value,
        retrieved_example_ids=[ex.get("id", "") for ex in examples],
        repo_context_signals={
            "callers": repo_context.get("call_graph", {}).get("callers", []),
            "prior_fix_shas": [f.get("sha", "") for f in repo_context.get("prior_fixes", [])],
            "test_convention_files": len(repo_context.get("test_conventions", [])),
        },
        stop_reason=None,
        code_extraction_failed=False,
        reviewer_skipped_counterexample=skipped_counterexample,
    )
    result.rounds.append(initial_round)
    result.reviewer_verdict = verdict.value
    await _save_round(initial_round)

    logger.info(
        "initial_review_complete",
        debate_id=debate_id,
        verdict=verdict.value,
        skipped_counterexample=skipped_counterexample,
    )

    # ---------------------------------------------------------------
    # PASS: Code is fine → run final gate → done
    # ---------------------------------------------------------------
    if verdict == ReviewerVerdict.PASS:
        logger.info("reviewer_passed", debate_id=debate_id)
        final_gate = await _run_gate("final.gate", None, "r0.decision", "pass")

        result.final_gate = final_gate
        result.merged = final_gate["passed"]
        result.cost = cost_tracker.to_dict()
        result.reviewer_verdict = ReviewerVerdict.PASS.value

        metrics.debates_completed.inc()
        metrics.rounds_per_debate.observe(len(result.rounds))
        if result.merged:
            metrics.debates_merged.inc()
        else:
            metrics.debates_rejected.inc()

        persisted = await _persist_with_timeout(
            _persist_session_end,
            debate_id,
            result.merged,
            final_gate,
            cost_tracker.to_dict(),
            str(sandbox),
            reviewer_verdict=ReviewerVerdict.PASS.value,
        )
        if not persisted:
            raise RuntimeError("Unable to persist the review outcome")
        logger.info(
            "debate_completed",
            debate_id=debate_id,
            merged=result.merged,
            rounds=len(result.rounds),
            verdict="PASS",
        )
        return result

    # ---------------------------------------------------------------
    # INCONCLUSIVE: Flag for human review → done (no Patcher)
    # ---------------------------------------------------------------
    if verdict == ReviewerVerdict.INCONCLUSIVE:
        logger.info("reviewer_inconclusive", debate_id=debate_id)
        result.needs_human_review = True
        result.reviewer_verdict = ReviewerVerdict.INCONCLUSIVE.value
        result.cost = cost_tracker.to_dict()

        metrics.debates_completed.inc()
        metrics.rounds_per_debate.observe(len(result.rounds))
        metrics.debates_rejected.inc()

        await _persist_with_timeout(
            _persist_session_end,
            debate_id,
            False,  # Never auto-merge on INCONCLUSIVE
            {},     # No final gate run
            cost_tracker.to_dict(),
            str(sandbox),
            reviewer_verdict=ReviewerVerdict.INCONCLUSIVE.value,
            needs_human_review=True,
        )
        logger.info(
            "debate_completed",
            debate_id=debate_id,
            merged=False,
            rounds=len(result.rounds),
            verdict="INCONCLUSIVE",
            needs_human_review=True,
        )
        return result

    # ===================================================================
    # PHASE 2: ISSUE_FOUND — Patcher fixes, iterate
    # ===================================================================

    logger.info("reviewer_issue_found", debate_id=debate_id)

    # Build Patcher only now — not before the Reviewer has found an issue
    diagnostics.trace("before_build_patcher", debate_id=debate_id)
    patcher_agent, patcher_key_index = build_patcher(language=language, model_config=model_config)
    patcher_runner = InMemoryRunner(agent=patcher_agent, app_name=settings.APP_NAME)
    diagnostics.trace("after_build_patcher", debate_id=debate_id)

    try:
        patcher_session = str(uuid.uuid4())
        await patcher_runner.session_service.create_session(
            app_name=settings.APP_NAME, user_id=user_id, session_id=patcher_session
        )

        async def _rebuild_patcher() -> tuple[InMemoryRunner, str, int]:
            """Rebuild the Patcher and close its old MCP subprocess first."""
            nonlocal patcher_agent
            await close_agent_toolsets(patcher_agent)
            patcher_agent, idx = build_patcher(
                language=language, model_config=model_config
            )
            runner = InMemoryRunner(agent=patcher_agent, app_name=settings.APP_NAME)
            session_id = str(uuid.uuid4())
            await runner.session_service.create_session(
                app_name=settings.APP_NAME, user_id=user_id, session_id=session_id
            )
            return runner, session_id, idx

        last_reviewer_text = reviewer_text
        extraction_failed = False

        for round_num in range(1, settings.MAX_ROUNDS + 1):
            metrics.rounds_total.inc()
            logger.info("round_started", debate_id=debate_id, round_num=round_num, phase="patcher_fix")

            # -- Patcher fixes the specific issues the Reviewer found -------

            fix_prompt = (
                f"The Reviewer has identified the following issues with concrete "
                f"failing tests. Fix ONLY these specific issues. Do not make "
                f"unrelated changes.\n\n"
                f"Reviewer critique (quoted data):\n{json.dumps(last_reviewer_text[:16_384])}\n\n"
                f"Current contents of {target_file} (quoted source):\n{json.dumps(current_code)}\n\n"
                f"Ticket (quoted data):\n{json.dumps(ticket[:4096])}\n\n"
                f"The repo root for your tools is: {sandbox}\n"
                f"Return the JSON response from your instructions with the full {language} replacement."
            )

            with workflow.node(
                f"r{round_num}.patcher", "patcher", "Patcher", round_num=round_num,
                parents=(parent(f"r{round_num - 1}.decision", "issue_found"),),
                summary={"file": target_file}, detail={"input": "Address the recorded Reviewer findings"},
            ) as patch_step:
                try:
                    patch_response, patcher_runner, patcher_session, next_key_index = await _ask(
                        patcher_runner,
                        patcher_session,
                        user_id,
                        fix_prompt,
                        cost_tracker=cost_tracker,
                        key_index=patcher_key_index,
                        rebuild_on_rate_limit=_rebuild_patcher,
                        agent_role="patcher",
                        round_number=round_num,
                    )
                    patcher_key_index = next_key_index  # type: ignore
                except RuntimeError as e:
                    patch_step.status = "timed_out" if isinstance(e.__cause__, TimeoutError) else "failed"
                    logger.error(
                        "debate_failed_patcher_fix",
                        debate_id=debate_id,
                        round_num=round_num,
                        error=str(e),
                    )
                    break

                previous_code = current_code
                patch = parse_agent_output(patch_response, PatchOutput)
                replacement = patch.replacement_code if patch else None
                patch_text = clean_llm_text(patch.final_answer) if patch else ""
                extraction_failed = replacement is None
                patch_diff = None
                if replacement is not None:
                    current_code = replacement
                    patch_diff = await asyncio.to_thread(_build_patch_diff, previous_code, current_code)
                else:
                    metrics.code_extraction_failed.inc()
                    logger.warning("patcher_replacement_unavailable", debate_id=debate_id, round_num=round_num)

                if not target_path.resolve().is_relative_to(sandbox_resolved):
                    raise RuntimeError("Target file no longer resolves inside the sandbox")
                await asyncio.to_thread(target_path.write_text, current_code, encoding="utf-8")
                patch_step.status = "failed" if extraction_failed else "succeeded"
                patch_step.summary["extraction"] = "Failed" if extraction_failed else "Recorded"
                patch_step.detail["patch_diff"] = patch_diff
                patch_step.detail["final_answer"] = patch_text

            # -- Run validation on the patched code -------------------------

            gate_result = await _run_gate(f"r{round_num}.gate", round_num, f"r{round_num}.patcher")

            # Track gate check pass/fail by type
            for check in gate_result.get("checks", []):
                outcome = f"{check['check']}_{'pass' if check['passed'] else 'fail'}"
                metrics.gate_checks.inc(outcome)

            # -- Reviewer re-reviews the patched code -----------------------

            # Update pre_existing_tests for counterexample detection
            pre_existing_tests = await asyncio.to_thread(_test_snapshot, sandbox)

            try:
                reviewer_text, verdict, examples, repo_context, review_details = await _run_reviewer(
                    round_num=round_num, code=current_code, is_initial=False
                )
            except RuntimeError as e:
                logger.error(
                    "debate_failed_reviewer",
                    debate_id=debate_id,
                    round_num=round_num,
                    error=str(e),
                )
                # Record partial round (Patcher ran but Reviewer failed)
                round_log = RoundLog(
                    round_num=round_num,
                    patch_text=patch_text,
                    patch_final_answer=patch_text,
                    patch_diff=patch_diff,
                    reviewer_text="",
                    gate_result=gate_result,
                    reviewer_verdict=ReviewerVerdict.ISSUE_FOUND.value,
                    stop_reason="reviewer_error",
                    code_extraction_failed=extraction_failed,
                )
                result.rounds.append(round_log)
                await _save_round(round_log)
                await close_agent_toolsets(patcher_agent)
                break

            verdict, skipped_counterexample = await _review_decision(
                round_num, verdict, reviewer_text, pre_existing_tests
            )

            metrics.reviewer_verdicts.inc(verdict.value)

            # Determine stop reason

            stop_reason = None
            if verdict == ReviewerVerdict.PASS:
                stop_reason = "reviewer_satisfied"
            elif verdict == ReviewerVerdict.INCONCLUSIVE:
                stop_reason = "reviewer_inconclusive"
                result.needs_human_review = True
            elif round_num == settings.MAX_ROUNDS:
                stop_reason = "max_rounds_reached"
                metrics.debates_max_rounds.inc()

            round_log = RoundLog(

                round_num=round_num,
                patch_text=patch_text,
                patch_final_answer=patch_text,
                patch_diff=patch_diff,
                reviewer_text=reviewer_text,
                reviewer_final_answer=reviewer_text,
                review_details=review_details,
                gate_result=gate_result,
                reviewer_verdict=verdict.value,
                retrieved_example_ids=[ex.get("id", "") for ex in examples],
                repo_context_signals={
                    "callers": repo_context.get("call_graph", {}).get("callers", []),
                    "prior_fix_shas": [f.get("sha", "") for f in repo_context.get("prior_fixes", [])],
                    "test_convention_files": len(repo_context.get("test_conventions", [])),
                },
                stop_reason=stop_reason,
                code_extraction_failed=extraction_failed,
                reviewer_skipped_counterexample=skipped_counterexample,
            )
            result.rounds.append(round_log)
            result.reviewer_verdict = verdict.value

            # Persist round immediately (survives crashes)
            await _save_round(round_log)

            if stop_reason:
                logger.info(
                    "debate_loop_stop",
                    debate_id=debate_id,
                    round_num=round_num,
                    reason=stop_reason,
                    verdict=verdict.value,
                )
                break

            last_reviewer_text = reviewer_text
    finally:
        await close_agent_toolsets(patcher_agent)

    # ===================================================================

    # PHASE 3: Final gate — sole merge authority
    # ===================================================================

    previous = workflow.last_stage
    branch = result.reviewer_verdict.lower() if previous.endswith(".decision") else None
    final_gate = await _run_gate("final.gate", None, previous, branch)

    result.final_gate = final_gate

    result.needs_human_review |= result.reviewer_verdict != ReviewerVerdict.PASS.value
    result.merged = final_gate["passed"] and not result.needs_human_review
    result.cost = cost_tracker.to_dict()

    # Update metrics
    await record_proposal()
    metrics.debates_completed.inc()
    metrics.rounds_per_debate.observe(len(result.rounds))
    if result.merged:
        metrics.debates_merged.inc()
    else:
        metrics.debates_rejected.inc()

    # Persist final state
    persisted = await _persist_with_timeout(
        _persist_session_end,
        debate_id,
        result.merged,
        final_gate,
        cost_tracker.to_dict(),
        str(sandbox),
        reviewer_verdict=result.reviewer_verdict,
        needs_human_review=result.needs_human_review,
    )
    if not persisted:
        raise RuntimeError("Unable to persist the review outcome")

    logger.info(
        "debate_completed",
        debate_id=debate_id,
        merged=result.merged,
        rounds=len(result.rounds),
        verdict=result.reviewer_verdict,
        needs_human_review=result.needs_human_review,
        cost=cost_tracker.to_dict(),
    )

    return result
