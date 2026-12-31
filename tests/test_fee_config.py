"""Uri's configurable checkout commission: banded tier resolution, validation, and that an order's frozen
rate is honoured (including back-compat with the old single-rate snapshot). See
app/agents/checkout/payments/fee_config.py and fee.py."""
import pytest

from app.agents.checkout.payments import fee, fee_config


# ── banded resolution ─────────────────────────────────────────────────────────
def _snap(tiers, uri=True):
    return {"uri": uri, "mode": "banded", "basis": "item_subtotal", "tiers": tiers}


def test_default_snapshot_is_2pct_capped_2000():
    snap = fee_config.snapshot(fee_config.DEFAULT, uri_on=True)
    assert fee_config.cut(1_000_00, snap) == 2_000       # N1,000 -> 2% = N20 (2000 kobo)
    assert fee_config.cut(500_000_00, snap) == 200_000   # huge -> capped at N2,000


def test_banded_picks_the_band_for_the_whole_order():
    # 1% up to N20,000, 0.5% above (the CEO's example), no caps
    tiers = [
        {"up_to": 20_000_00, "bp": 100, "cap": 0, "min": 0, "flat": 0},
        {"up_to": None, "bp": 50, "cap": 0, "min": 0, "flat": 0},
    ]
    snap = _snap(tiers)
    assert fee_config.cut(10_000_00, snap) == 10_000     # N10,000 -> 1% = N100
    assert fee_config.cut(20_000_00, snap) == 20_000     # boundary inclusive -> 1% = N200
    assert fee_config.cut(30_000_00, snap) == 15_000     # N30,000 -> whole order at 0.5% = N150


def test_cap_min_and_flat_apply():
    snap = _snap([{"up_to": None, "bp": 100, "cap": 5_000, "min": 1_000, "flat": 500}])
    assert fee_config.cut(10_000_00, snap) == 5_000      # 1% = N100 +N5 flat -> N105, capped at N50
    assert fee_config.cut(100_00, snap) == 1_000         # 1% of N100 = N1 +N5 flat = N6 -> floored to min N10
    assert fee_config.cut(0, snap) == 0                  # empty order -> no min


def test_disabled_or_uri_off_is_zero():
    tiers = [{"up_to": None, "bp": 200, "cap": 0, "min": 0, "flat": 0}]
    assert fee_config.cut(10_000_00, _snap(tiers, uri=False)) == 0
    assert fee_config.cut(10_000_00, fee_config.snapshot({"enabled": False, "tiers": tiers}, uri_on=True)) == 0


# ── validation ────────────────────────────────────────────────────────────────
def test_validate_requires_one_catchall():
    with pytest.raises(ValueError):
        fee_config.validate({"tiers": [{"up_to": 20_000_00, "bp": 100}]})          # no top band
    with pytest.raises(ValueError):
        fee_config.validate({"tiers": [{"up_to": None, "bp": 100}, {"up_to": None, "bp": 50}]})  # two


def test_validate_rejects_bad_rate_and_dup_bounds():
    with pytest.raises(ValueError):
        fee_config.validate({"tiers": [{"up_to": None, "bp": 20_000}]})            # >100%
    with pytest.raises(ValueError):
        fee_config.validate({"tiers": [{"up_to": 1000, "bp": 10}, {"up_to": 1000, "bp": 20}, {"up_to": None, "bp": 5}]})


def test_validate_min_not_above_cap():
    with pytest.raises(ValueError):
        fee_config.validate({"tiers": [{"up_to": None, "bp": 100, "cap": 1_000, "min": 2_000}]})


def test_validate_clean_roundtrips_and_sorts():
    clean = fee_config.validate({"enabled": True, "tiers": [
        {"up_to": None, "percent": None, "bp": 50},
        {"up_to": 20_000_00, "bp": 100},
    ]})
    assert [t["up_to"] for t in clean["tiers"]] == [20_000_00, None]      # bounded first, catch-all last


# ── fee.py uses the order's frozen snapshot ───────────────────────────────────
def _order(items, total=None, paid=None, fee_rule=None):
    total = items if total is None else total
    return {"subtotal": items, "discount_total": 0, "total": total,
            "paid_amount": paid if paid is not None else total, "refunded_amount": 0,
            "fee_rule": fee_rule}


def test_uri_fee_uses_tiered_snapshot():
    snap = _snap([{"up_to": 20_000_00, "bp": 100, "cap": 0, "min": 0, "flat": 0},
                  {"up_to": None, "bp": 50, "cap": 0, "min": 0, "flat": 0}])
    assert fee.uri_fee(_order(30_000_00, fee_rule=snap), 30_000_00) == 15_000     # 0.5%


def test_uri_fee_backcompat_old_single_rate_snapshot():
    old = {"on": True, "uri_percent": 2, "uri_most": 200_000, "fee": {}}
    assert fee.uri_fee(_order(1_000_00, fee_rule=old), 1_000_00) == 2_000         # old 2%


def test_uri_fee_no_snapshot_falls_back_to_default():
    assert fee.uri_fee(_order(1_000_00, fee_rule=None), 1_000_00) == 2_000        # pre-panel 2%


def test_uri_fee_scales_with_partial_payment():
    snap = _snap([{"up_to": None, "bp": 100, "cap": 0, "min": 0, "flat": 0}])
    o = _order(10_000_00, total=10_000_00, paid=5_000_00, fee_rule=snap)
    assert fee.uri_fee(o, 5_000_00) == 5_000                                      # 1% of 10k = N100, half paid -> N50


def test_rule_embeds_tiers_and_on_flag():
    cfg = {"enabled": True, "tiers": [{"up_to": None, "bp": 100, "cap": 0, "min": 0, "flat": 0}]}
    r = fee.rule(on=False, uri=True, provider_fee={"bp": 150}, cfg=cfg)
    assert r["on"] is False and r["uri"] is True and r["tiers"][0]["bp"] == 100
    assert r["fee"] == {"bp": 150}


def test_payment_fee_zero_when_customer_not_paying():
    r = fee.rule(on=False, uri=True, provider_fee={"bp": 150}, cfg=fee_config.DEFAULT)
    assert fee.payment_fee(10_000_00, 10_000_00, r) == 0


# ── editable payment-company (processor) override ─────────────────────────────
def test_processor_override_absent_uses_provider_rate():
    # No override saved -> the provider's own file rate flows through unchanged.
    file_rate = {"bp": 150, "most": 200_000, "flat": 0, "flat_from": 0}
    cfg = fee_config.normalize({"tiers": [{"up_to": None, "bp": 100}]})
    assert cfg["processor"] == {}
    assert fee_config.effective_processor(cfg, file_rate) == file_rate


def test_processor_override_wins_when_set():
    file_rate = {"bp": 150, "most": 200_000, "flat": 0, "flat_from": 0}
    cfg = fee_config.normalize({"tiers": [{"up_to": None, "bp": 100}], "processor": {"bp": 175}})
    assert cfg["processor"]["bp"] == 175
    eff = fee_config.effective_processor(cfg, file_rate)
    assert eff["bp"] == 175 and eff["flat"] == 0 and eff["most"] == 0


def test_empty_processor_object_is_not_an_override():
    # A bare {} (or missing keys) must not pin the rate — the provider's own rate keeps flowing.
    file_rate = {"bp": 150}
    cfg = fee_config.normalize({"tiers": [{"up_to": None, "bp": 100}], "processor": {}})
    assert cfg["processor"] == {}
    assert fee_config.effective_processor(cfg, file_rate) == file_rate


def test_validate_keeps_and_bounds_processor_override():
    clean = fee_config.validate({"tiers": [{"up_to": None, "bp": 50}],
                                 "processor": {"bp": 175, "flat": 10_000, "flat_from": 250_000, "most": 200_000}})
    assert clean["processor"] == {"bp": 175, "flat": 10_000, "flat_from": 250_000, "most": 200_000}
    with pytest.raises(ValueError):
        fee_config.validate({"tiers": [{"up_to": None, "bp": 50}], "processor": {"bp": 20_000}})  # >100%


def test_validate_no_processor_means_no_override():
    clean = fee_config.validate({"tiers": [{"up_to": None, "bp": 50}]})
    assert clean["processor"] == {}
