"""Sarvam's chat model, behind the interface the loop uses: blocks of text, tool_use and tool_result in, the same blocks out.
And Sarvam's Document AI, which reads the words off a photo or a document, since the chat model takes text only.

The loop and its tests think in those blocks; the API speaks OpenAI's format. Everything about the difference is in this file."""
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from types import SimpleNamespace as NS

URL = "https://api.sarvam.ai/v1/chat/completions"
MAX_OUT = 4096  # the most the pay-as-you-go plan writes in one answer, its thinking included
STOP = {"tool_calls": "tool_use", "length": "max_tokens", "content_filter": "refusal"}
DOCS = "https://api.sarvam.ai/doc-ai/v1/job"
GUESSED = "[a picture or chart, described by software that often gets it wrong] "


def field(block, name):  # the model's own blocks come back as objects, everything else is a dict
    return block.get(name) if isinstance(block, dict) else getattr(block, name, None)


def to_openai(system, messages):
    out = [{"role": "system", "content": system}]
    for m in messages:
        blocks = [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]
        text = "\n\n".join(field(b, "text") for b in blocks if field(b, "type") == "text")
        if m["role"] == "assistant":
            calls = [{"id": field(b, "id"), "type": "function", "function": {"name": field(b, "name"), "arguments": json.dumps(field(b, "input"), ensure_ascii=False)}}
                     for b in blocks if field(b, "type") == "tool_use"]
            out.append({"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})})
            continue
        # every tool answer goes straight after the call it belongs to, before anything else that was said
        out += [{"role": "tool", "tool_call_id": field(b, "tool_use_id"), "content": str(field(b, "content"))} for b in blocks if field(b, "type") == "tool_result"]
        if text:
            out.append({"role": "user", "content": text})
    return out


def from_openai(body):
    choice, u = body["choices"][0], body.get("usage") or {}
    msg, blocks = choice["message"], []
    if msg.get("content"):
        blocks.append(NS(type="text", text=msg["content"]))
    for c in msg.get("tool_calls") or []:
        try:
            args = json.loads(c["function"]["arguments"] or "{}")
        except ValueError:
            args = {}  # the tool then says what is missing, and the model tries again
        blocks.append(NS(type="tool_use", id=c["id"], name=c["function"]["name"], input=args if isinstance(args, dict) else {}))
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return NS(content=blocks, stop_reason=STOP.get(choice.get("finish_reason"), "end_turn"),
              usage=NS(input_tokens=u.get("prompt_tokens", 0) - cached, output_tokens=u.get("completion_tokens", 0),
                       cache_creation_input_tokens=0, cache_read_input_tokens=cached))


def ask(url, data=None, kind="application/json", timeout=100, tries=3):
    req = urllib.request.Request(url, data=data, headers={"api-subscription-key": os.environ["SARVAM_API_KEY"], **({"Content-Type": kind} if data else {})})
    for left in reversed(range(tries)):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            why = e.read().decode("utf-8", "replace")[:300]
            if not left or (e.code != 429 and e.code < 500):
                raise RuntimeError(f"sarvam {e.code}: {why}") from None
            time.sleep(min(float(e.headers.get("Retry-After") or 0) or 2 * (tries - left), 20))


def form(fields, name, mime, data):
    """A multipart upload with one file: (body, content type)."""
    b, name = uuid.uuid4().hex, "".join(c for c in name if c.isprintable() and c != '"')
    head = "".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    head += f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'
    return head.encode() + data + f"\r\n--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


def read_file(name, mime, data, wait=1, limit=60):
    """The words on a photo or in a document, in reading order, and how many pages were read. At most 20 pages; more is refused by Sarvam.
    No language is sent: tried on the photos in evals/files, "en-IN" put an extra digit in a phone number and leaving it out didn't."""
    job, end = ask(DOCS + "/parse", *form({"output_format": "md"}, name, mime, data))["job_id"], time.monotonic() + limit
    while (now := ask(f"{DOCS}/{job}/status", timeout=20))["status"] not in ("completed", "partially_completed"):
        if now["status"] in ("failed", "rejected") or time.monotonic() > end:
            raise RuntimeError(f"sarvam document {job} ended {now['status']}: {str(now.get('error') or now.get('error_message'))[:200]}")
        time.sleep(wait)
    pages = [p for d in ask(f"{DOCS}/{job}/results", timeout=30)["documents"] for p in d["pages"]]
    # for a part that is a picture Sarvam writes a description, and makes things up in it: a plain drawing came back as a table of objects
    words = [(GUESSED if b.get("layout_tag") in ("chart", "image") else "") + b["text"] for p in pages for b in p["blocks"]
             if (b.get("text") or "").replace("<no_text>", "").strip()]
    return "\n".join(words), now["usage"]["pages_processed"]


class Sarvam:
    def __call__(self, model, system, tools, messages, effort, max_tokens):
        body = {"model": model, "messages": to_openai(system, messages), "max_tokens": min(max_tokens, MAX_OUT), "reasoning_effort": effort}
        if tools:  # a turn with no tools sends none, not an empty list
            body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in tools]
        resp = from_openai(self.post(body))
        if resp.stop_reason == "max_tokens":  # now and then it thinks until the limit and never answers: once more without thinking
            spent, resp = resp.usage, from_openai(self.post({**body, "reasoning_effort": None}))
            for k, v in vars(spent).items():
                setattr(resp.usage, k, getattr(resp.usage, k) + v)
        return resp

    def post(self, body):
        return ask(URL, json.dumps(body, ensure_ascii=False).encode())
