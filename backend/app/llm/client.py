import os
import logging
import json
import re
import httpx
from typing import List, Dict, Any, Optional, Tuple
from openai import AsyncOpenAI
from ..config import settings

logger = logging.getLogger("ragul_llm_client")


class LLMClient:
    def __init__(self):
        self._async_openai_client: Optional[AsyncOpenAI] = None

    def _get_openai_client(self) -> AsyncOpenAI:
        if self._async_openai_client is None:
            api_key = (settings.JARVISLABS_API_KEY or settings.OPENAI_API_KEY or "").strip()
            if not api_key:
                raise RuntimeError("Missing JARVISLABS_API_KEY or OPENAI_API_KEY in settings")
            base_url = settings.LLM_API_BASE.rstrip("/")
            # Fail fast at 20s with max_retries=0 so two-pass calls never stall past HTTP client timeouts
            self._async_openai_client = AsyncOpenAI(
                base_url=base_url,
                api_key=api_key,
                timeout=httpx.Timeout(20.0, connect=8.0),
                max_retries=0,
            )
        return self._async_openai_client

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        max_tokens: int = 1200,
        temperature: float = 0.2,
    ) -> Tuple[Dict[str, Any], Optional[List[Dict[str, Any]]]]:
        """
        Executes JarvisLabs.ai, OpenAI-compatible, or Ollama chat completions with native tool-calling.
        Returns: (assistant_message_dict, tool_calls_list_or_None)
        """
        provider = settings.LLM_PROVIDER.lower()
        model_name = settings.LLM_MODEL_NAME
        api_base = settings.LLM_API_BASE

        # Mode A: JarvisLabs / OpenAI / Groq / vLLM (AsyncOpenAI SDK)
        if (
            provider in ["jarvislabs", "openai", "groq", "vllm"]
            or "jarvislabs" in api_base
            or "openai" in api_base
            or "groq" in api_base
        ):
            try:
                client = self._get_openai_client()
                logger.info(
                    f"[LLMClient] Calling JarvisLabs/OpenAI endpoint ({model_name}) at {api_base} (Tools: {bool(tools)})"
                )

                kwargs: Dict[str, Any] = {
                    "model": model_name,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
                if tools:
                    kwargs["tools"] = tools
                    kwargs["tool_choice"] = "auto"

                response = await client.chat.completions.create(**kwargs)
                choice = response.choices[0]
                message = choice.message

                content = message.content or ""
                clean_content = re.sub(r"<think>[\s\S]*?</think>", "", content).strip()

                tool_calls = None
                if message.tool_calls:
                    tool_calls = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in message.tool_calls
                    ]

                # Secondary parser: extract tool names dynamically from the provided tools schema
                if tools and not tool_calls and clean_content:
                    known_tools = [
                        t.get("function", {}).get("name")
                        for t in tools
                        if isinstance(t, dict) and t.get("function", {}).get("name")
                    ]

                    found_tool = None
                    for t in known_tools:
                        if (
                            f"functions.{t}" in clean_content
                            or f'"{t}"' in clean_content
                            or f"'{t}'" in clean_content
                            or f"to=functions.{t[:15]}" in clean_content
                        ):
                            found_tool = t
                            break

                    if not found_tool:
                        match_fn = re.search(r"functions\.([a-zA-Z0-9_]+)", clean_content)
                        if match_fn:
                            extracted = match_fn.group(1)
                            for t in known_tools:
                                if t.startswith(extracted) or extracted.startswith(t[:10]):
                                    found_tool = t
                                    break
                            if not found_tool:
                                found_tool = extracted

                    if found_tool:
                        tool_calls = [{"function": {"name": found_tool, "arguments": {}}}]
                        clean_content = ""

                    elif "{" in clean_content and "}" in clean_content:
                        match = re.search(
                            r'\{[\s\r\n]*"(?:name|tool)"\s*:\s*"(\w+)"[\s\S]*?\}',
                            clean_content,
                        )
                        if match:
                            try:
                                parsed = json.loads(match.group(0))
                                t_name = parsed.get("name") or parsed.get("tool")
                                t_args = parsed.get("arguments") or parsed.get("parameters", {})
                                if t_name:
                                    tool_calls = [{"function": {"name": t_name, "arguments": t_args}}]
                                    clean_content = ""
                            except Exception:
                                pass

                clean_content = re.sub(r"<\|[\s\S]*?\|>", "", clean_content)
                clean_content = re.sub(r"assistant\s*commentary[\s\S]*", "", clean_content, flags=re.IGNORECASE)
                clean_content = re.sub(r"to=functions\.[\w_]+", "", clean_content)
                clean_content = clean_content.strip()
                logger.info(
                    f"[LLMClient] JarvisLabs response received: {len(clean_content)} chars, Tool Calls: {bool(tool_calls)}"
                )
                return {"role": "assistant", "content": clean_content}, tool_calls

            except RuntimeError as e:
                logger.error(
                    f"[LLMClient] LLM client configuration error (missing API key): {e}. Falling back to direct HTTP or local fallback..."
                )
            except Exception as e:
                logger.warning(
                    f"[LLMClient] JarvisLabs API call failed: {e}. Falling back to direct HTTP or local fallback..."
                )

        # Mode B: Direct HTTP Fallback ONLY for Local Ollama / localhost
        is_ollama = (
            "11434" in api_base
            or provider == "ollama"
            or "localhost" in api_base
            or "127.0.0.1" in api_base
        )
        if is_ollama:
            try:
                base_clean = api_base.replace("/v1", "").rstrip("/")
                target_url = f"{base_clean}/api/chat" if "11434" in api_base else f"{api_base}/chat/completions"

                payload: Dict[str, Any] = {
                    "model": model_name,
                    "messages": messages,
                    "stream": False,
                    "options": {
                        "num_ctx": 4096,
                        "num_predict": max_tokens,
                        "temperature": temperature,
                    },
                }
                if tools:
                    payload["tools"] = tools

                async with httpx.AsyncClient(timeout=15.0) as http_client:
                    response = await http_client.post(target_url, json=payload)
                    if response.status_code == 200:
                        data = response.json()
                        msg = data.get("message") or (data.get("choices", [{}])[0].get("message", {}))
                        raw_content = msg.get("content") or ""
                        clean_content = re.sub(r"<think>[\s\S]*?</think>", "", raw_content).strip()
                        msg["content"] = clean_content
                        return msg, msg.get("tool_calls")

            except Exception as e2:
                logger.error(f"[LLMClient] Local Ollama fallback HTTP call failed: {e2}")

        err_msg = "LLM service temporarily offline. Using direct database telemetry."
        return {"role": "assistant", "content": err_msg}, None


llm_client = LLMClient()