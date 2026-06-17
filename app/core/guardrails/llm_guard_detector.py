from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import structlog

from app.core.config import settings

logger = structlog.get_logger()


@dataclass
class LLMGuardDetectionResult:
    enabled: bool
    available: bool
    action: str  # allow | reject | error | skipped
    is_injection: bool = False
    confidence: Optional[float] = None
    reason: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


class LLMGuardDetector:
    """Local semantic prompt-injection detector using llm-guard.

    Design:
    - Runs only on user prompts
    - Comes after local regex/heuristic sanitizer
    - Fails open (allow) if disabled or unavailable, but logs the error
    - Uses local Hugging Face model through llm-guard
    """

    def __init__(self) -> None:
        self.enabled = settings.ai.enable_llm_guard
        self.threshold = settings.ai.llm_guard_threshold
        self.model_name = settings.ai.llm_guard_model
        self.match_type = settings.ai.llm_guard_match_type

        self._scanner = None
        self._available = False

    def _initialize(self) -> None:
        if not self.enabled:
            return

        if self._scanner is not None:
            return

        try:
            from llm_guard.input_scanners import PromptInjection
            from llm_guard.input_scanners.prompt_injection import MatchType

            match_type_enum = getattr(MatchType, self.match_type.upper(), MatchType.FULL)

            self._scanner = PromptInjection(
                threshold=self.threshold,
                match_type=match_type_enum,
            )

            self._available = True
            logger.info(
                "llm_guard_initialized",
                model=self.model_name,
                threshold=self.threshold,
                match_type=self.match_type,
            )
        except Exception as e:
            self._scanner = None
            self._available = False
            logger.warning("llm_guard_init_failed", error=str(e))

    def detect(self, prompt: str) -> LLMGuardDetectionResult:
        if not self.enabled:
            return LLMGuardDetectionResult(
                enabled=False,
                available=False,
                action="skipped",
                reason="llm-guard disabled",
            )

        self._initialize()

        if not self._available or self._scanner is None:
            return LLMGuardDetectionResult(
                enabled=True,
                available=False,
                action="skipped",
                reason="llm-guard unavailable",
            )

        try:
            sanitized_prompt, is_valid, risk_score = self._scanner.scan(prompt)

            is_injection = not bool(is_valid)

            return LLMGuardDetectionResult(
                enabled=True,
                available=True,
                action="reject" if is_injection else "allow",
                is_injection=is_injection,
                confidence=float(risk_score) if risk_score is not None else None,
                reason="llm-guard detected prompt injection" if is_injection else "llm-guard passed prompt",
                raw={
                    "risk_score": risk_score,
                    "sanitized_prompt_changed": sanitized_prompt != prompt,
                },
            )
        except Exception as e:
            logger.warning("llm_guard_detection_failed", error=str(e))
            return LLMGuardDetectionResult(
                enabled=True,
                available=self._available,
                action="error",
                reason=f"llm-guard detection failed: {str(e)}",
            )


_llm_guard_detector = LLMGuardDetector()


def detect_with_llm_guard(prompt: str) -> LLMGuardDetectionResult:
    return _llm_guard_detector.detect(prompt)