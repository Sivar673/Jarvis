"""Personal knowledge: ingest the user's files, retrieve the relevant parts.

## The part that is not standard RAG

Retrieved text goes into the prompt. That makes retrieval an *ingestion
channel*, and this project already has a hard rule about those: content the
assistant did not author may inform a response but must never by itself
trigger a confirm-tier action.

So a chunk pulled out of the index is ingested against the turn, exactly like
a web page or a shell result, and the turn is tainted for it. The consequence
is deliberate and worth stating plainly, because it will look like a bug:
**a turn that consulted your documents cannot spend a standing grant.** Ask
Jarvis to read your notes and then write a file, and you get a prompt.

That is not conservatism for its own sake. "Summarise this PDF and email the
summary to my accountant" is the canonical prompt-injection delivery vehicle,
and the PDF is the attacker's input even when the user is the one who saved
it — Jarvis cannot tell a file you wrote from a file someone sent you. The
alternative is trusting document content because of where it sits on disk,
which is the thing the trust boundary exists to refuse.
"""

from jarvis.rag.documents import Chunk, Document, chunk_text, load_document, load_folder
from jarvis.rag.index import KnowledgeIndex, Retrieved

__all__ = ["Chunk", "Document", "KnowledgeIndex", "Retrieved",
           "chunk_text", "load_document", "load_folder"]
