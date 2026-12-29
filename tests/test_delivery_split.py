"""The delivery fee is routed to Uri in the payment split (Uri books and pays the rider), while the 2%
commission stays separate. These are pure-function checks on what each split component comes to."""
from app.agents.checkout.payments import fee


def _order(total, subtotal, delivery_fee, method="delivery", by_distance=True, discount=0):
    d = {"method": method}
    if by_distance:
        d["by_distance"] = True
    return {"total": total, "subtotal": subtotal, "discount_total": discount,
            "delivery_fee": delivery_fee, "delivery": d}


def test_a_chowdeck_delivery_routes_the_whole_delivery_fee_to_uri():
    # items 10,000 + delivery 2,000 = 12,000; commission is 2% of items (200), delivery is the full 2,000
    o = _order(total=1_200_000, subtotal=1_000_000, delivery_fee=200_000)
    assert fee.split_for(o, o["total"]) == 20_000          # 2% of the items only
    assert fee.delivery_split_for(o, o["total"]) == 200_000  # the delivery fee, in full


def test_a_shop_that_delivers_itself_keeps_its_own_delivery_fee():
    # a flat-fee delivery the shop fulfils itself (not by distance) is not Uri's: 0 goes to Uri
    o = _order(total=1_200_000, subtotal=1_000_000, delivery_fee=200_000, by_distance=False)
    assert fee.delivery_split_for(o, o["total"]) == 0


def test_pickup_orders_have_no_delivery_split():
    o = _order(total=1_000_000, subtotal=1_000_000, delivery_fee=0, method="pickup", by_distance=False)
    assert fee.delivery_split_for(o, o["total"]) == 0


def test_a_part_payment_carries_a_proportional_share_of_the_delivery():
    o = _order(total=1_200_000, subtotal=1_000_000, delivery_fee=200_000)
    half = o["total"] // 2
    assert fee.delivery_split_for(o, half) == 200_000 * half // o["total"]


def test_no_delivery_fee_means_no_delivery_split():
    o = _order(total=1_000_000, subtotal=1_000_000, delivery_fee=0)
    assert fee.delivery_split_for(o, o["total"]) == 0
