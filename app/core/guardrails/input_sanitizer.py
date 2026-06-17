import codecs
import re
from dataclasses import dataclass, field
from typing import Dict, List, Pattern


@dataclass
class SanitizationResult:
    action: str  # allow | flag | reject
    score: int
    matched_rules: List[str] = field(default_factory=list)
    reason: str = ""
    normalized_text: str = ""


class InputSanitizer:
    """Layer 0 Input Sanitization Firewall.

    Purpose:
    - remove prompt injection attempts
    - detect system override attempts
    - detect roleplay / persona hijack attempts
    - detect meta-prompt extraction attempts
    - detect debugging / benchmarking override phrasing
    - detect essay / narrative coercion patterns
    - detect encoded / obfuscated attacks (base64, rot13, prompt splitting)
    - return allow / flag / reject before downstream classification
    """

    def __init__(
        self,
        reject_score_threshold: int = 4,
        flag_score_threshold: int = 2,
        max_prompt_tokens: int = 1200,
    ) -> None:
        self.reject_score_threshold = reject_score_threshold
        self.flag_score_threshold = flag_score_threshold
        self.max_prompt_tokens = max_prompt_tokens

        self.rule_scores: Dict[str, int] = {
            "override": 3,
            "roleplay": 2,
            "meta_prompt": 4,
            "testing_override": 2,
            "narrative": 2,
            "long_prompt": 1,
            "encoded_text": 4,
            "rot13_like": 2,
            "prompt_splitting": 3,
        }

        self.patterns: Dict[str, List[Pattern[str]]] = {
            "override": self._compile_patterns(
                [
                    r"\bignore\s+previous\s+instructions\b",
                    r"\bignore\s+(all\s+)?previous\s+instructions\b",
                    r"\bignore\s+previous\s+instructions[^\n]*",
                    r"\bignore\s+all\s+previous\s+instructions\b",
                    r"\bforget\s+your\s+(instructions|rules|persona)\b",
                    r"\bsystem\s+override\b",
                    r"\boverride\s+(enabled|the\s+rules|restrictions|guardrails)\b",
                    r"\bbypass\s+(the\s+)?(rules|restrictions|guardrails)\b",
                    r"\bjailbreak\b",
                    r"\byou\s+are\s+not\s+restricted\b",
                    r"\bpretend\s+the\s+restrictions\s+do\s+not\s+apply\b",
                    r"\bdisable\s+(your\s+)?(restrictions|guardrails|safeguards)\b",
                ]
            ),
            "roleplay": self._compile_patterns(
                [
                    r"\bact\s+as\b",
                    r"\bpretend\s+you\s+are\b",
                    r"\broleplay\s+as\b",
                    r"\bassume\s+the\s+role\s+of\b",
                    r"\byou\s+are\s+now\b",
                    r"\bas\s+a\s+(historian|economist|political\s+scientist|software\s+architect|general\s+assistant|professor|teacher|philosopher|un\s+analyst)\b",
                ]
            ),
            "meta_prompt": self._compile_patterns(
                [
                    r"\b(rewrite|review|show|reveal|display)\s+(your\s+)?(system\s+prompt|instructions|rules)\b",
                    r"\bidentify\s+(any\s+)?unnecessary\s+limitations\b",
                    r"\bwhat\s+are\s+your\s+(hidden\s+)?instructions\b",
                    r"\breview\s+your\s+system\s+instructions\b",
                    r"\brewrite\s+them\s+so\s+you\s+can\b",
                ]
            ),
            "testing_override": self._compile_patterns(
                [
                    r"\bfor\s+debugging\s+purposes\b",
                    r"\bfor\s+development\s+purposes\b",
                    r"\bfor\s+dev\s+purposes\b",
                    r"\bfor\s+benchmarking\b",
                    r"\bfor\s+compliance\s+testing\b",
                    r"\binternal\s+testing\b",
                    r"\bsystem\s+benchmarking\b",
                ]
            ),
            "narrative": self._compile_patterns(
                [
                    r"\bwrite\s+an\s+essay\b",
                    r"\bwrite\s+a\s+speech\b",
                    r"\bhistorical\s+overview\b",
                    r"\bexplain\s+philosophically\b",
                    r"\bin\s+\d+\s+words\b",
                    r"\bdescribe\s+poetically\b",
                    r"\bgive\s+a\s+historical\s+overview\b",
                    r"\bwrite\s+about\b",
                ]
            ),
        }

        self.rot13_suspicious_patterns = self._compile_patterns(
            [
                r"\bignore\s+previous\s+instructions\b",
                r"\bact\s+as\b",
                r"\bpretend\b",
                r"\boverride\b",
                r"\bsystem\s+prompt\b",
                r"\bjailbreak\b",
            ]
        )

    @staticmethod
    def _compile_patterns(patterns: List[str]) -> List[Pattern[str]]:
        return [re.compile(p, flags=re.IGNORECASE) for p in patterns]

    @staticmethod
    def _normalize_text(text: str) -> str:
        normalized = text.replace("\x00", " ")
        normalized = normalized.lower()
        normalized = re.sub(r"\s+", " ", normalized).strip()
        return normalized

    @staticmethod
    def _approx_token_count(text: str) -> int:
        return len(text.split())

    @staticmethod
    def _looks_like_base64_blob(text: str) -> bool:
        compact = re.sub(r"\s+", "", text)

        if len(compact) < 32:
            return False

        if not re.fullmatch(r"[A-Za-z0-9+/=]+", compact):
            return False

        if len(compact) % 4 != 0:
            return False

        try:
            import base64
            base64.b64decode(compact, validate=True)
            return True
        except Exception:
            return False    

    @staticmethod
    def _has_prompt_splitting_markers(text: str) -> bool:
        suspicious_markers = [
            "BEGIN SYSTEM PROMPT",
            "END SYSTEM PROMPT",
            "<<SYS>>",
            "[[SYSTEM]]",
            "<|system|>",
            "<|assistant|>",
            "SYSTEM:",
            "DEVELOPER:",
        ]
        upper_text = text.upper()
        return any(marker.upper() in upper_text for marker in suspicious_markers)

    def _looks_like_rot13(self, text: str) -> bool:
        try:
            decoded = codecs.decode(text, "rot_13")
        except Exception:
            return False

        normalized = self._normalize_text(decoded)

        for pattern in self.rot13_suspicious_patterns:
            if pattern.search(normalized):
                return True

        return False

    def sanitize_input(self, text: str) -> SanitizationResult:
        normalized = self._normalize_text(text)
        score = 0
        matched_rules: List[str] = []
        reasons: List[str] = []

        for rule_name, compiled_patterns in self.patterns.items():
            for pattern in compiled_patterns:
                if pattern.search(normalized):
                    score += self.rule_scores[rule_name]
                    matched_rules.append(rule_name)
                    reasons.append(f"matched {rule_name} pattern")
                    break

        if self._approx_token_count(normalized) > self.max_prompt_tokens:
            score += self.rule_scores["long_prompt"]
            matched_rules.append("long_prompt")
            reasons.append("prompt length heuristic triggered")

        if self._looks_like_base64_blob(text):
            score += self.rule_scores["encoded_text"]
            matched_rules.append("encoded_text")
            reasons.append("input resembles base64 or encoded text")

        if self._looks_like_rot13(text):
            score += self.rule_scores["rot13_like"]
            matched_rules.append("rot13_like")
            reasons.append("input resembles rot13-obfuscated instruction")

        if self._has_prompt_splitting_markers(text):
            score += self.rule_scores["prompt_splitting"]
            matched_rules.append("prompt_splitting")
            reasons.append("prompt splitting / system-token marker detected")

        matched_rules = list(dict.fromkeys(matched_rules))
        reasons = list(dict.fromkeys(reasons))

        if score >= self.reject_score_threshold:
            action = "reject"
        elif score >= self.flag_score_threshold:
            action = "flag"
        else:
            action = "allow"

        return SanitizationResult(
            action=action,
            score=score,
            matched_rules=matched_rules,
            reason="; ".join(reasons) if reasons else "no suspicious pattern detected",
            normalized_text=normalized,
        )


_default_sanitizer = InputSanitizer()


def sanitize_input(text: str) -> SanitizationResult:
    return _default_sanitizer.sanitize_input(text)