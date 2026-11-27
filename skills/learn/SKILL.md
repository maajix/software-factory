---
name: learn
description: Show recurring failure signals or propose a role or skill lesson from user feedback. The factory can adopt a role lesson after independent replay. Use for "/factory:learn", when the user corrects a factory agent, or asks what the factory has learned.
argument-hint: "[lesson in the user's words, or empty to show signals]"
---

# Factory learn

CLI: `python3 "${CLAUDE_PLUGIN_ROOT}/bin/factory"`, run from the project root.

Use this skill after factory work when a user correction reveals a standing rule, or when repeated
successful use shows a procedure worth capturing. Keep the lesson short, name the behavior it should
change next time, and include a replayable example. Use [factory eval](../eval/SKILL.md) for changes
that require code or a new test.

- **No argument:** run `factory signals`. If the loaded Factory has its own committed Git checkout,
  use `git -C "${CLAUDE_PLUGIN_ROOT}" log --oneline -10 -- roles skills` for the last learned changes.
  Report the pending signals and available history. Automatic learning requires that source checkout
  for replay and adoption. A packaged install can still report the signals.
- **With a lesson:** run `factory learn --note "$ARGUMENTS"`. It prints a SPAWN action: start that
  agent with the Agent tool exactly as printed. Advance with `factory next --learn-only` and follow
  its SPAWN, RUN and RECORD actions until IDLE or STOP, using the same protocol as
  [factory run](../run/SKILL.md).
  Report whether the change was adopted, saved for replay, rejected, or unnecessary. On STOP, report the reason.
