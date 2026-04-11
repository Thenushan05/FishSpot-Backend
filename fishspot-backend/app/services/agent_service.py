"""Agent orchestration service for chatbot answers with marine-style guidance."""
from __future__ import annotations

import os
import re
from typing import Optional, Dict, Any

import requests

from app.schemas.agent import AgentResponse


def _load_backend_env() -> None:
    env_path = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as ef:
            for line in ef:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except Exception:
        pass


class AgentService:
    def __init__(self):
        _load_backend_env()
        self.model = os.getenv("OPENAI_SCHEDULER_MODEL", "gpt-4.1-nano")
        self.api_key = os.getenv("OPENAI_API_KEY", "").strip()
        self.ollama_model = os.getenv("OLLAMA_MODEL", "llama3:latest")
        self.ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
        self.use_ollama_fallback = os.getenv("USE_OLLAMA_FALLBACK", "true").strip().lower() in {
            "1", "true", "yes", "on"
        }
        self.last_llm_error: Optional[str] = None
        self.last_llm_provider: Optional[str] = None
        self._rag_corpus: Optional[list[Dict[str, str]]] = None

    def _nautical_opening(self, text: str, tone: str = "general") -> str:
        pools = {
            "general": [
                "Aye skipper,",
                "On your six, crew lead,",
                "Course report:",
                "Deck update:",
                "Sea brief:",
            ],
            "market": [
                "Market watch:",
                "Landing-board update:",
                "Trade tide report:",
                "Harbor market brief:",
            ],
            "hotspot": [
                "Grounds report:",
                "Fishing lane brief:",
                "Target-water update:",
                "Scan summary:",
            ],
        }
        items = pools.get(tone, pools["general"])
        idx = sum(ord(c) for c in (text or "")) % len(items)
        return items[idx]

    def _tokenize(self, text: str) -> set[str]:
        words = re.findall(r"[a-zA-Z0-9]+", (text or "").lower())
        return {w for w in words if len(w) > 2}

    def _is_marine_weather_query(self, text: str) -> bool:
        q = (text or "").lower()
        marine_weather_terms = (
            "marine", "ocean", "sea", "weather", "wind", "wave", "swell", "current",
            "tide", "storm", "rain", "forecast", "hotspot", "fish", "fishing", "catch",
            "species", "route", "trip", "vessel", "boat", "ship", "harbor", "port",
            "market", "spawn", "sst", "ssh", "chlorophyll", "salinity", "depth",
            "eat", "tasty", "delicious", "engine", "rpm", "speed", "knot", "knots",
            "fuel", "range", "navigation", "course", "sonar", "current",
        )
        if any(t in q for t in marine_weather_terms):
            return True

        # Handle common phrasing/typos like "bots run fast" meaning boat speed/range.
        has_speed_intent = any(k in q for k in ("run fast", "fast", "speed", "quick"))
        has_boat_like_subject = any(k in q for k in ("boat", "boats", "bot", "bots", "vessel", "ship"))
        has_duration_intent = any(k in q for k in ("how long", "long", "duration", "hours", "range"))
        if has_boat_like_subject and (has_speed_intent or has_duration_intent):
            return True

        return False

    def _build_rag_corpus(self) -> list[Dict[str, str]]:
        if self._rag_corpus is not None:
            return self._rag_corpus

        service_dir = os.path.dirname(__file__)
        backend_repo_root = os.path.normpath(os.path.join(service_dir, "..", ".."))
        workspace_root = os.path.normpath(os.path.join(backend_repo_root, "..", ".."))

        scan_roots = [backend_repo_root, workspace_root]
        allowed_suffixes = (".md", ".txt")
        skip_dirs = {
            ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build",
            ".next", ".mypy_cache", ".pytest_cache",
        }

        discovered: list[str] = []
        seen: set[str] = set()
        for root in scan_roots:
            if not os.path.isdir(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in skip_dirs]
                for name in filenames:
                    low = name.lower()
                    if not low.endswith(allowed_suffixes):
                        continue
                    full = os.path.normpath(os.path.join(dirpath, name))
                    if full in seen:
                        continue
                    seen.add(full)
                    discovered.append(full)

        # Prefer integration/reference docs by sorting likely-relevant names first.
        def _priority(path: str) -> tuple[int, str]:
            base = os.path.basename(path).lower()
            score = 0
            for token in ("readme", "weather", "marine", "trip", "route", "hotspot", "market", "api"):
                if token in base:
                    score -= 1
            return (score, base)

        discovered.sort(key=_priority)
        candidates = discovered[:120]

        docs: list[Dict[str, str]] = []
        for path in candidates:
            if not os.path.exists(path):
                continue
            try:
                if os.path.getsize(path) > 2_000_000:
                    continue
                with open(path, "r", encoding="utf-8") as f:
                    txt = f.read()
                for chunk in re.split(r"\n\s*\n+", txt):
                    chunk = chunk.strip()
                    if len(chunk) < 40:
                        continue
                    docs.append({"source": os.path.basename(path), "text": chunk[:1000]})
            except Exception:
                continue

        self._rag_corpus = docs
        return docs

    def _retrieve_rag(self, query: str, context_block: str, top_k: int = 5) -> str:
        corpus = self._build_rag_corpus()
        q_tokens = self._tokenize(query)

        scored: list[tuple[int, Dict[str, str]]] = []
        for doc in corpus:
            d_tokens = self._tokenize(doc.get("text", ""))
            score = len(q_tokens.intersection(d_tokens))
            if score > 0:
                scored.append((score, doc))

        scored.sort(key=lambda x: x[0], reverse=True)
        picked = scored[:top_k]

        lines = ["RAG_CONTEXT (marine/weather knowledge):"]
        if context_block and context_block != "No structured system context provided.":
            lines.append("- Source: live_system_context")
            lines.append(context_block)
        for _, doc in picked:
            lines.append(f"- Source: {doc.get('source', 'unknown')}")
            lines.append(doc.get("text", ""))

        if len(lines) == 1:
            lines.append("- No matching knowledge snippets found.")
        return "\n".join(lines)

    def _extract_response_text(self, data: Any) -> str:
        # Handles SDK objects and raw HTTP dict payloads from /v1/responses.
        try:
            if hasattr(data, "output_text"):
                out = (getattr(data, "output_text", "") or "").strip()
                if out:
                    return out
            if hasattr(data, "model_dump"):
                data = data.model_dump()
        except Exception:
            pass

        if isinstance(data, dict):
            out = (data.get("output_text") or "").strip()
            if out:
                return out

            chunks = []
            for item in data.get("output") or []:
                if not isinstance(item, dict):
                    continue
                for c in item.get("content") or []:
                    if not isinstance(c, dict):
                        continue
                    txt = c.get("text")
                    if isinstance(txt, str) and txt.strip():
                        chunks.append(txt.strip())
            if chunks:
                return "\n".join(chunks).strip()

        return ""

    def _build_context_block(self, context: Optional[Dict[str, Any]]) -> str:
        if not context:
            return "No structured system context provided."

        hotspot = context.get("hotspot_scan") or {}
        market = context.get("market_summary") or {}

        lines = []
        if hotspot:
            species = hotspot.get("species")
            top = hotspot.get("top_predictions") or []
            lines.append(f"Hotspot species: {species}")
            lines.append(f"Hotspot top count: {len(top)}")
            if top:
                first = top[0]
                lines.append(
                    "Top hotspot: "
                    f"lat={first.get('lat')}, lon={first.get('lon')}, "
                    f"score={first.get('score')}, level={first.get('hotspot_level')}, "
                    f"spawn_probability={first.get('spawn_probability')}"
                )

        if market:
            lines.append(f"Market date: {market.get('date')}")
            lines.append(f"Market trend: {market.get('trend')}")
            top_market = market.get("top_species") or []
            lines.append(f"Top market species count: {len(top_market)}")
            if top_market:
                top0 = top_market[0]
                lines.append(
                    "Top market species: "
                    f"code={top0.get('code')}, name={top0.get('name')}, "
                    f"wow_pct={top0.get('wow_pct')}, trend={top0.get('trend')}"
                )

        return "\n".join(lines) if lines else "System context provided but empty."

    def _fallback_reply(self, text: str, context: Optional[Dict[str, Any]]) -> str:
        text_l = text.lower()
        hotspot = (context or {}).get("hotspot_scan") or {}
        market = (context or {}).get("market_summary") or {}

        if not self._is_marine_weather_query(text):
            return (
                f"{self._nautical_opening(text)} I only answer marine and weather questions: "
                "hotspots, sea conditions, routes, species, market trend signals, and catch planning."
            )

        if "ship" in text_l and any(k in text_l for k in ("biggest", "largest", "world", "ever")):
            return (
                f"{self._nautical_opening(text)} This is a maritime question. "
                "By gross tonnage among active ships, the largest is Icon of the Seas. "
                "By length and deadweight among ships ever built, Seawise Giant (Knock Nevis) is the historic giant. "
                "If you want, I can compare by type: cruise, tanker, container, or naval."
            )

        if any(
            k in text_l
            for k in (
                "tasty", "taste", "delicious", "best fish to eat", "which fish is good",
                "what i eat", "what should i eat", "recommend fish", "fish to eat",
            )
        ):
            top_market = market.get("top_species") or []
            hs_species = hotspot.get("species")
            if top_market:
                topm = top_market[0]
                trend = topm.get("trend") or market.get("trend") or "Stable"
                wow = topm.get("wow_pct")
                wow_text = f"{float(wow):+.2f}%" if isinstance(wow, (int, float)) else "trend shift unavailable"
                return (
                    f"{self._nautical_opening(text)} For table quality, Yellowfin and Mahi are usually top picks, "
                    "while Seer is excellent for local curry cuts. "
                    f"From your market system, {topm.get('name', topm.get('code', 'the leading species'))} "
                    f"is leading with trend {trend} and week-over-week {wow_text}."
                )
            if hs_species:
                return (
                    f"{self._nautical_opening(text)} For flavor and crew preference, Yellowfin, Seer, and Mahi are common favorites. "
                    f"Your current scan is focused on {hs_species}; if quality handling is good on deck, "
                    "that catch can command strong demand."
                )
            return (
                f"{self._nautical_opening(text)} Popular tasty picks are Yellowfin Tuna, Seer Fish, and Mahi Mahi. "
                "If you share your latest hotspot or market output, I can rank the best option for today."
            )

        if (
            "fish" in text_l
            and any(k in text_l for k in ("good", "bad", "recommend", "common"))
        ):
            top_market = market.get("top_species") or []
            if top_market:
                lead = top_market[0]
                trend = lead.get("trend") or market.get("trend") or "Stable"
                wow = lead.get("wow_pct")
                wow_text = f"{float(wow):+.2f}%" if isinstance(wow, (int, float)) else "trend shift unavailable"
                return (
                    f"{self._nautical_opening(text, 'market')} Common good table picks are Yellowfin, Mahi, and Seer when the catch is fresh and handled cold. "
                    "Lower-choice fish are those with poor freshness signs: dull eyes, soft flesh, strong ammonia smell, or broken cold chain. "
                    f"From your market board, {lead.get('name', lead.get('code', 'the lead species'))} is strongest now with trend {trend} and week-over-week {wow_text}."
                )
            return (
                f"{self._nautical_opening(text)} Common good fish picks are Yellowfin, Mahi, and Seer when freshness is high. "
                "Avoid fish with off smell, dull/sunken eyes, soft texture, or warm-chain handling. "
                "Share your market trend context and I will rank today's best and weak picks for your port."
            )

        if "hotspot" in text_l and (hotspot.get("top_predictions") or []):
            wants_lowest = any(
                k in text_l
                for k in ("lowest hotspot", "lowest", "weakest", "worst hotspot", "owest hotspot", "owest")
            )

            if wants_lowest:
                low = hotspot.get("lowest_prediction")
                if isinstance(low, dict) and low:
                    score = low.get("score")
                    pct = f"{float(score) * 100:.1f}%" if isinstance(score, (int, float)) else "N/A"
                    return (
                        f"{self._nautical_opening(text, 'hotspot')} From your latest system scan, the weakest hotspot is near "
                        f"{low.get('lat')}, {low.get('lon')} with confidence {pct}. "
                        "Sea state and route safety should still be checked before departure."
                    )
                return (
                    f"{self._nautical_opening(text, 'hotspot')} I can report the weakest hotspot, but your current context only includes top picks. "
                    "Provide lowest_prediction (or full prediction set) and I will give exact weak coordinates."
                )

            top = hotspot["top_predictions"][0]
            score = top.get("score")
            pct = f"{float(score) * 100:.1f}%" if isinstance(score, (int, float)) else "N/A"
            return (
                f"{self._nautical_opening(text, 'hotspot')} From your latest system scan, the strongest hotspot is near "
                f"{top.get('lat')}, {top.get('lon')} with confidence {pct}. "
                "Sea state and route safety should still be checked before departure."
            )

        if "market" in text_l and (market.get("top_species") or []):
            topm = market["top_species"][0]
            wow = topm.get("wow_pct")
            trend = topm.get("trend") or market.get("trend") or "Stable"
            if isinstance(wow, (int, float)):
                wow_text = f"{float(wow):+.2f}%"
            else:
                wow_text = "change unavailable"
            return (
                f"{self._nautical_opening(text, 'market')} Current market output shows strongest momentum for "
                f"{topm.get('name', topm.get('code', 'species'))} with trend {trend} "
                f"and week-over-week shift {wow_text}. "
                "Use this trend signal with catch quality and landing time for better margins."
            )

        return (
            f"{self._nautical_opening(text)} I can brief you using your live hotspot and market system outputs. "
            "Ask me things like: 'highest hotspot now', 'best market species today', or 'which fish is tasty'."
        )

    def _llm_reply(self, text: str, context: Optional[Dict[str, Any]], rag_block: str) -> Optional[str]:
        self.last_llm_error = None
        self.last_llm_provider = None

        system_prompt = (
            "You are Fin, a marine operations assistant for fishers. "
            "Style: concise, practical, nautical language (Captain, course, grounds, haul). "
            "Answer marine and weather domain queries, including general maritime facts (ships, ports, sea routes, vessel classes). "
            "If user asks outside marine/weather, refuse briefly and redirect to marine/weather help. "
            "Always prioritize safety and data transparency. "
            "When user asks hotspot/market/weather questions, answer using RAG_CONTEXT and SYSTEM_CONTEXT first. "
            "If context is missing, clearly say what is missing. "
            "Do not invent coordinates. For market answers, use trends/percentages only, not absolute prices."
        )
        context_block = self._build_context_block(context)

        # If OpenAI key is available, try OpenAI first.
        if self.api_key:
            payload = {
                "model": self.model,
                "input": [
                    {"role": "system", "content": system_prompt},
                    {"role": "system", "content": f"SYSTEM_CONTEXT:\n{context_block}"},
                    {"role": "system", "content": rag_block},
                    {"role": "user", "content": text},
                ],
            }

            # Try official SDK first for better compatibility.
            try:
                from openai import OpenAI  # type: ignore

                client = OpenAI(api_key=self.api_key)
                r = client.responses.create(**payload)
                out = self._extract_response_text(r)
                if out:
                    self.last_llm_provider = "openai"
                    return out
                self.last_llm_error = "OpenAI SDK returned empty output_text"
            except Exception as e:
                self.last_llm_error = f"OpenAI SDK error: {str(e)[:160]}"

            # Fallback to plain HTTP call.
            try:
                resp = requests.post(
                    "https://api.openai.com/v1/responses",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=25,
                )
                if resp.status_code >= 300:
                    self.last_llm_error = f"HTTP {resp.status_code}: {resp.text[:160]}"
                else:
                    data = resp.json()
                    out = self._extract_response_text(data)
                    if out:
                        self.last_llm_provider = "openai"
                        return out
                    self.last_llm_error = "HTTP responses API returned empty output_text"
            except Exception as e:
                self.last_llm_error = f"HTTP call error: {str(e)[:160]}"
        else:
            self.last_llm_error = "OPENAI_API_KEY missing"

        if not self.use_ollama_fallback:
            self.last_llm_error = (
                (self.last_llm_error + " | ") if self.last_llm_error else ""
            ) + "Ollama fallback disabled"
            return None

        # Free/local fallback via Ollama.
        try:
            ollama_prompt = (
                f"{system_prompt}\n\n"
                f"SYSTEM_CONTEXT:\n{context_block}\n\n"
                f"{rag_block}\n\n"
                f"USER_QUERY:\n{text}\n"
            )
            resp = requests.post(
                f"{self.ollama_base_url}/api/chat",
                json={
                    "model": self.ollama_model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": ollama_prompt},
                    ],
                    "options": {
                        "num_gpu": 0,
                    },
                    "keep_alive": "10m",
                    "stream": False,
                },
                timeout=180,
            )
            if resp.status_code >= 300:
                self.last_llm_error = (
                    (self.last_llm_error + " | ") if self.last_llm_error else ""
                ) + f"Ollama HTTP {resp.status_code}: {resp.text[:120]}"
                return None
            data = resp.json()
            out = ((data.get("message") or {}).get("content") or "").strip()
            if out:
                self.last_llm_provider = "ollama"
                return out
            self.last_llm_error = (
                (self.last_llm_error + " | ") if self.last_llm_error else ""
            ) + "Ollama returned empty message content"
        except Exception as e:
            self.last_llm_error = (
                (self.last_llm_error + " | ") if self.last_llm_error else ""
            ) + f"Ollama error: {str(e)[:160]}"
            return None

    def handle_query(
        self,
        text: str,
        user_id: Optional[int] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> AgentResponse:
        text_l = (text or "").lower()
        if not self._is_marine_weather_query(text):
            reply = (
                f"{self._nautical_opening(text)} I only handle marine and weather matters. "
                "Ask me about hotspots, sea/weather conditions, routes, species, or market trend percentages."
            )
            return AgentResponse(
                text=reply,
                suggested_trip_id=None,
                metadata={
                    "model": self.model,
                    "used_llm": False,
                    "llm_error": None,
                    "domain_filtered": True,
                    "has_hotspot_context": bool((context or {}).get("hotspot_scan")),
                    "has_market_context": bool((context or {}).get("market_summary")),
                },
            )

        # Deterministic hotspot answers to avoid model drift on exact coordinates/confidence.
        if "hotspot" in text_l and any(
            k in text_l for k in ("highest", "strongest", "best", "lowest", "weakest", "worst", "owest")
        ):
            reply = self._fallback_reply(text, context)
            return AgentResponse(
                text=reply,
                suggested_trip_id=None,
                metadata={
                    "model": self.model,
                    "ollama_model": self.ollama_model,
                    "used_llm": False,
                    "llm_provider": None,
                    "llm_error": None,
                    "domain_filtered": False,
                    "deterministic_hotspot": True,
                    "has_hotspot_context": bool((context or {}).get("hotspot_scan")),
                    "has_market_context": bool((context or {}).get("market_summary")),
                },
            )

        # Deterministic fish recommendation answers to avoid vague/generic LLM responses.
        if (
            "fish" in text_l
            and any(k in text_l for k in ("good", "bad", "recommend", "common", "tasty", "eat"))
        ):
            reply = self._fallback_reply(text, context)
            return AgentResponse(
                text=reply,
                suggested_trip_id=None,
                metadata={
                    "model": self.model,
                    "ollama_model": self.ollama_model,
                    "used_llm": False,
                    "llm_provider": None,
                    "llm_error": None,
                    "domain_filtered": False,
                    "deterministic_recommendation": True,
                    "has_hotspot_context": bool((context or {}).get("hotspot_scan")),
                    "has_market_context": bool((context or {}).get("market_summary")),
                },
            )

        # Deterministic maritime facts to avoid false out-of-scope responses.
        if "ship" in text_l and any(k in text_l for k in ("biggest", "largest", "world", "ever")):
            reply = self._fallback_reply(text, context)
            return AgentResponse(
                text=reply,
                suggested_trip_id=None,
                metadata={
                    "model": self.model,
                    "ollama_model": self.ollama_model,
                    "used_llm": False,
                    "llm_provider": None,
                    "llm_error": None,
                    "domain_filtered": False,
                    "deterministic_maritime_fact": True,
                    "has_hotspot_context": bool((context or {}).get("hotspot_scan")),
                    "has_market_context": bool((context or {}).get("market_summary")),
                },
            )

        context_block = self._build_context_block(context)
        rag_block = self._retrieve_rag(text, context_block)

        llm_text = self._llm_reply(text, context, rag_block)
        reply = llm_text or self._fallback_reply(text, context)
        return AgentResponse(
            text=reply,
            suggested_trip_id=None,
            metadata={
                "model": self.model,
                "ollama_model": self.ollama_model,
                "used_llm": bool(llm_text),
                "llm_provider": self.last_llm_provider if llm_text else None,
                "llm_error": self.last_llm_error if not llm_text else None,
                "domain_filtered": False,
                "has_hotspot_context": bool((context or {}).get("hotspot_scan")),
                "has_market_context": bool((context or {}).get("market_summary")),
            },
        )
