"""
assistant_tools.py — Personal assistant capabilities for macOS

Provides a set of tools the voice assistant can invoke:
  - send_email
  - read_inbox
  - add_calendar_event
  - read_calendar
  - add_reminder
  - open_or_search

All tools work via AppleScript / native macOS commands. No cloud APIs,
no OAuth, no API keys.

REQUIREMENTS:
  - macOS (uses osascript)
  - Mail.app, Calendar.app, Reminders.app must be set up at least once
    so they have your accounts configured

PERMISSIONS:
  First run of each tool will prompt macOS to grant the calling app
  (your terminal or Python) automation access. Approve once and it's
  remembered.
"""

import json
import re
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

# ============================================================
# FEATURE FLAGS
# ============================================================
# Set to False if Mail.app inbox queries hang or timeout.
# This affects the read_inbox tool only — sending email still works.
# Common reason: a huge Gmail mailbox (100K+ messages) makes AppleScript slow.
# Toggle this from the GUI at any time without restarting.
INBOX_READING_ENABLED = False


# ============================================================
# AppleScript helper
# ============================================================
def run_applescript(script: str, timeout: int = 60) -> tuple[bool, str]:
    """Run an AppleScript and return (success, output_or_error)."""
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode == 0:
            return True, result.stdout.strip()
        return False, result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, f"AppleScript timed out after {timeout}s (Mail/Calendar may be slow on first wake — try again in a few seconds)"
    except Exception as e:
        return False, str(e)


def applescript_quote(s: str) -> str:
    """Escape a string for safe inclusion in an AppleScript double-quoted literal."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


# ============================================================
# Date parsing helper
# ============================================================
def parse_date_phrase(phrase: str) -> datetime | None:
    """
    Parse natural language date phrases into datetime objects.
    Handles: today, tomorrow, yesterday, monday/tuesday/etc.,
             'next monday', 'this friday', 'in 3 days'.
    Returns None if can't parse.
    """
    phrase = phrase.lower().strip()
    now = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    if phrase in ("today",):
        return now
    if phrase in ("tomorrow", "tmrw"):
        return now + timedelta(days=1)
    if phrase in ("yesterday",):
        return now - timedelta(days=1)

    # "in N days"
    m = re.match(r"in (\d+) days?", phrase)
    if m:
        return now + timedelta(days=int(m.group(1)))

    # Day-of-week handling
    weekdays = {
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6,
        "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
    }
    for name, target_dow in weekdays.items():
        if name in phrase:
            today_dow = now.weekday()
            days_ahead = (target_dow - today_dow) % 7
            if "next" in phrase:
                days_ahead = days_ahead + 7 if days_ahead == 0 else days_ahead + 7
            elif days_ahead == 0:
                days_ahead = 7  # default to next week if same day
            return now + timedelta(days=days_ahead)

    # ISO-style date
    try:
        return datetime.fromisoformat(phrase)
    except ValueError:
        pass

    # MM/DD or MM/DD/YYYY
    m = re.match(r"(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?", phrase)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else now.year
        if year < 100:
            year += 2000
        try:
            return datetime(year, month, day)
        except ValueError:
            pass

    return None


# ============================================================
# Tool 1: Email — draft + confirmation flow
# ============================================================
# Email composition uses a two-phase flow:
#   1. draft_email — creates a draft, returns it for review
#   2. send_drafted_email — sends a previously-drafted email
#   3. update_drafted_email — applies edits to a pending draft
#
# The GUI maintains a "pending_draft" state between turns.
# This is the safe pattern: nothing sends until the user explicitly confirms.

def normalize_dictated_email(text: str) -> str:
    """
    Convert voice-dictated email addresses into real ones.

    Voice input typically produces things like:
        "lgj host at gmail.com"      -> "lgjhost@gmail.com"
        "john smith at gmail dot com" -> "johnsmith@gmail.com"
        "mary at yahoo dot com"      -> "mary@yahoo.com"

    Rules:
      - Only triggers if " at " (with surrounding spaces) is present.
      - " at "  -> "@"  (first occurrence only)
      - " dot " -> "."
      - All remaining whitespace stripped (voice often inserts spaces
        inside the local part, e.g. "l g j host" -> "lgjhost").
      - Output lowercased.
      - If " at " is NOT present, returns the input unchanged so real
        contact names ("Pat", "Nathan", etc.) are never mangled.
    """
    if not text:
        return text

    s = text.strip()

    # Bail out if this doesn't look like a dictated address. We need
    # " at " with surrounding spaces — this avoids matching names like
    # "Nathan" or "Patricia" that contain the substring "at".
    if " at " not in s.lower():
        return text  # preserve original casing — it's a name, leave alone

    s = s.lower()
    s = s.replace(" at ", "@", 1)
    s = s.replace(" dot ", ".")
    s = re.sub(r"\s+", "", s)
    return s


def draft_email(to: str, subject: str, body: str) -> dict:
    """
    Create a draft email. Does NOT send. Returns the draft so the
    caller can read it back to the user for confirmation.

    `to` can be either an email address or a contact name. If it's not
    in email format, we try to look it up in Contacts.
    """
    # Normalize voice dictation first ("john at gmail dot com" -> "john@gmail.com").
    # Pure no-op for real names and already-formatted addresses.
    to = normalize_dictated_email(to)

    # Resolve recipient — if it's not already an email address, look it up
    resolved_email = to
    resolved_name = ""

    if "@" not in to:
        lookup = lookup_contact_email(to)
        if lookup.get("success"):
            resolved_email = lookup["email"]
            resolved_name = lookup["name"]
        elif lookup.get("needs_disambiguation"):
            return {
                "success": False,
                "is_draft": False,
                "message": lookup["message"],
                "needs_disambiguation": True,
                "matches": lookup.get("matches", []),
            }
        else:
            return {
                "success": False,
                "is_draft": False,
                "message": (
                    f"Couldn't find a contact named '{to}' in your Contacts. "
                    f"Try with the full email address instead."
                ),
            }

    return {
        "success": True,
        "is_draft": True,
        "to": resolved_email,
        "to_name": resolved_name,
        "subject": subject,
        "body": body,
        "message": format_draft_for_speech(
            f"{resolved_name} at {resolved_email}" if resolved_name else resolved_email,
            subject, body,
        ),
    }


def format_draft_for_speech(to: str, subject: str, body: str) -> str:
    """Format an email draft for read-back to the user."""
    return (
        f"Drafting email to {to}. "
        f"Subject: {subject}. "
        f"Body: {body} "
        f"Should I send it? Say yes to send, no to cancel, or tell me what to change."
    )


def send_drafted_email(to: str, subject: str, body: str) -> dict:
    """Actually send a previously-drafted email via Mail.app."""
    to_safe = applescript_quote(to)
    subj_safe = applescript_quote(subject)
    body_safe = applescript_quote(body)

    script = f'''
    tell application "Mail"
        set newMessage to make new outgoing message with properties {{subject:"{subj_safe}", content:"{body_safe}", visible:false}}
        tell newMessage
            make new to recipient at end of to recipients with properties {{address:"{to_safe}"}}
        end tell
        send newMessage
    end tell
    '''
    success, output = run_applescript(script)
    if success:
        return {"success": True, "message": f"Email sent to {to}."}
    return {"success": False, "message": f"Failed to send: {output}"}


def open_email_in_compose(to: str, subject: str, body: str) -> dict:
    """
    Fallback: open the email in Mail.app's compose window so the user
    can manually send. Used for unusual cases where automatic send isn't desired.
    """
    to_safe = applescript_quote(to)
    subj_safe = applescript_quote(subject)
    body_safe = applescript_quote(body)

    script = f'''
    tell application "Mail"
        activate
        set newMessage to make new outgoing message with properties {{subject:"{subj_safe}", content:"{body_safe}", visible:true}}
        tell newMessage
            make new to recipient at end of to recipients with properties {{address:"{to_safe}"}}
        end tell
    end tell
    '''
    success, output = run_applescript(script)
    if success:
        return {"success": True, "message": f"Opened email to {to} in Mail for manual review."}
    return {"success": False, "message": f"Failed: {output}"}


# Confirmation phrase detection
CONFIRM_PHRASES = [
    "yes", "yeah", "yep", "yup", "yes send it", "send it", "send", "ok send", "ok send it",
    "go ahead", "go ahead and send", "looks good send it", "looks good", "perfect send",
    "confirm", "confirmed", "approved", "fire away", "ship it", "do it",
    "that's good", "that works", "sounds good", "all good",
]

CANCEL_PHRASES = [
    "no", "nope", "cancel", "don't send", "do not send", "stop", "nevermind",
    "never mind", "scratch that", "forget it", "abort", "abandon",
]


def classify_confirmation(query: str) -> str:
    """
    Decide if a user's response to a draft is:
      - 'confirm' → send the draft as-is
      - 'cancel' → throw away the draft
      - 'edit' → modify the draft based on what they said
    """
    q = query.lower().strip().rstrip(".!?")

    # Exact match for confirm
    if q in CONFIRM_PHRASES:
        return "confirm"
    # Strong start match for confirm (e.g. "yes send it now")
    for phrase in CONFIRM_PHRASES:
        if q.startswith(phrase + " ") or q == phrase:
            return "confirm"

    # Exact match for cancel
    if q in CANCEL_PHRASES:
        return "cancel"
    for phrase in CANCEL_PHRASES:
        if q.startswith(phrase + " ") or q == phrase:
            # But "no, change the subject" is an edit, not cancel
            if any(edit_word in q for edit_word in ["change", "instead", "make it", "should", "say", "actually", "but"]):
                return "edit"
            return "cancel"

    # Otherwise it's an edit instruction
    return "edit"


def apply_edit_to_draft(llm, draft: dict, edit_instruction: str) -> dict:
    """
    Use the LLM to apply an edit instruction to a draft email.
    Returns the updated draft.
    """
    prompt = f"""You are editing an email draft based on the user's instruction.

Current draft:
TO: {draft['to']}
SUBJECT: {draft['subject']}
BODY:
{draft['body']}

User's edit instruction: {edit_instruction}

Return the updated draft in this EXACT format (no other text, no markdown):
TO: <recipient email>
SUBJECT: <subject line>
BODY:
<body content, can be multiple lines>
"""
    try:
        response = llm.invoke(prompt)
        raw = response.content.strip()

        # Parse the response
        to_match = re.search(r"TO:\s*(.+)", raw)
        subj_match = re.search(r"SUBJECT:\s*(.+)", raw)
        body_match = re.search(r"BODY:\s*\n?(.+)", raw, re.DOTALL)

        new_to = to_match.group(1).strip() if to_match else draft["to"]
        new_subject = subj_match.group(1).strip() if subj_match else draft["subject"]
        new_body = body_match.group(1).strip() if body_match else draft["body"]

        return {
            "success": True,
            "is_draft": True,
            "to": new_to,
            "subject": new_subject,
            "body": new_body,
            "message": format_draft_for_speech(new_to, new_subject, new_body),
        }
    except Exception as e:
        return {
            "success": False,
            "message": f"Couldn't apply edit: {e}",
            "is_draft": True,
            "to": draft["to"],
            "subject": draft["subject"],
            "body": draft["body"],
        }


# ============================================================
# Tool 2: Read inbox
# ============================================================
def set_inbox_enabled(enabled: bool) -> dict:
    """Toggle inbox reading on or off at runtime."""
    global INBOX_READING_ENABLED
    INBOX_READING_ENABLED = enabled
    return {
        "success": True,
        "enabled": enabled,
        "message": f"Inbox reading {'enabled' if enabled else 'disabled'}",
    }


def is_inbox_enabled() -> bool:
    """Check whether inbox reading is currently enabled."""
    return INBOX_READING_ENABLED


def list_mail_accounts() -> dict:
    """List all Mail.app accounts so user can pick which to read from."""
    script = '''
    tell application "Mail"
        set acctList to {}
        repeat with a in accounts
            set end of acctList to (name of a)
        end repeat
        set AppleScript's text item delimiters to "@@@"
        set output to acctList as string
        set AppleScript's text item delimiters to ""
        return output
    end tell
    '''
    success, output = run_applescript(script, timeout=10)
    if not success:
        return {"success": False, "accounts": [], "message": output}
    accounts = output.split("@@@") if output else []
    return {
        "success": True,
        "accounts": accounts,
        "message": f"{len(accounts)} mail account(s): {', '.join(accounts)}",
    }


def read_inbox(count: int = 5, unread_only: bool = True, account_name: str = "") -> dict:
    """
    Read recent emails. For huge mailboxes (Gmail with 100K+ messages),
    pass account_name to target a specific account's INBOX directly.

    account_name="" reads from the default unified inbox (slow on huge accounts).
    account_name="Gmail" or whatever your account is called targets that account's INBOX folder.
    """
    # Respect the feature flag — disabled by default until user enables it
    if not INBOX_READING_ENABLED:
        return {
            "success": False,
            "messages": [],
            "message": (
                "Inbox reading is currently disabled. "
                "Enable it from the Tools menu in the app once Mail.app is fully synced."
            ),
            "disabled": True,
        }
    if account_name:
        # Target a specific account's INBOX mailbox — much faster than walking
        # the unified inbox on huge Gmail accounts because it only looks at
        # the actual Inbox label, not All Mail.
        acct_safe = applescript_quote(account_name)
        if unread_only:
            script = f'''
            tell application "Mail"
                set acct to first account whose name is "{acct_safe}"
                set inboxRef to mailbox "INBOX" of acct
                set totalCount to (count of messages of inboxRef)
                if totalCount is 0 then return "NO_MESSAGES"
                set startIdx to totalCount - 100
                if startIdx < 1 then set startIdx to 1
                set recentMessages to messages startIdx thru totalCount of inboxRef
                set msgList to {{}}
                set targetCount to {count}
                set foundCount to 0
                repeat with i from (count of recentMessages) to 1 by -1
                    if foundCount ≥ targetCount then exit repeat
                    set m to item i of recentMessages
                    try
                        if read status of m is false then
                            set msgInfo to (subject of m) & "|||" & (sender of m) & "|||" & ((date received of m) as string)
                            set end of msgList to msgInfo
                            set foundCount to foundCount + 1
                        end if
                    end try
                end repeat
                if (count of msgList) is 0 then return "NO_UNREAD"
                set AppleScript's text item delimiters to "@@@"
                set output to msgList as string
                set AppleScript's text item delimiters to ""
                return output
            end tell
            '''
        else:
            script = f'''
            tell application "Mail"
                set acct to first account whose name is "{acct_safe}"
                set inboxRef to mailbox "INBOX" of acct
                set totalCount to (count of messages of inboxRef)
                if totalCount is 0 then return "NO_MESSAGES"
                set startIdx to totalCount - {count} + 1
                if startIdx < 1 then set startIdx to 1
                set recentMessages to messages startIdx thru totalCount of inboxRef
                set msgList to {{}}
                repeat with i from (count of recentMessages) to 1 by -1
                    set m to item i of recentMessages
                    try
                        set msgInfo to (subject of m) & "|||" & (sender of m) & "|||" & ((date received of m) as string)
                        set end of msgList to msgInfo
                    end try
                end repeat
                set AppleScript's text item delimiters to "@@@"
                set output to msgList as string
                set AppleScript's text item delimiters to ""
                return output
            end tell
            '''
    elif unread_only:
        # Unified inbox path — works for small mailboxes
        script = f'''
        tell application "Mail"
            set inboxRef to inbox
            set totalCount to (count of messages of inboxRef)
            if totalCount is 0 then return "NO_MESSAGES"
            set startIdx to totalCount - 200
            if startIdx < 1 then set startIdx to 1
            set recentMessages to messages startIdx thru totalCount of inboxRef
            set msgList to {{}}
            set targetCount to {count}
            set foundCount to 0
            repeat with i from (count of recentMessages) to 1 by -1
                if foundCount ≥ targetCount then exit repeat
                set m to item i of recentMessages
                try
                    if read status of m is false then
                        set msgInfo to (subject of m) & "|||" & (sender of m) & "|||" & ((date received of m) as string)
                        set end of msgList to msgInfo
                        set foundCount to foundCount + 1
                    end if
                end try
            end repeat
            if (count of msgList) is 0 then return "NO_UNREAD"
            set AppleScript's text item delimiters to "@@@"
            set output to msgList as string
            set AppleScript's text item delimiters to ""
            return output
        end tell
        '''
    else:
        script = f'''
        tell application "Mail"
            set inboxRef to inbox
            set totalCount to (count of messages of inboxRef)
            if totalCount is 0 then return "NO_MESSAGES"
            set startIdx to totalCount - {count} + 1
            if startIdx < 1 then set startIdx to 1
            set recentMessages to messages startIdx thru totalCount of inboxRef
            set msgList to {{}}
            repeat with i from (count of recentMessages) to 1 by -1
                set m to item i of recentMessages
                try
                    set msgInfo to (subject of m) & "|||" & (sender of m) & "|||" & ((date received of m) as string)
                    set end of msgList to msgInfo
                end try
            end repeat
            set AppleScript's text item delimiters to "@@@"
            set output to msgList as string
            set AppleScript's text item delimiters to ""
            return output
        end tell
        '''

    success, output = run_applescript(script, timeout=45)
    if not success:
        return {
            "success": False,
            "message": (
                f"Failed: {output} "
                f"Tip: if you have a huge Gmail inbox (100K+ messages), pass account_name "
                f"to target a specific account. Run list_mail_accounts() to see options."
            ),
            "messages": [],
        }
    if output == "NO_MESSAGES":
        return {"success": True, "message": "Inbox is empty.", "messages": []}
    if output == "NO_UNREAD":
        return {"success": True, "message": "No unread messages.", "messages": []}

    messages = []
    for line in output.split("@@@"):
        parts = line.split("|||")
        if len(parts) == 3:
            messages.append({
                "subject": parts[0],
                "sender": parts[1],
                "date": parts[2],
            })
    return {"success": True, "message": f"Found {len(messages)} messages", "messages": messages}


# ============================================================
# Tool 3: Add calendar event
# ============================================================
def add_calendar_event(
    title: str,
    start: datetime,
    duration_minutes: int = 60,
    location: str = "",
    notes: str = "",
    calendar_name: str = "",  # empty = default
) -> dict:
    """
    Create a calendar event. start should be a datetime.
    """
    title_safe = applescript_quote(title)
    location_safe = applescript_quote(location)
    notes_safe = applescript_quote(notes)
    cal_safe = applescript_quote(calendar_name) if calendar_name else ""

    end = start + timedelta(minutes=duration_minutes)

    # AppleScript date format: month/day/year hour:minute:second AM/PM
    start_str = start.strftime("%m/%d/%Y %I:%M:%S %p")
    end_str = end.strftime("%m/%d/%Y %I:%M:%S %p")

    cal_clause = f'calendar "{cal_safe}"' if calendar_name else "calendar 1"

    script = f'''
    tell application "Calendar"
        set startDate to date "{start_str}"
        set endDate to date "{end_str}"
        tell {cal_clause}
            set newEvent to make new event with properties {{summary:"{title_safe}", start date:startDate, end date:endDate, location:"{location_safe}", description:"{notes_safe}"}}
        end tell
        return "OK"
    end tell
    '''
    success, output = run_applescript(script, timeout=15)
    if success:
        return {
            "success": True,
            "message": f"Event '{title}' added to calendar for {start.strftime('%A %B %d at %I:%M %p')}",
        }
    return {"success": False, "message": f"Failed: {output}"}


# ============================================================
# Tool 4: Read calendar
# ============================================================
def read_calendar(date: datetime = None, days: int = 1) -> dict:
    """
    Read calendar events for a specific date or range.
    Default: today. Set days=7 to read the next week.
    """
    if date is None:
        date = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    range_start = date.replace(hour=0, minute=0, second=0)
    # FIX: days=1 means a single day (just `date`), not date + 1 day.
    # End at 23:59:59 of (start + days - 1).
    range_end_date = date + timedelta(days=days - 1)
    range_end = range_end_date.replace(hour=23, minute=59, second=59)

    start_str = range_start.strftime("%m/%d/%Y %I:%M:%S %p")
    end_str = range_end.strftime("%m/%d/%Y %I:%M:%S %p")

    # Skip auto-generated/read-only calendars that are slow and noisy:
    # Birthdays, US Holidays, Siri Suggestions, Subscribed calendars, etc.
    SKIP_CAL_NAMES = (
        "Birthdays", "Birthday", "US Holidays", "United States holidays",
        "Holidays", "Siri Suggestions", "Subscribed",
    )
    skip_clauses = " and ".join(
        f'name does not contain "{n}"' for n in SKIP_CAL_NAMES
    )

    script = f'''
    tell application "Calendar"
        set rangeStart to date "{start_str}"
        set rangeEnd to date "{end_str}"
        set eventList to {{}}
        set targetCals to (every calendar whose {skip_clauses})
        repeat with cal in targetCals
            try
                set calEvents to (every event of cal whose start date >= rangeStart and start date <= rangeEnd)
                repeat with e in calEvents
                    try
                        set eventLoc to location of e
                    on error
                        set eventLoc to ""
                    end try
                    set eventInfo to (summary of e) & "|||" & ((start date of e) as string) & "|||" & ((end date of e) as string) & "|||" & eventLoc
                    set end of eventList to eventInfo
                end repeat
            end try
        end repeat
        if (count of eventList) is 0 then return "NO_EVENTS"
        set AppleScript's text item delimiters to "@@@"
        set output to eventList as string
        set AppleScript's text item delimiters to ""
        return output
    end tell
    '''
    success, output = run_applescript(script, timeout=60)
    if not success:
        return {"success": False, "message": f"Failed: {output}", "events": []}
    if output == "NO_EVENTS":
        date_label = date.strftime('%A %B %d')
        return {
            "success": True,
            "message": f"No events on {date_label}.",
            "events": [],
        }

    events = []
    for line in output.split("@@@"):
        parts = line.split("|||")
        if len(parts) >= 3:
            events.append({
                "title": parts[0],
                "start": parts[1],
                "end": parts[2],
                "location": parts[3] if len(parts) > 3 else "",
            })

    events.sort(key=lambda x: x["start"])

    return {
        "success": True,
        "message": f"Found {len(events)} event(s)",
        "events": events,
    }


# ============================================================
# Tool 5: Add reminder
# ============================================================
def delete_calendar_event(title_match: str, date: datetime = None) -> dict:
    """
    Delete a calendar event by matching its title (case-insensitive partial match).
    Optionally constrain to a specific date. If multiple events match, returns
    a list and asks user to be more specific.

    title_match: text that the event's title contains
    date: optional date to limit the search; None = search next 30 days
    """
    if date is None:
        # Search the next 30 days from now
        range_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        range_end = (range_start + timedelta(days=30)).replace(hour=23, minute=59, second=59)
    else:
        range_start = date.replace(hour=0, minute=0, second=0, microsecond=0)
        range_end = date.replace(hour=23, minute=59, second=59, microsecond=0)

    start_str = range_start.strftime("%m/%d/%Y %I:%M:%S %p")
    end_str = range_end.strftime("%m/%d/%Y %I:%M:%S %p")
    title_safe = applescript_quote(title_match.lower())

    SKIP_CAL_NAMES = (
        "Birthdays", "Birthday", "US Holidays", "United States holidays",
        "Holidays", "Siri Suggestions", "Subscribed",
    )
    skip_clauses = " and ".join(
        f'name does not contain "{n}"' for n in SKIP_CAL_NAMES
    )

    # First, find matching events
    find_script = f'''
    tell application "Calendar"
        set rangeStart to date "{start_str}"
        set rangeEnd to date "{end_str}"
        set matches to {{}}
        set targetCals to (every calendar whose {skip_clauses})
        repeat with cal in targetCals
            try
                set calEvents to (every event of cal whose start date >= rangeStart and start date <= rangeEnd)
                repeat with e in calEvents
                    set s to summary of e
                    if s contains "{title_safe}" or (do shell script "echo " & quoted form of s & " | tr A-Z a-z") contains "{title_safe}" then
                        set matchInfo to s & "|||" & ((start date of e) as string) & "|||" & (uid of e) & "|||" & (name of cal)
                        set end of matches to matchInfo
                    end if
                end repeat
            end try
        end repeat
        if (count of matches) is 0 then return "NO_MATCH"
        set AppleScript's text item delimiters to "@@@"
        set output to matches as string
        set AppleScript's text item delimiters to ""
        return output
    end tell
    '''
    success, output = run_applescript(find_script, timeout=60)
    if not success:
        return {"success": False, "message": f"Failed to search: {output}"}
    if output == "NO_MATCH":
        return {
            "success": False,
            "message": f"No event found matching '{title_match}'.",
            "matches": [],
        }

    # Parse matches
    matches = []
    for line in output.split("@@@"):
        parts = line.split("|||")
        if len(parts) >= 4:
            matches.append({
                "title": parts[0],
                "start": parts[1],
                "uid": parts[2],
                "calendar": parts[3],
            })

    # If multiple matches, return them for user to disambiguate
    if len(matches) > 1:
        summary_parts = []
        for i, m in enumerate(matches[:5], 1):
            summary_parts.append(f"{i}: {m['title']} on {m['start']}")
        return {
            "success": False,
            "needs_disambiguation": True,
            "matches": matches,
            "message": (
                f"Found {len(matches)} events matching '{title_match}': "
                + "; ".join(summary_parts) + ". Which one should I delete? "
                "Be more specific with the title or include the date."
            ),
        }

    # Single match — delete it
    target = matches[0]
    cal_safe = applescript_quote(target["calendar"])
    uid_safe = applescript_quote(target["uid"])
    delete_script = f'''
    tell application "Calendar"
        tell calendar "{cal_safe}"
            set targetEvent to (first event whose uid is "{uid_safe}")
            delete targetEvent
        end tell
        return "OK"
    end tell
    '''
    del_success, del_output = run_applescript(delete_script, timeout=15)
    if del_success:
        return {
            "success": True,
            "message": f"Deleted '{target['title']}' from {target['start']}.",
            "deleted": target,
        }
    return {"success": False, "message": f"Found but couldn't delete: {del_output}"}


# ============================================================
# Tool 5: Add reminder
# ============================================================
def add_reminder(text: str, due: datetime = None, list_name: str = "") -> dict:
    """
    Add a reminder to Reminders.app.
    """
    text_safe = applescript_quote(text)
    list_clause = f'list "{applescript_quote(list_name)}"' if list_name else "default list"

    if due:
        due_str = due.strftime("%m/%d/%Y %I:%M:%S %p")
        due_clause = f', due date:date "{due_str}"'
    else:
        due_clause = ""

    script = f'''
    tell application "Reminders"
        tell {list_clause}
            make new reminder with properties {{name:"{text_safe}"{due_clause}}}
        end tell
        return "OK"
    end tell
    '''
    success, output = run_applescript(script)
    if success:
        msg = f"Reminder added: '{text}'"
        if due:
            msg += f" — due {due.strftime('%A %B %d at %I:%M %p')}"
        return {"success": True, "message": msg}
    return {"success": False, "message": f"Failed: {output}"}


# ============================================================
# Tool: Contact lookup
# ============================================================
def lookup_contact_email(name_query: str) -> dict:
    """
    Look up a contact's email address by name from the macOS Contacts app.
    Returns the email address, or a list of matches if multiple people match.

    name_query: full or partial name to search for (case-insensitive)
    """
    name_safe = applescript_quote(name_query)
    script = f'''
    tell application "Contacts"
        set matches to {{}}
        set searchTerm to "{name_safe}"
        repeat with p in (every person whose name contains searchTerm)
            set personName to name of p
            try
                set emails to value of every email of p
                repeat with e in emails
                    set entry to personName & "|||" & e
                    set end of matches to entry
                end repeat
            end try
        end repeat
        if (count of matches) is 0 then return "NO_MATCH"
        set AppleScript's text item delimiters to "@@@"
        set output to matches as string
        set AppleScript's text item delimiters to ""
        return output
    end tell
    '''
    success, output = run_applescript(script, timeout=15)
    if not success:
        return {
            "success": False,
            "message": (
                f"Couldn't search Contacts: {output}. "
                "First-time use needs Contacts permission — System Settings → "
                "Privacy → Contacts → enable for Terminal/Python."
            ),
            "matches": [],
        }
    if output == "NO_MATCH":
        return {
            "success": False,
            "message": f"No contact found matching '{name_query}'.",
            "matches": [],
        }

    matches = []
    for line in output.split("@@@"):
        parts = line.split("|||")
        if len(parts) == 2:
            matches.append({"name": parts[0], "email": parts[1]})

    if len(matches) == 1:
        m = matches[0]
        return {
            "success": True,
            "message": f"Found {m['name']} at {m['email']}.",
            "matches": matches,
            "name": m["name"],
            "email": m["email"],
        }

    # Multiple matches — return for disambiguation
    listing = "; ".join(f"{m['name']} ({m['email']})" for m in matches[:5])
    return {
        "success": False,
        "needs_disambiguation": True,
        "message": (
            f"Found {len(matches)} matching contacts: {listing}. "
            "Which one? Be more specific."
        ),
        "matches": matches,
    }


# ============================================================
# Tool 6: Open / search
# ============================================================
def open_or_search(target: str = None, url: str = None, query: str = None, **kwargs) -> dict:
    """
    Smart opener:
      - Looks like a URL? Open in browser.
      - Looks like an app name? Launch it.
      - Otherwise? Spotlight search.

    Accepts `target`, `url`, or `query` as aliases — the LLM sometimes
    picks the wrong one despite the schema, so we absorb all three.
    Extra kwargs are swallowed so unexpected param names don't crash.
    """
    target = target or url or query
    if not target:
        return {"success": False, "message": "open_or_search needs a target, url, or query."}
    target_clean = target.strip()

    # URL detection
    if re.match(r"^https?://", target_clean) or "." in target_clean and " " not in target_clean:
        url = target_clean if target_clean.startswith("http") else f"https://{target_clean}"
        success, output = run_applescript(f'open location "{applescript_quote(url)}"')
        if success:
            return {"success": True, "message": f"Opened {url}"}
        return {"success": False, "message": f"Failed: {output}"}

    # Try to open as an app
    script = f'''
    try
        tell application "{applescript_quote(target_clean)}" to activate
        return "APP_OPENED"
    on error
        return "NOT_APP"
    end try
    '''
    success, output = run_applescript(script)
    if success and output == "APP_OPENED":
        return {"success": True, "message": f"Opened {target_clean}"}

    # Fall back to Spotlight search
    try:
        subprocess.run(
            ["open", "-a", "Spotlight"], check=False
        )
        # Use the open command to search
        subprocess.run(
            ["open", f"x-apple-spotlight://?query={target_clean.replace(' ', '%20')}"],
            check=False,
        )
        return {"success": True, "message": f"Searched Spotlight for '{target_clean}'"}
    except Exception as e:
        return {"success": False, "message": str(e)}


# ============================================================
# Tool 7: Weather (via wttr.in — free, no API key)
# ============================================================
def get_weather(location: str = "", units: str = "imperial") -> dict:
    """
    Fetch weather from wttr.in. Free, no API key, plain HTTP.
    location: city name or 'auto' for IP-based; empty = auto.
    units: 'imperial' (F) or 'metric' (C).
    """
    if not location or location.lower() in ("auto", "here", "current location", ""):
        location_part = ""
        location_query = ""
    else:
        # Normalize location: strip extra words, replace spaces with +
        # wttr.in is finicky about location strings — use comma format for US cities
        loc_clean = location.strip()
        # Convert "Detroit Michigan" → "Detroit, MI" type formats
        # Try replacing common state names with abbreviations for better matching
        state_abbrevs = {
            "michigan": "MI", "florida": "FL", "california": "CA", "texas": "TX",
            "new york": "NY", "georgia": "GA", "alabama": "AL", "ohio": "OH",
            "illinois": "IL", "pennsylvania": "PA", "north carolina": "NC",
            "south carolina": "SC", "virginia": "VA", "washington": "WA",
            "oregon": "OR", "colorado": "CO", "arizona": "AZ", "nevada": "NV",
            "massachusetts": "MA", "tennessee": "TN", "indiana": "IN",
            "missouri": "MO", "wisconsin": "WI", "minnesota": "MN", "louisiana": "LA",
        }
        loc_lower = loc_clean.lower()
        for state_full, abbrev in state_abbrevs.items():
            if loc_lower.endswith(" " + state_full):
                city = loc_clean[: -(len(state_full) + 1)]
                loc_clean = f"{city}, {abbrev}"
                break

        location_query = loc_clean
        location_part = urllib.parse.quote(loc_clean)

    url = f"https://wttr.in/{location_part}?format=j1"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        current = data["current_condition"][0]
        nearest = data["nearest_area"][0] if data.get("nearest_area") else None
        area_name = ""
        country = ""
        region = ""
        if nearest:
            area_name = nearest["areaName"][0]["value"]
            if nearest.get("country"):
                country = nearest["country"][0]["value"]
            if nearest.get("region"):
                region = nearest["region"][0]["value"]

        # Sanity check — if user asked for a US city but we got Russia/etc., flag it
        if location_query and country and "united states" not in country.lower():
            # Check if the user's query mentions a US state or US city marker
            us_markers = list(state_abbrevs.values()) + list(state_abbrevs.keys()) + [
                "usa", "united states", "america"
            ]
            user_lower = location_query.lower()
            if any(m.lower() in user_lower for m in us_markers):
                return {
                    "success": False,
                    "message": (
                        f"Couldn't find a clear weather match for '{location_query}'. "
                        f"The closest match was {area_name} in {country}, which doesn't seem right. "
                        f"Try being more specific, like 'Detroit, MI' or 'Detroit, USA'."
                    ),
                }

        if units == "imperial":
            temp = current["temp_F"]
            feels = current["FeelsLikeF"]
            unit_label = "Fahrenheit"
        else:
            temp = current["temp_C"]
            feels = current["FeelsLikeC"]
            unit_label = "Celsius"

        condition = current["weatherDesc"][0]["value"]
        humidity = current["humidity"]
        wind_mph = current["windspeedMiles"]

        today = data["weather"][0] if data.get("weather") else None
        high_low = ""
        if today:
            if units == "imperial":
                high_low = f" High {today['maxtempF']}, low {today['mintempF']}."
            else:
                high_low = f" High {today['maxtempC']}, low {today['mintempC']}."

        # Include region/country in the spoken response so user can verify
        location_label = area_name or "your area"
        if region and country:
            location_label = f"{area_name}, {region}, {country}"
        elif country and country.lower() != "united states of america":
            location_label = f"{area_name}, {country}"

        spoken = (
            f"Currently {temp} degrees {unit_label} in {location_label}, "
            f"{condition.lower()}, feels like {feels}.{high_low}"
        )

        return {
            "success": True,
            "message": spoken,
            "location": area_name,
            "country": country,
            "temp": temp,
            "condition": condition,
            "humidity": humidity,
            "wind_mph": wind_mph,
        }
    except Exception as e:
        return {"success": False, "message": f"Weather fetch failed: {e}"}


# ============================================================
# Tool 8: Quick notes / journaling
# ============================================================
NOTES_FILE = Path.home() / "voice_assistant_notes.md"


def add_note(text: str, tag: str = "") -> dict:
    """
    Append a timestamped note to a markdown journal file in the user's home folder.
    Optional tag is added as a markdown hashtag for easy grep.
    """
    timestamp = datetime.now()
    entry = f"\n## {timestamp.strftime('%Y-%m-%d %I:%M %p')}\n"
    if tag:
        # Clean the tag — alphanumeric only
        tag_clean = re.sub(r"[^a-zA-Z0-9_]", "", tag)
        if tag_clean:
            entry += f"#{tag_clean}\n\n"
        else:
            entry += "\n"
    else:
        entry += "\n"
    entry += text + "\n"

    try:
        with open(NOTES_FILE, "a", encoding="utf-8") as f:
            f.write(entry)
        return {
            "success": True,
            "message": f"Note saved to {NOTES_FILE.name}.",
            "file": str(NOTES_FILE),
        }
    except Exception as e:
        return {"success": False, "message": f"Failed to save note: {e}"}


def read_recent_notes(count: int = 5) -> dict:
    """Read the most recent N notes from the journal."""
    if not NOTES_FILE.exists():
        return {"success": True, "message": "No notes yet.", "notes": []}
    try:
        text = NOTES_FILE.read_text(encoding="utf-8")
        # Split on ## headers (notes are separated by date headers)
        sections = re.split(r"\n(?=## )", text)
        # Filter out empty/header sections
        notes = [s.strip() for s in sections if s.strip().startswith("## ")]
        recent = notes[-count:] if len(notes) > count else notes
        recent.reverse()  # newest first

        if not recent:
            return {"success": True, "message": "No notes yet.", "notes": []}

        # Build spoken summary
        lines = []
        for n in recent[:3]:  # speak only top 3 to keep it short
            # Strip the date header for speech
            content_lines = n.split("\n", 2)
            if len(content_lines) >= 3:
                lines.append(content_lines[2].strip()[:120])
        spoken = f"Your last {len(recent)} note: " if len(recent) == 1 else f"Your last {len(recent)} notes. "
        spoken += " ... ".join(lines)

        return {"success": True, "message": spoken, "notes": recent}
    except Exception as e:
        return {"success": False, "message": f"Failed to read notes: {e}"}


# ============================================================
# Tool 9: Web search via DuckDuckGo Instant Answer API
# ============================================================
def web_search(query: str) -> dict:
    """
    Free DuckDuckGo Instant Answer API. No key required.
    Best for factual lookups: 'who is X', 'what is X', definitions, math, etc.
    Doesn't return general search results — only DDG's curated instant answers
    (Wikipedia, IMDB, etc.).

    For broader queries that don't have an instant answer, returns a fallback
    message suggesting the user phrase it differently.
    """
    encoded = urllib.parse.quote(query)
    url = f"https://api.duckduckgo.com/?q={encoded}&format=json&no_html=1&skip_disambig=1"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        # DDG returns multiple possible answer fields. Try them in order.
        answer = ""
        source = ""

        # 1. Direct answer (math, conversions, etc.)
        if data.get("Answer"):
            answer = data["Answer"]
            source = data.get("AnswerType", "DuckDuckGo")

        # 2. Abstract (Wikipedia-style summary)
        elif data.get("AbstractText"):
            answer = data["AbstractText"]
            source = data.get("AbstractSource", "")

        # 3. Definition (dictionary lookup)
        elif data.get("Definition"):
            answer = data["Definition"]
            source = data.get("DefinitionSource", "")

        # 4. Related topics fallback
        elif data.get("RelatedTopics"):
            topics = data["RelatedTopics"]
            if topics and isinstance(topics, list):
                first = topics[0]
                if isinstance(first, dict) and first.get("Text"):
                    answer = first["Text"]
                    source = "DuckDuckGo related topic"

        if not answer:
            return {
                "success": True,
                "message": (
                    f"DuckDuckGo doesn't have an instant answer for that. "
                    f"Try rephrasing as a factual lookup, like 'who is...' or 'what is...', "
                    f"or open the search in a browser."
                ),
                "answer": "",
                "source": "",
            }

        # Trim very long answers for speech
        spoken_answer = answer if len(answer) < 400 else answer[:397] + "..."

        return {
            "success": True,
            "message": spoken_answer + (f" Source: {source}." if source else ""),
            "answer": answer,
            "source": source,
        }
    except Exception as e:
        return {"success": False, "message": f"Search failed: {e}"}



# Each tool has a name, description (used for routing), and a handler function.
TOOLS = {
    "send_email": {
        "description": "Compose an email. Use when user wants to email someone, write a message, or send a letter. Will draft and ask confirmation before sending.",
        "params": ["to", "subject", "body"],
        "handler": draft_email,  # Always start with a draft
    },
    "read_inbox": {
        "description": "Read recent emails from inbox. Use when user asks about new mail, unread messages, or what's in their inbox.",
        "params": ["count"],
        "handler": read_inbox,
    },
    "add_calendar_event": {
        "description": "Add an event to the calendar. Use when user wants to schedule, book, or add an appointment, meeting, or event.",
        "params": ["title", "start", "duration_minutes", "location"],
        "handler": add_calendar_event,
    },
    "delete_calendar_event": {
        "description": "Delete or cancel an event from the calendar. Use when user says 'delete', 'cancel', 'remove', or 'get rid of' a calendar event.",
        "params": ["title_match", "date"],
        "handler": delete_calendar_event,
    },
    "read_calendar": {
        "description": "Look at calendar events. Use when user asks what's on their calendar, schedule, what they have today/tomorrow/this week.",
        "params": ["date", "days"],
        "handler": read_calendar,
    },
    "add_reminder": {
        "description": "Create a reminder. Use when user says 'remind me to', 'don't let me forget', or wants a to-do item.",
        "params": ["text", "due"],
        "handler": add_reminder,
    },
    "open_or_search": {
        "description": "Open a website, app, or search Spotlight. Use when user says 'open X', 'launch X', 'go to X', or 'find X' for an app or website.",
        "params": ["target"],
        "handler": open_or_search,
    },
    "get_weather": {
        "description": "Get current weather. Use when user asks about weather, temperature, forecast, rain, or 'should I bring a jacket'.",
        "params": ["location"],
        "handler": get_weather,
    },
    "add_note": {
        "description": "Save a quick note or journal entry. Use when user says 'note that', 'remember this', 'log this', 'jot this down', or wants to capture a thought.",
        "params": ["text", "tag"],
        "handler": add_note,
    },
    "read_recent_notes": {
        "description": "Read recent notes from the journal. Use when user asks 'what did I note', 'show my notes', 'what was that thing I wrote'.",
        "params": ["count"],
        "handler": read_recent_notes,
    },
    "web_search": {
        "description": "Look up a factual answer online via DuckDuckGo. Use for 'who is X', 'what is X', definitions, conversions, current facts the assistant might not know.",
        "params": ["query"],
        "handler": web_search,
    },
}


def get_tool_manifest() -> str:
    """Build a string description of all tools for the router prompt."""
    lines = []
    for name, info in TOOLS.items():
        lines.append(f"- {name}: {info['description']}")
    return "\n".join(lines)


# ============================================================
# Tool router — uses LLM to pick which tool (if any)
# ============================================================
TOOL_ROUTER_PROMPT = """You are a tool router for a personal assistant. Given a user request, decide which tool to use.

Available tools:
{manifest}

Rules:
- Return ONLY a JSON object with "tool" and "args" fields.
- If no tool fits, return {{"tool": "none", "args": {{}}}}.
- For dates and times in args, use natural language strings — they will be parsed.
- Be conservative — only return a tool if the user is clearly requesting that action.

Examples:
User: what's on my calendar tomorrow
{{"tool": "read_calendar", "args": {{"date": "tomorrow", "days": 1}}}}

User: remind me to call mom at 5pm
{{"tool": "add_reminder", "args": {{"text": "Call mom", "due": "today 5pm"}}}}

User: send an email to john@example.com about the meeting
{{"tool": "send_email", "args": {{"to": "john@example.com", "subject": "Meeting", "body": "Hi John,\\n\\n"}}}}

User: what's the weather in Paris
{{"tool": "get_weather", "args": {{"location": "Paris"}}}}

User: should I bring a jacket today
{{"tool": "get_weather", "args": {{"location": ""}}}}

User: schedule lunch with sarah on friday at noon
{{"tool": "add_calendar_event", "args": {{"title": "Lunch with Sarah", "start": "friday noon", "duration_minutes": 60}}}}

User: delete the dentist appointment
{{"tool": "delete_calendar_event", "args": {{"title_match": "dentist"}}}}

User: cancel my meeting with bob tomorrow
{{"tool": "delete_calendar_event", "args": {{"title_match": "bob", "date": "tomorrow"}}}}

User: send an email to sarah saying meeting moved to 3pm
{{"tool": "send_email", "args": {{"to": "sarah", "subject": "Meeting moved", "body": "Hi Sarah, just letting you know the meeting is moved to 3pm."}}}}

User: note that the printer is jammed again
{{"tool": "add_note", "args": {{"text": "The printer is jammed again", "tag": "office"}}}}

User: what notes did I take recently
{{"tool": "read_recent_notes", "args": {{"count": 5}}}}

User: who is the president of france
{{"tool": "web_search", "args": {{"query": "president of france"}}}}

User: what's 47 times 89
{{"tool": "web_search", "args": {{"query": "47 * 89"}}}}

User: tell me a joke
{{"tool": "none", "args": {{}}}}

Now route this:
User: {query}

Return only the JSON object, nothing else."""


def route_to_tool(llm, query: str) -> dict | None:
    """
    Use the LLM to decide if a tool should be called.
    Returns a dict {"tool": str, "args": dict} or None if no tool fits.
    """
    prompt = TOOL_ROUTER_PROMPT.format(
        manifest=get_tool_manifest(),
        query=query,
    )
    try:
        response = llm.invoke(prompt)
        raw = response.content.strip()

        # Strip markdown code fences if present
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)

        # Try to find JSON in the response
        json_match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not json_match:
            return None
        parsed = json.loads(json_match.group(0))

        if parsed.get("tool") == "none":
            return None
        if parsed.get("tool") not in TOOLS:
            return None
        return parsed
    except (json.JSONDecodeError, Exception) as e:
        print(f"   Tool router error: {e}")
        return None


def execute_tool(tool_name: str, args: dict) -> dict:
    """
    Run a tool with the given args. Handles date parsing.
    Returns the tool's result dict.
    """
    if tool_name not in TOOLS:
        return {"success": False, "message": f"Unknown tool: {tool_name}"}

    handler = TOOLS[tool_name]["handler"]

    # ----- Argument coercion: aliases and unknown-kwarg drops -----
    # The LLM frequently calls tools with slightly-wrong kwargs ("date"
    # instead of "start", "time" instead of nothing, "event_type" out of
    # nowhere). Rather than adding **kwargs to every tool we centralize
    # the cleanup here, before the call. Two passes:
    #
    #   1. ALIASES: rename common LLM mistakes to the real param.
    #   2. DROP UNKNOWN: any kwarg that isn't in the tool's signature
    #      gets silently dropped. The fallback to default param values
    #      then takes over.
    args = _normalize_tool_args(tool_name, handler, dict(args))

    # Parse date strings into datetime where applicable
    if tool_name == "read_calendar" and "date" in args:
        if isinstance(args["date"], str):
            parsed = parse_date_phrase(args["date"])
            args["date"] = parsed if parsed else datetime.now()

    if tool_name == "delete_calendar_event" and "date" in args and args.get("date"):
        if isinstance(args["date"], str):
            parsed = parse_date_phrase(args["date"])
            args["date"] = parsed  # may be None, that's fine

    if tool_name == "add_calendar_event" and "start" in args:
        if isinstance(args["start"], str):
            parsed = parse_natural_datetime(args["start"])
            if parsed:
                args["start"] = parsed
            else:
                return {"success": False, "message": f"Could not parse date: {args['start']}"}

    if tool_name == "add_reminder" and "due" in args and args["due"]:
        if isinstance(args["due"], str):
            parsed = parse_natural_datetime(args["due"])
            args["due"] = parsed  # may be None, that's OK

    try:
        return handler(**args)
    except TypeError as e:
        return {"success": False, "message": f"Bad args for {tool_name}: {e}"}
    except Exception as e:
        return {"success": False, "message": f"{tool_name} failed: {e}"}


# Per-tool kwarg aliases: LLM-name -> real-param-name.
# Only include aliases that have been observed in real transcripts and
# where the meaning is unambiguous.
_TOOL_KWARG_ALIASES = {
    "add_calendar_event": {
        "date": "start",        # "date='today 11pm'" -> "start='today 11pm'"
        "datetime": "start",
        "when": "start",
        "event_title": "title",
        "name": "title",
    },
    "delete_calendar_event": {
        "title": "title_match",
        "name": "title_match",
        "event": "title_match",
    },
    "read_calendar": {
        "day": "date",
        "when": "date",
    },
    "add_reminder": {
        "title": "text",
        "reminder": "text",
        "name": "text",
        "when": "due",
        "date": "due",
        "datetime": "due",
    },
    "draft_email": {
        "recipient": "to",
        "address": "to",
        "email": "to",
    },
}


def _normalize_tool_args(tool_name: str, handler, args: dict) -> dict:
    """
    Two-pass argument cleanup:
      1. Apply per-tool kwarg aliases (rename LLM mistakes to real params).
      2. Drop any kwargs whose names aren't in the handler's signature.

    Aliases that would overwrite an already-correct kwarg are dropped
    (the real one wins). Returns a new dict; does not mutate input.
    """
    import inspect

    # Pass 1: aliases
    alias_map = _TOOL_KWARG_ALIASES.get(tool_name, {})
    if alias_map:
        renamed = {}
        for k, v in args.items():
            target = alias_map.get(k, k)
            # If the real param is already set, the alias is redundant — drop it.
            if target in renamed:
                continue
            renamed[target] = v
        args = renamed

    # Pass 2: drop kwargs not in the handler's signature
    try:
        sig = inspect.signature(handler)
        valid = set(sig.parameters.keys())
        # If the handler has **kwargs we keep everything
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in sig.parameters.values()
        )
        if not accepts_var_kw:
            args = {k: v for k, v in args.items() if k in valid}
    except (TypeError, ValueError):
        # If introspection fails for some reason, fall through and let
        # handler(**args) raise TypeError as before.
        pass

    return args



def parse_natural_datetime(phrase: str) -> datetime | None:
    """
    Parse 'tomorrow 3pm', 'friday noon', 'monday 9am', etc.
    Returns None if can't parse.
    """
    phrase = phrase.lower().strip()

    # Extract date component
    date_part = None
    for token in ["today", "tomorrow", "yesterday"]:
        if token in phrase:
            date_part = parse_date_phrase(token)
            phrase = phrase.replace(token, "").strip()
            break

    if not date_part:
        # Try day of week
        weekdays = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        for dow in weekdays:
            if dow in phrase:
                date_part = parse_date_phrase(dow)
                phrase = phrase.replace(dow, "").strip()
                if "next" in phrase:
                    phrase = phrase.replace("next", "").strip()
                break

    if not date_part:
        date_part = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    # Extract time component
    hour, minute = 9, 0  # default 9am

    if "noon" in phrase:
        hour = 12
    elif "midnight" in phrase:
        hour = 0
    else:
        # Look for HH:MM am/pm or HHam/pm
        m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", phrase)
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2)) if m.group(2) else 0
            ampm = m.group(3)
            if ampm == "pm" and hour < 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0

    return date_part.replace(hour=hour, minute=minute)


# ============================================================
# Format tool results for speech
# ============================================================
def format_tool_result_for_speech(tool_name: str, result: dict) -> str:
    """
    Convert a tool's structured result into a short spoken summary.
    """
    if not result.get("success"):
        return f"That didn't work. {result.get('message', '')}"

    if tool_name == "read_inbox":
        if result.get("disabled"):
            return result.get(
                "message",
                "Inbox reading is currently off. Click the Inbox button in the app to enable it.",
            )
        msgs = result.get("messages", [])
        if not msgs:
            return "Your inbox is empty."
        if len(msgs) == 1:
            m = msgs[0]
            return f"You have one message from {m['sender']} about {m['subject']}."
        summary = f"You have {len(msgs)} messages. "
        for i, m in enumerate(msgs[:3], 1):
            summary += f"{i}: {m['sender']} about {m['subject']}. "
        return summary

    if tool_name == "read_calendar":
        events = result.get("events", [])
        if not events:
            return result.get("message", "No events found.")
        if len(events) == 1:
            e = events[0]
            return f"You have one event: {e['title']} starting {e['start']}."
        summary = f"You have {len(events)} events. "
        for i, e in enumerate(events[:5], 1):
            summary += f"{i}: {e['title']} at {e['start']}. "
        return summary

    if tool_name == "send_email" and result.get("is_draft"):
        # The draft message is already formatted for speech
        return result.get("message", "")

    if tool_name == "read_recent_notes":
        return result.get("message", "No notes found.")

    if tool_name == "web_search":
        return result.get("message", "No answer found.")

    if tool_name == "get_weather":
        return result.get("message", "Weather unavailable.")

    # Default — use the tool's message field
    return result.get("message", "Done.")


if __name__ == "__main__":
    # Smoke test — verify tools work end-to-end.
    import time as time_module

    print("=" * 60)
    print(" Assistant Tools Smoke Test")
    print("=" * 60)
    print()

    print("Warming up Calendar.app...")
    run_applescript('tell application "Calendar" to activate', timeout=15)
    time_module.sleep(2)
    print("Warmed.\n")

    print("1. Calendar (today)...")
    t0 = time_module.time()
    result = read_calendar()
    print(f"   ({time_module.time() - t0:.1f}s) {result['message']}")
    for e in result.get("events", [])[:5]:
        print(f"   - {e['title']} ({e['start']})")
    print()

    print("2. Mail accounts (list)...")
    t0 = time_module.time()
    accts_result = list_mail_accounts()
    print(f"   ({time_module.time() - t0:.1f}s) {accts_result['message']}")
    accounts = accts_result.get("accounts", [])
    print()

    print("3. Inbox (using unified inbox)...")
    print("   ⚠️  If Mail.app is still syncing a huge mailbox, this will timeout.")
    print("   That's expected — try again after Mail finishes downloading.")
    t0 = time_module.time()
    result = read_inbox(count=3)
    print(f"   ({time_module.time() - t0:.1f}s) {result['message']}")
    for m in result.get("messages", []):
        print(f"   - {m['sender']}: {m['subject']}")
    print()

    if accounts:
        print(f"4. Inbox (targeting first account: '{accounts[0]}')...")
        t0 = time_module.time()
        result = read_inbox(count=3, account_name=accounts[0])
        print(f"   ({time_module.time() - t0:.1f}s) {result['message']}")
        for m in result.get("messages", []):
            print(f"   - {m['sender']}: {m['subject']}")
        print()

    print("5. Weather (auto-locate)...")
    t0 = time_module.time()
    result = get_weather()
    print(f"   ({time_module.time() - t0:.1f}s) {result['message']}")
    print()

    print("6. DuckDuckGo search...")
    t0 = time_module.time()
    result = web_search("Linus Torvalds")
    print(f"   ({time_module.time() - t0:.1f}s) {result['message'][:200]}")
    print()

    print("7. Notes...")
    t0 = time_module.time()
    result = add_note("Smoke test entry", tag="test")
    print(f"   add_note ({time_module.time() - t0:.1f}s): {result['message']}")
    result = read_recent_notes(count=2)
    print(f"   read_recent_notes: {result['message'][:200]}")
    print()

    print("=" * 60)
    print(" Tests complete.")
    print(" If Mail timed out: it's likely still syncing.")
    print(" Wait for the Mail.app progress bar to finish, then re-run.")
    print("=" * 60)
