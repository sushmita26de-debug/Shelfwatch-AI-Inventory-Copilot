"""
ShelfWatch - one shared way to call Gemini. Every copilot uses call_ai(); none calls Gemini directly.

What call_ai() does on every call:
1. Sends the prompt and asks for JSON in a fixed shape (a JSON schema).
2. Checks the answer in code: it must parse, match the schema, and pass the copilot's own
   checks (for example "every number is in the facts").
3. If something fails, tries again (at most 2 retries). After a failed check, the retry prompt
   lists the problems so the AI can fix them. After a passing API error (rate limit, server
   busy, timeout) it waits and sends the same prompt again. Other API errors (wrong model name,
   bad key) stop at once: retrying cannot fix them.
4. Writes one row to the call log: tokens, seconds, attempts, status, cost.
5. Never crashes the copilot: if all attempts fail it returns ok = False, and the copilot
   uses its fallback (regex parser, template brief, ...).

The log is a local file (data/logs/ai_call_log.jsonl, gitignored). It feeds the cost and
speed numbers: cost per 1,000 calls, seconds per call and fallback rate per copilot.

Run:  python scripts/ai_client.py      (one small test call)
"""

import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types

# =====================================================================
# 1. settings
# =====================================================================
load_dotenv()
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
LOG_FILE = Path(__file__).resolve().parents[1] / "data" / "logs" / "ai_call_log.jsonl"

MAX_RETRIES = 2            # so at most 3 attempts per call
TIMEOUT_SECONDS = 60       # one attempt is abandoned after this
WAIT_SECONDS = [5, 20]     # wait before retry 1 and 2 after a passing API error
RETRY_CODES = {429, 500, 502, 503, 504}   # rate limit and server busy: worth retrying

# list price in USD per 1M tokens (ai.google.dev/pricing, checked 2026-12-08),
# so the log shows what each call costs.
# thinking tokens are billed as output.
PRICE_IN_PER_M = 0.30
PRICE_OUT_PER_M = 2.50

_client = None             # created on first use, so importing this file needs no key


def _get_client():
    global _client
    if _client is None:
        _client = genai.Client(
            api_key=os.getenv("GEMINI_API_KEY"),
            http_options=types.HttpOptions(timeout=TIMEOUT_SECONDS * 1000),  # milliseconds
        )
    return _client


# =====================================================================
# 2. schema check: does the parsed JSON have the shape we asked for?
#    covers the parts of JSON schema we use: type, properties, required, items, enum
# =====================================================================
JSON_TYPES = {"object": dict, "array": list, "string": str, "integer": int,
              "number": (int, float), "boolean": bool, "null": type(None)}


def check_schema(value, schema, path="answer"):
    """Return a list of problems (empty = matches the schema)."""
    problems = []

    # 2.1 type ("type" can be one name or a list, e.g. ["integer", "null"])
    allowed = schema.get("type")
    if allowed is not None:
        names = allowed if isinstance(allowed, list) else [allowed]
        ok = any(isinstance(value, JSON_TYPES[n]) for n in names)
        if isinstance(value, bool) and "boolean" not in names:
            ok = False     # in Python True is also an int; do not accept it as a number
        if ok is False:
            return [f"{path}: expected {allowed}, got {type(value).__name__}"]

    # 2.2 fixed list of allowed values
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: {value!r} is not one of {schema['enum']}")

    # 2.3 objects: required keys present, each known key checked
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                problems.append(f"{path}: missing '{key}'")
        for key, sub_schema in schema.get("properties", {}).items():
            if key in value:
                problems += check_schema(value[key], sub_schema, f"{path}.{key}")

    # 2.4 arrays: check every item
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            problems += check_schema(item, schema["items"], f"{path}[{i}]")

    return problems


# =====================================================================
# 3. the call
# =====================================================================
def call_ai(component, prompt, schema, system=None, check=None, run_id=None):
    """
    component : which copilot is calling, e.g. "parser" (goes to the log)
    prompt    : the user prompt (facts, messages, question)
    schema    : JSON schema the answer must follow
    system    : the copilot's fixed instructions (from prompts/*.md)
    check     : optional function(data) -> list of problems; the copilot's own code checks
    run_id    : optional id that groups the calls of one run (e.g. one morning's brief)

    Returns a dict: ok, data (parsed JSON or None), problems, attempts, call_id.
    """
    call_id = uuid.uuid4().hex[:12]
    started = time.time()
    tokens_in = tokens_out = 0
    attempts, problems, status, data, raw_text = 0, [], "api_error", None, ""
    attempt_log = []                           # outcome of each attempt, for the failure log
    current_prompt = prompt

    config = types.GenerateContentConfig(
        system_instruction=system,
        temperature=0,                         # same input -> (nearly) the same answer
        response_mime_type="application/json",
        response_json_schema=schema,
    )

    while attempts <= MAX_RETRIES:
        attempts += 1

        # 3.1 send the prompt; on an API error wait and retry the same prompt
        try:
            response = _get_client().models.generate_content(model=MODEL, contents=current_prompt, config=config)
        except (errors.APIError, OSError) as e:   # OSError covers timeouts and lost connections
            code = getattr(e, "code", None)       # http status, e.g. 503; None for a timeout
            status, problems = "api_error", [f"{type(e).__name__}: {str(e)[:200]}"]
            attempt_log.append(f"api_error {code}")
            if code is not None and code not in RETRY_CODES:
                break                             # e.g. 404 wrong model, 400 bad request
            if attempts <= MAX_RETRIES:
                time.sleep(WAIT_SECONDS[attempts - 1])
            continue

        # 3.2 count tokens (thinking tokens are billed as output)
        usage = response.usage_metadata
        if usage is not None:
            tokens_in += usage.prompt_token_count or 0
            tokens_out += (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)

        # 3.3 check the answer: parses, matches the schema, passes the copilot's checks
        raw_text = response.text or ""
        try:
            data = json.loads(raw_text)
            problems = check_schema(data, schema)
        except json.JSONDecodeError as e:
            data, problems = None, [f"answer is not valid JSON: {e}"]
        if not problems and check is not None:
            problems = check(data)

        if not problems:
            status = "ok"
            attempt_log.append("ok")
            break

        # 3.4 failed a check: retry once more with the list of problems added to the prompt
        status = "failed_checks"
        attempt_log.append(f"failed_checks ({len(problems)}): {problems[0][:150]}")
        current_prompt = (prompt + "\n\nYour previous answer had these problems:\n- "
                          + "\n- ".join(problems) + "\nAnswer again and fix all of them.")

    ok = status == "ok"
    _write_log({
        "call_id": call_id,
        "run_id": run_id,
        "ts": datetime.now().isoformat(timespec="seconds"),
        "component": component,
        "model": MODEL,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": round(tokens_in / 1e6 * PRICE_IN_PER_M + tokens_out / 1e6 * PRICE_OUT_PER_M, 6),
        "latency_ms": round((time.time() - started) * 1000),
        "attempts": attempts,
        "attempt_log": attempt_log,
        "status": status,                      # outcome of the last attempt
        "fallback_used": ok is False,          # the copilot falls back whenever ok is False
        "problems": problems,
        "failed_answer": raw_text[:2000] if ok is False else None,   # kept for the failure log
    })
    return {"ok": ok, "data": data if ok else None, "problems": problems,
            "attempts": attempts, "call_id": call_id}


# =====================================================================
# 4. call log: one JSON line per call
# =====================================================================
def _write_log(row):
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def read_log():
    """All logged calls as a list of dicts (for the eval scripts: cost, speed, fallbacks)."""
    if LOG_FILE.exists() is False:
        return []
    return [json.loads(line) for line in LOG_FILE.read_text(encoding="utf-8").splitlines() if line]


# =====================================================================
# 5. test: one small parse, one schema check that must fail
# =====================================================================
if __name__ == "__main__":
    # 5.1 the schema check on its own (no API call)
    test_schema = {"type": "object", "required": ["store_id", "qty"],
                   "properties": {"store_id": {"type": "string", "enum": ["GGN-01", "GGN-02", "GGN-03"]},
                                  "qty": {"type": "integer"}}}
    print("schema check, bad answer:", check_schema({"store_id": "GGN-9", "qty": "three"}, test_schema))

    # 5.2 one real call
    result = call_ai(
        component="test",
        prompt="Message from a store: 'GGN-02 here, dairy guy short by 3 crates on toned milk today'. "
               "Return the store and the number of crates short.",
        schema=test_schema,
        system="You extract facts from store messages. Return only what the message says.",
    )
    print("call result:", result)
    print("log row:", read_log()[-1])
