"""Product search, answered by an outside search provider."""


def search(query, provider):
    """Return the products close to the best match. The provider returns the best first."""
    hits = provider(query.strip().lower())
    best = hits[0]["score"]
    return [hit for hit in hits if hit["score"] >= best / 2]
