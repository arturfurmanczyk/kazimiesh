"""The shopping cart. Prices are whole cents, discounts are whole percent."""


def add(cart, product, quantity):
    """Put a product into the cart."""
    cart.append({**product, "quantity": quantity})


def line_total(line):
    """Return the price of one line after its discount."""
    price = line["price"] * line["quantity"]
    return price - price * line["discount"] // 100


def total(cart):
    """Return the price of the whole cart."""
    return sum(line_total(line) for line in cart)
