import calendar
import os
import json
import logging
import time
from datetime import date, timedelta
from typing import List, Dict, Any, Optional, Tuple
import httpx

import re

from backend.solver.nlp_date_parser import (
    parse_russian_vacation_text,
    parse_seasonal_fallback_text,
    calculate_slot_days,
    _count_summer_window_days,
)
from backend.date_policy import get_default_planning_year, get_min_allowed_vacation_date

logger = logging.getLogger("llm_service")

PHONE_REGEX = re.compile(r"(?<!\d)(?:\+7|8|7)[\s\.\-]*\(?\d{3}\)?(?:[\s\.\-]*\d){7}(?!\d)")
EMAIL_REGEX = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
MIXED_SEASONAL_HINT_REGEX = re.compile(
    r"(?:оставш\w*|остат\w*|остальн\w*|мороз\w*|жар[ауеыо]\w*|жарк\w*|бархатн\w*|картош\w*|картофел\w*|копк\w*)",
    re.IGNORECASE,
)


def sanitize_prompt_pii(text: str) -> str:
    """
    Strips phone numbers and email addresses to protect employee PII (152-ФЗ)
    before sending prompts to external LLMs.
    """
    if not text:
        return ""
    cleaned = PHONE_REGEX.sub("", text)
    cleaned = EMAIL_REGEX.sub("", cleaned)
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _ensure_env_loaded():
    if not os.environ.get("GEMINI_API_KEY"):
        env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env")
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k and k not in os.environ:
                            os.environ[k] = v

_ensure_env_loaded()

# Lightweight Google AI Studio models (ordered by speed & availability on VPS)
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-lite-latest")
FALLBACK_MODELS = (
    "gemini-flash-lite-latest",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-latest",
)
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
REQUEST_TIMEOUT_SEC = 6.5
MAX_TOTAL_BUDGET_SEC = 14.0
RETRY_BACKOFF_SEC = 0.5
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiFlashService:
    """
    Lightweight Google Gemini Flash-Lite Service with resilient multi-model failover
    and deterministic seasonal fallback when external LLM endpoints are overloaded.
    """

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None):
        _ensure_env_loaded()
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY")
        self.model = model or os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
        self.last_error: Optional[str] = None
        self._backoff_sec = RETRY_BACKOFF_SEC
        self._max_total_budget_sec = MAX_TOTAL_BUDGET_SEC
        self._client = httpx.Client(
            timeout=REQUEST_TIMEOUT_SEC,
            limits=httpx.Limits(max_keepalive_connections=2, max_connections=5),
        )

    def is_available(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    def extract_dates(self, text: str, default_year: Optional[int] = None) -> List[Dict[str, Any]]:
        resolved_year = default_year if default_year is not None else get_default_planning_year()
        slots, _ = self.extract_dates_with_context(text, default_year=resolved_year, remaining_days=36)
        return slots

    def extract_dates_with_context(
        self,
        text: str,
        default_year: Optional[int] = None,
        remaining_days: int = 36,
        limits_config: Optional[Dict[str, Any]] = None,
        region: str = "Республика Хакасия",
    ) -> Tuple[List[Dict[str, Any]], str]:
        """
        Hybrid Date Extraction (backwards-compatible tuple return):
        1. Instant deterministic local regex/parser (0 ms, 0 RAM/tokens).
        2. Google Gemini Flash-Lite with multi-model failover on 404/429/503/5xx/timeout.
        3. Deterministic local seasonal fallback if Gemini is temporarily unavailable.
        """
        result = self.extract_dates_detailed(
            text,
            default_year=default_year,
            remaining_days=remaining_days,
            limits_config=limits_config,
            region=region,
        )
        return result["slots"], result["comment"]

    def extract_dates_detailed(
        self,
        text: str,
        default_year: Optional[int] = None,
        remaining_days: int = 36,
        limits_config: Optional[Dict[str, Any]] = None,
        region: str = "Республика Хакасия",
    ) -> Dict[str, Any]:
        """
        Detailed Hybrid Date Extraction returning source and llm_unavailable flag
        so IntakeAgent can distinguish AI service overload (503/timeout) from parse errors.
        """
        self.last_error = None
        if default_year is None:
            default_year = get_default_planning_year()
        if not text or not text.strip():
            return {"slots": [], "comment": "", "source": "none", "llm_unavailable": False, "error": None}

        # 1. Deterministic First (skip early return only if sentence mixes exact dates with seasonal/remainder phrases)
        fast_slots = parse_russian_vacation_text(text, default_year=default_year)
        has_mixed_seasonal = bool(fast_slots and MIXED_SEASONAL_HINT_REGEX.search(text))
        if fast_slots and not has_mixed_seasonal:
            return {
                "slots": fast_slots,
                "comment": "",
                "source": "deterministic",
                "llm_unavailable": False,
                "error": None,
            }

        # Skip LLM for very short inputs or strings without letters
        clean = text.strip()
        if len(clean) < 4 or not any(ch.isalpha() for ch in clean):
            if fast_slots:
                return {"slots": fast_slots, "comment": "", "source": "deterministic", "llm_unavailable": False, "error": None}
            return {"slots": [], "comment": "", "source": "none", "llm_unavailable": False, "error": None}

        # 2. Gemini API with multi-model failover & bounded time budget
        llm_failed = False
        if self.is_available():
            slots, comment, llm_failed = self._query_gemini_for_dates_ex(
                clean,
                default_year=default_year,
                remaining_days=remaining_days,
                limits_config=limits_config,
                region=region,
            )
            if slots:
                adjusted_slots = self._adjust_ai_slots_for_summer_limit(slots, limits_config)
                return {
                    "slots": adjusted_slots,
                    "comment": comment,
                    "source": "gemini",
                    "llm_unavailable": False,
                    "error": None,
                }
            if not llm_failed:
                if fast_slots:
                    return {"slots": fast_slots, "comment": "", "source": "deterministic", "llm_unavailable": False, "error": None}
                return {
                    "slots": [],
                    "comment": comment,
                    "source": "gemini",
                    "llm_unavailable": False,
                    "error": None,
                }

        # 3. Local deterministic seasonal fallback ONLY when Gemini is unavailable / unconfigured
        fb_slots, fb_comment = parse_seasonal_fallback_text(
            clean,
            default_year=default_year,
            remaining_days=remaining_days,
            limits_config=limits_config,
        )
        if fb_slots:
            return {
                "slots": fb_slots,
                "comment": fb_comment,
                "source": "seasonal_fallback",
                "llm_unavailable": False,
                "error": self.last_error,
            }

        if fast_slots:
            return {
                "slots": fast_slots,
                "comment": "",
                "source": "deterministic",
                "llm_unavailable": False,
                "error": self.last_error,
            }

        return {
            "slots": [],
            "comment": "",
            "source": "none",
            "llm_unavailable": llm_failed,
            "error": self.last_error,
        }

    @staticmethod
    def sanitize_prompt_pii(text: str) -> str:
        return sanitize_prompt_pii(text)

    @staticmethod
    def _adjust_ai_slots_for_summer_limit(
        slots: List[Dict[str, Any]],
        limits_config: Optional[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """
        Deterministically adjusts AI-proposed boundary slots (e.g. September slot pushing Jun-Sep
        total from 21 to 22 days) so lightweight LLM arithmetic errors do not break workshop rules.
        Never runs on explicit user-typed dates.
        """
        if not slots or not isinstance(limits_config, dict) or not limits_config:
            return slots

        max_summer = int(limits_config.get("max_summer_days", 21) or 21)
        s_start = int(limits_config.get("summer_start_month", 6) or 6)
        s_end = int(limits_config.get("summer_end_month", 9) or 9)

        ordered = sorted([dict(s) for s in slots], key=lambda x: x["start"])
        total_summer = sum(_count_summer_window_days(s["start"], s["end"], s_start, s_end) for s in ordered)
        if total_summer <= max_summer:
            return ordered

        # Shift latest slot ending inside summer_end_month (e.g. September) across the end-of-September boundary
        for idx in range(len(ordered) - 1, -1, -1):
            if total_summer <= max_summer:
                break
            slot = ordered[idx]
            st, en = slot["start"], slot["end"]
            slot_summer = _count_summer_window_days(st, en, s_start, s_end)
            if slot_summer <= 0 or st.month != s_end:
                continue

            dur = calculate_slot_days(st, en)
            other_summer = total_summer - slot_summer
            summer_budget = max(0, max_summer - other_summer)
            last_summer_day = date(st.year, s_end, calendar.monthrange(st.year, s_end)[1])
            if summer_budget > 0:
                new_st = last_summer_day - timedelta(days=summer_budget - 1)
            else:
                new_st = last_summer_day + timedelta(days=1)
            new_en = new_st + timedelta(days=dur - 1)

            # Only apply if it stays within the same calendar year and does not overlap other slots
            if new_en.year == st.year and not any(
                i != idx and max(new_st, o["start"]) <= min(new_en, o["end"])
                for i, o in enumerate(ordered)
            ):
                slot["start"] = new_st
                slot["end"] = new_en
                slot["days"] = dur
                total_summer = sum(_count_summer_window_days(s["start"], s["end"], s_start, s_end) for s in ordered)

        ordered.sort(key=lambda x: x["start"])
        return ordered

    def _build_prompt(
        self,
        sanitized_text: str,
        default_year: int,
        remaining_days: int,
        limits_config: Optional[Dict[str, Any]] = None,
        region: str = "Республика Хакасия",
    ) -> str:
        limits_hint = ""
        if isinstance(limits_config, dict) and limits_config:
            max_single = int(limits_config.get("max_single_slot_days", 21) or 21)
            max_summer = int(limits_config.get("max_summer_days", 21) or 21)
            s_start = int(limits_config.get("summer_start_month", 6) or 6)
            s_end = int(limits_config.get("summer_end_month", 9) or 9)
            limits_hint = (
                f" Правила мастерской: один период <= {max_single} дн.; "
                f"суммарно за месяцы {s_start}-{s_end} (июнь-сентябрь) <= {max_summer} дн. "
                f"(если осенний/сентябрьский период вместе с летним превышает {max_summer} дн., "
                f"перенеси часть дней на конец сентября - начало октября)."
            )

        min_date_str = get_min_allowed_vacation_date().strftime("%d.%m.%Y")
        return (
            f"Извлеки интервалы отпуска на {default_year} год из пожелания сотрудницы (регион: {region}, "
            f"доступно {remaining_days} дн., минимум один блок >=14 дн.).{limits_hint} "
            f"Все даты должны быть строго не раньше {min_date_str} (не в прошлом и не за 2026 год). "
            f"Если указан сезон/погода/курорт/период, подбери даты в {default_year} г. (с учётом климата региона) "
            f"на указанные длительности или {remaining_days} дн. "
            f"Верни только JSON: {{\"slots\":[{{\"start\":\"YYYY-MM-DD\",\"end\":\"YYYY-MM-DD\"}}],\"comment\":\"до 10 слов\"}}. "
            f"Если текст не про отпуск: {{\"slots\":[],\"comment\":\"\"}}.\nТекст: \"{sanitized_text}\""
        )

    def _parse_gemini_response(self, data: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
        candidates = data.get("candidates", [])
        if not candidates:
            return [], ""

        parts = candidates[0].get("content", {}).get("parts", [])
        part_text = "".join(p.get("text", "") for p in parts if "text" in p).strip()
        if part_text.startswith("```"):
            part_text = part_text.strip("`")
            if part_text.startswith("json"):
                part_text = part_text[4:].strip()

        parsed = json.loads(part_text)
        slots_raw = parsed.get("slots", [])
        comment = str(parsed.get("comment", "") or "").strip()

        valid_slots = []
        for item in slots_raw:
            try:
                s_date = date.fromisoformat(item["start"])
                e_date = date.fromisoformat(item["end"])
                if e_date >= s_date:
                    days = calculate_slot_days(s_date, e_date)
                    valid_slots.append({
                        "start": s_date,
                        "end": e_date,
                        "days": days,
                    })
            except Exception:
                continue
        return valid_slots, comment

    def _query_gemini_for_dates(
        self,
        text: str,
        default_year: int,
        remaining_days: int = 36,
        limits_config: Optional[Dict[str, Any]] = None,
        region: str = "Республика Хакасия",
    ) -> Tuple[List[Dict[str, Any]], str]:
        slots, comment, _ = self._query_gemini_for_dates_ex(
            text,
            default_year=default_year,
            remaining_days=remaining_days,
            limits_config=limits_config,
            region=region,
        )
        return slots, comment

    def _query_gemini_for_dates_ex(
        self,
        text: str,
        default_year: int,
        remaining_days: int = 36,
        limits_config: Optional[Dict[str, Any]] = None,
        region: str = "Республика Хакасия",
    ) -> Tuple[List[Dict[str, Any]], str, bool]:
        """
        Queries Gemini API with multi-model failover on 404/429/500/502/503/504/timeout/invalid JSON.
        Returns (valid_slots, comment, llm_failed).
        Only mutates self.model permanently if the primary model returned 404 (deprecated).
        """
        sanitized_text = sanitize_prompt_pii(text)
        prompt = self._build_prompt(
            sanitized_text,
            default_year=default_year,
            remaining_days=remaining_days,
            limits_config=limits_config,
            region=region,
        )
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 512,
                "responseMimeType": "application/json",
            },
        }

        headers = {"x-goog-api-key": self.api_key}
        models_to_try = [self.model] + [m for m in FALLBACK_MODELS if m != self.model]
        deadline = time.monotonic() + self._max_total_budget_sec
        primary_was_404 = False
        last_err: Optional[str] = None
        should_sleep_before_next = False

        for idx, model_name in enumerate(models_to_try):
            if idx > 0:
                remaining_budget = deadline - time.monotonic()
                if remaining_budget <= 0:
                    logger.warning("Gemini failover time budget exhausted")
                    break
                if should_sleep_before_next and self._backoff_sec > 0:
                    time.sleep(min(self._backoff_sec, remaining_budget))

            url = GEMINI_API_URL.format(model=model_name)
            should_sleep_before_next = False
            try:
                resp = self._client.post(url, json=payload, headers=headers)
            except httpx.TimeoutException as e:
                last_err = f"TIMEOUT ({model_name})"
                logger.warning(f"Gemini model {model_name} timed out: {e}")
                continue
            except Exception as e:
                last_err = f"NETWORK_ERROR ({model_name})"
                logger.warning(f"Gemini model {model_name} request error: {e}")
                should_sleep_before_next = True
                continue

            if resp.status_code == 200:
                try:
                    valid_slots, comment = self._parse_gemini_response(resp.json())
                    if primary_was_404 and model_name != self.model:
                        self.model = model_name
                    self.last_error = None
                    return valid_slots, comment, False
                except Exception as e:
                    last_err = f"INVALID_JSON ({model_name})"
                    logger.warning(f"Gemini model {model_name} returned unparseable response: {e}")
                    continue

            if resp.status_code == 404:
                if idx == 0:
                    primary_was_404 = True
                last_err = f"HTTP 404 ({model_name})"
                logger.warning(f"Gemini model {model_name} returned status 404, trying next model")
                continue

            if resp.status_code in RETRYABLE_STATUS_CODES:
                last_err = f"HTTP {resp.status_code} ({model_name})"
                logger.warning(f"Gemini model {model_name} returned status {resp.status_code}, trying fallback model")
                should_sleep_before_next = True
                continue

            # Non-retryable client/auth error (400, 401, 403)
            last_err = f"HTTP {resp.status_code} ({model_name})"
            logger.warning(f"Gemini model {model_name} returned non-retryable status {resp.status_code}")
            break

        self.last_error = last_err or "LLM_UNAVAILABLE"
        return [], "", True


# Global singleton instance
llm_service = GeminiFlashService()


