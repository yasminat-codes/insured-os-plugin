"""The compliance check.

check_outgoing(item, data_dir, now=None) runs the checks from
docs/07-compliance.md in order: recipient and state, consent, opt-out, Do Not
Call, hours, frequency, content, template and approval, channel rules,
gifts, license disclosure. Then it logs one line.

check_application(case, data_dir) runs the application gates: best-interest
worksheet and training for annuities, replacement notice, New York
Regulation 187.

Results: pass, fixed (a deterministic rewrite; the agent sees the change),
warn (needs the agent's judgement) or blocked (with a plain reason and what
would make it okay). Severity order: blocked > fixed > warn > pass.
Informational notes go in "notes" and never change the result.

Fail closed: if a check itself crashes, that check reports ENGINE_ERROR and
the result is blocked. Nothing here raises to the caller.

This is not legal advice. Rules need review by an insurance compliance
attorney before any paid sale (open question 46).
"""

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from . import _data, content, levels, recruit_rules, rules as rules_mod, timekeeping as tk

# A hold clause in a message that a setting turned into a warning: ", so I can't let this text go."
_HOLD_CLAUSE = re.compile(r",? so I can't let this (?:[\w-]+ )?go\.")

SEVERITY = {"blocked": 3, "fixed": 2, "warn": 1}

ITEM_ALIASES = {"text": "sms", "texts": "sms", "mms": "sms", "phone": "call", "phone_call": "call",
                "mail": "email", "e-mail": "email", "website": "page", "web_page": "page", "landing_page": "page",
                "social": "post", "social_post": "post", "rvm": "voicemail", "ringless_voicemail": "voicemail",
                "voicemail_drop": "voicemail",
                "linkedin_post": "linkedin", "linkedin_message": "linkedin", "linkedin_article": "linkedin",
                "facebook_post": "post", "instagram_post": "post", "x_post": "post", "tweet": "post", "tiktok": "post",
                "reel": "post", "short": "post", "story": "post", "video": "post", "youtube": "post", "blog": "post",
                "blog_post": "post", "facebook_ad": "ad", "instagram_ad": "ad", "meta_ad": "ad", "google_ad": "ad",
                "social_ad": "ad", "video_ad": "ad", "paid_post": "ad", "boosted_post": "ad"}
ONE_TO_ONE = {"sms", "email", "call", "whatsapp", "voicemail"}
AUDIENCE = {"post", "ad", "page", "form"}
PHONE_CHANNELS = {"sms", "call", "voicemail", "whatsapp"}
DNC_CHANNELS = {"sms", "call", "voicemail"}
PURPOSES = ("marketing", "service", "reminder", "recruiting", "education", "quote")
SERVICE_PURPOSES = {"service", "reminder"}
# The one list of purposes that are NOT a sales touch. Everything else, including a purpose we don't know
# ("sales", "follow_up", "prospecting", a typo or nothing at all), is treated as a sales touch: it goes
# through the calling hours, the state call caps and Do Not Call. Review round 1.
NON_SALES_PURPOSES = SERVICE_PURPOSES | {"education"}
SOLICITATION = {"marketing", "recruiting", "quote", ""}  # the named sales purposes (kept for older callers)
# Purposes written on approved templates (or items) that are really reminders to an existing client.
PURPOSE_ALIASES = {
    "birthday": "reminder", "birthday_greeting": "reminder", "birthday_wish": "reminder",
    "happy_birthday": "reminder", "birthday_reminder": "reminder",
    "review_due": "reminder", "review_reminder": "reminder", "annual_review": "reminder",
    "policy_review": "reminder", "review_due_reminder": "reminder",
    "payment_date": "reminder", "payment_due": "reminder", "payment_reminder": "reminder",
    "premium_due": "reminder", "premium_reminder": "reminder", "premium_due_date": "reminder",
    "anniversary": "reminder", "policy_anniversary": "reminder", "anniversary_reminder": "reminder",
    "renewal_reminder": "reminder", "appointment": "reminder", "appointment_reminder": "reminder",
    "meeting_reminder": "reminder", "rmd_reminder": "reminder",
    # Thank-yous and other relationship or transactional messages aren't marketing (CAN-SPAM exempts them).
    "thank_you": "service", "thankyou": "service", "thanks": "service", "referral_thanks": "service",
    "referral_thank_you": "service", "relationship": "service", "transactional": "service", "policy_service": "service",
    # Sales by another name is marketing: hours, caps, Do Not Call, CAN-SPAM and the opt-out line all apply.
    "sales": "marketing", "sale": "marketing", "sales_call": "marketing", "sales_text": "marketing", "solicitation": "marketing",
    "solicit": "marketing", "follow_up": "marketing", "followup": "marketing", "follow-up": "marketing",
    "lead_follow_up": "marketing", "lead_followup": "marketing", "prospecting": "marketing", "prospect": "marketing",
    "outreach": "marketing", "cold_call": "marketing", "cold_outreach": "marketing", "promo": "marketing",
    "promotion": "marketing", "promotional": "marketing", "offer": "marketing", "advertising": "marketing", "lead": "marketing",
    "new_business": "marketing", "upsell": "marketing", "cross_sell": "marketing", "quote_follow_up": "quote",
}
AUTOMATED_WRITTEN = {"sms", "whatsapp", "call", "voicemail"}  # automated calls and texts need written consent
PRERECORDED_TYPES = {"rvm", "ringless_voicemail", "voicemail_drop"}  # always a recording sent through a tool
BY_HAND_VIA = {"", "phone", "hand", "by_hand", "by hand", "manual", "self", "agent"}  # send_via values that mean "by hand"
_RECORD_SAYS_NO = ("Your records say no, so a yes they gave you since has to be logged first: a granted line in your consent log "
                   "with the date, where it came from and the wording. Then check again.")
AGENT_REPORTED = "agent_reported"
META_PLATFORMS = {"facebook", "instagram", "meta", "messenger", "audience_network"}
SALES_TOUCH_PURPOSES = ("marketing", "recruiting", "quote", "sales", "")  # a touch logged with no purpose counts as sales
STRICT_HOURS = ("09:00", "20:00")  # quiet hours while the compliance profile isn't finished
STRICT_WORDS = "Your compliance profile isn't finished, so I'm using the safest settings."
TIME_RULES = {"OUTSIDE_HOURS", "CALL_CAP"}
PAST_GRACE = timedelta(minutes=5)  # a send_at more than this far in the past is checked for now instead
CAP_WAIT = " Wait until enough of them are more than 24 hours old."  # blocks that waiting fixes; every other block needs something changed

STATE_NAMES = rules_mod.STATE_NAMES
_ZONE_WORDS = {"America/New_York": "Eastern", "America/Detroit": "Eastern", "America/Indiana/Indianapolis": "Eastern",
               "America/Kentucky/Louisville": "Eastern", "America/Chicago": "Central", "America/Indiana/Knox": "Central",
               "America/Menominee": "Central", "America/North_Dakota/Center": "Central", "America/Denver": "Mountain",
               "America/Boise": "Mountain", "America/Phoenix": "Arizona", "America/Los_Angeles": "Pacific",
               "America/Anchorage": "Alaska", "America/Adak": "Hawaii-Aleutian", "Pacific/Honolulu": "Hawaii"}
US_ZONES = ("America/New_York", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles",
            "America/Anchorage", "Pacific/Honolulu")  # every US time zone a phone number could be in (not the territories)
_ZONE_PLACES = {("FL", "America/Chicago"): "the panhandle", ("TX", "America/Denver"): "the El Paso area",
                ("MI", "America/Menominee"): "the western Upper Peninsula", ("TN", "America/New_York"): "East Tennessee"}

_STOP_LANGUAGE = re.compile(r"\b(?:reply|text)\s+stop\b|\bstop\s+to\s+(?:opt[- ]?out|end|unsubscribe|cancel|quit)\b|\bopt[- ]?out\b", re.I)
_UNSUBSCRIBE = re.compile(r"\bunsubscribe\b|\bopt[- ]?out\b", re.I)
_NEWSLETTER = re.compile(r"\bnewsletter\b", re.I)
_ADDRESS = re.compile(r"\b\d{1,6}\s+(?:[A-Za-z0-9.'-]+\s+){1,5}(?:st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|ln|lane|way|ct|court|pl|place|pkwy|parkway|hwy|highway|cir|circle|ter|terrace|sq|square|trl|trail)\b\.?"
                      r"|\bp\.?\s?o\.?\s+box\s+\d+", re.I)
_ZIP_LINE = re.compile(r",\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")  # "Columbus, OH 43215"


def _state_name(st: str) -> str:
    return STATE_NAMES.get(st, st or "their state")


def _channel_word(channel: str) -> str:
    return {"sms": "text", "call": "call", "voicemail": "voicemail", "whatsapp": "WhatsApp message",
            "email": "email"}.get(channel, "message")


class _Run:
    """Collects reasons, notes and checks for one call."""

    def __init__(self):
        self.reasons: List[dict] = []
        self.notes: List[dict] = []
        self.checks: List[str] = []
        self.fields: Dict[str, dict] = {}
        self.levels = None

    def add(self, code: str, severity: str, message: str, fix: str = "", **extra):
        final = severity
        level = None
        if self.levels is not None and severity != "note":
            level = levels.level_for(code, self.levels)
            if level == "warn" and severity in ("blocked", "fixed"):
                final = "warn"
            elif level == "off":
                final = "note"
        r = {"code": code, "severity": final, "message": message, "fix": fix}
        r.update({k: v for k, v in extra.items() if v not in (None, "")})
        if final != severity:
            r.update(was=severity, by_your_setting=level)
            if severity == "blocked" and final == "warn":
                # Some messages were written for a hold ("I can't let this go"). Drop that clause so the first
                # sentence matches the warning, and say what applies now.
                r["message"] = _HOLD_CLAUSE.sub(".", r["message"])
                r["at_your_setting"] = "At your setting this is a warning. You decide whether it goes out."
        (self.notes if final == "note" else self.reasons).append(r)

    def check(self, name: str, fn, *args):
        if name not in self.checks:
            self.checks.append(name)
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001  fail closed
            self.add("ENGINE_ERROR", "blocked",
                     "Something went wrong inside the %s check, so I'm holding this to be safe." % name.replace("_", " "),
                     "Try the check again. If it keeps happening, say 'run a system check'.",
                     detail="%s: %s" % (type(exc).__name__, exc))

    def result(self) -> str:
        """blocked, fixed, warn or pass. Fixed means clean: every problem was fixed. When a warning is
        still open after the fixes, the result is warn (the fixes come back in suggested_text)."""
        top = max((SEVERITY.get(r["severity"], 0) for r in self.reasons), default=0)
        if top == 2 and any(r["severity"] == "warn" for r in self.reasons):
            return "warn"
        return {3: "blocked", 2: "fixed", 1: "warn"}.get(top, "pass")

    def fixes_made(self) -> bool:
        return any(r["severity"] == "fixed" for r in self.reasons)


# ---------------------------------------------------------------- check_outgoing


_CRASH_FIX = "Try the check again. If it keeps happening, say 'run a system check'."


def check_outgoing(item: dict, data_dir=None, now: Optional[datetime] = None, dry_run: bool = False,
                   _recheck: bool = False) -> dict:
    """Check one outgoing item (see _check_outgoing). Never raises: a crash comes back as a blocked
    ENGINE_ERROR result with the same keys as any other, checked_ok included.

    An item with a "recipients" list and no single "recipient" (a newsletter to clients, the same text to a few
    leads) is checked once for each person on the list (see _check_list)."""
    try:
        if isinstance(item, dict) and _is_list_item(item):
            return _check_list(item, data_dir, now, dry_run)
        return _check_outgoing(item, data_dir, now, dry_run, _recheck)
    except Exception as exc:  # noqa: BLE001  fail closed
        out = blocked_result("ENGINE_ERROR", "The compliance check hit a problem, so I'm holding this to be safe.", _CRASH_FIX)
        out["reasons"][0]["detail"] = "%s: %s" % (type(exc).__name__, exc)
        return out


def _check_outgoing(item: dict, data_dir=None, now: Optional[datetime] = None, dry_run: bool = False,
                    _recheck: bool = False, loaded_levels: Optional[dict] = None) -> dict:
    """Check one outgoing item. dry_run=True checks the same way but writes nothing at all.

    _recheck is internal: the full second check a blocked item's suggested rewrite gets before it's
    called safe. It never runs a third.
    """
    run = _Run()
    item = item if isinstance(item, dict) else {}
    run.levels = loaded_levels if loaded_levels is not None else levels.load(
        data_dir, default_override=item.get("_default_level"))
    ctx = _Context(item, data_dir, now, run)
    ctx.dry_run = bool(dry_run)
    ctx.is_recheck = bool(_recheck)
    run.check("recipient", ctx.recipient_check)
    run.check("licensed_state", ctx.licensed_state_check)
    run.check("consent", ctx.consent_check)
    run.check("opt_out", ctx.opt_out_check)
    run.check("dnc", ctx.dnc_check)
    run.check("hours", ctx.hours_check)
    run.check("frequency", ctx.frequency_check)
    run.check("content", ctx.content_check)
    run.check("template", ctx.template_check)
    run.check("channel", ctx.channel_check)
    run.check("profile", ctx.strict_check)
    if ctx.channel in ("page", "form") or (ctx.channel == "ad" and ctx.lead_forms_safe()):
        run.check("form_consent", ctx.form_check)  # an ad runs it only when it carries a lead form
    if item.get("gift"):
        run.check("gift", ctx.gift_check)
    run.check("disclosure", ctx.disclosure_check)
    run.check("recheck", ctx.recheck)
    if not _recheck and run.result() == "fixed":
        # Fixed has to mean clean: the fixed version, words and settings, gets the full check again.
        _fixed_recheck(item, ctx, data_dir, now)
    if run.result() == "fixed":
        # A rewrite with "[removed for privacy]" in it isn't something to send the client as it is.
        unsendable = next((w for w in (content.not_sendable(ctx.text), content.not_sendable(ctx.subject)) if "placeholder" in w), "")
        if unsendable:
            # Blocked, not a warn: a warn can be okayed as it is, and "[removed for privacy]" is never right to send.
            run.add("NOT_SENDABLE", "blocked",
                    "I took out what can't go in %s, but what's left isn't ready to send. %s" % (content._a(_channel_word(ctx.channel)), unsendable),
                    "Write the message fresh from what's true for them, without the private details, then check it again. "
                    "If they need the number, read it to them on a call or point them to their carrier portal.")
    if ctx.past_send_at is not None:
        run.add("SEND_AT_PAST", "note",
                "The send time on this (%s their time) has already passed, so I checked it for right now instead."
                % ctx._local_words(ctx.past_send_at))
    if ctx.rules.get("_source") == "data-folder" or ctx.rules.get("_local_refused"):
        run.add("RULES_FILE", "note",
                ("I used the state rules in your data folder (rules/state-rules.json, version %s), merged with the ones built in. "
                 "Where they differ, the stricter rule wins." % ctx.rules.get("version")) if ctx.rules.get("_source") == "data-folder" else
                ("Your data folder has a newer state rules file (rules/state-rules.json), but I didn't use it because %s. "
                 "I used the rules built into Insured OS." % ctx.rules.get("_local_refused")))
    try:
        ctx.finalize()  # the send window and every fix hint, from what would really pass
    except Exception:  # noqa: BLE001  the fixes made during the checks never offer a route on their own
        pass

    out = {
        "result": run.result(),
        "reasons": run.reasons,
        "checks_run": run.checks,
        "rules_version": str(ctx.rules.get("version", "unknown")),
    }
    if run.notes:
        out["notes"] = run.notes
    if ctx.purpose != ctx.purpose_given:
        # What it was checked as (D16), so the send hook logs the touch as a sales touch and the cap counts it.
        out["checked_purpose"] = ctx.purpose
    if ctx.window_info:
        out["send_window"] = ctx.window_info
    try:
        out["checked_ok"] = ctx.summary_lines(out)
    except Exception:  # noqa: BLE001  the result stands without the summary lines
        out["checked_ok"] = []
    if item.get("send_at"):
        try:
            out["send_at_utc"] = ctx.moment().strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:  # noqa: BLE001  a send time we can't read is simply left out
            pass
    changed = ctx.text != ctx.original_text or ctx.subject != ctx.original_subject
    agent_choice = any(r["severity"] == "warn" and r.get("was") in ("fixed", "blocked") for r in run.reasons)
    if out["result"] == "warn" or agent_choice:
        out["original_text"] = ctx.original_text
        if ctx.subject != ctx.original_subject:
            out["original_subject"] = ctx.original_subject
    if agent_choice:
        out["agent_choice"] = True
    if out["result"] == "fixed":
        out["rewritten_text"] = ctx.text
        if ctx.subject != ctx.original_subject:
            out["rewritten_subject"] = ctx.subject
        if run.fields:
            out["rewritten_fields"] = run.fields
    elif out["result"] == "warn" and (run.fixes_made() or (agent_choice and (changed or run.fields))):
        # Some things were fixed and some warnings are still open: the fixes come back as a suggestion,
        # and the warnings are the agent's to settle before it's sendable.
        out["suggested_text"] = ctx.text
        if ctx.subject != ctx.original_subject:
            out["suggested_subject"] = ctx.subject
        if run.fields:
            out["suggested_fields"] = run.fields
        out["open_warnings"] = list(dict.fromkeys(r["code"] for r in run.reasons if r["severity"] == "warn"))
        if ctx.leftover:
            out["suggested_text_safe"] = False
            out["suggested_text_issues"] = sorted({r["code"] for r in ctx.leftover})
        if ctx.original_text.strip() and not ctx.text.strip():
            out["suggested_text_safe"] = False
            out.setdefault("suggested_text_issues", []).append("NOT_SENDABLE")
    elif changed and out["result"] == "blocked":
        out["suggested_text"] = ctx.text
        if ctx.subject != ctx.original_subject:
            out["suggested_subject"] = ctx.subject
        # The suggestion is only safe to offer when nothing in its words is still a problem,
        # and when it's something you could really send (no placeholder, more than a greeting).
        unsendable = content.not_sendable(ctx.text)
        # Then the full check again on the suggestion itself, the way it would really go out. It's only
        # safe when that recheck finds nothing in its words and would change nothing more.
        again = set() if _recheck else _suggestion_recheck(item, ctx, data_dir, now)
        out["suggested_text_safe"] = not ctx.leftover and not unsendable and not again
        if ctx.leftover or unsendable or again:
            out["suggested_text_issues"] = sorted({f["code"] for f in ctx.leftover} | ({"NOT_SENDABLE"} if unsendable else set()) | again)
        if unsendable:
            out["suggested_text_why"] = unsendable + " Write the message fresh from what's true for them, then check it again."
    if out["result"] == "blocked" and ctx.one_to_one and not ctx.unreadable and (ctx.person or ctx.rec.get("phone") or ctx.rec.get("email")):
        try:
            # The channels they can be reached on by hand, so a fix that means contacting them names the right one.
            out["contact_routes"] = ctx.contact_routes()
        except Exception:  # noqa: BLE001  the result stands without it
            pass
    if out["result"] == "pass" and ctx.template_ok and not any(
            finding["code"] == "NO_CONSENT" for finding in run.notes):
        word = {"sms": "text", "call": "call", "voicemail": "voicemail", "whatsapp": "WhatsApp", "email": "email"}.get(ctx.channel, ctx.channel)
        agreed = {"sms": "texts", "call": "calls", "voicemail": "calls", "whatsapp": "WhatsApp messages", "email": "email"}.get(ctx.channel, "this channel")
        # Decision D14: this version has no scheduler of its own. Cleared means it can go through the agent's
        # sending tool without asking each time, and the send check runs again at the moment it goes.
        run.add("AUTO_SEND_OK", "note",
                "This can send on its own by %s, without asking you each time: it's your approved \"%s\" template, they agreed to %s, "
                "and it's inside their hours. Insured OS doesn't schedule sends itself. When it goes through your %s tool, I check it again "
                "at that moment. If you hand it to another tool's scheduler (your CRM, for example), it's checked once, at hand-over, so "
                "if they opt out before then, cancel it in that tool. Each send is logged in your compliance log and their touch log."
                % (word, ctx.template_id, agreed, "email" if ctx.channel == "email" else "texting" if ctx.channel in ("sms", "whatsapp") else "calling"))
        out["notes"] = run.notes
    if dry_run:
        out["dry_run"] = True
        out["check_ref"] = "dry run"
    else:
        ctx.log(out)
        ctx.log_reported_consent(out)
    return out


def _is_list_item(item: dict) -> bool:
    recips = item.get("recipients")
    return isinstance(recips, list) and bool(recips) and not isinstance(item.get("recipient"), dict)


def _list_who(entry, i: int) -> str:
    if isinstance(entry, dict):
        for k in ("name", "person_id", "email", "phone"):
            if str(entry.get(k) or "").strip():
                return str(entry.get(k)).strip()
    elif str(entry or "").strip():
        return str(entry).strip()
    return "person %d on the list" % (i + 1)


def _check_list(item: dict, data_dir, now, dry_run: bool) -> dict:
    """A message to a list (skills review round 2, finding 8): checked for each person on it, one at a time, the way
    it would really reach them. Consent, opt-outs, Do Not Call, hours and caps are per person; the words and the
    list-email rules (CAN-SPAM) are the same for everyone, since an email to more than one person is a list email.

    The result is the worst of the people's results. "recipients_checked" has each person's result, and
    LIST_RECIPIENTS_BLOCKED names who can't get it and why, so the agent can take them off the list and approve
    the rest, one person at a time. Each person's check is logged on its own line.
    """
    recips = list(item.get("recipients") or [])
    base = {k: v for k, v in item.items() if k != "recipients"}
    loaded_levels = levels.load(data_dir, default_override=item.get("_default_level"))
    if len(recips) > 1:
        base["bulk"] = True  # an email to more than one person is a list email
    per = []
    for i, entry in enumerate(recips):
        one = dict(base)
        if isinstance(entry, dict):
            one["recipient"] = dict(entry)
        else:
            v = str(entry or "").strip()
            one["recipient"] = {"email": v} if "@" in v else {"phone": v} if _data.phone_key(v) else {"person_id": v}
        r = _check_outgoing(one, data_dir, now, dry_run, loaded_levels=loaded_levels)
        per.append((_list_who(entry, i), one["recipient"], r))
    worst = max((SEVERITY.get(r["result"], 0) for _w, _rc, r in per), default=0)
    result = {3: "blocked", 2: "fixed", 1: "warn"}.get(worst, "pass")
    if result == "fixed" and any(r["result"] == "warn" for _w, _rc, r in per):
        result = "warn"
    reasons, seen = [], set()
    for _w, _rc, r in per:
        for x in r.get("reasons") or []:
            if x.get("code") in WORD_CODES | {"CAN_SPAM", "OPT_OUT_LANGUAGE", "REWRITE_INCOMPLETE", "NOT_SENDABLE"}:
                key = (x.get("code"), x.get("severity"), x.get("message"))
                if key not in seen:
                    seen.add(key)
                    reasons.append(x)
    held = [(w, r) for w, _rc, r in per if r["result"] == "blocked"]
    person_codes = lambda r: sorted({x["code"] for x in r.get("reasons") or [] if x.get("severity") == "blocked"
                                     and x.get("code") not in WORD_CODES | {"NOT_SENDABLE", "REWRITE_INCOMPLETE"}})
    held_people = [(w, person_codes(r)) for w, r in held if person_codes(r)]
    if held_people:
        why = "; ".join("%s (%s)" % (w, ", ".join(c)) for w, c in held_people)
        reasons.append({"code": "LIST_RECIPIENTS_BLOCKED", "severity": "blocked",
                        "message": "I checked this for each of the %d people on the list. %d of them can't get it: %s."
                                   % (len(per), len(held_people), why),
                        "fix": "Take %s off the list, then check it again for the rest. Each person's own reasons are in recipients_checked."
                               % _and_list([w for w, _c in held_people]),
                        "recipients": [w for w, _c in held_people]})
    out = {"result": result, "reasons": reasons, "checks_run": (per[0][2].get("checks_run") if per else []),
           "rules_version": (per[0][2].get("rules_version") if per else "unknown"),
           "list_mode": "each_recipient",
           "recipients_checked": [{"who": w, "recipient": rc, "result": r["result"],
                                   "codes": [x["code"] for x in r.get("reasons") or []],
                                   "reasons": r.get("reasons") or [],
                                   "notes": [n["code"] for n in r.get("notes") or []]} for w, rc, r in per],
           "notes": [{"code": "LIST_CHECKED_EACH", "severity": "note",
                      "message": "I checked this once for each of the %d people on the list, the way it would reach each of them. "
                                 "Approve and send it one person at a time, leaving out anyone it's blocked for." % len(per),
                      "fix": ""}]}
    ok_lines = [line for line in (per[0][2].get("checked_ok") or [])] if per else []
    out["checked_ok"] = [x for x in ok_lines if x.startswith("No promises") or x.startswith("You're licensed")]
    texts = {r.get("rewritten_text") or r.get("suggested_text") for _w, _rc, r in per} - {None}
    if len(texts) == 1:
        out["rewritten_text" if result == "fixed" else "suggested_text"] = texts.pop()
    if any(r.get("agent_choice") for _w, _rc, r in per):
        out.update(original_text=str(item.get("text") or ""), agent_choice=True)
        if any("original_subject" in r for _w, _rc, r in per):
            out["original_subject"] = str(item.get("subject") or "")
    if dry_run:
        out["dry_run"] = True
    return out


def blocked_result(code: str, message: str, fix: str, rules_version: str = "unknown") -> dict:
    """A blocked result with the same keys every real check returns (checked_ok included, empty), for callers
    that have to answer without running the check: bad input (BAD_INPUT) or a crash (ENGINE_ERROR)."""
    return {"result": "blocked", "reasons": [{"code": code, "severity": "blocked", "message": message, "fix": fix}],
            "checks_run": [], "rules_version": rules_version, "checked_ok": []}


# Codes that mean the words themselves still have a problem (as opposed to consent, hours or licensing).
WORD_CODES = {"SENSITIVE_DATA", "BANNED_CLAIM", "IUL_INVESTMENT", "TAX_LEGAL_ADVICE", "INCOME_CLAIM", "UNLICENSED_ACTIVITY",
              "UNLICENSED_PAY", "AGENT_ONLY_ACTION", "CARRIER_NAME", "REWRITE_INCOMPLETE"}


def _with_fixes(item: dict, ctx: "_Context") -> dict:
    """The item as it would go out after the fixes: the rewritten words and any settings the check changed."""
    again = dict(item)
    again["text"] = ctx.text
    if ctx.subject != ctx.original_subject:
        again["subject"] = ctx.subject
    for key, changes in (ctx.run.fields or {}).items():
        base = dict(again.get(key)) if isinstance(again.get(key), dict) else {}
        base.update(changes)
        again[key] = base
    return again


def _fixed_recheck(item: dict, ctx: "_Context", data_dir, now) -> None:
    """Check the fixed version again, in full (a dry run: nothing is written).

    A result is only fixed when that second check comes back pass. When it doesn't, the reasons it
    found go on as REWRITE_INCOMPLETE: blocked when the recheck was blocked (or couldn't run), else a
    warn, so the result is never "fixed" with something still open.
    """
    try:
        r = check_outgoing(_with_fixes(item, ctx), data_dir, now=now, dry_run=True, _recheck=True)
    except Exception as exc:  # noqa: BLE001  fail closed
        r = blocked_result("ENGINE_ERROR", "The second check on the fixed version couldn't run (%s)." % type(exc).__name__,
                           "Check it again.")
    res = r.get("result")
    if res == "pass":
        return
    left = [x for x in r.get("reasons") or [] if isinstance(x, dict)]
    first = next((x for x in left if x.get("severity") == res), left[0] if left else {})
    why = str(first.get("message") or "the check came back %s." % res).strip()
    ctx.run.add("REWRITE_INCOMPLETE", "blocked" if res == "blocked" else "warn",
                "I fixed what I could, but when I checked the fixed version again it still wasn't clean: " + why,
                (str(first.get("fix") or "").strip() or "Change that part, or ask me to rewrite it in your voice.") + " Then check it again.",
                remaining=sorted({str(x.get("code")) for x in left if x.get("code")}))


def _suggestion_recheck(item: dict, ctx: "_Context", data_dir, now) -> set:
    """Run the whole check again on a blocked item's suggested rewrite (a dry run: nothing is written).

    Returns the codes that still say something about its words, plus REWRITE_NOT_FINAL when the recheck
    would change the words again. Empty means the suggestion is clean. A recheck that can't run counts
    as not clean.
    """
    try:
        again = dict(item)
        again["text"] = ctx.text
        if ctx.subject != ctx.original_subject:
            again["subject"] = ctx.subject
        r = check_outgoing(again, data_dir, now=now, dry_run=True, _recheck=True)
    except Exception:  # noqa: BLE001  fail closed
        return {"ENGINE_ERROR"}
    found = {x.get("code") for x in r.get("reasons", []) if x.get("code") in WORD_CODES}
    final = r.get("rewritten_text", r.get("suggested_text", ctx.text))
    if final != ctx.text:
        found.add("REWRITE_NOT_FINAL")
    return found


class _Context:
    def __init__(self, item: dict, data_dir, now, run: _Run):
        self.item = item
        self.data_dir = data_dir
        self.run = run
        self.channel = ITEM_ALIASES.get(str(item.get("item_type") or "").strip().lower(),
                                        str(item.get("item_type") or "").strip().lower())
        self.purpose = _norm_purpose(item.get("purpose"))
        self.automated = bool(item.get("automated"))
        if not self.purpose and item.get("template_id") and data_dir:
            self.purpose = _template_purpose(data_dir, str(item.get("template_id")))
        self.original_text = str(item.get("text") or "")
        self.original_subject = str(item.get("subject") or "")
        self.purpose_given = self.purpose
        # Don't trust the label alone (decision D16): a message marked service, reminder or education that offers
        # a quote, a price or coverage is checked as a sales message, so the hours, the call caps, Do Not Call and
        # the email consent rule all apply.
        self.sales_words = ""
        if self.purpose in NON_SALES_PURPOSES and (self.channel in ONE_TO_ONE or self.channel == "linkedin"):
            self.sales_words = content.reads_as_sales(self.original_text + "\n" + self.original_subject)
            if self.sales_words:
                self.purpose = "marketing"
                run.add("PURPOSE_LOOKS_LIKE_SALES", "note",
                        "This is marked %s, but it reads like a sales message (\"%s\"), so I checked it as one."
                        % ({"reminder": "a reminder", "service": "service", "education": "education"}.get(self.purpose_given, self.purpose_given),
                           self.sales_words))
        self.solicitation = is_sales_purpose(self.purpose)
        # A voicemail that goes through a tool (a voicemail drop, ringless or not) is a prerecorded message, so
        # under the TCPA a marketing one needs prior express written consent, like an automated text. A voicemail
        # the agent leaves by hand on a call they dialed doesn't.
        self.prerecorded = self.channel == "voicemail" and (
            self.automated or str(item.get("item_type") or "").strip().lower() in PRERECORDED_TYPES
            or str(item.get("send_via") or "").strip().lower() not in BY_HAND_VIA)
        self.text = self.original_text
        self.subject = self.original_subject
        try:
            self.rules = rules_mod.load_rules(data_dir)
        except Exception:  # noqa: BLE001
            self.rules = dict(rules_mod._MINIMAL_RULES)
        try:
            self.profile = rules_mod.load_profile(data_dir)
        except Exception:  # noqa: BLE001
            self.profile = None
        self.rec: dict = dict(item.get("recipient") or {}) if isinstance(item.get("recipient"), dict) else {}
        self.person: Optional[dict] = None
        self.state = ""
        self.now_arg = now
        self.moment_utc: Optional[datetime] = None
        self.approx_time = False
        self.consent_status = ""
        self.consent_rec: dict = {}
        self.dry_run = False
        self.template_ok = False
        self.template_id = ""
        self.leftover: List[dict] = []
        self.reported_consent: Optional[dict] = None  # agent-reported consent to write to the consent log
        self.window_info: Optional[dict] = None  # the allowed hours, for the reply
        self.cap_clear_utc: Optional[datetime] = None  # when the call cap stops blocking (rolling 24 hours)
        self.cap_times_unknown = False  # the count came from the agent, so we don't know when those touches were
        self.earliest_utc: Optional[datetime] = None  # earliest time the hours and call limits allow
        self.cap_extra = 0  # touches past the cap in the last 24 hours
        self.template_channel = ""  # the channel a template was approved for, when it isn't this one
        self.call_offer = ""  # the "you can call them yourself" sentence in a NO_CONSENT fix
        self.item_consent: Dict[str, dict] = {}  # consent as it came with the item, before the records had their say
        self.record_no: Dict[str, bool] = {}  # channels where the records say no but the item said yes
        self.unreadable: Dict[str, object] = {}  # safety files that are there but couldn't be read (D4)
        self.state_unreadable = ""  # a state written in a way we can't read ("Narnia")
        self.extra_states: List[str] = []  # a state the item named that the records disagree with: licensing checks it too
        self.optout_unknown = False  # the opt-out list couldn't be read, so we treat them as opted out
        self.who = None  # identity.Person (decision D9): every id, phone and email this person is known by
        self.unknown_person = False  # the identifiers given match nobody in the records
        self.more_states: List[str] = []  # other states on their records: licensing and hours check those too
        self._stops: Dict[str, dict] = {}  # opt-out standing per channel (decision D10)
        self.past_send_at: Optional[datetime] = None  # a send_at that had already passed, so the check is for now
        try:
            # No finished compliance profile: the safest settings apply (STRICT_DEFAULTS).
            self.strict = rules_mod.profile_unfinished(data_dir, self.profile)
        except Exception:  # noqa: BLE001  can't tell: be strict
            self.strict = bool(data_dir)

    # ------------------------------------------------------------ helpers

    @property
    def one_to_one(self) -> bool:
        return self.channel in ONE_TO_ONE

    def person_key(self) -> str:
        return str(self.rec.get("person_id") or self.rec.get("phone") or self.rec.get("email") or "")

    def states_involved(self) -> List[str]:
        states = []
        if self.state:
            states.append(self.state)
        aud = self.item.get("audience_states") or []
        for s in (aud if isinstance(aud, list) else [aud]):
            if rules_mod.norm_state(s) and rules_mod.norm_state(s) not in states:
                states.append(rules_mod.norm_state(s))
        page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
        for s in (page.get("agent_states") or []):
            if rules_mod.norm_state(s) and rules_mod.norm_state(s) not in states:
                states.append(rules_mod.norm_state(s))
        given = (list(aud) if isinstance(aud, list) else [aud]) + list(page.get("agent_states") or [])
        if not states and not given and (self.channel in AUDIENCE or self.channel == "linkedin") and self.profile:
            # Only when the item named no states at all. States it named that can't be read never turn into "everywhere you work".
            for s in (self.profile.get("states_called_into") or []):
                if rules_mod.norm_state(s) and rules_mod.norm_state(s) not in states:
                    states.append(rules_mod.norm_state(s))
        return states

    def zones(self) -> List[str]:
        tz = str(self.rec.get("time_zone") or "").strip()
        if tz:
            return [tz]
        zones = list(rules_mod.zones_for(self.rules, self.state))
        for st in self.more_states:  # another state on their records: its hours count too (D11, stricter wins)
            zones += [z for z in rules_mod.zones_for(self.rules, st) if z not in zones]
        return zones

    def _as_utc(self, when: datetime) -> datetime:
        """A time as aware UTC. A time with no zone is their local time (else UTC)."""
        if when.tzinfo is None:
            zones = self.zones()
            if zones:
                when, exact = tk.from_local(when, zones[0])
                self.approx_time = self.approx_time or not exact
            else:
                when = when.replace(tzinfo=timezone.utc)
        return when.astimezone(timezone.utc)

    def now_utc(self) -> datetime:
        """Now (the --now time in tests and evals, else the real clock), as aware UTC."""
        return self._as_utc(self.now_arg if isinstance(self.now_arg, datetime) else datetime.now(timezone.utc))

    def moment(self) -> datetime:
        """The time this goes out, as aware UTC: the later of send_at and now.

        A send time that has already passed (by more than a few minutes) can't be when it goes out, so it's
        checked for now and a note says so. Otherwise a 10 am send_at would let a text pass at 10 pm. The send
        hook also rechecks every tool send for the real moment it goes out (decision D1).
        """
        if self.moment_utc is not None:
            return self.moment_utc
        now = self.now_utc()
        when = tk.parse_when(self.item.get("send_at")) if self.item.get("send_at") else None
        if when is None:
            self.moment_utc = now
            return now
        planned = self._as_utc(when)
        if planned < now - PAST_GRACE:
            self.past_send_at = planned
            planned = now
        self.moment_utc = planned
        return planned

    def local_today(self):
        zones = self.zones()
        if zones:
            local, exact = tk.to_local(self.moment(), zones[0])
            self.approx_time = self.approx_time or not exact
            return local.date()
        return self.moment().date()

    # ------------------------------------------------------------ 1. recipient

    def _unreadable(self, exc) -> None:
        """A safety file is there but can't be read: block with a plain reason, once per file (decision D4).
        The touch log is reported by the call-cap check itself, in its own words."""
        name = getattr(exc, "name", "") or "a file in your data folder"
        if name in self.unreadable:
            return
        self.unreadable[name] = exc
        if name.startswith("touch-log"):
            return
        rel = str(getattr(exc, "rel", "") or "")
        what = {"opt-outs.csv": "your opt-out list", "consent-log.csv": "your consent log",
                "open-leads.csv": "your lead list", "household.md": "a client file",
                "opt-outs.pending.csv": "your opt-out list", "consent-log.pending.csv": "your consent log"}.get(name, name)
        if rel.startswith("crm/"):
            what = "your CRM sheet"
        why = {"opt-outs.csv": "so I can't tell whether they asked you to stop",
               "consent-log.csv": "so I can't tell what they agreed to or took back",
               "open-leads.csv": "so I can't check their record",
               "household.md": "so I can't be sure whose record is whose or what they agreed to"}.get(
                   name, "so I can't check their record" if rel.startswith("crm/") else "so I can't finish the check")
        plain = exc.plain() if hasattr(exc, "plain") else ""
        fix = exc.fix() if hasattr(exc, "fix") else "Check the file and try again."
        if plain and (name == "household.md" or rel.startswith("crm/")):
            msg = "I can't read %s. %s I'm holding this to be safe." % (what, plain)  # records' own words name the file
        else:
            msg = "I can't read %s (%s), %s. %s I'm holding this to be safe." % (what, getattr(exc, "rel", name), why, plain)
        self.run.add("ENGINE_ERROR", "blocked", msg, fix, file=getattr(exc, "rel", name), detail=str(exc))

    def recipient_check(self):
        rec = self.rec
        self.item_consent = {}
        for ch, c in (rec.get("consent") or {}).items() if isinstance(rec.get("consent"), dict) else []:
            self.item_consent[str(ch).strip().lower()] = dict(c) if isinstance(c, dict) else {"status": c}
        if rec.get("phone"):
            rec["phone"] = _data.clean_phone(rec.get("phone"))
        pid, phone, email = rec.get("person_id"), rec.get("phone"), rec.get("email")
        name = str(rec.get("name") or "").strip()
        if self.data_dir and (pid or phone or email or name):
            try:
                who = _data.resolve(self.data_dir, person_id=pid, phone=phone, email=email, name=name)
            except _data.Unreadable as exc:
                self._unreadable(exc)
                self.person = None
                self.state = rules_mod.norm_state(rec.get("state"))
                return
            if who is None:
                # An older install without identity.py: the lookup from before (name, then id, phone, email).
                self._old_lookup(pid, phone, email, name)
                pid, phone, email = rec.get("person_id"), rec.get("phone"), rec.get("email")
            else:
                if who.found and not (pid or phone or email) and getattr(who, "others", None):
                    # A name only, and more than one person has it: never guess which one.
                    self.run.add("UNKNOWN_RECIPIENT", "blocked",
                                 "More than one person in your records is named %s, so I can't tell which one this is for." % name,
                                 "Pick the person by their id, phone or email, then check again.")
                    self.state = rules_mod.norm_state(rec.get("state"))
                    return
                self.who = who
                if who.found:
                    self.person = who.record
                    if not (pid or phone or email):
                        rec["person_id"] = pid = who.person_id  # found by their full name
                    self._identity_check(who, phone, email)
                    self._records_win()
                    phone, email = rec.get("phone"), rec.get("email")
                elif pid or phone or email:
                    self.unknown_person = True
                    self._unknown_person_claims()
        raw_state = rec.get("state")
        self.state = rules_mod.norm_state(raw_state)
        if str(raw_state or "").strip() and not self.state:
            self.state_unreadable = str(raw_state).strip()

        if self.channel == "":
            self.run.add("UNKNOWN_RECIPIENT", "blocked", "I can't tell what kind of message this is.",
                         "Say whether it's a text, email, call, WhatsApp, voicemail, post, ad, page or form.")
            return
        if not self.one_to_one:
            return
        if not (pid or phone or email or name):
            self.run.add("UNKNOWN_RECIPIENT", "blocked", "I don't know who this is going to.",
                         "Pick the person from your clients or leads so I can check their consent and opt-outs.")
            return
        if not (pid or phone or email):
            self.run.add("UNKNOWN_RECIPIENT", "blocked" if self.automated else "warn",
                         "I don't have %s in your records, so I can't check their consent, opt-outs or Do Not Call status." % name,
                         "Tell me their %s, and whether they agreed to hear from you this way and when. Or add them as a lead first."
                         % ("phone number" if self.channel in PHONE_CHANNELS else "email address" if self.channel == "email" else "phone or email"))
        if self.data_dir and pid and not self.person and not self.unreadable:
            if not (phone or email):
                self.run.add("UNKNOWN_RECIPIENT", "blocked", "I couldn't find %s in your records." % pid,
                             "Check the id. If they're new, add them as a lead with their consent first. If they're in a client "
                             "file, make sure their details are in a ```person block in that file.")
                return
            # An id that isn't in the records (a typo, or a client file I couldn't read as one) can't vouch for anything
            # the item says about them: they're checked as someone new, on the agent's word only (review round 2).
            self.run.add("UNKNOWN_RECIPIENT", "note",
                         "I couldn't find %s in your records, so I checked them as someone new: what came with this counts only as "
                         "what you told me. If they're a client, make sure their details are in a ```person block in their file." % pid)
        if self.channel in PHONE_CHANNELS and not self.state:
            # Decision D15: no state and no time zone means no way to know their hours, so a sales call or text is
            # blocked. Service warns (the hours are then checked for every US time zone).
            no_zone = not str(rec.get("time_zone") or "").strip()
            sev = "blocked" if (self.automated or (self.solicitation and no_zone)) else "warn"
            if self.state_unreadable:
                self.run.add("UNKNOWN_STATE", sev,
                             "Their state is written as \"%s\", and I can't tell which state that is, so I can't check calling and texting hours for them." % self.state_unreadable,
                             "Write their state as its two-letter code (like FL) or its full name in their record, then run the check again.")
            else:
                self.run.add("UNKNOWN_STATE", sev,
                             "I don't know which state they're in, so I can't check calling and texting hours for them"
                             + (" or the state's own rules." if no_zone else "."),
                             "Add their state to their record and run the check again.")
        elif self.state_unreadable and self.one_to_one:
            self.run.add("UNKNOWN_STATE", "warn",
                         "Their state is written as \"%s\", and I can't tell which state that is, so I couldn't check your license for it." % self.state_unreadable,
                         "Write their state as its two-letter code (like FL) or its full name in their record, then run the check again.")

    def _old_lookup(self, pid, phone, email, name):
        rec = self.rec
        if name and not (pid or phone or email):
            found = _data.find_by_name(self.data_dir, name)
            if found:
                pid = found.get("person_id") or None
                phone = phone or found.get("phone") or None
                email = email or found.get("email") or None
                rec["person_id"] = pid or ""
        if pid or phone or email:
            try:
                self.person = _data.get_person(self.data_dir, person_id=pid, phone=phone, email=email)
            except _data.Unreadable as exc:
                self._unreadable(exc)
                self.person = None
                return
            if self.person:
                self._records_win()

    def _person_word(self) -> str:
        """ "lead" for someone who hasn't bought from the agent yet, "client" for a client, "person" when the
        records don't say."""
        person = self.person or {}
        if person.get("source") == "household" or tk.parse_date(self.rec.get("last_purchase_date")):
            return "client"
        if person.get("source") == "lead" or tk.parse_date(self.rec.get("last_inquiry_date")):
            return "lead"
        # Found only in a CRM copy, or not in the records: nothing shows a purchase, so never "client"
        # (review 3, finding 29). "Service help is fine" would read wrong for what may be a lead.
        return "person"

    def _who_words(self, person) -> str:
        """"Walter Pruitt (FL-L-001)" for a person in the records."""
        name = str(getattr(person, "name", "") or "").strip()
        pid = str(getattr(person, "person_id", "") or "").strip()
        if name and pid:
            return "%s (%s)" % (name, pid)
        return name or pid or "someone else in your records"

    def _identity_check(self, who, phone, email):
        """IDENTITY_MISMATCH (decision D9): the item names one person by id and gives another person's phone or email,
        or a phone or email that isn't on their record at all. The message goes to that number or address, so a
        clean check of the wrong person's record would send it to someone who may have said no."""
        me = self._who_words(who)
        if who.conflict:
            wrong = []
            for kind, word in (("phone", "phone number"), ("email", "email address"), ("person_id", "id"), ("name", "name")):
                ids = who.matched.get(kind) or []
                if not ids or who.person_id in ids:
                    continue
                other = next((o for o in who.others if (o.person_id or o.name) in ids), None)
                wrong.append("the %s here belongs to %s" % (word, self._who_words(other) if other is not None else ids[0]))
            self.run.add("IDENTITY_MISMATCH", "blocked",
                         "This doesn't add up to one person: %s, not %s. I'm holding it so it can't go to the wrong person."
                         % (_and_list(wrong) if wrong else "the details point at different people", me),
                         "Check who this is for, then use the id, phone and email from that one person's record and check it again.",
                         matched={k: list(v) for k, v in who.matched.items()})
            return
        unmatched = set(who.unmatched or [])
        own = {"sms": "phone", "call": "phone", "voicemail": "phone", "whatsapp": "phone", "email": "email"}.get(self.channel)
        for kind, value in (("phone", phone), ("email", email)):
            if not value or kind not in unmatched:
                continue
            what = "number" if kind == "phone" else "email address"
            if kind == own:
                self.run.add("IDENTITY_MISMATCH", "blocked",
                             "The %s here (%s) isn't on %s's record, so their consent and opt-outs may not cover it. "
                             "I'm holding it so it can't go to the wrong person." % (what, value, who.name or me),
                             "If it's their new %s, add it to their record first, then check again. If not, use the %s on their record."
                             % (what, what))
            else:
                self.run.add("RECORDS_DIFFER", "note",
                             "The %s that came with this (%s) isn't on %s's record. I went by your records." % (what, value, who.name or me))
        states = [s for s in (rules_mod.norm_state(x) for x in (getattr(who, "states", None) or [])) if s]
        if len(states) > 1:
            self.more_states = [s for s in states[1:] if s != states[0]]
            self.extra_states += [s for s in self.more_states if s not in self.extra_states]
            if self.more_states:
                self.run.add("RECORDS_DIFFER", "note",
                             "Their records list more than one state (%s). I checked your license and their calling hours for each."
                             % _and_list(states))

    def _unknown_person_claims(self):
        """Someone the records don't know (review round 2, finding 3). What the item claims is only the agent's word:
        consent counts as reported by the agent (enough for a message they send by hand, logged in the consent log),
        never as written proof, and a Do Not Call "clear" is unknown until the number is scrubbed and on record."""
        rec = self.rec
        dnc = str(rec.get("dnc_status") or "").strip().lower()
        if dnc == "clear":
            rec["dnc_status"] = ""
            if self.channel in DNC_CHANNELS:
                self.run.add("RECORDS_DIFFER", "note",
                             "This says their number is clear of Do Not Call, but they're not in your records, so I can't confirm it. "
                             "I treated it as not checked yet.")

    def _records_win(self):
        """The person is in the records: the records' state, Do Not Call status and business-relationship
        dates win over what came with the item. The item can only make things stricter (decision D3).
        Consent is settled per channel in _consent()."""
        rec, person = self.rec, self.person
        differ = []
        for key in ("person_id", "phone", "email"):
            if not rec.get(key) and person.get(key):
                rec[key] = person.get(key)
        # State: the record's wins.
        r_state, i_state = rules_mod.norm_state(person.get("state")), rules_mod.norm_state(rec.get("state"))
        if r_state:
            if str(rec.get("state") or "").strip() and i_state != r_state:
                differ.append("their state (%s in your records, \"%s\" here)" % (r_state, str(rec.get("state")).strip()))
                if i_state:
                    self.extra_states.append(i_state)  # licensing is checked for both
            rec["state"] = r_state
        # Do Not Call: the stricter of the two. A "clear" that came with the draft doesn't clear an unknown record.
        r_dnc = str(person.get("dnc_status") or "").strip().lower()
        i_dnc = str(rec.get("dnc_status") or "").strip().lower()
        best = r_dnc if (not i_dnc or _dnc_rank(r_dnc) >= _dnc_rank(i_dnc)) else i_dnc
        if i_dnc and _dnc_rank(i_dnc) < _dnc_rank(r_dnc):
            differ.append("Do Not Call (%s in your records, \"%s\" here)" % (r_dnc or "not checked", i_dnc))
        rec["dnc_status"] = best
        # Business-relationship dates: only the records count (a date here could open a Do Not Call window).
        r_purchase = str(person.get("last_purchase_date") or "").strip()
        r_inquiry = str(person.get("last_inquiry_date") or person.get("date_in") or "").strip()
        for key, rv in (("last_purchase_date", r_purchase), ("last_inquiry_date", r_inquiry)):
            iv = str(rec.get(key) or "").strip()
            if iv and iv[:10] != rv[:10]:
                differ.append("the %s date (%s in your records, %s here)" % (
                    "last purchase" if key == "last_purchase_date" else "last inquiry", rv[:10] or "none", iv[:10]))
            rec[key] = rv
        # Time zone: the record's. One that came with the draft is only used when the record has no state at all.
        r_tz = str(person.get("time_zone") or "").strip()
        if r_tz or r_state:
            rec["time_zone"] = r_tz
        # Consent on the record, plus anything stricter (a "no" or "revoked") that came with the item.
        merged = dict(person.get("consent") or {})
        for ch, c in self.item_consent.items():
            st = _norm_status(c.get("status"))
            if st in ("no", "revoked"):
                merged[ch] = dict(c, status=st)
        rec["consent"] = merged
        if differ:
            self.run.add("RECORDS_DIFFER", "note",
                         "What came with this draft doesn't match your records for %s. I went by your records. "
                         "If your records are out of date, update them first, then check again." % _and_list(differ))

    # ------------------------------------------------------------ 1b. licensed in their state

    def licensed_state_check(self):
        """NOT_LICENSED_IN_STATE: quotes, sales and marketing are blocked (owner decision 2026-11-22), other outreach
        warns, service to clients is a note."""
        if self.channel == "":
            return
        targets = [self.state] if (self.state and (self.one_to_one or self.channel == "linkedin")) else []
        if targets:
            targets += [s for s in self.extra_states if s not in targets]
        if not self.one_to_one:
            # Posts, ads, pages, forms and LinkedIn posts reach an audience: every state it reaches counts.
            unread = []
            raw = self.item.get("audience_states") or []
            for s in (raw if isinstance(raw, list) else [raw]):
                st = rules_mod.norm_state(s)
                if st and st not in targets:
                    targets.append(st)
                elif not st and str(s or "").strip():
                    unread.append(str(s).strip())
            if unread:
                self.run.add("UNKNOWN_STATE", "warn",
                             "I can't tell which state%s %s %s, so I couldn't check your license there." % (
                                 "" if len(unread) == 1 else "s", _and_list(["\"%s\"" % u for u in unread]),
                                 "is" if len(unread) == 1 else "are"),
                             "Write each state as its two-letter code (like FL) or its full name, then check again.")
        info = rules_mod.license_info(self.data_dir, self.item, self.moment())
        licensed = info["states"]
        service = self.purpose in SERVICE_PURPOSES
        selling = self.purpose == "quote" or (self.solicitation and self.purpose != "recruiting")
        if info["nowhere"] and selling:
            # No license in force anywhere (every state taken off, or every license ended): there's nowhere they
            # can quote or sell, whatever the person's state (wave 1 review findings 3 and 4).
            self.run.add("NOT_LICENSED_IN_STATE", "blocked",
                         "Your profile doesn't show a license in force in any state%s, so you can't quote or sell "
                         "anywhere right now. This can't go out." % _ended_words(info["expired"]),
                         "Add the state you're licensed in now to your profile (with its end date), or renew the license, "
                         "then check again.", states=list(targets))
            return
        if not targets:
            return
        if licensed is None:
            if not service:
                self.run.add("LICENSED_STATES_UNKNOWN", "note",
                             "I don't know which states you're licensed in yet, so I couldn't check %s. Add your states to your profile." % _states_phrase(targets))
            return
        missing = [s for s in targets if s not in licensed]
        if not missing:
            return
        where = _states_phrase(missing, joiner="or")
        ended = _ended_words([e for e in info["expired"] if e[0] in missing])
        if ended:
            never = [st for st in missing if st not in {c for c, _ in info["expired"]}]
            ended = ended[2].upper() + ended[3:] + (
                (", and you're not licensed in %s" % _states_phrase(never, joiner="or")) if never else "")
        if self.purpose == "quote":
            self.run.add("NOT_LICENSED_IN_STATE", "blocked",
                         ("%s, so you can't quote there. This can't go out." % ended if ended else
                          "You're not licensed in %s, so you can't quote there. This can't go out." % where),
                         ("Renew your %s license and update its end date in your profile, or refer them to an agent "
                          "who is licensed there." % where) if ended else
                         "Get licensed in %s first, or refer them to an agent who is." % where,
                         states=missing)
        elif service:
            # Call the person what the records say: a lead is a lead, never "this client".
            who = self._person_word()
            if who in ("lead", "person"):
                words = ("This %s lives in %s, where you're not licensed. A note that sells nothing (an answer, a referral) "
                         "is fine. Don't quote, sell or advise there." % (who, where))
            else:
                words = ("This %s lives in %s, where you're not licensed. Service help is fine. Don't quote, sell or advise "
                         "on new coverage there." % (who, where))
            self.run.add("NOT_LICENSED_IN_STATE", "note", words, states=missing)
        elif selling and self.one_to_one:
            # Owner decision 2026-11-22: a sales, quote or marketing message to someone in a state where the agent
            # isn't licensed is blocked, not a warning. Service to a client stays a note (above); a post or ad reaching an
            # audience stays a warning.
            self.run.add("NOT_LICENSED_IN_STATE", "blocked",
                         ("%s, so you can't sell or market to them there. This can't go out." % ended if ended else
                          "You're not licensed in %s, so you can't sell, quote or market to them there. This can't "
                          "go out." % where),
                         ("Renew your %s license and update its end date in your profile, or refer them to an agent "
                          "who is licensed there. A note that sells nothing (an answer, a referral) is fine." % where)
                         if ended else
                         "Get licensed in %s first, or refer them to an agent who is. A note that sells nothing (an "
                         "answer, a referral) is fine: check it as a service note." % where,
                         states=missing)
        elif ended:
            self.run.add("NOT_LICENSED_IN_STATE", "warn",
                         "%s. You can stay in touch, but you can't quote, sell or advise there until it's renewed." % ended,
                         "Keep this to friendly, general updates. Hold any quote or advice until your %s license is renewed." % where,
                         states=missing)
        else:
            self.run.add("NOT_LICENSED_IN_STATE", "warn",
                         "You're not licensed in %s yet. You can stay in touch, but you can't quote, sell or advise there." % where,
                         "Keep this to friendly, general updates. Hold any quote or advice until you're licensed in %s." % where,
                         states=missing)

    # ------------------------------------------------------------ 2. consent

    def _consent(self, channel: str) -> dict:
        """Consent for one channel. When the person is in the records, the records win (profile, lead row,
        consent log, opt-outs); what came with the item only counts when it's stricter (a "no") or when the
        record says nothing, and then only as something the agent told us, never as written proof (D3)."""
        if self.person is not None or self.item_consent:
            given = self.item_consent.get(channel) or {}
        else:
            given = ((self.rec.get("consent") or {}).get(channel) or {})
        if isinstance(given, str):
            given = {"status": given}
        status = _norm_status(given.get("status"))
        out = dict(given, status=status)
        who = (self.who if self.who is not None else self.person) if (self.person or self.unknown_person) else None
        if self.data_dir and who is not None:
            try:
                logged = _data.consent_for(self.data_dir, who, channel) or {}
            except _data.Unreadable as exc:
                self._unreadable(exc)
                return {"status": "", "unreadable": True}
            lstat = _norm_status(logged.get("status"))
            if lstat:
                if status in ("no", "revoked") and lstat == "yes":
                    return dict(given, status=status, **{"from": "item"})  # the item is stricter
                if status == "yes" and lstat in ("no", "revoked"):
                    self.record_no[channel] = True
                return dict(logged, status=lstat)
            if status == "yes":
                # The record is blank. The draft's claim fills the gap, as something the agent told us.
                src = str(given.get("source") or "").strip()
                if src.lower() != AGENT_REPORTED:
                    out["claimed_source"] = src
                    out["source"] = AGENT_REPORTED
                if str(out.get("wording_ref") or "").strip():
                    # A wording reference on the agent's word isn't proof they agreed to it (decision D10).
                    out["claimed_wording_ref"] = str(out.pop("wording_ref")).strip()
                out["from"] = "item"
        return out

    def _manual_one_to_one(self) -> bool:
        """A message the agent sends by hand, one person at a time: an email, a call they dial, a text from their own phone."""
        if self.channel == "email":
            return True
        if self.automated:
            return False
        if self.channel in ("sms", "whatsapp"):
            return str(self.item.get("send_via") or "").strip().lower() != "crm"
        if self.channel == "voicemail":
            return not self.prerecorded
        return self.channel == "call"

    # What would actually get through if this one can't. Fix hints only offer these.

    def _manual_text_ok(self, channel: str) -> bool:
        """Would a text or WhatsApp the agent sends from their own phone pass consent and Do Not Call?"""
        if self._blocked_on(channel):
            return False
        c = self.consent_rec if channel == self.channel else self._consent(channel)
        if str(c.get("status") or "") != "yes":
            return False
        verdict = self._dnc_verdict(channel, c)
        return not (verdict and verdict[1] == "blocked")

    def _manual_call_ok(self) -> bool:
        """Would a call the agent dials by hand get through?

        A call dialed by hand needs no prior written consent when the person
        agreed to calls, or is a lead who asked about coverage, or a client. Only
        automated and prerecorded calls (and texts) need written consent. It
        still has to clear opt-outs, the agent's own Do Not Call list, the
        national and state lists (unless a business relationship or written
        consent covers it) and licensing. The hours and call limits only move
        the time, which the fix gives.
        """
        return self._call_route()["ok"]

    def _first_name(self) -> str:
        p = self.person or {}
        name = str(p.get("first_name") or "").strip()
        if not name:
            name = str(self.rec.get("first_name") or self.rec.get("name") or "").strip().split(" ")[0]
        return name

    def _relationship(self):
        """("client", "") or ("inquiry", "2026-11-01") or ("", ""): why a call by hand needs no prior consent."""
        if self.purpose in SERVICE_PURPOSES:
            return "client", ""
        if (self.person or {}).get("source") == "household":
            return "client", ""
        purchase = tk.parse_date(self.rec.get("last_purchase_date"))
        if purchase:
            return "client", ""
        inquiry = tk.parse_date(self.rec.get("last_inquiry_date"))
        if inquiry:
            return "inquiry", inquiry.isoformat()
        return "", ""

    def _call_route(self) -> dict:
        """A call the agent dials by hand: {"ok", "why", "reason", "when", "check_first"}.

        why is the full plain sentence for a fix ("You can call Lena yourself. ..."), reason the short part
        for a summary ("the number is clear on Do Not Call and Lena asked about coverage on 2026-11-01").
        """
        name = self._first_name()
        who, who_l = (name, name) if name else ("They", "they")

        def no(why):
            return {"ok": False, "why": why, "reason": why[:1].lower() + why[1:].rstrip("."), "when": "", "check_first": ""}

        if self._blocked_on("call"):
            return no("%s %s, so no calls either." % (who, self._stop_words("call")[0]))
        dnc = str(self.rec.get("dnc_status") or "").strip().lower()
        if dnc == "internal":
            return no("%s asked you not to call." % who)
        c = self._consent("call")
        agreed = str(c.get("status") or "") == "yes"
        kind, when = self._relationship()
        if not agreed and not kind:
            return no("There's no call consent on record, and nothing on file shows %s asked about coverage or is your client. "
                      "Get their okay to call first." % who_l)
        if self.solicitation and self.state:
            try:
                lic = rules_mod.licensed_states(self.data_dir, self.item, self.moment())
            except Exception:  # noqa: BLE001
                lic = None
            outside = [st for st in [self.state] + self.extra_states if lic is not None and st not in lic]
            if outside:
                return no("You're not licensed in %s, so a sales call there isn't allowed." % _states_phrase(outside, joiner="or"))
        verdict = self._dnc_verdict("call", c)
        if verdict and verdict[1] == "blocked":
            return no(verdict[2])
        reasons, check_first = [], ""
        if dnc == "clear":
            reasons.append("the number is clear on Do Not Call")
        elif dnc in ("national", "state", "both", "yes", "listed"):
            reasons.append("Do Not Call doesn't stop a service call to your own client" if not self.solicitation else
                           "the number is on a Do Not Call list, but %s" % (
                               "they gave written consent" if agreed else "the business relationship still covers it"))
        else:
            check_first = "the number against Do Not Call"
        if agreed:
            reasons.append("%s agreed to calls" % who_l)
        elif kind == "client":
            reasons.append(("%s is your client" % who_l) if name else "they're your client")
        else:
            reasons.append("%s asked about coverage%s" % (who_l, (" on " + when) if when else ""))
        reason = " and ".join(reasons)
        lead = ("You can call %s yourself" % (name or "them")) + (" once you've checked %s" % check_first if check_first else "")
        why = "%s. %s, so a call you dial by hand doesn't need written consent. Only automated calls and texts do." % (
            lead, reason[:1].upper() + reason[1:])
        held = self._call_held_until()
        if held:
            why += " The earliest you can call is %s their time." % held
        return {"ok": True, "why": why, "reason": reason, "when": held, "check_first": check_first}

    def _call_held_until(self) -> str:
        """Their local time words for the earliest call by hand, when the hours or the call limit hold it; else ""."""
        if self.channel in PHONE_CHANNELS:
            return self._held_until()
        if not (self.state or self.rec.get("time_zone")) or not self.zones():
            return ""
        try:
            moment = self.moment()
            start = moment
            info = self._cap_info() if self.solicitation else None
            if info and "call" in info["channels"] and info.get("clear_utc") and info["clear_utc"] > start:
                start = info["clear_utc"]  # the state's call cap is used up, even though this item isn't a call
            earliest = self._earliest_utc(start)
        except Exception:  # noqa: BLE001
            return ""
        if earliest and earliest > moment and (self.solicitation or self.strict):
            return self._local_words(earliest)
        return ""

    def contact_routes(self) -> dict:
        """Which channels the agent can reach this person on by hand, each with a plain reason, and one summary line.

        For a fix that means contacting the client ("finish the worksheet with Grace"), so the reply names the
        channel they agreed to and the ones that aren't allowed.
        """
        name = self._first_name()
        who = name or "They"
        routes = []
        if all(self._blocked_on(ch) for ch in ("email", "sms", "call", "whatsapp")):
            what = self._stop_words(self.channel)[0]
            for ch in ("email", "text", "call", "whatsapp"):
                routes.append({"channel": ch, "allowed": False, "why": "%s %s." % (who, what)})
            return {"routes": routes, "summary": "%s %s, so don't contact them on any channel." % (who, what)}
        agreed_words, not_words = [], []
        # A state call cap that's used up holds every channel it counts (calls, texts, voicemails and
        # WhatsApp) until enough touches age out, even on channels they agreed to. Email isn't capped.
        hold = self._cap_hold()
        held = set(hold["channels"]) if hold else set()
        for ch, word, plural in (("email", "email", "email"), ("sms", "text", "texts"), ("whatsapp", "WhatsApp", "WhatsApp messages")):
            c = self._consent(ch)
            status = str(c.get("status") or "")
            if self._blocked_on(ch):
                routes.append({"channel": "text" if ch == "sms" else ch, "allowed": False,
                               "why": "%s %s." % (who, self._stop_words(ch)[0])})
                not_words.append(word)
                continue
            if ch == "email":
                ok = status == "yes"
            else:
                ok = self._manual_text_ok(ch)
            bits = [b for b in (str(c.get("date") or "").strip()[:10], str(c.get("source") or "").strip().replace("_", " ")) if b]
            detail = (" (" + ", ".join(bits) + ")") if bits else ""
            if ok and ch in held:
                agreed_words.append(plural)
                routes.append({"channel": "text" if ch == "sms" else ch, "allowed": False,
                               "why": "%s agreed to %s%s, but %s" % (who, plural, detail, hold["sentence"]),
                               "earliest": hold["words"]})
                continue
            if ok:
                why = "%s agreed to %s%s." % (who, plural, detail)
                if ch != "email":
                    why += " Send it yourself from your phone."
                agreed_words.append(plural)
            elif status == "yes":
                verdict = self._dnc_verdict(ch, c)
                why = verdict[2] if verdict else "%s can't go there right now." % plural.capitalize()
                not_words.append(word)
            elif status == "revoked":
                why = "%s took back their okay to %s." % (who, plural)
                not_words.append(word)
            else:
                why = "No %s consent on record." % ("texting" if ch == "sms" else word)
                not_words.append(word)
            routes.append({"channel": "text" if ch == "sms" else ch, "allowed": ok, "why": why})
        call = self._call_route()
        call_capped = bool(call["ok"] and "call" in held)
        if call_capped:
            routes.insert(2, {"channel": "call", "allowed": False, "why": "A call you dial yourself would otherwise be fine (%s), but %s"
                              % (call["reason"], hold["sentence"]), "earliest": hold["words"]})
        else:
            route = {"channel": "call", "allowed": call["ok"], "why": call["why"]}
            if call["ok"] and call["when"]:
                route["earliest"] = call["when"]
            routes.insert(2, route)
        if agreed_words:
            line = "%s agreed to %s%s" % (who, content._join(agreed_words), " only" if len(agreed_words) == 1 else "")
            line += (", so not by %s." % _or_list(not_words)) if not_words else "."
        else:
            line = "%s %s agreed to email, texts or WhatsApp yet." % (who, "hasn't" if name else "haven't")
        if hold and (call_capped or any(r["channel"] in ("text", "whatsapp") and r.get("earliest") for r in routes)):
            line += " " + hold["sentence"]
            if not call_capped and not call["ok"]:
                line += " Hold off on calls anyway: %s." % call["reason"]
        elif call["ok"]:
            line += " A call you dial yourself is fine%s: %s." % (
                (" once you've checked " + call["check_first"]) if call["check_first"] else "", call["reason"])
            if call["when"]:
                line += " The earliest you can call is %s their time." % call["when"]
        else:
            line += " Hold off on calls: %s." % call["reason"]
        return {"routes": routes, "summary": line}

    def _other_channels_ok(self) -> List[str]:
        """Other channels this person agreed to that a message by hand would pass on."""
        if self._stop("all")["all"] or self.optout_unknown:
            return []
        here = "call" if self.channel == "voicemail" else self.channel
        hold = self._cap_hold()
        held = set(hold["channels"]) if hold else set()  # the state's call cap is used up on these
        ok = []
        for ch, word in (("email", "email"), ("sms", "text"), ("whatsapp", "WhatsApp"), ("call", "phone")):
            if ch == here or ch in held or self._blocked_on(ch):
                continue
            c = self._consent(ch)
            if str(c.get("status") or "") != "yes":
                continue
            if ch in DNC_CHANNELS:
                verdict = self._dnc_verdict(ch, c)
                if verdict and verdict[1] == "blocked":
                    continue
            ok.append(word)
        return ok

    def _no_consent_fix(self, first: str, manual: str = "", tell_me: str = "") -> str:
        """The fix for NO_CONSENT: how to get consent, then only the other routes that would really pass."""
        parts = [first]
        if manual:
            parts.append(manual)
        others = self._other_channels_ok()
        if others:
            parts.append("Or reach them by %s, which they agreed to." % _or_list(others))
        if tell_me:
            parts.append(tell_me)
        call_offer = ""
        if self.channel not in ("call", "voicemail") and "phone" not in others:
            # A call dialed by hand to a lead who asked, or a client, needs no prior written consent.
            call = self._call_route()
            if call["ok"]:
                call_offer = call["why"]
                self.call_offer = call_offer  # finalize adds the earliest time once the hours are known
                parts.append(call_offer)
        if not manual and not others and not call_offer:
            parts.append("They haven't agreed to any other channel yet, so their okay comes first.")
        return " ".join(parts)

    def consent_check(self):
        if not self.one_to_one or self.channel == "":
            return
        cch = "call" if self.channel == "voicemail" else self.channel
        c = self._consent(cch)
        self.consent_rec = c
        self.consent_status = st = c.get("status", "")
        if c.get("unreadable"):
            return  # the unreadable file is already the blocking reason
        if st == "revoked" or self.opted_out():
            return  # the opt-out check reports it, and nothing else would get through
        word = _channel_word(self.channel)
        if self.record_no.get(cch):
            plural = {"sms": "texts", "whatsapp": "WhatsApp messages", "email": "email", "call": "calls", "voicemail": "calls"}[self.channel]
            self.run.add("RECORDS_DIFFER", "note",
                         "This draft says they agreed to %s, but your records say no. I went by your records. If they've said yes since, "
                         "log it first (a granted line in your consent log with the date, where it came from and the wording), then check again." % plural)
        reported = st == "yes" and str(c.get("source") or "").strip().lower() == AGENT_REPORTED
        if reported:
            # Consent the agent tells us about in chat. Enough for a message they send by hand, one to one.
            # Automated calls and texts still need written consent with its wording on record.
            if not self._manual_one_to_one():
                st = "reported_only"
            else:
                said = str(c.get("date") or "").strip()
                logging = ("This is a dry run, so I didn't log it." if self.dry_run else
                           "I'll log it in your consent log with today's date." if self.data_dir else
                           "I can't see your data folder, so note it in their record yourself.")
                self.run.add("CONSENT_PROOF", "note",
                             "You told me they agreed to %s%s. That's enough for %s you send yourself. %s%s"
                             % ({"sms": "texts", "whatsapp": "WhatsApp messages", "email": "email", "call": "calls", "voicemail": "calls"}[self.channel],
                                (" on " + said) if said else "", content._a(word), logging,
                                "" if said else " If you know when they said yes, add that too."))
                self.reported_consent = {"channel": cch, "date": said}
                return
        if self.channel in AUTOMATED_WRITTEN and (self.automated or (self.prerecorded and self.solicitation)):
            pinned = str(c.get("phone") or "").strip() if st == "yes" else ""
            sent_to = self.rec.get("phone")
            if pinned and sent_to and _data.phone_key(pinned) != _data.phone_key(sent_to):
                # A written yes covers the number they gave when they agreed (finding 1, wave 1 client-profiles).
                kind = "calls and voicemail drops" if self.channel in ("call", "voicemail") else "texts"
                self.run.add("NO_CONSENT", "blocked",
                             "Their written yes for %s was for the number they gave when they agreed (ending %s), not "
                             "this one. Automated %s to a new number need a new written yes."
                             % (kind, _data.phone_key(pinned)[-4:], kind),
                             "Get their written okay for this number with your consent wording, log it with "
                             "ios_consent.py (--phone with this number, the date and the wording reference), then check "
                             "again. A message you send yourself can still go if they gave you this number.")
                return
            fit = self._written_fit(c) if st == "yes" else {"problem": "", "row": None, "undated": False}
            problem = fit["problem"]
            if problem in ("not_on_list", "list_unreadable", "no_date", "before_wording", "source_mismatch"):
                kind = "calls and voicemail drops" if self.channel in ("call", "voicemail") else "texts"
                ref = str(c.get("wording_ref") or "").strip()
                row = fit.get("row") or {}
                if problem == "before_wording":
                    msg = ("Their consent points to wording %s, but they agreed on %s and that wording is dated %s on your list, "
                           "so it can't be the wording they saw. Automated %s need written consent you can prove."
                           % (ref, str(c.get("date") or "").strip()[:10], row.get("date_text") or row.get("date"), kind))
                    fix = ("Add the wording they really agreed to as its own row in rules/consent-wording.md (its own reference and the date "
                           "it was in use), log their consent under that reference, then check again. If the date on %s's row is wrong, "
                           "fix the date." % ref)
                elif problem == "source_mismatch":
                    msg = ("Their consent came from \"%s\", but wording %s is listed as used on \"%s\", so I can't show these are the "
                           "words they saw. Automated %s need written consent you can prove."
                           % (str(c.get("source") or "").strip(), ref, row.get("used_on") or "", kind))
                    fix = ("Log their consent under the wording reference used where they agreed, or, if %s really was on that form too, "
                           "add it to the row's \"Used on\" in rules/consent-wording.md. Then check again." % ref)
                elif problem == "not_on_list":
                    msg = ("Their consent points to wording %s, and that's not on your consent wording list, so I can't show what they agreed to. "
                           "Automated %s need written consent you can prove." % (ref, kind))
                    fix = ("Add wording %s to rules/consent-wording.md if it's really yours, or log their consent under a wording reference "
                           "that's on the list, then check again." % ref)
                elif problem == "list_unreadable":
                    msg = ("I can't find or open your consent wording list (rules/consent-wording.md), so I can't confirm the wording they agreed to. "
                           "Automated %s need written consent you can prove." % kind)
                    fix = "Make sure rules/consent-wording.md is there and readable, then check again."
                else:
                    msg = ("Their written consent is on record, but not the date they gave it. Automated %s need consent you can prove, "
                           "date included." % kind)
                    fix = "Add the date they agreed to their record or consent log, then check again."
                if self.channel in ("sms", "whatsapp") and self._manual_text_ok(self.channel):
                    fix += " Or send this one yourself from your phone."
                self.run.add("NO_CONSENT", "blocked", msg, fix)
                return
            if st == "yes" and not problem and fit.get("undated") and fit.get("row"):
                ref = str(c.get("wording_ref") or "").strip()
                self.run.add("CONSENT_PROOF", "note",
                             "Wording %s on your list has no date, so I can't confirm it was in use when they agreed. "
                             "It still counts for now." % ref,
                             "Add the date wording %s went into use to its row in rules/consent-wording.md." % ref)
            if st != "yes" or not str(c.get("wording_ref") or "").strip():
                if st == "reported_only":
                    msg = ("You told me they agreed, which is enough for a %s you send yourself. Automated %s need their written consent, "
                           "with the wording they agreed to, on record." % (word, "calls and voicemail drops" if self.channel in ("call", "voicemail") else "texts"))
                elif st == "yes":
                    msg = ("Their consent is on record, but not the wording they agreed to. Automated %s need written consent you can prove."
                           % ("calls and voicemail drops" if self.channel in ("call", "voicemail") else "texts"))
                elif self.channel in ("call", "voicemail"):
                    msg = "Automated calls and prerecorded or ringless voicemails need written consent, and there's none on record."
                else:
                    msg = "There's no %s consent on record for this person, so I can't let this %s go." % (
                        "texting" if self.channel == "sms" else "WhatsApp", word)
                if self.channel in ("sms", "whatsapp"):
                    # A text by hand needs consent for that channel (their word is enough) and has to clear Do Not Call.
                    manual = "Or send this one yourself from your phone." if (st in ("yes", "reported_only") and self._manual_text_ok(self.channel)) else ""
                else:
                    call = self._call_route()
                    manual = _or_call(call["why"]) if call["ok"] else ""
                    self.call_offer = manual  # finalize adds the earliest time once the hours are known
                self.run.add("NO_CONSENT", "blocked", msg,
                             self._no_consent_fix("Get their written okay with your consent wording, then log it with the date they said yes, where it came from (the source) and the wording reference it was given under.", manual))
                return
        if st == "reported_only":
            st = ""
        if self.channel in ("sms", "whatsapp"):
            if st != "yes":
                via_crm = str(self.item.get("send_via") or "").strip().lower() == "crm"
                by_hand_ok = self._manual_text_ok(self.channel) if reported else self._dnc_by_hand_ok(self.channel)
                if via_crm and reported:
                    fix = self._no_consent_fix(
                        "Texts from your CRM need their written okay on record, logged with the date, where it came from and the wording reference it was given under.",
                        "A text you send yourself from your phone can go on what they told you." if by_hand_ok else "")
                else:
                    tell = ""
                    if self.record_no.get(cch):
                        tell = _RECORD_SAYS_NO
                    elif by_hand_ok:
                        tell = ("If they already told you yes, tell me when, and you can send it yourself from your phone."
                                if via_crm else "If they already told you yes, tell me when, and I'll log it.")
                    fix = self._no_consent_fix("Get their okay first with your consent wording, then log it with the date they said yes, where it came from and the wording they agreed to.", tell_me=tell)
                self.run.add("NO_CONSENT", "blocked",
                             "There's no %s consent on record for this person, so I can't let this %s go." % ("texting" if self.channel == "sms" else "WhatsApp", word),
                             fix)
                return
        elif self.channel in ("call", "voicemail"):
            if st != "yes":
                if self.automated:
                    call = self._call_route()
                    self.call_offer = _or_call(call["why"]) if call["ok"] else ""
                    self.run.add("NO_CONSENT", "blocked",
                                 "Automated calls and prerecorded or ringless voicemails need written consent, and there's none on record.",
                                 self._no_consent_fix("Get their written consent first, then log it with the date, where it came from (the source) and the wording reference it was given under.",
                                                      self.call_offer))
                    return
                if self.prerecorded:
                    self.run.add("NO_CONSENT", "warn",
                                 "No call consent on record. A voicemail drop is a recording, and even a service one needs "
                                 "their okay to be called before it goes to a cell phone.",
                                 "Log their okay to be called, or leave this message yourself on a call you dial.")
                    return
                self.run.add("NO_CONSENT", "note",
                             "No call consent on record. A call you dial yourself is okay as long as they're not on a Do Not Call list.")
                return
        elif self.channel == "email":
            if self.automated and str(self.item.get("template_id") or "").strip() and self._written_problem(c):
                # Added 2026-11-22 (client-care review, must-fix 2): a template that sends without asking each time
                # needs written consent you can prove on every channel, email included.
                self.run.add("NO_CONSENT", "blocked",
                             "An approved template goes by email without asking only with their written okay to "
                             "email on record (the date, where it came from and the wording they agreed to), and "
                             "that isn't on file.",
                             self._no_consent_fix("Send it yourself this time, or log their written okay to email "
                                                  "with its wording reference, then check again."))
                return
            if st == "no" or (st != "yes" and self.solicitation):
                self.run.add("NO_CONSENT", "blocked",
                             "There's no email consent on record for this person." if not self.record_no.get(cch) else
                             "Your records say they haven't agreed to email.",
                             self._no_consent_fix("Get their okay to email them, then log it with the date they said yes, where it came from and the wording they agreed to.",
                                                  tell_me=_RECORD_SAYS_NO if self.record_no.get(cch) else "If they already told you yes, tell me when, and I'll log it."))
                return
            if st != "yes":
                self.run.add("NO_CONSENT", "warn",
                             "There's no email consent on record. Answering a client about their own coverage is usually fine, but log their okay.",
                             "Add their email consent to their record.")
                return
        if st == "yes" and not (c.get("wording_ref") or c.get("source")):
            if self.automated and self.solicitation:
                self.run.add("CONSENT_PROOF", "note",
                             "Their consent is on record but I can't see where it came from or what wording they agreed to. Automated sales messages need prior express written consent you can prove.")
        elif st == "yes" and not str(c.get("date") or "").strip():
            self.run.add("CONSENT_PROOF", "note",
                         "Their consent is on record, but not when they gave it. Add the date to their record so you can show it later.")

    def _written_problem(self, c: dict) -> str:
        """Why consent isn't prior express written consent we can prove, or "": "none", "reported", "no_ref",
        "not_on_list" (its wording_ref isn't on rules/consent-wording.md), "list_unreadable", "no_date",
        "before_wording" (they agreed before that wording's row was dated, so it can't be what they saw) or
        "source_mismatch" (the row says where that wording is used, and their consent came from somewhere else).
        Decision D19: a reference alone isn't proof; the wording has to have been there when and where they agreed."""
        return self._written_fit(c)["problem"]

    def _written_fit(self, c: dict) -> dict:
        """_written_problem with the wording row it matched and "undated" (the row has no date to compare)."""
        out = {"problem": "", "row": None, "undated": False}
        if str(c.get("status") or "") != "yes":
            out["problem"] = "none"
            return out
        if str(c.get("source") or "").strip().lower() == AGENT_REPORTED:
            out["problem"] = "reported"
            return out
        ref = str(c.get("wording_ref") or "").strip()
        if not ref:
            out["problem"] = "no_ref"
            return out
        fit = None
        if self.data_dir:
            try:
                rows = _data.consent_wording_rows(self.data_dir)
            except Exception:  # noqa: BLE001  can't read it: can't prove it
                rows = None
            fit = _data.wording_fit(rows, ref, c.get("date") or "", str(c.get("source") or ""))
            if fit["problem"] in ("list_unreadable", "not_on_list"):
                return fit
        if not str(c.get("date") or "").strip():
            out["problem"] = "no_date"
            return out
        return fit or out

    def _dnc_by_hand_ok(self, channel: str) -> bool:
        """If they said yes to this channel, would a text by hand clear Do Not Call? (Their word doesn't clear a listing.)"""
        if self._blocked_on(channel):
            return False
        verdict = self._dnc_verdict(channel, {"status": "yes", "source": AGENT_REPORTED})
        return not (verdict and verdict[1] == "blocked")

    # ------------------------------------------------------------ 3. opt-out

    def _stop(self, channel: Optional[str] = None) -> dict:
        """Where this person stands on one channel after every opt-out (decision D10), cached per channel:
        {"all": every message there is stopped, service included, "marketing": marketing and sales there are
        stopped, "by": the stop that decides (its channel, time and words), "note": plain words}.

        A stop on texts, WhatsApp or calls stops every message on that channel and all marketing on every channel.
        An email unsubscribe stops email marketing only. "Don't contact me at all" (channel all) stops everything. A
        record with status opted_out stops what the dated stops in the logs stopped (a text STOP that set it reads as a
        stop on texts), or everything when there's none. An item that says opted_out itself stops everything. A later
        granted line on a channel reopens that channel only.
        """
        ch = ITEM_ALIASES.get(channel or self.channel, channel or self.channel)
        ch = "call" if ch == "voicemail" else ch
        if ch in self._stops:
            return self._stops[ch]
        st = {"all": False, "marketing": False, "by": None, "note": ""}
        rec = self.rec
        # What came with the item can only make it stricter.
        if bool(rec.get("opted_out")) or str(rec.get("status") or "").strip().lower() == "opted_out":
            st.update({"all": True, "by": {"channel": "all", "kind": "item"}})
        for ich, c in self.item_consent.items():
            if _norm_status(c.get("status")) == "revoked":
                eff = _stop_effect("call" if ich == "voicemail" else ich, ch)
                if eff == "all":
                    st["all"] = True
                if eff:
                    st["marketing"] = True
                    st["by"] = st["by"] or {"channel": ich, "kind": "item"}
        if self.data_dir and (self.who is not None or self.person or self.person_key()):
            person = self.who if self.who is not None else self.person
            try:
                found = _data.opt_out_status(self.data_dir, ch, person=person, person_id=rec.get("person_id"),
                                             phone=rec.get("phone"), email=rec.get("email"))
                if found is None:  # an older records.py: any opt-out anywhere stops everything (the strict answer)
                    if _data.is_opted_out(self.data_dir, person_id=rec.get("person_id"), phone=rec.get("phone"),
                                          email=rec.get("email")):
                        st.update({"all": True, "by": st["by"] or {"channel": "all", "kind": "log"}})
                else:
                    if found.get("all_messages"):
                        st["all"] = True
                    asked = str(self.item.get("asked_for") or "").strip()
                    one_person = not self.item.get("recipients") and not self.item.get("newsletter")
                    asked_ok = asked and one_person and str(self.item.get("purpose") or "").strip().lower() in (
                        "quote", "follow_up", "service", "reminder")
                    if (found.get("marketing") and not found.get("all_messages") and found.get("preferred_open")
                            and asked_ok):
                        # Owner decision 2026-11-22 (N6): their stop's own words named this channel as the one to
                        # use instead, and this is the thing they asked for there. Only that goes; the sales
                        # and marketing ban stays for everything else on this channel.
                        st["note"] = ("They stopped another channel and asked for this one instead, so only what "
                                      "they asked for (%s) can go here." % asked[:80])
                        self.run.add("ASKED_FOR_ONLY", "note",
                                     "Only what they asked for can go here: %s." % asked[:80])
                    elif found.get("marketing"):
                        st["marketing"] = True
                        st["by"] = found.get("by") or st["by"]
                        st["note"] = str(found.get("note") or "")
                    if found.get("reopened"):
                        st["reopened"] = found.get("reopened")
            except _data.Unreadable as exc:
                # Can't tell: nothing gets through, and the unreadable file is the reason given.
                self._unreadable(exc)
                self.optout_unknown = True
                st.update({"all": True})
        if st["all"]:
            st["marketing"] = True
        self._stops[ch] = st
        return st

    def _is_client(self) -> bool:
        """Someone who has bought from the agent: a household record or a purchase date on file."""
        if (self.person or {}).get("source") == "household":
            return True
        if any(r.get("source") == "household" for r in (getattr(self.who, "records", None) or [])):
            return True
        return bool(tk.parse_date(self.rec.get("last_purchase_date")))

    def _service_ok(self) -> bool:
        """A service message or reminder to an existing client (D10: it still goes on a channel they didn't opt out of)."""
        return self.purpose in SERVICE_PURPOSES and self._is_client()

    def _blocked_on(self, channel: str) -> bool:
        """Would an opt-out stop a message with this purpose on this channel?"""
        st = self._stop(channel)
        return bool(st["all"] or (st["marketing"] and not self._service_ok()))

    def opted_out(self) -> bool:
        """Does an opt-out stop this message (this channel, this purpose)? Decision D10."""
        return self._blocked_on(self.channel)

    def _agent_day(self, stamp) -> str:
        """The day a log time fell on in the agent's own time zone (2026-11-12), so a stop recorded at the end
        of Nov 12 Eastern (stored as 2026-11-13T04:59:59Z) reads as Nov 12. A time with no zone is shown as written."""
        text = str(stamp or "").strip()
        dt = tk.parse_when(text)
        if dt is None or dt.tzinfo is None:
            return text[:10]
        zone = rules_mod.agent_time_zone(self.data_dir) if self.data_dir else ""
        if zone:
            return tk.to_local(dt, zone)[0].strftime("%Y-%m-%d")
        try:
            return dt.astimezone().strftime("%Y-%m-%d")  # no zone on their profile: this computer's, as the tools read it
        except (OSError, OverflowError, ValueError):
            return text[:10]

    def _stop_words(self, channel: str) -> tuple:
        """(what they opted out of, what that stops) in plain words, for this channel."""
        st = self._stop(channel)
        by = st.get("by") or {}
        bch = str(by.get("channel") or "all").lower()
        when = self._agent_day(by.get("time"))
        said = str(by.get("text") or "").strip()
        bits = [b for b in (("\"%s\"" % said) if said and len(said) <= 40 and by.get("kind") in ("opt_out", "revoked") else "",
                            ("on " + when) if when else "") if b]
        detail = (" (" + ", ".join(bits) + ")") if bits else ""
        word = {"sms": "texts", "call": "calls", "voicemail": "calls", "whatsapp": "WhatsApp", "email": "your email"}.get(bch, "")
        if bch == "all" or not word:
            return ("asked not to be contacted at all%s" % detail, "That stops every message to them, on every channel.")
        if bch == "email":
            return ("unsubscribed from %s%s" % (word, detail), "That stops marketing email to them. Service email about their own policy can still go.")
        here = {"sms": "text", "call": "call", "voicemail": "call", "whatsapp": "WhatsApp message"}.get(bch, "message")
        return ("opted out of %s%s" % (word, detail),
                "That stops every %s to them, service included, and all marketing to them on every channel." % here)

    def opt_out_check(self):
        if not (self.one_to_one or self.channel == "linkedin"):
            return
        st = self._stop(self.channel)
        if self.optout_unknown:
            return  # the unreadable file is already the blocking reason
        if self.opted_out():
            what, stops = self._stop_words(self.channel)
            extra = ""
            if not st["all"] and self.purpose in SERVICE_PURPOSES and not self._is_client():
                extra = " A service message can still go to a client on a channel they didn't opt out of, but they aren't your client yet."
            self.run.add("OPTED_OUT", "blocked",
                         "This person %s. %s%s" % (what, stops, extra),
                         "Don't send it. If they ask to hear from you again on this channel, log their new consent for this channel "
                         "first (a granted line dated after the opt-out, with where it came from), then check again.")
        elif st["marketing"] and self.automated and str(self.item.get("template_id") or "").strip():
            # Added 2026-11-22 (client-care review, must-fix 2): an approved template that goes without asking
            # each time never goes to anyone with a standing stop, on any channel, even as a service reminder.
            what, _stops = self._stop_words(self.channel)
            self.run.add("AUTO_STOP_ON_FILE", "blocked",
                         "They %s. An approved template doesn't go on its own to anyone with a stop on file." % what,
                         "Don't send it automatically. A service message about their own policy can still go, written "
                         "and sent by you, on a channel they didn't stop.")
        elif st["marketing"]:
            what, _stops = self._stop_words(self.channel)
            self.run.add("OPT_OUT_SERVICE_ONLY", "note",
                         "They %s. This is a service message to your client on a channel they didn't opt out of, so it can go. "
                         "Keep it to their own policy: no offers, quotes or new coverage." % what)

    # ------------------------------------------------------------ 4. Do Not Call

    def _dnc_verdict(self, channel: Optional[str] = None, consent: Optional[dict] = None):
        """(code, severity, message, fix) when Do Not Call stops this, or a note, else None.

        channel and consent let the consent check ask "would a call or a text
        the agent sends by hand get through Do Not Call?" before it suggests one.
        """
        channel = channel or self.channel
        if channel not in DNC_CHANNELS:
            return None
        dnc = str(self.rec.get("dnc_status") or "").strip().lower()
        if dnc == "internal":
            return ("DNC_INTERNAL", "blocked",
                    "They asked you not to call. That can't be undone by a past purchase or inquiry.",
                    "Don't call or text them.")
        if not self.solicitation:
            return None
        if dnc in ("national", "state", "both", "yes", "listed"):
            today = self.local_today()
            fed = rules_mod.federal(self.rules)
            purchase = tk.parse_date(self.rec.get("last_purchase_date"))
            inquiry = tk.parse_date(self.rec.get("last_inquiry_date"))
            p_months, i_months = int(fed.get("ebr_purchase_months", 18)), int(fed.get("ebr_inquiry_months", 3))
            if purchase and purchase <= today < tk.add_months(purchase, p_months) or purchase and purchase > today:
                return None
            if inquiry and inquiry <= today < tk.add_months(inquiry, i_months) or inquiry and inquiry > today:
                return None
            if consent is None:
                consent = self.consent_rec if (self.consent_rec and channel == self.channel) else \
                    self._consent("call" if channel == "voicemail" else channel)
            c = consent
            # Written consent means a wording they agreed to on record. A spoken yes or a START text (a source and
            # no wording reference) is fine for a message sent by hand, never past a Do Not Call listing (D10).
            # Decision D19: the reference has to be on the list, and that wording in use when and where they agreed.
            written = bool(str(c.get("wording_ref") or "").strip()) and str(c.get("source") or "").strip().lower() != AGENT_REPORTED \
                and self._written_problem(c) in ("", "no_date")
            if c.get("status") == "yes" and written:
                return ("DNC_CONSENT", "note",
                        "This number is on a Do Not Call list, but they gave written consent, so you can reach out.", "")
            which = "a state" if dnc == "state" else "the national"
            detail = []
            if inquiry:
                detail.append("their last inquiry was %s" % inquiry.isoformat())
            if purchase:
                detail.append("their last purchase was %s" % purchase.isoformat())
            return ("DNC_NO_EBR", "blocked",
                    "This number is on %s Do Not Call list and there's no current business relationship (a purchase in the last %d months or an inquiry in the last %d months)%s."
                    % (which, p_months, i_months, ("; " + " and ".join(detail)) if detail else ""),
                    "Don't call or text it for sales. If they reach out to you, that opens a new %d-month window." % i_months)
        if dnc in ("", "unknown"):
            extra = ""
            if self.state and rules_mod.has_state_dnc(self.rules, self.state):
                extra = " %s has its own state list too." % _state_name(self.state)
            return ("DNC_UNKNOWN", "note",
                    "I don't know if this number is on a Do Not Call list. Scrub it before sales calls or texts." + extra, "")
        return None

    def dnc_check(self):
        verdict = self._dnc_verdict()
        if verdict:
            code, sev, msg, fix = verdict
            self.run.add(code, sev, msg, fix)

    # ------------------------------------------------------------ 5. hours

    def _window(self, local_date) -> tuple:
        fed = rules_mod.federal(self.rules)
        start = tk.parse_hhmm((fed.get("call_window_local") or ["08:00", "21:00"])[0])
        end = tk.parse_hhmm((fed.get("call_window_local") or ["08:00", "21:00"])[1])
        sr = rules_mod.state_rule(self.rules, self.state)
        why = "federal rules allow %s to %s" % (tk.fmt_time(start), tk.fmt_time(end))
        s2, e2 = tk.parse_hhmm(sr.get("call_start")), tk.parse_hhmm(sr.get("call_end"))
        if self.solicitation and local_date.weekday() == 6 and sr.get("sunday_window"):
            s2 = tk.parse_hhmm(sr["sunday_window"][0])
            e2 = tk.parse_hhmm(sr["sunday_window"][1])
        state_tighter = (s2 and s2 > start) or (e2 and e2 < end)
        if s2 and s2 > start:
            start = s2
        if e2 and e2 < end:
            end = e2
        if state_tighter:
            why = "%s allows %s from %s to %s" % (_state_name(self.state), "sales calls and texts" if self.solicitation else "calls and texts",
                                                  tk.fmt_time(start), tk.fmt_time(end))
        override = (self.profile or {}).get("quiet_hours_override")
        o_start = o_end = None
        if isinstance(override, list) and len(override) == 2:
            o_start, o_end = tk.parse_hhmm(override[0]), tk.parse_hhmm(override[1])
        elif isinstance(override, str) and "-" in override:
            a, b = override.split("-", 1)
            o_start, o_end = tk.parse_hhmm(a), tk.parse_hhmm(b)
        if o_start and o_start > start:
            start, why = o_start, "your own hours are %s to %s" % (tk.fmt_time(o_start), tk.fmt_time(o_end or end))
        if o_end and o_end < end:
            end, why = o_end, "your own hours are %s to %s" % (tk.fmt_time(o_start or start), tk.fmt_time(o_end))
        if self.strict:
            s_start, s_end = tk.parse_hhmm(STRICT_HOURS[0]), tk.parse_hhmm(STRICT_HOURS[1])
            if s_start > start or s_end < end:
                start, end = max(start, s_start), min(end, s_end)
                why = ("your compliance profile isn't finished, so I'm using the safest hours, %s to %s their time"
                       % (tk.fmt_time(start), tk.fmt_time(end)))
        return start, end, why

    def hours_check(self):
        if self.channel not in PHONE_CHANNELS:
            return
        if not self.state and not self.rec.get("time_zone"):
            if self.one_to_one and not self.unreadable and not any(
                    r["code"] in ("UNKNOWN_RECIPIENT", "IDENTITY_MISMATCH") and r["severity"] == "blocked" for r in self.run.reasons):
                self._hours_anywhere()
            return
        zones = self.zones()
        if not zones:
            self.run.add("UNKNOWN_STATE", "warn" if not self.automated else "blocked",
                         "I don't have a time zone for %s, so I can't check the hours." % (self.state or "this state"),
                         "Add their time zone to their record.")
            return
        moment = self.moment()
        sr = rules_mod.state_rule(self.rules, self.state)
        sev = "blocked" if (self.solicitation or self.automated) else "warn"
        for i, zone in enumerate(zones):
            local, exact = tk.to_local(moment, zone)
            self.approx_time = self.approx_time or not exact
            start, end, why = self._window(local.date())
            if i == 0:
                self.window_info = self._window_info(local, zone, sr)
            part = "" if i == 0 else " in the part of %s on %s time" % (_state_name(self.state), zone.split("/")[-1].replace("_", " "))
            if i and zone not in rules_mod.zones_for(self.rules, self.state):
                other = next((st for st in self.more_states if zone in rules_mod.zones_for(self.rules, st)), "")
                part = " in %s, the other state on their records," % _state_name(other) if other else part
            if self.solicitation and local.weekday() == 6 and sr.get("sunday_calls") is False:
                self.run.add("OUTSIDE_HOURS", "blocked",
                             "%s doesn't allow sales calls or texts on Sundays." % _state_name(self.state),
                             "Schedule it for Monday after %s their time." % tk.fmt_time(start), local_time=local.isoformat(timespec="minutes"))
                break
            if self.solicitation and sr.get("no_calls_on_holidays"):
                hol = tk.federal_holidays(local.year).get(local.date())
                if hol:
                    self.run.add("OUTSIDE_HOURS", "blocked",
                                 "%s doesn't allow sales calls or texts on holidays, and it's %s." % (_state_name(self.state), hol),
                                 "Schedule it for the next business day.", local_time=local.isoformat(timespec="minutes"))
                    break
            if not (start <= local.time() < end):
                self.run.add("OUTSIDE_HOURS", sev,
                             "It'll be %s%s when this goes out, and %s." % (tk.fmt_time(local), part or (" in " + _state_name(self.state)), why),
                             "Schedule it between %s and %s their time." % (tk.fmt_time(start), tk.fmt_time(end)),
                             local_time=local.isoformat(timespec="minutes"))
                break
        if self.window_info is not None:
            self.window_info["inside"] = not any(r["code"] == "OUTSIDE_HOURS" for r in self.run.reasons)
        if self.approx_time:
            self.run.add("TIMEZONE_APPROX", "note",
                         "This computer is missing its time zone data, so I worked out their local time from a fixed table. It can be off by an hour around daylight saving changes.")

    def _hours_anywhere(self):
        """No state and no time zone (decision D15): the federal 8 am to 9 pm applies wherever they are, so the moment
        has to be inside those hours in every US time zone. Blocked for a sales or automated send, else a warn."""
        moment = self.moment()
        fed = rules_mod.federal(self.rules)
        start = tk.parse_hhmm((fed.get("call_window_local") or ["08:00", "21:00"])[0])
        end = tk.parse_hhmm((fed.get("call_window_local") or ["08:00", "21:00"])[1])
        sev = "blocked" if (self.solicitation or self.automated) else "warn"
        for zone in US_ZONES:
            local, exact = tk.to_local(moment, zone)
            self.approx_time = self.approx_time or not exact
            if not (start <= local.time() < end):
                self.run.add("OUTSIDE_HOURS", sev,
                             "I don't know where they are, and it'll be %s on %s time when this goes out. Federal rules allow calls and texts "
                             "from %s to %s their time." % (tk.fmt_time(local), _ZONE_WORDS.get(zone, zone), tk.fmt_time(start), tk.fmt_time(end)),
                             "Add their state to their record so I can check their own hours. Until then, send it when it's between %s and %s "
                             "in every US time zone." % (tk.fmt_time(start), tk.fmt_time(end)),
                             local_time=local.isoformat(timespec="minutes"))
                return

    def _allowed_on(self, day, sr: dict):
        """(start, end) allowed on that local date, or None when the state bans sales calls that day."""
        if self.solicitation and day.weekday() == 6 and sr.get("sunday_calls") is False:
            return None
        if self.solicitation and sr.get("no_calls_on_holidays") and tk.federal_holidays(day.year).get(day):
            return None
        start, end, _ = self._window(day)
        return start, end

    def _earliest_local(self, local: datetime, sr: dict) -> Optional[datetime]:
        """The first allowed local time at or after `local` (naive, their wall clock), within a week."""
        if local.second or local.microsecond:
            local = local.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for add in range(0, 8):
            day = local.date() + timedelta(days=add)
            allowed = self._allowed_on(day, sr)
            if not allowed:
                continue
            start, end = allowed
            if add == 0:
                if start <= local.time() < end:
                    return local
                if local.time() >= end:
                    continue
            return datetime.combine(day, start)
        return None

    def _earliest_utc(self, from_utc: datetime, zones: Optional[List[str]] = None) -> Optional[datetime]:
        """The first time at or after from_utc that's inside the allowed hours everywhere in their state (every zone)."""
        zones = zones or self.zones()
        if not zones:
            return None
        sr = rules_mod.state_rule(self.rules, self.state)
        t = from_utc
        for _ in range(12):
            latest = t
            for zone in zones:
                local, _exact = tk.to_local(t, zone)
                found = self._earliest_local(local, sr)
                if found is None:
                    return None
                as_utc, _exact = tk.from_local(found, zone)
                if as_utc > latest:
                    latest = as_utc
            if latest == t:
                return t
            t = latest
        return None

    def _second_zone_why(self, start: datetime) -> str:
        """When the earliest time is later than their own zone alone would allow because part of the state is in
        another zone, say why: "That's 9 am Eastern so it's 8 am in the panhandle, which is on Central time." """
        zones = self.zones()
        if len(zones) < 2 or self.earliest_utc is None:
            return ""
        alone = self._earliest_utc(start, zones=[zones[0]])
        if alone is None or self.earliest_utc <= alone:
            return ""
        sr = rules_mod.state_rule(self.rules, self.state)
        for zone in zones[1:]:
            local, _exact = tk.to_local(self.earliest_utc, zone)
            allowed = self._allowed_on(local.date(), sr)
            if allowed and local.time() == allowed[0]:
                mine = tk.to_local(self.earliest_utc, zones[0])[0]
                first, other = _ZONE_WORDS.get(zones[0], zones[0].split("/")[-1].replace("_", " ")), \
                    _ZONE_WORDS.get(zone, zone.split("/")[-1].replace("_", " "))
                where = _ZONE_PLACES.get((self.state, zone))
                place = ("%s, which is on %s time" % (where, other)) if where else \
                    ("the part of %s on %s time" % (_state_name(self.state), other))
                return ("That's %s %s so it's %s in %s. I don't know which part of %s they're in, so I'm going by the later start."
                        % (tk.fmt_time(mine), first, tk.fmt_time(local), place, _state_name(self.state)))
        return ""

    def _local_words(self, when_utc: datetime) -> str:
        """"Tue 2026-11-17 9:10 am", in their first time zone."""
        zones = self.zones()
        local = tk.to_local(when_utc, zones[0])[0] if zones else when_utc
        return local.strftime("%a %Y-%m-%d ") + tk.fmt_time(local)

    def _window_info(self, local: datetime, zone: str, sr: dict) -> dict:
        """The allowed hours on the send day, in their local time. earliest_ok is filled in at the end (finalize),
        once every rule that depends on the time (hours, Sundays, holidays, call limits) has had its say."""
        today = self._allowed_on(local.date(), sr)
        return {"zone": zone, "local_time": local.strftime("%a %Y-%m-%d ") + tk.fmt_time(local),
                "allowed_today": ("%s to %s" % (tk.fmt_time(today[0]), tk.fmt_time(today[1]))) if today else "none (no sales calls or texts that day)",
                "inside": bool(today and today[0] <= local.time() < today[1])}

    def summary_lines(self, out: dict) -> List[str]:
        """Short plain lines for the checks that came out fine, for the reply ("She agreed to texts on ...").

        Always worked out, even when the result is blocked: what did check out
        is part of every reply.
        """
        codes = {r.get("code") for r in out.get("reasons", [])} | {n.get("code") for n in out.get("notes", []) or []}
        lines = []
        if self.one_to_one:
            if self.consent_status == "yes" and "NO_CONSENT" not in codes:
                c = self.consent_rec or {}
                what = {"sms": "texts", "whatsapp": "WhatsApp messages", "email": "email", "call": "calls", "voicemail": "calls"}.get(self.channel, "this")
                bits = [b for b in (str(c.get("date") or "").strip()[:10], str(c.get("source") or "").strip().replace("_", " "),
                                    ("wording " + str(c.get("wording_ref")).strip()) if str(c.get("wording_ref") or "").strip() else "") if b]
                lines.append("Consent for %s is on record%s." % (what, (" (" + ", ".join(bits) + ")") if bits else ""))
        if self.one_to_one or self.channel == "linkedin":
            if "OPTED_OUT" not in codes and not self.optout_unknown and not self.unreadable and (self.one_to_one or self.rec) \
                    and not self._stop(self.channel)["marketing"]:
                lines.append(self._no_optout_line())
        if self.one_to_one and self.channel in DNC_CHANNELS and str(self.rec.get("dnc_status") or "").strip().lower() == "clear":
            lines.append("Not on a Do Not Call list.")
        lines += self._licensed_lines(codes)
        if self.window_info and self.window_info.get("inside") and "OUTSIDE_HOURS" not in codes:
            lines.append("%s their time is inside the allowed hours (%s)." % (self.window_info["local_time"], self.window_info["allowed_today"]))
        if self.channel in DNC_CHANNELS and self.solicitation and "CALL_CAP" not in codes and self.state:
            cap = rules_mod.state_rule(self.rules, self.state).get("max_sales_calls_24h")
            if cap and not self.cap_times_unknown and (self.data_dir or self.item.get("recent_sales_touch_times") is not None
                                                       or self.item.get("recent_sales_touches_24h") is not None):
                chans = [str(c).lower() for c in (rules_mod.state_rule(self.rules, self.state).get("cap_channels") or ["call", "sms", "voicemail"])]
                lines.append("Under %s's limit of %s sales %s in any 24 hours." % (_state_name(self.state), cap, _cap_words(chans)))
        content_codes = {"SENSITIVE_DATA", "BANNED_CLAIM", "IUL_INVESTMENT", "TAX_LEGAL_ADVICE", "INCOME_CLAIM", "UNLICENSED_ACTIVITY", "UNLICENSED_PAY", "REWRITE_INCOMPLETE"}
        if (self.original_text or self.original_subject) and not codes & content_codes:
            lines.append("No promises, private details or tax advice in the words.")
        if self.channel == "ad":
            ad = self.item.get("ad") if isinstance(self.item.get("ad"), dict) else {}
            if str(ad.get("platform") or "").strip().lower() in META_PLATFORMS and "AD_CATEGORY" not in codes:
                lines.append("It runs under Meta's Financial Products and Services ad category.")
            if isinstance(ad.get("targeting"), dict) and ad.get("targeting") and "AD_TARGETING" not in codes:
                lines.append("The targeting stays inside what that ad category allows.")
        if self.channel in ("page", "form", "ad") and "form_consent" in self.run.checks and "FORM_CONSENT" not in codes and self._has_form():
            lines.append("The lead form has full consent wording on it." if self.channel == "ad" else
                         "The form has full consent wording next to it.")
        if self.channel == "page" and "CA" in self.states_involved() and "LICENSE_DISCLOSURE" not in codes:
            lines.append("Your California license number is on the page.")
        if self.channel == "linkedin" and not any(r.get("code") == "LINKEDIN_DRAFT_ONLY" for r in out.get("reasons", [])):
            lines.append("It stays a draft for you to send yourself on LinkedIn.")
        if self.item.get("gift") and not codes & {"GIFT_CAP", "GIFT_CONDITIONED"}:
            lines.append("The gift is within the cap and not tied to anyone buying.")
        return lines

    def _no_optout_line(self) -> str:
        """The opt-out line for checked_ok when no stop reaches this message. "No opt-out on record." only when
        that's true: a channel reopened by new consent, or an email unsubscribe that doesn't reach a text or a
        call, says so instead (iteration 9)."""
        if not self.data_dir:
            return "No opt-out in what I was given."
        here = "call" if self.channel == "voicemail" else self.channel
        if here not in ("sms", "call", "email", "whatsapp"):
            return "No opt-out on record."
        reopened = self._stop(here).get("reopened")
        others = [c for c in ("sms", "call", "whatsapp", "email") if c != here]
        if not self._whatsapp_used():
            others = [c for c in others if c != "whatsapp"]
        plural = {"sms": "texts", "call": "calls", "whatsapp": "WhatsApp", "email": "email"}
        if reopened:
            day = self._agent_day(reopened.get("time"))
            first = {"sms": "Texts were", "call": "Calls were", "whatsapp": "WhatsApp was", "email": "Email was"}[here]
            line = "%s reopened by new consent%s" % (first, (" on " + day) if day else "")
            stopped = [plural[c] for c in others if self._stop(c)["all"]]
            if stopped:
                return "%s; %s stay%s stopped." % (line, _and_list(stopped), "s" if len(stopped) == 1 and stopped[0] in ("email", "WhatsApp") else "")
            marketing = [plural[c] for c in others if self._stop(c)["marketing"]]
            if marketing:
                return "%s; marketing on %s stays stopped." % (line, _and_list(marketing))
            return line + "."
        if here != "email" and self._stop("email")["marketing"] and not self._stop("email")["all"]:
            return "They unsubscribed from marketing email, which doesn't cover %s." % plural[here]
        return "No opt-out on record."

    def _whatsapp_used(self) -> bool:
        """Does the agent use WhatsApp (settings.json whatsapp.enabled)? Only then is it named in the opt-out line."""
        try:
            wa = rules_mod._settings(self.data_dir).get("whatsapp") if self.data_dir else None
        except Exception:  # noqa: BLE001  a settings problem never changes a check result
            return False
        return isinstance(wa, dict) and wa.get("enabled") is True

    def _licensed_lines(self, codes: set) -> List[str]:
        """"You're licensed in Pennsylvania." for a person; for a post, ad, page or LinkedIn post, every state it's aimed at."""
        if codes & {"LICENSED_STATES_UNKNOWN"}:
            return []
        try:
            lic = rules_mod.licensed_states(self.data_dir, self.item, self.moment())
        except Exception:  # noqa: BLE001
            lic = None
        if not lic:
            return []
        if self.one_to_one or (self.channel == "linkedin" and self.state):
            if self.state and self.state in lic:
                return ["You're licensed in %s." % _state_name(self.state)]
            return []
        targets = self.states_involved()
        covered = [s for s in targets if s in lic]
        if not covered:
            return []
        word = {"post": "post", "ad": "ad", "page": "page", "form": "form", "linkedin": "post"}.get(self.channel, "message")
        if len(covered) == len(targets):
            return ["You're licensed in %s, where this %s is aimed." % (_states_phrase(covered), word)]
        return ["You're licensed in %s." % _states_phrase(covered)]

    def _has_form(self) -> bool:
        page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
        if page.get("forms") or self.channel == "form":
            return True
        if self.channel == "ad":
            return self.lead_forms_safe()
        return bool(_form_collects(None, str(page.get("html") or "") + "\n" + (self.text or "")))

    # ------------------------------------------------------------ 6. frequency

    def frequency_check(self):
        """CALL_CAP: a state's limit on sales calls, texts and voicemails to one person in any rolling 24 hours.

        The window rolls: each touch counts for a full 24 hours after it's made,
        and this send would be one more. When the cap is reached, the earliest
        time is when enough of those touches are more than 24 hours old.
        """
        if self.channel not in PHONE_CHANNELS or not self.solicitation:
            return
        info = self._cap_info()
        if info is None or self.channel not in info["channels"]:
            return
        cap, cap_channels = info["cap"], info["rule_channels"]
        if info.get("unreadable") is not None:
            exc = info["unreadable"]
            self.cap_times_unknown = True
            self.run.add("CALL_CAP", "blocked",
                         "%s allows %d sales %s to one person in any 24 hours, and I can't read your touch log (%s) to count the recent ones. %s "
                         "I'm holding this until I can count them."
                         % (_state_name(self.state), cap, _cap_words(cap_channels), getattr(exc, "rel", "logs/touch-log.csv"),
                            exc.plain() if hasattr(exc, "plain") else ""),
                         exc.fix() if hasattr(exc, "fix") else "Check logs/touch-log.csv and try again.",
                         file=getattr(exc, "rel", "logs/touch-log.csv"))
            return
        if info["count"] is None:
            self.run.add("CALL_CAP", "note",
                         "%s allows %d sales %s to one person in any 24 hours. I couldn't count the recent ones, so keep an eye on it."
                         % (_state_name(self.state), cap, _cap_words(cap_channels).replace(" and ", " or ")))
            return
        count = info["count"]
        self.cap_times_unknown = info["times_unknown"]
        if info["clear_utc"] is None:
            return
        self.cap_extra = info["extra"]  # touches beyond the cap; 0 means the oldest one aging out is enough
        self.cap_clear_utc = info["clear_utc"]
        what = _cap_words(cap_channels)
        self.run.add("CALL_CAP", "blocked",
                     "%s allows %d sales %s to the same person in any 24 hours, and there have already been %d in the 24 hours before this one.%s"
                     % (_state_name(self.state), cap, what, count,
                        " A WhatsApp message counts as a text." if self.channel not in cap_channels else ""),
                     "It's a rolling 24 hours, not a calendar day. Each touch counts for a full 24 hours after it's made, "
                     "and every extra %s counts too.%s" % (_cap_words(cap_channels, one=True), CAP_WAIT))

    def _cap_info(self) -> Optional[dict]:
        """The state's call cap for this person, whatever channel this item is on. None when no cap applies.

        {"cap", "channels" (what it holds: the rules' list, plus WhatsApp when texts count, since a WhatsApp
        message is a text too), "rule_channels" (the rules' own list, for the words), "count" (None when we
        couldn't count), "times_unknown", "extra", "clear_utc" (None while under the cap)}.
        Only sales touches count, so a service message never hits it.
        """
        if getattr(self, "_cap_cache", None) is not None:
            return self._cap_cache or None
        self._cap_cache = {}
        if not self.solicitation or not self.state:
            return None
        sr = rules_mod.state_rule(self.rules, self.state)
        cap = sr.get("max_sales_calls_24h")
        if not cap:
            return None
        cap = int(cap)
        rule_channels = [str(c).lower() for c in (sr.get("cap_channels") or ["call", "sms", "voicemail"])]
        channels = list(rule_channels) + (["whatsapp"] if "sms" in rule_channels and "whatsapp" not in rule_channels else [])
        info = {"cap": cap, "channels": channels, "rule_channels": rule_channels, "count": None,
                "times_unknown": False, "extra": 0, "clear_utc": None}
        moment = self.moment()
        since = moment - timedelta(hours=24)
        times: Optional[List[datetime]] = None
        if self.data_dir and self.person_key():
            keys = [self.rec.get("person_id"), self.rec.get("phone"), self.rec.get("email")]
            try:
                times = _data.touch_times(self.data_dir, keys, channels + (["text"] if "sms" in channels else []),
                                          None, since, rules_mod.agent_time_zone(self.data_dir),
                                          purpose_ok=is_sales_purpose, person=self.who)
            except _data.Unreadable as exc:
                self._unreadable(exc)
                info["unreadable"] = exc
                self._cap_cache = info
                return info
        given = self._given_touch_times(since)
        if given is not None:
            times = sorted(set((times or []) + given))
        manual = self.item.get("recent_sales_touches_24h", self.rec.get("recent_sales_touches_24h"))
        try:
            manual = int(manual) if manual is not None else None
        except (TypeError, ValueError):
            manual = None
        if times is None and manual is None:
            self._cap_cache = info
            return info
        known = times or []
        count = len(known)
        if manual is not None and manual > count:
            count = manual
            info["times_unknown"] = True
        info["count"] = count
        if count >= cap:
            info["extra"] = count - cap
            if info["times_unknown"]:
                # We don't know when they were, so count the newest as just now.
                info["clear_utc"] = moment + timedelta(hours=24)
            else:
                # Enough of them have to age out that one more makes no more than the cap.
                info["clear_utc"] = known[count - cap] + timedelta(hours=24)
                info["times"] = list(known)
        self._cap_cache = info
        return info

    def _cap_hold(self) -> Optional[dict]:
        """When the call cap holds this person right now: {"channels", "words" (their local time it clears and the
        hours allow), "sentence"}. None when it doesn't."""
        try:
            info = self._cap_info()
        except Exception:  # noqa: BLE001  can't tell: the routes stand as they are
            return None
        if not info or info.get("clear_utc") is None:
            return None
        start = max(self.moment(), info["clear_utc"])
        earliest = None
        if self.zones():
            try:
                earliest = self._earliest_utc(start)
            except Exception:  # noqa: BLE001
                earliest = None
        words = self._local_words(earliest or start)
        sentence = ("%s's limit of %d sales %s to one person in any 24 hours is used up, so no sales %s to them "
                    "until %s their time."
                    % (_state_name(self.state), info["cap"], _cap_words(info["rule_channels"]),
                       _cap_words(info["channels"], one=True), words))
        return {"channels": info["channels"], "words": words, "sentence": sentence}

    def _given_touch_times(self, since: datetime) -> Optional[List[datetime]]:
        """recent_sales_touch_times on the item (ISO times; no zone means their local time), when there's no touch log."""
        raw = self.item.get("recent_sales_touch_times", self.rec.get("recent_sales_touch_times"))
        if not isinstance(raw, list):
            return None
        out = []
        zones = self.zones()
        for v in raw:
            when = tk.parse_when(v)
            if when is None:
                continue
            if when.tzinfo is None:
                when = tk.from_local(when, zones[0])[0] if zones else when.replace(tzinfo=timezone.utc)
            when = when.astimezone(timezone.utc)
            if when > since:
                out.append(when)
        return out

    # ------------------------------------------------------------ 7. content

    def content_check(self):
        if not self.text and not self.subject:
            return
        names, story_ok = self._content_people()
        new_text, findings = content.check_text(self.text, self.channel, self.purpose, names=names, story_ok=story_ok)
        new_subject, sfind = content.check_text(self.subject, self.channel, self.purpose, names=names, story_ok=story_ok)
        self.text, self.subject = new_text, new_subject
        seen = set()
        for f in findings + sfind:
            key = (f["code"], f["severity"], f["message"])
            if key in seen:
                continue
            seen.add(key)
            extra = {"found": f.get("found")} if f.get("found") else {}
            self.run.add(f["code"], f["severity"], f["message"], f.get("fix", ""), **extra)
        self._recruit_check()
        if self.data_dir:
            self._writing_number_check()
        if self.channel == "voicemail" and _VOICEMAIL_PRIVATE.search(self.text or ""):
            # Anyone at that number may hear a voicemail (a spouse, a coworker, a shared phone), so money and
            # application details stay out of it (added 2026-11-22, follow-up gate item 13).
            self.run.add("VOICEMAIL_PRIVATE", "warn",
                         "A voicemail can be heard by anyone at that number, and this one mentions money or an "
                         "application (a premium, a dollar amount or application details).",
                         "Keep the voicemail to their name, yours, your number and a reason to call back; talk "
                         "about the details when you reach them.")
        if self.channel == "sms" and self.solicitation and not _STOP_LANGUAGE.search(self.text or ""):
            if self.automated and self.item.get("template_id"):
                self.run.add("OPT_OUT_LANGUAGE", "warn", "Automated sales texts need to say how to stop them, and this template doesn't.",
                             "Add \"Reply STOP to opt out.\" to the template and approve it again.")
            elif self.automated:
                self.text = (self.text.rstrip() + " Reply STOP to opt out.").strip()
                self.run.add("OPT_OUT_LANGUAGE", "fixed", "Automated sales texts need to say how to stop them. I added \"Reply STOP to opt out.\"", "")
            elif self._first_text_to_a_lead():
                self.run.add("OPT_OUT_LANGUAGE", "note", "First texts to a new lead should say how to stop, like \"Reply STOP to opt out.\"")
        if self.channel == "email" and self.purpose in ("marketing", "education") and self._is_bulk_email():
            self._can_spam_check()
        elif self.channel == "email" and self.purpose == "marketing":
            # CAN-SPAM covers every commercial email, even one written to one person. Thank-yous and
            # policy service (purpose service or reminder) are relationship emails, so they're exempt.
            self._can_spam_check(one_to_one=True)

    def _recruit_check(self):
        """Recruiting rules (added 2026-11-22; decision D57 and the Fable re-gates), with the same patterns as the
        recruit tracker's scan (compliance.recruit_rules), read on the ORIGINAL words (normalized), never on a
        rewrite.

        - Income claims and hints are blocked in any recruiting message to a recruit or anyone else; a shared
          INCOME_CLAIM the content rules would have rewritten is raised to blocked here (no rewrite is offered).
        - To someone not known to be licensed and appointed: no invite to sell, quote, advise or sit in on a client
          meeting, and no pay tied to a sale (blocked). Whatever passes those gets a standing warning to read it
          once more; the agent's okay is still needed.
        - Who counts: when a recipient is given (any channel, known or not), the person path: the recruit record
          the recipient's id names; by phone, email or name, every recruit record on that contact must be licensed
          and appointed. It runs for any purpose when the id named is a recruit's or the person is only a recruit,
          and otherwise when the purpose or the words are recruiting. Someone not on the tracker gets the strictest
          reading. With no recipient (a post, page, ad, or a LinkedIn message with nobody named) it runs when the
          purpose or the words are recruiting."""
        given = self.item.get("recipient") if isinstance(self.item.get("recipient"), dict) else {}
        words = recruit_rules.normalize("\n\n".join(x for x in (self.original_subject, self.original_text) if x))
        recruiting_words = self.purpose == "recruiting" or content.is_recruiting(words, self.purpose)
        has_recipient = any(str(given.get(k) or "").strip() for k in ("person_id", "phone", "email", "name"))
        first, on_tracker, can_sell = "", True, False
        if not has_recipient:
            if not recruiting_words:
                return
            # No one person: a post, page or ad (or a LinkedIn message with nobody named). Its income rewrite
            # stays (release test 13: a recruiting post with an income claim is fixed), so the blocks read the
            # words as rewritten, and the warning is added only when nothing was rewritten.
            words = recruit_rules.normalize("\n\n".join(x for x in (self.subject, self.text) if x))
            on_tracker = False
            line = recruit_rules.audience_read_again_line() if (self.channel in AUDIENCE or not self.one_to_one) \
                else recruit_rules.read_again_line("", on_tracker=False)
        else:
            who = self.who
            recs = list(getattr(who, "records", None) or []) if who is not None else []
            mine = [r for r in recs if r.get("source") == "recruit"]
            first = str((self.person or {}).get("first_name") or "").strip()
            if not mine:
                if not recruiting_words:
                    return
                on_tracker = False
            else:
                pid = str(given.get("person_id") or "").strip()  # the id the caller named, not one filled in later
                named = [r for r in mine if pid and r.get("id") == pid]
                only_recruit = all(r.get("source") == "recruit" for r in recs)
                if not (named or only_recruit or recruiting_words):
                    return
                judged = named or mine
                can_sell = all(r.get("can_sell") == "yes" for r in judged)
                first = (first if not named else "") or str(judged[0].get("name") or "").split(" ")[0]
            line = recruit_rules.read_again_line(first, on_tracker=on_tracker)
        raised = False
        if has_recipient:
            for findings in (self.run.reasons, self.run.notes):
                for r in list(findings):
                    if r["code"] != "INCOME_CLAIM" or r.get("was", r["severity"]) == "blocked":
                        continue
                    findings.remove(r)
                    self.run.add("INCOME_CLAIM", "blocked",
                                 "Recruiting never promises or hints at income, so this line can't go.",
                                 "Take the income line out and talk about the training, the support and the schedule.",
                                 found=r.get("found"))
                    raised = True
        if raised:
            self.text, self.subject = self.original_text, self.original_subject  # no rewrite is offered
        found = recruit_rules.income_findings(words)
        if not can_sell:
            found = recruit_rules.unlicensed_findings(words, first) + found
        for f in found:
            self.run.add(f["code"], "blocked", f["message"], f["fix"], found=f["words"])
        # The standing warning goes on the first check only: the second check of a fixed version is about the fix.
        if not can_sell and not found and not raised and not getattr(self, "is_recheck", False) \
                and (has_recipient or not self.run.fixes_made()):
            self.run.add("RECRUIT_READ_AGAIN", "warn", line, "Read the words once more before you okay them.")

    def _writing_number_check(self):
        """SENSITIVE_DATA for one of the agent's own carrier writing numbers in the words or the subject. Only
        real writing numbers count (agent/carriers.md, labeled ones in contracts notes), matched as written, so a
        date, a phone number or a year in a note never trips it (wave 1 review finding 2). A carriers or
        contracts file that's there but can't be read fails closed for any words that could hold one (finding 19)."""
        words = (self.text or "") + "\n" + (self.subject or "")
        try:
            from insured_os import profile as profile_mod  # the agent's own writing numbers
        except Exception:  # noqa: BLE001  without the reader there's nothing on file to compare
            return
        try:
            private = profile_mod.private_numbers(self.data_dir, strict=True)
        except profile_mod.PrivateNumbersUnreadable as exc:
            if re.search(r"\d", words):  # every writing number has a digit; words with none can't hold one
                self.run.add("SENSITIVE_DATA", "blocked",
                             "I couldn't read your carriers file (%s) to check this for your writing numbers, and it has "
                             "numbers in it, so I'm holding it to be safe." % exc.file,
                             "Close %s if it's open in another program (or fix it), then check again." % exc.file)
            return
        except Exception:  # noqa: BLE001  a broken profile reader never passes a number silently
            private = []
        if profile_mod.holds_private_number(words, private):
            self.run.add("SENSITIVE_DATA", "blocked",
                         "This has one of your carrier writing numbers in it. Writing numbers stay private.",
                         "Take the writing number out, then check it again.")

    def _content_people(self):
        """(names, story_ok) for the content check: the names of people in the agent's records (for a post, ad,
        page, form or LinkedIn draft, so one that names a client with a health detail is caught), and whether the
        agent confirmed the client's written permission to share their story (client_story_permission)."""
        story_ok = self.item.get("client_story_permission") is True or \
            str(self.item.get("client_story_permission") or "").strip().lower() in ("yes", "true")
        if self.channel not in AUDIENCE and self.channel != "linkedin":
            return None, story_ok
        if getattr(self, "_names", None) is None:
            try:
                self._names = _data.people_names(self.data_dir) if self.data_dir else []
            except Exception:  # noqa: BLE001  the name patterns still work without the records
                self._names = []
        return self._names, story_ok

    def _first_text_to_a_lead(self) -> bool:
        """A marketing text (or one with no purpose) to someone who isn't a client yet, with no text to them in the touch log.

        That's where "say how to stop" belongs. A client already knows you, and a lead you've texted
        before has already seen how to stop.
        """
        if self.purpose not in ("marketing", ""):
            return False
        kind, _when = self._relationship()
        if kind == "client":
            return False
        if self.data_dir and self.person_key():
            keys = [self.rec.get("person_id"), self.rec.get("phone"), self.rec.get("email")]
            try:
                earlier = _data.touch_times(self.data_dir, keys, ["sms", "text"], [], None, person=self.who)
            except Exception:  # noqa: BLE001  can't tell: keep the reminder
                earlier = None
            if earlier:
                return False
        return True

    def _is_bulk_email(self) -> bool:
        """A newsletter or an email to more than one person."""
        if self.item.get("newsletter") is True or self.item.get("bulk") is True:
            return True
        recips = self.item.get("recipients")
        if isinstance(recips, list) and len(recips) > 1:
            return True
        return bool(_NEWSLETTER.search(self.original_subject or "") or _NEWSLETTER.search(self.original_text or ""))

    def _can_spam_check(self, one_to_one: bool = False):
        """CAN_SPAM: a commercial email needs a physical mailing address and a way to unsubscribe.

        For a list (a marketing or education email to more than one person) and, since the law covers
        every commercial email, for a marketing email to one person too. When the agent's profile has no
        mailing address, the warn asks them to add it: the email isn't ready until it has one.
        """
        body = (self.text or "") + "\n" + (self.subject or "")
        address = rules_mod.agent_mailing_address(self.data_dir) if self.data_dir else ""
        has_address = bool(_ADDRESS.search(body) or _ZIP_LINE.search(body)) or bool(address and address.lower() in body.lower())
        has_unsub = bool(_UNSUBSCRIBE.search(body))
        if has_address and has_unsub:
            return
        missing = ([] if has_address else ["your physical mailing address"]) + ([] if has_unsub else ["a way to unsubscribe"])
        fixes = []
        if not has_address:
            if address:
                fixes.append("Add your mailing address at the bottom: \"%s\" (from your profile)." % address)
            elif one_to_one:
                fixes.append("I don't have your mailing address yet. Tell me your business mailing address (a street address or a PO box) "
                             "and I'll add it to your profile as mailing_address and to the bottom of this email. It isn't ready to send until it's there.")
            else:
                fixes.append("Add your mailing address at the bottom (a street address or a PO box). I don't have it in your profile yet; add it there as mailing_address and I'll use it next time.")
        if not has_unsub:
            fixes.append("Add a line like \"Reply UNSUBSCRIBE and I'll stop sending these.\"" if one_to_one else
                         "Add a line like \"Reply UNSUBSCRIBE and I'll take you off this list.\" Your email tool's unsubscribe link works too.")
        if one_to_one:
            self.run.add("CAN_SPAM", "warn",
                         "This is a marketing email. The law for commercial email (CAN-SPAM) wants a physical mailing address and a way "
                         "to unsubscribe in every one, even one written to one person. Missing: %s." % " and ".join(missing),
                         " ".join(fixes) + " A thank-you or help with their own policy isn't marketing, so it doesn't need these.")
            return
        recips = self.item.get("recipients")
        to_list = (isinstance(recips, list) and len(recips) > 1) or self.item.get("bulk") is True
        newsletter = self.item.get("newsletter") is True or bool(_NEWSLETTER.search(self.original_subject or "")
                                                                  or _NEWSLETTER.search(self.original_text or ""))
        what = ("a newsletter" if newsletter and not to_list else
                "a marketing newsletter to a list" if newsletter else "a marketing email to a list")
        self.run.add("CAN_SPAM", "warn",
                     "This is %s, and the law for marketing email (CAN-SPAM) wants %s in it. Missing: %s."
                     % (what, "a physical mailing address and a way to unsubscribe", " and ".join(missing)),
                     " ".join(fixes) + " If your email tool adds these for you, you're fine.")

    # ------------------------------------------------------------ 8. template and approval

    def template_check(self):
        tid = str(self.item.get("template_id") or "").strip()
        if self.channel == "linkedin" and (self.automated or str(self.item.get("linkedin_action") or "draft").strip().lower() != "draft"):
            # LINKEDIN_DRAFT_ONLY already blocks this and says why (nothing sends on LinkedIn, approved or not),
            # so a NOT_APPROVED next to it would only say the same thing twice (iteration 9).
            return
        if not self.automated:
            if not self.item.get("approved_in_session"):
                self.run.add("NOT_APPROVED", "note", "This needs your okay before it goes out. Read it over and approve it.")
            return
        if not tid:
            # The fix is worked out at the end (finalize), from the routes that would really pass.
            self.run.add("NOT_APPROVED", "blocked", "Only templates you've approved can go out on their own, and this isn't one.",
                         "Approve it as a template first.")
            return
        templates = rules_mod.approved_templates(self.data_dir)
        if templates is None:
            if self.data_dir:
                self.run.add("NOT_APPROVED", "blocked", "I can't find your approved templates list, so nothing can send on its own yet.",
                             "Approve the template again; that adds it to rules/approved-templates.md.")
            else:
                self.run.add("TEMPLATE_UNVERIFIED", "note", "I can't see your data folder, so I couldn't confirm this template is on your approved list.")
            return
        row = next((r for r in templates if str(r.get("template_id", "")).strip().lower() == tid.lower()), None)
        if row is None:
            self.run.add("NOT_APPROVED", "blocked", "Template \"%s\" isn't on your approved list." % tid,
                         "Approve it first. Then it can send on its own.")
            return
        rch = str(row.get("channel") or "").strip().lower()
        rch = ITEM_ALIASES.get(rch, rch)
        if rch and rch not in ("any", "all") and rch != self.channel:
            self.template_channel = rch  # finalize offers the approved channel only when it would pass there
            self.run.add("NOT_APPROVED", "blocked", "You approved \"%s\" for %s, not for %s." % (tid, rch, self.channel),
                         "Approve it for this channel too.")
            return
        approved_text = str(row.get("text") or "").strip()
        if not approved_text:
            # A template with no wording on the list can't show what was approved, so nothing sends on it (D16).
            self.run.add("NOT_APPROVED", "blocked",
                         "Template \"%s\" has no wording on your approved list, so I can't tell what you approved." % tid,
                         "Add the exact words to rules/approved-templates.md (approve it again), then check this again.")
            return
        if self.original_text and not _template_matches(approved_text, self.original_text):
            self.run.add("NOT_APPROVED", "blocked", "The words changed since you approved template \"%s\"." % tid,
                         "Approve the new wording, or use the template exactly as approved. A merge field like {first_name} "
                         "can only hold a short name, date or amount, never more sentences.")
            return
        self.template_ok = _norm_purpose(row.get("purpose")) == "reminder" and self.purpose == "reminder"
        self.template_id = tid
        if not self.template_ok and not self.item.get("approved_in_session"):
            self.run.add("NOT_APPROVED", "note", "This needs your okay before it goes out. Read it over and approve it.")

    # ------------------------------------------------------------ 9. channel rules

    def channel_check(self):
        ch = self.channel
        prof = self.profile
        if ch == "sms":
            via = str(self.item.get("send_via") or "").lower()
            if via != "phone" and (self.automated or via == "crm"):
                if prof is None and not self.strict:
                    self.run.add("A2P_NOT_REGISTERED", "note", "I couldn't read your compliance profile to confirm your texting number is registered (A2P 10DLC).")
                elif self.strict or (prof or {}).get("a2p_10dlc_registered") is not True:
                    # The compliance profile is what counts, even when settings.json says otherwise.
                    settings_says = rules_mod.settings_texting(self.data_dir).get("a2p_registered") is True
                    msg = ("Your compliance profile isn't finished, so I'm treating your texting number as not registered for business texting (A2P 10DLC). Texts can't go out from your CRM yet."
                           if self.strict else
                           "Your texting number isn't registered for business texting (A2P 10DLC) yet, so texts can't go out from your CRM.")
                    if settings_says:
                        msg += " Your settings say it's registered, but the compliance profile is what counts."
                    self.run.add("A2P_NOT_REGISTERED", "blocked", msg,
                                 "Finish the A2P 10DLC registration in your CRM, then mark it done in your compliance profile.")
        elif ch == "whatsapp":
            last_in = tk.parse_when(self.item.get("last_inbound_at") or self.rec.get("last_inbound_at"))
            has_template = bool(self.item.get("template_id") or self.item.get("whatsapp_template"))
            if last_in is not None:
                if last_in.tzinfo is None:
                    last_in = last_in.replace(tzinfo=timezone.utc)
                if self.moment() - last_in > timedelta(hours=24) and not has_template:
                    self.run.add("WHATSAPP_TEMPLATE", "warn",
                                 "They haven't messaged you in the last 24 hours, so WhatsApp only lets a business start the chat with an approved template.",
                                 "Use one of your approved WhatsApp templates, or wait for them to message you.")
            elif not has_template:
                self.run.add("WHATSAPP_TEMPLATE", "note",
                             "If they haven't messaged you in the last 24 hours, WhatsApp needs an approved template to start the chat.")
        elif ch == "linkedin":
            action = str(self.item.get("linkedin_action") or "draft").strip().lower()
            if action != "draft" or self.automated:
                self.run.add("LINKEDIN_DRAFT_ONLY", "blocked",
                             "LinkedIn is draft only. Insured OS never sends messages or connection requests on your account.",
                             "Copy the draft and send it yourself on LinkedIn.")
            else:
                self.run.add("LINKEDIN_DRAFT_ONLY", "note", "Copy this and send it yourself on LinkedIn.")
        elif ch == "ad":
            ad = self.item.get("ad") if isinstance(self.item.get("ad"), dict) else {}
            platform = str(ad.get("platform") or "").strip().lower()
            if platform in META_PLATFORMS:
                meta = self.rules.get("meta_ads") or {}
                accepted = {v.lower() for v in (meta.get("accepted_values") or ["financial_products"])}
                cat = str(ad.get("special_ad_category") or "").strip().lower()
                if cat not in accepted:
                    self.run.fields["ad"] = {"special_ad_category": meta.get("special_ad_category", "financial_products")}
                    self.run.add("AD_CATEGORY", "fixed",
                                 "Facebook and Instagram ads for insurance have to run under the Financial Products and Services special ad category. I set it.",
                                 "That category limits targeting by age, gender and ZIP code, so check your audience after the change.")
                self._ad_targeting(ad, meta)
            elif platform:
                self.run.add("AD_CATEGORY", "note", "Check %s's rules for insurance ads before it runs." % platform.title())
        if ch in ("post", "ad", "page") and prof:
            carriers = [str(c) for c in (prof.get("carrier_ad_preapproval") or []) if c]
            named = [c for c in carriers if re.search(r"\b" + re.escape(c) + r"\b", self.text or "", re.I)]
            if named:
                self.run.add("CARRIER_PREAPPROVAL", "warn",
                             "This names %s, and they want to approve ads and posts first." % ", ".join(named),
                             "Send it to the carrier for approval, or take their name out.")
        if ch in ("post", "ad"):
            self.run.add("KEEP_RECORD", "note", "Posts and ads count as advertising. Keep a copy of what went out and when.")

    # ------------------------------------------------------------ 9a. an unfinished compliance profile

    def strict_check(self):
        """STRICT_DEFAULTS: no finished compliance profile means the safest settings.

        Texting counts as not registered (channel check), calls and texts only
        from 9 am to 8 pm their time (hours check), and nothing goes out on its
        own: no automated texts or calls and no auto-send templates (here).
        """
        if not self.strict:
            return
        if self.automated:
            self.template_ok = False
            self.run.add("STRICT_DEFAULTS", "blocked",
                         STRICT_WORDS + " Until it's done, nothing goes out on its own: no automated texts or calls, and no templates that send by themselves.",
                         "Finish your compliance profile (say 'finish setup'), then check this again.")
        elif self.channel in PHONE_CHANNELS:
            self.run.add("STRICT_DEFAULTS", "note",
                         STRICT_WORDS + " That means calls and texts only from 9 am to 8 pm their time, texting from your CRM counts as not registered, and nothing sends on its own.")

    # ------------------------------------------------------------ 9b. lead-capture forms

    def _lead_forms(self) -> List[dict]:
        """Every lead form on this item, each shaped like {"fields": [...], "consent_wording_ref": "", "consent_text": ""}.

        A page carries them in page.forms[]. A form item carries its fields at the top level. An ad that
        collects leads (a Meta instant form, a Google lead form) can carry the same shape in any of:
        page.forms[], ad.forms[], ad.lead_form, ad.form, ad.instant_form, or at the top level as forms[],
        lead_form, form or fields.
        """
        page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
        forms = [f for f in (page.get("forms") or []) if isinstance(f, dict)]
        if self.channel == "ad":
            ad = self.item.get("ad") if isinstance(self.item.get("ad"), dict) else {}
            for src in (ad, self.item):
                for key in ("forms", "lead_forms"):
                    if isinstance(src.get(key), list):
                        forms += [f for f in src.get(key) if isinstance(f, dict)]
                for key in ("lead_form", "form", "instant_form"):
                    if isinstance(src.get(key), dict):
                        forms.append(src.get(key))
        if self.channel in ("form", "ad") and not forms and self.item.get("fields"):
            forms = [{"fields": self.item.get("fields") or [], "consent_wording_ref": self.item.get("consent_wording_ref"),
                      "consent_text": self.item.get("consent_text")}]
        if self.channel == "form" and not forms:
            forms = [{"fields": [], "consent_wording_ref": self.item.get("consent_wording_ref"),
                      "consent_text": self.item.get("consent_text")}]
        return forms

    def lead_forms_safe(self) -> bool:
        """Does this item carry a lead form? When we can't tell, say yes, so the form check runs (and fails closed)."""
        try:
            return bool(self._lead_forms())
        except Exception:  # noqa: BLE001
            return True

    def _on_page_text(self, form: dict) -> str:
        """Every word a person sees around this form: its own consent text and labels, the page, the item text."""
        page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
        parts = [form.get(k) for k in ("consent_text", "text", "html", "description", "disclaimer", "custom_disclaimer")]
        parts += [page.get("html"), page.get("text"), self.text, self.item.get("consent_text")]
        return "\n".join(str(p) for p in parts if isinstance(p, str) and p.strip())

    def _form_markup(self) -> str:
        """The page's own markup and text, where a checkbox label can be found when a form has no consent_text."""
        page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
        parts = [page.get("html"), page.get("text"), self.text]
        return "\n".join(str(p) for p in parts if isinstance(p, str) and p.strip())

    def form_check(self):
        """FORM_CONSENT: a page, form or lead ad that collects a phone number or email needs consent wording.

        Forms come from _lead_forms() or, for a page, from form markup in the text. The wording
        counts when its text covers what templates/consent-wording.md asks for, or when it has a
        wording_ref on the agent's consent wording list AND that wording (or its key sentence) is
        really on the page or form. A reference alone proves nothing: people have to see the words.
        """
        page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
        forms = self._lead_forms()
        page_ref = str(page.get("consent_wording_ref") or self.item.get("consent_wording_ref") or "").strip()
        noun = "form" if self.channel in ("form", "ad") else "page"
        default_label = "the lead form" if self.channel == "ad" else "the form"
        found = []
        for i, f in enumerate(forms):
            kinds = _form_collects(f.get("fields"), "")
            if not kinds and self.channel == "form":
                kinds = _form_collects(None, self.text or "")
            if not kinds and self.channel == "ad":
                # A lead ad's form is there to collect contact details. With no field list, assume both.
                kinds = _form_collects(None, " ".join(str(f.get(k) or "") for k in ("text", "html", "description"))) or {"phone", "email"}
            if kinds:
                found.append((f, kinds, str(f.get("name") or f.get("id") or "").strip() or ("form %d" % (i + 1) if len(forms) > 1 else default_label)))
        if not forms and self.channel != "ad":
            kinds = _form_collects(None, str(page.get("html") or "") + "\n" + (self.text or ""))
            if kinds:
                found.append(({}, kinds, "the form"))
        if not found:
            return
        wordings = _data.consent_wordings(self.data_dir) if self.data_dir else None
        for f, kinds, label in found:
            phone = "phone" in kinds
            what = "phone numbers" if phone and "email" not in kinds else "emails" if not phone else "phone numbers and emails"
            ref = str(f.get("consent_wording_ref") or f.get("wording_ref") or page_ref or "").strip()
            if ref:
                shown = self._on_page_text(f)
                thin = _thin_label_words(f, phone, self._form_markup())
                short_line = _visible_label(f, self._form_markup()) if thin else ""
                put_it = ("Put wording %s right above the submit button, word for word%s, so people see it before they send "
                          "their details. Then check the %s again." % (
                              ref, (" (in place of \"%s\")" % short_line) if short_line else "", noun))
                if wordings is None:
                    if shown and not _consent_wording_gaps(shown, phone):
                        self.run.add("FORM_CONSENT", "note",
                                     "I couldn't open your consent wording list, so I couldn't match wording %s word for word. "
                                     "The wording on the %s covers everything a form needs." % (ref, noun))
                        continue
                    self.run.add("FORM_CONSENT", "blocked",
                                 "%s points to consent wording %s, but that wording isn't on the %s itself, and I couldn't open "
                                 "your consent wording list to compare. People have to see the words before they send %s.%s"
                                 % (label.capitalize(), ref, noun, what, thin),
                                 put_it)
                    continue
                if ref in wordings:
                    missing = _consent_wording_gaps(wordings[ref], phone)
                    if missing:
                        self.run.add("FORM_CONSENT", "blocked",
                                     "Your consent wording %s doesn't cover everything a form that collects %s needs: %s." % (ref, what, "; ".join(missing)),
                                     "Add a new version of your consent wording that covers those, put it on the %s, and check it again." % noun)
                        continue
                    if _wording_on_page(wordings[ref], shown):
                        continue
                    self.run.add("FORM_CONSENT", "blocked",
                                 "%s points to consent wording %s, but that wording isn't on the %s itself. A reference alone "
                                 "doesn't count: people have to see the words before they send %s.%s"
                                 % (label.capitalize(), ref, noun, what, thin),
                                 put_it, wording=wordings[ref])
                    continue
                self.run.add("FORM_CONSENT", "blocked",
                             "%s points to consent wording %s, and that's not on your consent wording list." % (label.capitalize(), ref),
                             "Add the wording to rules/consent-wording.md with that reference (or use one that's there), then check the %s again." % noun)
                continue
            if self.channel == "ad":
                text = str(f.get("consent_text") or "").strip() or self._on_page_text(f)
            else:
                text = str(f.get("consent_text") or "").strip() or (self.text or "")
            missing = _consent_wording_gaps(text, phone)
            if not missing:
                continue
            seen = _visible_label(f, self._form_markup())
            self.run.add("FORM_CONSENT", "blocked",
                         "%s collects %s, but it doesn't have the consent wording people need to see before they send it.%s Missing: %s."
                         % (label.capitalize(), what, (" \"%s\" is too thin." % seen) if seen else "", "; ".join(missing)),
                         "Put your consent wording right above the submit button (from rules/consent-wording.md, or write one that covers all of that), "
                         "give it a reference, and check the %s again. Have a compliance attorney look at the wording before it goes live." % noun)

    def _ad_targeting(self, ad: dict, meta: dict):
        """AD_TARGETING under Meta's financial products category.

        Input: ad.targeting = {age_min, age_max, genders, radius_miles, zip_codes, interests}.
        Also accepted: age ("35-55", "35+", [35, 55], {"min", "max"}), min_age, max_age,
        gender, radius, radius_km, zip, zips, postal_codes. Any age or gender limit, and
        any ZIP or other restricted setting, is a warn. A radius under the rules'
        min_radius_miles is a warn too.
        """
        t = ad.get("targeting") if isinstance(ad.get("targeting"), dict) else {}
        if not t:
            return
        low = {str(k).strip().lower(): v for k, v in t.items()}
        allowed = meta.get("allowed_age_range") or [18, 65]
        a_min, a_max = _age_bounds(low)
        problems = []
        if a_min is not None and a_min > int(allowed[0]) or a_max is not None and a_max < int(allowed[1]):
            problems.append("age (%s)" % _age_phrase(a_min, a_max))
        genders = low.get("genders", low.get("gender"))
        if _gender_limited(genders):
            problems.append("gender")
        zip_keys = ("zip", "zips", "zip_code", "zip_codes", "postal_code", "postal_codes", "zipcode", "zipcodes")
        if any(_has_value(low.get(k)) for k in zip_keys):
            problems.append("ZIP code")
        handled = {"age", "age_min", "age_max", "min_age", "max_age", "age_range", "gender", "genders"} | set(zip_keys)
        for k in meta.get("restricted_targeting") or []:
            k = str(k).lower()
            if k not in handled and _has_value(low.get(k)):
                problems.append(k.replace("_", " "))
        if problems:
            self.run.add("AD_TARGETING", "warn",
                         "This ad targets by %s, which the financial products category doesn't allow. Meta wants ages 18 to 65+ and all genders, with no ZIP codes."
                         % _or_list(problems).replace(" or ", " and "),
                         "Take those settings out. Reach people by location radius and interests instead.")
        radius = _radius_miles(low)
        rule = meta.get("min_radius") if isinstance(meta.get("min_radius"), dict) else {}
        need = rule.get("miles", meta.get("min_radius_miles"))
        if radius is not None and need and radius < float(need):
            self.run.add("AD_TARGETING", "warn",
                         "Meta's special ad category usually needs at least a %s-mile radius around a location, and this one is %s miles."
                         % (_money(float(need)), _money(round(radius, 1))),
                         "Set the radius to %s miles or more." % _money(float(need)))

    # ------------------------------------------------------------ 10. gifts

    def gift_check(self):
        gift = self.item.get("gift") if isinstance(self.item.get("gift"), dict) else {}
        states = self.states_involved() or [""]
        cap = min(rules_mod.gift_cap(self.rules, s) for s in states)
        try:
            value = float(gift.get("value_usd") or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > cap:
            # Only call it a state's own limit when that state is in the rules table.
            known = [s for s in states if s and rules_mod.state_rule(self.rules, s).get("gift_cap_usd") is not None]
            unsure = [s for s in states if s and s not in known]
            if known and len(known) == len(states):
                limit = "The limit in %s is $%s" % (_states_phrase(known), _money(cap))
                fix = "Keep it at $%s or less. Don't offer a bigger gift." % _money(cap)
            else:
                if states[0]:
                    limit = ("Many states cap gifts around $%s, and I don't have %s's exact number, so I'm using $%s to be safe"
                             % (_money(cap), _states_phrase(unsure or states, joiner="or"), _money(cap)))
                else:
                    limit = "Many states cap gifts around $%s, and I don't know which state this is for, so I'm using $%s to be safe" % (_money(cap), _money(cap))
                # Never suggest more than the cap in use. More only after the agent confirms their state's real limit.
                where = (_states_phrase(unsure, joiner="or") + "'s") if unsure else "your state's"
                fix = ("Keep it at $%s or less, the cap I'm using. Don't offer a bigger amount. If you want to give more, "
                       "first confirm %s actual gift limit (ask the state insurance department or your compliance contact), "
                       "then check it again." % (_money(cap), where))
            self.run.add("GIFT_CAP", "warn",
                         "This gift is $%s. %s. Going over the limit can count as rebating." % (_money(value), limit),
                         fix)
        if gift.get("conditioned_on_purchase"):
            # Keep the established structured check's severity when both sources saw the same gift.
            for findings in (self.run.reasons, self.run.notes):
                findings[:] = [finding for finding in findings if finding["code"] != "GIFT_CONDITIONED"]
            self.run.add("GIFT_CONDITIONED", "blocked",
                         content.GIFT_CONDITIONED_MESSAGE, content.GIFT_CONDITIONED_FIX)

    # ------------------------------------------------------------ 11. license disclosure

    def _known_license(self, state: str) -> str:
        page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
        shown = page.get("license_numbers_shown") if isinstance(page.get("license_numbers_shown"), dict) else {}
        for src in (self.item.get("agent_license_numbers"), shown):
            if isinstance(src, dict) and src.get(state):
                return str(src.get(state))
        return rules_mod.agent_license_numbers(self.data_dir).get(state, "")

    def disclosure_check(self):
        states = self.states_involved()
        if "CA" not in states:
            if self.channel == "page":
                page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
                shown = page.get("license_numbers_shown") or {}
                missing = [s for s in states if not (isinstance(shown, dict) and shown.get(s))]
                if missing:
                    self.run.add("LICENSE_DISCLOSURE", "note",
                                 "Showing your license number for every state you sell in (%s) is a safe habit, and some states expect it." % ", ".join(missing))
            return
        ca = rules_mod.state_rule(self.rules, "CA")
        pattern = ca.get("license_number_pattern") or "0[A-Z0-9][0-9]{5}"
        known = self._known_license("CA")
        if self.channel == "email" and ca.get("license_number_on_emails", True):
            body = (self.text or "") + "\n" + (self.subject or "")
            if (known and known.lower() in body.lower()) or re.search(r"\b(?:licen[cs]e|lic\.?)\b[^\n]{0,20}\b" + pattern + r"\b", body, re.I):
                return
            if known:
                self.text = self.text.rstrip() + "\n\nCA License #" + known
                self.run.add("LICENSE_DISCLOSURE", "fixed",
                             "California wants your license number on emails about insurance. I added it at the end.", "")
            else:
                self.run.add("LICENSE_DISCLOSURE", "blocked" if self.automated else "warn",
                             "California wants your license number on emails about insurance, and I don't have yours.",
                             "Add your California license number to your signature (and to your profile so I can add it for you).")
        elif self.channel == "page" and ca.get("license_number_on_websites", True):
            page = self.item.get("page") if isinstance(self.item.get("page"), dict) else {}
            shown = page.get("license_numbers_shown") if isinstance(page.get("license_numbers_shown"), dict) else {}
            if not shown.get("CA") and not re.search(r"\b(?:licen[cs]e|lic\.?)\b[^\n]{0,20}\b" + pattern + r"\b", self.text or "", re.I):
                self.run.add("LICENSE_DISCLOSURE", "blocked",
                             "This page can't go live without your California license number. California requires it on insurance websites.",
                             "Add your California license number to the page" + (" (%s)" % known if known else "") + ", then check again.")
            items = ca.get("website_disclosure") or []
            if items:
                self.run.add("CA_WEBSITE_DETAILS", "note",
                             "California also wants these on the site: " + "; ".join(items) + ".")
        elif self.channel in ("post", "ad"):
            self.run.add("LICENSE_DISCLOSURE", "note",
                         "This reaches people in California. Adding your California license number to ads is a safe habit.")

    # ------------------------------------------------------------ 12. recheck the rewrite

    def recheck(self):
        """A fixed result must be clean. Run every content check again on the rewritten words.

        Anything still there (a promise with no safe rewrite, a rewrite that
        left a problem behind, or a warning the agent hasn't settled) means
        the rewrite isn't safe to approve as fixed, so the result is blocked
        and the rewrite comes back as a suggestion.
        """
        if self.text == self.original_text and self.subject == self.original_subject:
            return
        left = []
        for part, was in ((self.text, self.original_text), (self.subject, self.original_subject)):
            if part:
                asked = content.asks_for_sensitive(was, self.channel)
                names, story_ok = self._content_people()
                _, findings = content.check_text(part, self.channel, self.purpose, asked_sensitive=asked,
                                                 names=names, story_ok=story_ok)
                left += findings
        self.leftover = left
        if not left or self.run.result() == "blocked" or not self.run.fixes_made():
            return  # An optional rewrite can be unsafe without making the original a block.
        first = left[0]
        self.run.add("REWRITE_INCOMPLETE", "blocked",
                     "I fixed what I could, but the new version still has a problem I can't fix on my own: " + first["message"],
                     (first.get("fix") or "Change that part, or ask me to rewrite it in your voice.") + " Then check it again.",
                     remaining=sorted({f["code"] for f in left}))

    # ------------------------------------------------------------ 13. the send window and the fixes

    def _hand_route(self):
        """(ok, when): would the agent sending this one themselves get through consent, opt-outs and Do Not Call?

        when is the earliest time in their local time when the hours or the
        call limit hold a send by hand, else "".
        """
        if self.opted_out():
            return False, ""
        ch = self.channel
        if ch in ("sms", "whatsapp"):
            ok = self._manual_text_ok(ch)
        elif ch in ("call", "voicemail"):
            ok = self._manual_call_ok()
        elif ch == "email":
            ok = self.consent_status == "yes" or (not self.solicitation and self.consent_status not in ("no", "revoked"))
        else:
            ok = ch in AUDIENCE or ch == "linkedin"
        if not ok:
            return False, ""
        return True, self._held_until()

    def _held_until(self) -> str:
        """Their local time words for the earliest time, when the hours or the call limit hold this send; else ""."""
        if self.channel not in PHONE_CHANNELS or self.earliest_utc is None:
            return ""
        outside = self.window_info is not None and not self.window_info.get("inside", True)
        if (outside and self.solicitation) or self.cap_clear_utc is not None or (outside and self.strict):
            return self._local_words(self.earliest_utc)
        return ""

    def _template_route_ok(self) -> bool:
        """Would an approved template, sent on its own, get through for this person on this channel?"""
        if self.strict or self.opted_out() or self.channel not in ONE_TO_ONE:
            return False  # reminder templates are one-to-one; LinkedIn and posts never send on their own
        c = self.consent_rec or self._consent("call" if self.channel == "voicemail" else self.channel)
        status = str(c.get("status") or "")
        reported = str(c.get("source") or "").strip().lower() == AGENT_REPORTED
        if self.channel in AUTOMATED_WRITTEN:
            if status != "yes" or reported or self._written_problem(c):
                return False
        elif self.channel == "email" and (status == "no" or (self.solicitation and status != "yes")):
            return False
        verdict = self._dnc_verdict()
        if verdict and verdict[1] == "blocked":
            return False
        if self.channel == "sms" and (self.profile or {}).get("a2p_10dlc_registered") is not True:
            return False
        return True

    def _channel_route_ok(self, channel: str) -> bool:
        """Would an approved template on another channel get through for this person (written consent, no opt-out, Do Not Call)?"""
        channel = ITEM_ALIASES.get(channel, channel)
        if self.strict or channel not in ONE_TO_ONE or self._blocked_on(channel):
            return False
        c = self._consent("call" if channel == "voicemail" else channel)
        if str(c.get("status") or "") != "yes":
            return False
        if channel in AUTOMATED_WRITTEN and self._written_problem(c):
            return False
        verdict = self._dnc_verdict(channel, c)
        if verdict and verdict[1] == "blocked":
            return False
        if channel == "sms" and (self.profile or {}).get("a2p_10dlc_registered") is not True:
            return False
        return True

    def _other_ok_phrase(self, skip_phone: bool = False) -> str:
        """" You can email them, since they agreed to that." for the other channels a message by hand would pass on."""
        others = [w for w in self._other_channels_ok() if not (skip_phone and w in ("text", "phone"))]
        if not others:
            return ""
        how = {"email": "email them", "WhatsApp": "message them on WhatsApp", "text": "text them", "phone": "call them"}
        return " You can %s, since they agreed to that." % _or_list([how.get(w, w) for w in others])

    def finalize(self):
        """The earliest time every time rule allows, and fix hints that only offer routes that would really pass."""
        blocked = [r for r in self.run.reasons if r["severity"] == "blocked"]
        if self.window_info is not None or self.cap_clear_utc is not None:
            start = self.moment()
            if self.cap_clear_utc is not None and self.cap_clear_utc > start:
                start = self.cap_clear_utc
            self.earliest_utc = self._earliest_utc(start)
        words = self._local_words(self.earliest_utc) if self.earliest_utc else ""
        zone_why = self._second_zone_why(start) if (self.earliest_utc and (self.window_info is not None or self.cap_clear_utc is not None)) else ""
        if zone_why and self.window_info is not None:
            self.window_info["earliest_why"] = zone_why
        sooner = ""
        if self.window_info is not None:
            other = sorted({r["code"] for r in blocked if r["code"] not in TIME_RULES})
            if other:
                # Waiting alone won't do it, so there's no time it can go yet.
                self.window_info["earliest_ok"] = None
                if words:
                    self.window_info["earliest_ok_once_fixed"] = words
                self.window_info["waiting_on"] = other
            elif words:
                self.window_info["earliest_ok"] = words
                sooner = self._sooner_than_planned()
        if self.window_info is not None and self.cap_clear_utc is not None and not self.cap_times_unknown:
            # Each later try's own earliest time, so a plan for more than one try names each exact time: the k-th
            # try can go once k of the touches in the window are more than 24 hours old (and inside their hours).
            info = self._cap_info() or {}
            known, cap = info.get("times") or [], info.get("cap") or 0
            tries = []
            base = len(known) - cap
            for k in range(cap):
                idx = base + k
                if idx < 0 or idx >= len(known):
                    break
                at = max(self.moment(), known[idx] + timedelta(hours=24))
                try:
                    at = self._earliest_utc(at) or at
                except Exception:  # noqa: BLE001  the plain time still stands
                    pass
                tries.append({"try": k + 1, "earliest": self._local_words(at)})
            if tries:
                self.window_info["next_tries"] = tries
        hand_ok, hand_when = self._hand_route()
        timing = (" The earliest it can go is %s their time." % hand_when) if hand_when else ""
        for r in self.run.reasons:
            code, sev = r["code"], r["severity"]
            if code == "OUTSIDE_HOURS" and words:
                r["fix"] = (r["fix"] + " The earliest it can go %sis %s their time." % ("for the time you picked " if sooner else "", words)
                            + (" " + zone_why if zone_why else "") + (" " + sooner if sooner else "")).strip()
            elif code == "CALL_CAP" and sev == "blocked" and self.cap_clear_utc is not None:
                if self.cap_times_unknown:
                    lead = " I don't know when those were, so to be safe I'm counting from now."
                else:
                    lead = ""
                if words:
                    aged = ("the oldest of those is" if not self.cap_times_unknown and self.cap_extra == 0
                            else "enough of those are")
                    why = ("when %s more than 24 hours old" % aged if self.earliest_utc == self.cap_clear_utc
                           else "once %s more than 24 hours old and it's inside their hours" % aged)
                    r["fix"] = r["fix"].replace(CAP_WAIT, "") + lead + " The earliest the next one can go is %s their time, %s." % (words, why) \
                        + (" " + zone_why if zone_why else "")
                else:
                    r["fix"] = r["fix"] + lead
            elif code == "NOT_APPROVED" and sev == "blocked" and self.channel == "linkedin":
                # LinkedIn is draft only: nothing sends on its own there, not even an approved template.
                r["fix"] = ("Don't send it. This person opted out." if (self.opted_out() and not self.optout_unknown) else
                            "LinkedIn is draft only, so nothing goes out on its own there, not even an approved template. "
                            "Copy the draft and send it yourself on LinkedIn.")
            elif code == "NOT_APPROVED" and sev == "blocked" and self.automated and not str(self.item.get("template_id") or "").strip():
                routes = []
                if self._template_route_ok():
                    routes.append("approve it as a template first")
                if hand_ok:
                    routes.append("send this one yourself after reading it")
                if routes:
                    fix = " or ".join(routes)
                    r["fix"] = fix[:1].upper() + fix[1:] + "." + timing
                else:
                    r["fix"] = "Right now this can't go out at all, on its own or by hand. Fix the other problems first, then check it again."
            elif code == "NOT_APPROVED" and sev == "blocked" and self.template_channel:
                if self._channel_route_ok(self.template_channel):
                    r["fix"] = "Approve it for this channel too, or send it on the one you approved (%s)." % _channel_word(self.template_channel)
            elif code == "A2P_NOT_REGISTERED" and sev == "blocked":
                if hand_ok and self.channel == "sms":
                    r["fix"] = r["fix"] + " Until then, you can send this one yourself from your phone." + timing
            elif code == "STRICT_DEFAULTS" and sev == "blocked":
                if hand_ok:
                    r["fix"] = r["fix"] + " Or send this one yourself after reading it." + timing
            elif code == "LINKEDIN_DRAFT_ONLY" and sev == "blocked":
                r["fix"] = ("Don't send it. This person opted out." if (self.opted_out() and not self.optout_unknown)
                            else "Copy the draft and send it yourself on LinkedIn.")
            elif code == "DNC_INTERNAL":
                r["fix"] = "Don't call or text them." + self._other_ok_phrase(skip_phone=True)
            elif code == "DNC_NO_EBR":
                r["fix"] = r["fix"] + self._other_ok_phrase(skip_phone=True)
            elif code == "NO_CONSENT" and sev == "blocked":
                if self.call_offer and self.call_offer in r["fix"] and "earliest you can call" not in self.call_offer:
                    held = self._call_held_until()
                    if held:
                        r["fix"] = r["fix"].replace(self.call_offer, self.call_offer + " The earliest you can call is %s their time." % held)
                if re.search(r"send (?:this one|it) yourself", r["fix"]) and timing:
                    r["fix"] = r["fix"] + timing

    def _sooner_than_planned(self) -> str:
        """When a planned send time (send_at, later than now) is held by the hours but it could go sooner, starting
        now: the sentence that says so, and earliest_ok_from_now in the send window. "" when it couldn't."""
        if not self.item.get("send_at") or self.past_send_at is not None or self.earliest_utc is None:
            return ""
        try:
            now = self.now_utc()
            if now >= self.moment():
                return ""
            # The call cap counted from now: the same person, the same item, sent now.
            item = dict(self.item)
            item.pop("send_at", None)
            other = _Context(item, self.data_dir, self.now_arg, _Run())
            other.dry_run = True
            other.recipient_check()
            start = other.moment()
            info = other._cap_info() if other.channel in PHONE_CHANNELS else None
            if info and info.get("unreadable") is not None:
                return ""
            if info and info.get("clear_utc") is not None and info["clear_utc"] > start:
                start = info["clear_utc"]
            earliest = other._earliest_utc(start)
            if earliest is None or earliest >= self.earliest_utc:
                return ""
            zones = self.zones()
            local = tk.to_local(earliest, zones[0])[0] if zones else earliest
            allowed = self._allowed_on(local.date(), rules_mod.state_rule(self.rules, self.state))
            if not allowed:
                return ""
        except Exception:  # noqa: BLE001  the planned time stands on its own
            return ""
        start_words = self._local_words(earliest)
        self.window_info["earliest_ok_from_now"] = start_words
        if earliest <= now + timedelta(minutes=1):
            return "It could also go sooner: right now, until %s their time." % tk.fmt_time(allowed[1])
        return "It could also go sooner: from %s until %s their time." % (start_words, tk.fmt_time(allowed[1]))

    def log_reported_consent(self, out: dict):
        """Write consent the agent told us about to logs/consent-log.csv (source agent_reported, today's date).

        Never after an opt-out: a "granted" line would turn messages back on.
        Written once per person and channel.
        """
        rc = self.reported_consent
        if not rc or not self.data_dir:
            return
        if any(r.get("code") in ("OPTED_OUT", "DNC_INTERNAL") for r in out.get("reasons", [])):
            return
        who = str(self.rec.get("person_id") or _data.phone_key(self.rec.get("phone")) or self.rec.get("phone")
                  or _data.email_key(self.rec.get("email")) or self.rec.get("email") or "").strip()
        if not who:
            return
        try:
            if _data.has_consent_line(self.data_dir, who, rc["channel"], AGENT_REPORTED):
                return
            _data.append_consent_log(self.data_dir, {
                "timestamp": self.now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "person_id": who, "channel": rc["channel"], "action": "granted",
                "source": AGENT_REPORTED, "wording_ref": "",
            })
            out.setdefault("notes", []).append({"code": "CONSENT_LOGGED", "severity": "note",
                                                "message": "I logged their %s consent in your consent log, marked as reported by you." % rc["channel"],
                                                "fix": ""})
        except Exception as exc:  # noqa: BLE001  logging never blocks
            out.setdefault("notes", []).append({"code": "LOG_FAILED", "severity": "note",
                                                "message": "I couldn't write the consent log (%s). Add their consent to their record by hand." % type(exc).__name__,
                                                "fix": ""})

    # ------------------------------------------------------------ log

    def _checked_when(self) -> Optional[datetime]:
        """The planned send time when there is one, else the pretend time (--now), else now. As it came (zone or not).
"""
        when = tk.parse_when(self.item.get("send_at")) if self.item.get("send_at") else None
        if when is not None:
            self.moment()
            if self.past_send_at is not None:
                when = None  # it was checked for now, so that's the time it was for
        if when is None:
            when = self.now_arg if isinstance(self.now_arg, datetime) else datetime.now(timezone.utc)
        return when

    def _log_zone(self) -> str:
        """The recipient's time zone, else the agent's own (their profile's time_zone, else their home
        state's), for writing a local time with its offset. "" means UTC."""
        zones = self.zones()
        if zones:
            return zones[0]
        try:
            return rules_mod.agent_home_zone(self.data_dir, self.rules) if self.data_dir else ""
        except Exception:  # noqa: BLE001
            return ""

    def log(self, out: dict):
        if not self.data_dir:
            return
        ref = _item_ref(self.item, self.channel, self.rec)
        row = {
            "timestamp": _log_timestamp(self.now_arg, self._log_zone()),
            "item_type": self.channel,
            "item_ref": ref,
            "recipient_state": self.state or ";".join(self.states_involved()),
            "checks_run": ";".join(out.get("checks_run", [])),
            "result": out.get("result", ""),
            "reason": ";".join(r["code"] for r in out.get("reasons", [])),
            "text_sha256": _words_hashes(self.item, out),
            "checked_for": _checked_for(self._checked_when(), self._log_zone()),
        }
        try:
            _data.append_compliance_log(self.data_dir, row)
        except Exception as exc:  # noqa: BLE001  logging never blocks
            out.setdefault("notes", []).append({"code": "LOG_FAILED", "severity": "note",
                                                "message": "I couldn't write the compliance log (%s)." % type(exc).__name__, "fix": ""})
            return
        # The pending draft file's check_ref: the logged line's timestamp and item_ref, ready to copy, so no
        # caller has to look the line up (or write the run's pretend date in its place).
        out["check_ref"] = "%s %s" % (row["timestamp"], ref)


def is_sales_purpose(purpose) -> bool:
    """Is a message (or a logged touch) with this purpose a sales touch? Yes unless it's service, a reminder or
    education. Unknown and blank purposes count as sales, so a new word can never skip the hours or the caps."""
    return _norm_purpose(purpose) not in NON_SALES_PURPOSES


def _norm_status(value) -> str:
    s = str(value or "").strip().lower()
    return {"true": "yes", "granted": "yes", "grant": "yes", "y": "yes", "false": "no", "n": "no",
            "opted_out": "revoked", "opted out": "revoked", "revoke": "revoked"}.get(s, s)


def _dnc_rank(value) -> int:
    """How strict a Do Not Call status is: clear 0, unknown 1, on a list 2, asked you not to call 3."""
    v = str(value or "").strip().lower()
    if v == "clear":
        return 0
    if v in ("national", "state", "both", "yes", "listed"):
        return 2
    if v == "internal":
        return 3
    return 1


def _stop_effect(stop_channel: str, channel: str) -> str:
    """What a stop on stop_channel does to a message on channel (decision D10): "all", "marketing" or "".
    One rule, kept in records.stop_effect: the engine and the records never disagree about it."""
    return _data.stop_effect(stop_channel, channel)


def _and_list(words: List[str]) -> str:
    if len(words) == 1:
        return words[0]
    return ", ".join(words[:-1]) + " and " + words[-1]


def _norm_purpose(value) -> str:
    """ "Birthday", "review due", "payment-date" -> "reminder"; a known purpose stays itself; anything else as given."""
    s = str(value or "").strip().lower()
    key = re.sub(r"[\s\-/]+", "_", s)
    if key in PURPOSES:
        return key
    return PURPOSE_ALIASES.get(key, s)


def _template_purpose(data_dir, template_id: str) -> str:
    """The purpose written next to an approved template, so a reminder isn't treated as a sales text."""
    try:
        for row in rules_mod.approved_templates(data_dir) or []:
            if str(row.get("template_id", "")).strip().lower() == template_id.strip().lower():
                purpose = _norm_purpose(row.get("purpose"))
                return purpose if purpose in PURPOSES else ""
    except Exception:  # noqa: BLE001
        pass
    return ""


def _ended_words(expired) -> str:
    """", your Florida license ended 2025-08-31" for licenses past their end date, or ""."""
    parts = ["your %s license ended %s" % (_state_name(c), d) for c, d in (expired or [])]
    if not parts:
        return ""
    return ", " + (parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1])


def _states_phrase(states: List[str], joiner: str = "and") -> str:
    names = [_state_name(s) for s in states]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " " + joiner + " " + names[-1]


# ---------------------------------------------------------------- lead-capture forms

_PHONE_FIELD = re.compile(r"phone|mobile|cell|\btel\b|^tel|sms|text_?number|whats_?app|tel[eé]fono|celular|m[oó]vil", re.I)
_EMAIL_FIELD = re.compile(r"e-?mail|correo", re.I)
_INPUT_TAG = re.compile(r"<(?:input|textarea)\b[^>]*>", re.I)
_FORM_PHRASE_PHONE = re.compile(r"\b(?:enter|type|leave|add|share|give us|drop)\s+(?:in\s+)?your\s+(?:best\s+)?(?:phone|mobile|cell)\b", re.I)
_FORM_PHRASE_EMAIL = re.compile(r"\b(?:enter|type|leave|add|share|give us|drop)\s+(?:in\s+)?your\s+(?:best\s+)?e-?mail\b", re.I)
_QUOTE_FORM = re.compile(r"<form\b|<button\b|type=[\"']?submit", re.I)


def _form_collects(fields, text: str) -> set:
    """Which contact details a form asks for: a set with "phone" and/or "email"."""
    kinds = set()
    for f in fields or []:
        if isinstance(f, dict):
            label = " ".join(str(f.get(k) or "") for k in ("name", "type", "label", "id", "autocomplete"))
        else:
            label = str(f or "")
        if _PHONE_FIELD.search(label):
            kinds.add("phone")
        if _EMAIL_FIELD.search(label):
            kinds.add("email")
    text = text or ""
    for tag in _INPUT_TAG.findall(text):
        if re.search(r"type=[\"']?tel\b", tag, re.I) or _PHONE_FIELD.search(" ".join(re.findall(r"(?:name|id|placeholder|autocomplete)=[\"']?([^\"'\s>]+)", tag, re.I))):
            kinds.add("phone")
        if re.search(r"type=[\"']?email\b", tag, re.I) or _EMAIL_FIELD.search(" ".join(re.findall(r"(?:name|id|placeholder|autocomplete)=[\"']?([^\"'\s>]+)", tag, re.I))):
            kinds.add("email")
    if _QUOTE_FORM.search(text) or re.search(r"\bget (?:a|my|your) (?:free )?quote\b", text, re.I):
        if _FORM_PHRASE_PHONE.search(text):
            kinds.add("phone")
        if _FORM_PHRASE_EMAIL.search(text):
            kinds.add("email")
    elif _FORM_PHRASE_PHONE.search(text):
        kinds.add("phone")
    elif _FORM_PHRASE_EMAIL.search(text):
        kinds.add("email")
    return kinds


# What consent wording has to cover, part by part, in each language we read (templates/consent-wording.md).
# A part counts when any language's pattern finds it, so a form can be in English, Spanish or both.
# To add a language, add one entry with the same eight keys.
_CAP = r"[A-Z\u00c0-\u00de]"  # a capital letter, accents included
CONSENT_LANGUAGES: Dict[str, Dict[str, "re.Pattern"]] = {
    "en": {
        "who": re.compile(r"\b(?:from|by)\s+(?:" + _CAP + r"[\w.&'-]*\s*){1,6}"
                          r"|(?:" + _CAP + r"[\w.&'-]*\s+(?:of\s+|and\s+)?){1,8}(?:and\s+its\s+agents\s+)?(?:may|will|can|to)\s+(?:contact|call|text|reach|email)"),
        "calls": re.compile(r"\bcalls?\b", re.I),
        "texts": re.compile(r"\b(?:texts?|text messages?|sms)\b", re.I),
        "automated": re.compile(r"automat|autodial|auto-dial|prerecorded|pre-recorded|artificial", re.I),
        "not_condition": re.compile(r"not\s+(?:a\s+)?(?:condition|required|requirement)\s+(?:of|to|for)\s+(?:any\s+)?(?:purchas|buy)", re.I),
        "how_to_stop": re.compile(r"\b(?:reply|text)\s+stop\b|\bstop\s+to\s+\w+|\bopt[- ]?out\b|\bunsubscribe\b", re.I),
        "rates": re.compile(r"(?:message|msg)\s*(?:&|and)\s*data\s+rates|rates\s+may\s+apply", re.I),
        "privacy": re.compile(r"privacy", re.I),
    },
    "es": {
        # "acepto que Alex Romero de Familia Segura Seguros me contacte", "de parte de ...", "... podrá contactarme"
        "who": re.compile(r"\b(?:de\s+parte\s+de|por\s+parte\s+de)\s+" + _CAP
                          + r"|(?:" + _CAP + r"[\w.&'-]*\s+(?:de\s+|del\s+|y\s+)?){1,8}(?:y\s+sus\s+agentes\s+)?"
                          r"(?:me\s+|le\s+|lo\s+|la\s+|nos\s+)?(?:contacte|contacten|llame|llamen|escriba|escriban|env[ií]e|env[ií]en"
                          r"|pueda[n]?\s+contactar|podr[aá]n?\s+contactar|contactar[aá]n?)"),
        "calls": re.compile(r"\bllamadas?\b", re.I),
        "texts": re.compile(r"\bmensajes?(?:\s+de\s+texto)?\b|\btextos?\b|\bsms\b", re.I),
        "automated": re.compile(r"autom[aá]tic|automatizad|pregrabad|marcador\s+autom|artificial", re.I),
        "not_condition": re.compile(r"no\s+es\s+(?:una\s+)?(?:condici[oó]n|requisito)\s+(?:de|para)\s+(?:la\s+|ninguna\s+)?(?:compra|comprar)", re.I),
        "how_to_stop": re.compile(r"\b(?:responda|responde|conteste|contesta|env[ií]e|envie|env[ií]a|escriba|escribe)\s+(?:con\s+)?(?:la\s+palabra\s+)?[\"\u201c']?(?:alto|stop|parar|baja|cancelar)\b"
                                  r"|\bdarse\s+de\s+baja\b|\bdarte\s+de\s+baja\b|\bcancelar\s+(?:la\s+)?suscripci[oó]n\b", re.I),
        "rates": re.compile(r"\b(?:pueden|podr[ií]an)\s+aplicar(?:se)?\s+(?:las\s+)?(?:tarifas|cargos)|\b(?:tarifas|cargos)\s+(?:est[aá]ndar\s+)?(?:de|por)\s+(?:mensajes|datos|mensajer[ií]a)", re.I),
        "privacy": re.compile(r"privacidad", re.I),
    },
}


def _has_part(text: str, part: str) -> bool:
    return any(lang[part].search(text) for lang in CONSENT_LANGUAGES.values())


def _plain_words(text: str) -> str:
    """Lowercase words and numbers only, one space apart, so wording matches across punctuation, quotes and line breaks."""
    text = re.sub(r"<[^>]+>", " ", str(text or ""))  # page markup isn't part of the wording
    return " ".join(re.findall(r"\w+", text.lower()))


def _wording_on_page(wording: str, shown: str) -> bool:
    """Is the agent's consent wording really there for people to read: all of it, or at least its key sentence?

    The key sentence is the longest one, the one that says who will contact them and how. Matching
    ignores case, punctuation and spacing, so a page that wraps or restyles the words still counts.
    """
    page = _plain_words(shown)
    whole = _plain_words(wording)
    if not page or not whole:
        return False
    if whole in page:
        return True
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", str(wording).strip()) if s.strip()]
    key = _plain_words(max(sentences, key=lambda s: len(_plain_words(s)))) if sentences else ""
    return bool(key) and len(key.split()) >= 6 and key in page


_LABEL_TAG = re.compile(r"<label\b[^>]*>(.*?)</label>", re.I | re.S)
_CONSENT_LABEL_WORDS = re.compile(r"\b(?:agree|consent|contact(?:ed)?|acepto|autorizo|contacten?)\b", re.I)


def _consent_label(form: dict, markup: str = "") -> str:
    """The consent line people actually see on this form: its consent_text, or else a checkbox label in the
    page's markup that asks them to agree ("I agree to be contacted."). Plain text on one line; "" when none."""
    seen = str(form.get("consent_text") or "") if isinstance(form, dict) else ""
    if not seen.strip() and markup:
        for m in _LABEL_TAG.finditer(markup):
            words = " ".join(re.sub(r"<[^>]*>", " ", m.group(1)).split())
            if words and _CONSENT_LABEL_WORDS.search(words) and len(words) <= 400:
                seen = words
                break
    return " ".join(seen.split())


def _visible_label(form: dict, markup: str = "") -> str:
    """_consent_label(), kept short enough to quote."""
    seen = _consent_label(form, markup)
    return seen if len(seen) <= 140 else seen[:137].rstrip() + "..."


def _thin_label_words(form: dict, phone: bool, markup: str = "") -> str:
    """When a form points to a wording reference but shows only a short line ("I agree to be contacted."),
    say in plain words that the line is too thin and what it leaves out. "" when there's no visible line or
    it covers everything."""
    seen = _visible_label(form, markup)
    if not seen:
        return ""
    gaps = _consent_wording_gaps(_consent_label(form, markup), phone)
    if not gaps:
        return ""
    return (" The words people do see there (\"%s\") are too thin to count as consent. They leave out: %s."
            % (seen, "; ".join(gaps)))


def _consent_wording_gaps(text: str, phone: bool) -> List[str]:
    """What consent wording is missing, in plain words (templates/consent-wording.md).

    A form that collects phone numbers needs all six parts. One that collects
    only emails needs who will contact them, how to stop and the privacy link.
    Each part can be in any language in CONSENT_LANGUAGES.
    """
    text = text or ""
    gaps = []
    if not _has_part(text, "who"):
        gaps.append("who will contact them (your name or agency)")
    if phone:
        # calls, texts and "automated" have to be there in the same language's words or any mix of them
        if not (_has_part(text, "calls") and _has_part(text, "texts") and _has_part(text, "automated")):
            gaps.append("that it covers calls and texts, including automated ones")
        if not _has_part(text, "not_condition"):
            gaps.append("that agreeing isn't a condition of buying anything")
    if not _has_part(text, "how_to_stop"):
        gaps.append("how to stop (reply STOP)" if phone else "how to stop (unsubscribe)")
    if phone and not _has_part(text, "rates"):
        gaps.append("that message and data rates may apply")
    if not _has_part(text, "privacy"):
        gaps.append("a link to your privacy policy")
    return gaps


# ---------------------------------------------------------------- ad targeting


def _has_value(v) -> bool:
    if v is None or v is False:
        return False
    if isinstance(v, (list, tuple, set, dict, str)):
        return len(v) > 0 if not isinstance(v, str) else bool(v.strip())
    return True


def _num(v) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"\d+(?:\.\d+)?", str(v or ""))
    return float(m.group(0)) if m else None


def _age_bounds(t: dict):
    """(min, max) ages from any of the accepted shapes; None where it isn't set."""
    a_min = _num(t.get("age_min", t.get("min_age")))
    a_max = _num(t.get("age_max", t.get("max_age")))
    age = t.get("age", t.get("age_range"))
    if isinstance(age, dict):
        a_min = a_min if a_min is not None else _num(age.get("min", age.get("age_min")))
        a_max = a_max if a_max is not None else _num(age.get("max", age.get("age_max")))
    elif isinstance(age, (list, tuple)) and age:
        nums = [_num(x) for x in age]
        a_min = a_min if a_min is not None else nums[0]
        a_max = a_max if a_max is not None else (nums[1] if len(nums) > 1 else None)
    elif isinstance(age, (int, float)) and not isinstance(age, bool):
        a_min = a_min if a_min is not None else float(age)
    elif isinstance(age, str) and age.strip():
        nums = [float(x) for x in re.findall(r"\d+", age)]
        if nums:
            a_min = a_min if a_min is not None else nums[0]
            if len(nums) > 1 and "+" not in age:
                a_max = a_max if a_max is not None else nums[1]
    return a_min, a_max


def _age_phrase(a_min, a_max) -> str:
    if a_min is not None and a_max is not None:
        return "%d to %d" % (a_min, a_max)
    if a_min is not None:
        return "%d and up" % a_min
    return "up to %d" % a_max


def _gender_limited(g) -> bool:
    if not _has_value(g):
        return False
    vals = [g] if isinstance(g, (str, int)) else list(g) if isinstance(g, (list, tuple, set)) else [g]
    words = {str(v).strip().lower() for v in vals}
    if words & {"all", "any", "both", "everyone", "all genders"}:
        return False
    if {"1", "2"} <= words or ({"male", "female"} <= words) or ({"men", "women"} <= words):
        return False
    return True


def _radius_miles(t: dict) -> Optional[float]:
    for k in ("radius_miles", "radius_mi", "radius"):
        v = t.get(k)
        if _has_value(v):
            n = _num(v)
            if n is not None and isinstance(v, str) and re.search(r"\bkm\b|kilomet", v, re.I):
                n = n * 0.621371
            return n
    if _has_value(t.get("radius_km")):
        n = _num(t.get("radius_km"))
        return n * 0.621371 if n is not None else None
    return None


def _log_timestamp(now_arg=None, zone: str = "") -> str:
    """The compliance log's timestamp: always the real clock, in UTC with a Z (decision D2). The time the
    check was for (send_at, or --now, or the real time) goes in checked_for, never here. The arguments are
    kept so older callers still work; they're ignored."""
    return _data.utc_stamp()


def _checked_for(when, zone: str = "") -> str:
    """The time a check was for, for the compliance log's checked_for column. One format everywhere (review round 2):
    ISO 8601 to the second with a numeric offset, in the local time of `zone` (the recipient's, else the agent's own
    time zone, else their home state's): 2026-11-16T14:00:00-05:00.

    when is the planned send time (send_at) when there is one, else the pretend time (--now), else the real time.
    A time with a zone is converted to that local time; a time with no zone already is that local time. With no
    zone known at all, it's UTC, written +00:00 (never Z, so every line has the same shape).
    """
    if not isinstance(when, datetime):
        return ""
    when = when.replace(microsecond=0)
    if zone:
        try:
            if when.tzinfo is not None:
                as_utc = when.astimezone(timezone.utc)
            else:
                as_utc, _exact = tk.from_local(when, zone)
            local, _exact = tk.to_local(as_utc, zone)
            offset = local - as_utc.replace(tzinfo=None)
            return local.replace(tzinfo=timezone(offset)).isoformat(timespec="seconds")
        except Exception:  # noqa: BLE001  fall back to UTC
            pass
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def checked_for_stamp(when, zone: str = "") -> str:
    """The checked_for text for a log line (see _checked_for), for the send hooks, so every line has one format."""
    return _checked_for(when, zone)


_VOICEMAIL_PRIVATE = re.compile(
    r"(\$\s?\d|\b\d[\d,]*(?:\.\d\d)?\s*(?:dollars|a month|per month|/mo)\b|\bpremiums?\b|\bapplication\b|"
    r"\bunderwrit\w*|\bpolicy number\b|\bcoverage amount\b|\bface amount\b)", re.I)


def _words_hashes(item: dict, out: dict) -> str:
    """The compliance log's text_sha256: labeled hashes of the words this result covers ("text:<h>" the words
    checked, "fixed:<h>" a fixed rewrite, "suggested:<h>" suggested words), ";"-separated. Hashed the way
    approvals bind words (approvals.text_hash), so a draft saved later can be matched to its check."""
    from . import approvals as _approvals
    parts = []
    for label, value in (("text", item.get("text")), ("fixed", out.get("rewritten_text")),
                         ("suggested", out.get("suggested_text"))):
        if isinstance(value, str) and value.strip():
            parts.append("%s:%s" % (label, _approvals.text_hash(value)))
    return ";".join(parts)


def _item_ref(item: dict, channel: str, rec: dict) -> str:
    """What the compliance log calls this item: the draft it came from, the person, the template,
    or for a post, ad, page or LinkedIn draft its channel and a short fingerprint of the words
    ("linkedin-3f2a9c1b"), so two checks of the same words line up."""
    for key in ("item_ref", "draft_path", "draft_file", "draft_id"):
        v = str(item.get(key) or "").strip()
        if v:
            return v
    ref = str(rec.get("person_id") or item.get("template_id") or "").strip()
    if ref:
        return ref
    digits = re.sub(r"\D", "", str(rec.get("phone") or ""))
    if len(digits) >= 4:
        return "phone-" + digits[-4:]
    words = (str(item.get("subject") or "") + "\n" + str(item.get("text") or "")).strip()
    return "%s-%s" % (channel or "item", hashlib.sha1(words.encode("utf-8")).hexdigest()[:8])


def _cap_words(channels, one: bool = False) -> str:
    """"calls, texts and voicemails" (or "call, text or voicemail") for the channels a call cap counts."""
    names = {"call": ("call", "calls"), "sms": ("text", "texts"), "voicemail": ("voicemail", "voicemails"),
             "whatsapp": ("WhatsApp message", "WhatsApp messages")}
    words = [names[c][0 if one else 1] for c in channels if c in names] or (["call"] if one else ["calls"])
    if len(words) == 1:
        return words[0]
    return ", ".join(words[:-1]) + (" or " if one else " and ") + words[-1]


def _or_call(why: str) -> str:
    """"You can call Lena yourself. ..." -> "Or call Lena yourself. ...", for a fix that leads with another route."""
    return ("Or c" + why[len("You can c"):]) if why.startswith("You can c") else why


def _or_list(words: List[str]) -> str:
    if len(words) == 1:
        return words[0]
    return ", ".join(words[:-1]) + " or " + words[-1]


def _money(v: float) -> str:
    return ("%d" % v) if float(v).is_integer() else ("%.2f" % v)


_MERGE_FIELD = re.compile(r"\{\{?\s*([a-z0-9_]+)\s*\}?\}")
# What a merge field may hold (decision D16): a short name-like value, never more sentences. Names are up to
# three words of letters; dates and amounts have their own shapes; anything else is a few words with no
# sentence punctuation, at most 40 characters.
_MERGE_NAME = r"[a-z\u00c0-\u024f][a-z\u00c0-\u024f'.-]*(?: [a-z\u00c0-\u024f][a-z\u00c0-\u024f'.-]*){0,2}"
_MERGE_DATE = r"[a-z0-9][a-z0-9 ,/-]{0,24}"
_MERGE_MONEY = r"\$? ?\d[\d,]*(?:\.\d{1,2})?"
_MERGE_OTHER = r"[^.!?\n{}]{1,40}"


def _merge_value_rx(field: str) -> str:
    f = field.lower()
    if "name" in f or f in ("first", "last", "agent", "agency", "client", "insured", "spouse", "carrier"):
        return "(" + _MERGE_NAME + ")"
    if any(w in f for w in ("date", "day", "birthday", "due", "when", "time", "anniversary", "month", "year")):
        return "(" + _MERGE_DATE + ")"
    if any(w in f for w in ("amount", "premium", "payment", "price", "cost", "total", "balance")):
        return "(" + _MERGE_MONEY + ")"
    return "(" + _MERGE_OTHER + ")"


def _template_matches(approved: str, actual: str) -> bool:
    """Exact match after collapsing whitespace, with {merge_fields} matching only a short name, date, amount or a
    few words (decision D16). A filled-in value that reads as selling never matches."""
    def norm(s):
        return " ".join(s.split()).lower()
    a, b = norm(approved), norm(actual)
    if not a:
        return False
    if a == b:
        return True
    parts = _MERGE_FIELD.split(a)
    if len(parts) == 1:
        return False
    # split() with one group gives text, field, text, field, ... text
    rx = "".join(_merge_value_rx(p) if i % 2 else re.escape(p) for i, p in enumerate(parts))
    m = re.fullmatch(rx, b)
    if m is None:
        return False
    for value in m.groups():
        v = value or ""
        if len(v) > 40 or len(v.split()) > 5 or content.reads_as_sales(v):
            return False
    return True


# ---------------------------------------------------------------- check_application

ANNUITY_WORDS = ("annuity", "annuities", "fia", "myga", "spia", "dia", "rila")


def _is_annuity(product: str) -> bool:
    p = product.lower()
    return any(w in re.split(r"[^a-z]+", p) for w in ANNUITY_WORDS) or "annuit" in p


def _application_ok(case: dict, product: str, state: str, data_dir, profile: dict, run: _Run, who: str = "client",
                    training_date: str = "", now=None) -> List[str]:
    """What checked out on an application, in short plain lines (always there, even when it's blocked)."""
    codes = {r["code"] for r in run.reasons} | {n["code"] for n in run.notes}
    lines = []
    if state and not codes & {"NOT_LICENSED_IN_STATE", "LICENSED_STATES_UNKNOWN"}:
        lic = rules_mod.licensed_states(data_dir, case, now)
        if lic and state in lic:
            lines.append("You're licensed in %s, where this %s lives." % (_state_name(state), who))
    if product and _is_annuity(product):
        if "BI_WORKSHEET_MISSING" not in codes:
            lines.append("The best-interest worksheet is done.")
        if "ANNUITY_TRAINING" not in codes:
            lines.append("Your annuity best-interest training is current%s." % (
                (" (finished %s)" % training_date) if training_date else ""))
    if _flag(case.get("replacing")) is False and _flag(case.get("exchange_1035")) is not True and _flag(case.get("existing_coverage")) is not None:
        lines.append("Nothing is being replaced.")
    if "AGENT_ONLY_ACTION" not in codes:
        lines.append("Nothing here signs, submits or pays. Those steps stay with you and the %s." % who)
    return lines


def _case_context(case: dict, data_dir, now) -> Optional["_Context"]:
    """The person on an application case, looked up the same way check_outgoing does, or None.

    An application is a sale, so the person is checked as a sales contact (purpose "quote"): no sales
    call into a state the agent isn't licensed in, Do Not Call counts, and a lead stays a lead.
    The case can name them at the top level (person_id, phone, email, name) or in "recipient".
    """
    rec = {}
    if isinstance(case.get("recipient"), dict):
        rec.update({k: v for k, v in case["recipient"].items() if v not in (None, "")})
    for k in ("person_id", "phone", "email", "name", "first_name"):
        if case.get(k) and not rec.get(k):
            rec[k] = case.get(k)
    if not rec.get("name") and isinstance(case.get("client"), str) and case.get("client").strip():
        rec["name"] = case.get("client").strip()  # "client": "Rosa Delgado"
    if data_dir and rec.get("name") and not (rec.get("person_id") or rec.get("phone") or rec.get("email")):
        found = _data.find_by_name(data_dir, rec.get("name"))
        if found and found.get("person_id"):
            rec["person_id"] = found.get("person_id")
    if not (rec.get("person_id") or rec.get("phone") or rec.get("email")) and data_dir and case.get("household_id"):
        found = _data.find_by_household(data_dir, case.get("household_id"))
        if found:
            rec["person_id"] = found.get("person_id")
    if not (rec.get("person_id") or rec.get("phone") or rec.get("email")):
        return None
    if case.get("state") and not rec.get("state"):
        rec["state"] = case.get("state")
    item = {"item_type": "call", "purpose": "quote", "recipient": rec}
    for k in ("agent_states", "licensed_states"):
        if case.get(k):
            item[k] = case.get(k)
    ctx = _Context(item, data_dir, now, _Run())
    ctx.recipient_check()
    if not (ctx.person or rec.get("phone") or rec.get("email")):
        return None
    return ctx


def _case_person_word(ctx: Optional["_Context"]) -> str:
    """ "lead" for someone who hasn't bought from the agent yet, "client" for a client, "person" when the records
    don't show a purchase (review 3, finding 29). With no person on the case at all, "client"."""
    if ctx is None:
        return "client"
    person = ctx.person or {}
    if person.get("source") == "household" or tk.parse_date(ctx.rec.get("last_purchase_date")):
        return "client"
    if person.get("source") == "lead" or tk.parse_date(ctx.rec.get("last_inquiry_date")):
        return "lead"
    return "person"


def _case_contact_routes(case: dict, data_dir, now) -> Optional[dict]:
    """How the agent can reach the person on this case by hand (for "finish the worksheet with Grace")."""
    ctx = _case_context(case, data_dir, now)
    return ctx.contact_routes() if ctx is not None else None


def _application_ref(case: dict, person_ctx: Optional["_Context"] = None) -> str:
    """What the compliance log calls an application: its case, household or person, so the line can be traced
    back. A client named only by name is looked up (their person_id), else the name itself (review round 2).
    "application" only when the case names none of them."""
    rec = case.get("recipient") if isinstance(case.get("recipient"), dict) else {}
    found_id = str(((person_ctx.person or {}) if person_ctx is not None else {}).get("person_id") or "").strip()
    for v in (case.get("case_id"), case.get("household_id"), case.get("person_id"), rec.get("person_id"), found_id):
        if str(v or "").strip():
            return str(v).strip()
    digits = re.sub(r"\D", "", _data.clean_phone(case.get("phone") or rec.get("phone") or ""))
    if len(digits) >= 4:
        return "phone-" + digits[-4:]
    email = str(case.get("email") or rec.get("email") or "").strip()
    if email:
        return email
    for v in (case.get("client"), case.get("name"), rec.get("name")):
        if isinstance(v, str) and v.strip():
            return v.strip()
    return "application"


def _flag(value):
    """True, False or None (can't tell) from a case field: true/yes/y/1 and false/no/n/0."""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return bool(value) if value in (0, 1) else None
    s = str(value).strip().lower()
    if s in ("true", "yes", "y", "1", "done", "current"):
        return True
    if s in ("false", "no", "n", "0", "none"):
        return False
    return None


# Annuity best-interest training (NAIC Suitability in Annuity Transactions Model Regulation, Model 275).
# The 2020 revision, adopted by the NAIC on 2020-02-13, made it a best-interest rule and set a one-time
# four-credit course; agents trained under the older 2010 version take a one-credit update course. The
# model sets no regular renewal, so a course finished on or after that date counts with no expiry. A
# state or carrier renewal goes in state-rules.json as annuity.training_renewal_months (none is bundled),
# and the stricter rule then applies. Carriers also want their own product training for each annuity;
# that's the agent's to confirm per case (agent_annuity_training_current on the case can only say no).
TRAINING_2020_MODEL = datetime(2020, 2, 13).date()
_TRAINING_WORDS = {
    "missing": ("I don't have the date you finished your annuity best-interest training, and carriers won't accept an annuity "
                "app without it.",
                "Add the date you finished it to your profile (annuity_bi_training in agent/profile.md), then check again. "
                "If you haven't taken it yet, finish it first."),
    "future": ("Your annuity best-interest training date on file ({date}) is in the future, so I can't count it yet.",
               "Fix the date in your profile (annuity_bi_training in agent/profile.md), then check again."),
    "outdated": ("Your annuity best-interest training on file is from {date}, before the 2020 update to the best-interest rule. "
                 "Carriers want the newer training, or its one-hour update course, before an annuity app.",
                 "Take the update course, put the new date in your profile (annuity_bi_training in agent/profile.md), then check again."),
    "expired": ("Your annuity best-interest training on file ({date}) is past the renewal period your rules set.",
                "Renew the training, put the new date in your profile (annuity_bi_training in agent/profile.md), then check again."),
    "said_no": ("You said your annuity training isn't current for this case, and carriers won't accept an annuity app without it.",
                "Finish the training (and the carrier's product training for this annuity), then check again."),
}


def annuity_training(case: dict, data_dir=None, rules: Optional[dict] = None, now: Optional[datetime] = None):
    """("current" | "missing" | "future" | "outdated" | "expired" | "said_no", "YYYY-MM-DD" or "").

    Worked out from the date in agent/profile.md (annuity_bi_training), never from a stored "current" flag.
    With no date in the profile (or no data folder), a date on the case (agent_annuity_training_date or
    annuity_bi_training) is used as the agent's word. agent_annuity_training_current on the case can only
    make it stricter: false means not current, whatever the date says (decision D3).
    """
    raw = ""
    if data_dir:
        try:
            raw = str(rules_mod._agent_profile(data_dir).get("annuity_bi_training") or "").strip()
        except Exception:  # noqa: BLE001  no date we can read
            raw = ""
    if not raw:
        raw = str(case.get("agent_annuity_training_date") or case.get("annuity_bi_training") or "").strip()
    day = tk.parse_date(raw[:10]) if raw else None
    when = day.isoformat() if day else ""
    if _flag(case.get("agent_annuity_training_current")) is False:
        return "said_no", when
    if day is None:
        return "missing", ""
    today = (now if isinstance(now, datetime) else datetime.now()).date()
    if day > today:
        return "future", when
    if day < TRAINING_2020_MODEL:
        return "outdated", when
    try:
        months = int(((rules or {}).get("annuity") or {}).get("training_renewal_months") or 0)
    except (TypeError, ValueError):
        months = 0
    if months > 0 and tk.add_months(day, months) <= today:
        return "expired", when
    return "current", when


def check_application(case: dict, data_dir=None, now: Optional[datetime] = None, dry_run: bool = False) -> dict:
    """The application gates (see _check_application). Never raises: a crash is a blocked ENGINE_ERROR."""
    try:
        return _check_application(case, data_dir, now, dry_run)
    except Exception as exc:  # noqa: BLE001  fail closed
        out = blocked_result("ENGINE_ERROR", "The application check hit a problem, so I'm holding this to be safe.", _CRASH_FIX)
        out["reasons"][0]["detail"] = "%s: %s" % (type(exc).__name__, exc)
        return out


def _check_application(case: dict, data_dir=None, now: Optional[datetime] = None, dry_run: bool = False) -> dict:
    run = _Run()
    case = case if isinstance(case, dict) else {}
    run.levels = levels.load(data_dir, default_override=case.get("_default_level"))
    try:
        rules = rules_mod.load_rules(data_dir)
    except Exception:  # noqa: BLE001
        rules = dict(rules_mod._MINIMAL_RULES)
    try:
        profile = rules_mod.load_profile(data_dir) or {}
    except Exception:  # noqa: BLE001
        profile = {}
    product = str(case.get("product_type") or "").strip()
    state = rules_mod.norm_state(case.get("state"))
    try:
        person_ctx = _case_context(case, data_dir, now)
    except Exception:  # noqa: BLE001  the gates stand without it
        person_ctx = None
    case_state = state
    also_states: List[str] = []
    if person_ctx is not None and person_ctx.person and person_ctx.state:
        # The person is in the records: their state wins (decision D3). When the case names another state, the
        # licensing gate checks both and the reply says they differ (review round 2).
        state = person_ctx.state
        if case_state and case_state != state:
            also_states.append(case_state)
    elif not state and person_ctx is not None and person_ctx.state:
        state = person_ctx.state  # the state on the item, when the case didn't say
    who = _case_person_word(person_ctx)
    training_info = {"status": "", "date": ""}

    def gates():
        action = str(case.get("action") or "").strip().lower()
        if action in ("sign", "e-sign", "esign", "submit", "bind", "pay", "authorize", "authorize_payment"):
            run.add("AGENT_ONLY_ACTION", "blocked",
                    "Insured OS never signs, submits, binds or pays. That step is yours and the client's.",
                    "I'll stop here. Review the application, then do this step yourself with the client.")
        if not product:
            run.add("UNKNOWN_PRODUCT", "warn", "I don't know which product this application is for.",
                    "Add the product type (term, whole life, IUL, final expense or annuity).")
        if product and _is_annuity(product):
            if _flag(case.get("best_interest_worksheet_done")) is not True:
                run.add("BI_WORKSHEET_MISSING", "blocked",
                        "Annuities need a finished best-interest worksheet before the application: the client's needs, goals, finances and why this product fits.",
                        "Finish the best-interest worksheet with the client, then come back to the application.")
            status, when = annuity_training(case, data_dir, rules, now)
            training_info["status"], training_info["date"] = status, when
            if status != "current":
                msg, fix = _TRAINING_WORDS[status]
                run.add("ANNUITY_TRAINING", "blocked", msg.format(date=when), fix.format(date=when))
            if "variable" in product.lower():
                run.add("SECURITIES_LICENSE", "warn", "Variable annuities are securities. You need a securities license and a broker-dealer to sell them.",
                        "Only go ahead if you hold the right securities license.")
        rep, ex1035 = _flag(case.get("replacing")), _flag(case.get("exchange_1035"))
        unclear = [k for k in ("replacing", "exchange_1035")
                   if case.get(k) not in (None, "") and _flag(case.get(k)) is None]
        replacing = rep is True or ex1035 is True
        existing = _flag(case.get("existing_coverage"))
        if unclear and not replacing:
            run.add("REPLACEMENT_NOTICE", "warn",
                    "I can't tell from \"%s\" whether this replaces existing coverage, so I'm treating it as a replacement to be safe. "
                    "A replacement needs the state replacement notice and a careful side-by-side comparison first." % case.get(unclear[0]),
                    "Say yes or no for whether it replaces anything. If it does, fill in the replacement form with the client and keep the comparison in their file.")
        elif replacing:
            run.add("REPLACEMENT_NOTICE", "warn",
                    "This replaces existing coverage%s. The state replacement notice is needed, and the client should see a careful side-by-side comparison first."
                    % (" (a 1035 exchange counts)" if ex1035 else ""),
                    "Fill in the replacement form with the client and keep the comparison in their file.")
        elif existing is True:
            run.add("REPLACEMENT_FORM_CHECK", "note",
                    "They have existing coverage. Many carriers want the replacement form whenever there's existing coverage, even if nothing is being replaced.")
        elif existing is None:
            run.add("EXISTING_COVERAGE_UNKNOWN", "warn",
                    "I don't know if they have existing life insurance or annuities.",
                    "Ask about existing coverage before the application. It decides whether a replacement form is needed.")
        if not state:
            raw = str(case.get("state") or "").strip()
            run.add("UNKNOWN_STATE", "warn",
                    ("The state on this application is written as \"%s\", and I can't tell which state that is" % raw if raw else
                     "I don't know which state this application is for") + ", so I couldn't check your license there or the state's own rules.",
                    "Add the client's state (like FL), then check it again.")
        if also_states:
            run.add("RECORDS_DIFFER", "warn",
                    "This case says %s, but your records say this %s lives in %s. I went by your records and checked your license for both."
                    % (_state_name(also_states[0]), who, _state_name(state)),
                    "Check where they live. If your records are out of date, update them first, then check again.",
                    states=[state] + also_states)
        info = rules_mod.license_info(data_dir, case, now or datetime.now(timezone.utc))
        if not state and info["nowhere"]:
            run.add("NOT_LICENSED_IN_STATE", "blocked",
                    "Your profile doesn't show a license in force in any state%s, so this application can't go ahead."
                    % _ended_words(info["expired"]),
                    "Add the state you're licensed in now to your profile (with its end date), or renew the license, "
                    "then check again.")
        if state:
            licensed = info["states"]
            if licensed is None:
                run.add("LICENSED_STATES_UNKNOWN", "note",
                        "I don't know which states you're licensed in yet, so I couldn't check %s. Add your states to your profile." % _state_name(state))
            else:
                missing = [st for st in [state] + also_states if st not in licensed]
                if missing:
                    where = _states_phrase(missing, joiner="or")
                    ended = _ended_words([e for e in info["expired"] if e[0] in missing])
                    if info["nowhere"]:
                        lead = ("Your profile doesn't show a license in force in any state%s, so this application can't go ahead."
                                % ended)
                    elif ended:
                        lead = "%s, so this application can't go ahead." % (ended[2].upper() + ended[3:])
                    else:
                        lead = "You're not licensed in %s, so this application can't go ahead." % where
                    run.add("NOT_LICENSED_IN_STATE", "blocked",
                            lead + " Only an agent licensed there can take it. "
                            "That also means no sales call to this %s there." % who,
                            ("Renew the license and update its end date in your profile, or refer the %s to an agent who is "
                             "licensed in %s." % (who, where)) if ended or info["nowhere"] else
                            "Get licensed in %s first, or refer the %s to an agent who is." % (where, who),
                            states=missing)
        if state == "NY" or "NY" in also_states:
            run.add("NY_REG_187", "note",
                    "New York follows Regulation 187, its own best-interest rule for life insurance and annuities. Use the New York forms and keep the suitability record.")
        if state and rules_mod.state_rule(rules, state).get("annuity_rule") and product and _is_annuity(product) and state != "NY":
            run.add("STATE_ANNUITY_RULE", "note", "%s has its own annuity rule: %s." % (_state_name(state), rules_mod.state_rule(rules, state)["annuity_rule"]))

    run.check("application", gates)
    out = {"result": run.result(), "reasons": run.reasons, "checks_run": run.checks,
           "rules_version": str(rules.get("version", "unknown"))}
    if run.notes:
        out["notes"] = run.notes
    try:
        out["checked_ok"] = _application_ok(case, product, state, data_dir, profile, run, who, training_info.get("date", ""),
                                            now)
    except Exception:  # noqa: BLE001  the result stands without the summary lines
        out["checked_ok"] = []
    try:
        routes = person_ctx.contact_routes() if person_ctx is not None else None
        if routes:
            out["contact_routes"] = routes
    except Exception:  # noqa: BLE001  the result stands without it
        pass
    if dry_run:
        out["dry_run"] = True
    elif data_dir:
        try:
            app_zone = (((rules_mod.zones_for(rules, state) or [""])[0] if state else "")
                        or rules_mod.agent_home_zone(data_dir, rules))
            _data.append_compliance_log(data_dir, {
                "timestamp": _log_timestamp(now, app_zone),
                "item_type": "application",
                "item_ref": _application_ref(case, person_ctx),
                "recipient_state": state, "checks_run": "application", "result": out["result"],
                "reason": ";".join(r["code"] for r in out["reasons"]),
                "checked_for": _checked_for(now if isinstance(now, datetime) else datetime.now(timezone.utc), app_zone),
            })
        except Exception as exc:  # noqa: BLE001
            out.setdefault("notes", []).append({"code": "LOG_FAILED", "severity": "note",
                                                "message": "I couldn't write the compliance log (%s)." % type(exc).__name__, "fix": ""})
    return out
