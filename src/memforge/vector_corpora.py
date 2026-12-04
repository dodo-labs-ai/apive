"""The corpora a vector index holds one collection for (OSS ADR 0061).

One index, built with one Embedding Profile, holds a collection of Memory
vectors and a collection of Source Passage vectors, since one query embedding
serves both.
"""

MEMORY_CORPUS = "memory"
PASSAGE_CORPUS = "passage"
VECTOR_CORPORA = (MEMORY_CORPUS, PASSAGE_CORPUS)
