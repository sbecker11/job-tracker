# Requirements — recruiting pipeline & Pending Actions

**Read this before changing behavior anywhere in `job-tracker/`.** It states
what the system must do, in numbered rules. Code that disagrees with a rule is
a bug, unless the rule is marked **DECIDE** — then Shawn decides and this file
is updated first.

- **Candidate facts** (experience, dealbreakers, house rules, comp floor,
  package craft) live only in `~/CLAUDE.md`. Rules here cite its sections;
  never copy profile facts into this file.
- **Mail routing** is owned by `comms-migration/`; **scheduling / HALT** by
  `recruiting-automation/`. Section 2 lists only what job-tracker depends on.
- Surveyed from the code on 2026-10-22. File references name the file and
  function, not line numbers (lines drift).

## How to use this file (any agent)

1. Find the rule IDs for the area you're touching. If none covers your change,
   add one in the same PR.
2. Every rule names what **enforces** it:
   `test:` a pytest file · `check:` a card-check id (`card_audit.py`, runs after
   every regenerate) · `—` nothing yet.
3. Status marks: **OK** enforced and true today · **GAP** true but unenforced ·
   **BROKEN** code violates it today (see §13) · **DECIDE** conflicting
   behavior; needs Shawn's call (see §14).
4. A behavior change = edit the rule → add/adjust the test or check → change
   code. A bug fix = add the missing test/check so it can't come back.
5. Each decision is computed in **one** place (§12). Don't add a second copy;
   call the owner.

---

## 1. Glossary

| Term | Meaning |
|---|---|
| **Lead** | One job opportunity — `job_leads` row, key `company::title` (lowercased). |
| **Contact** | A person or inbox tied to a lead — `job_contacts`. |
| **Conversation** | One logged message on a lead — `job_conversations` (inbound / outbound / other). |
| **Unmatched message** | Mail not yet tied to a lead — `unmatched_messages`. |
| **Stub lead** | Placeholder lead ("End-client TBD via <name>", "Role TBD") created so a conversation has a home. |
| **Card** | One row on the Pending Actions page. |
| **Stage** | Card column: Clarify → Send résumé → Wait → Decide/apply. |
| **Channel** | How a conversation travels: `linkedin`, `email`, `sms`, `other`. |
| **Relay** | An address that isn't a person: LinkedIn notification/reply relays, job-board senders, no-reply, role mailboxes (careers@, hr@…). |
| **Thread link** | `https://www.linkedin.com/messaging/thread/<id>/` for a LinkedIn conversation. |
| **Send route** | A button that gets a message to the recruiter (Gmail compose, LinkedIn thread, text…). |
| **Turn** | Whose move it is. `awaiting_response_since` set = waiting on them. |

---

## 2. System shape and external contracts

| ID | Rule | Enforced | Status |
|---|---|---|---|
| SYS-1 | Hourly cycle (`recruiting-automation/run_cycle.sh`) runs, in order: classify → Gmail triage → scan sent+received → Spexture IMAP → iCloud IMAP → promote unmatched (LLM) → auto-skip → LLM review sweep → resync labels → render Pending Actions → render contacts. | test: `recruiting-automation/tests/test_schedule_rules.bats` | OK |
| SYS-2 | A 3-minute fast tick (`scripts/comms_fast_cycle.py`) runs the same intake steps with no package generation: job-tracker steps run `--offline --no-generate` (no LLM), and Pending Actions re-renders with `--no-rescore`. Its first step, comms-migration's classifier, may call the LLM for a brand-new sender (verdict cached per sender). | test: `test_schedule_rules.py` | OK |
| SYS-3 | Every scheduled writer to `var/leads.db` holds `var/comms_fast.lock` (`with_db_lock.py` / `db_lock`). Scripts called by a lock holder never take the lock themselves. The page's helper apps (decline-lead, set-lead-status, RecordReply, refresh-pending) write without the lock: their writes are single short transactions covered by WAL + a 30 s busy timeout, so a click never waits out an hourly step. (Decided 2026-10-22.) A by-hand `scripts/import_linkedin_export.py --write` (LOG-6) is a whole run of its own and holds the lock. | test: `test_schedule_rules.py`, `test_linkedin_export.py`, `recruiting-automation/tests/test_schedule_rules.bats` | OK |
| SYS-4 | Any hourly step failing or timing out (1800 s) writes `state/HALT` and stops the schedule; exit 75 (lock busy) retries once after 60 s. Gmail quota/network errors defer, never HALT. HALT means stopped on purpose; agents don't remove it. | test: `recruiting-automation/tests/test_schedule_rules.bats`, `recruiting-automation/tests/test_cycle_safety.bats`; deferral: comms-migration `test_run.py`, `test_triage_recruiter_inbox.py` | OK |
| SYS-5 | HALT stops the hourly cycle only; the 3-minute intake tick keeps running, and a login (`ensure_running.sh`) restarts the schedule. (Decided 2026-10-22.) | test: `recruiting-automation/tests/test_schedule_rules.bats`, `recruiting-automation/tests/test_ensure_running.bats` | OK |
| SYS-6 | job-tracker reads Gmail `label:Category/recruiter_job` (set by comms-migration) minus its own `JobTracker/*` labels, LinkedIn replies by sender (`hit-reply@` / `inmail-hit-reply@linkedin.com`, which comms-migration files under `Category/social`), plus the Spexture and iCloud IMAP mailboxes. comms-migration never touches `leads.db`. | test: `test_schedule_rules.py` | OK |

---

## 3. Intake: direction, channel, identity

| ID | Rule | Enforced | Status |
|---|---|---|---|
| ING-1 | **Direction comes from the message, not the code path.** A reply or new message from one of Shawn's own addresses (`store.OWN_ADDRESSES`: `*@spexture.com`, `shawnbecker.recruiting@gmail.com`, `scbboston@gmail.com`, `sbecker@alum.mit.edu`) is outbound — logged by the Gmail Sent scan — and is never triaged as inbound. A forward from one of them takes its company from the forwarded sender, not Shawn's domain. | test: `test_own_address.py`, `test_extract.py` | OK (2026-10-22; `alum.mit.edu` added 2026-11-09) |
| ING-1b | **Forwards are input, not replies.** Mail Shawn forwards to himself (`Fwd:` / `FW:`) is triaged on the forwarded content as a new item; it never matches a lead by his own address. | test: `test_own_address.py` | OK (2026-10-22) |
| ING-2 | **One message, one conversation row.** The same message seen via Gmail and IMAP, or by two scripts, is logged once. Every intake path uses `store.is_communication_seen` (checks processed, conversations and unmatched) before logging, and `add_job_conversation` refuses a second inbound copy on the same lead (`store.find_duplicate_inbound`: same id, or same subject within 3 h with a ≥ 85 % similar body). | check: `duplicate_inbound`; test: `test_duplicate_inbound.py` | OK for new mail (2026-10-22); older copies cleaned on every lead with a live card (48 copies on 23 leads); older leads without cards still have some |
| ING-3 | **Channel is set at intake** from the sender: any `linkedin.com` sender or LinkedIn thread link → `linkedin`; call/phone/text logs → `sms`; else `email`. Later stages read the stored channel; they don't re-derive it. | check: `email_on_linkedin` | **BROKEN** — intake always writes `email`; LinkedIn is inferred later in ~7 places |
| ING-4 | Message ids: Gmail hex id; IMAP `imap:<Message-Id>` (or `imap-uid:<folder>:<uid>`); synthetic `status-sent:`, `package-sent:`, `dismissed:`, `reply-recorded:`, `inferred-reply:<notice id>` (TURN-6), `paste:<sha256>`, and `linkedin-export:<sha256>` for a message read from LinkedIn's data export (LOG-6). That hash covers the conversation id, the send time, the sender and the text, so the same message in a later export gets the same id. | test: `test_imap_reader.py`, `test_paste_linkedin.py`, `test_linkedin_export.py` | OK |
| ING-5 | `occurred_at` is the message's own send time (Date header), not the scan time. | — | **BROKEN** — scan time is used |
| ING-6 | Shawn's own addresses are never saved as a contact (`add_job_contact` returns None) and never match a lead (`find_job_by_contact_email`). | test: `test_own_address.py` | OK (2026-10-22; older own-address contacts cleaned the same day) |
| ING-7 | Unmatched copies of one conversation collapse: same LinkedIn thread id, or same sender + normalized subject within 3 h. A copy of an already-resolved/dismissed message inherits that outcome. | test: `test_unmatched_dedupe.py` | OK |
| ING-8 | A pasted LinkedIn thread (`scripts/paste_linkedin_lead.py` → `POST /api/linkedin-lead` on the local Pending Actions API) becomes one inbound conversation with channel `linkedin` on a `linkedin_message` lead. One LLM call reads the paste for the recruiter, the end client, the role, and the recruiter's own messages with the LinkedIn chrome removed. A firm the recruiter says they are from, or a product named inside the role, is not stored as the hiring company. The free Position/agency and sender-line checks fill any field that call leaves blank, and they are the whole read when the call fails. The stored body is that cleaned message when the model returns one, otherwise the paste; a messaging URL from the paste is kept on the body so it is the lead's thread. The same paste, or the same thread URL already on one lead, is not inserted again. A Gmail notification of that same pitch already in the database is the same lead, whichever row was stored first. When the read finds a recruiter or a thread URL but no end client or role, the lead is `End-client TBD via <name>` / `Role TBD`. A paste with none of those is refused. After a new or attached row, Pending Actions is regenerated. | test: `test_paste_linkedin.py` | OK (2026-10-24) |

## 4. Matching messages to leads

| ID | Rule | Enforced | Status |
|---|---|---|---|
| MAT-1 | Match order: (1) same thread id, (1b) same LinkedIn thread link held by exactly one lead, (2) the other party's email is a contact on the lead, (2b) same recruiter and a shared stretch of the pitch that includes the role, with exactly one live lead (`same_pitch`; a shared greeting is not enough). The later copy is kept so both thread histories can be written, and it does not count as another contact. A messaging link it carries is written onto that lead, (3) company + title fuzzy match ≥ 0.92 (0.75–0.92 = ambiguous, stays unmatched), (4) LLM extraction (hourly only). The same pairing is applied to leads and parked mail already stored (`link_historic_same_pitches`, also the first step of `scan_communications`). A pasted lead is the one kept. Both the LinkedIn thread and the email thread are written under that lead's `<Company>/<Title>/communications/` folder. | test: `test_communications.py`, `test_unmatched_dedupe.py`, `test_pitch_match.py` | OK |
| MAT-2 | Relay addresses never match by email (tier 2). One canonical relay list lives in `store.GENERIC_RELAY_ADDRESSES`; `@reply.linkedin.com` matches only via a contact's `linkedin_reply_to`. An address on ≥ 3 leads is a broadcaster and doesn't match. Shared platform domains (`ashbyhq.com`, `greenhouse-mail.io`, `linkedin.com`, the job boards) never match, even on one lead; a company's own no-reply sender still does. | test: `test_communications.py`, `test_linkedin_reply_to.py`, `test_platform_sender_match.py` | OK (but the list is copied in 3 files — §12) |
| MAT-3 | When a message on an agency/TBD lead names exactly one other live lead's company and title, it belongs to that lead. | — | GAP |
| MAT-4 | Gmail and IMAP copies of the same thread must resolve to the same lead (thread ids differ across mailboxes, so match by Message-Id / References too). | test: `test_cross_mailbox_thread.py` | OK — 2026-10-22: both readers keep Message-Id, References and In-Reply-To; conversations store the Message-Id; `comms_match` tier `message_id_ref` runs right after the thread-id tier and only links when every hit is one lead. The same email from the other mailbox is also caught as a duplicate by Message-Id. Gmail rows logged before today have no stored Message-Id, so only IMAP-first threads match backward |
| MAT-5 | Unmatched inbound goes to `unmatched_messages` (Gmail label `JobTracker/NeedsFollowup`). Unmatched outbound is logged once it can be matched later, not dropped. | test: `test_communications.py` | OK — 2026-10-22: unmatched outbound isn't marked seen, so each run retries it until it matches or ages out of the 14-day `--newer-than` window |
| MAT-6 | A reply Shawn records for an unmatched message (`record-unmatched-reply`) creates or reuses a stub lead, resolves every copy, logs the reply outbound and starts the wait clock. | test: `test_record_unmatched_reply.py` | OK |
| MAT-7 | **Matching an exported LinkedIn conversation to a lead** (LOG-6). Tried in order, and the first step that names any lead decides: (1) the export's conversation id is the id in a LinkedIn thread link already stored on a lead (the same holders MAT-1 (1b) reads); (2) the other person's profile link (`linkedin.com/in/<name>`) is saved on a lead's contact; (3) the other person's name, two words or more, is the name of a contact on a lead. Names are compared without case, accents, punctuation or a trailing ", PhD". Deleted leads, the `company` contact and removed contacts never count, and a lead marked a duplicate of another candidate is dropped. One lead left is a match. More than one is ambiguous and none is unmatched: both are reported and skipped, and the importer never creates a lead or a contact. A group conversation matches by thread link only. | `linkedin_export.match_conversation_to_lead`; test: `test_linkedin_export.py` | OK (2026-12-06). Not yet checked against a real export: that its conversation id is the id LinkedIn puts in thread links. On an in-memory copy of the database, one made-up conversation per stored thread id matched 79 of 84; the other 5 ids sit on two live leads each |

## 5. Contacts

| ID | Rule | Enforced | Status |
|---|---|---|---|
| CON-1 | A contact's **name** is a person's name — never an email address or relay. When the lead has none, take it from the signature or the LinkedIn sender block (including the InMail "Name, PhD / headline / profile link" layout). | check: `email_as_name`, `nameless_greeting`; test: `test_contact_fields.py`, `test_qualifying_reply.py` | OK (2026-10-22; `store.clean_contact_fields`, `name_from_email` for first.last addresses, never guessed otherwise) |
| CON-2 | A contact's **email** is a real, person-reachable address: not a relay, role mailbox, job board, Shawn's own, or a URL. A `@reply.linkedin.com` address goes to `linkedin_reply_to`, never `email`. | check: `bad_email`; test: `test_contact_fields.py` | OK (2026-10-22; one rule, `store.is_person_email`, used by the page builder and the card check; LinkedIn links typed as email move to `linkedin_url`) |
| CON-3 | Phones keep their label. A number labelled office / main / desk / fax is callable but not textable. | test: `test_reply_plan.py`; check: `text_to_office_line` | OK — 2026-10-22: the reply plan offers Call, not Text, for an office-labelled number |
| CON-4 | Contacts dedupe within a lead by email, then `linkedin_reply_to`, then name; a repeat only fills missing fields. | test: `test_store.py` | OK |
| CON-5 | One contact-building function is used by every intake path (signature parse, Reply-To, relay filtering). | test: `test_contact_intake.py` | OK — 2026-10-22: `pipeline/contact_intake.record_message_contact` is used by Gmail triage, IMAP triage and the communications scan, including the new-lead path, which used to save the raw From address (relay senders included). A digest that names several roles skips the signature |
| CON-6 | "The recruiter" for a lead is chosen one way everywhere: role `recruiter` first, then the most recently active human contact. | test: `test_recruiter_pick.py` | OK — 2026-10-22: `store.recruiter_contacts` (and `RECRUITER_ORDER_SQL` for the batched archived list) is the only order; the clarify card, Send to fallback, LinkedIn profile, thread link, archived rows, first-touch drafts and Find mail all use it. A stored recruiter name now wins over a name guessed from a draft |

## 6. Turn tracking (whose move)

| ID | Rule | Enforced | Status |
|---|---|---|---|
| TURN-1 | Outbound sets `awaiting_response_since` to its time; inbound from the other party clears it; `other` leaves it. Explicit overrides allowed (e.g. voicemail left). | test: `test_store.py`, `test_log_contact.py` | OK |
| TURN-2 | Automated mail (digests, auto-acks, job alerts) never counts as the recruiter replying. | test: `test_pending_workflow.py` (digest) | OK |
| TURN-3 | Timestamps are compared as parsed datetimes, never as strings. | test: `test_timestamp_order.py` | OK (2026-10-22; 27 stored rows use `-06:00`, which sorted wrong as strings). SQL `ORDER BY` for display is unchanged. |
| TURN-6 | A LinkedIn "Message replied: …" notice means the recruiter answered a message Shawn sent, and LinkedIn never emails Shawn's own sent messages. If no outbound row comes after their previous message, log an inferred outbound reply (no text, message id `inferred-reply:<id>`) one minute before the notice, so Shawn doesn't have to click Reply sent or paste the thread. Back-to-back notices infer only one reply. When the export importer later brings in the real reply, the inferred row is removed, so the turn has one outbound message (LOG-6). | `store._log_inferred_linkedin_reply`; test: `test_inferred_linkedin_reply.py`, `test_linkedin_export.py` | OK (2026-10-22; new mail only. `scripts/backfill_inferred_replies.py` dry run found 14 older notices, all on skipped/unavailable leads, so none were backfilled) |

## 7. Evaluation (scoring and review)

Profile inputs: dealbreakers `~/CLAUDE.md` §3, framework §11, comp floor §2.
Machine copy: `config/framework.yaml` (kept in sync by `verify_framework_sync`).

| ID | Rule | Enforced | Status |
|---|---|---|---|
| EVAL-1 | Rule-based score: dealbreaker sweep (load-bearing = hits in hard-requirement text ≥ `min_hits`; "nice to have" sections don't count), then match % = matched skill weight / recognized JD weight; < 5 recognized weight → 0 %. | test: `test_scorer.py` | OK |
| EVAL-2 | Verdict bands come only from `framework.yaml` (pursue ≥ 50, review ≥ 25). No code default may differ. | — | OK (2026-10-22; fallbacks now 50/25) |
| EVAL-3 | The LLM review gate (match ≥ 70 %, `thresholds.llm_review_min_pct`) is read from `framework.yaml` in one place. | test: `test_scorer.py` | OK (value duplicated in 4 files — §12) |
| EVAL-4 | A rule-based "pursue" (50–69 %, below the LLM gate) may move a lead to `pursued` without an LLM review. (Decided 2026-10-22.) | — | GAP |
| EVAL-5 | Dealbreaker keywords must not misfire: "1099 only" is not C2C (§3 allows 1099 direct); "go" as English isn't Go; `java` doesn't match JavaScript; each vocabulary term is counted once. | test: `test_scorer.py` (`test_eval5_keywords_do_not_misfire`) | OK (2026-10-22; Go matches only capitalised "Go", not "Go-To-Market"/"Go through"; `\bjava\b`; duplicate `ansible` removed; the scorer counts a term once) |
| EVAL-6 | US-citizen / no-sponsorship JD requirements are a clean ✅ in every evaluation (§2, §3). | test: `test_no_llm_review.py` | OK |
| EVAL-7 | LLM evaluation returns a verdict in {pursue, review, pass}; anything else is rejected and retried, not defaulted. | test: `test_llm_apply.py` | OK (2026-10-22; one retry, then `LLMApplyError`) |
| EVAL-8 | Unresolvable JD (gated link / thin snippet) → `match_pct = 0`, verdict `REVIEW NEEDED` (§12). | test: `test_llm_apply.py` | OK |
| EVAL-9 | A rejection from the same company+role within 90 days forces `pass` in every evaluation path, including the LLM sweep. | tests: `test_triage.py`, `test_process_awaiting_llm_review.py` | OK (2026-10-22; the sweep skips the lead with a note before any LLM call) |
| EVAL-10 | Cost reporting uses current model prices. | — | OK (2026-10-22). Anthropic made $2/$10 Sonnet 5's standard price, so the numbers were right; the stale comment is fixed and there is now one price table (`llm_extract`). |
| EVAL-11 | Every LLM call (job-tracker and comms-migration, either provider) appends one line to `<workspace>/var/llm-calls.jsonl`; `spend_report` totals it per month and source so it can be checked against Anthropic's bills (`~/CLAUDE.md` §14). (Added 2026-10-22.) | tests: `test_llm_call_log.py`, comms `test_llm_classify.py` | OK |
| EVAL-12 | Onsite-only (§3) also covers the vendor-pitch form `Location: <city, state> - Onsite` / `(Onsite)`. A Utah location (Lehi, Salt Lake, Provo, Orem, Draper, Sandy, American Fork, Pleasant Grove, South Jordan, UT/Utah) is not a hit, and neither is `Onsite/Remote` or `Onsite/Hybrid`. (Added 2026-10-22 after a Diverse Lynx "Milford, OH OR Santa Clara, CA - Onsite" pitch ranked #1 in Today.) | `framework.yaml` `onsite_only`; test: `test_pitch_dealbreaker.py` | OK — 2026-10-22; against stored JDs the new pattern hits 5 leads, all real out-of-state onsite roles, all already skipped. GAP: the JD sweep (`scorer._split_hard_soft`) treats a short line like `Location: Austin, TX (Onsite)` as a heading and skips it; the pitch check reads raw text, so only scoring is affected |
| EVAL-13 | **Required-skills extraction.** Every wheelhouse lead (target-role title per `~/CLAUDE.md` §2, no load-bearing §3 dealbreaker, JD over 400 chars, any status except deleted) gets one profile-free LLM pass over its JD plus its newest inbound messages. Each skill is stored in `lead_skills` (canonical name, category, required/preferred, years, JD-or-message source, short quote), and `RequiredSkills.docx` goes in the lead's package folder, which is created if missing. A lead is re-run only when its JD or messages change (input hash). Fewer than 3 skills means "not a real JD" (application receipts, job-board digests): no document, and the lead is left out of the analysis. The hourly cycle runs it with a $1 cap. (Added 2026-10-24.) | `pipeline/required_skills.py`, `scripts/extract_required_skills.py`; test: `test_required_skills.py` | OK (2026-10-24; backfill: 647 leads, 460 real JDs, $14.21) |
| EVAL-14 | **Global skills analysis.** `scripts/analyze_skills.py` folds name variants onto standard names (cached in `var/skills/skill_map.json`), then marks each standard skill against `~/CLAUDE.md` §6–§9 as met by client work, met by portfolio only, partly met, or gap, with the evidence and a "how to close it" note (cached in `var/skills/skill_match.json`; only new names are sent). It writes `var/skills-analysis.html` (dark by default) and a copy at `~/Desktop/Resumes/2026/Skills_Analysis.html`. The page and caches quote the profile, so they stay out of git. | `pipeline/skills_analysis.py`; test: `test_skills_analysis.py` | OK (2026-10-24) |
| EVAL-15 | **LLM provider and daily call cap.** `RECRUITING_LLM_PROVIDER` picks the service for every LLM step in job-tracker and comms-migration: `anthropic` (the default; Claude Haiku 4.5 for extraction and classification, Claude Sonnet 5 for JD review, packages and reply drafts) or `cursor` (Grok through a Cursor plan). Before each call, `RECRUITING_LLM_DAILY_CALL_CAP` (default 400; 0 turns it off) is checked against the last 24 hours of `var/llm-calls.jsonl`, counting both repos; at the cap the call is not sent and the step fails the way it does without a key. `llm_provider` owns the provider, the default models and the cap. (Added 2026-12-05; replaces the Grok-only path of 2026-11-19.) | `pipeline/llm_provider.py`; tests: `test_llm_provider.py`, comms `test_llm_classify.py` | OK (2026-12-05) |

## 8. Lead lifecycle

Statuses (`pipeline/models.py` `LEAD_STAGES`): forward path `new → pursued →
package_generated → applied → following_up → interviewing → offered → accepted
→ started`; off-ramps `skipped`, `rejected`, `deleted`, `unavailable`, `hired`;
`reopened`.

| ID | Rule | Enforced | Status |
|---|---|---|---|
| LIFE-1 | Automatic moves only go forward and never leave an off-ramp; manual moves (`set-lead-status`) may go anywhere and are noted. | test: `test_store.py`, `test_set_lead_status.py` | OK |
| LIFE-2 | Auto-skip `new`/`pursued` leads whose last communication is > 21 days old, or that require Eastern time/hours (§3). Each skip writes a reason note. | test: `test_auto_skip_leads.py` | OK |
| LIFE-3 | Declining sets `skipped` with a reason from `DECLINE_REASONS`, logs the letter (if sent) outbound, and stops the wait clock. A later recruiter reply that changes the declined term resurfaces the lead. | test: `test_decline.py` | OK |
| LIFE-4 | Application-received → `applied`; interview invite → `interviewing`; rejection → `rejected` (recorded from any status). Off-ramp and `reopened` leads never auto-advance. | test: `test_post_application.py` | OK |
| LIFE-5 | Generating a package on a lead moves it to `package_generated` — or the tool refuses/warns when the lead is skipped. | test: `test_apply_package_status.py` | OK — `--force` moves an off-ramp lead with a note; without it the tool warns (2026-10-22) |
| LIFE-6 | Every status value used anywhere is in `LEAD_STAGES`. | test: `test_lead_stage_values.py` (SQL status literals) | OK (2026-10-22; removed `duplicate` ×2 and `withdrawn`) |
| LIFE-7 | `scan_rejection_backlog` imports and runs. | test: `test_cli_imports.py` | OK (2026-10-22) |
| LIFE-8 | **A personal recruiter message keeps a pass lead open.** When a "pass" verdict would move a lead to `skipped` (Gmail triage, IMAP triage, the LLM review sweep), the lead keeps its status and gets a note instead if it has an unanswered personal recruiter message. Personal means all of: the lead has a human recruiter on file; the message is inbound and is not a digest, an auto-acknowledgement, a hand-entered `status:` note, or mail from a job-alert or no-reply sender; and the message came by LinkedIn, call or text, or the lead is marked direct recruiter outreach, or the lead's source label is a personal one (`linkedin_message`, `linkedin-inmail`, `linkedin`, `call`, `sms`, `email`, `pasted_message`, `personal_hub:…`). Unanswered means no outbound message is newer. The job-board labels (`single-jd`, `multi-jd-in-body`, `link-only-digest`) and `manual` are not personal by themselves, so a recruiter's first email that triage files as `single-jd` is still skipped on pass. The rejection cooldown (EVAL-9), the auto-skips (LIFE-2) and declines (LIFE-3) skip as before. (Added 2026-12-05: every interview so far began with a person writing to Shawn, and the match score did not predict them.) | `pending_workflow.unanswered_personal_message`, `skip_on_pass_verdict`; tests: `test_pending_workflow.py`, `test_process_awaiting_llm_review.py`, `test_triage_recruiter_inbox.py`, `test_triage_imap_inbox.py` | OK (2026-12-05). Read-only check of the database: 46 leads match, one of them on a job-board label (a real message on a lead marked direct recruiter outreach); the looser "human inbound" rule matches 1,987 job-board leads |

## 9. Packages

Craft and naming: `~/CLAUDE.md` §4, §5, §10, §12.

| ID | Rule | Enforced | Status |
|---|---|---|---|
| PKG-1 | Every artifact lives in `~/Desktop/Resumes/2026/<Company>/<Role>/`; résumé and cover letter are generated only on an LLM *pursue* (or explicit force). | test: `test_llm_apply.py` | OK |
| PKG-2 | Post-generation safety: banned terms, work-authorization language and compensation figures are checked in **both** résumé and cover letter, and catch common phrasings ("$120,000 per year", "$75 an hour", "$80 hourly"). | test: `test_llm_apply.py` | OK (2026-10-22; both documents checked; no false hits on the 51 existing packages) |
| PKG-3 | Every résumé entry has a `role_note` title; no degree/cert years. | — | GAP |
| PKG-4 | New cover letters are named `Shawn_Becker_Cover_Letter_<Company>_<Role>.docx` (`~/CLAUDE.md` §12); existing files are not renamed. (Decided 2026-10-22.) | test: `test_llm_apply.py` | OK (2026-10-22) |

## 10. Pending Actions cards

### 10a. What appears, where

| ID | Rule | Enforced | Status |
|---|---|---|---|
| CARD-1 | Each lead or unmatched conversation appears as **one** card, in exactly one stage. The backend guarantees it (not the page's de-duplication). | tests: `test_pending_workflow.py`; card check `two_stages` | OK (2026-10-22). Precedence: Clarify > Send résumé > Wait > Decide/apply. Fixed 3 doubled leads (Intentsify, Artech, Data ML Engineer). |
| CARD-2 | **Clarify** = it's Shawn's turn to reply to a human: unanswered human inbound on a lead or unmatched message, ≤ 14 days old for first-touch pitches, ≤ 30 days for replies on live threads. | test: `test_pending_workflow.py` | OK |
| CARD-3 | **Send résumé** = résumé + cover are on disk and a person asked for the résumé (or is the direct recruiter). A Mark package sent logged after the latest résumé ask moves the lead to Wait; a newer ask brings it back. | test: `test_pending_workflow.py` | OK |
| CARD-4 | **Wait** = waiting on them (`awaiting_response_since` set); follow-up becomes due at `wait_followup_days` (7). | test: `test_pending_workflow.py` | OK |
| CARD-5 | **Decide/apply** = scored leads needing Shawn's verdict or an ATS application. | test: `test_render_pending_actions.py` | OK |
| CARD-6 | Age limits, deliberately different (decided 2026-10-22): first-touch Clarify cards drop after 14 days; leads auto-skip after 21 quiet days (LIFE-2); replies on live threads stay in Clarify up to 30 days; leads with no wait clock count as probably dead after 30 quiet days, waiting leads after 45. All five live in `config/framework.yaml`. | — | GAP — values are code constants today |
| CARD-7 | One "today" order across stages (`annotate_today_order`), ranked by likelihood of an interview (Shawn, 2026-11-09): (1) Interviewing or offer in play (interviewing, offered, reopened), (2) Package ready — apply directly (best match first; only when the apply link is known and the résumé and cover letter are on disk), (3) Package ready — recruiter waiting (résumé asks first), (4) Recruiter waiting for my reply, (5) Follow-up due, (6) Review fit — pursue or skip, (7) Sent — waiting on them, (8) Decline — dealbreaker in the pitch (CARD-10), (9) Probably dead. Within a tier, leads marked direct recruiter outreach (⭐ Yes) come first, then the better match. Within a tier the backend's order is final; the page doesn't re-sort. | test: `test_pending_workflow.py` | **BROKEN** — renderer and page disagree on Decide order |
| CARD-8 | `replyDue`, `unansweredDays` mean the same thing on every card: days since the oldest unanswered human inbound. | test: `test_timestamp_order.py` (`_unanswered_days`) | OK (2026-10-22). The 30-day cut-off still uses the newest unanswered message, so an old thread with a fresh reply stays visible. |
| CARD-9 | A pitch that itself states onsite-only outside Utah (EVAL-12) never gets a clarifying draft that asks about it. Its card's draft is the decline letter (`decline.pitch_dealbreaker`: reason `location`), and the card names the dealbreaker. The same letter replaces the reply draft when a later message on an existing lead newly states onsite-only; the LLM reply writer leaves that letter alone. Eastern time required stays the JD auto-skip (LIFE-2); the card keeps its clarifying or reply draft. Stack dealbreakers (Go, Django, PHP, Angular, .NET) wait for the JD review; C2C-only keeps the clarifier (DRAFT-8). | test: `test_pitch_dealbreaker.py`, `test_pending_workflow.py` | OK — 2026-10-22, unmatched email cards; 2026-11-19, Eastern time no longer writes a decline letter. GAP: a matched lead's first-touch card still relies on its score |
| CARD-10 | A dealbreaker card is not a reply owed: Today ranks it in tier 8 "Decline — dealbreaker in the pitch" (after Sent — waiting on them, before Probably dead), oldest first, never in Recruiter waiting for my reply. | test: `test_pitch_dealbreaker.py` | OK — 2026-10-22 |
| CARD-11 | An unmatched pitch has a Decline reason menu (same reasons as a lead, including "Must be remote or a short commute"). Decline closes it as a lead: a stub `<Agency or End-client TBD via recruiter>` / `<title>` with the recruiter as contact, status `skipped`, that reason stored, and the message attached, so a later message on that thread matches the skipped lead instead of opening a new card. No letter is logged unless one was sent. | `decline.decline_unmatched`; test: `test_decline.py` | OK (2026-11-17) |
| CARD-12 | Mail offering Shawn candidates for his own team (he is treated as the hiring manager) is not a pitch and gets no card. Needs two signals such as "relevant to your team", "send the profile", "N YOE", or "he's particularly strong". | `qualifying_reply.is_candidate_marketing`; test: `test_candidate_marketing.py` | OK (2026-10-22; matches only Harnham/Tim Greenwald across all stored mail) |
| CARD-13 | **Buttons follow the order of the task.** On a reply or follow-up card the first button is "① Open reply ▾" (or "Open follow-up"), ahead of History. Manage lead reads top to bottom (see CARD-14). Every editable message is followed by the same row (CARD-15); nothing to send or log sits above the message. Only one button is primary at a time. | `ContactPriorityQueue.tsx`, `ManageLeadStatus.tsx` | OK (2026-10-23) |
| CARD-14 | **Manage lead layout.** In order: Current status, then a divider; Latest received messages (up to 3, newest open) and a Sender/contact chooser, which defaults to whoever wrote last; then a divider; Take action, whose options depend on the chosen sender (no Reply for someone who never wrote); the editable message, then the CARD-15 button row; then the sent status, blank until there's an outcome. Send to details, the Sent via selector, other routes and Search for sender sit under More options. Contacts with no name, email, phone or profile (bare LinkedIn-relay rows) fold into the card's recruiter. Choosing another sender swaps the greeting and uses that sender's own route. | `pending_workflow._attach_senders`, `ManageLeadStatus.tsx`; test: `test_card_senders.py` | OK (2026-10-23; checked in the browser on the IBM card) |
| CARD-17 | A card whose newest human inbound arrived after a message Shawn sent (`theirReply`: a recruiter follow-up, or a reply after a decline) is marked **Replied to you**. Within its tier it ranks ahead of a first-touch pitch, including one marked direct recruiter outreach. Direct-recruiter order still applies among the cards that are not replies. | `pending_workflow.annotate_today_order`; test: `test_pending_workflow.py` | OK (2026-11-17) |
| CARD-15 | **One message button row, under the message, on every card** (Reply, Follow up, Decline, Send résumé, unmatched Clarify): "Copy message" (runs the quality check, then selects that reply and copies it the same way as Copy on the selection — a failed copy does not count) → "Send message" (turns on once this reply is copied, including a right-click Copy or Command+C / Control+C on the selected reply) → "Message sent?" (always shown; logs the exact text — RecordReply for unmatched LinkedIn, a Sent scan for unmatched email) → "Package sent?" only when résumé + cover are on disk and no Mark package sent came after the latest résumé ask (not on decline letters). When that package is on disk, "Show résumé & cover letter" opens Finder with those two files selected. Other routes sit below as links. | `MessageActions.tsx`, `pipeline/reveal_package.py`, `pending_workflow._attach_folder_links` | OK (2026-11-17) |
| CARD-18 | **A low-match lead with a personal message still has its Clarify card.** An open lead whose verdict is pass (the LLM's, else the rule score's) and that has an unanswered personal recruiter message (LIFE-8) gets a Clarify card even when no clarifier is missing. Every Clarify card on a pass lead is marked **Low match** (`lowMatch`), and its next-action text says "Low match: the score says pass." The CARD-6 limits apply to the message's age: 14 days when Shawn has not written on the thread, 30 days when he has. | `pending_workflow.build_clarify_queue`, `is_low_match`; test: `test_pending_workflow.py` | OK (2026-12-05) |
| CARD-19 | **A personal message on a skipped lead brings the lead back as a card.** A skipped lead that is not a duplicate and was not declined gets a Clarify card when its newest personal recruiter message (LIFE-8) arrived after `skipped_at` and is unanswered, for 30 days after that message. The card is marked **Skipped lead — new message** (`afterSkip`) and has a Reopen button, which moves the lead to Pursued. The lead stays skipped until Shawn reopens it, and the card goes away when he replies or dismisses it. Declined leads keep the LIFE-3 card. | `pending_workflow.build_clarify_queue`; test: `test_pending_workflow.py` | OK (2026-12-05). Read-only check of the database: 12 past cases, none in the last 30 days, so no card appears today |
| CARD-20 | **LinkedIn's notification footer is not shown with a message.** Every message text the page shows (card message, message history, the Conversations thread, and the message the reply form answers) has LinkedIn's footer removed: the rule above it, "This email was intended for …", "Learn why we included this", "You are receiving … emails.", the Unsubscribe, Help and Manage your job alerts links, and the copyright and trademark lines. The block is removed where it sits, quoted or not, and text after it stays. A notice from another sender that only opens with "This email was intended for" is left alone. The stored `body_text` is not changed. The communications text file uses the same stripper. | `pending_workflow.strip_linkedin_footer`, called by `clean_message_body_for_display`; test: `test_linkedin_footer.py`, `test_conversations.py`, `test_export_communications.py` | OK (2026-12-06). Read-only check of the database: the footer was in 659 stored messages and none keeps footer wording after cleaning; the cleaned text is 44% shorter on those messages. Other LinkedIn chrome (the Reply button link, "InMail: You have a new message") is still shown |

### 10b. How to reach the recruiter (send routes)

| ID | Rule | Enforced | Status |
|---|---|---|---|
| ROUTE-1 | The backend computes one **reply plan** per card: channel, recipient (name / email / phone / thread link), and ordered routes. The page renders it and never re-derives channel, recipient or LinkedIn-ness. | test: `test_reply_plan.py`, `test_pending_workflow.py`, `test_next_action_wording.py` | OK — 2026-10-22: `pipeline/reply_plan.py` attaches `replyPlan` to every card; the page's `sendRoutes` only words its routes, and the Clarify step text follows the plan's first route |
| ROUTE-2 | Route order: (1) Gmail compose to a real recruiter email, prefilled; (2) LinkedIn thread; (3) LinkedIn profile; (4) the recruiter's real email thread in Gmail; (5) company inbox, only if no recruiter owns the lead; (6) Text, mobile/unlabelled numbers only; Call for any number. | test: `test_reply_plan.py` | OK |
| ROUTE-3 | A LinkedIn conversation with no real recruiter email offers **only LinkedIn routes**. LinkedIn's notification email is never offered as a reply route (replying goes to a relay); if there's no thread link, it's offered as "Open LinkedIn notification" with instructions to use its Reply button. | check: `email_on_linkedin`, `missing_thread` | OK (fixed 2026-10-22, `7982355`) |
| ROUTE-4 | Thread links are recognised in every LinkedIn form (`/messaging/thread/`, `/comm/messaging/thread/`, with or without `www`, with tracking params) and normalised to `https://www.linkedin.com/messaging/thread/<id>/`. One extractor (`qualifying_reply.extract_linkedin_thread_url`). | test: `test_qualifying_reply.py`, `test_contact_fields.py`; check: `missing_thread` | OK (2026-10-22; `_thread_url_for_lead` uses the shared extractor and falls back to a link saved on a contact) |
| ROUTE-5 | Role mailboxes (careers@, hr@, jobs@…) and addresses quoted inside a JD are never a send route. | test: `test_set_lead_status.py`, `test_contact_fields.py`, `test_page_person_email.py` | OK — 2026-10-22: the page's `extractSenderDetails` uses `isPersonEmail`, a copy of the backend rule that the test keeps in sync |
| ROUTE-7 | Every stage picks the card's channel one way (`pending_workflow._card_channel`): a real person's email → email; otherwise a LinkedIn thread link or LinkedIn source → LinkedIn. A reply link found by searching Gmail by company + title is used only if that message names the lead's full company name; hits found by the recruiter's own name or email don't need it. | check: `email_on_linkedin`; test: `test_contact_fields.py`, `test_reply_continuity.py` | OK (2026-10-22) |
| ROUTE-6 | The **Send to** box always shows what's known (name, address/number/link, subject for email) with Copy buttons, so a missing link never blocks a manual send. | — | OK |

### 10c. Next-action text

| ID | Rule | Enforced | Status |
|---|---|---|---|
| NEXT-1 | Cards show "Current status: …" and "Manage lead (N steps):" as a numbered list: review the message → the chosen route's step → click **Message sent?** (omitted when the route sends and logs itself), then **Package sent?** when it shows. | — | OK |
| NEXT-2 | Step wording matches the actual route. Never "LinkedIn continuity copy" on an email card, never "Open LinkedIn thread" without a link. | test: `test_next_action_wording.py` | OK — fixed 2026-10-22 |

### 10d. Conversations view

Shawn reads and writes every recruiter conversation inside the page, so each
message he sends is logged as he sends it. LinkedIn has no BCC, forwarding or
personal messaging API (LOG-3), so for LinkedIn the page composes and logs,
and Shawn pastes and sends in LinkedIn himself.

| ID | Rule | Enforced | Status |
|---|---|---|---|
| CONV-1 | **One owner lists the threads.** `conversations.conversation_threads` returns one thread per non-deleted lead that has a human conversation: Shawn sent something on it, or a recruiter sent a personal message (LIFE-8, `personal_recruiter_messages`). Each thread has the lead key, company, title, status, the recruiter's name (CON-6), the reply channel (ROUTE-7), the newest message's time and direction, the unanswered flag (LIFE-8, `unanswered_personal_message`), and the number of inferred LinkedIn replies with no text (TURN-6). Its messages are every row in both directions across all channels, oldest first, compared as parsed datetimes (TURN-3). Digests and auto-acknowledgements stay out (`_human_inbound_conversations`). Mail from a job-alert or no-reply sender stays in the thread marked automated and does not count as the newest message. Call and status notes show as notes. Asked for one lead by key, it returns that lead even when nothing has been said yet. The page reads it from the local API (`GET /api/conversations`, and `?key=` for one thread with its reply plan), not from the page data, so a message logged from the page shows on the next read. | `pipeline/conversations.py`, `scripts/find_mail_api.py`; test: `test_conversations.py` | OK (2026-12-06). Read-only check of the database: 163 threads (83 LinkedIn, 76 email, 4 text), 46 unanswered. The list is 59 KB; with every message it is 1.7 MB, against 3.7 MB of page data that the page fetches every minute, which is why it is an API read. The list takes about 1.1 s |
| CONV-2 | **Conversations view.** The page has a second view beside Task priority. It lists the threads newest first with the channel badge, who wrote last and when, the lead's status, and markers for **Unanswered**, **Skipped lead** and **Reply text missing**. A text filter matches company, role, contact, status and channel, and a box shows unanswered threads only. Opening a thread shows the whole conversation, both sides, oldest to newest, each message with its time and channel. Under it is the Manage lead form (CARD-14) with the editable message and the one button row (CARD-15): Copy message, Send message, Message sent?. Message sent? logs the exact text through the logged-send path (LOG-1) with the lead's own status, so a skipped or applied lead stays as it is. The recipient and routes are the backend reply plan (ROUTE-1); a LinkedIn thread offers only LinkedIn routes (ROUTE-3), and email goes out through the prefilled Gmail compose (ROUTE-2). It works for any lead that is not deleted, card or no card. Typing in the filter also lists matching leads with no conversation yet, so Shawn can write first. A lead whose Clarify card already has a reply draft starts from that draft; any other starts from the greeting (DRAFT-1) and sign-off (DRAFT-5). | `ConversationsView.tsx`, `ConversationThread.tsx`, `lib/conversations.ts`, `conversations.thread_compose`; tests: `ConversationsView.test.tsx`, `conversations.test.ts` (`npm test`), `test_conversations.py` | OK (2026-12-06; component tests only, not checked in a browser). Read-only check: 102 of the 163 threads have no stage card today (92 of them on skipped leads). GAP: the unanswered marker is LIFE-8's, so a recruiter's email reply on a job-board lead is not marked; its row still reads "They wrote" |
| CONV-3 | **An inferred LinkedIn reply can be given its text.** A reply the pipeline only inferred (TURN-6, message id `inferred-reply:…`, no text) shows in its place in the thread as "You replied on LinkedIn; text not recorded", with a box to paste the text. Saving posts through the logged-send path (`POST /api/message-sent`, set-lead-status `--fill-reply`) and writes the text onto that same row. The row keeps its id, message id and time; no second outbound row is added; the lead's status and wait clock are left alone, because the recruiter has already answered. A row that already has text, or is not an inferred reply on that lead, is refused. | `conversations.fill_inferred_reply`, `cli/set_lead_status.py`, `pipeline/logged_send.py`; tests: `test_conversations.py`, `ConversationsView.test.tsx` | OK (2026-12-06). Read-only check: 2 threads hold an inferred reply with no text |
| CONV-4 | **The page never reads or sends on linkedin.com.** No extension, script, browser automation or unofficial API touches LinkedIn: that breaks LinkedIn's terms and puts the account at risk. The page opens the thread link in a new tab when Shawn clicks it; he pastes and sends. | — | OK (2026-12-06) |
| CONV-5 | **Should the page send email itself?** Today an email reply opens a prefilled Gmail compose and Shawn presses Send there; the Sent scan logs it (ROUTE-2, LOG-4). Sending straight from the page would save that step. It would need: permission to send as `shawn.becker@spexture.com` (the pipeline holds Gmail read and modify tokens for the recruiting inbox and reads the Spexture mailbox by IMAP, so a new `gmail.send` consent or SMTP credentials); replies threaded onto the recruiter's message (In-Reply-To and References need the recruiter's Message-Id, stored only for mail read since 2026-10-22, MAT-4); résumé and cover letter attachments for package sends; a confirm step, since a sent email cannot be taken back; the exact message logged at send time and matched to the later Sent copy (LOG-4); and no "sent" mark when the send fails. Not built. | — | **DECIDE** |

## 11. Drafts and logging what was sent

### 11a. Drafts

House rules for every message: `~/CLAUDE.md` §4, §12 (no comp figures, no
work-authorization, no availability; asking for their band is fine).

| ID | Rule | Enforced | Status |
|---|---|---|---|
| DRAFT-1 | Greeting is `Hi <first name>,` from the lead's contact name, else the signature / LinkedIn sender block. A leading title (Mr, Ms, and the like) is not the name, and a leading Md or Mohd abbreviation is skipped when another name follows. A doctorate (a leading Dr, or PhD / MD after the name) is greeted formally by family name, `Hello, Dr. <family name>.`, in first replies, follow-ups and declines alike, so "Dr. Md Mostafizur Rahman" gets "Hello, Dr. Rahman." (Shawn's choice, 2026-11-03). Never an email address; `Hi,` only when no name exists anywhere. | check: `nameless_greeting`; test: `test_qualifying_reply.py`, `test_contact_fields.py` | OK (2026-11-03) |
| DRAFT-2 | **First-touch reply** (JD-first track): "Thanks for reaching out on <date> [about the <role> role]." then only the still-open clarifiers — JD, end client, W2 or 1099-direct (not set up for C2C), remote / on-site place, rate or salary band. An explicit onsite, hybrid, or in-office line closes the remote question. | test: `test_qualifying_reply.py` | OK |
| DRAFT-3 | **Screen-first track** when the recruiter wants a résumé or call before sharing a JD: offer the generic latest résumé and a call (§12). | test: `test_qualifying_reply.py` | OK |
| DRAFT-4 | **Reply on a live thread** reads the whole conversation: no first-touch "Thanks for reaching out", and never re-asks a question the recruiter already answered (remote, engagement type, rate, end client, stack). | check: `first_touch_on_followup`, `reasks_answered`; test: `test_qualifying_reply.py` | OK (2026-10-22; `draft_qualifying_reply(followup=True, thread_replies=…)`) |
| DRAFT-5 | Every short-form message (qualifying, follow-up, decline, résumé-send) ends with `qualifying_reply.SIGNATURE`: "Best, Shawn" + `shawn.becker@spexture.com`. (Decided 2026-10-22.) Hand edits may instead close with "Best regards, Shawn Becker" + the same email (accepted 2026-10-23). | tests: `test_decline.py`, `test_set_lead_status.py` | OK (2026-10-22) |
| DRAFT-6 | Location wording in every message: "100% remote, or within ~15 minutes of Lehi". (Decided 2026-10-22; `~/CLAUDE.md` §12 updated the same day.) | `qualifying_reply._draft_screen_first_body` | OK |
| DRAFT-7 | Every draft is editable on the page before sending, and the edited text is what gets copied and logged. | — | OK (`f02ec2a`) |
| DRAFT-8 | A C2C-only mention still triggers the "not set up for C2C" clarifier. | test: `test_qualifying_reply.py` | OK (2026-10-22; a recruiter *reply* saying C2C still counts as answered) |
| DRAFT-9 | **Reply on a live thread answers the recruiter's newest message first.** A call request: "Happy to talk [with your founder] [tomorrow]. What times work on your side?" plus the phone number, with no clarifier list. A rate question or a quoted rate is compared to the floor in `framework.yaml` and answered without a figure: "The range you mentioned works for me [, and W2 is my preference]", "that rate works for me", a polite pass when below the floor, or "see the JD first" when no rate is given. Range tops count; C2C-only rates and bonuses under $30k are ignored. "Not finalized yet / exchange a few messages": keep talking, ask for the company and scope, and name the W2/1099-direct constraint. Then only the still-open gaps. If none of these is asked, the DRAFT-4 clarifier/ack stands. | `reply_intent.draft_live_thread_reply`; test: `test_reply_intent.py` | OK (2026-10-22; fixed Ed Soucie, Nalini Karan, Rajneesh Bhardwaj and Carlson Nkwain) |
| DRAFT-11 | **The AI writes every "Reply to recruiter" draft** (Shawn, 2026-11-05: templated replies re-asked answered questions and never made his case). Claude Opus reads the whole thread, the JD, any AI review, and `~/CLAUDE.md`, then writes a reply that answers the recruiter's newest message, asks to be submitted, gives 1–3 true proof points mapped to the role, names a real gap as a fast ramp-up, asks only still-unknown questions (at most 2), and offers the résumé and a call this week. Hard rules are checked after writing, and one rewrite is requested on a hit: no rate/pay/compensation talk at all, no work authorization, no banned terms, no "built/wrote" for AI-agent-written projects, no engagement described as current, no narrated assumptions, no "résumé attached" unless the recruiter asked, and towns near Lehi (Riverton, Lindon, Draper, ...) are within commuting range. A draft is cached per card and only rewritten when the thread, JD, recruiter, channel, profile, or prompt changes. The rule-based draft (DRAFT-2 to DRAFT-9) is used only when the API fails, the time budget runs out, or the rewrite still breaks a rule, and for decline cards. | `pipeline/llm_reply.py`, wired into `build_workflow_payload` and the one-card update; tests: `test_llm_reply.py`, `test_pitch_dealbreaker.py::test_full_render_has_the_llm_write_open_replies` | OK (2026-11-05) |
| DRAFT-10 | **Copy checks the message first.** Clicking **Copy reply/follow-up message** runs a quality check on the edited text against the sender's newest message. House-rule hits: a rate or dollar figure, work-authorization or availability language, banned terms. Suggestions: a missing or wrong greeting name, a missing sign-off ("Best, Shawn" or "Best regards, Shawn Becker", plus the email), leftover placeholders, over-long text, re-asking the end client / remote / W2-1099 / rate or the JD when their message already answered it, and not answering their rate, call or résumé ask. Clean text copies straight away ("Quality check passed ✓"). Otherwise the list shows **Apply fix** where a fix is mechanical, plus **Check again & copy** and **Copy anyway**. Send stays off until this reply is copied: the button, **Copy anyway**, or a copy of the selected reply (right-click Copy, Command+C, or Control+C). | `pending-actions-ui/src/lib/replyQuality.ts`; test: `replyQuality.test.ts` (`npm test`) | OK (2026-10-23) |

### 11b. Logging what was sent

| ID | Rule | Enforced | Status |
|---|---|---|---|
| LOG-1 | After sending, one click (**Message sent?**) logs the exact text as an outbound conversation with the channel actually used, and starts the wait clock. The **Sent via** selector (under More options) defaults to the route's channel and can be changed. | test: `test_set_lead_status.py` | OK |
| LOG-2 | Texts sent through SendText are logged by the helper itself; no extra click. | — | OK |
| LOG-3 | LinkedIn replies can't be seen by the pipeline (LinkedIn never emails back what Shawn sends, and has no BCC, forwarding or personal messaging API), so the page always offers a way to record them. The complete record of both sides is LinkedIn's own data export, which Shawn requests by hand (Settings → Data privacy → Get a copy of your data → Messages) and `scripts/import_linkedin_export.py` reads (LOG-6). Nothing requests the export or reads linkedin.com. | test: `test_record_unmatched_reply.py`, `test_linkedin_export.py` | OK (importer added 2026-12-06, tested on a made-up file. No real export was on disk, so the column names are unconfirmed; the first real file has not been run) |
| LOG-4 | A sent message is logged exactly once, even when the scan later sees the Gmail Sent copy (dedupe the `status-sent:` row against the real sent message). | test: `test_duplicate_outbound.py`; check: `duplicate_outbound` | OK (2026-10-22; `store.is_same_sent_message`; 13 existing copies removed) |
| LOG-5 | The page's "done" acknowledgement is recorded only after the helper confirms, not at click time. | — (page logic, `App.tsx` `recordPending`) | OK — 2026-10-22: the click shows "Confirm in RecordReply…"; the ack is saved only once regenerated data no longer shows the message reply-due, and is dropped after 10 min |
| LOG-6 | **LinkedIn export import.** `scripts/import_linkedin_export.py <zip, messages.csv or folder>` is a dry run that opens the database read-only and prints counts; `--write` writes, in one transaction. Columns are read by name (`CONVERSATION ID`, `FROM`, `TO`, `DATE`, `CONTENT` required; `CONVERSATION TITLE`, `SENDER PROFILE URL`, `RECIPIENT PROFILE URLS`, `SUBJECT`, `FOLDER`, `IS MESSAGE DRAFT` optional), and a missing required column stops the run and names it. The account owner is the one person in every conversation (`--me` overrides). Each message of a conversation matched to one lead (MAT-7) becomes a conversation with channel `linkedin`, outbound when the owner sent it, the real text, the real UTC send time, and a `linkedin-export:` id (ING-4), so the same or a later, overlapping export adds nothing. Drafts are left out. A message is not added when the lead already holds it: a row in the same direction whose text is the same, contains it (a notification email wraps the message; a paste holds the thread) or is at least 85 % similar, stamped from 2 hours before to 30 days after the real send time; one stored row stands for one message. The window is that wide because stored rows carry the scan time (ING-5): half of the stored LinkedIn notices are within 5 minutes of arrival and one in ten is over a week late. An `inferred-reply:` row (TURN-6) is removed when the export shows the reply it stood for: Shawn's last message before the notice that caused it, found by that notice's text or, failing that, its thread link. Removed rather than kept with a mark, because nothing that reads conversations treats an inferred row differently, so it would stay a second outbound for the turn. The wait clock (TURN-1) moves only when the newest message on the lead, compared as datetimes (TURN-3), is one the run adds: outbound sets it, inbound clears it. | `pipeline/linkedin_export.py` (`plan_import`, `apply_plan`), `cli/import_linkedin_export.py`; test: `test_linkedin_export.py` | OK (2026-12-06; see LOG-3 for what is unconfirmed). GAP: a stored row that turns out to be an exported message keeps its scan-time stamp |

## 12. One owner per decision

Today the same decision is computed in several places, and the copies have
drifted — the root cause of most repeat bugs. Target owners:

| Decision | Owner (single source) | Current extra copies to remove |
|---|---|---|
| Channel of a conversation | intake (ING-3), stored on `job_conversations` | `_channel_from_addresses` ×7 call sites, `_next_action_clarify`, UI `messageTarget`, `links.ts`, `card_audit` |
| Who "the recruiter" is | one store function (CON-6) | none — done 2026-10-22 (`store.recruiter_contacts`) |
| Is an address usable / a relay | one module (CON-2) | `_is_system_email`, `_usable_email`, `_NO_REPLY_RE`, UI `OWN_EMAIL_RE`/`SYSTEM_EMAIL_RE`, `card_audit._BOARD_RE`, LinkedIn sender sets ×3 |
| Reply plan / send routes | backend (ROUTE-1) | UI `sendRoutes`, `messageTarget`, `mailtoUrl`, `linkedinNotice` ×2 |
| Thread-link extraction | `extract_linkedin_thread_url` (ROUTE-4) | `_thread_url_for_lead`, `card_audit._LI_THREAD_RE` |
| Thresholds (14/21/30/45 days, 70 %, 50/25 %) | `config/framework.yaml` | constants in renderer, workflow, CLIs |
| Stub-lead first-touch scan | one builder | renderer `_build_linkedin_reply_queue` + workflow Source C |
| Reply panel on the page | `ManageLeadStatus` | the older steps panel in `ContactPriorityQueue`; unused `ClarifyQueue.tsx` |
| Lead status list | `LEAD_STAGES` | hard-coded list in `ManageLeadStatus.tsx` |
| Unanswered personal recruiter message (LIFE-8) | `pending_workflow.unanswered_personal_message`; which messages are personal: `personal_recruiter_messages` | none; `_human_inbound_conversations` is the looser "not a digest" test and is not a substitute |
| Which lead an exported LinkedIn conversation belongs to (MAT-7) | `linkedin_export.match_conversation_to_lead` | none; the leads holding a thread link come from `store.linkedin_thread_holders`, which `find_job_by_linkedin_thread` (MAT-1 1b) also reads |
| Which leads are a conversation, and what was said on them (CONV-1) | `conversations.conversation_threads` | none; `export_communications` writes the same rows to a text file and does not decide what a thread is |
| What LinkedIn's notification footer is (CARD-20) | `pending_workflow.strip_linkedin_footer` | `qualifying_reply._LINKEDIN_FOOTER_MARKERS` and `reply_continuity._FOOTER_MARKERS` cut at the footer for their own parsing; `export_communications._INTENDED_FOR_TAIL_RE` cuts other senders' "intended for" tails in the text file only |

## 13. Known violations (fix queue)

Highest impact first. Each fix ships with the test/check named in its rule.

1. ~~**ING-1 / ING-6 data cleanup**~~ — done 2026-10-22: 19 own-address contacts removed, 21 duplicate inbound copies deleted, 16 replies flipped to outbound, 74 misfiled forwards detached (not re-triaged; they were old alerts). The two "Spexture" leads were already skipped and are left as is.
2. ~~**EVAL-5**~~ — done 2026-10-22. Rescoring stored JDs under the new rules flips 14 skipped leads from pass to pursue (old misfire: English "go"); none were reopened.
3. ~~**ROUTE-1 / §12**~~ — done 2026-10-22: the page uses the backend reply plan.
4. ~~**DRAFT-4 / DRAFT-1 / CON-1 / CON-2**~~ — done 2026-10-22; the card check is clean.
5. ~~**PKG-2**~~ — done 2026-10-22.
6. ~~**CARD-1 / CARD-8 / TURN-3**~~ — done 2026-10-22.
7. ~~**LOG-5, MAT-5, NEXT-2, ROUTE-5 (page side), LIFE-5**~~ — done 2026-10-22.
8. ~~**MAT-4, CON-5, CON-6**~~ — done 2026-10-22.
9. ~~**CARD-11**~~ — done 2026-11-17. Unmatched cards have a Decline reason menu; Decline creates the stub lead and stores the reason.

## 14. Open decisions for Shawn

1. **CONV-5: should the page send email itself?** Today the page opens a
   prefilled Gmail compose and the Sent scan logs the message. CONV-5 lists
   what sending from the page would need. Not built.

Decided 2026-10-22: SYS-5, EVAL-4, CARD-6, DRAFT-5, DRAFT-6, PKG-4.

## 15. Changing this file

- Add a rule before (or with) the code that implements it; give it the next
  free ID in its area. Never reuse a retired ID — mark it **RETIRED** instead.
- When a **BROKEN** rule is fixed, set it to **OK** and name the test/check.
- When Shawn decides a **DECIDE** item, write the decision into the rule and
  remove it from §14.
- Candidate-profile changes go to `~/CLAUDE.md`, not here.
- [`requirements.html`](requirements.html) is a read-only, searchable view of the rules,
  generated by `scripts/render_requirements.py`. Don't edit it. The
  pre-commit hook (`.githooks/pre-commit`; enable once per clone with
  `git config core.hooksPath .githooks`) regenerates it whenever this file is
  committed, and `test_requirements_html.py` fails if the two drift.
