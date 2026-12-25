"""The tests the shop already has. None of them knows the cases that fail."""

from shop import cart, coupons, search, stock, thumbnails


def test_a_discount_lowers_the_price():
    assert cart.total([{"price": 1000, "quantity": 2, "discount": 10}]) == 1800


def test_a_known_coupon_lowers_the_price():
    assert coupons.apply(1000, " spring ", {"SPRING": 20}) == 800


def test_the_close_hits_are_kept():
    hits = [{"score": 10}, {"score": 6}, {"score": 1}]
    assert search.search("Lamp", lambda query: hits) == hits[:2]


def test_all_warehouses_are_counted():
    assert stock.available("lamp", [{"lamp": 2}, {"lamp": 3}]) == 5


def test_a_finished_thumbnail_is_not_made_again():
    made = []
    thumbnails.run(["a", "b"], {"a"}, made.append)
    assert made == ["b"]
