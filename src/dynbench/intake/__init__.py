"""Benchmark intake: register a candidate, inspect it, map its rows, convert, check, and stage it.

Stages and the state each one leaves (one JSON record per candidate under ``<state>/intake/``):

    registered -> inspected -> mapped -> converted -> checked -> staged
                                 \\-> needs_review (any stage that cannot decide on its own)

* ``registry``  keeps the candidates and their status history (append-only events).
* ``inspect``   pins an upstream revision and file hashes, reads a bounded sample of rows.
* ``mapping``   a declarative spec (which fields become payload / reference, task kind, selection);
                an agent drafts it, code checks it, nothing executes model-written code.
* ``convert``   turns pinned upstream rows into ``tasks.jsonl`` + ``source.json`` through the spec.
* ``checks``    runs the same ``bench validate`` and ``bench controls`` a hand-added benchmark must pass.
* ``agent``     the fast, low-cost model that drafts mappings.

Staging writes the benchmark files and a catalog-entry draft; adding it to the catalog stays a
maintainer decision, like reviews.
"""
