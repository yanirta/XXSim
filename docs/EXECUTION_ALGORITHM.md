# XSim Execution Algorithm

## Overview

XSim simulates order execution using OHLCV bar data. The core challenge: **reconstructing realistic fills from sparse price information** (Open, High, Low, Close, Volume).

**The Problem:** OHLCV bars reveal which prices were reached but not the exact sequence or timing of price movements. This creates execution ambiguity that must be resolved algorithmically.

---

## Development Phases

### Phase 1: Deterministic Single-Bar Execution ✅ **COMPLETE**

**Goal:** Implement all standard order types with deterministic, conservative fill logic.

**Achievements:**
- ✅ **Market Orders**: Fill at bar.open
- ✅ **Market-on-Close (MOC)**: Fill at bar.close, only when `BarData.is_close_bar=True`; pending on all other bars. An MOC that would go **live** at or after its day's cutoff, `MOC_CUTOFF_LEAD` (10 min) before that session's close (15:50 ET on a regular day, 12:50 on a 13:00 half session; `SimulatorConfig.session_close` gives each day's close, 16:00 when unset), is **rejected** — returned `Cancelled`, never active, and never registered in its OCA group so it cannot cancel a working sibling. IB answers a late MOC with error 201; before this, such an order sat inertly until DAY expiry, so a position whose only remaining exit was that MOC was silently left with nothing working. **The test is when the order goes live, not when it was written**: a directly submitted MOC is judged by the clock, a deferred one by the moment its `goodAfterTime` names, against that day's cutoff (deferring to 15:55 is as late as submitting at 15:55; 13:30 is late on a half session only), and a bracket child by the timestamp of the bar its parent fills on. That last case is the one that motivated this: a child is created inside `process_bar`, never through `submit_order`, so a check on submission alone does not see it. One cutoff is applied to every symbol — NYSE and Nasdaq publish slightly different MOC/LOC deadlines and imbalance windows, and those differences are deliberately not modelled *(v0.21.0; per-session close v0.24.0)*
- ✅ **Limit Orders**: Fill when bar touches limit price
  - BUY: fills if `bar.low <= limit`, at `min(bar.open, limit)`
  - SELL: fills if `bar.high >= limit`, at `max(bar.open, limit)`
- ✅ **Stop Orders**: Convert to market when stop triggers
  - BUY: triggers if `bar.high >= stop`
  - SELL: triggers if `bar.low <= stop`
- ✅ **Stop-Limit Orders**: Two-phase execution (stop trigger → limit evaluation)
  - **88 formation tests** covering all geometric relationships between bar OHLC and stop/limit prices
  - Normal scenarios: `Limit > Stop` (BUY), `Stop > Limit` (SELL)
  - Dipping/pullback scenarios: `Stop > Limit` (BUY), `Limit > Stop` (SELL)

**Design Principles:**
- **Conservative fills**: When uncertain, bias toward realistic execution (e.g., fill at trigger point for dipping scenarios)
- **Deterministic**: No randomness, reproducible results
- **Single-bar scope**: Each order evaluated independently per bar
- **Gap handling**: Detect when bar gaps past order prices (no gradual movement through trigger zone)

**Test Coverage:** 114 tests validating all order types and price formation scenarios.

---

### Phase 2: Recursive Order Transformation ✅ **COMPLETE**

**Goal:** Model order lifecycle transformations that mirror real-world exchange behavior.

#### 2.1 Recursive Execution Architecture ✅ **COMPLETE**

**Status:** Implemented and tested with comprehensive data-driven test suite.

**Implementation Approach:**
```python
class ExecutionEngine:
    def execute(self, order: Order, bar: BarData, parent_id: int = 0) -> ExecutionResult:
        """Recursively execute order and its children.
        
        Returns:
            ExecutionResult with:
            - fills: List of Fill objects (parent + children)
            - pending_orders: List of untriggered/unfilled orders
        """
        fill = self._execute_order(order, bar)
        
        if fill:
            # Propagate parent_id to fill
            fill.parentId = parent_id
            
            # Recursively execute children
            child_fills = []
            child_pending = []
            for child in order.children:
                child_result = self.execute(child, bar, parent_id=order.orderId)
                child_fills.extend(child_result.fills)
                child_pending.extend(child_result.pending_orders)
            
            return ExecutionResult(
                fills=[fill] + child_fills,
                pending_orders=child_pending
            )
        else:
            # Parent didn't trigger, return as pending
            return ExecutionResult(fills=[], pending_orders=[order])
```

**Key Changes from Phase 1:**
- **ExecutionResult** dataclass replaces single Fill return
- **parentId tracking**: Each fill knows its parent order
- **Automatic child execution**: Stop orders create and execute Market children, Stop-Limit creates Limit children
- **Pending order tracking**: Untriggered/unfilled orders returned separately

**Test Coverage:**
- ✅ **88 CSV-driven formation tests** in [`test_stop_limit.py`](test_stop_limit.py)
- ✅ Data loaded from [`test-data/stop-limit/`](test-data/stop-limit/) (8 CSV files × 11 formations)
- ✅ Each CSV documents expected "Stop Fill" and "Limit Fill" outcomes
- ✅ Tests validate: fill counts, prices, parentId relationships, pending orders
- ✅ Current status: **148/148 passing (100%)**

**Architecture Benefits:**
- ✅ **Composability**: Stop orders reuse Market logic, Stop-Limit reuses both
- ✅ **Real-world fidelity**: Mirrors exchange behavior (order transformation via children)
- ✅ **Debuggability**: parentId chain shows order lifecycle
- ✅ **Extensibility**: Easy to add bracket orders, OCO, etc.

**Data-Driven Testing Infrastructure:**
- CSV files define all 88 price formations exhaustively
- Charts visualize formations with TradingView-style candlesticks
- Test framework: `pytest` with parameterization
- Single master test function + CSV parsing = comprehensive coverage

---

#### 2.2 Trailing Stop Orders ✅ **COMPLETE**

**Design:** Stateless engine returns updated order state in `pending_orders` if not filled.

**Order Types:**
1. **TrailingStopMarket**: Trails market price, triggers Market order when stop hit
2. **TrailingStopLimit**: Trails market price, triggers Limit order at offset when stop hit

**Core Algorithm (Conservative Dual-Trigger Evaluation):**

```python
class TrailingStopMarket(Order):
    orderType: str = "TRAIL"
    trailAmount: float  # Fixed dollar amount to trail
    currentStopPrice: float = UNSET_DOUBLE  # Mutable state
    extremePrice: float = UNSET_DOUBLE  # Tracks high (SELL) or low (BUY)

def _execute_order(order: TrailingStopMarket, bar: BarData) -> Optional[Fill]:
    # 1. Initialize on first bar
    if order.currentStopPrice == UNSET_DOUBLE:
        order.currentStopPrice = bar.open - order.trailAmount if order.action == "BUY" \
                                  else bar.open + order.trailAmount
        order.extremePrice = bar.open
    
    # Store old stop price before updating
    old_stop = order.currentStopPrice
    
    # 2. Calculate new extreme price from this bar
    new_extreme = bar.low if order.action == "BUY" else bar.high
    
    # 3. Update stop if extreme improved
    if order.action == "BUY":
        if new_extreme < order.extremePrice:  # Lower low = more favorable for BUY
            order.extremePrice = new_extreme
            new_stop = new_extreme - order.trailAmount
        else:
            new_stop = old_stop  # No change
    else:  # SELL
        if new_extreme > order.extremePrice:  # Higher high = more favorable for SELL
            order.extremePrice = new_extreme
            new_stop = new_extreme + order.trailAmount
        else:
            new_stop = old_stop  # No change
    
    # 4. Conservative trigger check: Did bar cross EITHER old_stop OR new_stop?
    # This handles intra-bar scenarios where:
    # - Price improves (new extreme) AND THEN reverses to hit new stop
    # - Price hits old stop BEFORE improving
    if order.action == "BUY":
        # Trigger if bar went high enough to hit either stop
        if bar.high >= old_stop or bar.high >= new_stop:
            trigger_price = min(old_stop, new_stop)  # Most conservative
            order.children = [MarketOrder(action=order.action, totalQuantity=order.totalQuantity)]
            # Recursive execution fills the Market child
            return _fill_at_price(order, bar, trigger_price)
    else:  # SELL
        # Trigger if bar went low enough to hit either stop
        if bar.low <= old_stop or bar.low <= new_stop:
            trigger_price = max(old_stop, new_stop)  # Most conservative
            order.children = [MarketOrder(action=order.action, totalQuantity=order.totalQuantity)]
            return _fill_at_price(order, bar, trigger_price)
    
    # 5. Not triggered - update state for next bar
    order.currentStopPrice = new_stop
    return None  # Returned in pending_orders by ExecutionResult

# Caller usage
trailing = TrailingStopMarket(action="SELL", totalQuantity=100, trailAmount=5.0)

for bar in bars:
    result = engine.execute(trailing, bar)
    
    if result.fills:
        print(f"Triggered at {result.fills[0].execution.price}")
        break
    
    # Order auto-updated, continue with same object
    # (pending_orders[0] contains updated state)
    trailing = result.pending_orders[0]
```

**TrailingStopLimit** (similar but creates Limit child):

```python
class TrailingStopLimit(Order):
    orderType: str = "TRAIL LMT"
    trailAmount: float
    limitOffset: float  # Distance from trigger to limit price
    currentStopPrice: float = UNSET_DOUBLE
    extremePrice: float = UNSET_DOUBLE

# When triggered, creates LimitOrder child:
if triggered:
    limit_price = trigger_price - order.limitOffset if order.action == "BUY" \
                  else trigger_price + order.limitOffset
    order.children = [LimitOrder(
        action=order.action,
        totalQuantity=order.totalQuantity,
        price=limit_price
    )]
    return _fill_at_price(order, bar, trigger_price)
```

**Key Design Decisions:**

1. **Stateless Engine**: Order carries mutable state (`currentStopPrice`, `extremePrice`), but engine remains pure function
2. **Dual-Trigger Check**: Evaluates both old and new stop prices conservatively
   - Handles edge case: extreme improves mid-bar, then reverses to hit new stop
   - Conservative: triggers if EITHER stop was hit
3. **Updated Orders in pending_orders**: Caller gets updated order back, continues loop
4. **Recursive Child Execution**: Leverages Phase 2.1 architecture (children array)
5. **Separate Order Types**: `TrailingStopMarket` vs `TrailingStopLimit` (not parent-child inheritance initially)

**Test Strategy:**
- Formation-based CSV tests (similar to stop-limit)
- Scenarios: trailing up (SELL), trailing down (BUY), reversal cases
- Dual-trigger validation: old_stop hit vs new_stop hit vs both
- Gap scenarios: bar gaps past both stops

---

#### 2.3 Execution Logging ⏳ **PLANNED**

**Goal:** Provide visibility into execution decisions for debugging and analysis.

**Implementation:**
```python
import logging

logger = logging.getLogger("xsim.execution")

def execute(order, bar, state=None):
    logger.debug(f"Evaluating {order.orderType} order {order.orderId} against bar {bar.date}")
    
    if isinstance(order, StopLimitOrder):
        if stop_condition_met(order, bar):
            logger.info(f"Stop triggered at {trigger_point} for order {order.orderId}")
            # Transform to limit order
            limit_order = LimitOrder(...)
            return execute(limit_order, bar, state)
        else:
            logger.debug(f"Stop not triggered (stop={order.stopPrice}, bar.high={bar.high})")
            return None, state
```

**Features:**
- **DEBUG level**: Every order evaluation, bar-by-bar details
- **INFO level**: Trigger events, fills, state transitions
- **WARNING level**: Gap scenarios, ambiguous situations
- **Structured output**: JSON-compatible for analysis tools
- **Performance impact**: Minimal overhead, opt-in via logging config

**Use Cases:**
- Debug why an order didn't fill as expected
- Analyze execution quality across backtests
- Generate execution reports for strategy validation
- Audit trail for regulatory compliance

---

### Phase 2.5: Multi-Bar Simulation ✅ **COMPLETE**

**Goal:** Manage order lifecycle across multiple bars with TIF support.

**Implementation:** `Simulator` class wrapping `ExecutionEngine`:
- **Order book management**: submit, cancel, update, query orders
- **TIF support**:
  - **GTC**: Never expires
  - **DAY**: Expires with the session it works, as IB ends it at the close: after the bar that reaches `session_close` is matched (its start plus `bar_duration` at or past the close), so it can still fill on that bar. A DAY order whose `goodAfterTime` is a later day is not this session's order and stays. Before v0.26.0 it lived on through the evening to the next date's first bar, and a strategy scanning after the close saw it still holding a `max_positions` slot the broker had freed. The next-date rule stays as the fallback — it expires, before matching, an order submitted on a prior day — for a simulator with no `bar_duration` (the bar's end is unknown) and a symbol with no bar reaching the close *(v0.26.0)*
  - **GTD**: Expires after `goodTillDate`, at either granularity the string carries. `'YYYYMMDD'` keeps day granularity — valid through that whole day, expired on any later one (unchanged, and what a daily-resolution backtest needs, since there a bar *is* a day). `'YYYYMMDD HH:MM:SS'` with an optional timezone suffix pins the deadline to the instant: the first bar that **starts** at or after it is expired, before matching, so an order good till 15:45 may fill in the bar ending 15:45 and never after. Expiry running before matching is what makes the deadline binding rather than advisory — otherwise a marketable bar would trade through it. This is how a strategy stops trading before the close instead of at it, which matters because an entry filling at 15:59 creates its MOC exit past the 15:50 cutoff and is left with no exit that can reach the auction *(v0.21.0)*
  - **GTC + GAT**: Order stays active indefinitely but skips bars before `goodAfterTime`; used for bracket children that should only activate on day N (e.g. max-hold MOC exits). This also holds on the parent's own fill bar: when a parent fills, the same-bar child recursion (`ExecutionEngine.execute`) skips any child whose `goodAfterTime` is still in the future (via `order_active_at`), so a future-dated take-profit/exit is submitted as an active trade rather than filling on the entry bar *(v0.17.5)*
- **Event callbacks**: on_fill, on_cancel, on_update, on_bar, off_bar (unsubscribe)
- **Bar processing**: Automatic order carry-forward, child order promotion on partial fills
- **MOC + GTC + GAT pattern**: Enables pre-attached exit children that activate after N trading days (bracket max-hold exits)

See CLAUDE.md for API documentation.

---

### Phase 3: Advanced Execution Features 📋 **FUTURE**

#### Planning Items
- **Order orchestration**: Bracket orders (OCO), parent-child relationships *(GTC+GAT bracket children completed in v0.15.0)*
- **TIF extensions**: FOK (Fill-or-Kill), IOC (Immediate-or-Cancel)
- **Special execution**: Limit-on-Close (LOC) *(MOC completed in v0.14.0)*
- **Volume constraints**: Partial fills based on bar.volume
- **Multi-leg strategies**: Spread orders, ratio orders

#### Slippage Modeling

**Conservative approach (deterministic):**
```python
class SlippageModel:
    def apply(self, intended_price, bar, quantity):
        # Fixed percentage
        slippage = intended_price * 0.001  # 0.1% slippage
        return intended_price + slippage
```

**Statistical approach (realistic):**
```python
class StatisticalSlippage:
    def apply(self, intended_price, bar, quantity):
        spread = bar.high - bar.low
        std = spread / 1000
        # Normal distribution around intended price
        return random.normalvariate(intended_price, std)
```

**Volume-based approach:**
```python
class VolumeSlippage:
    def apply(self, intended_price, bar, quantity):
        # More slippage for larger orders relative to volume
        impact = (quantity / bar.volume) * spread
        return intended_price + impact
```

---

## Undecided

### Formalization & Release

**Questions:**
- What level of API stability to guarantee?
- Package structure: single package vs. modular components?
- Documentation scope: API reference, tutorials, research methodology?
- Release cadence: semantic versioning, breaking changes policy?
- Community engagement: open-source governance, contribution guidelines?

**Considerations:**
- XSim as **research tool** vs. **production library**
- Target audience: quantitative researchers, algo traders, students?
- Integration points: pandas, backtrader, zipline compatibility?
- Performance requirements: vectorized execution, JIT compilation?

---

## Design Philosophy

**Conservative over optimistic:** When uncertain about intra-bar price path, bias toward realistic (less favorable) fills rather than perfect execution.

**Deterministic by default:** Reproducibility is critical for backtesting. Statistical models are opt-in.

**Caller controls lifecycle:** Engine stays stateless (pure function per bar). Caller manages order state across bars.

**Test-driven precision:** Every execution scenario documented in formations.md and validated with comprehensive tests.

**Incremental complexity:** Phase 1 (simple deterministic) → Phase 2 (stateful multi-bar) → Phase 3 (advanced features). Each phase builds on proven foundation.
