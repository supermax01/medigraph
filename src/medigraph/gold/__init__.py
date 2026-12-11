"""Gold facts computed from raw FHIR bundles only.

This package never reads the graph and imports only the standard library and ``medigraph.gold.*``
(D12; checked by ``tests/test_gold.py``). It has its own reader, reference resolver and date parser,
written from ``docs/eval-spec.md``. All data it is run on in this repo is synthetic.
"""
