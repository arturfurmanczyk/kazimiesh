"""How many pieces of a product the warehouses have."""


def available(product, warehouses):
    """Return the number of pieces in all warehouses together."""
    return sum(warehouse[product] for warehouse in warehouses)
