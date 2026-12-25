"""The background job that makes small pictures of products."""


def run(items, done, resize):
    """Make a thumbnail for every item that is not done yet."""
    for item in items:
        if item in done:
            continue
        resize(item)
