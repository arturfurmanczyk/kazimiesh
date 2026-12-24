"""Discount codes. Prices are whole cents, discounts are whole percent."""


def apply(price, code, coupons):
    """Return the price after the coupon."""
    percent = coupons[code.strip().upper()]
    return price - price * percent // 100
