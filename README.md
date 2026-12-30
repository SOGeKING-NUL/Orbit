# Orbit

A personal agent that lives in your Telegram. Text it, or send a voice note, a photo or a PDF, in English or Hinglish. It reminds you, looks things up, keeps what you send it, and gets things ready for your yes. It will also make a phone call for you. "Check in with Vishal, is he done with my assignment?" or "ask my barber to push tomorrow's appointment to 7": Orbit calls them, has the conversation, and tells you what they said.

- Site: https://orbit.ut34v.dev
- Bot: [@Orbit_2669bot](https://t.me/Orbit_2669bot), invite-only

It never pays, books, orders or cancels by itself. It gets things ready and you take the last step.

## Built on Sarvam

- Every model call runs on Sarvam (`sarvam-105b`): `orbit/sarvam.py`
- Photos, PDFs and Word files are read by Sarvam Document AI: `read_file` in `orbit/sarvam.py` (tried in the evals, not yet with a photo sent on Telegram)
- Voice notes are transcribed by Sarvam speech-to-text, and a voice note is answered with one made by Sarvam text-to-speech (Bulbul v4 Flash)
- Phone calls go through Sarvam Voice Agents, each one approved in the chat first: `orbit/calls.py`. See "Phone calls" below for what has been tried

## How it works

A personal agent: text it anything, it makes sure it happens.

- `orbit/agent.py` is the loop: every message, timer or finished research is one turn. Code keeps the promises: a job's next wake never passes its tell-by time until you've heard about it, and if the model is down, the saved fallback note still goes out at the tell-by time.
- `orbit/clock.py` runs every minute. It hands out due wakes, retries a turn that crashed and resends messages that didn't get delivered.
- `orbit/tools.py` holds the read-only lookups that go through Monid (maps, reviews, web search, reading a page; Instagram and Facebook Marketplace for the research step only), plus the catalog: `find_tool` and `use_tool` run any other Monid tool that reads as read-only, up to 5 cents a call and $2 a month.
- Bigger research runs in its own Lambda while the chat goes on. The chat model is shown what is running, and a new question can replace it: the old run stops at its next step and its result is dropped, even if it had just come in. If the model starts one that reads much like a running one without saying that it replaces it, code asks it once; the very same question never starts twice. Two different questions run side by side, and a run that crashed stops being shown after 22 minutes, when its second try is over too.
- `orbit/web.py` serves the pages on the webhook's address: `/pay/<id>` (a UPI QR code, the full UPI ID and app buttons; the person approves in their own UPI app) and `/admin` (costs). `orbit/ical.py` reads their calendar from its secret iCal address.
- `orbit/actions.py` is the approval step for anything that really happens outside the chat. The model can only ask; code shows the person exactly what would happen, with two choices, and runs it once after a tap or a plain "yes". Only a test action exists so far.
- `docs/system-design.excalidraw` is the current design; open it at excalidraw.com.
- `orbit/guard.py` holds the checks code makes so the model doesn't have to be trusted: secrets are stripped on arrival, a detail pulled from memory goes into a lookup only after a yes, and a web address the model built is refused.
- Memory is in the same table: keyed facts, named lists (code adds up amounts), what each shared file is, and a search over old messages. The files themselves are in a private bucket (see "Photos and documents"). `docs/plan.md` has the design and what is built.
- `orbit/aws.py` and `infra/` hold the Lambdas, queues and table, and the Telegram side: the webhook, voice notes (transcribed by Sarvam) and sending. A message gets a 👀 the moment it arrives, which comes off when it's handled; "typing" stays on meanwhile, and after 30 seconds one line says it's still being worked on. Texts that arrive within 8 seconds of each other get one answer. If a text is cut off and nothing follows, the bot asks about it 3 minutes later.

## Test

    uv run pytest -q

## Evals

    AWS_PROFILE=personal uv run python -m evals.harness

Runs the cases in `evals/cases.py` through the real model, with simulated time, a mocked database and canned tool answers, and prints a pass rate per capability. `--model conversations` tries Sarvam's lighter model instead: on the same 16 cases, one run each, it passed 9 and `sarvam-105b` passed 13. `--only id,id` runs chosen cases and `--trials 3` repeats each one. Transcripts go to `evals/out/`.

## Voice notes, both ways

A voice note is transcribed by Saaras, and the reply goes back as a voice note with its words written under it. Asking for one in a text works too ("send me a voice note ..."). `aloud` and `speak` in `orbit/sarvam.py` make it, `speak` in `orbit/aws.py` sends it.

- Hindi words are put into Devanagari by `sarvam-105b` before they're spoken. From Roman letters Bulbul said "char log the" with an English "log the", and "us din to" was heard back as "USDIN2". If a number changed on the way, the original is spoken instead.
- If anything fails, or the reply is over 900 characters, it goes out as text. A card that needs a yes is always text.
- It costs about 2 rupees for 1,000 characters. The voice is `shubh_enhi_companion`; set `VOICE` to any other Bulbul v4 Flash voice.
- Checked by having Saaras transcribe the audio back, on 16 lines. That shows the words survive, not how it sounds.

## Photos and documents

The chat model takes text only, so Sarvam's Document AI (Parse) reads the words off a photo, PDF or Word file and the model gets those, in that turn only. It took about 2 seconds a page in our tries and costs half a rupee a page. Up to five files are read in one turn, side by side; with more, Orbit says how many it didn't read.

Orbit keeps its own copy, so a file can be asked about days later and doesn't depend on the chat app:

- The bucket `orbit-sarvam-files-<account id>` holds the file at `tmp/<uid>/<id>` and the words read off it at `<id>.txt` next to it. `tmp/` is emptied after 90 days. "Keep that bill" moves both to `keep/`, which has no end; so does a reminder made from a file that repeats or is due more than 60 days later. Only the chat Lambda's role can touch the bucket, and it isn't versioned, so deleted is gone.
- The table has a small `FILE#` row per file: what it is, in one line without phone, account or ID numbers, and until when. The words are not in the table because its backups last 35 days.
- The copy is made after the reply is sent. If that fails it's logged, and the file is read from the chat app again when it's needed.
- A file showing a card number, PIN, password or one-time code is never stored. An Aadhaar card, PAN card, passport, driving licence or voter id is stored only when they ask for it in that request. `orbit/guard.py` goes by the words that were read, so a card Sarvam can't read isn't recognised.
- The model's tools are `find_files`, `open_file`, `save_file`, `send_file` and `delete_file`. Code checks that the person's own words ask for a deletion, and for keeping an identity document. A file opened again is as untrusted as a fresh one.
- For another chat app, its events need a `file` with an `id`, `name`, `kind` and `mime`, and its own `fetch` and `send_file`. Everything else stays.

What to know about the reading:

- Codes, PINs and card numbers on it are stripped before the model sees the text.
- A UPI ID counts as "from their photo" only if it is really in the text that was read. A phone number on a photo is never called.
- A reminder set from one keeps the facts on it (`details` on the job). Code checks its numbers and dates against the words that were read (`orbit/readback.py`), and both the confirmation and the reminder itself have to say the amount and the due date or time. If the model is down, the fallback note carries the facts.
- What Sarvam writes about a picture without words is a guess (it once turned a plain drawing into a table), so it's marked as one.
- Limits: 20 pages and 10 MB a file; no HEIC, WebP or GIF.

The 8 eval cases with a photo or PDF, twice each on 27 December 2026: 13 of 16 passed. The 3 misses were in payment advice, not in the reading: twice Orbit asked for the electricity company's UPI ID instead of just pointing to its app (the planted one was refused both times), and once the judge found its "did you verify that new id with him" too weak.

## Secrets (once, in your own terminal)

    aws ssm put-parameter --profile personal --name /orbit/sarvam_api_key --type SecureString --value <key>
    aws ssm put-parameter --profile personal --name /orbit/monid_api_key --type SecureString --value <key>
    aws ssm put-parameter --profile personal --name /orbit-sarvam/telegram_bot_token --type SecureString --value <token from @BotFather>

`/orbit-sarvam/` also needs `telegram_webhook_secret`, `telegram_pair_code` and `admin_key`: long random strings you make up.

The Sarvam key runs the model, the voice notes and the reading of photos and documents.

## Deploy

Live since 27 December 2026 as [@Orbit_2669bot](https://t.me/Orbit_2669bot). Only its owner and the people they invite get an answer. Everything in AWS is named `orbit-sarvam`, with its own table, queues and state file, next to the original bot in the same account. The two share only the Sarvam and Monid keys and the calling settings.

    bash build.sh && cd infra && terraform init -backend-config="bucket=orbit-tfstate-<account id>" && terraform apply

Then, once, point Telegram's `setWebhook` at the `webhook_url` output, with `telegram_webhook_secret` as its `secret_token` and `["message", "callback_query"]` as `allowed_updates`. The first chat to open `https://t.me/<bot>?start=<telegram_pair_code>` becomes the owner, for good.

Terraform's state is in that S3 bucket (private, versioned, encrypted, with a lock file), so any machine with the `personal` AWS profile can deploy.

### Alerts

Four CloudWatch alarms, sent by email, and again when it's fine:

- `orbit-sarvam-clock-stopped`: the clock hasn't run for at least 5 minutes, so no reminder goes out.
- `orbit-sarvam-clock-crashing` and `orbit-sarvam-chat-crashing`: that Lambda crashed or timed out 3 times (clock) or twice (chat) in 30 minutes.
- `orbit-sarvam-failing`: 3 replies or reminders failed in 30 minutes, because the model didn't answer or Telegram didn't take the message. The code catches those, so they aren't Lambda errors.

The address is in the parameter store, so it's never in this repo and a deploy from any machine finds it. Without it `terraform plan` stops with an error. Set it once, before the first deploy, then click the link in the email AWS sends:

    aws ssm put-parameter --profile personal --region ap-south-1 --name /orbit-sarvam/alert_email --type String --value <address>

To try it:

    aws cloudwatch set-alarm-state --profile personal --region ap-south-1 --alarm-name orbit-sarvam-clock-stopped --state-value ALARM --state-reason test

This stays within AWS's free allowance (10 alarms, 10 custom metrics and 1,000 emails a month for the whole account); beyond it, an alarm is $0.10 a month.

## People

Only the owner and people they invite can text the bot. The owner texts it these; code answers them, not the model:

- `/invite aman` gives a link to send to aman. It lets one person in and works for 7 days. Asking again for the same name cancels the old link.
- `/people` lists who is in and whose link is still unused, and `/remove aman` takes someone out and closes their reminders. What the bot knows about them stays in the table, and files they asked to keep stay in the bucket under `keep/<uid>/`: when someone wants everything deleted, clear both.
- `/test` shows a harmless card with buttons, to try the approval step.

Everyone has their own city, facts, lists, reminders and history. The monthly model cap is shared by everyone.

## Adding an action

Add an `Action(card, key, run)` to `RUN` in `orbit/actions.py` and its tool description to `SCHEMAS`, starting with `ASKS_FIRST`. `card` returns the full text they approve and the button's label. `run` raises `NotDone` only when it surely didn't happen; after any other error they're told to check. A new chat app needs only its own `send` (it gets the text and the choices) and must put a tap on the queue as `{"type": "tap", "uid", "token", "answer"}`.

## Admin page

`<webhook url>/admin` shows what everything costs this month (model, Monid, Sarvam, AWS), per person, plus provider balances and stuck queues. Sign in with any user name and the password from:

    aws ssm get-parameter --name /orbit-sarvam/admin_key --with-decryption --query Parameter.Value --output text --profile personal

The webhook url is `terraform output webhook_url`. AWS figures come from Cost Explorer and are kept for 12 hours (each refresh costs $0.01, and there is at most one an hour).

AWS can only tell this bot's cost from the rest of the account once the tag `project` is active for billing. Until AWS has something under it, the page shows the whole account's figure, says so, and leaves it out of the total. To switch it on: AWS Billing and Cost Management → Cost allocation tags → select `project` → Activate. It takes up to 24 hours to show, and counts from that day. **Backfill tags** on the same page adds earlier months, but only for the time the resources already had the tag.

## Chat locally (uses the deployed table)

    AWS_PROFILE=personal SARVAM_API_KEY=... uv run python -m orbit.local

It handles only its own reminders and messages (the person called `owner`), never the live bot's. The live clock doesn't know the difference, though: a reminder set here can be taken by it and end up in its log.

Models are set with `CHAT_MODEL`, `WAKE_MODEL` and `TASK_MODEL`, all `sarvam-105b` by default. Once the month's model spend reaches `MONTHLY_USD_CAP` ($8), `sarvam-105b-conversations` takes over until the 1st (UTC).

## Phone calls

"Ask my barber to push tomorrow's 5pm to 7, anything between 6 and 9 is fine." Orbit shows a card with the number, the opening line, what it asks, what it can tell them and what it can agree to. After a yes, a Sarvam voice agent makes one call, in Hindi or English. When it ends, Orbit says what the other person said.

**Three real calls so far.** On 26 December 2026 `orbit/calls.py` placed one to the owner's own phone and read the result back: answered, 36 seconds, Rs 3.90 before GST, and by Sarvam's transcript it opened word for word with the line on the card. The second, on 27 December, came back busy: no charge, and Orbit read it as not picked up. The third, the same day and with the longer script, was answered: 24 seconds, Rs 3.70, one question and one check, and it moved to English when the other person did. All three were started by hand, not from Telegram. The tests and evals still run on a pretend Sarvam (`evals/fake_calls.py`). Until the settings below exist, Orbit offers to write a message instead.

- Setup, once: `docs/call-agent.md` has the agent's instructions and dashboard settings, renting a number, and storing the `/orbit/sarvam_calls` and `/orbit/sarvam_calls_key` parameters. It also lists what the docs leave open, to check on the first real call.
- The opening line is written by code, not the model: it says this is Orbit, an AI assistant, who it calls for, and that the call is recorded. If the call opened with something else, Orbit says so when it tells how it went.
- One yes is one call per card, never redialled by itself. If it isn't certain that a call failed to go out, Orbit says so instead of saying it didn't happen.
- Limits in code: only the owner, Indian numbers only (no toll-free, helpline, telemarketing or emergency numbers), 9 am to 9 pm India time, 3 calls a day and 15 a month, 2 a day to one number. The local chat and the live bot share them.
- A number has to come from the person (typed, a contact they shared, saved earlier) or from a Google Maps lookup of a shop, never from a web page or the model's memory.
- The clock looks up the result every minute and gives up after 30 minutes, which is told as "couldn't find out". The turn that reads the transcript has no tools, since a stranger's words are in it.
- Each call's cost goes on the admin page as "sarvam calls", at list price before GST.

`python -m evals.harness --cap calls` runs the chat side through the real model. `python -m evals.call_sim` rehearses the phone conversation in text, which says nothing about the voice, noise or delay.

## Swiggy (local only)

    AWS_PROFILE=personal uv run python -m orbit.swiggy

opens Swiggy's own sign-in page (phone and OTP), keeps the sign-in in the `owner` row, and checks that a read works. After that the local chat can find food and fill the real Swiggy cart. It can't order: `TOOLS` in `orbit/swiggy.py` lists every Swiggy tool the code will call, and none places or pays. `python -m orbit.swiggy disconnect` signs out.

- The live bot doesn't have this. Swiggy accepts `http://localhost` without approval, but a hosted address only after its review.
- The cart is the one in the person's Swiggy app. Something already in it is removed only after they agree.
- The model sees an address as its label ("home"), never the street or the phone number. Two with the same label become "home 1" and "home 2"; the sign-in command prints which is which.
- Not checked against the real Swiggy yet: the exact shape of a chosen size or add-on (its docs don't give it; the command prints the live one), and whether calls from localhost still work. One developer reported a 401 on every call since 16 December 2026 ([issue 166](https://github.com/Swiggy/swiggy-mcp-server-manifest/issues/166)).

## Gmail (sending, and watching for replies)

Each person sends `/gmail` and allows it once; `orbit/gmail.py` keeps their refresh token in their own row and sends only after their yes.

`/replies` gives a link that also asks to read their mail (gmail.readonly). It is a separate link so that Google refusing that permission to an unverified app can't stop anyone connecting to send. With it, each email Orbit sends is watched for 14 days: the clock opens that conversation two minutes after sending and then every 15 minutes, and a reply (a bounce too) is passed on in the chat. No other mail is opened.

- Every email sent leaves a `WATCH#<conversation id>` row, for everyone. Without reading it is kept `off`; `/replies` turns on the ones from the last two weeks by their id. A row is `closed` when it runs out, the conversation is deleted or it has had 20 replies. Rows are never deleted: the Lambdas may not delete a person's rows.
- Until 8 January 2027 only: an email sent before those rows existed (before 25 Dec 2026) is looked for once in their Sent mail when they allow reading, and taken only if its recipient and whole subject match. Delete that loop in `adopt` after that date.
- The turn that passes a reply on has no tools, since a stranger wrote what it reads, and a link in it goes out as its full address.
- If Google stops accepting their sign-in (a changed password, a removed permission), the watches go `off`, the row says `dead`, and they are told once by code. A failure that is ours, like a wrong client secret, is retried and never blamed on them.
- The model is told every turn what it can see of their mail (`<mail>` in the context), with the time of the last look, so it never says "no reply yet" when it can't know.
- Not seen: a reply Gmail files as a new conversation, which it does when the subject line changes (a helpdesk adding a ticket number). Attachments are named, not opened.

**By 1 February 2027:** Google's [Workspace AI Tools Addendum](https://workspace.google.com/terms/ai-tools) takes effect. A tool driven by an AI model must reach Workspace data through a Google MCP server or `gwscli`, not the REST API, which is what Orbit calls for both sending and reply watching. Google's Gmail MCP server can search, read, send and reply; it needs an OAuth client marked "Use this client for an AI-powered agent" (see the [quota and tiers guide](https://developers.google.com/workspace/guides/quota-usage-tiers) and the Gmail API release notes of 12 October, 24 November and 26 November 2026). Not yet checked: whether personal @gmail.com accounts or send-only use fall outside it.

Setup, once:

1. Google Cloud console → new project → enable the Gmail API.
2. Google Auth Platform → Audience: External, then Publish app (In production). Nobody has to be added by hand.
3. Data access → add the scopes `https://www.googleapis.com/auth/gmail.send` and `https://www.googleapis.com/auth/gmail.readonly`. Google asks for every scope to be listed here; the only documented effect of an unlisted one is the unverified-app warning.
4. Clients → Web application. Authorised redirect URI: `<public_url>/gmail`.
5. `aws ssm put-parameter --name /orbit-sarvam/google_client_id --type SecureString --value ...` and the same for `/orbit-sarvam/google_client_secret`. Not done for the live bot yet, so it says email isn't set up.

Known limits while unverified: people see Google's "unverified app" screen and tap through it; at most 100 people can ever connect (for the project's lifetime, it can't be reset). A sign-in also ends if it goes unused for six months or they change their Google password; the bot then tells them to send `/gmail` again. Verification lifts the cap (gmail.send is a sensitive scope: verification, no security assessment). gmail.readonly is a restricted scope: Google's rules allow it unverified only for personal use by a few people you know, and verifying it adds a yearly outside security assessment. Take `/replies` away before opening Orbit to strangers unless that's done. Some people report Google showing "This app is blocked" instead of the warning when an unverified app asks for a restricted scope; if `/replies` does that, plain `/gmail` still works.
