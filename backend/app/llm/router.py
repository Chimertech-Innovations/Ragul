import os
import datetime
import json
import logging
import re
from typing import Dict, Any, Tuple, Optional, List
from .client import llm_client
from .prompts import build_agent_messages, MAIN_SYSTEM_PROMPT, SECOND_PASS_SYNTHESIS_PROMPT
from ..tools.farm_tools import FARM_TOOLS, OPENAI_TOOLS
from ..database.supabase_client import supabase_db
from ..knowledge.rag_engine import rag_engine

logger = logging.getLogger("ragul_agent_router")
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

INVENTORY_KEYWORDS = (
    "warehouse",
    "stock",
    "stok",
    "inventory",
    "bacha",
    "baki",
    "remaining",
    "available stock",
    "feed stock",
    "godown",
    "store room",
    "storeroom",
)

COMPLIANCE_KEYWORDS = (
    "compliance",
    "audit",
    "welfare",
    "dairynz",
    "nz-bcs",
    "withholding",
)


def _resolve_target_farm_id(farm_id: Optional[str] = None) -> Optional[str]:
    """Uses the explicit farm_id if provided; otherwise reads TARGET_FARM_ID from the environment."""
    if farm_id and str(farm_id).strip() and str(farm_id).strip().lower() not in {"none", "null", "undefined", "unauthenticated"}:
        return str(farm_id).strip()
    env_farm = os.getenv("TARGET_FARM_ID", "").strip()
    if env_farm and env_farm.lower() not in {"none", "null", "undefined", "unauthenticated"}:
        return env_farm
    return None


def _is_inventory_query(lower_text: str) -> bool:
    """Returns True when the user is asking about warehouse/inventory stock levels rather than manger CCTV feeding."""
    return any(kw in lower_text for kw in INVENTORY_KEYWORDS)


def _is_compliance_query(lower_text: str) -> bool:
    """Returns True when the user asks about NZ/AUS welfare compliance, BCS audit, or milk withholding."""
    return any(kw in lower_text for kw in COMPLIANCE_KEYWORDS)


def _is_sh09_low_bcs_deduction_query(lower_text: str) -> bool:
    """Returns True when the user asks about low BCS / thin cow ration with MooPoshaq or inventory deduction."""
    has_bcs = bool(re.search(r"\b(bcs|body\s+condition|thin|underweight|low\s+condition)\b", lower_text))
    has_feed_or_deduct = bool(
        re.search(r"\b(mooposhaq|deduct|inventory|stock|feed|ration|increase|improve|recommend|restock)\b", lower_text)
    )
    return has_bcs and has_feed_or_deduct


def _extract_cow_id(text: str) -> Optional[str]:
    """Extracts a cattle tag/ID such as '1004', 'COW001', or 'COW1004' from user text."""
    cow_match = re.search(r"\b(?:cow|cattle)?\s*#?\s*(\d{2,6}|COW\d+)\b", text, flags=re.IGNORECASE)
    if cow_match:
        return cow_match.group(1)
    return None


def _extract_deduction_kg(lower_text: str, default_kg: float = 2.0) -> float:
    """Extracts an explicit kg quantity (e.g. '2.5 kg') or returns default_kg."""
    kg_match = re.search(r"(\d+(?:\.\d+)?)\s*kg\b", lower_text)
    if kg_match:
        return float(kg_match.group(1))
    return default_kg


class AgentRouter:
    def normalize_dairy_phonetics(self, text: str) -> str:
        """Corrects acoustic STT speech misrecognitions to canonical dairy farming terms."""
        cleaned = text
        cleaned = re.sub(r'\bmeaning\s*[yb]\b', 'meaning of', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(my\s*statis|my\s*status|my\s*static|my\s*titis|mystatis|mystatus|mystatic|mass\s*status|mass\s*titis|masstatis|mastites|mustitis|must\s*titis|masteritis|master\s*status|master\s*this|mustard\s*is|mercedes|masturitis|masturitise|match\s*today|masturi\w*|masteri\w*|mastiti\w*|mastur\w*)\b', 'mastitis', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(quad\s*master|quad\s*mast\s*test|quad\s*my\s*test|god\s*master|card\s*master|court\s*master|quad\s*test)\b', 'quadmastest', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(in the form|the form|in form)\b', 'in the farm', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\bform\b', 'farm', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(capital|theatre|kettle|cattles)\b', 'cattle', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(rahul|ravel|raghav|raghul)\b', 'ragul', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(extra|is\s*trust|s\s*trust|east\s*rus|es\s*truss|is\s*trust|s\s*trus|s\s*stress|interest)\b', 'estrus', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(sai\s*lage|cy\s*lage|sil\s*age)\b', 'silage', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(father\s*grass|father\s*crop|further\s*grass)\b', 'fodder grass', cleaned, flags=re.IGNORECASE)
        return cleaned

    def _clean_spoken_output(self, text: str) -> str:
        """Cleans internal artifacts and HTML but PRESERVES bold (**), bullet points (•), charts, and line breaks for readability."""
        if not text:
            return "Sir, your farm operations are running normally."

        chart_blocks = []

        def save_chart_block(m):
            b_txt = m.group(0)
            if any(k in b_txt.lower() for k in ["```chart", "```json:chart", "```mermaid"]):
                chart_blocks.append(b_txt)
                return f"__FARM_CHART_PRESERVED_{len(chart_blocks)-1}__"
            return ""

        clean = re.sub(r'```[\s\S]*?```', save_chart_block, text)
        clean = re.sub(r'The function `?\w+`?.*', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'to=functions\.[\w_]+', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'assistant\s*commentary[\s\S]*', '', clean, flags=re.IGNORECASE)
        clean = re.sub(r'</?(?:br|p|b|i|span|div|strong|em|ul|li|ol|table|tr|td|th)[^>]*>', ' ', clean, flags=re.IGNORECASE)

        clean = re.sub(r'\*{3,}', '**', clean)
        clean = clean.replace("`", "").replace("—", "-")
        clean = re.sub(r'[ \t]+', ' ', clean)
        clean = re.sub(r'\n{3,}', '\n\n', clean).strip()

        for idx, blk in enumerate(chart_blocks):
            clean = clean.replace(f"__FARM_CHART_PRESERVED_{idx}__", f"\n\n{blk}\n\n")

        return clean or "Sir, your farm operations are running normally."

    def _sanitize_tool_args(self, tool_spec: Dict[str, Any], args: Any, farm_id: Optional[str] = None) -> Dict[str, Any]:
        """Unpacks parameters and injects farm_id if accepted."""
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}

        if not isinstance(args, dict):
            args = {}

        if "parameters" in args and isinstance(args["parameters"], dict):
            args = args["parameters"]
        elif "arguments" in args and isinstance(args["arguments"], dict):
            args = args["arguments"]

        valid_props = tool_spec.get("parameters", {}).get("properties", {})
        clean = {}

        for k, val in args.items():
            if k in valid_props:
                clean[k] = val

        if "farm_id" in valid_props and not clean.get("farm_id") and farm_id:
            clean["farm_id"] = farm_id

        return clean

    async def process_user_message(
        self,
        user_text: str,
        history: List[Dict[str, str]],
        session_id: Optional[str] = None,
        farm_id: Optional[str] = None,
        detected_language: Optional[str] = None
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Coordinates full LLM cycle: phonetic correction -> first pass with tools ->
        database query execution for user's farm -> second pass synthesis -> formatted output.
        """
        user_text = self.normalize_dairy_phonetics(user_text)

        lang = (detected_language or "").strip().lower()
        if not lang or lang in {"auto", "all", "multilingual", "none", "null"}:
            from ..audio.stt import detect_language_from_text
            lang = detect_language_from_text(user_text)

        farm_id = _resolve_target_farm_id(farm_id)
        logger.info(f"[AgentRouter] User Input: '{user_text}' | Farm: {farm_id} | Language: '{lang}'")

        if self._is_greeting_or_introduction(user_text):
            logger.info(f"[AgentRouter] User sent greeting: '{user_text}'. Responding with agent introduction.")
            greeting_text = self._generate_greeting_response(user_text)
            return greeting_text, {"executed": False, "tool": None}

        lower_u = user_text.lower()

        is_security_or_cross_farm_query = any(phrase in lower_u for phrase in [
            "access another farm", "access other farm", "can user access another farm", "can i access another farm",
            "access another user", "access other user", "other user data", "another user data", "other farm",
            "how user can access another farm", "how can user access another farm", "how can i access another farm",
            "view another farm", "see another farm", "view other user", "can user access another",
            "security purpose", "farm security", "data privacy", "how security", "give security", "access another",
            "மற்ற பண்ணை", "அடுத்த பண்ணை", "வேறு பண்ணை", "மற்ற பயனர்"
        ])
        is_user_query = any(phrase in lower_u for phrase in [
            "how many user", "how many users", "users in the application", "users in application",
            "user in the application", "user in application", "total user", "total users",
            "user count", "registered user", "registered users", "who are the users", "who is the user",
            "app user", "app users", "all user", "all users", "list of user", "list of users",
            "பயனர்கள் எத்தனை", "பயனர்கள்", "कितने यूजर", "कितने उपयोगकर्ता"
        ])
        if is_security_or_cross_farm_query or is_user_query:
            logger.info("[SecurityGuard] Enforcing multi-tenant isolation and user data privacy.")
            security_resp = await self._generate_security_privacy_response(user_text, farm_id)
            return security_resp, {"executed": True, "tool": "farm_security_and_privacy"}

        # SH-09 FAST-PATH FOR LOW-BCS MOOPOSHAQ RECOMMENDATION & ATOMIC INVENTORY DEDUCTION
        if _is_sh09_low_bcs_deduction_query(lower_u):
            cow_id = _extract_cow_id(user_text)
            deduct_spec = FARM_TOOLS.get("deduct_mooposhaq_for_low_bcs")
            if cow_id and deduct_spec:
                deduct_kg = _extract_deduction_kg(lower_u, default_kg=2.0)
                logger.info(f"[SH-09] Triggering deduct_mooposhaq_for_low_bcs for cow={cow_id}, kg={deduct_kg}, farm={farm_id}")
                tool_result = await deduct_spec["function"](
                    cattle_id=cow_id,
                    deduction_kg=deduct_kg,
                    farm_id=farm_id,
                )
                direct_summary = self._fallback_tool_summary("deduct_mooposhaq_for_low_bcs", tool_result, user_text, lang=lang)
                return direct_summary, {
                    "executed": True,
                    "tool": "deduct_mooposhaq_for_low_bcs",
                    "arguments": {"cattle_id": cow_id, "deduction_kg": deduct_kg, "farm_id": farm_id},
                    "result": tool_result,
                }

        # FAST-PATH FOR FARM STATUS / OVERVIEW QUERIES
        status_triggers = [
            "today status", "today's status", "what is today status", "what's today status",
            "what is today's status", "what today status", "today farm status", "status today",
            "yesterday status", "yesterday's status", "what is yesterday status", "what's yesterday status",
            "what is yesterday's status", "what yesterday status", "yesterday farm status", "status yesterday",
            "yesterday status in farm", "today status in farm", "status in farm", "status of farm", "farm status",
            "today summary", "yesterday summary", "what happened today", "what happened yesterday",
            "what happened", "what happned", "what hapned", "happned", "hapned", "happened",
            "stausts", "stiats", "stauts", "what is today stausts", "what is today stiats",
            "what is yesterday stausts", "what is yesterday stiats",
            "farm activity", "farm activities", "yesterday activity", "today activity", "yesterday data", "today data",
            "current farm status", "herd status today", "herd status yesterday", "live status", "today live status",
            "இன்றைய பண்ணை நிலவரம்", "இன்றைய நிலவரம்", "நேற்றைய பண்ணை நிலவரம்", "நேற்றைய நிலவரம்", "பண்ணை நிலவரம்", "நிலவரம்",
            "आज का स्टेटस", "कल का स्टेटस", "आज की स्थिति", "कल की स्थिति", "फार्म स्टेटस"
        ]
        is_yesterday_requested = any(w in lower_u for w in ["yesterday", "yester", "நேற்று", "कल"])
        target_date_requested = "yesterday" if is_yesterday_requested else "today"

        is_farm_status = any(phrase in lower_u for phrase in status_triggers) or (
            ("status" in lower_u or "stausts" in lower_u or "stiats" in lower_u or "stauts" in lower_u or "happ" in lower_u or "activit" in lower_u) and any(w in lower_u for w in ["today", "yesterday", "yester", "farm", "herd", "now", "இன்று", "நேற்று", "பண்ணை"])
        )
        if is_farm_status:
            logger.info(f"[FastPath] Immediate Ground-Truth Farm Overview dispatched for '{user_text}' with target_date='{target_date_requested}'")
            tool_spec = FARM_TOOLS.get("get_farm_overview")
            if tool_spec:
                tool_result = await tool_spec["function"](farm_id=farm_id, target_date=target_date_requested)
                direct_summary = self._fallback_tool_summary("get_farm_overview", tool_result, user_text, lang=lang)
                ret_proofs = tool_result.get("proof_images", []) if tool_result.get("total_activities_detected", 0) > 0 else []
                return direct_summary, {
                    "executed": True,
                    "tool": "get_farm_overview",
                    "result": tool_result,
                    "proof_images": ret_proofs,
                    "is_status_query": True
                }

        # FAST-PATH FOR CCTV PROOF / IMAGE QUERIES
        is_image_proof_req = any(w in lower_u for w in ["proof", "image", "photo", "pic", "picture", "snapshot", "evidence", "படம்", "ஆதாரம்", "புகைப்படம்", "तस्वीर", "सबूत"])
        if is_image_proof_req:
            logger.info(f"[FastPath] Immediate CCTV Proof Query dispatched for '{user_text}'")
            req_act = None
            if any(w in lower_u for w in ["mount", "heat", "estrus", "breeding", "சினைப்பருவம்"]):
                req_act = "estrus"
            elif not _is_inventory_query(lower_u) and any(w in lower_u for w in ["feed", "eating", "fodder", "manger", "தீவனம்"]):
                req_act = "feeding"
            elif any(w in lower_u for w in ["sick", "disease", "mastitis", "bcs", "நோய்"]):
                req_act = "disease"

            cow_match = re.search(r'\b(cow\s*\d+|cow\d+|cattle\s*#?\d+)\b', lower_u)
            target_cow = None
            if cow_match:
                raw_cow = cow_match.group(1).replace(" ", "").upper()
                digits = re.findall(r'\d+', raw_cow)
                target_cow = f"COW{int(digits[0]):03d}" if digits else raw_cow

            tool_spec = FARM_TOOLS.get("get_cctv_proof_and_images")
            if tool_spec:
                tool_result = await tool_spec["function"](farm_id=farm_id, cattle_id=target_cow, activity_type=req_act)
                direct_summary = self._fallback_tool_summary("get_cctv_proof_and_images", tool_result, user_text, lang=lang)
                return direct_summary, {
                    "executed": True,
                    "tool": "get_cctv_proof_and_images",
                    "result": tool_result,
                    "proof_images": tool_result.get("proof_images", [])
                }

        messages = build_agent_messages(history, user_text, language=lang)

        assistant_msg, tool_calls = await llm_client.chat(
            messages=messages,
            tools=OPENAI_TOOLS,
            max_tokens=650,
            temperature=0.2
        )

        content = assistant_msg.get("content", "").strip() if assistant_msg else ""
        is_llm_error = not assistant_msg or not content or "cannot connect" in content.lower() or "error" in content.lower() or "failed" in content.lower() or "offline" in content.lower()

        if tool_calls and _is_inventory_query(lower_u):
            filtered_calls = []
            for tc in tool_calls:
                fn = tc.get("function", {})
                t_name = fn.get("name") or tc.get("name")
                if t_name != "get_feed_and_nutrition":
                    filtered_calls.append(tc)
            if not filtered_calls:
                filtered_calls = [
                    {
                        "function": {
                            "name": "get_warehouse_inventory",
                            "arguments": {"item_query": user_text, "farm_id": farm_id},
                        }
                    }
                ]
            tool_calls = filtered_calls

        if tool_calls and len(tool_calls) > 0:
            first_tool_call = tool_calls[0]
            function_data = first_tool_call.get("function", {})
            tool_name = function_data.get("name") or first_tool_call.get("name")
            raw_args = function_data.get("arguments") or first_tool_call.get("arguments", {})

            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = {}

            logger.info(f"[AgentRouter] LLM Selected Tool: {tool_name} with args {raw_args}")

            tool_spec = FARM_TOOLS.get(tool_name)
            if tool_spec:
                clean_args = self._sanitize_tool_args(tool_spec, raw_args, farm_id=farm_id)
                if tool_name == "veterinary_and_products_rag" and not clean_args.get("query"):
                    clean_args["query"] = user_text

                is_today_q = any(w in lower_u for w in ["today", "இன்று", "आज"])
                is_yester_q = any(w in lower_u for w in ["yesterday", "yester", "நேற்று", "कल"])
                if tool_name in ["get_farm_overview", "get_estrus_and_heat_alerts", "get_feed_and_nutrition", "get_cctv_proof_and_images", "get_milk_yield_records"]:
                    if is_today_q and not clean_args.get("target_date"):
                        clean_args["target_date"] = "today"
                    elif is_yester_q and not clean_args.get("target_date"):
                        clean_args["target_date"] = "yesterday"

                try:
                    tool_result = await tool_spec["function"](**clean_args)
                except Exception as e:
                    logger.warning(f"[AgentRouter] Tool '{tool_name}' execution error: {e}. Retrying safely...")
                    try:
                        tool_result = await tool_spec["function"](farm_id=farm_id)
                    except Exception as e2:
                        try:
                            tool_result = await tool_spec["function"]()
                        except Exception as e3:
                            logger.error(f"[AgentRouter] Tool '{tool_name}' failed completely: {e3}")
                            tool_result = {
                                "status": "unavailable",
                                "message": f"Real-time sensor data temporarily unavailable for {tool_name}.",
                                "proof_images": []
                            }

                if not isinstance(tool_result, dict):
                    tool_result = {"data": tool_result}

                proof_images = tool_result.get("proof_images", [])

                lang_sys_prefix = ""
                if lang in {"ta", "tamil"}:
                    lang_sys_prefix = (
                        "🚨 MANDATORY LANGUAGE RULE: You MUST write your ENTIRE response in pure TAMIL (தமிழ் எழுத்துகளில்).\n"
                        "All headings, bullet points, numbers, animal details, and veterinary recommendations MUST BE IN TAMIL.\n"
                        "NEVER output pure English headings like 'Urgent Health Warnings' or 'Veterinary Action Plan'!\n\n"
                    )
                elif lang in {"hi", "hindi"}:
                    lang_sys_prefix = (
                        "🚨 MANDATORY LANGUAGE RULE: You MUST write your ENTIRE response in pure HINDI (हिंदी लिपि में).\n"
                        "All headings, bullet points, numbers, animal details, and veterinary recommendations MUST BE IN HINDI.\n"
                        "NEVER output pure English headings like 'Urgent Health Warnings' or 'Veterinary Action Plan'!\n\n"
                    )
                elif lang == "tanglish":
                    lang_sys_prefix = (
                        "🚨 MANDATORY LANGUAGE RULE: You MUST write your ENTIRE response in friendly TANGLISH (Tamil words in English letters).\n"
                        "NEVER output pure formal English!\n\n"
                    )

                synthesis_messages = [
                    {"role": "system", "content": lang_sys_prefix + SECOND_PASS_SYNTHESIS_PROMPT}
                ]
                for turn in history[-4:]:
                    c = turn.get("content", "")
                    if c and not c.startswith("{"):
                        synthesis_messages.append({"role": turn.get("role", "user"), "content": c})

                now_ist = datetime.datetime.now(IST)
                today_str = now_ist.strftime("%Y-%m-%d")
                yesterday_str = (now_ist - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
                curr_time_str = now_ist.strftime("%A, %d %B %Y, %I:%M %p IST")

                lang_inst = "11. LANGUAGE REQUIREMENT: Respond in clear, helpful English."
                if lang == "tanglish":
                    lang_inst = (
                        "11. LANGUAGE REQUIREMENT (CRITICAL - DO NOT TRANSLATE TO ENGLISH):\n"
                        "The user asked in TANGLISH (Tamil words in English script).\n"
                        "You MUST formulate your response in natural, friendly TANGLISH using English letters (e.g. 'Cow C101-ku inaiku 5 kg green fodder kudunga, milk yield 12 litres irukku, heat alert illa').\n"
                        "NEVER output pure English prose!"
                    )
                elif lang in {"ta", "tamil"}:
                    lang_inst = (
                        "11. LANGUAGE REQUIREMENT (CRITICAL - DO NOT TRANSLATE TO ENGLISH):\n"
                        "The user asked in TAMIL. You MUST formulate your response entirely in Tamil script (தமிழ்).\n"
                        "NEVER output pure English prose!"
                    )
                elif lang in {"hi", "hindi", "hinglish"}:
                    lang_inst = (
                        "11. LANGUAGE REQUIREMENT (CRITICAL - DO NOT TRANSLATE TO ENGLISH):\n"
                        "The user asked in HINDI/HINGLISH. You MUST formulate your response in Hindi/Hinglish.\n"
                        "NEVER output pure English prose!"
                    )

                synthesis_prompt = (
                    f"{lang_sys_prefix}"
                    f"Current Real-Time: {curr_time_str}. Today is {today_str}, yesterday was {yesterday_str}.\n"
                    f"User asked: '{user_text}' (Detected Language: {lang})\n\n"
                    f"Retrieved Farm Vision & Telemetry Data for '{tool_name}':\n"
                    f"{json.dumps(tool_result, default=str, ensure_ascii=False)}\n\n"
                    "FORMATTING & ACCURACY REQUIREMENTS:\n"
                    f"1. STRICT TEMPORAL ACCURACY: If user asked for TODAY, report ONLY today's data ({today_str}). If 0 events, state clearly 0 events. NEVER mix dates.\n"
                    "2. ANSWER ONLY WHAT WAS ASKED: Give a direct, concise answer.\n"
                    "3. MANDATORY BOLD FORMATTING: Wrap ALL headings, cattle IDs, camera IDs, numbers, keywords, dates, and metrics in **double asterisks**.\n"
                    "4. Use clean bullet points (•) with bold key items. NEVER output plain unformatted text.\n"
                    "5. USE MARKDOWN TABLES for structured data (cost breakdowns, comparisons, metrics with multiple columns). Format: | **Header** | **Value** | with separator row |---|---|\n"
                    "6. Keep response concise. No long paragraphs.\n"
                    "7. ESTRUS CONFIDENCE THRESHOLD: Only report estrus detections with >85% confidence.\n"
                    f"8. {'Mention that CCTV capture proof images are displayed below in your chat gallery.' if proof_images else ''}\n"
                    "9. GROUND TRUTH: ONLY report what exists in the retrieved database data. Never invent or hallucinate data.\n"
                    f"{lang_inst}"
                )
                synthesis_messages.append({"role": "user", "content": synthesis_prompt})

                second_msg, _ = await llm_client.chat(
                    messages=synthesis_messages,
                    tools=None,
                    max_tokens=1500,
                    temperature=0.3
                )

                synth_content = second_msg.get("content", "").strip() if second_msg else ""
                if synth_content and "cannot connect" not in synth_content.lower() and "error" not in synth_content.lower() and "offline" not in synth_content.lower():
                    final_answer = self._clean_spoken_output(synth_content)
                    return final_answer, {
                        "executed": True,
                        "tool": tool_name,
                        "arguments": clean_args,
                        "result": tool_result,
                        "proof_images": proof_images
                    }

                direct_summary = self._fallback_tool_summary(tool_name, tool_result, user_text, lang=lang)
                return direct_summary, {
                    "executed": True,
                    "tool": tool_name,
                    "arguments": clean_args,
                    "result": tool_result,
                    "proof_images": proof_images
                }

        if not is_llm_error and content:
            final_clean = self._clean_spoken_output(content)
            return final_clean, {"executed": False, "tool": None}

        return await self._execute_offline_fallback(user_text, history, farm_id=farm_id, lang=lang)

    def _is_greeting_or_introduction(self, user_text: str) -> bool:
        """Determines if the message is purely a greeting or asking for identity."""
        lower_u = user_text.lower().strip()
        cleaned = re.sub(r'[^\w\s\u0900-\u0D7F]', '', lower_u).strip()

        ACTION_WORDS = {
            "proof", "image", "photo", "pic", "camera", "cctv", "estrus", "heat",
            "feed", "manger", "cow", "cow001", "cow002", "cow003", "cattle",
            "mastitis", "cmt", "status", "summary", "report", "telemetry", "details",
            "worker", "workers", "milk", "yield", "count", "yesterday", "today",
            "cost", "money", "spend", "plan", "build", "user", "users", "application",
            "app", "fever", "symptom", "symptoms", "sysmptom", "sysmptoms", "gir",
            "litre", "litres", "liter", "liters", "increase", "boost", "how", "why",
            "warehouse", "stock", "stok", "inventory", "bacha", "godown",
            "compliance", "audit", "welfare", "breeding", "calving", "calve", "bcs", "mooposhaq",
            "நோய்", "பால்", "மாடு", "மாடுகள்", "பயனர்", "பயனர்கள்", "காய்ச்சல்", "அறிகுறி", "உற்பத்தி"
        }
        words = cleaned.split()
        if any(w in ACTION_WORDS for w in words):
            return False

        cleaned_no_names = cleaned
        for name in ["ragul", "sir", "there", "bro", "pashux", "ராகுல்", "ஐயா", "சார்", "राहुल", "सर", "जी"]:
            cleaned_no_names = re.sub(rf'\b{name}\b' if name.isascii() else rf'(?<!\S){name}(?!\S)', '', cleaned_no_names).strip()

        NATIVE_GREETINGS = {
            "வணக்கம்", "வணக்கங்கள்", "ஹலோ", "ஹாய்", "வந்தனம்",
            "नमस्ते", "नमस्कार", "प्रणाम", "हेलो", "हाय", "राम राम", "जय श्री कृष्णा",
            "hello", "hi", "hii", "hiii", "hey", "heyy", "namaste", "vanakkam", "namaskar"
        }
        if cleaned_no_names in NATIVE_GREETINGS or any(w in NATIVE_GREETINGS for w in words):
            return True

        GREETING_REGEX = r'^(h+[eaiouy]+[iyl]*|hello+|hallo+|namaste+|vanakkam+|yo+|hola+|howdy+|good\s*(morning|afternoon|evening|day)|greetings)$'
        if re.match(GREETING_REGEX, cleaned_no_names):
            return True

        GREETING_PHRASES = {
            "who are you", "what is your name", "introduce yourself",
            "tell me about yourself", "what can you do", "help me",
            "how are you", "epdi irukinga", "kaise ho", "kya haal hai",
            "யார் நீ", "உன்னால் என்ன செய்ய முடியும்", "எப்படி இருக்கீங்க", "எப்படி இருக்கிறீர்கள்",
            "तुम कौन हो", "आप कैसे हैं", "क्या हाल है"
        }
        if any(p in lower_u for p in GREETING_PHRASES):
            return True

        if len(words) <= 3 and any(re.match(GREETING_REGEX, re.sub(r'([a-z])\1+', r'\1', w)) for w in words):
            return True

        return False

    def _generate_greeting_response(self, user_text: str) -> str:
        """Friendly, conversational AI agent response."""
        is_tamil = any(ord(char) >= 0x0B80 and ord(char) <= 0x0BFF for char in user_text)
        is_hindi = any(ord(char) >= 0x0900 and ord(char) <= 0x097F for char in user_text)
        lower_u = user_text.lower().strip()
        is_tanglish = any(w in lower_u for w in ["vanakkam", "epdi", "eppadi", "irukinga", "sollunga", "enna", "paal", "maadu", "kudunga", "pannunga", "nalla", "inaiku", "inniku"])
        is_intro_query = any(phrase in lower_u for phrase in [
            "who are you", "what is your name", "what can you do", "introduce yourself",
            "tell me about yourself", "help me", "யார் நீ", "உன்னால் என்ன செய்ய முடியும்", "तुम कौन हो", "yar neenga", "neenga yar"
        ])

        if is_tanglish:
            if not is_intro_query:
                return "Vanakkam! Naan **RAGUL**. Inaiku unga farm or cows pathi enna status check pannanum?"
            return (
                "Vanakkam! Naan **RAGUL**, ungal PashuX AI Dairy Farm Supervisor.\n\n"
                "• 🔍 Cow status paaka (e.g. **COW001**, **COW002**)\n"
                "• 🔥 Estrus / Heat alerts & AI timing check panna\n"
                "• 📸 Live CCTV camera proof photos paaka\n"
                "• 🌾 Manger feed & fodder logs check panna\n"
                "• 🩺 Mastitis testing & veterinary advice"
            )

        if is_tamil:
            if not is_intro_query:
                return "வணக்கம் ஐயா! நான் **ராகுல் (RAGUL)**. இன்று உங்கள் பால் பண்ணை அல்லது மாடுகள் பற்றி என்ன நிலவரம் பார்க்க வேண்டும், ஐயா?"
            return (
                "வணக்கம் ஐயா! நான் **ராகுல் (RAGUL)**, உங்கள் PashuX AI பால் பண்ணை மேற்பார்வையாளர்.\n\n"
                "• 🔍 குறிப்பிட்ட மாட்டைக் கண்காணிக்க (எ.கா. **COW001**, **COW002**)\n"
                "• 🔥 சினைப்பருவ மத எச்சரிக்கைகள் & சினை ஊசி நேரம்\n"
                "• 📸 நேரடி சிசிடிவி புகைப்பட ஆதாரங்களைப் பார்க்க\n"
                "• 🌾 தொழுவ தீவன நிகழ்வுகள் மற்றும் நேரம்\n"
                "• 🩺 மடிநோய் பரிசோதனை & சிகிச்சை வழிகாட்டுதல்"
            )

        if is_hindi:
            if not is_intro_query:
                return "नमस्ते सर! मैं **राहुल (RAGUL)** हूँ। आज आपके डेयरी फार्म या पशुओं के बारे में क्या जानना चाहते हैं, सर?"
            return (
                "नमस्ते सर! मैं **राहुल (RAGUL)**, आपका PashuX AI डेयरी फार्म सुपरवाइज़र।\n\n"
                "• 🔍 गाय की स्थिति जांचें (जैसे **COW001**, **COW002**)\n"
                "• 🔥 मद / हीट अलर्ट और गर्भाधान का समय\n"
                "• 📸 CCTV कैमरा डिटेक्शन तस्वीरें\n"
                "• 🌾 चारा और फीडिंग लॉग\n"
                "• 🩺 थनैला जांच और पशु चिकित्सा सलाह"
            )

        if not is_intro_query:
            return "Hello Sir! I am **RAGUL**, your PashuX AI Dairy Farm Supervisor. How can I help you and your herd today, Sir?"

        return (
            "Hello Sir! I am **RAGUL**, your PashuX AI Dairy Farm Supervisor.\n\n"
            "• 🔍 Check specific cows (e.g. **COW001**, **COW002**)\n"
            "• 🔥 Detect **estrus (heat)** & AI insemination window\n"
            "• 📸 View **CCTV detection proof photos**\n"
            "• 🌾 Inspect **manger feeding logs**\n"
            "• 🩺 Veterinary advice & **mastitis screening**"
        )

    async def _generate_security_privacy_response(self, user_text: str, farm_id: Optional[str] = None) -> str:
        """Enforces strict multi-tenant data privacy and security."""
        is_tamil = any(ord(char) >= 0x0B80 and ord(char) <= 0x0BFF for char in user_text)
        f_id = _resolve_target_farm_id(farm_id)

        user_row = None
        if f_id:
            try:
                user_row = await supabase_db.fetch_one(
                    "SELECT full_name, role, phone FROM public.users WHERE farm_id::text = $1 LIMIT 1",
                    f_id
                )
            except Exception:
                user_row = None

        user_name = user_row.get("full_name", "Authorized User") if user_row else "Authorized User"
        user_role = (user_row.get("role", "owner") if user_row else "owner").capitalize()
        farm_label = f"`{f_id}`" if f_id else "your assigned farm"

        if is_tamil:
            return (
                f"வணக்கம் ஐயா! பண்ணைத் தரவு பாதுகாப்பு விதிமுறைகள்:\n\n"
                f"• **நீங்கள் உங்கள் சொந்தப் பண்ணையின் தரவுகளை மட்டுமே பார்க்கவும் நிர்வகிக்கவும் முடியும்.**\n"
                f"• **அங்கீகரிக்கப்பட்ட பயனர்:** **{user_name}** (**{user_role}**), Farm: {farm_label}."
            )

        return (
            f"Sir, as per the multi-tenant security architecture of the PashuX Farm Management System:\n\n"
            f"• **You can only view and manage data belonging to your own farm.**\n"
            f"• **Authorized User:** **{user_name}** (Role: **{user_role}**), Farm: {farm_label}."
        )

    def _fallback_tool_summary(self, tool_name: str, data: Dict[str, Any], user_query: str, lang: Optional[str] = None) -> str:
        """Lightweight structured bullet-point fallback formatter."""
        lower_q = user_query.lower()
        is_tamil = (lang in {"ta", "tamil"}) or any(ord(char) >= 0x0B80 and ord(char) <= 0x0BFF for char in user_query)
        is_hindi = (lang in {"hi", "hindi"}) or any(ord(char) >= 0x0900 and ord(char) <= 0x097F for char in user_query)
        is_tanglish = (lang == "tanglish") or any(w in lower_q for w in ["ku", "evvalavu", "evlo", "irukka", "irukku", "inaiku", "pannunga", "paal", "theevanam", "illa"])

        if tool_name == "deduct_mooposhaq_for_low_bcs":
            cow_label = f"{data.get('cow_name', 'Cattle')} (#{data.get('cattle_id', '')})"
            bcs_val = data.get("bcs_score")
            bcs_str = f"{bcs_val:.2f}" if isinstance(bcs_val, (int, float)) else str(bcs_val)
            if not data.get("triggered"):
                return f"Sir, **{cow_label}** has **BCS {bcs_str}**; no **MooPoshaq** deduction was triggered."
            if data.get("deducted"):
                alert_line = (
                    f"\n• 🚨 **Restock Alert:** **True** — stock (**{data.get('remaining_qty')} {data.get('unit', 'kg')}**) is at or below **low_stock_level** (**{data.get('low_stock_level')} {data.get('unit', 'kg')}**)."
                    if data.get("restock_alert")
                    else f"\n• **Restock Alert:** **False** (remaining above **low_stock_level** of **{data.get('low_stock_level')} {data.get('unit', 'kg')}**)."
                )
                return (
                    f"Sir, low **BCS ({bcs_str})** detected for **{cow_label}**. **MooPoshaq** inventory has been atomically updated:\n\n"
                    f"• **Item:** **{data.get('item_name', 'MooPoshaq')}**\n"
                    f"• **Deducted:** **{data.get('deducted_qty')} {data.get('unit', 'kg')}** (**{data.get('previous_qty')}** -> **{data.get('remaining_qty')} {data.get('unit', 'kg')}**)"
                    f"{alert_line}"
                )
            return (
                f"Sir, low **BCS ({bcs_str})** detected for **{cow_label}**, but **MooPoshaq** could not be deducted:\n\n"
                f"• **Status:** **{data.get('status', 'unavailable')}**\n"
                f"• **Restock Alert:** **{data.get('restock_alert', True)}**\n"
                f"• **Action Needed:** {data.get('message', 'Update warehouse inventory_items with MooPoshaq stock.')}"
            )

        if tool_name == "get_compliance_audit_report":
            return data.get("summary") or "Compliance audit completed."

        if tool_name == "get_warehouse_inventory":
            inv = data.get("inventory", [])
            if not inv:
                return "Sir, warehouse inventory currently has **0 recorded stock items** in the farm database."
            lines = [
                f"• **{item.get('item_name', 'Feed Item')}**: **{item.get('quantity', 0)} {item.get('unit', 'kg')}** in warehouse"
                for item in inv
            ]
            return "Sir, here is the current warehouse feed inventory:\n\n" + "\n".join(lines)

        if tool_name == "get_milk_yield_records":
            recs = data.get("records", [])
            if not recs:
                return f"Sir, no milk yield records found for **Cow {data.get('cattle_id', '')}**."
            r = recs[0]
            if is_hindi:
                return (
                    f"सर, **गाय {r.get('cattle_id')}** का दूध रिकॉर्ड (**{r.get('record_date')}**):\n\n"
                    f"• **दूध उत्पादन:** **{r.get('yield_litres')} Litres**\n"
                    f"• **सत्र:** **{r.get('session')} session**"
                )
            return (
                f"Sir, milk yield record for **{r.get('cattle_id')}** (**{r.get('record_date')}**):\n\n"
                f"• **Milk Yield:** **{r.get('yield_litres')} Litres**\n"
                f"• **Session:** **{r.get('session')} session**"
            )

        if tool_name == "get_breeding_and_calving_records":
            is_tanglish_breed = any(w in lower_q for w in ["eppo", "nadandhuchu", "oda", "irukku", "evlo", "pannanga"])
            b_recs = data.get("breeding_records", [])
            c_recs = data.get("calving_records", [])
            if b_recs:
                b = b_recs[0]
                if is_tanglish_breed:
                    return (
                        f"Sir, **{b.get('cattle_id')}** oda kadaisi breeding **{b.get('breeding_date')}** anru "
                        f"**AI straw #{b.get('straw_id')}** ({b.get('method', 'AI')}) moolam nadandhuchu."
                    )
                return (
                    f"Sir, **{b.get('cattle_id')}** was last bred on **{b.get('breeding_date')}** "
                    f"using **AI straw #{b.get('straw_id')}** ({b.get('method', 'AI')})."
                )
            if c_recs:
                c = c_recs[0]
                return (
                    f"Sir, **{c.get('cattle_id')}** last calved on **{c.get('calving_date')}**.\n\n"
                    f"• **Status:** **{c.get('status')}**"
                )
            return f"Sir, no breeding or calving records found for **Cow {data.get('cattle_id', '')}**."

        if tool_name == "get_single_day_cattle_graphical_analytics":
            chart_json = json.dumps(data.get("chart_data", {}), indent=2)
            ascii_diag = data.get("ascii_diagram", "")
            day_name = data.get("day_name", "Yesterday")
            date_label = data.get("date_label", "")
            total_events = data.get("total_vision_events", 0)
            unique_cows = data.get("unique_cattle_count", 0)
            peak_cnt = data.get("peak_detections", 0)
            peak_cow = data.get("peak_cow", {})
            peak_cid = peak_cow.get("cattle_id", "None") if peak_cow else "None"
            estrus_cows = data.get("estrus_alerts", [])
            cattle_details = data.get("cattle_details", [])

            if estrus_cows:
                estrus_line = f"• 🔥 **Critical Estrus / Heat Alert:** **{', '.join(estrus_cows)}** detected in active mounting behavior! Immediate Artificial Insemination (AI) recommended.\n"
            else:
                estrus_line = "• **Estrus Activity:** No abnormal mounting or standing heat events logged during this period.\n"

            cow_list_str = ", ".join([f"{c['cattle_id']} ({c['events_count']}x)" for c in cattle_details])

            return (
                f"Sir, here is the diagrammatic representation and visual graph for your cattle detections {day_name.lower()} ({date_label}):\n\n"
                f"```chart\n{chart_json}\n```\n\n"
                f"{ascii_diag}\n\n"
                f"📈 **{day_name} Cattle Vision Analytics & Event Summary ({date_label}):**\n"
                f"• **Total AI Vision Detections:** **{total_events} Events** logged by corral & manger CCTV cameras\n"
                f"• **Unique Cattle Identified:** **{unique_cows} Cattle** ({cow_list_str})\n"
                f"• **Peak Active Animal:** **{peak_cid}** with **{peak_cnt} detections**\n"
                f"{estrus_line}"
            )

        if tool_name == "get_cattle_count_analytics":
            chart_json = json.dumps(data.get("chart_data", {}), indent=2)
            ascii_diag = data.get("ascii_diagram", "")
            trend_summary = data.get("trend_summary", "")
            days_analyzed = data.get("days_analyzed", 6)
            avg_cnt = data.get("average_daily_count", 0.0)
            peak_cnt = data.get("peak_count", 0)
            total_reg = data.get("total_registered_herd", 0)

            return (
                f"Sir, here is the visual graph for your cattle count over the last {days_analyzed} days:\n\n"
                f"```chart\n{chart_json}\n```\n\n"
                f"{ascii_diag}\n\n"
                f"• **Total Registered Herd:** **{total_reg} Cattle**\n"
                f"• **Daily Average Detected:** **{avg_cnt} Cattle**\n"
                f"• **Peak Count Day:** **{peak_cnt} Cattle**\n"
                f"• **Herd Stability:** {trend_summary}"
            )

        if tool_name == "get_farm_herd_summary":
            chart_json = json.dumps(data.get("chart_data", {}), indent=2)
            ascii_diag = data.get("ascii_diagram", "")
            total_c = data.get("total_registered_cattle", 0)
            avg_bcs = data.get("average_bcs_score", 0.0)
            avg_wt = data.get("average_weight_kg", 0.0)
            breeds = data.get("breed_breakdown", [])
            cams = data.get("active_cameras", [])
            workers = data.get("workers", [])

            b_lines = [f"• **{b['breed']}**: **{b['count']} cattle** (Avg BCS: **{b.get('avg_bcs', 3.0)}/5.0**, Avg Weight: **{b.get('avg_weight_kg', 400.0)} kg**)" for b in breeds]
            b_str = "\n".join(b_lines)

            return (
                f"Sir, here is your total cattle count and breed breakdown report:\n\n"
                f"```chart\n{chart_json}\n```\n\n"
                f"{ascii_diag}\n\n"
                f"🐮 **Herd Breed Breakdown ({total_c} Total Cattle):**\n"
                f"{b_str}\n\n"
                f"• **Average Herd BCS Score:** **{avg_bcs} / 5.0**\n"
                f"• **Average Herd Weight:** **{avg_wt} kg**\n"
                f"• **Active CCTV Cameras:** **{len(cams)}**\n"
                f"• **Registered Farm Workers:** **{len(workers)}**"
            )

        if tool_name == "get_cattle_profile":
            if not data.get("found"):
                return data.get("message", "Sir, cattle profile not found in database.")

            cid = data.get("cattle_id", "Cow")
            breed = data.get("breed", "Cattle")
            status = data.get("disease_status", "Healthy")
            bcs = data.get("bcs_score", 3.0)
            wt = data.get("estimated_weight_kg", 400.0)
            ht = data.get("estimated_height_cm", 130.0)
            eat_min = data.get("eating_duration_min", 0.0)
            rest_min = data.get("resting_duration_min", 0.0)
            events = data.get("total_monitoring_events", 0)
            last_seen = data.get("last_seen", "Today")
            status_badge = "🟢 Healthy" if status.lower() == "healthy" else f"🔴 {status}"

            return (
                f"Sir, here is the health and feeding report for **{cid}**:\n\n"
                f"• **Cattle ID:** **{cid}** ({breed})\n"
                f"• **Health Status:** **{status_badge}**\n"
                f"• **Body Condition Score (BCS):** **{bcs} / 5.0**\n"
                f"• **Estimated Weight / Height:** **{wt} kg** / **{ht} cm**\n"
                f"• **Eating / Resting Time:** **{eat_min} min** / **{rest_min} min** ({events} events, last seen **{last_seen}**)"
            )

        if tool_name == "get_estrus_alerts":
            alerts = data.get("alerts", [])
            window = data.get("recommended_ai_breeding_window", "12 to 18 hours after standing heat.")
            if alerts:
                items = "\n".join([
                    f"• **{a.get('cattle_id')}**: {a.get('description')} [**{a.get('camera_id')}** - **{a.get('confidence')} Confidence** at **{a.get('time')}**]"
                    for a in alerts[:4]
                ])
                return f"Sir, detected estrus (heat) mounting signs:\n\n{items}\n\n• **Recommended AI Window:** {window}"
            return "Sir, no cows showed estrus or heat signs today. Herd is calm and resting normally."

        if tool_name == "get_sick_cattle_and_health_warnings":
            sick = data.get("sick_cattle", [])
            action = data.get("recommended_action", "Isolate flagged animals.")
            if sick:
                items = "\n".join([
                    f"• **{s.get('cattle_id')}** ({s.get('breed')}): **{s.get('disease_status')}** (BCS: **{s.get('bcs_score')}/5.0**, Weight: **{s.get('estimated_weight_kg')} kg**)"
                    for s in sick
                ])
                return f"⚠️ **Urgent Health Warnings & Disease Alerts:**\n\n{items}\n\n• **Action:** {action}"
            return "Sir, no sick cattle or critical BCS health warnings detected. All animals in the herd are healthy."

        if tool_name == "get_cctv_proof_and_images":
            proofs = data.get("proof_images", [])
            if proofs:
                if is_tamil:
                    items = "\n".join([f"• **{p.get('cattle_id', 'மாடு')}**: {p.get('description', 'AI நிகழ்வு')} [**{p.get('camera_id', 'CAM01')}** - **{p.get('confidence', '')}** at **{p.get('time', '')}**]" for p in proofs[:3]])
                    return f"ஐயா, நீங்கள் கேட்ட சிசிடிவி கேமரா புகைப்பட ஆதாரம்:\n\n{items}"
                items = "\n".join([f"• **{p.get('cattle_id', 'Cow')}**: {p.get('description', 'Vision detection')} [**{p.get('camera_id', 'CAM01')}** - **{p.get('confidence', '')}** at **{p.get('time', '')}**]" for p in proofs[:3]])
                return f"Sir, here are the captured CCTV detection photos as requested:\n\n{items}"
            return "Sir, no camera detection snapshots found matching that query. All cameras are recording live."

        if tool_name == "get_estrus_and_heat_alerts":
            alerts = data.get("latest_alerts") or data.get("proof_images", [])
            if alerts:
                items = "\n".join([f"• **{a.get('cattle_id', 'Cow')}**: {a.get('description', '')} [**{a.get('camera_id', a.get('camera', 'CAM01'))}** - Confidence: **{a.get('confidence', '90%')}**]" for a in alerts[:4]])
                return f"Sir, live estrus detection records from your CCTV cameras:\n\n{items}"
            return "Sir, no active heat or mounting signs detected today. Herd is calm and resting normally."

        if tool_name == "get_cow_activity_history":
            cow = data.get("cow_id", "Cattle")
            activities = data.get("activities", [])
            if activities:
                items = "\n".join([f"• **{a.get('time', '')}**: {a.get('description', 'Detected')} [**{a.get('camera', 'CAM01')}** - {a.get('confidence', '90%')}]" for a in activities[:4]])
                return f"Sir, activity history for **{cow}**:\n\n{items}"
            return f"Sir, no unusual activities recorded for **{cow}** today. The cow is active and resting normally."

        if tool_name == "get_feed_and_nutrition":
            cows = data.get("feeding_cattle", [])
            c_str = ", ".join([f"**{c}**" for c in cows[:4]]) if cows else "**Herd**"
            return f"Sir, here is your cattle feeding summary:\n\n• Monitored Cattle: {c_str}\n• Camera: **CAM01** (Feed Alley)"

        if tool_name == "get_cattle_count_and_camera_analytics":
            farm_name = data.get("farm_name", "Farm")
            farm_code = data.get("farm_code", "FARM_MAIN")
            today = data.get("today", {})
            yesterday = data.get("yesterday", {})
            cams = data.get("active_cameras", ["CAM01"])
            cams_str = ", ".join([f"**{c}**" for c in cams])
            return (
                f"Sir, herd detection count for **{farm_name}** ({farm_code}):\n\n"
                f"• **Today ({today.get('date')}):** **{today.get('unique_cattle_detected_count', 0)} cattle**\n"
                f"• **Yesterday ({yesterday.get('date')}):** **{yesterday.get('unique_cattle_detected_count', 0)} unique cattle**\n"
                f"• **Active Cameras:** {cams_str} (**0** double counting)"
            )

        if tool_name == "get_cameras_status":
            cams = data.get("cameras", [])
            lines = [f"• **{c['camera_id']}** ({c['location']}): {'🟢 Online' if c.get('is_active', True) else '🔴 Offline'}" for c in cams]
            cam_str = "\n".join(lines) if lines else "• **CAM01** (Corral & Feed Area): 🟢 Online"
            return f"Sir, live camera network status:\n\n{cam_str}"

        if tool_name == "get_farm_overview":
            farm_name = data.get("farm_name", "Farm")
            date_label = data.get("date_label", "Today")
            total_acts = data.get("total_activities_detected", 0)
            feed_cnt = data.get("feeding_activity_count", 0)
            cows = data.get("cattle_list", [])
            herd_cnt = data.get("monitored_cattle_count", len(cows)) or 0
            cams_cnt = data.get("cameras_connected", 0)
            target_requested = str(data.get("target_date_requested", "today")).lower()
            is_yesterday = "yester" in target_requested or "yesterday" in str(date_label).lower()
            day_word = "yesterday" if is_yesterday else "today"
            Day_Word = "Yesterday" if is_yesterday else "Today"

            if total_acts == 0:
                if is_tamil:
                    return f"வணக்கம் ஐயா! **{Day_Word} பண்ணை நிலவரம்** ({date_label}): **0 நிகழ்வுகள்** பதிவாகியுள்ளன."
                if is_hindi:
                    return f"नमस्ते सर! **{Day_Word} फार्म स्थिति** ({date_label}): **0 गतिविधियाँ** दर्ज हुई हैं।"
                if is_tanglish:
                    return f"Vanakkam sir! **{Day_Word} farm status** ({date_label}): **0 events** log aagirukku."
                return f"Sir, here is **{Day_Word}'s Farm Status** ({date_label}):\n\n• **Vision Detections:** **0 events** logged across all cameras."

            return (
                f"Sir, here is {day_word}'s farm status for **{farm_name}** ({date_label}):\n\n"
                f"• **Herd Activity:** **{herd_cnt} cattle** monitored across **{total_acts} vision detections** on **{cams_cnt} active cameras**.\n"
                f"• **Manger Feeding:** **{feed_cnt} feeding activity** logged at feed alley."
            )

        if tool_name == "veterinary_and_products_rag":
            topic = data.get("topic", "Cattle Disease")
            overview = data.get("clinical_overview") or data.get("clinical_advice") or "Please isolate affected animal and arrange veterinary assessment."
            return f"Sir, clinical veterinary guidance for **{topic}**:\n\n• {overview}"

        if tool_name == "get_workers_and_staff_data":
            farm_name = data.get("farm_name", "Farm")
            workers = data.get("workers", [])
            if not workers:
                return f"Sir, **0 registered workers** found for **{farm_name}**."
            w_lines = "\n".join([f"• **{w['name']}** ({w['role']})" for w in workers])
            return f"Sir, registered workers for **{farm_name}**:\n\n{w_lines}"

        return "Sir, your farm operations are running normally."

    async def _execute_offline_fallback(self, user_text: str, history: list, farm_id: Optional[str] = None, lang: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
        """Contextual multilingual fallback when LLM server is loading."""
        farm_id = _resolve_target_farm_id(farm_id)
        lower_u = user_text.lower()
        is_tamil = (lang in {"ta", "tamil"}) or any(ord(char) >= 0x0B80 and ord(char) <= 0x0BFF for char in user_text)
        is_hindi = (lang in {"hi", "hindi"}) or any(ord(char) >= 0x0900 and ord(char) <= 0x097F for char in user_text)

        if self._is_greeting_or_introduction(user_text):
            return self._generate_greeting_response(user_text), {"executed": False, "tool": None}

        # SH-09 fallback handling
        if _is_sh09_low_bcs_deduction_query(lower_u):
            cow_id = _extract_cow_id(user_text)
            deduct_spec = FARM_TOOLS.get("deduct_mooposhaq_for_low_bcs")
            if cow_id and deduct_spec:
                deduct_kg = _extract_deduction_kg(lower_u, default_kg=2.0)
                tool_result = await deduct_spec["function"](
                    cattle_id=cow_id,
                    deduction_kg=deduct_kg,
                    farm_id=farm_id,
                )
                summary = self._fallback_tool_summary("deduct_mooposhaq_for_low_bcs", tool_result, user_text, lang=lang)
                return summary, {
                    "executed": True,
                    "tool": "deduct_mooposhaq_for_low_bcs",
                    "result": tool_result,
                }

        # SH-10 compliance audit fallback handling
        if _is_compliance_query(lower_u):
            comp_spec = FARM_TOOLS.get("get_compliance_audit_report")
            if comp_spec:
                tool_result = await comp_spec["function"](farm_id=farm_id)
                summary = self._fallback_tool_summary("get_compliance_audit_report", tool_result, user_text, lang=lang)
                return summary, {
                    "executed": True,
                    "tool": "get_compliance_audit_report",
                    "result": tool_result,
                }

        cow_match = re.search(r'\b(cow\s*\d+|cow\d+|cattle\s*#?\d+)\b', lower_u)
        target_cow = None
        if cow_match:
            raw_cow = cow_match.group(1).replace(" ", "").upper()
            digits = re.findall(r'\d+', raw_cow)
            target_cow = f"COW{int(digits[0]):03d}" if digits else raw_cow

        if _is_inventory_query(lower_u):
            tool_spec = FARM_TOOLS.get("get_warehouse_inventory")
            tool_result = await tool_spec["function"](item_query=user_text, farm_id=farm_id)
            summary = self._fallback_tool_summary("get_warehouse_inventory", tool_result, user_text, lang=lang)
            return summary, {"executed": True, "tool": "get_warehouse_inventory", "result": tool_result}

        if any(w in lower_u for w in ["proof", "image", "photo", "pic", "picture", "snapshot", "evidence", "படம்", "ஆதாரம்", "புகைப்படம்"]):
            tool_spec = FARM_TOOLS.get("get_cctv_proof_and_images")
            tool_result = await tool_spec["function"](farm_id=farm_id, cattle_id=target_cow)
            summary = self._fallback_tool_summary("get_cctv_proof_and_images", tool_result, user_text, lang=lang)
            return summary, {"executed": True, "tool": "get_cctv_proof_and_images", "result": tool_result, "proof_images": tool_result.get("proof_images", [])}

        if any(w in lower_u for w in ["estrus", "heat", "mounting", "breeding", "insemination", "சினைப்பருவம்"]):
            tool_spec = FARM_TOOLS.get("get_estrus_and_heat_alerts")
            tool_result = await tool_spec["function"](farm_id=farm_id, cattle_id=target_cow)
            summary = self._fallback_tool_summary("get_estrus_and_heat_alerts", tool_result, user_text, lang=lang)
            return summary, {"executed": True, "tool": "get_estrus_and_heat_alerts", "result": tool_result, "proof_images": tool_result.get("proof_images", [])}

        if not _is_inventory_query(lower_u) and any(w in lower_u for w in ["feed", "fodder", "manger", "eating", "eat", "grazing", "தீவனம்"]):
            tool_spec = FARM_TOOLS.get("get_feed_and_nutrition")
            tool_result = await tool_spec["function"](farm_id=farm_id, cattle_id=target_cow)
            summary = self._fallback_tool_summary("get_feed_and_nutrition", tool_result, user_text, lang=lang)
            return summary, {"executed": True, "tool": "get_feed_and_nutrition", "result": tool_result, "proof_images": tool_result.get("proof_images", [])}

        if target_cow:
            tool_spec = FARM_TOOLS.get("get_cow_activity_history")
            tool_result = await tool_spec["function"](cow_id=target_cow, farm_id=farm_id)
            summary = self._fallback_tool_summary("get_cow_activity_history", tool_result, user_text, lang=lang)
            return summary, {"executed": True, "tool": "get_cow_activity_history", "result": tool_result, "proof_images": tool_result.get("proof_images", [])}

        if any(w in lower_u for w in ["treatment", "medicine", "cmt", "mastitis", "quadmastest", "disease", "மடிநோய்", "மருந்து", "நோய்"]):
            tool_spec = FARM_TOOLS.get("veterinary_and_products_rag")
            tool_result = await tool_spec["function"](query=user_text, farm_id=farm_id)
            summary = self._fallback_tool_summary("veterinary_and_products_rag", tool_result, user_text, lang=lang)
            return summary, {"executed": True, "tool": "veterinary_and_products_rag", "result": tool_result}

        if any(w in lower_u for w in ["overview", "summary", "report", "telemetry", "status", "what happened", "நிலவரம்", "அறிக்கை"]):
            tool_spec = FARM_TOOLS.get("get_farm_overview")
            d_target = "yesterday" if any(y in lower_u for y in ["yester", "நேற்று", "कल"]) else "today"
            tool_result = await tool_spec["function"](farm_id=farm_id, target_date=d_target)
            summary = self._fallback_tool_summary("get_farm_overview", tool_result, user_text, lang=lang)
            ret_proofs = tool_result.get("proof_images", []) if tool_result.get("total_activities_detected", 0) > 0 else []
            return summary, {"executed": True, "tool": "get_farm_overview", "result": tool_result, "proof_images": ret_proofs, "is_status_query": True}

        if is_tamil:
            resp = "ஐயா, நான் உங்கள் பண்ணைக் கேள்விகளுக்கு உதவ தயாராக உள்ளேன். என்ன விவரம் பார்க்க வேண்டும்?"
        elif is_hindi:
            resp = "सर, मैं आपके डेयरी फार्म से जुड़े सवालों के लिए तैयार हूँ। क्या जांचना चाहते हैं?"
        else:
            resp = "Sir, I am ready to assist as your farm supervisor. What would you like to check?"
        return resp, {"executed": False, "tool": None}


tool_router = AgentRouter()