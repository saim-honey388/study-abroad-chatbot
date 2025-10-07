from typing import Any, Dict, List, Optional, Tuple
import random
import logging
import time
from functools import lru_cache
import json
import re

from app.config import (
    GEMINI_API_KEY, GEMINI_MODEL,
    OPENAI_API_KEY, OPENAI_MODEL,
    ANTHROPIC_API_KEY, ANTHROPIC_MODEL,
    LLM_PROVIDER, LOG_LLM_DEBUG,
)
from app.schemas.intake import IntakeFields

_logger = logging.getLogger(__name__)

# ========================================
# 1. OPTIMIZED LLM INITIALIZATION
# ========================================
_llm_cache = None

@lru_cache(maxsize=1)
def _get_llm():
    """Cache LLM with optimized settings for speed"""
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
                temperature=0.1,
                max_retries=0,
                timeout=3,
                request_timeout=3,
                max_tokens=150,
            )
            _llm_cache = (llm, "openai", model)
            
        elif pref == "anthropic" and ANTHROPIC_API_KEY:
            from langchain_anthropic import ChatAnthropic
            llm = ChatAnthropic(
                model=ANTHROPIC_MODEL,
                api_key=ANTHROPIC_API_KEY,
                temperature=0.1,
                timeout=3,
                max_tokens=150,
            )
            _llm_cache = (llm, "anthropic", ANTHROPIC_MODEL)
            
        elif pref == "google" and GEMINI_API_KEY:
            from langchain_google_genai import ChatGoogleGenerativeAI
            llm = ChatGoogleGenerativeAI(
                model=GEMINI_MODEL or "gemini-1.5-flash",
                api_key=GEMINI_API_KEY,
                temperature=0.1,
                max_output_tokens=150,
            )
            _llm_cache = (llm, "gemini", GEMINI_MODEL or "gemini-1.5-flash")
        
        if _llm_cache is None and OPENAI_API_KEY:
            from langchain_openai import ChatOpenAI
            model = OPENAI_MODEL or "gpt-4o-mini"
            llm = ChatOpenAI(
                model=model,
                api_key=OPENAI_API_KEY,
                temperature=0.1,
                max_retries=0,
                timeout=3,
                request_timeout=3,
                max_tokens=150,
            )
            _llm_cache = (llm, "openai", model)

        return _llm_cache or (None, None, "n/a")
    except Exception as e:
        _logger.error(f"LLM init failed: {e}")
        return None, None, "n/a"


# ========================================
# 2. ULTRA-COMPACT SYSTEM PROMPT
# ========================================
COMPACT_SYSTEM_PROMPT = """You are an intake bot collecting student profile data conversationally.

FIELD ORDER: full_name → age → academic_level → recent_grades → field_of_study → preferred_countries → english_tests → financial → target_level → career_goals → email → phone

CRITICAL RULES:
1. NEVER re-ask fields that are already in completed array
2. Extract fields from current user message based on what was asked (last_asked field)
3. In "completed" array, return ONLY the NEW fields you extracted this turn (not all existing ones)
4. Ask next UNCOMPLETED field based on FIELD ORDER
5. Don't associate field_of_study with academic_level, they are different, field_of_study is the field of study you are interested in to pursue, academic_level is the current level of your studies.

CONTEXT AWARENESS:
- If last_asked="age" and user says "23" → extract age=23, return completed=["age"]
- If last_asked="recent_grades" and user says "3.18" → extract recent_grades="3.18", return completed=["recent_grades"]
- If last_asked="academic_level" and user says "BS AI UMT 2022" → extract all 4 fields, return completed=["academic_level","major","institution","year_completed"]

MULTI-FIELD EXTRACTION:
- "BS AI" → academic_level="Bachelor's" + major="Artificial Intelligence"
- "BS AI UMT 2022" → academic_level + major + institution + year_completed
- Expand: BS→Bachelor's, MS→Master's, AI→Artificial Intelligence, CS→Computer Science

FINANCIAL:
- If "fully funded"/"scholarship" → set budget_min=0, budget_max=0, return completed=["financial","budget_min","budget_max"]
- Else ask budget with replies: ["$5K-10K", "$10K-20K", "$20K-40K", "$40K+"]

OUTPUT JSON (exact keys):
- msg: friendly, engaging next question (aim for 15–30 words)
- next: ask_<next_uncompleted_field> (check completed array first!)
- replies: quick reply options array or empty
- data: only NEW extracted values from this turn
- completed: only NEW field names from this turn

VALIDATION: age 15-100, valid email, phone 10+ digits"""


# ========================================
# 3. FIELD METADATA
# ========================================
FIELD_ORDER = [
    "full_name", "age", "academic_level", "recent_grades", 
    "field_of_study", "preferred_countries", "english_tests",
    "financial", "target_level", "career_goals", "email", "phone"
]

QUICK_REPLIES = {
    "english_tests": ["IELTS", "TOEFL", "PTE", "Not yet"],
    "financial": ["Fully funded scholarship", "Partially funded", "Self-funded"],
    "budget_min": ["$5,000-$10,000", "$10,000-$20,000", "$50,000-$70,000"],
    # Mandatory reply sets
    "english_tests_score": ["6.0", "7.0", "7.5", "8.0"],
    "preferred_countries": ["USA", "UK", "Canada", "Germany", "other"],
}

QUESTIONS = {
    "full_name": "Let’s get to know you a bit — what’s your full name?",
    "age": "Thanks! And how old are you right now (in years)?",
    "academic_level": "Where are you in your studies currently — Bachelor’s, Master’s or PhD?",
    "recent_grades": "Great. What are your recent grades or GPA so I can note it down?",
    "field_of_study": "Awesome — which field would you like to pursue next for your studies?",
    "preferred_countries": "Any countries you’re leaning toward for studying abroad?",
    "english_tests": "Have you taken an English test (IELTS/TOEFL/PTE), or are you planning to?",
    "financial": "How do you plan to fund your studies abroad?",
    "target_level": "Which program level are you aiming for — Bachelor’s, Master’s or PhD?",
    "career_goals": "What are your career goals after completing your degree?",
    "email": "What’s the best email for us to reach you on?",
    "phone": "And what’s your phone number so we can stay in touch?",
    "budget_min": "What annual budget range (USD) should we consider for your studies?",
}


# ========================================
# 4. OPTIMIZED RESPOND FUNCTION
# ========================================
def respond(profile: Dict[str, Any], text: str) -> Tuple[str, Optional[str], List[str], IntakeFields]:
    start = time.perf_counter()
    
    try:
        # Fast greeting bypass
        if text.strip().lower() in {"hi", "hello", "hey", "salam"}:
            return (
                "Hi! Let's get started. What's your full name?",
                "ask_full_name",
                [],
                IntakeFields(**{k: None for k in IntakeFields.model_fields.keys()})
            )
        
        completed = set(profile.get("completed_fields", []))
        last_q = profile.get("_last_question_id")
        
        # Get LLM
        llm, provider, model = _get_llm()
        if not llm:
            return _fallback_response(profile)
        
        # COMPACT PROMPT
        last_field = last_q.replace("ask_", "") if last_q and last_q.startswith("ask_") else "none"
        uncompleted_fields = [f for f in FIELD_ORDER if f not in completed]
        
        user_prompt = f"""completed: {sorted(completed)}
uncompleted: {uncompleted_fields[:5]}
last_asked: {last_field}
user: {text[:100]}

Extract ONLY from user's response. Return JSON:"""

        # Build messages
        from langchain.prompts import ChatPromptTemplate
        prompt = ChatPromptTemplate.from_messages([
            ("system", COMPACT_SYSTEM_PROMPT),
            ("user", user_prompt)
        ])
        
        messages = prompt.format_messages()
        
        # Call LLM
        t_llm = time.perf_counter()
        try:
            resp = llm.invoke(messages)
            raw = (getattr(resp, "content", None) or "").strip()
            
            if raw.startswith("```"):
                raw = re.sub(r"```(?:json)?", "", raw).strip()
            
            out = json.loads(raw)
        except Exception as e:
            if LOG_LLM_DEBUG:
                _logger.warning(f"LLM error: {e}")
            return _fallback_response(profile)
        
        llm_time = (time.perf_counter() - t_llm) * 1000
        
        if LOG_LLM_DEBUG:
            try:
                print(f"\n{'='*60}")
                print(f"[LLM DEBUG] Provider: {provider} | Model: {model}")
                print(f"[LLM DEBUG] Latency: {llm_time:.0f}ms")
                print("[LLM DEBUG] INPUT:")
                print(json.dumps({"completed": sorted(completed), "last_asked": last_field, "text": text[:100]}, indent=2))
                print("\n[LLM DEBUG] OUTPUT:")
                print(json.dumps(out, indent=2))
                print(f"{'='*60}\n")
            except:
                pass
            _logger.info(f"⚡ {provider} | {llm_time:.0f}ms")
        
        # Parse response
        bot_msg = out.get("msg", "")
        next_q = out.get("next")
        replies = out.get("replies", [])
        data = out.get("data", {})
        llm_completed = set(out.get("completed", []))
        
        # Align bot message with next_q if mismatch (prevents wrong quick replies)
        def _qid_to_field(qid: Optional[str]) -> Optional[str]:
            if not qid or not isinstance(qid, str):
                return None
            if qid.startswith("ask_"):
                name = qid[4:]
                if name == "budget":
                    return "budget_min"
                return name
            return None

        def _infer_field_from_message(msg: str) -> Optional[str]:
            m = (msg or "").lower()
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
                return "target_level"
            if any(k in m for k in ["full name", "name"]):
                return "full_name"
            if "email" in m:
                return "email"
            if any(k in m for k in ["phone", "contact number"]):
                return "phone"
            return None

        intended_field = _qid_to_field(next_q)
        inferred_field = _infer_field_from_message(bot_msg) if isinstance(bot_msg, str) else None
        if intended_field and inferred_field and inferred_field != intended_field:
            # Replace bot message with our engaging default for intended field
            bot_msg = QUESTIONS.get(intended_field, bot_msg)
            # Reset replies to match intended field
            if next_q == "ask_english_tests":
                replies = QUICK_REPLIES.get("english_tests", [])
            elif next_q == "ask_financial":
                replies = QUICK_REPLIES.get("financial", [])
            elif next_q in ("ask_budget_min", "ask_budget"):
                replies = QUICK_REPLIES.get("budget_min", [])

        # SAFETY CHECK: Validate extraction matches what was asked
        text_lower = text.lower().strip()
        if last_field != "none" and last_field in FIELD_ORDER:
            # If asked for recent_grades and got number/GPA
            if last_field == "recent_grades":
                if re.match(r'^\d+\.?\d*$', text.strip()) or "gpa" in text_lower or "%" in text:
                    if "recent_grades" not in data:
                        data["recent_grades"] = text.strip()
                        llm_completed = {"recent_grades"}
                    # Remove wrong fields
                    wrong = {"academic_level", "age", "field_of_study"} & set(data.keys())
                    for w in wrong:
                        data.pop(w, None)
                        llm_completed.discard(w)
            
            # If asked for age and got number
            elif last_field == "age":
                if re.match(r'^\d{1,2}$', text.strip()):
                    age_val = int(text.strip())
                    if 15 <= age_val <= 100:
                        data = {"age": age_val}
                        llm_completed = {"age"}
            # Map target level reliably from user reply
            elif last_field == "target_level":
                if any(k in text_lower for k in ["bachelor", "bachelors", "b.sc", "bs"]):
                    data = {"target_level": "Bachelor's"}
                    llm_completed = {"target_level"}
                    data.pop("academic_level", None)
                elif any(k in text_lower for k in ["master", "masters", "m.sc", "ms", "mtech", "m.tech"]):
                    data = {"target_level": "Master's"}
                    llm_completed = {"target_level"}
                    data.pop("academic_level", None)
                elif any(k in text_lower for k in ["phd", "ph.d", "doctorate"]):
                    data = {"target_level": "PhD"}
                    llm_completed = {"target_level"}
                    data.pop("academic_level", None)
        
        # Merge completed fields
        final_completed = completed | llm_completed
        
        if LOG_LLM_DEBUG:
            _logger.info(f"[DEBUG] Existing: {sorted(completed)} | New: {sorted(llm_completed)} | Final: {sorted(final_completed)}")
        
        # Validate next_q doesn't re-ask completed field
        if next_q and next_q.startswith("ask_"):
            next_field_name = next_q.replace("ask_", "")
            if next_field_name in final_completed:
                if LOG_LLM_DEBUG:
                    _logger.warning(f"[DEBUG] Prevented re-asking: {next_field_name}")
                next_field = _find_next_field(final_completed)
                if next_field:
                    bot_msg = QUESTIONS.get(next_field, "Tell me more?")
                    next_q = f"ask_{next_field}"
                    replies = QUICK_REPLIES.get(next_field, [])
        
        # Handle fully funded
        if data.get("financial") and "fully funded" in str(data["financial"]).lower():
            data["budget_min"] = 0
            data["budget_max"] = 0
            final_completed.update(["financial", "budget_min", "budget_max"])
        
        # Normalize
        _fast_normalize(data)
        
        # Build intake
        intake_data = {}
        for k in IntakeFields.model_fields.keys():
            if k == "completed_fields":
                intake_data[k] = sorted(final_completed)
            else:
                val = data.get(k)
                intake_data[k] = val if val not in (None, "", [], {}) else None
        
        # Handle nested types
        if isinstance(intake_data.get("email"), dict):
            intake_data["email"] = intake_data["email"].get("raw")
        if isinstance(intake_data.get("phone"), dict):
            intake_data["phone"] = intake_data["phone"].get("raw")
        if isinstance(intake_data.get("financial"), str):
            ft = "scholarship" if "fully" in intake_data["financial"].lower() else \
                 "self-funded" if "self" in intake_data["financial"].lower() else "mixed"
            intake_data["financial"] = {"funding_type": ft, "budget_range": None}
        
        intake_obj = IntakeFields(**intake_data)
        
        # Check if all required completed
        required = set(FIELD_ORDER)
        if required.issubset(final_completed):
            bot_msg = "Thank you! We'll reach out shortly with next steps."
            next_q = None
            replies = []
        
        # Ensure relevant quick replies (mandatory for some fields)
        mandatory_reply_map = {
            "ask_english_tests": QUICK_REPLIES.get("english_tests", []),
            "ask_english_tests_score": QUICK_REPLIES.get("english_tests_score", []),
            "ask_preferred_countries": QUICK_REPLIES.get("preferred_countries", []),
            "ask_financial": QUICK_REPLIES.get("financial", []),
            "ask_budget": QUICK_REPLIES.get("budget_min", []),
            "ask_budget_min": QUICK_REPLIES.get("budget_min", []),
        }
        if next_q in mandatory_reply_map:
            replies = mandatory_reply_map[next_q]
        elif not replies:
            # Default suggestions per field when optional
            if next_q == "ask_budget_min" or next_q == "ask_budget":
                replies = QUICK_REPLIES.get("budget_min", [])

        # Auto-follow-up: if user just named an English test, ask for score next (no quick replies)
        if ("english_tests" in llm_completed or isinstance(data.get("english_tests"), (str, list, dict))) and next_q and next_q.startswith("ask_"):
            # If we got a test name this turn, switch to score question explicitly
            et_val = data.get("english_tests")
            got_name = False
            if isinstance(et_val, str) and et_val.strip():
                got_name = True
            elif isinstance(et_val, list) and et_val and isinstance(et_val[0], (str, dict)):
                got_name = True
            elif isinstance(et_val, dict) and et_val.get("test_name"):
                got_name = True
            if got_name:
                bot_msg = "Nice — what was your overall score or band for that test? If you’re not sure, a rough band is okay."
                next_q = "ask_english_tests_score"
                replies = QUICK_REPLIES.get("english_tests_score", [])

        # Fallback
        if not bot_msg or not next_q:
            next_field = _find_next_field(final_completed)
            if next_field:
                bot_msg = QUESTIONS.get(next_field, "Tell me more?")
                next_q = f"ask_{next_field}"
                replies = QUICK_REPLIES.get(next_field, [])
        
        # Store last question
        profile["_last_question_id"] = next_q
        
        total = (time.perf_counter() - start) * 1000
        if LOG_LLM_DEBUG:
            _logger.info(f"✅ Total: {total:.0f}ms")
        
        return bot_msg, next_q, replies, intake_obj
        
    except Exception as e:
        _logger.error(f"Error: {e}", exc_info=True)
        return _fallback_response(profile)


# ========================================
# 5. HELPER FUNCTIONS
# ========================================
def _find_next_field(completed: set) -> Optional[str]:
    """Find next uncompleted field"""
    for field in FIELD_ORDER:
        if field not in completed:
            return field
    return None


def _fast_normalize(data: Dict[str, Any]):
    """Quick type normalization"""
    if isinstance(data.get("email"), dict):
        data["email"] = data["email"].get("raw")
    if isinstance(data.get("phone"), dict):
        data["phone"] = data["phone"].get("raw")
    if isinstance(data.get("preferred_countries"), str):
        data["preferred_countries"] = [c.strip() for c in data["preferred_countries"].split(",")]
    if isinstance(data.get("recent_grades"), (int, float)):
        data["recent_grades"] = str(data["recent_grades"])
    # Normalize english_tests into a list of objects
    et = data.get("english_tests")
    if isinstance(et, str) and et.strip():
        data["english_tests"] = [{
            "test_name": et.strip(),
            "overall_score": None,
            "test_date": None,
        }]
    elif isinstance(et, dict):
        # Ensure required keys and wrap into list
        tn = et.get("test_name")
        oscore = et.get("overall_score") if "overall_score" in et else None
        tdate = et.get("test_date") if "test_date" in et else None
        data["english_tests"] = [{
            "test_name": tn,
            "overall_score": oscore,
            "test_date": tdate,
        }]
    elif isinstance(et, list):
        normalized_list = []
        for item in et:
            if isinstance(item, str):
                normalized_list.append({
                    "test_name": item.strip(),
                    "overall_score": None,
                    "test_date": None,
                })
            elif isinstance(item, dict):
                normalized_list.append({
                    "test_name": item.get("test_name"),
                    "overall_score": item.get("overall_score"),
                    "test_date": item.get("test_date"),
                })
        data["english_tests"] = normalized_list if normalized_list else None


def _fallback_response(profile: Dict[str, Any]) -> Tuple[str, Optional[str], List[str], IntakeFields]:
    """Fast fallback"""
    completed = set(profile.get("completed_fields", []))
    next_field = _find_next_field(completed)
    
    if next_field:
        return (
            QUESTIONS.get(next_field, "Tell me more?"),
            f"ask_{next_field}",
            QUICK_REPLIES.get(next_field, []),
            IntakeFields()
        )
    
    return "Thanks! Could you share more?", None, [], IntakeFields()


class UnifiedSingleCall:
    @staticmethod
    def respond(profile: Dict[str, Any], text: str) -> Tuple[str, Optional[str], List[str], IntakeFields]:
        return respond(profile, text)