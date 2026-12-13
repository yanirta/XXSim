"""Bar sequence simulator for managing order lifecycle across multiple bars."""
import logging
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from typing import Callable, Iterator, Literal, Optional

logger = logging.getLogger(__name__)

# The only fields `Simulator.update_order` will apply. Deliberately narrow: each
# one has defined re-arm semantics in `_reset_derived_state`. Anything else is
# refused outright rather than ignored — see update_order.
UPDATABLE_FIELDS = frozenset({'price', 'totalQuantity', 'trailingDistance', 'trailingPercent',
                              'goodAfterTime'})

from xtrading_models import Order, Fill, BarData, Trade, OrderStatus, TradeLogEntry, TimeProvider, TradeStatus
from execEngine import ExecutionEngine, ExecutionConfig, order_active_at, parse_ib_time
from event_emitter import EventEmitter, SimulatorEvent

# IB rejects a market-on-close order that reaches it after the venue's cutoff
# (error 201): ten minutes before the session's close, so 15:50 on a regular day
# and 12:50 on a 13:00 half session. One lead is used for every symbol: NYSE and
# Nasdaq publish slightly different MOC/LOC deadlines and imbalance windows, and
# those differences are deliberately NOT modelled — a single conservative cutoff
# is enough to stop a late fill from silently acquiring an exit it could never
# have had.
MOC_CUTOFF_LEAD = timedelta(minutes=10)
REGULAR_CLOSE = dtime(16, 0)


def regular_close(day: date) -> dtime:
    """16:00 on every day: the session close of a simulator given no calendar."""
    return REGULAR_CLOSE


def gtd_expired(good_till_date: str, bar_time: datetime) -> bool:
    """Whether a GTD deadline has passed by `bar_time` (the bar's START).

    Two granularities, because IB accepts both and they mean different things:

    - ``'YYYYMMDD'`` — day granularity, the original behaviour. Valid through the
      whole of that day, expired on any later one. Unchanged so date-only callers
      (and daily-resolution backtests, where a bar IS a day) behave exactly as
      before.
    - ``'YYYYMMDD HH:MM:SS'``, optional timezone suffix — pinned to the instant.
      The first bar that *starts* at or after the deadline is refused, so an order
      good till 15:45 may still fill in the bar ending 15:45 and never after.
      This is what lets a strategy stop trading before the close rather than at
      it — the difference between an entry that can still be bracketed and one
      that fills at 15:59 with no exit that can reach the auction.

    The suffix is exchange-local, matching the bars, so it is dropped and the
    deadline read in `bar_time`'s own timezone — keeping both sides tz-aware, or
    both naive. Unparseable input never expires an order.
    """
    parts = good_till_date.split()
    clock = parts[1] if len(parts) > 1 and ':' in parts[1] else None
    try:
        if clock is None:
            return bar_time.date() > datetime.strptime(parts[0], '%Y%m%d').date()
        deadline = datetime.strptime(f'{parts[0]} {clock}', '%Y%m%d %H:%M:%S')
        return bar_time >= deadline.replace(tzinfo=bar_time.tzinfo)
    except ValueError:
        return False


def _gtd_ends_by(good_till_date: str, day: date, bar_end: datetime) -> bool:
    """Whether a GTD order cannot fill after the session that ends with `bar_end`: good through `day` or an earlier
    date, or good till a moment no later than `bar_end` (see `gtd_expired`)."""
    parts = good_till_date.split()
    if len(parts) > 1 and ':' in parts[1]:
        return gtd_expired(good_till_date, bar_end)
    try:
        return datetime.strptime(parts[0], '%Y%m%d').date() <= day
    except ValueError:
        return False


def _new_trade(order: Order, status: TradeStatus, remaining: float, time: datetime, message: str) -> Trade:
    """A trade for `order` in `status`, its log opened with one entry of that status."""
    return Trade(
        order=order,
        orderStatus=OrderStatus(orderId=order.orderId, status=status, remaining=remaining),
        log=[TradeLogEntry(time=time, status=status, message=message)],
    )


@dataclass
class SimulatorConfig:
    """Configuration for Simulator behavior."""
    # Commission schedule — see ExecutionConfig for the formula and IB's tiers.
    # All zero means free trading, the behaviour every caller had before.
    commission_per_fill: float = 0.0
    commission_per_share: float = 0.0
    commission_minimum: float = 0.0
    commission_max_pct: float = 0.0
    fill_drift_model: Literal["none", "normal"] = "none"
    std_divider: int = 1000
    random_seed: Optional[int] = None
    # Span of one bar. Lets a goodAfterTime falling inside a bar activate on that
    # bar rather than the next one — which for the session's last bar means never.
    bar_duration: timedelta = timedelta(0)
    # When each day's session closes, exchange-local. The MOC cutoff is measured
    # back from it, so a caller with a calendar passes it in to get 12:50 on a
    # half session; without one every day closes at 16:00.
    session_close: Callable[[date], dtime] = regular_close


class Simulator:
    """Manages order lifecycle across multiple bars using Trade objects.

    Wraps ExecutionEngine to provide:
    - Trade lifecycle management (submit, cancel, update)
    - TIF expiration (GTC, DAY, GTD)
    - Callback notifications (on_fill, on_cancel, on_status)

    Example:
        Simulator.static_init(time_provider, SimulatorConfig())
        sim = Simulator()
        sim.on_fill(lambda trade, fill: print(f"Filled: {fill.execution.price}"))
        trade = sim.submit_order(MarketOrder(action='BUY', totalQuantity=100))
        fills = sim.process_bar(bar)
    """

    _time_provider: TimeProvider
    _config: SimulatorConfig

    @classmethod
    def static_init(cls, time_provider: TimeProvider, config: SimulatorConfig) -> None:
        cls._time_provider = time_provider
        cls._config = config

    def __init__(self):
        self._engine = ExecutionEngine(
            ExecutionConfig(
                commission_per_fill=self._config.commission_per_fill,
                commission_per_share=self._config.commission_per_share,
                commission_minimum=self._config.commission_minimum,
                commission_max_pct=self._config.commission_max_pct,
                fill_drift_model=self._config.fill_drift_model,
                std_divider=self._config.std_divider,
                random_seed=self._config.random_seed,
                bar_duration=self._config.bar_duration)
            )
        self._active_trades: dict[int, Trade] = {}
        self._oca_groups: dict[str, set[int]] = {}  # ocaGroup -> {orderId, ...}
        self._last_bar_date: Optional[date] = None

        self._events = EventEmitter()

    # region Order Management

    def submit_order(self, order: Order) -> Trade:
        """Submit an order to the simulator.

        Creates a Trade wrapping the order with Submitted status.

        Args:
            order: Order to submit. Set order.ocaGroup to link orders in an
                   OCA group (one-cancels-all).

        Returns:
            The Trade object wrapping this order
        """
        # In simulation, permId mirrors orderId (in live IB assigns it)
        if order.permId == 0:
            order.permId = order.orderId

        # An MOC that reaches the auction desk after the cutoff never reaches the
        # auction. What matters is when the order goes LIVE, not when it was
        # written down: an immediately-live MOC is judged by the clock now, and a
        # deferred one by the moment its goodAfterTime names, against that day's
        # cutoff — a deferral to 15:55 is just as late as a submission at 15:55.
        # The case that prompted this is a bracket child created at the
        # instant its parent fills late in the session, which otherwise sits
        # inertly and expires with the day, leaving the position it was meant to
        # close with no exit at all.
        if self._moc_is_too_late(order, self._time_provider.now()):
            return self._reject_late_moc(order, self._time_provider.now())

        # MOC orders start as PreSubmitted: they can only fill at the next close bar,
        # so they must not be treated as a same-day DAY order until first processed.
        initial_status = TradeStatus.PreSubmitted if order.orderType == 'MOC' else TradeStatus.Submitted
        trade = _new_trade(order, initial_status, order.totalQuantity, self._time_provider.now(), 'Order submitted')
        self._activate(trade)
        self._events.emit(SimulatorEvent.status, trade)
        return trade

    def _activate(self, trade: Trade) -> None:
        """Track `trade` as working, and as a member of its OCA group if it has one."""
        self._active_trades[trade.order.orderId] = trade
        if trade.order.ocaGroup:
            self._oca_groups.setdefault(trade.order.ocaGroup, set()).add(trade.order.orderId)

    def _moc_activation(self, order: Order, becomes_live: datetime) -> datetime:
        """When this MOC becomes live.

        Its goodAfterTime when it has one, otherwise `becomes_live` — the clock
        for a directly submitted order, and the bar's own timestamp for a bracket
        child (a child goes live on the bar its parent fills on, not when the
        parent was written). A goodAfterTime keeps its date: the cutoff depends on
        the day, so deferring to 13:30 on a half session is late while 13:30 on a
        regular day is not.

        Same parse as `order_active_at` (`parse_ib_time`).
        """
        if not order.goodAfterTime:
            return becomes_live
        return parse_ib_time(order.goodAfterTime)

    def _moc_cutoff(self, day: date) -> dtime:
        """The last moment an MOC may go live on `day`: MOC_CUTOFF_LEAD before that day's close."""
        return (datetime.combine(day, self._config.session_close(day)) - MOC_CUTOFF_LEAD).time()

    def _past_moc_cutoff(self, activation: datetime) -> bool:
        """Whether an MOC going live at `activation` misses that day's auction. Inclusive: at the cutoff is late."""
        return activation.time() >= self._moc_cutoff(activation.date())

    def _good_after_time_is_valid(self, order: Order, good_after_time: str) -> bool:
        """Whether `good_after_time` may replace this order's existing one.

        Two ways a modification can be wrong in a way submission already guards
        against, and which no amount of re-arming would catch later:

        * **Unparseable.** `order_active_at` parses on every bar, so a malformed
          string would not fail here but on the next bar, inside execution,
          away from the caller that caused it.
        * **Past the MOC cutoff.** `_moc_is_too_late` runs at submit time only.
          Deferring an MOC to 15:55 is refused on submission for the good reason
          that there is no date on which 15:55 reaches the auction; moving a
          live MOC there by modification has exactly the same problem, and
          without this check it would sit inert and expire with the day, leaving
          the position it was meant to close with no exit.
        """
        if not good_after_time:
            return True          # clearing the deferral makes the order immediately live
        try:
            activation = parse_ib_time(good_after_time)
        except ValueError:
            logger.warning("update_order(%d) refused: unparseable goodAfterTime %r",
                           order.orderId, good_after_time)
            return False
        if order.orderType == 'MOC' and self._past_moc_cutoff(activation):
            logger.warning(
                "update_order(%d) refused: goodAfterTime %s is at/after the MOC cutoff %s — "
                "an MOC activating then never reaches the auction",
                order.orderId, activation, self._moc_cutoff(activation.date()),
            )
            return False
        return True

    def _moc_is_too_late(self, order: Order, becomes_live: datetime) -> bool:
        return order.orderType == 'MOC' and self._past_moc_cutoff(self._moc_activation(order, becomes_live))

    def _reject_late_moc(self, order: Order, becomes_live: datetime) -> Trade:
        """Return a Cancelled trade for an MOC that would go live past its day's MOC cutoff.

        It never becomes active and — the part that matters — never joins its
        OCA group. A rejected order that registered there would be free to
        cancel the sibling exit that is still legitimately working.
        """
        activates = self._moc_activation(order, becomes_live)
        trade = _new_trade(order, TradeStatus.Cancelled, order.totalQuantity, becomes_live,
                           f'MOC rejected: goes live {activates:%H:%M}, '
                           f'after the {self._moc_cutoff(activates.date()):%H:%M} cutoff')
        self._events.emit(SimulatorEvent.status, trade)
        return trade

    def cancel_order(self, order_id: int) -> bool:
        """Cancel an active order.

        Args:
            order_id: ID of order to cancel

        Returns:
            True if order was found and cancelled, False otherwise
        """
        trade = self._active_trades.get(order_id)
        if trade is not None:
            self._cancel_trade(order_id, trade, 'User cancelled')
            return True
        return False

    def update_order(self, order_id: int, **kwargs) -> bool:
        """Modify an active order in place, re-arming it as if newly submitted.

        Supports exactly `UPDATABLE_FIELDS`: price, totalQuantity,
        trailingDistance, trailingPercent, goodAfterTime. Any other field
        REFUSES the whole call — nothing is applied and False is returned.

        `goodAfterTime` is additionally validated before anything is applied: it
        must parse, and on an MOC it must fall before the auction cutoff, since
        `_moc_is_too_late` only guards submission. See
        `_good_after_time_is_valid`.

        That strictness is the point. A live order manager applies whatever
        field the order object carries and sends it to the broker, so a field
        this simulator does not model is a no-op in backtest and a real
        modification in production. Reporting success for a field that was
        dropped hides that divergence in the direction that matters: the
        backtest under-reports what live will do, and a caller that journals the
        modification records something that never happened.

        After applying the fields, any *derived* per-order execution state is
        reset (see _reset_derived_state) so the order re-evaluates from the next
        bar — for a trailing stop this re-anchors the high-water mark to the
        current market, matching IB's reset-on-modify. The orderId, permId, OCA
        membership, and fills so far are preserved. A 'Order modified' log entry
        is appended so the change is auditable.

        Args:
            order_id: ID of order to update
            **kwargs: Fields to update; every key must be in UPDATABLE_FIELDS

        Returns:
            True if the order was found and every field applied; False if the
            order is unknown or any field is unsupported.
        """
        trade = self._active_trades.get(order_id)
        if trade is None:
            return False

        order = trade.order
        unsupported = sorted(k for k in kwargs if k not in UPDATABLE_FIELDS or not hasattr(order, k))
        if unsupported:
            # Refuse the WHOLE call rather than applying the recognised subset.
            # Silently dropping a field while returning True is the dangerous
            # shape: the live order manager applies any field the order carries
            # and pushes it to IB, so an unsupported field is a no-op here and a
            # real modification in production. A caller that cannot tell the two
            # apart will validate against a fiction — and the AlphaNexus Arbiter
            # takes True as licence to journal a modification and mark it applied.
            logger.warning(
                "update_order(%d) refused: unsupported field(s) %s on %s; supported: %s",
                order_id, unsupported, order.orderType, sorted(UPDATABLE_FIELDS),
            )
            return False
        if 'goodAfterTime' in kwargs and not self._good_after_time_is_valid(order, kwargs['goodAfterTime']):
            return False
        for key, value in kwargs.items():
            setattr(order, key, value)

        self._reset_derived_state(order)
        trade.log.append(TradeLogEntry(
            time=self._time_provider.now(),
            status=trade.orderStatus.status,
            message='Order modified',
        ))
        self._events.emit(SimulatorEvent.status, trade)
        return True

    @staticmethod
    def _reset_derived_state(order: Order) -> None:
        """Clear order-type-specific accumulated execution state so a modified
        order re-evaluates from the next bar as if freshly submitted. Trailing
        stops track a high-water mark (extremePrice) and its derived stopPrice;
        clearing them forces _fill_trail to re-initialise from the current
        market. Non-trailing order types carry no such state, so this is a
        no-op for them."""
        if order.orderType in ('TRAIL', 'TRAIL LIMIT'):
            setattr(order, 'extremePrice', None)
            setattr(order, 'stopPrice', None)

    # endregion

    # region Queries

    def get_trade(self, order_id: int) -> Optional[Trade]:
        """Get an active trade by order ID.

        Args:
            order_id: ID of order to retrieve

        Returns:
            Trade if found, None otherwise
        """
        return self._active_trades.get(order_id)

    def get_active_trades(self) -> list[Trade]:
        """Get all active trades.

        Returns:
            List of all active trades
        """
        return list(self._active_trades.values())

    # endregion

    # region Bar Processing

    def process_bar(self, bar: BarData) -> list[Fill]:
        """Process a bar against all active orders.

        Algorithm:
        0. Activate PreSubmitted orders → Submitted (MOC orders queued after last bar)
        1. Expire GTD orders past goodTillDate
        2. Expire DAY orders if date changed (before matching — DAY orders
           must not survive into the next trading day)
        3. Sort orders by trigger distance from bar.open (for OCA priority)
        4. For each active trade (skipping OCA-cancelled, skipping GAT not yet active):
           a. Execute order via ExecutionEngine
           b. If filled: settle the fill (see `_settle_fill`)
           c. If not filled: keep (state already mutated in-place by engine)
        5. Activate the bracket children born on this bar
        6. On the bar that reaches the session close, expire the DAY orders of this session and the GTD orders good
           no later than its close (see `_expire_at_session_end`), then return all fills

        Args:
            bar: Bar data to process

        Returns:
            List of all fills from this bar
        """
        current_date = bar.date.date() if isinstance(bar.date, datetime) else bar.date
        date_changed = self._last_bar_date is not None and current_date != self._last_bar_date

        self._activate_presubmitted(bar.date)
        self._expire_gtd_orders(bar.date)
        # Only orders submitted on a prior day expire: orders submitted today (during
        # execute() before exec bars run) must not be cancelled.
        if date_changed:
            self._expire_day_orders(current_date)
        self._last_bar_date = current_date

        # OCA priority: the order whose trigger is closest to the open acts first
        trades_to_process = sorted(
            self._active_trades.items(),
            key=lambda x: self._trigger_distance(x[1].order, bar.open)
        )

        all_fills: list[Fill] = []
        born: list[Trade] = []
        for order_id, trade in trades_to_process:
            if order_id not in self._active_trades:  # cancelled by an OCA sibling earlier on this bar
                continue
            if not order_active_at(trade.order, bar.date, self._config.bar_duration):
                continue
            fills = self._engine.execute(trade.order, bar)
            if fills:
                settled, children = self._settle_fill(order_id, trade, fills, bar.date)
                all_fills.extend(settled)
                born.extend(children)

        for child_trade in born:
            self._activate(child_trade)
        self._expire_at_session_end(bar.date)
        self._events.emit(SimulatorEvent.bar, bar, all_fills)
        return all_fills

    def _activate_presubmitted(self, time: datetime) -> None:
        """PreSubmitted orders become Submitted on the first bar they see.

        This gives MOC orders a submission date of the bar day they first encounter,
        so DAY expiry is measured from that day rather than the evening they were queued.
        """
        for trade in list(self._active_trades.values()):
            if trade.orderStatus.status == TradeStatus.PreSubmitted:
                trade.orderStatus.status = TradeStatus.Submitted
                trade.log.append(TradeLogEntry(time=time, status=TradeStatus.Submitted, message='Order submitted'))
                self._events.emit(SimulatorEvent.status, trade)

    def _settle_fill(self, order_id: int, trade: Trade, fills: list[Fill], time: datetime) -> tuple[list[Fill], list[Trade]]:
        """Close a trade the engine filled and decide its bracket children.

        The parent is filled and its OCA siblings cancelled. Each child then either filled on this same bar,
        lost its OCA group to a sibling that did, is a MOC born past the cutoff, or goes live: the live ones are
        returned for the caller to activate once the bar is done. Returns the fills in event order (the parent's,
        then each filled child's) and the children to activate.
        """
        parent_fills = [f for f in fills if f.execution.orderId == order_id]
        child_fills: dict[int, list[Fill]] = {}
        for f in fills:
            if f.execution.orderId != order_id:
                child_fills.setdefault(f.execution.orderId, []).append(f)

        self._active_trades.pop(order_id, None)
        self._update_trade_filled(trade, parent_fills, time)
        for fill in parent_fills:
            self._events.emit(SimulatorEvent.fill, trade, fill)
        self._cancel_oca_siblings(trade)

        winners = self._same_bar_oca_winners(trade.order.children, child_fills, parent_fills[0].execution.price)
        settled = list(parent_fills)
        born: list[Trade] = []
        for child in trade.order.children:
            if child.permId == 0:
                child.permId = child.orderId
            if child.ocaGroup and child.ocaGroup in winners and winners[child.ocaGroup] != child.orderId:
                child_trade = _new_trade(child, TradeStatus.Cancelled, 0.0, time, 'OCO: sibling filled on same bar')
                self._events.emit(SimulatorEvent.cancel, child_trade)
                self._events.emit(SimulatorEvent.status, child_trade)
            elif child.orderId in child_fills:
                child_trade = _new_trade(child, TradeStatus.Submitted, child.totalQuantity, time, f'Child of order {order_id}')
                self._update_trade_filled(child_trade, child_fills[child.orderId], time)
                settled.extend(child_fills[child.orderId])
                for fill in child_fills[child.orderId]:
                    self._events.emit(SimulatorEvent.fill, child_trade, fill)
            elif self._moc_is_too_late(child, time):
                # A bracket child goes live on the bar its parent fills on. An MOC born after the cutoff
                # missed the auction it exists for, so it is refused here rather than added — otherwise it
                # lingers unfillable until DAY expiry and the position it was meant to close is left with no
                # working exit and no trace of why.
                self._events.emit(SimulatorEvent.cancel, self._reject_late_moc(child, time))
            else:
                born.append(_new_trade(child, TradeStatus.Submitted, child.totalQuantity, time, f'Child of order {order_id}'))
        return settled, born

    def _same_bar_oca_winners(self, children: list[Order], child_fills: dict[int, list[Fill]],
                              parent_price: float) -> dict[str, int]:
        """The child that wins each OCA group in which a child filled on its parent's bar, by group.

        Children trade on the rest of the bar from the parent's fill price, so the filled child whose trigger is
        closest to it wins; on a tie, the one added first.
        """
        winners: dict[str, int] = {}
        for child in sorted(children, key=lambda c: self._trigger_distance(c, parent_price)):
            if child.ocaGroup and child.orderId in child_fills and child.ocaGroup not in winners:
                winners[child.ocaGroup] = child.orderId
        return winners

    def _update_trade_filled(self, trade: Trade, fills: list[Fill], time: datetime) -> None:
        """Update trade status to Filled with fill details."""
        total_filled = sum(f.execution.shares for f in fills)
        avg_price = sum(f.execution.shares * f.execution.price for f in fills) / total_filled if total_filled > 0 else 0.0

        trade.orderStatus.status = TradeStatus.Filled
        trade.orderStatus.filled = total_filled
        trade.orderStatus.remaining = 0.0
        trade.orderStatus.avgFillPrice = avg_price
        trade.orderStatus.lastFillPrice = fills[-1].execution.price if fills else 0.0
        trade.fills.extend(fills)
        trade.log.append(TradeLogEntry(
            time=time,
            status=TradeStatus.Filled,
            message=f'Filled {total_filled} @ {avg_price:.3f}',
        ))
        self._events.emit(SimulatorEvent.status, trade)

    def _trigger_distance(self, order: Order, reference: float) -> float:
        """How far `order`'s trigger sits from `reference` (a bar's open, or a parent's fill price).

        OCA priority: the closest acts first. A market order sits at the reference; a MOC carries no price
        (`inf`) and so goes last. A trailing stop's own `price` is 0, which once put it first in every group;
        it uses its current stop instead, or, before it has seen a bar, the stop it would take at `reference`.
        """
        if order.orderType == 'MKT':
            return 0.0
        if order.orderType in ('TRAIL', 'TRAIL LIMIT'):
            return abs(self._trail_trigger(order, reference) - reference)
        return abs(order.price - reference)

    def _trail_trigger(self, order: Order, reference: float) -> float:
        """A trailing stop's current stop, or the one it takes at `reference` if it has not yet tracked a price."""
        if order.extremePrice is not None:
            return order.stopPrice
        sign = -1 if order.action == 'SELL' else 1
        if order.trailingDistance is not None:
            return reference + sign * order.trailingDistance
        return reference * (1 + sign * order.trailingPercent / 100)

    def _collect_cancel_subtree(self, order_id: int, trade: Trade, reason: str) -> list[Trade]:
        """Cancel a trade and all its children (state only, no events).

        Removes each trade from _active_trades, updates status and log, then
        recurses into children. Returns all affected Trade objects so the caller
        can emit events after the full cancel tree is resolved.
        """
        self._active_trades.pop(order_id, None)
        trade.orderStatus.status = TradeStatus.Cancelled
        trade.log.append(TradeLogEntry(
            time=self._time_provider.now(),
            status=TradeStatus.Cancelled,
            message=reason,
        ))
        result = [trade]
        for child in trade.order.children:
            if child.permId == 0:
                child.permId = child.orderId
            child_trade = self._active_trades.get(child.orderId)
            if child_trade is None:
                child_trade = Trade(
                    order=child,
                    orderStatus=OrderStatus(
                        orderId=child.orderId,
                        status=TradeStatus.Submitted,
                        remaining=child.totalQuantity,
                    ),
                    log=[],
                )
            result.extend(self._collect_cancel_subtree(
                child.orderId, child_trade, f'Parent order {order_id} cancelled - {reason}'
            ))
        return result

    def _cancel_trade(self, order_id: int, trade: Trade, reason: str) -> None:
        """Cancel a trade, its children, and all OCA siblings.

        This is the single cancellation path used by all cancel scenarios:
        user cancel, OCA sibling fill, DAY expiry, GTD expiry.

        OCA siblings are cancelled in two passes: all state mutations first,
        then all events. This ensures callbacks see a fully resolved group —
        new orders submitted into the same OCA group from within a callback
        are not caught by the already-completed cancellation loop.

        Args:
            order_id: ID of the order to cancel
            trade: The Trade object to cancel
            reason: Human-readable cancellation reason for log
        """
        cancelled = self._collect_cancel_subtree(order_id, trade, reason)
        for t in cancelled:
            self._events.emit(SimulatorEvent.cancel, t)
            self._events.emit(SimulatorEvent.status, t)

        # Cancel OCA siblings — two-pass so callbacks see a resolved group
        oca_group = trade.order.ocaGroup
        if oca_group:
            siblings = self._oca_groups.pop(oca_group, set())
            oca_cancelled: list[Trade] = []
            for sibling_id in list(siblings):
                if sibling_id != order_id and sibling_id in self._active_trades:
                    sibling_trade = self._active_trades[sibling_id]
                    oca_cancelled.extend(self._collect_cancel_subtree(
                        sibling_id, sibling_trade, f'OCA sibling {order_id} cancelled: {reason}'
                    ))
            for t in oca_cancelled:
                self._events.emit(SimulatorEvent.cancel, t)
                self._events.emit(SimulatorEvent.status, t)

    def _cancel_oca_siblings(self, filled_trade: Trade) -> None:
        """Cancel all other orders in the same OCA group after a fill.

        Two-pass: all state mutations first, then all events. This ensures
        callbacks see a fully resolved group — new orders submitted into the
        same OCA group from within a callback are not caught by the
        already-completed cancellation loop.
        """
        order = filled_trade.order
        if not order.ocaGroup:
            return
        siblings = self._oca_groups.pop(order.ocaGroup, set())
        oca_cancelled: list[Trade] = []
        for sibling_id in list(siblings):
            if sibling_id != order.orderId and sibling_id in self._active_trades:
                sibling_trade = self._active_trades[sibling_id]
                oca_cancelled.extend(self._collect_cancel_subtree(
                    sibling_id, sibling_trade, f'OCO: order {order.orderId} filled'
                ))
        for t in oca_cancelled:
            self._events.emit(SimulatorEvent.cancel, t)
            self._events.emit(SimulatorEvent.status, t)

    def process_bars(
        self,
        bars: list[BarData],
        yield_predicate: Callable[[BarData], bool] = lambda bar: True,
    ) -> Iterator[list[Fill]]:
        """Process a sequence of bars, accumulating fills and yielding when predicate fires.

        Args:
            bars: Iterable of BarData objects
            yield_predicate: Called after each bar; yields accumulated fills when True.
                             Defaults to firing every bar.

        Yields:
            Accumulated fills since the last yield
        """
        accumulated: list[Fill] = []
        for bar in bars:
            self._time_provider.set_time(bar.date)
            accumulated.extend(self.process_bar(bar))
            if yield_predicate(bar):
                yield accumulated
                accumulated = []

    def _expire_day_orders(self, current_date: date) -> None:
        """Expire DAY orders whose first Submitted log entry is from a prior day.

        Uses the first Submitted entry (not log[0]) so that MOC orders, which start
        as PreSubmitted and transition to Submitted on their first bar, are judged
        by the day they entered the market rather than the evening they were queued.

        Orders with goodAfterTime are not expired until that date has passed —
        they are dormant until then and only become a "live DAY order" on the
        goodAfterTime date.
        """
        trades_to_expire = []
        for order_id, trade in self._active_trades.items():
            order = trade.order
            if order.tif != 'DAY':
                continue
            if not any(
                e.status == TradeStatus.Submitted and e.time.date() < current_date
                for e in trade.log
            ):
                continue
            if order.goodAfterTime:
                gat_date = parse_ib_time(order.goodAfterTime).date()
                if gat_date >= current_date:
                    continue
            trades_to_expire.append((order_id, trade))

        for order_id, trade in trades_to_expire:
            self._cancel_trade(order_id, trade, 'DAY order expired')

    def _expire_at_session_end(self, bar_time: datetime) -> None:
        """After the bar that reaches the session close, end what IB ends at the close.

        A DAY order works one session, and a GTD order good through today (date only) or till a moment no later than
        the close has no bar left to fill on. IB cancels both at the close. Waiting for the next date's first bar
        (`_expire_day_orders`, `_expire_gtd_orders`) leaves them working through the evening, where a strategy scanning
        after the close still sees them holding a `max_positions` slot.

        The bar reaches the close when its start plus `bar_duration` is at or past `session_close` for its day; it has
        been matched already, so an order can still fill on it. A DAY order whose goodAfterTime is a later day is not
        this session's order and stays. Without a `bar_duration` the bar's end is unknown, and only the next-date rule
        applies.
        """
        if not self._config.bar_duration:
            return
        day = bar_time.date()
        bar_end = bar_time + self._config.bar_duration
        if bar_end < datetime.combine(day, self._config.session_close(day), tzinfo=bar_time.tzinfo):
            return
        expired: list[tuple[int, Trade, str]] = []
        for order_id, trade in self._active_trades.items():
            order = trade.order
            if order.tif == 'DAY' and trade.orderStatus.status == TradeStatus.Submitted:
                if not order.goodAfterTime or parse_ib_time(order.goodAfterTime).date() <= day:
                    expired.append((order_id, trade, 'DAY order expired'))
            elif order.tif == 'GTD' and order.goodTillDate and _gtd_ends_by(order.goodTillDate, day, bar_end):
                expired.append((order_id, trade, 'GTD order expired'))
        for order_id, trade, reason in expired:
            if order_id in self._active_trades:  # an expired parent's subtree may have taken it already
                self._cancel_trade(order_id, trade, reason)

    def _expire_gtd_orders(self, bar_time: datetime) -> None:
        """Expire GTD orders whose goodTillDate has passed — see `gtd_expired`.

        Runs before matching, so an order that has just expired cannot fill on
        the bar that expired it.
        """
        trades_to_expire: list[tuple[int, Trade]] = []

        for order_id, trade in self._active_trades.items():
            order = trade.order
            if order.tif == 'GTD' and order.goodTillDate and gtd_expired(order.goodTillDate, bar_time):
                trades_to_expire.append((order_id, trade))

        for order_id, trade in trades_to_expire:
            self._cancel_trade(order_id, trade, 'GTD order expired')

    # endregion

    # region Callbacks

    def on_fill(self, callback: Callable[[Trade, Fill], None]) -> None:
        """Register a callback for fill events.

        Args:
            callback: Function called with (Trade, Fill) when order is filled
        """
        self._events.on(SimulatorEvent.fill, callback)

    def on_cancel(self, callback: Callable[[Trade], None]) -> None:
        """Register a callback for cancel events.

        Args:
            callback: Function called with Trade when order is cancelled.
                      Cancel reason is in trade.log[-1].message.
        """
        self._events.on(SimulatorEvent.cancel, callback)

    def on_status(self, callback: Callable[[Trade], None]) -> None:
        """Register a callback for any status change events.

        Args:
            callback: Function called with Trade on any status change
        """
        self._events.on(SimulatorEvent.status, callback)

    def on_bar(self, callback: Callable[[BarData, list[Fill]], None]) -> None:
        """Register a callback for bar processing events.

        Called after each bar is processed, similar to ib_insync's updateEvent.

        Args:
            callback: Function called with (BarData, list[Fill]) after each bar
        """
        self._events.on(SimulatorEvent.bar, callback)

    def off_bar(self, callback: Callable[[BarData, list[Fill]], None]) -> None:
        """Remove a previously registered bar callback."""
        self._events.off(SimulatorEvent.bar, callback)

    # endregion
