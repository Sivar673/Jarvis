# Ready for your end-to-end test

Written 2026-12-20, overnight. Branch `phase-2`, all work pushed.
909 tests passing. Server running on 8765 (`~/Library/Logs/jarvis-web.log`).

## What you asked for

| Ask | Done | Note |
|---|---|---|
| Shorten the hang timeout | yes | 120s -> 30s, DEEP 90s |
| `min_score` to 0.5 | yes | `rag.min_score`, was 0.02 |
| "Only responds after I say it twice" | yes | Root cause was not the wake word |
| Conversation mode (new) | yes | 5 min, resets on speech |
| More wake words (new) | partly | Text side yes, acoustic no — see below |

## The "say it twice" bug

Not the wake word. **The second turn of every session gave up.**

`_begin_turn` cleared `_audio_ready` but not `_speculation_done`, so turn two
started holding turn one's completion flag, and `_speak` breaks its wait the
instant it sees that flag — before the new answer exists. Turn one always
worked; every turn after it spoke "I didn't get an answer for that one",
which is indistinguishable from a wake word that never registered.

Mine, introduced in `9ebf245` when I added the flag. Regression test drives
two real turns and fails without the fix.

Your threshold was separately too high — your voice measured **0.46** against
a 0.60 gate. Now 0.41.

## Conversation mode

One "hey jarvis" opens a five-minute window where **speaking is enough**.

- Refreshed by *speech*, not by turns — thinking out loud keeps it open.
- Refreshed again when Jarvis stops talking, so a long answer doesn't eat
  the window it just opened.
- Needs 200ms of continuous speech; silence resets the evidence, so room
  noise never accumulates into a spurious turn.
- `conversation_idle_s: 0` in settings.json turns it off.

## Wake words — read this one

**The acoustic side is unchanged and I could not change it.** openWakeWord
ships models for `alexa`, `hey_jarvis`, `hey_mycroft`, `hey_rhasspy`,
`timer`, `weather` — and nothing for a bare "Jarvis". A real bare-name
trigger needs a trained model, which is a project, not a config line.

What does work: once the transcript exists, **Hey/Hi/Ok/Okay/Yo Jarvis, a
bare "Jarvis", and the "Jarvus" base.en keeps mishearing** all get stripped,
so "Jarvis, what's the time?" asks the right question. And inside the
conversation window no trigger word is needed at all, which is most of what
you were after.

## Verified tonight

- **Live chat**: capital of France 870ms, "What are you?" 734ms, "add 17 and
  25" -> `42` in 644ms. All correct.
- **Three consecutive turns**: `Four.` / `Still four.` / `It is four. Are we
  checking the calculator or just me?` — the bug is gone and the persona holds.
- **Failover chain**: `gemini:gemini-3.1-flash-lite -> ollama:llama3.1:8b`.
- **Routing**: voice/chat/classify on flash-lite, deep on helium, index local.
- **Voice**: Jamie (en-GB, premium).
- **`jarvis setup`**: 9 of 11 ready.

## Still broken or unverified

1. **Calendar + Reminders have no access.** The one thing needing you:
   run `.venv/bin/jarvis brief` and accept both dialogs.
2. **The voice path has not been tested by me with a real microphone** —
   I can't speak. Everything above is headless. Your test tomorrow is the
   first real exercise of wake -> conversation window -> reply.
3. **Rotate the Gemini key.** It is in a chat transcript.
4. **Never verified, from earlier phases**: watch<->phone relay, Siri intents,
   CarPlay (blocked on entitlement), watch complication.
5. **Dead policy rules** for `git.*`, `creds.read`, `pkg.install`,
   `system.settings` are still in place.
6. **A confident Whisper hallucination** still reaches the model. Silence
   padding and high no-speech transcripts are rejected now; a fluent
   invention scored as real speech is not distinguishable at that layer.
7. **`gemini-4` family is quota-blocked** on the free tier (429). The
   strongest models need billing, not code.

## If tomorrow goes wrong

The session prints what it heard:

    wake heard at 0.46, threshold 0.41

and on exit, the best score against the gate. If wake scores sit above the
threshold and still nothing fires, it is the playback gate, not sensitivity —
a different bug, and that number is what I'd need to chase it.
