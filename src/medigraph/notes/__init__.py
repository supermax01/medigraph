"""Note extraction (M5): concept mentions with negation, from note text into ``Mention`` nodes.

* ``extract``: the ``Extractor`` protocol and ``DictNegExExtractor``, a dictionary matcher over
  ``lexicon.tsv`` with NegEx-style negation rules (after Chapman et al. 2001, with our own short lists).
* ``lexicon``: builds ``lexicon.tsv`` from the cohort's displays plus the display and synonym forms of the
  injector's vocabulary file (its held-out forms are left out on purpose).
* ``graph_notes``: ``add_mentions`` turns hits into ``Mention`` nodes with ``MENTIONED_IN`` and
  ``REFERS_TO`` edges of kind ``extracted``.
* ``medcat_adapter``: an optional adapter for a MedCAT v2 ``CAT`` object (not run against a real model pack).

This package is system side: it never imports ``medigraph.synth`` (the injector) or ``medigraph.gold``,
and never names gold files (checked by ``tests/test_notes_leakage.py``). All notes in this repo are
synthetic.
"""
