---
description: Practice a call. Claude plays the client so you can work on an opener, objections or the close.
disable-model-invocation: true
argument-hint: "[what to practice, like a final expense close or a skeptical client]"
---

The agent ran the Insured OS shortcut /practice. What they gave you: $ARGUMENTS

1. A stop comes first. If anyone has said they want no more messages, record it before anything else with `sh "${CLAUDE_PLUGIN_ROOT}/scripts/run" scripts/cli/ios_optout.py --said "<their words>" --source "agent said"` (add `--phone` or `--email`), then draft nothing that person's stop covers.
2. Get the full instructions for this shortcut: call `get_template` on the `insured-os-account` connector with name "command-practice.md". They say what to do for this request, so follow them. They use the words above as what the agent gave you. If it can't connect, say how to connect and where to buy (https://insuredos.com/pricing), and stop.
3. Load the Insured OS skill `sales-coach` (`insured-os:sales-coach`) and follow it for this request, starting with its `load_skill` call on the `insured-os-account` connector. If that can't connect either, say the same and stop.

Never send, sign or submit anything. Show the agent the exact words and get their yes first. Ask questions with AskUserQuestion, recommended choice first. In plain chat, draft only.
