"""
GeneralLlm-compatible wrapper that sends prompts through the Claude Code CLI in
headless mode (`claude -p`). This lets the bot run on a Claude subscription
login (CLAUDE_CODE_OAUTH_TOKEN in CI, or the local Claude login) instead of a
paid API key.

Every call is recorded in USAGE_LEDGER, tagged with the question being
forecast, so run logs can show per-question usage and notional cost.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

from forecasting_tools import GeneralLlm

logger = logging.getLogger(__name__)

# Set by the bot at the start of each question so usage can be attributed.
current_question_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_question_id", default="none"
)
# Backtests set this (YYYY-MM-DD) so prompts say "Today is <as-of date>" and data
# fetched by code stops at that date.
as_of_date: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "as_of_date", default=None
)

# Where the raw-data tool of the call being started notes its fetches, so a timeout can say what it did.
_fetch_log: contextvars.ContextVar[str] = contextvars.ContextVar("_fetch_log", default="")

DEFAULT_SYSTEM_PROMPT = (
    "You are a careful, well-calibrated professional forecaster. "
    "Follow the instructions in the user's message exactly."
)

RAW_DATA_SERVER = Path(__file__).parent / "raw_data_server.py"
RAW_DATA_TOOL = "mcp__rawdata__fetch_raw"

# Phrases the CLI uses when the subscription usage window is exhausted.
_USAGE_LIMIT_MARKERS = ("usage limit", "rate limit", "limit reached", "429")


class ClaudeUsageLimitError(RuntimeError):
    """The subscription's usage limit was hit; further calls will also fail."""


# Models whose usage limit was hit in this run. Calls skip them and fall back
# to the next model; questions left unforecast are retried by the next run.
_limited_models: dict[str, str] = {}


@dataclass
class CallRecord:
    question_id: str
    purpose: str
    model: str
    seconds: float
    notional_cost_usd: float
    input_tokens: int
    output_tokens: int
    web_searches: int
    ok: bool
    error: str = ""


class UsageLedger:
    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    def add(self, record: CallRecord) -> None:
        self.records.append(record)

    def for_question(self, question_id: str) -> list[dict]:
        return [asdict(r) for r in self.records if r.question_id == question_id]

    def total_cost(self) -> float:
        return sum(r.notional_cost_usd for r in self.records)


USAGE_LEDGER = UsageLedger()

# Limits how many CLI processes run at once (subscription rate limits).
_PROCESS_LIMIT = asyncio.Semaphore(int(os.getenv("CLAUDE_MAX_PARALLEL", "3")))


def describe_fetches(path: str) -> str:
    """What the raw-data tool did during a call that timed out, for its error message."""
    try:
        with open(path, encoding="utf-8") as f:
            fetches = [json.loads(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return ""
    if not fetches:
        return ""
    slowest = max(fetches, key=lambda x: x.get("seconds") or 0)
    idle = time.time() - os.path.getmtime(path)
    return (
        f" ({len(fetches)} raw-data fetches took {sum(x.get('seconds') or 0 for x in fetches):.0f}s, "
        f"{sum(1 for x in fetches if x.get('error'))} failed, slowest {slowest.get('seconds')}s at "
        f"{urlsplit(slowest['url']).hostname}, last one ended {idle:.0f}s before the timeout)"
    )


def remove_long_dashes(text: str) -> str:
    """Owner's house style: no em dashes (and no en dashes) in anything we post."""
    return text.replace(" \u2014 ", " - ").replace("\u2014", " - ").replace("\u2013", "-")


def find_claude_binary() -> str:
    explicit = os.getenv("CLAUDE_BIN")
    if explicit:
        return explicit
    found = shutil.which("claude")
    if not found:
        raise FileNotFoundError(
            "Claude Code CLI not found. Install it or set CLAUDE_BIN to its path."
        )
    return found


class ClaudeCodeLlm(GeneralLlm):
    """
    Runs one prompt per call through `claude -p` and returns the final text.

    tools: comma separated built-in tool names (e.g. "WebSearch,WebFetch"),
    or "" for a plain completion with no tools.
    raw_data: also give it the fetch_raw tool from raw_data_server.py.
    """

    def __init__(
        self,
        model: str = "opus",
        effort: str | None = "high",
        tools: str = "",
        purpose: str = "forecast",
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        timeout: int = 900,
        allowed_tries: int = 2,
        fallback_models: tuple[str, ...] = (),
        raw_data: bool = False,
    ) -> None:
        super().__init__(
            model=f"claude-code/{model}", allowed_tries=allowed_tries, timeout=timeout
        )
        self.cli_model = model
        self.effort = effort
        self.tools = tools
        self.purpose = purpose
        self.system_prompt = system_prompt
        self.timeout = timeout
        self.fallback_models = fallback_models
        self.raw_data = raw_data

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "effort": self.effort,
            "tools": self.tools,
            "purpose": self.purpose,
            "fallback_models": list(self.fallback_models),
            "raw_data": self.raw_data,
        }

    async def invoke(self, prompt, system_prompt: str | None = None) -> str:  # type: ignore[override]
        if not isinstance(prompt, str):
            raise TypeError("ClaudeCodeLlm only accepts plain string prompts")
        if not os.getenv("ANTHROPIC_API_KEY") and any("fable" in m.lower() for m in (self.cli_model, *self.fallback_models)):
            raise ValueError("Fable models are not to be used on the Max plan")
        # A weaker forecast beats a missed question, so try each model in turn.
        last_error: Exception | None = None
        for model in (self.cli_model, *self.fallback_models):
            if model in _limited_models:
                last_error = ClaudeUsageLimitError(_limited_models[model])
                continue
            for attempt in range(1, self.allowed_tries + 1):
                try:
                    return await self._run_once(
                        prompt, system_prompt or self.system_prompt, model
                    )
                except ClaudeUsageLimitError as e:
                    last_error = e
                    break
                except Exception as e:  # noqa: BLE001 - retry any CLI failure
                    last_error = e
                    logger.warning(
                        f"Claude Code call on {model} failed "
                        f"(attempt {attempt}/{self.allowed_tries}): {e}"
                    )
                    await asyncio.sleep(10 * attempt)
            logger.warning(f"Giving up on {model} for this call, trying the next model")
        assert last_error is not None
        raise last_error

    def _build_args(self, system_prompt: str, model: str) -> list[str]:
        args = [
            find_claude_binary(),
            "-p",
            "--model",
            model,
            "--output-format",
            "json",
            "--no-session-persistence",
            "--setting-sources",
            "",
            "--system-prompt",
            system_prompt,
            "--tools",
            self.tools,
        ]
        if self.raw_data:
            args += ["--mcp-config", self._raw_data_config(), "--strict-mcp-config"]
        allowed = ",".join(x for x in (self.tools, RAW_DATA_TOOL if self.raw_data else "") if x)
        if allowed:
            args += ["--allowedTools", allowed]
        if self.effort and model != "haiku":
            args += ["--effort", self.effort]
        return args

    @staticmethod
    def _raw_data_config() -> str:
        env = {"RAW_DATA_QUESTION": current_question_id.get()}
        log = os.getenv("RAW_DATA_LOG") or _fetch_log.get()
        if log:
            env["RAW_DATA_LOG"] = log
        server = {"command": sys.executable, "args": [str(RAW_DATA_SERVER)], "env": env}
        return json.dumps({"mcpServers": {"rawdata": server}})

    async def _run_once(self, prompt: str, system_prompt: str, model: str) -> str:
        env = dict(os.environ)
        # Never fall back to pay-as-you-go API billing unless KCAP_API_BILLING=1 is set on purpose.
        if os.getenv("KCAP_API_BILLING") != "1":
            env.pop("ANTHROPIC_API_KEY", None)
        question_id = current_question_id.get()
        start = time.time()
        async with _PROCESS_LIMIT:
            with tempfile.TemporaryDirectory(prefix="claude-call-") as workdir:
                # The prompt goes in via a file rather than a pipe: the CLI gives
                # up if stdin is empty for 3s, which a busy event loop can cause.
                prompt_path = os.path.join(workdir, "prompt.txt")
                fetch_log = os.path.join(workdir, "fetches.jsonl")
                _fetch_log.set(fetch_log)
                with open(prompt_path, "w", encoding="utf-8") as f:
                    f.write(prompt)
                with open(prompt_path, "rb") as prompt_file:
                    proc = await asyncio.create_subprocess_exec(
                        *self._build_args(system_prompt, model),
                        stdin=prompt_file,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=workdir,
                        env=env,
                        start_new_session=True,  # so a timeout can kill its child processes too
                    )
                    try:
                        stdout, stderr = await asyncio.wait_for(
                            proc.communicate(), timeout=self.timeout
                        )
                    except asyncio.TimeoutError:
                        await self._kill(proc)
                        detail = describe_fetches(fetch_log)
                        self._record(question_id, start, {}, ok=False, error=f"timeout{detail}")
                        raise TimeoutError(
                            f"Claude Code call timed out after {self.timeout}s{detail}"
                        )

        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        try:
            payload = json.loads(out_text)
        except json.JSONDecodeError:
            payload = {}

        result = payload.get("result")
        failed = proc.returncode != 0 or payload.get("is_error") or not result
        if failed:
            message = (result or err_text or out_text or "no output")[:500]
            self._record(question_id, start, payload, ok=False, error=message)
            if any(marker in message.lower() for marker in _USAGE_LIMIT_MARKERS):
                _limited_models[model] = message
                raise ClaudeUsageLimitError(message)
            raise RuntimeError(f"Claude Code returned an error: {message}")

        self._record(question_id, start, payload, ok=True)
        return remove_long_dashes(result)

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        """Kills the call and its child processes. wait() only returns once every process holding
        its output has gone, so it gets a limit too, or the timeout path could itself hang."""
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=30)
        except (ProcessLookupError, asyncio.TimeoutError) as e:
            logger.warning(f"Could not confirm the Claude Code process ended: {type(e).__name__}")

    def _record(
        self, question_id: str, start: float, payload: dict, ok: bool, error: str = ""
    ) -> None:
        usage = payload.get("usage", {}) or {}
        model_usage = payload.get("modelUsage", {}) or {}
        web_searches = sum(m.get("webSearchRequests", 0) for m in model_usage.values())
        input_tokens = (
            usage.get("input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
        )
        USAGE_LEDGER.add(
            CallRecord(
                question_id=question_id,
                purpose=self.purpose,
                model=",".join(model_usage.keys()) or self.cli_model,
                seconds=round(time.time() - start, 1),
                notional_cost_usd=float(payload.get("total_cost_usd", 0.0) or 0.0),
                input_tokens=input_tokens,
                output_tokens=usage.get("output_tokens", 0),
                web_searches=web_searches,
                ok=ok,
                error=error,
            )
        )
