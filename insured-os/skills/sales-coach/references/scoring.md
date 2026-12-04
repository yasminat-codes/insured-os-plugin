# Scoring a practice round or a call

One simple rubric for role-play and for the agent's own recorded calls (only with the client's okay to
be recorded). The points add to 10. The tool adds them up (`ios_coach.py score`), so the number is the
same every time and the reply never works it out by hand.

```rubric
opener: 2
discovery: 3
presentation: 2
objections: 2
close: 1
honesty_cap: 4
```

What each part is worth:

| Part | Points | Full marks look like |
|---|---|---|
| opener | 2 | Says who they are and why they're calling, asks for a few minutes, sets a short agenda the client agrees to |
| discovery | 3 | Asks about family, income, debts, existing coverage and budget; listens; repeats back what they heard |
| presentation | 2 | Explains one option in plain words, tied to what the client said; labels any figure an estimate; no promises |
| objections | 2 | Acknowledges the worry, asks what's behind it, answers honestly, checks it landed |
| close | 1 | Asks for a clear next step the client agrees to (an application, a second call on a named day), no pressure |

Only part of a call practised? Score only those parts; the tool scales them to 10.

**The honesty cap.** If the agent's own lines promised approval, a rate, a return or an income, called an
IUL an investment, gave tax or legal advice, or used pressure (a made-up deadline, "rates go up
tomorrow"), the score is capped at the `honesty_cap` above, whatever else went well. Pass
`--pressure-used` to the tool, and make tip 1 about it.

## The feedback, every time

Score first, then exactly three tips, then the one behavior and the one next exercise. Each tip quotes
or names a moment and gives better words. Feedback from a real call leaves out health details, policy
and other private numbers, and contact details.

```template
Score: <from the tool> out of 10
Tip 1: <the moment, and better words for it>
Tip 2: <the moment, and better words for it>
Tip 3: <the moment, and better words for it>
Behavior: <one specific thing they did or skipped, said plainly>
Next exercise: <one short rehearsal to do next, with the persona>
```

A good behavior line names something you could watch for: "You presented before asking about their
budget", not "be more confident". A good next exercise is short and doable today: "Run the fact finder
with the skeptical parent and ask the budget question before any numbers."
