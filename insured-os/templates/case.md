---
# One file per pending application: cases/<case_id>.md
case_id: ""
household_id: ""
person_id: ""            # who gets client updates (blank: the household's main person)
policy_id: ""
carrier: ""              # full carrier name
product_type: ""         # term, whole_life, iul, final_expense, annuity, other
submitted: ""            # YYYY-MM-DD
status: submitted        # preparing, submitted, underwriting, approved, approved_other, declined, postponed, issued, delivered, withdrawn
status_source: ""        # who said it: agent, carrier_email, carrier_portal, carrier_call, client, other
status_as_of: ""         # the date of that email, portal page or call
status_checked: ""       # the day it was last written or confirmed
status_conflict: ""      # filled in by the case tool when two sources disagree, until you settle it
last_client_update: ""   # YYYY-MM-DD
---

# Case notes

## Requirements

| Item (exam, phone_interview, aps, signature, payment, amendment, other) | Status (open, done, waived) | Due | Owner (agent, client, carrier, doctor_office, examiner, unknown) | Source | As of | Next check | Conflict | Note (private if medical) |
|---|---|---|---|---|---|---|---|---|

## Updates
