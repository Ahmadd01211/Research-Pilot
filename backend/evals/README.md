# Retrieval evaluation

`rag_cases.json` holds 40 questions over 8 public arXiv papers. The papers are Transformer, BERT, ResNet, Adam, GAN, VAE, LoRA and Chain-of-Thought, each pinned by SHA-256.

## Cases

Each case has a `type`:
- `paraphrase`: the question uses different words from the paper.
- `exact`: the question names a specific term.
- `numeric`: the answer is a number.

Each case also has `contains_all` anchor phrases.

**Gold evidence** is every current chunk of that paper that contains all of its anchor phrases. Matching ignores case and line wrapping. Anchors are checked against real chunks and chosen to match 1–3 chunks, so a broad word cannot inflate recall. A case whose anchors match no chunk fails the run; it is never scored as a silent zero.

## Running it

1. Upload the 8 PDFs to a dedicated evaluation project, and wait until they are indexed.
2. Write a manifest naming the project and documents:
   `{"project_id": ..., "documents": {"transformer": {"id": ...}, ...}}`
3. Copy the files into the api container, then run:
   ```
   python -m scripts.rag_eval --manifest /tmp/eval_manifest.json \
     --cases evals/rag_cases.json --report /tmp/rag_report.json
   ```

## Output

Each question is embedded once, then ranked with the production SQL (`rank_hybrid`) under several fusion settings:
- vector only
- keyword only
- hybrid
- hybrid with each side weighted ×2
- hybrid with RRF k = 20

Each setting runs in two scopes:
- the question's own paper
- the whole corpus, which includes distractor papers

Reported metrics are recall@1, recall@5, recall@10 and MRR, overall and per question type. The JSON report also lists every production-setting question whose gold chunk is not in the top 5.

## When to update cases

A reader or chunker version change can change chunk text. Re-check the anchors after one.
