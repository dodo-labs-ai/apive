"""The conversation layer shared by every conversation Source.

A conversation connector implements only the provider port
(:mod:`apive.conversations.port`). An executor runs the port for one
collection request and writes the Collection Manifest
(:mod:`apive.conversations.manifest`). The conversation layer
(:mod:`apive.conversations.layer`) owns every conversation rule on the
server: message identity, thread and window Units, membership, proven
intervals, conversation status, absence and retention. A connector's Gene,
a :class:`~apive.genes.conversation_gene.ConversationGene`, binds a sync
run to the layer.
"""
