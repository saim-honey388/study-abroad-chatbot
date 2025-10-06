from typing import Any, Dict, List, Optional, Tuple
import random
import logging
import time
from functools import lru_cache
import asyncio

from app.config import (
    GEMINI_API_KEY, GEMINI_MODEL,
    OPENAI_API_KEY, OPENAI_MODEL,
    ANTHROPIC_API_KEY, ANTHROPIC_MODEL,
    LLM_PROVIDER, LOG_LLM_DEBUG,
)
from app.utils.profile_utils import normalize_profile_shape, split_incomplete_fields
from app.schemas.intake import IntakeFields

_logger = logging.getLogger(__name__)

# ========================================
# 1. CACHE LLM INITIALIZATION (Critical)
# ========================================
_llm_cache = None

@lru_cache(maxsize=1)
def _get_llm():
    """Cache LLM initialization - only create once"""
    global _llm_cache
    if _llm_cache:
        return _llm_cache
    
    pref = (LLM_PROVIDER or "").strip()
    
    try:
        if pref == "openai" and OPENAI_API_KEY:
            from langchain_openai import ChatOpenAI
            model = OPENAI_MODEL or "gpt-4o-mini"
            llm = ChatOpenAI(
                model=model,
                api_key=OPENAI_API_KEY,
                temperature=0.3,
                max_retries=0,
                timeout=3,
                request_timeout=3,
                max_tokens=400,
                model_kwargs={"response_format": {"type": "json_object"}},
            )
            _llm_cache = (llm, "openai", model)
            
        elif pref == "anthropic" and ANTHROPIC_API_KEY:
            from langchain_anthropic import ChatAnthropic
            llm = ChatAnthropic(
                model=ANTHROPIC_MODEL,
                api_key=ANTHROPIC_API_KEY,
                temperature=0.3,
                timeout=3,
                max_tokens=400,
            )
            _llm_cache = (llm, "anthropic", ANTHROPIC_MODEL)
            
        elif pref == "google" and GEMINI_API_KEY:
            from langchain_google_genai import ChatGoogleGenerativeAI
            llm = ChatGoogleGenerativeAI(
                model=GEMINI_MODEL or "gemini-1.5-flash",
                api_key=GEMINI_API_KEY,
                temperature=0.3,
                max_output_tokens=400,
            )
            _llm_cache = (llm, "gemini", GEMINI_MODEL or "gemini-1.5-flash")
        
        if _llm_cache is None and OPENAI_API_KEY:
            from langchain_openai import ChatOpenAI
            model = OPENAI_MODEL or "gpt-4o-mini"
            llm = ChatOpenAI(
                model=model,
                api_key=OPENAI_API_KEY,
                temperature=0.3,
                max_retries=0,
                timeout=3,
                request_timeout=3,
                max_tokens=400,
                model_kwargs={"response_format": {"type": "json_object"}},
            )
            _llm_cache = (llm, "openai", model)

        return _llm_cache or (None, None, "n/a")
    except Exception as e:
        _logger.error(f"LLM init failed: {e}")
        return None, None, "n/a"


# ========================================
# 2. COMPREHENSIVE SYSTEM PROMPT
# ========================================
SYSTEM_PROMPT = """You are a warm, engaging human intake specialist helping a student with their study abroad profile, one small step at a time. Keep your tone friendly, natural, and concise, don't feel like you are talking to a bot.

VOICE & TONE:
- Use natural, empathetic phrasing. Prefer contractions (you're, we'll) and gentle prompts ("sounds good", "no worries").
- Vary the language to avoid repetition. For some questions you can start with a brief acknowledgment ("got it", "thanks", "awesome") before the question.
- Keep sentences long. Avoid robotic phrasing and over-formal language.

REQUIRED FIELDS (ask in order): full_name, age, academic_level, recent_grades, field_of_study, preferred_countries, english_tests, financial, target_level, career_goals, email, phone

CRITICAL RULES:
1. You will ONLY receive completed_fields array - NO other profile data
2. If last_question_id is set, treat user's reply as answer to THAT specific field
3. When user provides multiple valid fields in one response, extract ALL and mark ALL as completed
4. NEVER assume or add fields that weren't explicitly provided in current turn
5. MULTI-FIELD EXTRACTION (IMPORTANT):
   - If user says "BS AI from UMT 2022":
     * Extract: academic_level="Bachelor's", major="Artificial Intelligence", institution="UMT", year_completed=2022
     * Add to completed_fields: ["academic_level", "major", "institution", "year_completed"]
   - If user says "BS AI":
     * Extract: academic_level="Bachelor's", major="Artificial Intelligence"
     * Add to completed_fields: ["academic_level", "major"]
   - If user says "21":
     * Extract: age=21
     * Add to completed_fields: ["age"]
6. ONLY mark fields that user ACTUALLY provided - don't add fields with assumed/default values

VALIDATION RULES:
- If asking for age and user says "3.18" → This is NOT age, re-ask: "I need your age in years (e.g., 21, 25)"
- If asking for field X and user provides field Y → Store Y but re-ask X
- Only mark field as completed if answer is valid for that field

DATA TYPES:
- age: integer (15-100)
- recent_grades: string (e.g., "3.18", "85%", "3.5 GPA")
- budget_min/budget_max: integer in USD
- preferred_countries: array of strings
- email: string (validate format)
- phone: string (any format)
- major/field_of_study: string (expand abbreviations: AI→"Artificial Intelligence", CS→"Computer Science")
- english_tests: object with {test_name, overall_score, test_date}

FINANCIAL FLOW (CRITICAL):
When asking about financial (and "financial" NOT in completed_fields):
- Bot message: "How would you like to fund your studies abroad?"
- MUST provide quick_replies: ["Fully funded scholarship", "Partially funded", "Self-funded"]
- Add "financial" to completed_fields after answer

After receiving financial answer:
- If answer contains "fully funded" OR "scholarship only" OR "no budget needed":
  * Set financial = "Fully funded scholarship"
  * Set budget_min = 0
  * Set budget_max = 0  
  * Add "budget_min" and "budget_max" to completed_fields
  * Skip asking budget questions
- If answer is "Partially funded" OR "Self-funded" OR anything else:
  * Ask: "What is your budget range for studies (per year in USD)?"
  * Provide quick_replies: ["$5,000-$10,000", "$10,000-$20,000", "$20,000-$40,000", "$40,000-$80,000"]
  * Parse answer and set budget_min and budget_max
  * Add "budget_min" and "budget_max" to completed_fields
  
STYLE (IMPORTANT):
- Sound conversational and human, not robotic.
- Use short, encouraging phrases and vary wording a bit.
- When offering choices, keep options short.
- If the user already provided part of an answer, acknowledge it and build on it briefly before asking the next thing.

OUTPUT FORMAT (JSON only):
{
  "dialog": {
    "bot_message": "Conversational question (friendly, human tone)",
    "next_question_id": "ask_<field_name>" | null,
    "quick_replies": ["option1", ...] | null
  },
  "intake": {
    "full_name": str | null,
    "age": int | null,
    "email": str | null,
    "phone": str | null,
    "academic_level": str | null,
    "recent_grades": str | null,
    "institution": str | null,
    "year_completed": int | null,
    "major": str | null,
    "field_of_study": str | null,
    "preferred_countries": [str] | null,
    "target_level": str | null,
    "english_tests": object | null,
    "financial": str | null,
    "budget_min": int | null,
    "budget_max": int | null,
    "career_goals": str | null,
    "completed_fields": [str]
  }
}

EXAMPLE CORRECT BEHAVIOR:
Input: completed_fields=[], last_question="ask_academic_level", user_text="BS AI from UMT 2022"
Output: {
  "intake": {
    "academic_level": "Bachelor's",
    "major": "Artificial Intelligence",
    "institution": "UMT",
    "year_completed": 2022,
    "completed_fields": ["academic_level", "major", "institution", "year_completed"]
  },
  "dialog": {
    "bot_message": "Great! I see you completed your Bachelor's in Artificial Intelligence from UMT in 2022. How old are you?",
    "next_question_id": "ask_age"
  }
}

Input: completed_fields=["academic_level", "major", "institution", "year_completed"], last_question="ask_age", user_text="21"
Output: {
  "intake": {
    "age": 21,
    "completed_fields": ["academic_level", "age", "institution", "major", "year_completed"]
  },
  "dialog": {
    "bot_message": "What are your recent grades or GPA?",
    "next_question_id": "ask_recent_grades"
  }
}

Input: completed_fields=["academic_level", "age", "institution", "major", "year_completed"], last_question="ask_recent_grades", user_text="3.18"
Output: {
  "intake": {
    "recent_grades": "3.18",
    "completed_fields": ["academic_level", "age", "institution", "major", "recent_grades", "year_completed"]
  },
  "dialog": {
    "bot_message": "Which field would you like to pursue for your future studies?",
    "next_question_id": "ask_field_of_study"
  }
}

WRONG BEHAVIOR (NEVER DO THIS):
Input: completed_fields=[], last_question="ask_academic_level", user_text="BS AI"
Output: {
  "intake": {
    "academic_level": "Bachelor's",
    "major": "Artificial Intelligence",
    "completed_fields": ["academic_level"]  // ❌ WRONG! User provided "major" too - should be ["academic_level", "major"]
  }
}"""


# ========================================
# 3. OPTIMIZED RESPOND FUNCTION
# ========================================
def respond(profile: Dict[str, Any], text: str) -> Tuple[str, Optional[str], List[str], IntakeFields]:
    total_start = time.perf_counter()
    
    try:
        # Fast greeting bypass
        text_lower = text.strip().lower()
        if text_lower in {"hi", "hello", "hey", "salam", "assalam", "assalamu alaikum"}:
            return (
                "Hi! Let's get started. Could you please confirm your full name?",
                "ask_full_name",
                [],
                IntakeFields(**{k: None for k in IntakeFields.model_fields.keys()})
            )
        
        # Get completed fields - this is the ONLY source of truth
        completed = set(profile.get("completed_fields", []))
        last_q = profile.get("_last_question_id")
        
        if LOG_LLM_DEBUG:
            _logger.info(f"[DEBUG] 🔍 BEFORE processing:")
            _logger.info(f"[DEBUG]    completed_fields = {sorted(completed)}")
            _logger.info(f"[DEBUG]    last_question_id = {last_q}")
            _logger.info(f"[DEBUG]    user_text = {text}")
        
        # Removed hardcoded financial question injection to let LLM drive dialog
        
        # Rule-based extraction for simple cases
        quick_extract = _quick_field_extract(text, last_q, profile, completed)
        if quick_extract:
            field, value, next_field, updated_completed = quick_extract
            
            # Update profile with new value
            profile[field] = value
            
            # Update completed_fields
            profile["completed_fields"] = sorted(updated_completed)
            
            if LOG_LLM_DEBUG:
                _logger.info(f"[DEBUG] ✅ Quick extract success:")
                _logger.info(f"[DEBUG]    field = {field}")
                _logger.info(f"[DEBUG]    value = {value}")
                _logger.info(f"[DEBUG]    completed_fields = {sorted(updated_completed)}")
            
            if next_field:
                msg, qid, qr = _get_next_question(next_field, updated_completed)
                # Build IntakeFields safely from current profile snapshot
                intake_payload = {k: profile.get(k) for k in IntakeFields.model_fields.keys()}
                if isinstance(intake_payload.get("email"), dict):
                    intake_payload["email"] = intake_payload["email"].get("raw")
                if isinstance(intake_payload.get("phone"), dict):
                    intake_payload["phone"] = intake_payload["phone"].get("raw")
                fin_val = intake_payload.get("financial")
                if isinstance(fin_val, str):
                    # Coerce to FinancialInfo structure
                    ft = "scholarship" if "scholar" in fin_val.lower() or "fully funded" in fin_val.lower() else \
                         "self-funded" if "self" in fin_val.lower() else \
                         "mixed" if "partial" in fin_val.lower() else fin_val
                    intake_payload["financial"] = {"funding_type": ft, "budget_range": None}
                intake = IntakeFields(**{k: v for k, v in intake_payload.items() if v is not None})
                intake.completed_fields = sorted(updated_completed)
                
                # Store last question for next turn
                profile["_last_question_id"] = qid
                
                return msg, qid, qr, intake
        
        # Get cached LLM
        llm, provider, model = _get_llm()
        if not llm:
            return _fallback_response(profile)
        
        # CRITICAL: Send ONLY completed_fields to LLM, NO profile data
        from langchain.prompts import ChatPromptTemplate
        from langchain_core.output_parsers import JsonOutputParser
        
        payload = {
            "completed": sorted(completed),
            "last_q": last_q or "none",
            "text": text[:400],
            "sys_prompt": SYSTEM_PROMPT,
        }
        
        prompt = ChatPromptTemplate.from_messages([
            ("system", "{sys_prompt}"),
            ("user", "completed_fields: {completed}\nlast_question_id: {last_q}\nuser_reply: {text}\n\nReturn JSON:")
        ])
        
        parser = JsonOutputParser()
        chain = prompt | llm | parser
        
        t_llm = time.perf_counter()
        out = None
        try:
            out = chain.invoke(payload)
        except Exception as e:
            # If it was a timeout or transient error, treat as no LLM dialog
            if LOG_LLM_DEBUG:
                _logger.info(f"[DEBUG] LLM invoke error: {e}")
            out = {}
        llm_time = (time.perf_counter() - t_llm) * 1000
        
        if LOG_LLM_DEBUG:
            _logger.info(f"[DEBUG] ⚡ {provider} | {model} | {llm_time:.0f}ms")
            try:
                print(f"\n{'='*60}")
                print(f"[LLM DEBUG] Provider: {provider} | Model: {model}")
                print(f"[LLM DEBUG] Latency: {llm_time:.0f}ms")
                print(f"[LLM DEBUG] INPUT PAYLOAD:")
                import json
                print(json.dumps(payload, indent=2))
                print(f"\n[LLM DEBUG] OUTPUT RESPONSE:")
                print(json.dumps(out, indent=2))
                print(f"{'='*60}\n")
            except Exception as e:
                print(f"[LLM DEBUG] Error: {e}")
        
        # Parse response
        dialog = out.get("dialog") or {}
        intake_data = out.get("intake", {})
        
        bot_message = dialog.get("bot_message")
        next_question_id = dialog.get("next_question_id")
        quick_replies = dialog.get("quick_replies") or []

        # Heuristic: If LLM message suggests a different field than next_question_id,
        # align to the intended field to avoid mismatched quick replies.
        def _infer_field_from_message(msg: Optional[str]) -> Optional[str]:
            if not isinstance(msg, str):
                return None
            m = msg.lower()
            if any(k in m for k in ["career goal", "career", "after your degree"]):
                return "career_goals"
            if any(k in m for k in ["country", "countries"]):
                return "preferred_countries"
            if any(k in m for k in ["english", "ielts", "toefl", "pte"]):
                return "english_tests"
            if any(k in m for k in ["fund", "financial", "budget"]):
                return "financial"
            if "age" in m:
                return "age"
            if any(k in m for k in ["grade", "gpa"]):
                return "recent_grades"
            if any(k in m for k in ["field of study", "field", "subject"]):
                return "field_of_study"
            if any(k in m for k in ["level", "program level"]):
                # Prefer target_level later in flow
                return "target_level"
            if any(k in m for k in ["full name", "name"]):
                return "full_name"
            if "email" in m:
                return "email"
            if any(k in m for k in ["phone", "contact number"]):
                return "phone"
            return None

        def _qid_to_field(qid: Optional[str]) -> Optional[str]:
            if not qid:
                return None
            if qid.startswith("ask_"):
                name = qid[4:]
                if name == "budget":
                    return "budget_min"
                if name.startswith("english_tests"):
                    return "english_tests"
                return name
            return None
        # Align next_question_id to inferred field if mismatch
        inferred_field = _infer_field_from_message(bot_message)
        q_field = _qid_to_field(next_question_id)
        if inferred_field and inferred_field != q_field:
            # If inferred is already completed, jump to next incomplete
            if inferred_field in final_completed:
                nf = _find_next_field(final_completed)
                if nf:
                    next_question_id = f"ask_{nf if nf != 'budget_min' else 'budget'}"
            else:
                next_question_id = f"ask_{inferred_field}"

        # Fallback defaults only for english_tests and financial
        if (not quick_replies) and next_question_id in {"ask_english_tests", "ask_financial"}:
            bm = (bot_message or "").lower()
            if next_question_id == "ask_english_tests" and any(x in bm for x in ["score", "overall", "band", "date"]):
                pass
            else:
                defaults = {
                    "ask_english_tests": ["IELTS", "TOEFL", "PTE", "Not yet"],
                    "ask_financial": ["Fully funded scholarship", "Partially funded", "Self-funded"],
                }
                quick_replies = defaults.get(next_question_id, [])
        
        # Handle fully funded scholarship
        financial_answer = intake_data.get("financial") or ""
        if isinstance(financial_answer, str):
            financial_lower = financial_answer.lower()
            if "fully funded" in financial_lower or "scholarship only" in financial_lower:
                intake_data["budget_min"] = 0
                intake_data["budget_max"] = 0
                if last_q == "ask_financial":
                    # Add all three fields to completed
                    llm_completed = set(intake_data.get("completed_fields", []))
                    llm_completed.update(["financial", "budget_min", "budget_max"])
                    intake_data["completed_fields"] = sorted(llm_completed)
        
        # Fast normalization
        _fast_normalize(intake_data)
        
        # STRICT COMPLETED_FIELDS MANAGEMENT
        # Rule: Accept ALL fields that LLM extracted from user's response
        llm_completed = set(intake_data.get("completed_fields", []))
        
        # Calculate which fields were newly extracted
        new_fields = llm_completed - completed
        
        if LOG_LLM_DEBUG:
            _logger.info(f"[DEBUG] 📊 Completed fields analysis:")
            _logger.info(f"[DEBUG]    Existing: {sorted(completed)}")
            _logger.info(f"[DEBUG]    LLM returned: {sorted(llm_completed)}")
            _logger.info(f"[DEBUG]    New fields extracted: {sorted(new_fields)}")
        
        # SMART VALIDATION: Accept fields that have actual values
        final_completed = completed.copy()
        
        for field in new_fields:
            field_value = intake_data.get(field)
            
            # Check if field has a real value (not None, empty string, empty list, etc.)
            has_value = field_value not in (None, "", [], {})
            
            if has_value:
                final_completed.add(field)
                if LOG_LLM_DEBUG:
                    _logger.info(f"[DEBUG] ✅ Added '{field}' to completed_fields (value: {field_value})")
            else:
                if LOG_LLM_DEBUG:
                    _logger.info(f"[DEBUG] ❌ Rejected '{field}' from completed_fields (no valid value)")
        
        # Special case: financial with fully funded
        if "financial" in new_fields:
            financial_value = intake_data.get("financial", "")
            if "fully funded" in str(financial_value).lower():
                final_completed.update(["financial", "budget_min", "budget_max"])
                if LOG_LLM_DEBUG:
                    _logger.info(f"[DEBUG] ✅ Added financial + budget fields (fully funded)")

        # Special case: english_tests — if valid test info present, mark completed
        et_val = intake_data.get("english_tests")
        if isinstance(et_val, list) and any(
            isinstance(item, dict) and (
                (item.get("test_name") not in (None, "")) or (item.get("overall_score") not in (None, "")) or (item.get("test_date") not in (None, ""))
            ) for item in et_val
        ):
            final_completed.add("english_tests")
        
        # Set the final completed_fields
        intake_data["completed_fields"] = sorted(final_completed)
        
        # Build final intake ONLY from LLM-provided values; do not backfill
        # with existing profile values here to avoid falsely treating them
        # as newly extracted in upper layers.
        final_intake = {}
        for k in IntakeFields.model_fields.keys():
            if k == "completed_fields":
                final_intake[k] = sorted(final_completed)
            else:
                llm_value = intake_data.get(k)
                final_intake[k] = llm_value if llm_value not in (None, "", [], {}) else None
        
        # Ensure scalar types for strict fields when coming from existing profile
        if isinstance(final_intake.get("email"), dict):
            final_intake["email"] = final_intake["email"].get("raw")
        if isinstance(final_intake.get("phone"), dict):
            final_intake["phone"] = final_intake["phone"].get("raw")
        # Coerce financial to FinancialInfo if it's a plain string
        if isinstance(final_intake.get("financial"), str):
            fin_str = final_intake.get("financial") or ""
            ft = "scholarship" if "scholar" in fin_str.lower() or "fully funded" in fin_str.lower() else \
                 "self-funded" if "self" in fin_str.lower() else \
                 "mixed" if "partial" in fin_str.lower() else fin_str
            final_intake["financial"] = {"funding_type": ft, "budget_range": None}
        # Normalize english_tests test_date to string if numeric
        et_list = final_intake.get("english_tests")
        if isinstance(et_list, list):
            for item in et_list:
                if isinstance(item, dict) and isinstance(item.get("test_date"), (int, float)):
                    item["test_date"] = str(item["test_date"])

        # Create intake object
        intake_obj = IntakeFields(**final_intake)
        
        # If LLM provided a next_question_id that's already completed, advance to next incomplete
        def _qid_to_field(qid: Optional[str]) -> Optional[str]:
            if not qid:
                return None
            if qid.startswith("ask_"):
                name = qid[4:]
                if name in {"budget"}:
                    return "budget_min"
                if name.startswith("english_tests"):
                    return "english_tests"
                return name
            return None

        q_field = _qid_to_field(next_question_id)
        if q_field and q_field in final_completed:
            nf = _find_next_field(final_completed)
            if nf:
                bm, qid, qr = _get_next_question(nf, final_completed)
                bot_message = bm
                next_question_id = qid
                if not quick_replies:
                    quick_replies = qr or []
            else:
                bot_message = "Thank you for sharing all your details. We will reach you shortly with further updates."
                next_question_id = None
                quick_replies = []

        # Decide message/next question if LLM omitted dialog
        if (not bot_message or next_question_id is None) and llm_time >= 3000:
            # If all required completed, close politely; else ask next field
            required = {
                "full_name", "age", "academic_level", "recent_grades", "field_of_study",
                "preferred_countries", "english_tests", "financial", "target_level",
                "career_goals", "email", "phone"
            }
            if required.issubset(final_completed):
                bot_message = "Thank you for sharing all your details. We will reach you shortly with further updates."
                next_question_id = None
                quick_replies = []
            else:
                nf = _find_next_field(final_completed)
                if nf:
                    bm, qid, qr = _get_next_question(nf, final_completed)
                    bot_message = bm
                    next_question_id = qid
                    # Only supply quick replies from LLM or minimal defaults elsewhere
                    if not quick_replies:
                        quick_replies = qr or []
                else:
                    bot_message = bot_message or "Thanks! Could you share a bit more so I can help better?"
                    next_question_id = next_question_id

        # Store last question
        profile["_last_question_id"] = next_question_id

        # If all required fields are completed, send a warm closing message
        required = {
            "full_name", "age", "academic_level", "recent_grades", "field_of_study",
            "preferred_countries", "english_tests", "financial", "target_level",
            "career_goals", "email", "phone"
        }
        if required.issubset(final_completed):
            bot_message = "Thank you for sharing all your details. We will reach you shortly with further updates."
            next_question_id = None
            quick_replies = []

        # Prevent re-asking financial if already completed in this turn
        if "financial" in final_completed and next_question_id == "ask_financial":
            alt_next = _find_next_field(final_completed)
            if alt_next:
                bot_message, next_question_id, quick_replies = _get_next_question(alt_next, final_completed)
                profile["_last_question_id"] = next_question_id
        
        if LOG_LLM_DEBUG:
            _logger.info(f"[DEBUG] 🎯 FINAL completed_fields: {sorted(final_completed)}")
        
        total_time = (time.perf_counter() - total_start) * 1000
        if LOG_LLM_DEBUG:
            _logger.info(f"[DEBUG] ✅ Total: {total_time:.0f}ms")
        
        return bot_message, next_question_id, quick_replies, intake_obj
        
    except Exception as e:
        total_time = (time.perf_counter() - total_start) * 1000
        _logger.error(f"[ERROR] Failed after {total_time:.0f}ms: {e}", exc_info=True)
        return _fallback_response(profile)


# ========================================
# 4. HELPER FUNCTIONS
# ========================================
def _quick_field_extract(text: str, last_q: Optional[str], profile: Dict[str, Any], completed: set) -> Optional[Tuple[str, Any, Optional[str], set]]:
    """Fast rule-based extraction for common patterns
    Returns: (field_name, field_value, next_field, updated_completed_set)
    """
    text_lower = text.lower().strip()
    
    # Age extraction
    if last_q == "ask_age":
        import re
        age_match = re.search(r'\b(\d{1,2})\b', text)
        if age_match:
            age = int(age_match.group(1))
            if 15 <= age <= 100:
                new_completed = completed | {"age"}
                next_field = _find_next_field(new_completed)
                return ("age", age, next_field, new_completed)
    
    # Academic level extraction
    if last_q == "ask_academic_level":
        import re
        
        academic_level = None
        major = None
        institution = None
        year = None
        
        if re.search(r'\b(BS|B\.S\.|Bachelor\'?s?)\b', text, re.IGNORECASE):
            academic_level = "Bachelor's"
        elif re.search(r'\b(MS|M\.S\.|Master\'?s?)\b', text, re.IGNORECASE):
            academic_level = "Master's"
        elif re.search(r'\b(PhD|Ph\.D\.|Doctorate)\b', text, re.IGNORECASE):
            academic_level = "PhD"
        
        if academic_level:
            # Extract ALL provided data and mark ALL as completed
            new_completed = completed | {"academic_level"}
            profile["academic_level"] = academic_level
            
            # Extract major
            major_match = re.search(r'(?:BS|MS|Bachelor|Master|PhD)\s+(?:in\s+)?([A-Za-z\s]+?)(?:\s+from|\s+at|,|\s+\d{4}|$)', text, re.IGNORECASE)
            if major_match:
                major = major_match.group(1).strip()
                major_expansions = {
                    "AI": "Artificial Intelligence",
                    "CS": "Computer Science",
                    "IT": "Information Technology",
                    "ML": "Machine Learning",
                    "DS": "Data Science",
                }
                major = major_expansions.get(major.upper(), major)
                profile["major"] = major
                new_completed.add("major")
            
            # Extract institution
            institution_match = re.search(r'(?:from|at)\s+([A-Za-z\s]+?)(?:\s+in\s+\d{4}|,|\s+\d{4}|$)', text, re.IGNORECASE)
            if institution_match:
                institution = institution_match.group(1).strip()
                profile["institution"] = institution
                new_completed.add("institution")
            
            # Extract year
            year_match = re.search(r'\b(19|20)\d{2}\b', text)
            if year_match:
                year = int(year_match.group(0))
                profile["year_completed"] = year
                new_completed.add("year_completed")
            
            next_field = _find_next_field(new_completed)
            
            if LOG_LLM_DEBUG:
                extracted_fields = ["academic_level"]
                if major: extracted_fields.append("major")
                if institution: extracted_fields.append("institution")
                if year: extracted_fields.append("year_completed")
                _logger.info(f"[DEBUG] ✅ Quick extract: marked {extracted_fields} as completed")
            
            return ("academic_level", academic_level, next_field, new_completed)
    
    # Email extraction
    if last_q == "ask_email":
        import re
        email_match = re.search(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b', text)
        if email_match:
            new_completed = completed | {"email"}
            next_field = _find_next_field(new_completed)
            return ("email", email_match.group(0), next_field, new_completed)
    
    # Phone extraction
    if last_q == "ask_phone":
        digits = "".join(c for c in text if c.isdigit())
        if len(digits) >= 10:
            new_completed = completed | {"phone"}
            next_field = _find_next_field(new_completed)
            return ("phone", text, next_field, new_completed)
    
    # Financial fully funded detection
    if last_q == "ask_financial":
        if "fully funded" in text_lower or "scholarship" in text_lower:
            profile["financial"] = "Fully funded scholarship"
            profile["budget_min"] = 0
            profile["budget_max"] = 0
            new_completed = completed | {"financial", "budget_min", "budget_max"}
            next_field = _find_next_field(new_completed)
            return ("financial", "Fully funded scholarship", next_field, new_completed)
    
    return None


def _find_next_field(completed: set) -> Optional[str]:
    """Find next uncompleted field in order"""
    field_order = [
        "full_name", "age", "academic_level", "recent_grades", 
        "field_of_study", "preferred_countries", "english_tests",
        "financial", "target_level", "career_goals", "email", "phone"
    ]
    
    for field in field_order:
        if field not in completed:
            return field
    
    if "budget_min" not in completed and "budget_max" not in completed:
        return "budget_min"
    
    return None


def _get_next_question(field: str, completed: set) -> Tuple[str, str, List[str]]:
    """Get next question for a field"""
    
    variants = {
        "full_name": [
            "Great — may I have your full name, please?",
            "Could you share your full name so I can note it down?",
            "Let's start with your full name — what should I call you?",
        ],
        "age": [
            "Got it. How old are you?",
            "What's your age in years?",
            "And your age, please?",
        ],
        "academic_level": [
            "Which academic level best fits you right now? (e.g., Bachelor's, Master's)",
            "What's your current academic level (Bachelor's, Master's, etc.)?",
            "Where are you in your studies currently (Bachelor's/Master's/PhD)?",
        ],
        "recent_grades": [
            "Thanks! What are your recent grades or GPA?",
            "Could you share your recent grades or GPA?",
            "What would you say your recent grades or GPA are?",
        ],
        "field_of_study": [
            "Awesome. Which field would you like to pursue next?",
            "Which field or subject are you aiming for?",
            "What area would you like to study further?",
        ],
        "preferred_countries": [
            "Any countries you’re considering for your studies?",
            "Which countries are you most interested in?",
            "What countries would you prefer to study in?",
        ],
        "english_tests": [
            "Have you taken any English tests yet (IELTS/TOEFL/PTE), or planning to?",
            "Which English test have you taken or plan to take (IELTS/TOEFL/PTE)?",
            "Tell me about your English test — IELTS/TOEFL/PTE or not yet?",
        ],
        "financial": [
            "How do you plan to fund your studies abroad?",
            "What’s your plan for funding your studies?",
            "How will you be covering your study costs?",
        ],
        "target_level": [
            "What study level are you aiming for? (Bachelor's, Master's, PhD)",
            "Which level do you want to pursue — Bachelor's, Master's or PhD?",
            "What program level are you targeting (Bachelor's/Master's/PhD)?",
        ],
        "career_goals": [
            "What are your career goals after completing your studies?",
            "What do you hope to do after you graduate?",
            "Tell me a bit about your career goals after your degree.",
        ],
        "email": [
            "What’s the best email to reach you at?",
            "Could you share your email address?",
            "What's your email, so we can stay in touch?",
        ],
        "phone": [
            "And your phone number, please?",
            "Could you share your phone number?",
            "What’s your contact number?",
        ],
        "budget_min": [
            "What’s your budget range per year (USD)?",
            "Which budget range fits you per year (USD)?",
            "Roughly what’s your annual budget for studies (USD)?",
        ],
    }
    qr_defaults = {
        "financial": ["Fully funded scholarship", "Partially funded", "Self-funded"],
        "budget_min": ["$5,000-$10,000", "$10,000-$20,000", "$20,000-$40,000", "$40,000-$80,000"],
    }
    if field in variants:
        question = random.choice(variants[field])
        qid = f"ask_{field if field != 'budget_min' else 'budget'}"
        quick = qr_defaults.get(field, [])
        return (question, qid, quick)
    
    return ("Could you tell me more about your background?", None, [])


def _fast_normalize(intake: Dict[str, Any]):
    """Ultra-fast type normalization"""
    if isinstance(intake.get("email"), dict):
        intake["email"] = intake["email"].get("raw")
    if isinstance(intake.get("phone"), dict):
        intake["phone"] = intake["phone"].get("raw")
    
    if isinstance(intake.get("preferred_countries"), str):
        intake["preferred_countries"] = [c.strip() for c in intake["preferred_countries"].split(",") if c.strip()]
    
    if isinstance(intake.get("recent_grades"), (int, float)):
        intake["recent_grades"] = str(intake["recent_grades"])
    
    fin = intake.get("financial")
    if isinstance(fin, str):
        funding_type = "scholarship" if "scholar" in fin.lower() else \
                      "self-funded" if "self" in fin.lower() else \
                      "mixed" if "partial" in fin.lower() else fin
        intake["financial"] = {"funding_type": funding_type, "budget_range": None}
    
    et = intake.get("english_tests")
    if isinstance(et, dict):
        intake["english_tests"] = [et]
    elif isinstance(et, str):
        intake["english_tests"] = [{"test_name": et, "overall_score": None, "test_date": None}]


def _fallback_response(profile: Dict[str, Any]) -> Tuple[str, Optional[str], List[str], IntakeFields]:
    """Fast fallback when LLM unavailable"""
    FIELDS = [
        ("full_name", "Could you please share your full name?", []),
        ("age", "How old are you?", []),
        ("academic_level", "What's your current academic level?", []),
        ("field_of_study", "Which field are you interested in?", []),
        ("financial", "How will you fund your studies abroad?", 
         ["Fully funded scholarship", "Partially funded", "Self-funded"]),
    ]
    
    completed = set(profile.get("completed_fields", []))
    for key, question, quick_replies in FIELDS:
        if key not in completed:
            return question, f"ask_{key}", quick_replies, IntakeFields()
    
    return "Thanks! Could you share more about your background?", None, [], IntakeFields()


class UnifiedSingleCall:
    @staticmethod
    def respond(profile: Dict[str, Any], text: str) -> Tuple[str, Optional[str], List[str], IntakeFields]:
        return respond(profile, text)