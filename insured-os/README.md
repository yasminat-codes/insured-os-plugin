# Insured OS

Insured OS runs a life and annuity insurance business inside Claude. It helps you follow up with leads, get ready for meetings, work through applications, care for clients, and check every message before it goes out.

It's built for US agents who sell term, whole life, IUL, final expense, mortgage protection and annuities. Solo agents, agency owners and team agents all use the same plugin.

## How it fits together

This plugin is the part that lives on your computer: the safety checks, your own records and the shortcuts. The playbooks, the step-by-step help for each job, come from your Insured OS account. Claude fetches them through the **Insured OS account** connector, one step at a time, when you ask for something.

If the connector isn't connected, or your account is paused, the playbooks wait. Everything that protects you and your clients keeps working: stops are honoured, nothing is signed or submitted, you see the exact words before anything goes out, and your own records stay yours to open and use.

## You're in charge

Set each check group to block, warn or off. The default is warn. Insured OS honours stops, leaves application signing and submission to you, and asks you to approve the exact words before sending.

## The one rule that never changes

Claude drafts and prepares. You, the licensed agent, approve anything that goes to a client, a recruit or the public. You do every signature and every submission. Claude never signs, submits or binds an application.

## The safety stops, and their limits

In Claude's desktop app and in Claude Code, these safety stops run on their own:

- **Sending.** The send tools Insured OS knows about (email, texts, WhatsApp, social posts and comments through your connected tools) only go out after the check passed for those exact words and that person, and you said yes. The check runs again right before it goes, so a STOP that came in, a closed calling window or a used-up call limit still stops it.
- **Messages you schedule in another tool.** If you hand a message to your CRM's or Metricool's own scheduler, it's checked when you hand it over, not when that tool sends it later. If someone replies STOP in between, cancel it there too.
- **Carrier applications.** Claude can't click sign, submit, bind or payment buttons. Watch any e-app work, and do the final steps yourself.
- **Opt-outs.** Tell Insured OS when someone says stop ("Mrs. Lee texted STOP"). It records it right away, before anything else. If their words might not mean stop ("Stop by my office tomorrow?"), it asks you first.

## How you use it

Say what you need, or start with a shortcut:

| Shortcut | What it does |
|---|---|
| `/insured-os:today` | Your plan for the day |
| `/insured-os:new-lead` | Add a new lead and get a first message ready for you to approve |
| `/insured-os:new-family` | Start the new family package for a client who said yes |
| `/insured-os:case-update` | Update a pending application |
| `/insured-os:voice-note` | Turn a voice memo after a meeting into notes, tasks and a follow-up draft |
| `/insured-os:practice` | Role-play a client so you can practice |
| `/insured-os:check` | Check a draft before it goes out |
| `/insured-os:setup` | Run setup, or finish, redo or skip any step |

You can type something after a shortcut, like `/insured-os:new-lead Dana Lee, 555-0100, Florida, Facebook form`. None of them send anything.

## What it needs

| Need | Why |
|---|---|
| Claude's desktop app or Claude Code | The safety checks run there |
| An Insured OS account, connected as the **Insured OS account** connector | It brings the playbooks to Claude |
| Python 3.9 or newer | Runs the safety checks |
| A folder on your computer for your data | Your profile, clients, rules and logs live here, never inside the plugin |

See `CONNECTORS.md` for every connector in plain words.

## Where your data lives

In a folder on your own computer. Nothing about your clients goes to Insured OS. The account connector only checks that your account is active and brings you the playbooks.

## If something isn't working

First check that **Insured OS account** shows as connected: open **Customize**, then **Connectors**. Then ask Claude to "run the Insured OS system check". It tells you, in plain words, what's ready and what isn't.

## Terms

Insured OS is licensed, not sold. See `LICENSE` for the terms.
