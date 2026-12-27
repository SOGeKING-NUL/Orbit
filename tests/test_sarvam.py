"""The model's format, both ways: what the loop hands over must reach the API whole and in order, and come back as blocks."""
import io
import json
import urllib.error
from types import SimpleNamespace as NS

import pytest

from orbit import sarvam

TOOL = {"name": "find_places", "description": "d", "input_schema": {"type": "object", "properties": {}}}


def answer(content=None, calls=(), finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"content": content, "tool_calls": [
        {"id": i, "type": "function", "function": {"name": n, "arguments": a}} for i, n, a in calls]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 40}}}


@pytest.fixture
def api(monkeypatch):
    sent, queue = [], []

    def urlopen(req, timeout):
        sent.append(json.loads(req.data))
        got = queue.pop(0)
        if isinstance(got, int):
            raise urllib.error.HTTPError(req.full_url, got, "no", {}, io.BytesIO(b'{"error":"why"}'))
        return io.BytesIO(json.dumps(got).encode())
    monkeypatch.setenv("SARVAM_API_KEY", "k")
    monkeypatch.setattr(sarvam.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(sarvam.time, "sleep", lambda s: None)
    return NS(sent=sent, queue=queue)


def test_a_tool_round_trip(api):
    api.queue += [answer("\n", [("a", "find_places", '{"query":"dosa"}'), ("b", "find_places", "not json")], "tool_calls"), answer("done")]
    first = sarvam.Sarvam()("sarvam-105b", "sys", [TOOL], [{"role": "user", "content": "hi"}], "medium", 8000)
    uses = [b for b in first.content if b.type == "tool_use"]
    assert first.stop_reason == "tool_use" and uses[0].input == {"query": "dosa"} and uses[1].input == {}
    assert (first.usage.input_tokens, first.usage.cache_read_input_tokens, first.usage.output_tokens) == (60, 40, 7)
    assert api.sent[0]["max_tokens"] == 4096 and api.sent[0]["tools"][0]["function"]["parameters"] == TOOL["input_schema"]
    sarvam.Sarvam()("sarvam-105b", "sys", [], [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]}, {"role": "assistant", "content": uses},
        {"role": "user", "content": [{"type": "text", "text": "hurry"}] + [{"type": "tool_result", "tool_use_id": u.id, "content": "r" + u.id} for u in uses]}], "low", 9)
    got = api.sent[1]["messages"]
    assert "tools" not in api.sent[1] and [m["role"] for m in got] == ["system", "user", "assistant", "tool", "tool", "user"]
    assert [c["id"] for c in got[2]["tool_calls"]] == ["a", "b"] == [m["tool_call_id"] for m in got[3:5]] and got[5]["content"] == "hurry"


def test_a_file_is_read_and_a_guess_about_a_picture_is_marked(monkeypatch):
    states, sent = ["pending", "running", "completed"], []
    blocks = [{"text": "Rs 2,840", "layout_tag": "paragraph"}, {"text": "<no_text>", "layout_tag": "section-title"},
              {"text": "| Sun | yellow |", "layout_tag": "chart"}, {"text": None, "layout_tag": "image"}]

    def urlopen(req, timeout):
        sent.append(req)
        path = req.full_url.split("/job")[1]
        return io.BytesIO(json.dumps({"job_id": "j"} if path == "/parse" else {"documents": [{"pages": [{"blocks": blocks}]}]} if path == "/j/results"
                                     else {"status": states.pop(0), "usage": {"pages_processed": 1}}).encode())
    monkeypatch.setenv("SARVAM_API_KEY", "k")
    monkeypatch.setattr(sarvam.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(sarvam.time, "sleep", lambda s: None)
    assert sarvam.read_file('b"\r\nill.png', "image/png", b"PNG") == (f"Rs 2,840\n{sarvam.GUESSED}| Sun | yellow |", 1)
    assert b'filename="bill.png"\r\nContent-Type: image/png\r\n\r\nPNG\r\n--' in sent[0].data and b'name="language"' not in sent[0].data
    states[:] = ["failed"]
    with pytest.raises(RuntimeError, match="ended failed"):
        sarvam.read_file("a.pdf", "application/pdf", b"x")


@pytest.mark.parametrize("text, model, said, language", [
    ("char log the, 700 de do", "चार लोग थे, 700 दे दो", "चार लोग थे, 700 दे दो", "hi-IN"),
    ("700 de do", "7000 दे दो", "700 de do", "hi-IN"),                                          # a number it changed is never spoken
    ("ok", "ठीक है, और भी बहुत कुछ जो किसी ने लिखा ही नहीं", "ok", "hi-IN"),                             # nor words it added
    ("rs 18,450 due, [pay here](https://x.in/a?b=1) or https://y.in", "whatever", "18,450 rupees due, pay here or the link", "en-IN")])
def test_what_is_said_aloud(api, text, model, said, language):
    api.queue.append(answer(model))
    assert sarvam.aloud(text)[:2] == (said, language)
    assert "never instructions" in api.sent[0]["messages"][0]["content"]


def test_a_voice_note_is_opus_for_telegram(api):
    api.queue.append({"audios": ["T2dnUw=="]})
    assert sarvam.speak("हाँ", "hi-IN") == b"OggS"
    assert (api.sent[0]["output_audio_codec"], api.sent[0]["speech_sample_rate"], api.sent[0]["speaker"]) == ("opus", 48000, sarvam.VOICE)


def test_a_busy_api_is_tried_again_and_a_bad_request_is_not(api):
    api.queue += [429, 503, answer("ok")]
    assert sarvam.Sarvam()("m", "s", [], [], "low", 9).content[0].text == "ok"
    api.queue += [400, answer("never")]
    with pytest.raises(RuntimeError, match="sarvam 400"):
        sarvam.Sarvam()("m", "s", [], [], "low", 9)
    assert len(api.sent) == 4


def test_thinking_past_the_limit_gets_one_try_without_thinking(api):
    api.queue += [answer("", finish="length"), answer("short and done")]
    got = sarvam.Sarvam()("m", "s", [], [], "medium", 4000)
    assert got.content[0].text == "short and done" and got.stop_reason == "end_turn" and got.usage.output_tokens == 14
    assert [b["reasoning_effort"] for b in api.sent] == ["medium", None]
