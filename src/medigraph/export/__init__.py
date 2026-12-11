"""Open exports of a medigraph graph: RDF (Turtle, N-Triples) and a PyG-ready CSV folder.

Both read a :class:`~medigraph.graph.Graph` and never change it. Stdlib only; ``pyg.load_heterodata``
imports torch_geometric lazily, and only when called.
"""
