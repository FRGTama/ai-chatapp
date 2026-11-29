"""Swappable routers: decide which *named* AI members a human message is addressed to.

Every router has the same interface:

    router.decide(text, names, recent, labels) -> list of member ids (subset of `names`)

    text    the human's new message
    names   member ids named in it, e.g. ["claude", "qwen"]
    recent  recent chat as (sender label, text) pairs, oldest first
    labels  member id -> display name, e.g. {"claude": "Claude"}

A router raises an exception when it can't decide (service down, bad output); the
ChainRouter then tries the next one. Pick routers in config.json:

    "groupchat": {"router": {"chain": ["laya", "ollama", "rules"], ...options...}}

Available: "rules", "ollama", "laya". Add a new one by subclassing Router and
registering it in ROUTERS.
"""

import json
import re
import urllib.request


class Router:
    name = "base"

    def __init__(self, opts):
        self.opts = opts

    def decide(self, text, names, recent, labels):
        raise NotImplementedError


def _post_json(url, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ------------------------------------------------------------------------ rules

class RulesRouter(Router):
    """No model: a name in the first few words ('hey chatgpt', 'claude, ...') is addressing."""
    name = "rules"

    def decide(self, text, names, recent, labels):
        head = " ".join(re.findall(r"[\w']+", text.lower())[: self.opts.get("rules_head_words", 3)])
        out = []
        for mid in names:
            keys = {mid, labels.get(mid, mid).lower()}
            if any(re.search(rf"\b{re.escape(k)}\b", head) for k in keys):
                out.append(mid)
        return out


# ----------------------------------------------------------------------- ollama

class OllamaRouter(Router):
    """A general local LLM with a fixed JSON answer format, temperature 0."""
    name = "ollama"

    def decide(self, text, names, recent, labels):
        chat = "\n".join(f'<message from="{who}">{msg[:400]}</message>' for who, msg in recent)
        roster = ", ".join(f"{mid} ({labels.get(mid, mid)})" for mid in names)
        body = {
            "model": self.opts.get("ollama_model", "qwen3.5:4b"),
            "stream": False, "think": False, "keep_alive": "10m",
            "options": {"temperature": 0},
            "format": {"type": "object", "properties": {
                "addressed": {"type": "array", "items": {"type": "string", "enum": names}},
                "reason": {"type": "string"}}, "required": ["addressed", "reason"]},
            "messages": [{"role": "user", "content":
                "In a group chat, a human wrote a new message that names some AI members. Decide "
                "which of them the human is talking TO (expects an answer from), as opposed to only "
                "talking ABOUT them. Examples:\n"
                "- 'hey chatgpt lemme holla at ya' -> addressed [chatgpt]\n"
                "- 'claude, what do you think of qwen's idea?' -> addressed [claude] (qwen is only "
                "talked about)\n"
                "- 'what do you all think about qwen's proposal?' -> addressed [] (open question)\n"
                "- 'thanks qwen, chatgpt can you go next?' -> addressed [chatgpt]\n"
                f"Named members: {roster}.\n\nRecent chat:\n{chat or '(none)'}\n\n"
                f'New message from the human:\n"{text}"\n\n'
                "Answer as JSON {\"addressed\": [ids], \"reason\": str}. Use [] if it's a question "
                "for the whole group."}],
        }
        url = self.opts.get("ollama_url", "http://localhost:11434").rstrip("/") + "/api/chat"
        out = json.loads(_post_json(url, body, self.opts.get("timeout", 120))["message"]["content"])
        return [mid for mid in out.get("addressed", []) if mid in names]


# ------------------------------------------------------------------------- laya

def _yes_probability(answer):
    """Laya's `noul` answer -> float, whatever shape the package returns."""
    if isinstance(answer, (int, float)):
        return float(answer)
    if isinstance(answer, dict):
        for key in ("noul", "p_yes", "yes", "probability", "p", "score"):
            if key in answer:
                return _yes_probability(answer[key])
    raise ValueError(f"can't read a yes-probability from {answer!r}")


class LayaRouter(Router):
    """Laya typed-decision classifier, served by src/laya_server.py (its own venv/process).

    laya_mode "choice" (default): one single-choice question "who is the human talking
      to?" over every member plus "group". Picks one member (or nobody). Worked far
      better in spot checks; Laya's confidence numbers are uncalibrated, so they're ignored.
    laya_mode "noul": one yes/no question per named member, kept above `laya_threshold`.
      Can pick several, but answered near 50/50 in spot checks.
    """
    name = "laya"

    def decide(self, text, names, recent, labels):
        lines = [f"[{who}]: {msg[:300]}" for who, msg in recent[-self.opts.get("laya_context_messages", 6):]]
        state = ("Recent group chat:\n" + ("\n".join(lines) or "(none)")
                 + f"\n\nNEW message from the human: {text}")
        url = self.opts.get("laya_url", "http://127.0.0.1:8766").rstrip("/") + "/decide"
        if self.opts.get("laya_mode", "choice") == "choice":
            criteria = {mid: f"The human is talking to {name}" for mid, name in labels.items()}
            criteria["group"] = "The human is asking the whole group, nobody in particular"
            questions = {"to": {
                "type": "choice",
                "instructions": "Who is the human's NEW message addressed to - whose reply does the "
                                "human want? A member who is only mentioned or talked about is not "
                                "addressed.",
                "criteria": criteria}}
            result = _post_json(url, {"state": state, "questions": questions}, self.opts.get("timeout", 60))
            choice = result["answers"]["to"]["choice"]
            return [choice] if choice in names else []
        questions = {
            f"to_{mid}": {
                "type": "noul",
                "instructions": (
                    f"Is the human's NEW message addressed to {labels.get(mid, mid)}, meaning the "
                    f"human wants {labels.get(mid, mid)} to reply? Answer no if "
                    f"{labels.get(mid, mid)} is only mentioned or talked about, or if the message "
                    "is a question for the whole group."),
            } for mid in names
        }
        result = _post_json(url, {"state": state, "questions": questions}, self.opts.get("timeout", 60))
        answers = result.get("answers", result)
        threshold = self.opts.get("laya_threshold", 0.5)
        self.last_scores = {mid: _yes_probability(answers[f"to_{mid}"]) for mid in names}
        return [mid for mid in names if self.last_scores[mid] >= threshold]


# ------------------------------------------------------------------------ chain

ROUTERS = {r.name: r for r in (RulesRouter, OllamaRouter, LayaRouter)}


class ChainRouter:
    """Try routers in order; the first that answers wins. Returns (ids, router name)."""

    def __init__(self, opts):
        chain = opts.get("chain") or ["ollama", "rules"]
        unknown = [n for n in chain if n not in ROUTERS]
        if unknown:
            raise ValueError(f"unknown router(s) {unknown}; available: {sorted(ROUTERS)}")
        if "rules" not in chain:
            chain = [*chain, "rules"]  # always end on something that can't fail
        self.routers = [ROUTERS[n](opts) for n in chain]
        self.last_errors = {}

    @property
    def names(self):
        return [r.name for r in self.routers]

    def decide(self, text, names, recent, labels):
        self.last_errors = {}
        for router in self.routers:
            try:
                return router.decide(text, names, recent, labels), router.name
            except Exception as e:  # down, timed out, odd output -> next router
                self.last_errors[router.name] = str(e)[:200]
        return [], "none"


def build_router(opts):
    return ChainRouter(opts)
