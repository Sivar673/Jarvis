

def test_a_pause_is_restored_between_sentences_but_not_inside_one():
    """Chunking strips the pause the engine would have put at a full stop.

    Synthesizing per sentence is what keeps first audio early, but it costs
    the ~230ms the engine spends pausing at a sentence boundary, so the
    sentences arrive run together. The gap is put back — and only where a
    sentence actually ended, because `_split_once` also breaks mid-clause at
    MAX_CHUNK_CHARS and a breath there sounds worse than no breath at all.

    Uses a non-silent double on purpose. SilentSynthesizer emits zeros, so
    "the padding is at the head" is vacuously true against it and the test
    passes even when the gap is appended to the tail instead — which is the
    one placement that would delay the microphone reopening.
    """
    import numpy as np

    from jarvis.voice.tts import (MAX_CHUNK_CHARS, SENTENCE_GAP_MS,
                                  TTS_SAMPLE_RATE, StreamingTTS)

    gap = int(TTS_SAMPLE_RATE * SENTENCE_GAP_MS / 1000)

    class Tone:
        """Non-zero samples, so silence is distinguishable from signal."""

        def warm(self):
            pass

        def synthesize(self, text):
            return np.ones(100 * max(1, len(text)), dtype=np.float32)

    def chunks_for(text):
        return list(StreamingTTS(Tone()).stream([text]))

    # 1. The sentence that follows a full stop carries the gap.
    chunks = chunks_for("First sentence here. Second sentence here.")
    assert len(chunks) == 2
    for position, chunk in enumerate(chunks):
        expected = len(Tone().synthesize(chunk.text)) + (gap if position else 0)
        assert len(chunk.samples) == expected, (
            f"chunk {position} ({chunk.text!r}) is {len(chunk.samples)} "
            f"samples, expected {expected}")

    # 2. The gap is at the head, not the tail. Catches the placement that
    #    would add SENTENCE_GAP_MS before the microphone reopens.
    assert np.all(chunks[1].samples[:gap] == 0), "gap is not at the head"
    assert np.all(chunks[1].samples[gap:] != 0), "signal is not contiguous"
    assert np.all(chunks[-1].samples[-1:] != 0), "stream ends on padding"

    # 3. A break forced mid-clause by MAX_CHUNK_CHARS gains no pause. Without
    #    this case the two full-stop sentences above pass just as well when
    #    every chunk is padded unconditionally.
    runon = "and then " * (MAX_CHUNK_CHARS // 9 + 8)
    forced = chunks_for(runon)
    assert len(forced) >= 2, "expected MAX_CHUNK_CHARS to force a break"
    assert not forced[0].text.rstrip().endswith((".", "!", "?"))
    assert len(forced[1].samples) == len(Tone().synthesize(forced[1].text)), (
        "a chunk following a mid-clause break must not be padded")
