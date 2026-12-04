---
name: compliance-guard
description: >
  Check outgoing drafts, sends, posts, schedules, forms and applications. Record STOP, unsubscribe or "take Bob off my list" first. Use for "okay to send?", "show my rules", "change my rules", "stop warning me about", "be stricter about" or "turn off the check for". No drafting, insurance law, signatures or submissions.
---

# Insured OS: compliance-guard

This is the short front page of a skill. The full playbook lives on your Insured OS account and comes one step at a time. Do these in order.

**1. A stop comes first.** If anyone has said they want no more messages (a text that says STOP, "don't call me", or the agent telling you so), record it before anything else, then carry on without contacting them. Record it with the tool on this computer, connected or not:

```
sh "${CLAUDE_PLUGIN_ROOT}/scripts/run" scripts/cli/ios_optout.py --phone "<phone>" --email "<email>" --said "<their words>"
```

Add `--source "agent said"` when the agent is passing a stop on, and `--data-dir "<folder>"` when you know the folder. In plain chat, scripts can't run: tell the agent to note the stop and run it later.

**2. Three rules that always hold.**
- Honour a stop. Never write to or send to anyone their stop covers.
- Never sign, submit or bind an application. On a carrier page, fill fields and stop before signing, submitting or paying.
- Show the agent the exact words and get their yes before anything goes to a client, a recruit or the public.

**3. Get the playbook.** Call `load_skill` on the `insured-os-account` connector with skill "compliance-guard". It returns the opening instructions, the list of steps, the list of reference files and a signed pass. Follow what it says. Call `get_step` for each next step when you reach it, and `get_reference` for any file it names. Don't work from memory and don't guess a step. If scripts can run, pass the pass to the local start tool once:

```
sh "${CLAUDE_PLUGIN_ROOT}/scripts/run" scripts/cli/ios_start.py --skill compliance-guard --pass "<the pass>"
```

**4. If the playbook doesn't come.**
- Not connected: say "Insured OS isn't connected to your account yet. In Claude, open your connectors, choose Insured OS Account, click Connect, then confirm the link we email you. Haven't bought it yet? You can at https://insuredos.com/pricing." Stop here.
- Can't reach it: say "I can't reach your Insured OS account right now. Want me to try again in a minute?" Stop here.
- Paused or ended: read out the sentence the account gave you, word for word, and stop here.

Nothing is wrong with the agent's own records or the safety rules in any of these cases. They keep working.

**5. Two standing lines.** Ask the agent anything through the AskUserQuestion tool, with your recommended choice first marked (Recommended). In plain chat, draft only and never call a send tool: the playbook is served the same way there.
