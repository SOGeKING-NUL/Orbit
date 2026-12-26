# Orbit: plan for the generalist round

Written 20 Dec 2026. This is the agreed design and build order. Update it when a decision changes.

## The rule

For any request the bot goes as far as it is allowed, and says plainly how far it got.

1. **Tell**: answer, remember, remind, track, follow up.
2. **Find**: look up current facts and compare options.
3. **Prepare**: get the person one tap from done (a link, the exact steps, a payment request they approve, a drafted message), then check back.
4. **Do**: act through an official connector, only after an explicit yes. The approval step is built; the first real action (email) comes next.

The levels shape behaviour and are never named to the user. The bot leads with what is ready, names the remaining tap, states the limit once, and never says "sent", "paid" or "booked" for something it only prepared.

## Decisions

| Topic | Decision |
|---|---|
| Scope of this round | Tell, find, prepare. "Do" started on 21 Dec with the approval step. |
| Approval | A button is shown, and a typed yes also counts. Each chat app shows the choices its own way. |
| First actions | Email from the user's own Gmail, then food through Swiggy's Builders Club (built locally first, then apply for production). |
| Facts memory | The bot saves facts by itself. For health, money and other people's details it says so in a few words. |
| Lookups and privacy | City and area may go out. Anything more personal needs a question to the user each time, written by code. |
| Inputs | Text, voice notes, photos, screenshots, PDFs. |
| Documents | Stored only when the user says to save them. OTPs, card numbers, PINs and passwords are always stripped from stored text. |
| Tool catalog | Any read-only Monid tool, up to 5 cents a call and $2 a month. |
| Gaps to close | Messages to other people (draft plus WhatsApp link), notes, lists and a spending log with searchable history, keep and re-send files, read Google Calendar. |
| Users | Pilot with 3 to 5 friends, each with their own city and memory. No spend cap for friends. They join on Telegram with one-use invite codes. After the pilot: 100 to 200 users. |
| Pilot data | All pilot chats may be read to find failures. |
| Memory service | Our own DynamoDB table of keyed facts. Revisit mem0 or AgentCore Memory when one user's facts pass about 10,000 tokens. |
| Evals | Up to $15 of model spend (raised from $10 on 24 Dec). |
| Git | Commit each step; deploy when tests and evals pass. Push to GitHub only once the repo is private. |

## Guardrails that are code, not prompt

1. Secrets are stripped on arrival, before history and logs.
2. Every outgoing tool input is checked against the user's private details, however they are written (a leading 0, spaces, dashes), and secret patterns. A match stops the call and asks the user.
3. A page can be opened only if its link came from a search result, a tool result or the user. The model cannot build a web address.
4. A payment request uses only a payee the user confirmed, shows the UPI ID in full, and warns on a new or changed payee.
5. A fallback text cannot contain a link or a payee.
6. Chat text is not written to server logs.
7. Every row and event carries the user's id; one user's data never enters another's turn.
8. A real action runs only from a stored card, exactly as it was shown, at most once, within 24 hours. A tap names its card. A typed yes counts only if nothing was said after the card and the text holds nothing but a yes. "Send it", which names the act, also counts for 30 minutes after a small detour, if one card is waiting and no question or link came in between.
9. A reply that says something was sent while its card is still waiting goes back to the model. If an action breaks partway, the person is told it may or may not have happened, and it is never run again by itself.

## Build order

Each step ends with tests, an eval run, a commit and a deploy.

1. Rename to Orbit and move the data.
2. Eval harness with the real model, simulated clock and recorded tool answers. First cases come from past failures and the 99 blind requests in `evals/`. Fix the bug where a failed wake closes a repeating job.
3. Users: a profile per person (city, timezone, language), identity kept separate from the chat app.
4. Memory: keyed facts, notes, lists, a spending log, searchable history.
5. Privacy layer: the seven guardrails above, with evals that plant secrets and hostile text.
6. Inputs: photos, screenshots and PDFs; file storage and re-send.
7. Prepare outputs: drafted messages with send links, calendar links, payment requests, hand-offs with check-backs, re-pings by code.
8. Tool catalog through Monid.
9. Google Calendar, read only.

## Progress

| Step | State on 21 Dec 2026 |
|---|---|
| 1. Rename to Orbit | Done. Data moved, old resources removed. |
| 2. Evals and the repeating-job fix | Done. `evals/harness.py`, 75 cases. |
| 3. Users | Done on 21 Dec. `/invite name` makes a one-use link that works for 7 days. The hello asks for their city and says the owner can read the chat while testing. `/people` and `/remove name` manage them. |
| 4. Memory | Done. Facts (saved silently), lists with totals, history search. |
| 5. Privacy layer | Done. A detail typed in the request itself goes out without a question; one pulled from memory needs a yes. Payees: typed, saved or read off their photo; new and changed payees are flagged, and a new one they typed is saved for next time. Facts are saved only from their own texts, never on a timer turn. |
| 6. Inputs | Done. Photos, screenshots and PDFs are read; a file is kept only on request and sent back by its Telegram id. |
| 7. Prepare outputs | Done: hand-offs with check-backs, WhatsApp message links, calendar links, payment pages (`/pay/<id>`: QR code, full UPI ID, app buttons; links expire after 14 days). |
| 8. Tool catalog | Done: `find_tool` and `use_tool` run any Monid tool that reads as read-only, up to 5 cents a call and $2 a month. |
| 9. Calendar, read only | Done without a Google sign-in: they paste their calendar's secret iCal address (Google, Outlook or iCloud). It is kept in its own row, never in the chat history. |
| 10. Language | English unless they write Hindi words; a code check sends back a reply that slips into Hinglish. |
| 11. Costs and admin | Every paid call goes into a COST ledger by day, service and person. `/admin` (password in SSM) shows month to date, AWS from Cost Explorer, OpenRouter and Monid balances, and stuck queues. |
| 12. Approval step | Built on 21 Dec with a pretend email tool in tests and evals. Only `/test` is live; no real action is connected. |
| 13. Hosting | Terraform state in a private, versioned, encrypted S3 bucket with a lock file. |
| 14. Email replies | Built on 24 Dec, then reworked the same day after evals, a live run and an independent review. `/gmail` stays send-only; `/replies` also asks to read their mail. Every email sent leaves a row with its conversation's id; with reading allowed that conversation is opened for 14 days and a reply is passed on by a turn that has no tools. Emails from the two weeks before are picked up. Tried on the owner's mailbox on 25 Dec: Google granted reading to the unverified app, both emails sent the day before were found and their conversations read. No reply has come yet, so passing on a real reply is still untried. Google's rule for AI tools from 1 Feb 2027 is in the README. |
| 15. Swiggy cart, local only | Built on 25 Dec: sign-in, search, menus and the cart, for the local chat. No ordering code, and the live bot doesn't load it. Tested on a pretend Swiggy only; the first sign-in on a real account is the owner's to do. |

Latest eval run (24 Dec): Sonnet 12/12 on the email and reply cases and 4/4 on the two added last; Haiku 13/15 on the five reply cases, both misses being checks that were then corrected (6/6 after). On Haiku about one "sent" confirmation in thirteen carries stray bracketed text; not fixed. Unit tests: see the last commit. Live against AWS on 24 Dec: the clock closed a test watch that had run out without deleting it, pushed one that fails at Google back 15 minutes, and a test reply came out as one text. Earlier (22 Dec): Haiku 72/75 on all cases; live smoke runs 8/8 (round) and 7/7 (people and approvals). Eval spend so far is in `evals/out/ledger.txt`. Live on 24 Dec: the owner connected Gmail and a real email went out through a card and a tap.

## Known limits

- In India no payment rail lets a personal agent debit an account unattended.
- UPI apps often refuse a payment link to a personal UPI ID (GPay, PhonePe, Paytm, BHIM in 2025-26 tests), so the pay page leads with a QR code and the UPI ID to copy; NPCI ended person-to-person collect requests on 1 Oct 2025.
- A Google Workspace admin can switch off the secret iCal address; then the calendar can't be read without a Google sign-in.
- Zomato's connector is closed to third-party agents; Swiggy's is open with a sandbox.
- In India, WhatsApp's terms don't allow a general-purpose AI assistant on its business API, and only approved templates can be sent more than 24 hours after someone's last message (checked 21 Dec). WhatsApp and an Android app wait until the Telegram pilot is done.
- A timed email ("at 9 tomorrow, email aman") asks for the yes at 9, not when it's requested. Build approval in advance together with the Gmail step; also sign emails with the person's name and add no plans they didn't mention.
- The model cap ($8 a month) is shared, so friends' use brings everyone to the small model sooner.
- The bot can't see other people's replies, except to an email it sent when they allowed that. Phone calls are built (`orbit/calls.py`) but not yet tried on a real phone.
