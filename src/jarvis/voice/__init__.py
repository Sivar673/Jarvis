"""Voice: wake word, endpointing, STT, TTS, and the loop that overlaps them.

Every stage has a real backend and a deterministic stand-in, because a test
that needs a microphone is a test nobody runs, and a latency number from a
stand-in is not a latency number. Both are used: the stand-ins for behaviour
(barge-in, gating, cancellation), the real models for timing.
"""

from __future__ import annotations
