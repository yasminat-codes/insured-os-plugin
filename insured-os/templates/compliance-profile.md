---
# Your compliance profile. The compliance check reads this before every message, post, ad, page and form.
# Your states and the rules from your carriers and upline. See my-rules.json for check levels, or say 'show my rules'.
states_called_into: []          # two-letter state codes you call or text into
a2p_10dlc_registered: false     # true once your texting number is registered for business texting
texting_provider: ""            # your CRM's texting, another tool, or phone (you send drafts yourself)
quiet_hours_override: null      # leave null to use the strictest rule for each state
carrier_ad_preapproval: []      # carriers that want to approve ads and posts first
upline_social_rules: ""
consent_wording_ref: consent-wording.md
approved_templates_ref: approved-templates.md
---

# Compliance profile

Setup fills this in with you. Stop requests are honoured, Insured OS leaves signing and submitting to you, and you see the words before they go out. Other checks follow your settings. This file adds your own: your states, your carriers' rules and your upline's rules.

## Disclaimers I'm required to use

## Carrier or upline rules I follow
