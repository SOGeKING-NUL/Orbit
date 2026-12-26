"""A pretend Sarvam Voice Agents, over the same HTTP shapes as the documented ones (nothing here has been compared with the live service).
Used by the tests and the evals: put `Fake(...).open` in place of orbit.calls._open, and SETTINGS and KEY in the environment."""
import io
import json
import re
import urllib.error
import urllib.parse
from datetime import datetime

KEY = "pretend-key"
SETTINGS = json.dumps({"org": "org1", "workspace": "ws1", "app_id": "app1", "app_version": 3, "connection_id": "conn1", "number": "+918000000001"})
NEVER = {"interaction_id": None, "duration_in_seconds": 0, "end_datetime": None, "ended_by": "NO_END_REASON", "language_name": "UNKNOWN"}


class Fake:
    """how: "answered" (says: what they answer, line by line), "no_answer", "busy", "failed" or "voicemail"; "ringing" never ends.
    fail: what placing a call runs into: a status code, "timeout" (it is placed, but the answer never comes), a dict or list (it is placed,
    and that is the answer) or any exception (it isn't).
    All of it can be changed between two calls or two looks."""

    def __init__(self, how="answered", says=("haan bolo", "ho gaya, kal bhej dunga"), seconds=45, fail=None):
        self.how, self.says, self.seconds, self.fail = how, says, seconds, fail
        self.placed, self.asked = [], []  # bodies of the calls that ring somewhere; addresses looked up
        self.down = False         # looking things up breaks: True, or only "attempts" or "interactions"
        self.opens = None         # what the agent says first, when it isn't the opening line it was given
        self.words_late = False   # the call is over, but its transcript isn't there yet

    def open(self, req, timeout=None):
        """Stands in for urllib.request.urlopen."""
        assert timeout, "a request without a time limit"
        url = urllib.parse.urlsplit(req.full_url)
        if url.netloc != "apps.sarvam.ai" or req.get_header("X-api-key") != KEY:  # the key for speech and chat gets a 401 there, seen on the real one
            raise error(401)
        if req.get_method() == "POST":
            assert url.path == "/api/outbounds/v1/orgs/org1/workspaces/ws1/outbounds", url.path
            return answer(self.place(json.loads(req.data)))
        self.asked.append(req.full_url)
        if self.down in (True, url.path.split("/")[-1]):
            raise error(503)
        found = re.fullmatch(r"/api/analytics/v1/org1/ws1/app1/(attempts|interactions)", url.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        start, end = (datetime.fromisoformat(q[k]) for k in ("start_datetime", "end_datetime"))  # both are required
        assert found and start.tzinfo and end.tzinfo and start < end
        items = self.attempts() if found[1] == "attempts" else self.interactions(q.get("include_transcript") == "true")
        for f in json.loads(q.get("filter_conditions", "[]")):
            assert f["operator"] == "equals" and isinstance(f["value"], str)
            items = [i for i in items if i[f["field"]] == f["value"]]
        return answer({"items": items, "total": len(items), "limit": 20, "offset": 0, "next_page_uri": None, "prev_page_uri": None})

    def place(self, body):
        app, phone = body.get("app_config") or {}, (body.get("user_config") or {}).get("user_phone_number")
        ok = (isinstance(app.get("app_version"), int) and app.get("app_id") and set(app.get("connection_config") or {}) == {"connection_id", "agent_phone_number"}
              and (app.get("app_overrides") or {}).get("initial_language_name") in ("Hindi", "English") and re.fullmatch(r"\+91\d{10}", phone or ""))
        if not ok:
            raise error(422, {"detail": [{"loc": ["body"], "msg": "Field required", "type": "missing"}]})
        if isinstance(self.fail, int):
            raise error(self.fail, {"detail": "no"})
        if isinstance(self.fail, BaseException):
            raise self.fail
        self.placed.append(body)
        if self.fail == "timeout":
            raise TimeoutError("timed out")
        if isinstance(self.fail, (dict, list)):
            return self.fail
        return {"attempt_id": f"at{len(self.placed)}"}

    def attempts(self):
        rows = []
        for n, body in enumerate(self.placed, 1):
            row = {"attempt_id": f"at{n}", "user_contact": body["user_config"]["user_phone_number"], "failure_reason": "NO_FAILURE_REASON", "server_retry_attempt": 1}
            if self.how in ("answered", "voicemail", "ringing"):
                over = self.how != "ringing"
                row.update(connectivity_status="connected", interaction_id=f"20260105/in{n}", duration_in_seconds=float(self.seconds) if over else 0,
                           end_datetime="2026-01-05T06:31:00" if over else None, language_name="Hindi",
                           ended_by={"voicemail": "VOICEMAIL", "answered": "USER_ENDS"}.get(self.how))
            else:
                row.update(NEVER, connectivity_status=self.how)
            rows.append(row)
        return rows

    def interactions(self, words):
        """The talks that took place. The agent's own lines are only there to have something between theirs."""
        out = []
        for n, body in enumerate(self.placed, 1):
            if self.how not in ("answered", "voicemail"):
                continue
            talk = [{"role": "agent", "text": self.opens or body["app_config"]["app_overrides"]["initial_bot_message"]}]
            for n_said, said in enumerate(self.says):
                talk += [{"role": "user", "text": said}, {"role": "agent", "text": "ok, theek hai." if n_said else body["app_config"]["agent_variables"]["ask"]}]
            out.append({"interaction_id": f"20260105/in{n}", "job_id": f"at{n}", "duration_in_seconds": float(self.seconds),
                        "original_transcript": talk if words and not self.words_late else None,
                        "translate_transcript": [{**t, "text": "(in English)"} for t in talk] if words else None})
        return out


def answer(body):
    return io.BytesIO(json.dumps(body).encode())


def error(code, body=None):
    return urllib.error.HTTPError("https://apps.sarvam.ai", code, "no", {}, io.BytesIO(json.dumps(body or {"detail": "no"}).encode()))
