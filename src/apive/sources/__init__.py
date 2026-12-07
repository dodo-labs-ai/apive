"""The Source domain: what every Source type shares, whatever its connector.

A Source's identity, revisions and projection scope, its access policy and
access changes, its runs, progress and failure ledger, its secrets and binary
Artifacts, the time it gives its content, and the project its content is filed
under. Connector code lives in ``apive.genes``, ``apive.source_adapters`` and
``apive.source_types``; this package names no Source type.
"""
