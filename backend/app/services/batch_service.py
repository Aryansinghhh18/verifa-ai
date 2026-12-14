import csv
import io
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_fresh_gemini_api_key, get_fresh_gemini_model
from app.core.database import async_session_maker
from app.core.security import decrypt_api_key
from app.evaluators.registry import EvaluationRegistry
from app.models.batch_job import BatchJob
from app.models.chatbot import Chatbot
from app.models.evaluation import Evaluation
from app.models.evaluation_metric import EvaluationMetric
from app.schemas.batch import (
    BatchJobProgress,
    BatchJobResponse,
    BatchRowResult,
    BatchSummary,
)
from app.services.chatbot_client import (
    GEMINI_AUTH_FAILED_MSG,
    GEMINI_MISSING_KEY_MSG,
    ChatbotClient,
    ChatbotClientError,
    classify_gemini_error,
    is_gemini_endpoint,
    is_placeholder_api_key,
)

logger = logging.getLogger("verifa.services.batch")

MAX_BATCH_ROWS = 500
MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB


def validate_and_parse_csv(
    file_bytes: bytes, max_rows: int = MAX_BATCH_ROWS, require_response: bool = True
) -> List[Dict[str, str]]:
    """Validates and parses CSV bytes into a list of row dictionaries.

    Expected columns:
        - prompt (or question, input) — always required
        - response (or answer, output) — required only for offline CSV mode; ignored in live API mode
        - reference (optional, or evidence, context)
    """
    if not file_bytes or len(file_bytes) == 0:
        raise ValueError("The uploaded CSV file is empty.")

    if len(file_bytes) > MAX_FILE_SIZE_BYTES:
        raise ValueError("File size exceeds maximum permitted limit (5MB).")

    try:
        # Decode UTF-8 (handling BOM if present)
        text_content = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text_content = file_bytes.decode("latin-1")
        except Exception:
            raise ValueError("Unable to decode CSV file. Ensure it is UTF-8 encoded text.")

    # Read CSV
    stream = io.StringIO(text_content.strip())
    reader = csv.reader(stream)
    try:
        first_row = next(reader)
    except StopIteration:
        raise ValueError("CSV file has no data rows.")

    # Detect header columns (case-insensitive)
    lower_first = [col.strip().lower() for col in first_row]

    prompt_idx = -1
    response_idx = -1
    ref_idx = -1

    for idx, col in enumerate(lower_first):
        if col in ("prompt", "question", "input", "query", "user_prompt"):
            prompt_idx = idx
        elif col in ("response", "answer", "output", "chatbot_response", "completion"):
            response_idx = idx
        elif col in ("reference", "evidence", "context", "ground_truth", "source"):
            ref_idx = idx

    if prompt_idx == -1 or (require_response and response_idx == -1):
        missing = []
        if prompt_idx == -1:
            missing.append("prompt")
        if require_response and response_idx == -1:
            missing.append("response")
        expected_cols = (
            "at least 'prompt' and 'response' (optional: 'reference')"
            if require_response
            else "at least 'prompt' (optional: 'reference')"
        )
        raise ValueError(
            f"Missing required columns in CSV: {', '.join(missing)}. "
            f"Found header: {first_row}. Expected {expected_cols}."
        )

    data_rows = list(reader)
    parsed_rows: List[Dict[str, str]] = []

    for line_num, row in enumerate(data_rows, start=2):
        if not row or all(c.strip() == "" for c in row):
            continue  # skip completely blank rows

        required_max_idx = max(prompt_idx, response_idx) if require_response else prompt_idx
        if len(row) <= required_max_idx:
            continue  # skip malformed truncated rows

        prompt_val = row[prompt_idx].strip()
        # CRITICAL: In live API mode (require_response=False), never read or carry over CSV response values
        response_val = row[response_idx].strip() if require_response and response_idx != -1 else ""
        ref_val = row[ref_idx].strip() if ref_idx != -1 and len(row) > ref_idx else ""

        if require_response and not prompt_val and not response_val:
            continue
        if not require_response and not prompt_val:
            continue

        if not prompt_val:
            raise ValueError(f"Row {line_num} has an empty prompt.")
        if require_response and not response_val:
            raise ValueError(f"Row {line_num} has an empty response.")

        parsed_rows.append({
            "prompt": prompt_val,
            "response": response_val,
            "reference": ref_val or None
        })

        if len(parsed_rows) > max_rows:
            raise ValueError(f"CSV contains more than the maximum allowed {max_rows} rows.")

    if not parsed_rows:
        empty_msg = (
            "CSV contains no valid prompt-response rows."
            if require_response
            else "CSV contains no valid prompt rows."
        )
        raise ValueError(empty_msg)

    return parsed_rows


class BatchService:
    """Handles execution and querying of asynchronous batch evaluation jobs."""

    def __init__(self, db: AsyncSession, eval_registry: EvaluationRegistry):
        self.db = db
        self.eval_registry = eval_registry

    async def validate_batch_target(
        self,
        user_id: str,
        chatbot_id: Optional[str],
        evaluation_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validates target API credentials and readiness BEFORE starting a batch job."""
        mode = (evaluation_mode or "").strip().lower()
        client = ChatbotClient()

        if mode == "gemini":
            api_key = get_fresh_gemini_api_key()
            model = get_fresh_gemini_model()
            endpoint_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            await client.validate_gemini_api_key(endpoint_url=endpoint_url, api_key=api_key)
            return {
                "mode": "gemini",
                "is_gemini": True,
                "endpoint_url": endpoint_url,
                "api_key": api_key,
                "http_method": "POST",
                "request_template": '{"contents": [{"parts": [{"text": "{{prompt}}"}]}]}',
                "response_json_path": "candidates[0].content.parts[0].text",
                "custom_headers": {},
            }

        if chatbot_id and mode != "offline":
            stmt = select(Chatbot).where(
                Chatbot.id == chatbot_id,
                Chatbot.user_id == user_id,
            )
            res = await self.db.execute(stmt)
            chatbot = res.scalar_one_or_none()
            if not chatbot:
                raise ChatbotClientError(
                    "Selected chatbot connection not found.",
                    status_code=404,
                    error_code="not_found",
                )

            is_gemini = is_gemini_endpoint(chatbot.api_endpoint, chatbot.name)
            plain_key = decrypt_api_key(chatbot.encrypted_api_key) if chatbot.encrypted_api_key else ""

            custom_headers: Dict[str, str] = {}
            if chatbot.custom_headers_json:
                try:
                    custom_headers = json.loads(chatbot.custom_headers_json)
                except Exception:
                    custom_headers = {}

            if is_gemini:
                if is_placeholder_api_key(plain_key):
                    env_key = get_fresh_gemini_api_key()
                    if not is_placeholder_api_key(env_key):
                        plain_key = env_key
                await client.validate_gemini_api_key(
                    endpoint_url=chatbot.api_endpoint,
                    api_key=plain_key,
                )
            else:
                has_auth_header = any(
                    k.lower() in ("authorization", "x-api-key", "api-key")
                    for k in custom_headers
                )
                if is_placeholder_api_key(plain_key) and not has_auth_header:
                    raise ChatbotClientError(
                        "Chatbot API Key Missing. Please configure an API key for the selected chatbot before starting Batch Evaluation.",
                        status_code=400,
                        error_code="missing_key",
                    )

            return {
                "mode": "chatbot",
                "is_gemini": is_gemini,
                "endpoint_url": chatbot.api_endpoint,
                "api_key": plain_key,
                "http_method": chatbot.http_method or "POST",
                "request_template": chatbot.request_template,
                "response_json_path": chatbot.response_json_path,
                "custom_headers": custom_headers,
            }

        return {"mode": "offline", "is_gemini": False}

    async def create_batch_job(
        self,
        user_id: str,
        file_name: str,
        total_cases: int,
        chatbot_id: Optional[str] = None
    ) -> BatchJob:
        """Initializes and persists a new BatchJob record."""
        batch_job = BatchJob(
            user_id=user_id,
            chatbot_id=chatbot_id,
            file_name=file_name,
            total_cases=total_cases,
            completed_cases=0,
            failed_cases=0,
            status="processing"
        )
        self.db.add(batch_job)
        await self.db.commit()
        await self.db.refresh(batch_job)
        return batch_job

    @staticmethod
    async def process_batch_background(
        batch_job_id: str,
        user_id: str,
        chatbot_id: Optional[str],
        rows: List[Dict[str, str]],
        eval_registry: EvaluationRegistry,
        target_config: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Asynchronously evaluates all rows in a batch job and saves results to DB."""
        mode = (target_config or {}).get("mode", "offline")
        is_live_mode = mode in ("gemini", "chatbot")
        is_gemini = bool((target_config or {}).get("is_gemini", False))
        chatbot_client = ChatbotClient() if is_live_mode else None

        logger.info(
            f"Starting background batch processing for job {batch_job_id} "
            f"(mode={mode}, cases={len(rows)})..."
        )
        start_time = time.perf_counter()

        async with async_session_maker() as session:
            try:
                aborted_on_auth = False

                # Process row by row
                for idx, row in enumerate(rows):
                    row_prompt = row["prompt"]
                    row_ref = row.get("reference")
                    row_response = "" if is_live_mode else row["response"]
                    row_latency_ms = 0.0
                    row_status_code = 200

                    try:
                        if is_live_mode and chatbot_client and target_config:
                            row_response, row_status_code, row_latency_ms = await chatbot_client.call_chatbot(
                                endpoint_url=target_config["endpoint_url"],
                                encrypted_api_key=target_config.get("api_key", ""),
                                prompt=row_prompt,
                                http_method=target_config.get("http_method", "POST"),
                                request_template=target_config.get("request_template"),
                                response_json_path=target_config.get("response_json_path"),
                                custom_headers=target_config.get("custom_headers"),
                            )
                            if not row_response or not row_response.strip():
                                raise ChatbotClientError(
                                    "Chatbot returned an empty response.",
                                    status_code=502,
                                    error_code="empty_response",
                                )

                        # Reuse the existing Phase 3 EvaluationRegistry and HHEM model
                        metric_results = await eval_registry.evaluate_metrics(
                            requested_metrics=["hallucination", "latency"],
                            prompt=row_prompt,
                            chatbot_response=row_response,
                            reference_evidence=row_ref,
                            latency_ms=row_latency_ms
                        )

                        # Create evaluation record
                        ev = Evaluation(
                            user_id=user_id,
                            chatbot_id=chatbot_id,
                            batch_job_id=batch_job_id,
                            prompt=row_prompt,
                            reference_evidence=row_ref,
                            chatbot_response=row_response,
                            status_code=row_status_code,
                            response_latency_ms=round(row_latency_ms, 1),
                            status="success"
                        )
                        session.add(ev)
                        await session.flush()

                        for m_type, m_res in metric_results.items():
                            metric_row = EvaluationMetric(
                                evaluation_id=ev.id,
                                metric_type=m_type,
                                raw_score=m_res.raw_score,
                                normalized_score=m_res.normalized_score,
                                risk_level=m_res.risk_level,
                                status=m_res.status,
                                label=m_res.label,
                                details_json=json.dumps(m_res.details)
                            )
                            session.add(metric_row)

                        # Update batch progress in DB
                        stmt_update = select(BatchJob).where(BatchJob.id == batch_job_id)
                        job_res = await session.execute(stmt_update)
                        job = job_res.scalar_one_or_none()
                        if job:
                            job.completed_cases += 1
                        await session.commit()

                    except Exception as err:
                        err_status_code = getattr(err, "status_code", None) or 500
                        err_code = getattr(err, "error_code", None)
                        err_msg = str(err)

                        if is_live_mode and is_gemini and isinstance(err, ChatbotClientError):
                            if err_code == "auth_failed":
                                err_msg = GEMINI_AUTH_FAILED_MSG
                                aborted_on_auth = True
                            elif err_code == "rate_limited":
                                err_msg = (
                                    "Gemini API rate limit exceeded or quota exhausted. "
                                    "Please wait and try again later."
                                )
                            elif err_code == "missing_key":
                                err_msg = GEMINI_MISSING_KEY_MSG
                                aborted_on_auth = True

                        logger.error(f"Error evaluating batch row {idx}: {err_msg}")

                        # Never store CSV response fallback on live failure
                        ev_err = Evaluation(
                            user_id=user_id,
                            chatbot_id=chatbot_id,
                            batch_job_id=batch_job_id,
                            prompt=row_prompt,
                            reference_evidence=row_ref,
                            chatbot_response="" if is_live_mode else row_response,
                            status_code=err_status_code,
                            response_latency_ms=0.0,
                            status="error",
                            error_message=err_msg
                        )
                        session.add(ev_err)
                        stmt_update = select(BatchJob).where(BatchJob.id == batch_job_id)
                        job_res = await session.execute(stmt_update)
                        job = job_res.scalar_one_or_none()
                        if job:
                            job.failed_cases += 1
                        await session.commit()

                        if aborted_on_auth:
                            logger.warning(f"Aborting batch job {batch_job_id} due to Gemini authentication failure.")
                            break

                # Mark completed or failed
                elapsed = time.perf_counter() - start_time
                stmt_final = select(BatchJob).where(BatchJob.id == batch_job_id)
                res_final = await session.execute(stmt_final)
                final_job = res_final.scalar_one_or_none()
                if final_job:
                    if aborted_on_auth or (final_job.completed_cases == 0 and final_job.failed_cases > 0):
                        final_job.status = "failed"
                    else:
                        final_job.status = "completed"
                    final_job.completed_at = datetime.now(timezone.utc)
                    await session.commit()
                logger.info(
                    f"Batch job {batch_job_id} finished with status='{final_job.status if final_job else 'unknown'}' "
                    f"in {elapsed:.2f}s."
                )

            except Exception as e:
                logger.error(f"Fatal error in batch job {batch_job_id}: {str(e)}", exc_info=True)
                stmt_err = select(BatchJob).where(BatchJob.id == batch_job_id)
                res_err = await session.execute(stmt_err)
                job = res_err.scalar_one_or_none()
                if job:
                    job.status = "failed"
                    await session.commit()

    async def get_batch_job_detail(
        self, batch_job_id: str, user_id: str
    ) -> Optional[BatchJobResponse]:
        """Retrieves batch job status, summary analytics, and all row results."""
        stmt = (
            select(BatchJob)
            .options(
                selectinload(BatchJob.evaluations).selectinload(Evaluation.metrics),
                selectinload(BatchJob.user)
            )
            .where(
                BatchJob.id == batch_job_id,
                BatchJob.user_id == user_id
            )
        )
        res = await self.db.execute(stmt)
        job = res.scalar_one_or_none()
        if not job:
            return None

        chatbot_name = "Offline / Benchmark CSV"
        if job.chatbot_id:
            cb_stmt = select(Chatbot).where(Chatbot.id == job.chatbot_id)
            cb_res = await self.db.execute(cb_stmt)
            cb = cb_res.scalar_one_or_none()
            if cb:
                chatbot_name = cb.name

        results: List[BatchRowResult] = []
        scores: List[float] = []
        low_count = 0
        med_count = 0
        high_count = 0

        sorted_evals = sorted(job.evaluations, key=lambda x: x.created_at or datetime.min)

        if not job.chatbot_id and any(
            (ev.response_latency_ms or 0.0) > 0 or "gemini" in (ev.error_message or "").lower()
            for ev in sorted_evals
        ):
            chatbot_name = "Google Gemini API"

        job_error_message: Optional[str] = None
        if job.status == "failed" or job.failed_cases > 0:
            job_error_message = next(
                (ev.error_message for ev in sorted_evals if ev.error_message),
                None,
            )

        for idx, ev in enumerate(sorted_evals, start=1):
            h_metric = next((m for m in ev.metrics if m.metric_type == "hallucination"), None)
            score = h_metric.raw_score if h_metric else None
            risk = h_metric.risk_level if h_metric else "unknown"

            if score is not None:
                scores.append(score)
                if risk == "low":
                    low_count += 1
                elif risk == "medium":
                    med_count += 1
                elif risk == "high":
                    high_count += 1

            results.append(
                BatchRowResult(
                    row_index=idx,
                    prompt=ev.prompt,
                    response=ev.chatbot_response,
                    reference=ev.reference_evidence,
                    hhem_score=score,
                    risk_level=risk,
                    status=ev.status,
                    error_message=ev.error_message
                )
            )

        avg_score = round(sum(scores) / len(scores), 4) if scores else None

        processing_seconds = 0.0
        if job.completed_at and job.created_at:
            processing_seconds = round((job.completed_at - job.created_at).total_seconds(), 2)

        summary = BatchSummary(
            total_cases=job.total_cases,
            completed_cases=job.completed_cases,
            failed_cases=job.failed_cases,
            average_hhem_score=avg_score,
            low_risk_count=low_count,
            medium_risk_count=med_count,
            high_risk_count=high_count,
            processing_time_seconds=processing_seconds,
            risk_breakdown={
                "low": low_count,
                "medium": med_count,
                "high": high_count,
            },
            total_latency_seconds=processing_seconds,
        )

        return BatchJobResponse(
            id=job.id,
            chatbot_id=job.chatbot_id,
            chatbot_name=chatbot_name,
            file_name=job.file_name,
            status=job.status,
            total_cases=job.total_cases,
            completed_cases=job.completed_cases,
            failed_cases=job.failed_cases,
            created_at=job.created_at,
            completed_at=job.completed_at,
            error_message=job_error_message,
            summary=summary,
            results=results
        )

    async def get_batch_job_progress(
        self, batch_job_id: str, user_id: str
    ) -> Optional[BatchJobProgress]:
        """Returns lightweight progress metrics for polling."""
        stmt = select(BatchJob).where(
            BatchJob.id == batch_job_id,
            BatchJob.user_id == user_id
        )
        res = await self.db.execute(stmt)
        job = res.scalar_one_or_none()
        if not job:
            return None

        total = max(1, job.total_cases)
        processed = job.completed_cases + job.failed_cases
        percentage = round(min(100.0, (processed / total) * 100.0), 1)

        job_error_message: Optional[str] = None
        if job.status == "failed" or job.failed_cases > 0:
            err_stmt = (
                select(Evaluation.error_message)
                .where(
                    Evaluation.batch_job_id == job.id,
                    Evaluation.status == "error",
                    Evaluation.error_message.isnot(None),
                )
                .limit(1)
            )
            err_res = await self.db.execute(err_stmt)
            job_error_message = err_res.scalar_one_or_none()

        return BatchJobProgress(
            id=job.id,
            job_id=job.id,
            status=job.status,
            total_cases=job.total_cases,
            completed_cases=job.completed_cases,
            failed_cases=job.failed_cases,
            progress_percentage=percentage,
            error_message=job_error_message,
        )

    async def generate_csv_report(self, batch_job_id: str, user_id: str) -> str:
        """Generates downloadable CSV text from completed batch evaluation results."""
        detail = await self.get_batch_job_detail(batch_job_id, user_id)
        if not detail:
            raise ValueError("Batch job not found.")

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "row_index",
            "prompt",
            "response",
            "reference",
            "hhem_consistency_score",
            "risk_level",
            "status",
            "error_message"
        ])

        for row in detail.results:
            writer.writerow([
                row.row_index,
                row.prompt,
                row.response,
                row.reference or "",
                f"{row.hhem_score:.4f}" if row.hhem_score is not None else "",
                row.risk_level,
                row.status,
                row.error_message or ""
            ])

        return output.getvalue()
