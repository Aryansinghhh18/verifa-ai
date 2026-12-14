"""Tests for Gemini API Key Validation & Live Execution in Batch Evaluation.

Covers all required testing scenarios:
1. Gemini API key configured and valid -> Batch Evaluation generates live responses and evaluates with HHEM (ignoring CSV response column).
2. Gemini API key removed -> Batch Evaluation stops pre-flight with exact missing key error.
3. Gemini API key empty / whitespace -> Batch Evaluation stops pre-flight with exact missing key error.
4. Gemini API key invalid -> Batch Evaluation stops pre-flight with exact authentication error.
5. Gemini API unavailable or rate-limited (pre-flight and mid-batch) -> Stops/fails with API error and NEVER falls back to CSV answers.
6. Gemini API key restored -> Batch Evaluation immediately resumes working normally.
7. Gemini chatbot selected via chatbot_id -> Validates chatbot API key and rejects empty/invalid keys.
"""
import json
import os
import sys
import uuid
import httpx
import pytest
from httpx import AsyncClient, ASGITransport

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.main import app, lifespan
from app.services.chatbot_client import (
    GEMINI_AUTH_FAILED_MSG,
    GEMINI_MISSING_KEY_MSG,
)


def _install_mock_gemini_httpx(monkeypatch, handler):
    """Patches httpx.AsyncClient in chatbot_client to route requests through MockTransport."""
    real_async_client = httpx.AsyncClient
    mock_transport = httpx.MockTransport(handler)

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = mock_transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.services.chatbot_client.httpx.AsyncClient", _client_factory)


@pytest.mark.asyncio
async def test_batch_gemini_validation_scenarios(monkeypatch):
    """End-to-end test covering Scenarios 1 through 6 for Gemini Batch Evaluation."""
    VALID_KEY = "AIzaTestValidGeminiKey1234567890"
    INVALID_KEY = "AIzaInvalidGeminiKey0000000000"

    api_state = {"mode": "normal"}  # "normal" | "rate_limit_all" | "unavailable" | "rate_limit_generate"

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key", "")

        if api_state["mode"] == "unavailable":
            return httpx.Response(503, json={"error": {"code": 503, "message": "Service temporarily unavailable"}})

        if api_state["mode"] == "rate_limit_all":
            return httpx.Response(429, json={"error": {"code": 429, "message": "Quota exceeded"}})

        if key != VALID_KEY:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": "API key not valid. Please pass a valid API key.",
                        "status": "INVALID_ARGUMENT",
                        "details": [{"reason": "API_KEY_INVALID"}],
                    }
                },
            )

        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [{"name": "models/gemini-2.5-flash"}]})

        if request.method == "POST" and ":generateContent" in request.url.path:
            if api_state["mode"] == "rate_limit_generate":
                return httpx.Response(429, json={"error": {"code": 429, "message": "Rate limit exceeded"}})

            body = json.loads(request.content.decode("utf-8"))
            prompt_text = body["contents"][0]["parts"][0]["text"]
            if "Eiffel Tower" in prompt_text:
                answer = "LIVE_GEMINI_ANSWER: The Eiffel Tower is located in Paris, France."
            else:
                answer = f"LIVE_GEMINI_ANSWER: Grounded response for {prompt_text}"

            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": answer}]}}
                    ]
                },
            )

        return httpx.Response(404, json={"error": {"message": "Not found"}})

    _install_mock_gemini_httpx(monkeypatch, gemini_handler)

    async with lifespan(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            test_email = f"gemini_batch_{uuid.uuid4().hex[:8]}@verifa.ai"
            res_reg = await client.post(
                "/api/v1/auth/register",
                json={
                    "email": test_email,
                    "password": "Password123!",
                    "full_name": "Gemini Batch Tester",
                },
            )
            assert res_reg.status_code == 201
            auth_headers = {"Authorization": f"Bearer {res_reg.json()['access_token']}"}

            # CSV contains a deceptive 'response' column that MUST BE IGNORED in Gemini mode,
            # plus a prompts-only CSV without 'response' column.
            csv_with_decoy_response = (
                "prompt,response,reference\n"
                '"Where is the Eiffel Tower?","DECOY_CSV_ANSWER_SHOULD_NEVER_APPEAR","The Eiffel Tower is in Paris, France."\n'
            ).encode("utf-8")

            csv_prompts_only = (
                "prompt,reference\n"
                '"Where is the Eiffel Tower?","The Eiffel Tower is in Paris, France."\n'
            ).encode("utf-8")

            # --- Scenario 2: Gemini API key removed ---
            monkeypatch.delenv("GEMINI_API_KEY", raising=False)
            res_missing = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("batch.csv", csv_with_decoy_response, "text/csv")},
                data={"evaluation_mode": "gemini"},
                headers=auth_headers,
            )
            assert res_missing.status_code == 400
            assert res_missing.json()["detail"] == GEMINI_MISSING_KEY_MSG

            # --- Scenario 3: Gemini API key empty / whitespace ---
            monkeypatch.setenv("GEMINI_API_KEY", "   ")
            res_empty = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("batch.csv", csv_with_decoy_response, "text/csv")},
                data={"evaluation_mode": "gemini"},
                headers=auth_headers,
            )
            assert res_empty.status_code == 400
            assert res_empty.json()["detail"] == GEMINI_MISSING_KEY_MSG

            # --- Scenario 4: Gemini API key invalid ---
            monkeypatch.setenv("GEMINI_API_KEY", INVALID_KEY)
            res_invalid = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("batch.csv", csv_with_decoy_response, "text/csv")},
                data={"evaluation_mode": "gemini"},
                headers=auth_headers,
            )
            assert res_invalid.status_code == 400
            assert res_invalid.json()["detail"] == GEMINI_AUTH_FAILED_MSG

            # --- Scenario 5a: Gemini API rate-limited / unavailable at pre-flight ---
            monkeypatch.setenv("GEMINI_API_KEY", VALID_KEY)
            api_state["mode"] = "rate_limit_all"
            res_429 = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("batch.csv", csv_with_decoy_response, "text/csv")},
                data={"evaluation_mode": "gemini"},
                headers=auth_headers,
            )
            assert res_429.status_code == 429
            assert "rate limit" in res_429.json()["detail"].lower()

            api_state["mode"] = "unavailable"
            res_503 = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("batch.csv", csv_with_decoy_response, "text/csv")},
                data={"evaluation_mode": "gemini"},
                headers=auth_headers,
            )
            assert res_503.status_code == 503
            assert "unavailable" in res_503.json()["detail"].lower()

            # --- Scenario 5b: Mid-batch failure never falls back to CSV responses ---
            api_state["mode"] = "rate_limit_generate"
            res_mid_fail = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("batch.csv", csv_with_decoy_response, "text/csv")},
                data={"evaluation_mode": "gemini"},
                headers=auth_headers,
            )
            assert res_mid_fail.status_code == 202
            mid_job_id = res_mid_fail.json()["id"]

            res_mid_detail = await client.get(f"/api/v1/batch/{mid_job_id}", headers=auth_headers)
            assert res_mid_detail.status_code == 200
            mid_data = res_mid_detail.json()
            assert mid_data["status"] == "failed"
            assert mid_data["failed_cases"] == 1
            assert mid_data["completed_cases"] == 0
            assert "rate limit" in (mid_data["error_message"] or "").lower()
            assert mid_data["results"][0]["status"] == "error"
            assert mid_data["results"][0]["response"] == ""
            assert "DECOY_CSV_ANSWER" not in str(mid_data)

            # --- Scenario 1 & 6: Valid / Restored Gemini API key works normally ---
            api_state["mode"] = "normal"
            monkeypatch.setenv("GEMINI_API_KEY", VALID_KEY)

            # Works with CSV containing decoy response (ignores decoy, uses live Gemini response)
            res_ok = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("batch.csv", csv_with_decoy_response, "text/csv")},
                data={"evaluation_mode": "gemini"},
                headers=auth_headers,
            )
            assert res_ok.status_code == 202
            ok_job_id = res_ok.json()["id"]

            res_ok_detail = await client.get(f"/api/v1/batch/{ok_job_id}", headers=auth_headers)
            assert res_ok_detail.status_code == 200
            ok_data = res_ok_detail.json()
            assert ok_data["status"] == "completed"
            assert ok_data["completed_cases"] == 1
            assert ok_data["failed_cases"] == 0
            assert ok_data["chatbot_name"] == "Google Gemini API"
            assert "LIVE_GEMINI_ANSWER:" in ok_data["results"][0]["response"]
            assert "DECOY_CSV_ANSWER" not in ok_data["results"][0]["response"]
            assert ok_data["results"][0]["hhem_score"] is not None

            # Also works with prompts-only CSV (no 'response' column at all)
            res_prompts_only = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("prompts.csv", csv_prompts_only, "text/csv")},
                data={"evaluation_mode": "gemini"},
                headers=auth_headers,
            )
            assert res_prompts_only.status_code == 202
            po_detail = await client.get(
                f"/api/v1/batch/{res_prompts_only.json()['id']}", headers=auth_headers
            )
            assert po_detail.status_code == 200
            assert po_detail.json()["status"] == "completed"
            assert "LIVE_GEMINI_ANSWER:" in po_detail.json()["results"][0]["response"]


@pytest.mark.asyncio
async def test_batch_with_registered_gemini_chatbot_validates_key(monkeypatch):
    """Tests selecting a registered Gemini chatbot in Batch Evaluation validates its key and ignores CSV answers."""
    VALID_KEY = "AIzaRegisteredBotValidKey12345"

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key", "")
        if key != VALID_KEY:
            return httpx.Response(
                400,
                json={"error": {"code": 400, "message": "API key not valid.", "status": "INVALID_ARGUMENT"}},
            )
        if request.method == "GET":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Registered Gemini Bot Live Reply"}]}}]},
        )

    _install_mock_gemini_httpx(monkeypatch, gemini_handler)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    async with lifespan(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            test_email = f"gemini_bot_{uuid.uuid4().hex[:8]}@verifa.ai"
            res_reg = await client.post(
                "/api/v1/auth/register",
                json={
                    "email": test_email,
                    "password": "Password123!",
                    "full_name": "Gemini Bot Tester",
                },
            )
            auth_headers = {"Authorization": f"Bearer {res_reg.json()['access_token']}"}

            # 1. Create Gemini chatbot WITHOUT an API key
            res_bot_empty = await client.post(
                "/api/v1/chatbots/",
                json={
                    "name": "Gemini Without Key",
                    "api_endpoint": "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
                    "api_key": "",
                    "request_template": '{"contents": [{"parts": [{"text": "{{prompt}}"}]}]}',
                    "response_json_path": "candidates[0].content.parts[0].text",
                },
                headers=auth_headers,
            )
            assert res_bot_empty.status_code == 201
            bot_empty_id = res_bot_empty.json()["id"]

            csv_bytes = (
                "prompt,response,reference\n"
                '"What is 2+2?","CSV_FALLBACK_4","2 plus 2 equals 4."\n'
            ).encode("utf-8")

            res_missing = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("test.csv", csv_bytes, "text/csv")},
                data={"chatbot_id": bot_empty_id, "evaluation_mode": "chatbot"},
                headers=auth_headers,
            )
            assert res_missing.status_code == 400
            assert res_missing.json()["detail"] == GEMINI_MISSING_KEY_MSG

            # 2. Update chatbot with INVALID API key
            await client.put(
                f"/api/v1/chatbots/{bot_empty_id}",
                json={"api_key": "bad-key-123"},
                headers=auth_headers,
            )
            res_bad = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("test.csv", csv_bytes, "text/csv")},
                data={"chatbot_id": bot_empty_id, "evaluation_mode": "chatbot"},
                headers=auth_headers,
            )
            assert res_bad.status_code == 400
            assert res_bad.json()["detail"] == GEMINI_AUTH_FAILED_MSG

            # 3. Update chatbot with VALID API key -> runs live Gemini call
            await client.put(
                f"/api/v1/chatbots/{bot_empty_id}",
                json={"api_key": VALID_KEY},
                headers=auth_headers,
            )
            res_ok = await client.post(
                "/api/v1/batch/upload",
                files={"file": ("test.csv", csv_bytes, "text/csv")},
                data={"chatbot_id": bot_empty_id, "evaluation_mode": "chatbot"},
                headers=auth_headers,
            )
            assert res_ok.status_code == 202
            detail = await client.get(f"/api/v1/batch/{res_ok.json()['id']}", headers=auth_headers)
            assert detail.status_code == 200
            data = detail.json()
            assert data["status"] == "completed"
            assert data["results"][0]["response"] == "Registered Gemini Bot Live Reply"
            assert "CSV_FALLBACK_4" not in str(data)
