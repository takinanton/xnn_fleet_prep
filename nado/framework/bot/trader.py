""
from __future__ import annotations

import logging
import math
import time
from typing import Optional

from bot.config import Settings
from bot.journal import (
    close_trade,
    insert_rejected,
    insert_trade,
    mark_tp1_partial,
    open_trades,
    update_trade_sl,
    update_trade_sl_order,
    update_trade_tp_order,
)
from bot.config import settings as _global_settings
from bot.liquidity import LiquiditySnapshot, SnapshotHolder
from bot.risk import SizeResult, check_concurrent_cap, check_mm_cap, compute_size

from bot.strategy_xnn import Position, PositionManager, Signal

log = logging.getLogger(__name__)

def _dry_block(what: str) -> bool:
    ""
    if _global_settings.dry_run:
        log.warning("[DRY-RUN] BLOCKED %s — no order sent", what)
        return True
    return False

_ENTRY_ABORT_COOLDOWN: dict = {}
ENTRY_ABORT_COOLDOWN_SEC = 900.0

def _register_entry_abort(coin: str) -> None:
    try:
        _ENTRY_ABORT_COOLDOWN[coin] = time.time() + ENTRY_ABORT_COOLDOWN_SEC
    except Exception:
        pass

def _in_entry_cooldown(coin: str) -> bool:
    until = _ENTRY_ABORT_COOLDOWN.get(coin, 0.0)
    if until and time.time() < until:
        return True
    if until:
        _ENTRY_ABORT_COOLDOWN.pop(coin, None)
    return False

def ensure_sl_inside_liq(
    client,
    coin: str,
    side: str,
    sl_px: float,
    size: float,
) -> tuple:
    ""
    buf = float(getattr(_global_settings, "liq_sl_buffer_pct", 0.02) or 0.02)
    is_long = (side == "long")
    dry = bool(getattr(_global_settings, "dry_run", False))

    def _inside(liq: float, s: float) -> bool:

        if liq is None or liq <= 0:
            return True
        return (s > liq * (1.0 + buf)) if is_long else (s < liq * (1.0 - buf))

    def _clamp(liq: float, s: float) -> float:
        if is_long:
            return max(s, liq * (1.0 + buf))
        return min(s, liq * (1.0 - buf))

    def _read_liq():
        try:
            d = client.position_liquidation(coin)
        except Exception as e:
            log.warning("ensure_sl_inside_liq: position_liquidation(%s) raised: %s", coin, e)
            return None
        if not d:
            return None
        try:
            lp = float(d.get("liq_px") or 0.0)
        except (TypeError, ValueError):
            return None
        return lp if lp > 0 else None

    if not dry and hasattr(client, "update_leverage"):
        try:
            _lev = int(getattr(_global_settings, "leverage", 5) or 5)
            client.update_leverage(coin, _lev, is_cross=True)
        except TypeError:

            try:
                client.update_leverage(coin, _lev)
            except Exception as e:
                log.debug("ensure_sl_inside_liq: force-cross update_leverage(%s) skipped: %s", coin, e)
        except Exception as e:
            log.debug("ensure_sl_inside_liq: force-cross update_leverage(%s) skipped: %s", coin, e)

    liq = _read_liq()
    if liq is None:

        return (sl_px, "no_liq_data")

    if _inside(liq, sl_px):
        return (sl_px, "ok_already_inside")

    log.warning(
        "SL OUTSIDE LIQ %s (%s): sl=%.8f liqPx=%.8f buf=%.4f size=%.6f — remediating",
        coin, side, sl_px, liq, buf, size,
    )

    add_margin_fn = (
        getattr(client, "add_isolated_margin", None)
        or getattr(client, "update_isolated_margin", None)
        or getattr(client, "add_margin", None)
    )
    if add_margin_fn is not None and callable(add_margin_fn):
        for _i in range(3):

            if is_long:
                target_liq = sl_px / (1.0 + buf)
                px_gap = max(liq - target_liq, 0.0)
            else:
                target_liq = sl_px / (1.0 - buf)
                px_gap = max(target_liq - liq, 0.0)
            add_usd = px_gap * abs(size) * 1.3
            if add_usd <= 0:
                break
            if dry:
                log.warning(
                    "[DRY-RUN] REMEDY-A would add ~$%.2f isolated margin to %s (iter %d) — skipped",
                    add_usd, coin, _i + 1,
                )
                break
            try:
                add_margin_fn(coin, add_usd)
            except Exception as e:
                log.warning("ensure_sl_inside_liq REMEDY-A add-margin %s failed: %s", coin, e)
                break
            liq = _read_liq()
            if liq is None:
                break
            if _inside(liq, sl_px):
                log.info("REMEDY-A success %s: added margin, liqPx now %.8f (sl=%.8f inside+buf)",
                         coin, liq, sl_px)
                return (sl_px, "remedy_a_added_margin")

    new_sl = _clamp(liq, sl_px)
    new_sl = client.round_price(coin, new_sl) if hasattr(client, "round_price") else new_sl
    action = "remedy_b_clamped_after_a" if (add_margin_fn is not None) else "remedy_b_clamped"
    if dry:
        log.warning(
            "[DRY-RUN] REMEDY-B would clamp SL %s (%s): old=%.8f -> new=%.8f (liqPx=%.8f buf=%.4f) — not sent",
            coin, side, sl_px, new_sl, liq, buf,
        )
        return (new_sl, "dry_skip")
    log.warning(
        "REMEDY-B CLAMP SL %s (%s): old=%.8f -> new=%.8f INSIDE liqPx=%.8f (buf=%.4f) "
        "[add-margin %s]",
        coin, side, sl_px, new_sl, liq, buf,
        "unavailable" if add_margin_fn is None else "insufficient",
    )
    return (new_sl, action)

def _assert_sl_inside_liq_or_close(
    client, coin: str, side: str, final_sl_px: float, size: float,
    pos=None, trade_id=None, sl_order_id=None,
) -> bool:
    ""
    buf = float(getattr(_global_settings, "liq_sl_buffer_pct", 0.02) or 0.02)
    is_long = (side == "long")
    if bool(getattr(_global_settings, "dry_run", False)):
        return True
    try:
        d = client.position_liquidation(coin)
        liq = float(d.get("liq_px") or 0.0) if d else 0.0
    except Exception:
        return True
    if liq <= 0:
        return True
    inside = (final_sl_px > liq * (1.0 + buf)) if is_long else (final_sl_px < liq * (1.0 - buf))
    if inside:
        return True
    log.critical(
        "INVARIANT VIOLATED %s (%s): final SL %.8f STILL outside liqPx %.8f (buf=%.4f) "
        "after remediation — EMERGENCY CLOSING (never hold a position with SL past liq)",
        coin, side, final_sl_px, liq, buf,
    )
    try:
        if pos is not None:
            exit_px = client.mark_price(coin) or final_sl_px
            _emergency_close(client, pos, exit_px, "sl_outside_liq_unfixable", trade_id, sl_order_id)
        else:
            client.market_close(coin)
    except Exception as e:
        log.critical("EMERGENCY CLOSE FAILED %s (SL-outside-liq) — MANUAL: %s", coin, e)
    return False

def attempt_entry(
    signal: Signal,
    client,
    settings: Settings,
    universe_tiers: dict,
    bar_age_sec: float,
    snapshot_holder: SnapshotHolder,
) -> Optional[Position]:
    ""

    if _dry_block(f"attempt_entry({signal.coin} {signal.tf} {signal.side})"):
        return None

    bar_age_gate = settings.bar_age_gate_for(signal.tf)
    if bar_age_sec > bar_age_gate:
        reason = f"stale_signal: bar_age={bar_age_sec:.0f}s > {bar_age_gate}s (tf={signal.tf})"
        log.info("REJECT %s %s %s: %s", signal.coin, signal.tf, signal.side, reason)
        insert_rejected(
            coin=signal.coin, tf=signal.tf,
            trigger_price=signal.trigger_price,
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            reason=reason,
            direction=signal.side,
        )
        return None

    tier = universe_tiers.get(signal.coin, 2)
    if tier not in (1, 2):
        reason = f"tier_excluded: TIER {tier}"
        _reject_and_log(signal, reason)
        return None

    try:
        equity = client.account_value()
    except Exception as e:
        log.error("account_value() failed: %s — skipping entry", e)
        return None

    if equity <= 0:
        _reject_and_log(signal, "equity_zero_or_negative")
        return None

    try:
        open_positions_exchange = client.open_positions()
        n_open = len(open_positions_exchange)
    except Exception as e:
        log.error("open_positions() failed: %s — skipping entry", e)
        return None

    allowed, reason = check_concurrent_cap(n_open, settings.max_concurrent)
    if not allowed:
        _reject_and_log(signal, reason)
        return None

    try:
        meta = client.asset(signal.coin)
    except KeyError:
        _reject_and_log(signal, f"asset_not_found: {signal.coin}")
        return None

    size_result = compute_size(
        entry_price=signal.entry_price,
        sl_price=signal.sl_price,
        account_value=equity,
        settings=settings,
        sz_decimals=meta.sz_decimals,
    )
    if size_result is None:
        _reject_and_log(signal, "size_compute_failed: risk too small for min_size")
        return None

    target_notional = size_result.notional

    snapshot = snapshot_holder.current()
    liq_profile = snapshot.get(signal.coin) if snapshot is not None else None
    if liq_profile is None:

        from bot import liquidity_snapshot as _liq_snap_mod
        from bot.liquidity_snapshot import fetch_one
        liq_profile = snapshot_holder.fetch_inline(
            signal.coin, lambda: fetch_one(client, signal.coin),
        )
        if liq_profile is None:

            reason = getattr(_liq_snap_mod, "last_fetch_one_reject_reason", None) \
                or "liq_inline_fetch_failed"
            log.warning(
                "%s missing from snapshot and inline fetch failed — rejecting (%s)",
                signal.coin, reason,
            )
            _reject_and_log(signal, reason)
            return None
        log.info("%s patched into snapshot via inline fetch", signal.coin)

    liq_cap_notional = settings.liq_size_cap_pct * liq_profile.avg_1h_vol_usd
    final_notional = min(target_notional, liq_cap_notional)

    if final_notional < settings.liq_min_trade_usd:
        reason = (
            f"liq_below_min_trade: cap=${liq_cap_notional:.2f} < "
            f"min=${settings.liq_min_trade_usd:.2f} (1h_vol=${liq_profile.avg_1h_vol_usd:.0f})"
        )
        log.info("REJECT %s %s: %s", signal.coin, signal.tf, reason)
        _reject_and_log(signal, reason)
        return None

    if final_notional < target_notional:
        pct = 100.0 * final_notional / target_notional if target_notional > 0 else 0.0
        log.info(
            "%s liq-capped to %.1f%% of target ($%.0f/$%.0f, 1h_vol=$%.0f)",
            signal.coin, pct, final_notional, target_notional, liq_profile.avg_1h_vol_usd,
        )
        size_result = compute_size(
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            account_value=equity,
            settings=settings,
            sz_decimals=meta.sz_decimals,
            liquidity_cap_notional=final_notional,
        )
        if size_result is None:
            _reject_and_log(signal, "size_after_liq_cap_zero")
            return None

    if size_result.size < meta.min_size:
        reason = (
            f"below_min_size: size={size_result.size} < "
            f"extended_min={meta.min_size} for {signal.coin}"
        )
        _reject_and_log(signal, reason)
        return None

    try:
        existing_margin_usd = client.margin_used_usd()
    except Exception as e:
        if open_positions_exchange:
            log.warning(
                "MM-cap fail-closed: margin_used_usd() failed with %d open position(s); "
                "refusing entry for %s: %s",
                len(open_positions_exchange), signal.coin, e,
            )
            _reject_and_log(signal, f"mm_cap_margin_read_failed: {e}")
            return None

        log.warning("margin_used_usd() failed but no open positions; existing margin = $0: %s", e)
        existing_margin_usd = 0.0

    try:
        mm_equity = client.equity_with_upnl()
    except Exception as e:
        log.warning(
            "MM-cap fail-closed: equity_with_upnl() failed; refusing entry for %s: %s",
            signal.coin, e,
        )
        _reject_and_log(signal, f"mm_cap_equity_read_failed: {e}")
        return None
    mm_allowed, mm_reason = check_mm_cap(
        new_notional=size_result.notional,
        eff_lev=settings.leverage,
        existing_margin_usd=existing_margin_usd,
        account_value=mm_equity,
        mm_cap_pct=settings.mm_cap_pct,
    )
    if not mm_allowed:
        _reject_and_log(signal, mm_reason)
        return None

    _cap = settings.entry_limit_cap_pct
    if signal.side == "long":
        limit_px = signal.entry_price * (1 + _cap)
    else:
        limit_px = signal.entry_price * (1 - _cap)
    limit_px = client.round_price(signal.coin, limit_px)

    log.info(
        "ENTRY %s %s: trigger=%.6f entry=%.6f limit=%.6f sl=%.6f tp1=%.6f size=%s",
        signal.coin, signal.tf,
        signal.trigger_price, signal.entry_price, limit_px,
        signal.sl_price, signal.tp1_price, size_result.size,
    )

    is_long = (signal.side == "long")

    try:
        _mark_now = client.mark_price(signal.coin)
    except Exception:
        _mark_now = 0.0
    if _mark_now and _mark_now > 0 and (
        (is_long and _mark_now > limit_px)
        or ((not is_long) and _mark_now < limit_px)
    ):
        log.info(
            "PRICE-GATE skip %s %s: mark %.6f past cap-limit %.6f (%s) — not chasing",
            signal.coin, signal.tf, _mark_now, limit_px, signal.side,
        )
        insert_rejected(
            coin=signal.coin, tf=signal.tf,
            trigger_price=signal.trigger_price,
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            reason=f"price_gate_skip: mark {_mark_now:.6f} past cap-limit {limit_px:.6f} ({signal.side})",
            direction=signal.side,
        )
        return None
    fill_result = _place_and_wait_fill(
        client=client,
        coin=signal.coin,
        is_buy=is_long,
        size=size_result.size,
        limit_px=limit_px,
        trigger_px=signal.entry_price,
        ttl_sec=settings.entry_limit_ttl_sec,
        min_fill_ratio=settings.min_fill_ratio,
        meta=meta,
    )

    if fill_result is None:
        insert_rejected(
            coin=signal.coin, tf=signal.tf,
            trigger_price=signal.trigger_price,
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            reason="entry_limit_unfilled: TTL expired or emergency close",
            direction=signal.side,
        )
        return None

    actual_entry, filled_size = fill_result

    client.invalidate_positions_cache()

    _slip = ((actual_entry - signal.entry_price) / signal.entry_price) if is_long \
        else ((signal.entry_price - actual_entry) / signal.entry_price)

    entry_sl, _liq_action = ensure_sl_inside_liq(
        client=client, coin=signal.coin, side=signal.side,
        sl_px=signal.sl_price, size=filled_size,
    )
    if _liq_action not in ("ok_already_inside", "no_liq_data"):
        log.info("ENTRY liq-guard %s %s: sl %.6f -> %.6f (%s)",
                 signal.coin, signal.tf, signal.sl_price, entry_sl, _liq_action)

    sl_order_id = _place_sl_with_retry(
        client=client,
        coin=signal.coin,
        size=filled_size,
        sl_price=entry_sl,
        side=signal.side,
    )
    if sl_order_id is None:
        log.error(
            "SL placement FAILED 3x for %s %s — emergency closing naked position",
            signal.coin, signal.tf,
        )
        try:
            client.market_close(signal.coin)
        except Exception as e:
            log.critical(
                "EMERGENCY CLOSE ALSO FAILED for %s — MANUAL INTERVENTION: %s",
                signal.coin, e,
            )
        insert_rejected(
            coin=signal.coin, tf=signal.tf,
            trigger_price=signal.trigger_price,
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            reason="sl_placement_failed_3x_naked_position_closed",
            direction=signal.side,
        )
        return None

    trade_id = insert_trade(
        coin=signal.coin,
        tf=signal.tf,
        entry=actual_entry,
        entry_intended=signal.entry_price,
        sl_initial=entry_sl,
        tp1=signal.tp1_price,
        size=filled_size,
        risk_dollars=size_result.risk_dollars,
        notional=filled_size * actual_entry,
        walk_slip_pct=_slip,
        entry_order_id=None,
        notes=(
            f"f1_dist={signal.f1_dist:.2f} pivot_h={signal.pivot_high:.6f} "
            f"pivot_l={signal.pivot_low:.6f} liq_1h_vol=${liq_profile.avg_1h_vol_usd:.0f}"
        ),
        direction=signal.side,
    )
    if sl_order_id:
        update_trade_sl_order(trade_id, sl_order_id)

    pos = Position(
        coin=signal.coin,
        tf=signal.tf,
        entry_price=actual_entry,
        sl_initial=entry_sl,
        sl_current=entry_sl,
        tp1_price=signal.tp1_price,
        size=filled_size,
        bar_entry_idx=0,
        side=signal.side,
    )
    pos.__dict__["_trade_id"] = trade_id
    pos.__dict__["_sl_order_id"] = sl_order_id

    _assert_sl_inside_liq_or_close(
        client, signal.coin, signal.side, entry_sl, filled_size,
        pos=pos, trade_id=trade_id, sl_order_id=sl_order_id,
    )
    pos.__dict__["_orig_size"] = filled_size
    pos.__dict__["_tp1_frac"] = settings.tp1_partial_frac

    tp1_order_id = _place_tp1_partial(client, signal, filled_size, settings, meta)
    pos.__dict__["_tp1_order_id"] = tp1_order_id
    if tp1_order_id is not None and trade_id:
        update_trade_tp_order(trade_id, str(tp1_order_id))

    return pos

def _place_sl_with_retry(
    client,
    coin: str,
    size: float,
    sl_price: float,
    attempts: int = 3,
    side: str = "long",
) -> Optional[int]:
    ""
    if _dry_block(f"trigger_sl({coin} sz={size} px={sl_price})"):
        return None
    is_buy_to_close = (side == "short")
    for attempt in range(attempts):
        try:
            resp = client.trigger_sl(coin=coin, is_buy=is_buy_to_close, sz=size, trigger_px=sl_price)
        except Exception as e:
            log.warning("SL placement attempt %d/%d exception for %s: %s",
                        attempt + 1, attempts, coin, e)
            time.sleep(0.5 * (attempt + 1))
            continue
        if resp.get("status") == "ok":
            try:
                statuses = resp["response"]["data"]["statuses"]
                if statuses and "resting" in statuses[0]:
                    oid = statuses[0]["resting"].get("oid")

                    if _sl_live_on_exchange(client, coin, oid):
                        return oid
                    log.warning(
                        "SL attempt %d/%d %s: response said resting (oid=%s) but read-back "
                        "found NO live trigger — retrying (not accepting as placed)",
                        attempt + 1, attempts, coin, oid,
                    )
            except Exception:
                pass
        log.warning("SL placement attempt %d/%d failed for %s: %s",
                    attempt + 1, attempts, coin, resp)
        time.sleep(0.5 * (attempt + 1))
    return None

def _sl_live_on_exchange(client, coin: str, oid, attempts: int = 3) -> bool:
    ""
    _all_raised = True
    for i in range(attempts):
        try:
            live = client.list_open_sl_orders(coin) or []
            _all_raised = False
        except Exception as e:
            log.warning("_sl_live_on_exchange(%s) read-back error: %s", coin, e)
            time.sleep(0.4 * (i + 1))
            continue
        if live:
            if oid is None or str(oid) in {str(x) for x in live}:
                return True

            return True
        time.sleep(0.4 * (i + 1))
    if _all_raised:
        log.error(
            "_sl_live_on_exchange(%s): ALL %d read-backs raised — INDETERMINATE; "
            "assuming SL live (exchange-level confirm already passed) to avoid a "
            "duplicate-SL storm", coin, attempts,
        )
        return True
    return False

def _parse_resting_oid(resp) -> Optional[int]:
    ""
    try:
        sts = resp["response"]["data"]["statuses"]
        if sts and "resting" in sts[0]:
            return sts[0]["resting"].get("oid")
    except Exception:
        pass
    return None

def _round_down_size(sz: float, sz_decimals: int) -> float:
    q = 10 ** int(sz_decimals)
    return math.floor(sz * q) / q

def _place_tp1_partial(client, signal: Signal, filled_size: float,
                       settings: Settings, meta) -> Optional[int]:
    ""
    frac = getattr(settings, "tp1_partial_frac", 0.5)
    if frac <= 0:
        return None
    if _dry_block(f"_place_tp1_partial({signal.coin})"):
        return None
    try:
        tp_sz = _round_down_size(filled_size * frac, meta.sz_decimals)
        if tp_sz < meta.min_size:
            log.info("TP1 partial %s: size %.8f < min_size %s — trail-only",
                     signal.coin, tp_sz, meta.min_size)
            return None
        tp_px = client.round_price(signal.coin, signal.tp1_price)
        resp = client.limit_reduce_only(
            coin=signal.coin,
            is_buy=(signal.side == "short"),
            sz=tp_sz, px=tp_px,
        )
        oid = _parse_resting_oid(resp)
        if oid is None:
            log.warning("TP1 partial %s not resting (%s) — trail-only",
                        signal.coin, str(resp)[:160])
        else:
            log.info("TP1 partial %s: %.8f @ %.6f oid=%s", signal.coin, tp_sz, tp_px, oid)
        return oid
    except Exception as e:
        log.warning("TP1 partial placement failed %s: %s — trail-only", signal.coin, e)
        return None

def _cancel_tp_if_any(client, pos: Position) -> None:
    ""
    tp_oid = pos.__dict__.get("_tp1_order_id")
    if not tp_oid:
        return
    if _dry_block(f"_cancel_tp_if_any({pos.coin} oid={tp_oid})"):
        return
    try:
        client.cancel_sl_order(pos.coin, tp_oid)
    except Exception as e:
        log.warning("cancel TP1 limit failed %s oid=%s: %s", pos.coin, tp_oid, e)
    pos.__dict__["_tp1_order_id"] = None

def _handle_tp1_partial(client, pos: Position, remaining_size: float,
                        settings: Settings, trade_id) -> bool:
    ""
    is_long = (getattr(pos, "side", "long") == "long")
    be_buffer = settings.trail_after_tp_buffer_pct
    if is_long:
        new_sl = max(pos.sl_current, pos.entry_price * (1.0 - be_buffer))
    else:
        new_sl = min(pos.sl_current, pos.entry_price * (1.0 + be_buffer))

    log.info("TP1 PARTIAL filled %s %s (%s): size %.8f→%.8f, SL %.6f→BE %.6f",
             pos.coin, pos.tf, pos.side, pos.size, remaining_size, pos.sl_current, new_sl)

    pos.tp1_partial_done = True
    pos.tp1_hit = True
    pos.size = remaining_size
    pos.sl_current = new_sl
    pos.__dict__["_tp1_order_id"] = None

    old_sl_oid = pos.__dict__.get("_sl_order_id")
    if old_sl_oid:
        try:
            client.cancel_sl_order(pos.coin, old_sl_oid)
        except Exception as e:
            log.warning("cancel old SL after partial failed %s: %s", pos.coin, e)
    new_oid = _place_sl_with_retry(
        client=client, coin=pos.coin, size=remaining_size,
        sl_price=new_sl, side=getattr(pos, "side", "long"),
    )
    pos.__dict__["_sl_order_id"] = new_oid
    if trade_id:
        mark_tp1_partial(trade_id, pos.tp1_price, remaining_size, new_sl)
        if new_oid:
            update_trade_sl_order(trade_id, new_oid)
    if new_oid is None:
        log.error("Post-partial SL re-place FAILED %s %s — emergency closing remainder",
                  pos.coin, pos.tf)
        exit_px = client.mark_price(pos.coin) or new_sl
        _emergency_close(client, pos, exit_px, "post_partial_sl_failed", trade_id, None)
        return True
    return False

def _ensure_flat(client, coin: str, is_buy_open: bool, known_filled_sz: float = 0.0) -> bool:
    ""
    if _dry_block(f"_ensure_flat({coin})"):
        return True
    if known_filled_sz and known_filled_sz > 0:

        for _ in range(6):
            try:
                client.invalidate_positions_cache()
                _p = client.open_positions().get(coin)
            except Exception:
                _p = None
            if _p:
                break
            time.sleep(1.0)
    for _ in range(3):
        try:
            client.invalidate_positions_cache()
            pos = client.open_positions().get(coin)
        except Exception:
            pos = "?"
        if pos is None:
            return True
        client.market_close(coin)
        time.sleep(1.0)
    try:
        client.invalidate_positions_cache()
        pos = client.open_positions().get(coin)
    except Exception:
        pos = None
    if not pos:
        return True
    try:
        sz = abs(float(pos.get("szi", 0)))
        mark = client.mark_price(coin)
        if sz > 0 and mark > 0:
            trig = mark * 0.975 if is_buy_open else mark * 1.025
            client.trigger_sl(coin, is_buy=(not is_buy_open), sz=sz, trigger_px=trig)
            log.error("ABORTED ENTRY %s left residual %.6f after 3x market_close - placed protective SL @ ~%.4f", coin, sz, trig)
    except Exception as e:
        log.error("ABORTED ENTRY %s: FAILED to place protective SL on residual: %s", coin, e)
    return False

def _place_and_wait_fill(
    client,
    coin: str,
    is_buy: bool,
    size: float,
    limit_px: float,
    ttl_sec: int,
    min_fill_ratio: float,
    meta,
    trigger_px: float = 0.0,
) -> Optional[tuple[float, float]]:
    ""

    if _in_entry_cooldown(coin):
        log.info("Entry cooldown active for %s — skipping (recent post-fill abort)", coin)
        return None

    if trigger_px and trigger_px > 0:
        _sc_deadline = time.time() + max(1, int(ttl_sec))
        while True:
            try:
                _mk = client.mark_price(coin)
            except Exception:
                _mk = 0.0
            if _mk and _mk > 0:
                if is_buy:
                    if _mk > limit_px:
                        log.info("STOP-entry skip %s: mark %.6f past cap-limit %.6f (long) - not chasing", coin, _mk, limit_px)
                        return None
                    if _mk >= trigger_px:
                        break
                else:
                    if _mk < limit_px:
                        log.info("STOP-entry skip %s: mark %.6f past cap-limit %.6f (short) - not chasing", coin, _mk, limit_px)
                        return None
                    if _mk <= trigger_px:
                        break
            if time.time() >= _sc_deadline:
                log.info("STOP-entry skip %s: price never reclaimed trigger %.6f within %ss (mark=%.6f, %s)", coin, trigger_px, ttl_sec, _mk, "buy" if is_buy else "sell")
                return None
            time.sleep(1.5)

    t_start = time.time()
    try:
        resp = client.market_open(coin=coin, is_buy=is_buy, sz=size)
    except Exception as e:
        log.error("market_open(%s) exception: %s", coin, e)
        return None

    try:
        statuses = resp["response"]["data"]["statuses"]
        s = statuses[0] if statuses else {}
        if "error" in s:
            log.warning("market_open(%s) error: %s", coin, s["error"])
            return None
        if "filled" in s:
            avg_px_str = s["filled"].get("avgPx", "0")
            avg_px = float(avg_px_str) if avg_px_str else 0.0
            total_sz_str = s["filled"].get("totalSz", "0")
            filled_sz = float(total_sz_str) if total_sz_str else size

            _breach = (avg_px > limit_px * 1.001) if is_buy else (avg_px < limit_px * 0.999)
            if avg_px > 0 and _breach:
                log.warning(
                    "Fill price %.6f exceeds limit_px %.6f (cap breach) — treating as rejected",
                    avg_px, limit_px,
                )
                _register_entry_abort(coin)
                _ensure_flat(client, coin, is_buy, known_filled_sz=filled_sz)
                return None

            fill_ratio = filled_sz / size if size > 0 else 0
            if fill_ratio < min_fill_ratio:
                log.warning(
                    "Partial fill %s: filled %.4f / %.4f (%.1f%% < %.0f%%) — emergency close",
                    coin, filled_sz, size, fill_ratio * 100, min_fill_ratio * 100,
                )
                _register_entry_abort(coin)
                _ensure_flat(client, coin, is_buy, known_filled_sz=filled_sz)
                return None

            actual_px = avg_px if avg_px > 0 else limit_px
            return actual_px, filled_sz
    except Exception as e:
        log.warning("Fill parse error for %s: %s", coin, e)

    _confirmed_sz = 0.0
    for _ in range(4):
        try:
            client.invalidate_positions_cache()
            _p = client.open_positions().get(coin)
        except Exception as _e2:
            log.warning("open_positions() confirm failed for %s: %s", coin, _e2)
            _p = None
        if _p:
            _confirmed_sz = abs(float(_p.get("szi", 0) or 0))
            if _confirmed_sz > 0:
                break
        time.sleep(1.0)
    if _confirmed_sz > 0:
        mark = client.mark_price(coin)
        if mark > 0:
            log.info(
                "Fill CONFIRMED via open_positions for %s: szi=%.6f @~%.6f (order response was unparseable)",
                coin, _confirmed_sz, mark,
            )
            return mark, _confirmed_sz
    log.warning(
        "No confirmed position for %s after unparseable response — treating as UNFILLED (phantom-fill avoided)",
        coin,
    )
    return None

def manage_open_position(
    pos: Position,
    client,
    settings: Settings,
    position_manager: PositionManager,
    df_latest: dict,
) -> Optional[str]:
    ""

    if _dry_block(f"manage_open_position({pos.coin} {pos.tf})"):
        return None
    trade_id = pos.__dict__.get("_trade_id")
    sl_order_id = pos.__dict__.get("_sl_order_id")

    if pos.__dict__.get("_pending_entry"):
        log.debug("manage_open_position: %s is pending entry — skip manage", pos.coin)
        return None

    tf = pos.tf
    df = df_latest.get(tf)
    if df is None or df.empty:
        return None

    if sl_order_id is None:
        log.warning(
            "Position %s %s (%s) has NO SL order — attempting re-place at sl=%.6f",
            pos.coin, pos.tf, getattr(pos, "side", "long"), pos.sl_current,
        )
        sl_order_id = _place_sl_with_retry(
            client=client,
            coin=pos.coin,
            size=pos.size,
            sl_price=pos.sl_current,
            side=getattr(pos, "side", "long"),
        )
        if sl_order_id is None:
            log.error(
                "Position %s %s NAKED — SL re-place FAILED 3x — emergency closing",
                pos.coin, pos.tf,
            )
            exit_px = client.mark_price(pos.coin) or pos.sl_current
            _emergency_close(client, pos, exit_px, "sl_replace_failed_naked", trade_id, None)
            return "sl_replace_failed_naked"
        pos.__dict__["_sl_order_id"] = sl_order_id
        if trade_id:
            update_trade_sl_order(trade_id, sl_order_id)
        log.info("Healed NAKED %s %s — new SL oid=%s", pos.coin, pos.tf, sl_order_id)

    try:
        exchange_positions = client.open_positions()
        ex = exchange_positions.get(pos.coin) or exchange_positions.get(f"{pos.coin}-USD")
        if ex is None:

            _gone_now = time.time()
            _first_gone = pos.__dict__.get("_first_gone_ts")
            if _first_gone is None:
                pos.__dict__["_first_gone_ts"] = _gone_now
                log.info("phantom-guard: %s gone from open_positions -- defer to confirm", pos.coin)
                return None
            if _gone_now - _first_gone < 90.0:
                return None

            exit_px = client.mark_price(pos.coin) or pos.sl_current
            _cancel_tp_if_any(client, pos)
            _record_close(
                trade_id=trade_id,
                pos=pos,
                exit_price=exit_px,
                exit_reason="sl_triggered_by_exchange",
            )
            return "sl_triggered_by_exchange"
        pos.__dict__.pop("_first_gone_ts", None)

        if not getattr(pos, "tp1_partial_done", False):
            cur_sz = abs(float(ex.get("szi", 0) or 0))
            orig_sz = pos.__dict__.get("_orig_size", pos.size)
            if cur_sz > 0 and orig_sz > 0 and cur_sz < orig_sz * 0.9:
                if _handle_tp1_partial(client, pos, cur_sz, settings, trade_id):
                    return "post_partial_sl_failed"
    except Exception as e:
        log.warning("open_positions()/partial check failed for %s: %s", pos.coin, e)

    sl_order_id = pos.__dict__.get("_sl_order_id")

    sl_hit = position_manager.check_sl_hit(pos, df, settings.vstop_wick_check)
    if sl_hit is not None:
        exit_px, reason = sl_hit
        log.info("SL hit %s %s: reason=%s exit=%.6f", pos.coin, tf, reason, exit_px)
        _emergency_close(client, pos, exit_px, reason, trade_id, sl_order_id)
        return reason

    new_sl, exit_reason = position_manager.update_sl_on_new_bar(
        pos=pos,
        df=df,
        enable_trail_after_tp=settings.enable_trail_after_tp,
    )

    if exit_reason == "max_run_cap":
        sl_dist_abs = abs(pos.entry_price - pos.sl_initial)
        if getattr(pos, "side", "long") == "long":
            exit_px = pos.entry_price + settings.max_run_r * sl_dist_abs
        else:
            exit_px = pos.entry_price - settings.max_run_r * sl_dist_abs
        _emergency_close(client, pos, exit_px, "max_run_cap", trade_id, sl_order_id)
        return "max_run_cap"

    is_long = (getattr(pos, "side", "long") == "long")
    sl_improved = (new_sl is not None) and (
        (is_long and new_sl > pos.sl_current) or
        ((not is_long) and new_sl < pos.sl_current)
    )
    if sl_improved:

        trail_sl, _liq_action = ensure_sl_inside_liq(
            client=client, coin=pos.coin, side=getattr(pos, "side", "long"),
            sl_px=new_sl, size=pos.size,
        )
        if _liq_action not in ("ok_already_inside", "no_liq_data"):
            log.info("TRAIL liq-guard %s %s: sl %.6f -> %.6f (%s)",
                     pos.coin, tf, new_sl, trail_sl, _liq_action)

        if sl_order_id:
            client.cancel_sl_order(pos.coin, sl_order_id)

        new_sl_resp = client.trigger_sl(
            coin=pos.coin,
            is_buy=(not is_long),
            sz=pos.size,
            trigger_px=trail_sl,
        )
        new_sl_oid = None
        try:
            sts = new_sl_resp["response"]["data"]["statuses"]
            if sts and "resting" in sts[0]:
                new_sl_oid = sts[0]["resting"].get("oid")
        except Exception:
            pass

        pos.__dict__["_sl_order_id"] = new_sl_oid
        if trade_id:
            update_trade_sl(trade_id, trail_sl)
            if new_sl_oid:
                update_trade_sl_order(trade_id, new_sl_oid)

        log.info("SL updated %s %s: %.6f → %.6f", pos.coin, tf, pos.sl_current, trail_sl)

        _assert_sl_inside_liq_or_close(
            client, pos.coin, getattr(pos, "side", "long"), trail_sl, pos.size,
            pos=pos, trade_id=trade_id, sl_order_id=new_sl_oid,
        )

    return None

def _emergency_close(client, pos: Position, exit_px: float, reason: str, trade_id, sl_order_id) -> None:
    ""
    if _dry_block(f"_emergency_close({pos.coin} reason={reason})"):
        return
    log.info("EMERGENCY CLOSE %s %s: reason=%s exit=%.6f", pos.coin, pos.tf, reason, exit_px)

    _cancel_tp_if_any(client, pos)

    flat = _ensure_flat(client, pos.coin, is_buy_open=(getattr(pos, "side", "long") == "long"))

    if sl_order_id:
        try:
            client.cancel_sl_order(pos.coin, sl_order_id)
        except Exception as e:
            log.warning("cancel_sl_order failed: %s", e)

    if flat:
        _record_close(trade_id, pos, exit_px, reason)
    else:
        log.critical(
            "EMERGENCY CLOSE %s left residual after retries — protective SL placed; "
            "trade kept DB-open for restart recovery", pos.coin,
        )

def _record_close(trade_id, pos: Position, exit_price: float, exit_reason: str) -> None:
    if trade_id is None:
        return
    is_long = (getattr(pos, "side", "long") == "long")
    sl_dist = (pos.entry_price - pos.sl_initial) if is_long else (pos.sl_initial - pos.entry_price)

    def _r(px: float) -> float:
        if sl_dist <= 0:
            return 0.0
        return ((px - pos.entry_price) if is_long else (pos.entry_price - px)) / sl_dist

    def _pnl(px: float, sz: float) -> float:
        return ((px - pos.entry_price) if is_long else (pos.entry_price - px)) * sz

    if getattr(pos, "tp1_partial_done", False):

        frac = pos.__dict__.get("_tp1_frac", 0.5)
        rem_size = pos.size
        orig_size = rem_size / (1.0 - frac) if frac < 1.0 else rem_size
        booked_size = max(orig_size - rem_size, 0.0)
        pnl = _pnl(pos.tp1_price, booked_size) + _pnl(exit_price, rem_size)
        realized_r = frac * _r(pos.tp1_price) + (1.0 - frac) * _r(exit_price)
    else:
        pnl = _pnl(exit_price, pos.size)
        realized_r = _r(exit_price)

    close_trade(
        trade_id=trade_id,
        exit_price=exit_price,
        exit_reason=exit_reason,
        pnl_dollars=pnl,
        realized_r=realized_r,
    )

def _reject_and_log(signal: Signal, reason: str) -> None:
    log.info("REJECT %s %s %s: %s", signal.coin, signal.tf, signal.side, reason)
    insert_rejected(
        coin=signal.coin, tf=signal.tf,
        trigger_price=signal.trigger_price,
        entry_price=signal.entry_price,
        sl_price=signal.sl_price,
        reason=reason,
        direction=signal.side,
    )
