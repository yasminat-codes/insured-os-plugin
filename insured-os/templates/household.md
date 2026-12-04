---
# One file per household: clients/<household-slug>/household.md
household_id: ""
name: ""                 # for example "Rivera household"
primary_person_id: ""
state: ""                # two-letter state code; people in this household use it unless their own block says otherwise
preferred_channel: ""    # sms, email, whatsapp or phone
members: []              # person_ids
next_review: ""          # YYYY-MM-DD
source_lead_id: ""
tags: []
kit_status: not_started  # not_started, stage_a, stage_b, stage_c, stage_d, stage_e
---

# Household notes

## People

<!--
One ```person block per person. Keep the rules simple so scripts can read it:
- one "key: value" per line, no nesting, no indenting
- blank means unknown
- lists are comma separated (role: insured, owner)
- consent is yes, no or revoked, one group of four keys per channel (sms, call, email, whatsapp)
- health_notes is private: it never goes in a message, post or page
Copy the empty block below for each person and fill it in.
-->

```person
person_id:
household_id:
first_name:
last_name:
role:
birthday:
phone:
email:
consent_sms:
consent_sms_date:
consent_sms_source:
consent_sms_wording_ref:
consent_call:
consent_call_date:
consent_call_source:
consent_call_wording_ref:
consent_email:
consent_email_date:
consent_email_source:
consent_whatsapp:
consent_whatsapp_date:
consent_whatsapp_source:
dnc_status:
health_notes:
```

## Policies

<!--
One ```policy block per policy, same rules as people. policy_number and
commission details are private.
-->

## Next conversations
