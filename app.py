from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from html import escape
from pathlib import Path
from statistics import mean
from typing import Any, Iterable, List, Sequence

import streamlit as st

#from database import SupabaseRepository
from database import SupabaseRepository, DatabaseConfigurationError, DatabaseConnectionError

from deep_dive_ui import (
    DeepDiveRenderModel,
    build_conviction_history_series,
    build_dynamic_commentary,
    is_fundamentals_data_unavailable,
    render_deep_dive_page,
)
from engine import build_conviction_result
from services.cache import AlphaDipCachePolicy
from services.error_handling import (
    generate_correlation_id,
    is_quote_stale,
    log_error,
    log_warning,
    user_safe_message,
)
from services.fmp_client import (
    FMPAuthenticationError,
    FMPClient,
    FMPClientError,
    FMPConnectivityError,
    FMPRateLimitError,
)
try:
    from services.fmp_client import FMPSubscriptionError
except ImportError:
    class FMPSubscriptionError(FMPClientError):
        pass

from services.market_status import (
    is_market_closed,
    last_trading_date,
    should_skip_live_fetch,
)
from services.yfinance_client import OhlcBar, YFinanceClient, YFinanceClientError
from ui_helpers import monitor_meter_label


REQUIRED_SECRETS = ["FMP_API_KEY", "SUPABASE_URL", "SUPABASE_KEY"]
TRADING_DAYS_1M = 21
TRADING_DAYS_1Y = 252


@dataclass(frozen=True)
class CommandCenterResult:
    rows: list[dict[str, Any]]
    read_only_mode: bool
    market_closed: bool = False
    stale_tickers: list[str] = field(default_factory=list)


def _inject_styles() -> None:
    stylesheet_path = Path(__file__).resolve().parent / "assets" / "style.css"
    if not stylesheet_path.exists():
        return
    css = stylesheet_path.read_text(encoding="utf-8")
    st.markdown(f"<style>{css}</style>", unsafe_allow_html=True)


def _apply_theme_attribute(dark_mode: bool) -> None:
    theme_name = "dark" if dark_mode else "light"
    st.markdown(
        (
            "<script>"
            f"document.documentElement.setAttribute('data-theme', '{theme_name}');"
            "</script>"
        ),
        unsafe_allow_html=True,
    )


def _render_top_nav() -> None:
    st.markdown(
        (
            "<div class='top-nav'>"
            "<div><div class='top-nav-title'>AlphaDip Intelligence Dashboard</div>"
            "<div class='top-nav-sub'>Track quality entries with a clear, evidence-based conviction framework.</div></div>"
            "<div class='top-nav-sub numeric'>Trigger → Monitor → Confirm</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )


def _numeric(values: Sequence[Any]) -> list[float]:
    numbers: list[float] = []
    for value in values:
        if isinstance(value, (int, float)):
            numbers.append(float(value))
    return numbers


def _monitor_band(monitor_meter: str) -> str:
    if not monitor_meter:
        return "N/A"
    normalized = monitor_meter.replace("🟢", "").replace("🟠", "").replace("🔴", "").strip()
    if "(" in normalized:
        return normalized.split("(", 1)[0].strip()
    return normalized


def _render_kpi_cards(rows: Sequence[dict[str, Any]]) -> None:
    prices = _numeric([row.get("Price") for row in rows])
    price_gaps = _numeric([row.get("Price Gap %") for row in rows])

    strike_zone_count = sum(1 for row in rows if _monitor_band(str(row.get("Monitor Meter", ""))).lower() == "strike zone")
    recovery_count = sum(1 for row in rows if row.get("Trend") == "🚀")

    avg_price = mean(prices) if prices else 0.0
    avg_gap = mean(price_gaps) if price_gaps else 0.0
    trend_fill = min(100.0, max(8.0, abs(avg_gap) * 2.5))

    st.markdown(
        (
            "<div class='kpi-grid'>"
            "<div class='kpi-card'>"
            "<div class='kpi-label'>Tracked Tickers</div>"
            f"<div class='kpi-value'>{len(rows)}</div>"
            "<div class='kpi-sub'>Live symbols in your portfolio watchlist</div>"
            f"<div class='kpi-trend'><span style='width:{min(100, max(10, len(rows) * 9)):.0f}%'></span></div>"
            "</div>"
            "<div class='kpi-card'>"
            "<div class='kpi-label'>Average Live Price</div>"
            f"<div class='kpi-value'>${avg_price:,.2f}</div>"
            "<div class='kpi-sub'>Mean quote across current watchlist</div>"
            f"<div class='kpi-trend'><span style='width:{min(100, max(12, avg_price % 100)):.0f}%'></span></div>"
            "</div>"
            "<div class='kpi-card'>"
            "<div class='kpi-label'>Average Price Gap</div>"
            f"<div class='kpi-value'>{avg_gap:.2f}%</div>"
            "<div class='kpi-sub'>Distance from 52-week highs</div>"
            f"<div class='kpi-trend'><span style='width:{trend_fill:.0f}%'></span></div>"
            "</div>"
            "<div class='kpi-card'>"
            "<div class='kpi-label'>Strike Zone Setups</div>"
            f"<div class='kpi-value'>{strike_zone_count}</div>"
            f"<div class='kpi-sub'>{recovery_count} currently above 50-day trend</div>"
            f"<div class='kpi-trend'><span style='width:{min(100, max(8, strike_zone_count * 24)):.0f}%'></span></div>"
            "</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )


def _render_watchlist_table(rows: Sequence[dict[str, Any]]) -> None:
    if not rows:
        return

    row_markup: list[str] = []
    for row in rows:
        ticker = escape(str(row.get("Ticker", "")))
        price = row.get("Price", "N/A")
        gap = row.get("Price Gap %", "N/A")
        trend = escape(str(row.get("Trend", "N/A")))
        band = escape(_monitor_band(str(row.get("Monitor Meter", "N/A"))))

        if isinstance(price, (int, float)):
            price_display = f"${float(price):,.2f}"
        else:
            price_display = str(price)

        gap_display = f"{float(gap):.2f}%" if isinstance(gap, (int, float)) else str(gap)

        row_markup.append(
            "<tr>"
            f"<td><strong>{ticker}</strong></td>"
            f"<td class='numeric'>{escape(price_display)}</td>"
            f"<td><span class='metric-highlight'>{escape(gap_display)}</span></td>"
            f"<td><span class='status-badge'>{band}</span></td>"
            f"<td>{trend}</td>"
            "</tr>"
        )

    st.markdown(
        (
            "<div class='cyber-table-wrap'><table class='cyber-table'>"
            "<thead><tr>"
            "<th>Ticker</th><th>Price</th><th>Price Gap</th><th>Monitor Band</th><th>Trend</th>"
            "</tr></thead><tbody>"
            + "".join(row_markup)
            + "</tbody></table></div>"
        ),
        unsafe_allow_html=True,
    )


def _render_command_center_intro() -> None:
    st.markdown(
        (
            "<div class='hero-banner'>"
            "<div class='hero-eyebrow'>Public Beta</div>"
            "<h2 class='hero-title'>Invest with structure, not noise.</h2>"
            "<p class='hero-text'>"
            "AlphaDip combines dip depth, trend confirmation, and fundamentals into one conviction workflow so you can prioritize what deserves attention first."
            "</p>"
            "<div class='hero-points'>"
            "<span>1) Trigger: Identify dislocations</span>"
            "<span>2) Monitor: Validate trend context</span>"
            "<span>3) Confirm: Review quality signals</span>"
            "</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )


def _render_command_center_guide() -> None:
    st.markdown(
        (
            "<div class='info-strip'>"
            "<strong>How to use this page:</strong> Add or remove tickers, refresh quote data, then open Deep Dive for any symbol with strong dislocation and improving trend quality."
            "</div>"
        ),
        unsafe_allow_html=True,
    )


def _render_deep_dive_actions(rows: Sequence[dict[str, Any]]) -> None:
    st.markdown("### Explore Individual Tickers")
    st.caption("Open a focused analysis page with score breakdown, historical trend, and commentary.")

    action_cols = st.columns(3)
    for index, row in enumerate(rows):
        ticker = str(row.get("Ticker", "")).strip().upper()
        if not ticker:
            continue
        with action_cols[index % 3]:
            trend = str(row.get("Trend", ""))
            band = _monitor_band(str(row.get("Monitor Meter", "N/A")))
            st.markdown(
                (
                    "<div class='ticker-action-card'>"
                    f"<div class='ticker-action-title'>{escape(ticker)}</div>"
                    f"<div class='ticker-action-sub'>Band: {escape(band)} • Trend: {escape(trend)}</div>"
                    "</div>"
                ),
                unsafe_allow_html=True,
            )
            if st.button(f"Open {ticker} Deep Dive", key=f"deep_dive_{ticker}", use_container_width=True):
                st.session_state["selected_ticker"] = ticker
                st.session_state["active_view"] = "deep_dive"
                st.rerun()


def get_missing_secrets(required_keys: List[str]) -> List[str]:
    try:
        secrets = st.secrets
    except Exception:
        return required_keys

    missing = []
    for key in required_keys:
        value = secrets.get(key)
        if value is None or str(value).strip() == "":
            missing.append(key)
    return missing


def add_ticker_to_watchlist(repository: Any, ticker: str) -> bool:
    normalized = ticker.strip().upper()
    if not normalized:
        return False
    repository.watchlist_add(normalized)
    return True


def remove_ticker_from_watchlist(repository: Any, ticker: str) -> int:
    normalized = ticker.strip().upper()
    if not normalized:
        return 0
    return int(repository.watchlist_remove(normalized))


def should_show_read_only_banner(fmp_client: Any) -> bool:
    return bool(getattr(fmp_client, "read_only", False))


def _build_row_from_snapshot(
    ticker: str,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Build a dashboard row from a persisted snapshot (used when market is closed)."""
    return {
        "Ticker": ticker,
        "Price": snapshot.get("price", "N/A"),
        "Price Gap %": snapshot.get("price_gap", "N/A"),
        "Monitor Meter": "cached",
        "Trend": "🚀" if snapshot.get("is_recovery") else "📉",
        "Deep Dive": f"Open {ticker}",
    }


def build_command_center_rows(
    *,
    repository: Any,
    fmp_client: Any,
    yfinance_client: Any,
    refresh_lite: bool,
    now: datetime | None = None,
) -> CommandCenterResult:
    watchlist = repository.watchlist_list()
    tickers = [
        str(row.get("ticker", "")).strip().upper()
        for row in watchlist
        if str(row.get("ticker", "")).strip()
    ]

    market_closed = should_skip_live_fetch(now)
    stale_tickers: list[str] = []

    # --- Weekend / market-closed path: serve cached snapshots only ----------
    if market_closed:
        rows: list[dict[str, Any]] = []
        for ticker in tickers:
            snapshots = repository.snapshot_query(ticker, limit=1)
            if snapshots:
                rows.append(_build_row_from_snapshot(ticker, snapshots[0]))
            else:
                rows.append({
                    "Ticker": ticker,
                    "Price": "N/A",
                    "Price Gap %": "N/A",
                    "Monitor Meter": "N/A",
                    "Trend": "📉",
                    "Deep Dive": f"Open {ticker}",
                })
        return CommandCenterResult(
            rows=rows,
            read_only_mode=should_show_read_only_banner(fmp_client),
            market_closed=True,
            stale_tickers=[],
        )

    # --- Normal (market-open) path ------------------------------------------
    benchmark_return_1m = _safe_benchmark_return(yfinance_client)
    rows = []

    for ticker in tickers:
        row: dict[str, Any] = {
            "Ticker": ticker,
            "Price": "N/A",
            "Price Gap %": "N/A",
            "Monitor Meter": "N/A",
            "Trend": "📉",
            "Deep Dive": f"Open {ticker}",
        }

        try:
            quote = fmp_client.get_quote(ticker, use_cache=not refresh_lite)

            # Stale-quote guard: flag but still render the data we have
            fetched_at = getattr(quote, "fetched_at", None)
            if is_quote_stale(fetched_at, now=now):
                stale_tickers.append(ticker)

            bars = yfinance_client.get_ohlc_2y(ticker)
            ma_50_day = _compute_ma_50(bars, quote.price)
            high_52_week = (
                quote.year_high_52w
                if quote.year_high_52w and quote.year_high_52w > 0
                else _compute_high_52w(bars, quote.price)
            )
            stock_return_1m = _compute_one_month_return(bars)
            peg_ratio, fcf_series = _resolve_peg_and_fcf(
                repository=repository,
                fmp_client=fmp_client,
                ticker=ticker,
                refresh_lite=refresh_lite,
            )

            conviction = build_conviction_result(
                current_price=quote.price,
                high_52_week=high_52_week,
                ma_50_day=ma_50_day,
                peg_ratio=peg_ratio,
                fcf_yield_last_3_quarters=fcf_series,
                stock_return_1m=stock_return_1m,
                sp500_return_1m=benchmark_return_1m,
            )

            row = {
                "Ticker": ticker,
                "Price": round(quote.price, 2),
                "Price Gap %": conviction.price_gap_percent,
                "Monitor Meter": monitor_meter_label(
                    conviction.monitor_meter_band,
                    conviction.monitor_meter_score,
                ),
                "Trend": "🚀" if conviction.is_recovery else "📉",
                "Deep Dive": f"Open {ticker}",
            }
        except FMPRateLimitError:
            cid = log_warning("fmp_rate_limit", extra={"ticker": ticker})
            # Fall back to latest snapshot from DB
            snapshots = repository.snapshot_query(ticker, limit=1)
            if snapshots:
                row = _build_row_from_snapshot(ticker, snapshots[0])
        except (FMPClientError, YFinanceClientError, ValueError) as exc:
            cid = log_error("ticker_data_fetch_failed", exc=exc, extra={"ticker": ticker})

        rows.append(row)

    return CommandCenterResult(
        rows=rows,
        read_only_mode=should_show_read_only_banner(fmp_client),
        market_closed=False,
        stale_tickers=stale_tickers,
    )


def build_deep_dive_model(
    *,
    repository: Any,
    fmp_client: Any,
    yfinance_client: Any,
    ticker: str,
) -> DeepDiveRenderModel | None:
    normalized_ticker = ticker.strip().upper()
    if not normalized_ticker:
        return None

    try:
        quote = fmp_client.get_quote(normalized_ticker, use_cache=True)
        bars = yfinance_client.get_ohlc_2y(normalized_ticker)
        ma_50_day = _compute_ma_50(bars, quote.price)
        high_52_week = (
            quote.year_high_52w
            if quote.year_high_52w and quote.year_high_52w > 0
            else _compute_high_52w(bars, quote.price)
        )
        stock_return_1m = _compute_one_month_return(bars)
        benchmark_return_1m = _safe_benchmark_return(yfinance_client)
        peg_ratio, fcf_series = _resolve_peg_and_fcf(
            repository=repository,
            fmp_client=fmp_client,
            ticker=normalized_ticker,
            refresh_lite=False,
        )

        conviction = build_conviction_result(
            current_price=quote.price,
            high_52_week=high_52_week,
            ma_50_day=ma_50_day,
            peg_ratio=peg_ratio,
            fcf_yield_last_3_quarters=fcf_series,
            stock_return_1m=stock_return_1m,
            sp500_return_1m=benchmark_return_1m,
        )

        snapshots = repository.snapshot_query(normalized_ticker, limit=90)
        conviction_history = build_conviction_history_series(snapshots)
        missing_fundamentals = is_fundamentals_data_unavailable(peg_ratio, fcf_series)

        components = conviction.components
        component_rows = [
            {"Component": "Price Architecture", "Score": round(components.price_architecture, 2), "Weight": 30},
            {"Component": "Trend Confirmation", "Score": round(components.trend_confirmation, 2), "Weight": 20},
            {"Component": "PEG", "Score": round(components.peg, 2), "Weight": 20},
            {"Component": "FCF Safety", "Score": round(components.fcf_safety, 2), "Weight": 15},
            {"Component": "Relative Strength", "Score": round(components.relative_strength, 2), "Weight": 15},
            {"Component": "Total", "Score": round(components.total, 2), "Weight": 100},
        ]

        fcf_values = list(fcf_series[:3]) if fcf_series else [None, None, None]
        while len(fcf_values) < 3:
            fcf_values.append(None)

        raw_metric_rows = [
            {"Metric": "Current Price", "Value": round(quote.price, 2)},
            {"Metric": "Price Gap %", "Value": conviction.price_gap_percent},
            {
                "Metric": "Monitor Meter",
                "Value": f"{conviction.monitor_meter_band} ({conviction.monitor_meter_score}/10)",
            },
            {"Metric": "Is Recovery", "Value": conviction.is_recovery},
            {"Metric": "50D MA", "Value": round(ma_50_day, 2)},
            {"Metric": "52W High", "Value": round(high_52_week, 2)},
            {"Metric": "PEG Ratio", "Value": peg_ratio if peg_ratio is not None else "N/A"},
            {"Metric": "FCF Q1", "Value": fcf_values[0] if fcf_values[0] is not None else "N/A"},
            {"Metric": "FCF Q2", "Value": fcf_values[1] if fcf_values[1] is not None else "N/A"},
            {"Metric": "FCF Q3", "Value": fcf_values[2] if fcf_values[2] is not None else "N/A"},
            {
                "Metric": "Stock 1M Return",
                "Value": round(stock_return_1m, 4) if stock_return_1m is not None else "N/A",
            },
            {
                "Metric": "S&P 1M Return",
                "Value": round(benchmark_return_1m, 4) if benchmark_return_1m is not None else "N/A",
            },
        ]

        commentary = build_dynamic_commentary(
            conviction_score=conviction.conviction_score,
            monitor_meter_band=conviction.monitor_meter_band,
            is_recovery=conviction.is_recovery,
            missing_fundamentals=missing_fundamentals,
        )

        return DeepDiveRenderModel(
            ticker=normalized_ticker,
            conviction_score=conviction.conviction_score,
            conviction_history=conviction_history,
            component_rows=component_rows,
            raw_metric_rows=raw_metric_rows,
            commentary=commentary,
            missing_fundamentals=missing_fundamentals,
        )
    except (FMPRateLimitError, FMPClientError, YFinanceClientError, ValueError) as exc:
        cid = log_error("deep_dive_data_failed", exc=exc, extra={"ticker": normalized_ticker})
        return None


def _compute_ma_50(bars: Sequence[OhlcBar], fallback_price: float) -> float:
    if not bars:
        return fallback_price
    closes = [bar.close for bar in bars[-50:] if bar.close is not None]
    if not closes:
        return fallback_price
    return float(mean(closes))


def _compute_high_52w(bars: Sequence[OhlcBar], fallback_price: float) -> float:
    if not bars:
        return fallback_price
    highs = [bar.high for bar in bars[-TRADING_DAYS_1Y:] if bar.high is not None and bar.high > 0]
    if not highs:
        return fallback_price
    return float(max(highs))


def _compute_one_month_return(bars: Sequence[OhlcBar]) -> float | None:
    if len(bars) <= TRADING_DAYS_1M:
        return None
    latest_close = bars[-1].close
    month_ago_close = bars[-(TRADING_DAYS_1M + 1)].close
    if month_ago_close == 0:
        return None
    return (latest_close - month_ago_close) / month_ago_close


def _safe_benchmark_return(yfinance_client: Any) -> float | None:
    try:
        spy_bars = yfinance_client.get_ohlc_2y("SPY")
        return _compute_one_month_return(spy_bars)
    except YFinanceClientError:
        return None


def _to_chronological_fcf_series(cash_flows: Iterable[dict[str, Any]]) -> list[float | None]:
    def _sort_key(row: dict[str, Any]) -> date:
        raw = row.get("report_date")
        if isinstance(raw, date):
            return raw
        if isinstance(raw, str):
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return date.min
        return date.min

    ordered = sorted(cash_flows, key=_sort_key)
    return [row.get("free_cash_flow") for row in ordered[-3:]]


def _resolve_peg_and_fcf(
    *,
    repository: Any,
    fmp_client: Any,
    ticker: str,
    refresh_lite: bool,
) -> tuple[float | None, Sequence[float | None] | None]:
    if refresh_lite:
        cached = repository.fundamentals_cache_query(ticker)
        peg_ratio = cached.get("peg_ratio") if cached else None
        cached_fcf = cached.get("fcf_yield") if cached else None
        fcf_series = [cached_fcf, cached_fcf, cached_fcf] if cached_fcf is not None else None
        return peg_ratio, fcf_series

    try:
        fundamentals = fmp_client.get_fundamentals(ticker)
        cash_flows = fmp_client.get_cash_flow_statement_quarter(ticker)
        return fundamentals.peg_ratio, _to_chronological_fcf_series(cash_flows)
    except FMPRateLimitError:
        cached = repository.fundamentals_cache_query(ticker)
        peg_ratio = cached.get("peg_ratio") if cached else None
        cached_fcf = cached.get("fcf_yield") if cached else None
        fcf_series = [cached_fcf, cached_fcf, cached_fcf] if cached_fcf is not None else None
        return peg_ratio, fcf_series


def _build_clients() -> tuple[SupabaseRepository | None, FMPClient | None, YFinanceClient | None]:
    try:
        repository = SupabaseRepository.from_config(config=dict(st.secrets))
    except DatabaseConfigurationError:
        st.error("SUPABASE_URL or SUPABASE_KEY is missing. Check Streamlit secrets.")
        return None, None, None
    except DatabaseConnectionError as exc:
        message = str(exc).strip()
        lowered = message.lower()
        if "not installed" in lowered and "supabase" in lowered:
            st.error(
                "Supabase Python client is not available in the active interpreter. "
                "Activate `AlphDipVenv` and run `pip install -r requirements.txt`."
            )
        elif message:
            st.error(message)
        else:
            st.error(
                "Unable to connect to Supabase. Verify that SUPABASE_URL and SUPABASE_KEY are correct."
            )
        return None, None, None
    except Exception as exc:
        st.error(f"Unexpected error initializing database: {exc}")
        return None, None, None

    api_key = str(st.secrets.get("FMP_API_KEY", "")).strip()
    if not api_key:
        st.error("FMP_API_KEY is missing or empty in Streamlit secrets.")
        return None, None, None

    try:
        fmp_client = FMPClient(
            api_key=api_key,
            cache_policy=AlphaDipCachePolicy(),
        )
        # Validate the key with a lightweight call
        fmp_client.get_quote("AAPL")
    except FMPRateLimitError:
        st.warning("FMP rate limit hit during startup — continuing in read-only mode.")
        fmp_client.read_only = True
    except FMPClientError as exc:
        if isinstance(exc, FMPAuthenticationError):
            st.error(
                "FMP authentication failed. Verify FMP_API_KEY in Streamlit secrets "
                "and ensure it has access to quote endpoints."
            )
        elif isinstance(exc, FMPSubscriptionError):
            st.error(
                "FMP endpoint access failed for your account plan. "
                "Use current stable endpoints and confirm your subscription includes quote/fundamental APIs."
            )
        elif isinstance(exc, FMPConnectivityError):
            st.error(
                "FMP request failed due to connectivity/provider issues. "
                "Retry shortly and verify network access from Streamlit Cloud."
            )
        else:
            st.error(
                "FMP initialization failed due to an unexpected provider response. "
                "Check API key permissions and provider status."
            )
        return None, None, None
    except Exception as exc:
        st.error(f"Unexpected error initializing FMP client: {exc}")
        return None, None, None

    yfinance_client = YFinanceClient()
    return repository, fmp_client, yfinance_client


def render_command_center_view() -> None:
    _render_top_nav()
    _render_command_center_intro()
    _render_command_center_guide()
    st.subheader("Command Center")
    st.caption("Your daily decision workspace for watchlist quality and timing context.")

    repository, fmp_client, yfinance_client = _build_clients()
    if repository is None or fmp_client is None or yfinance_client is None:
        st.error("Unable to initialize data clients. Verify Streamlit secrets and connectivity.")
        return

    manage_col, remove_col, refresh_col = st.columns([3, 2, 1])
    with manage_col:
        with st.form("watchlist_add_form", clear_on_submit=True):
            ticker_input = st.text_input("Add ticker to watchlist", placeholder="MSFT")
            submitted = st.form_submit_button("Add Ticker")
            if submitted:
                if add_ticker_to_watchlist(repository, ticker_input):
                    st.success(f"{ticker_input.strip().upper()} added to watchlist.")
                else:
                    st.warning("Enter a valid ticker symbol to continue.")

    watchlist = repository.watchlist_list()
    tickers = [row["ticker"] for row in watchlist if row.get("ticker")]
    with remove_col:
        if tickers:
            remove_ticker = st.selectbox("Remove ticker", options=tickers)
            if st.button("Remove", use_container_width=True):
                removed = remove_ticker_from_watchlist(repository, remove_ticker)
                if removed > 0:
                    st.success(f"{remove_ticker} removed from watchlist.")
                else:
                    st.warning(f"{remove_ticker} was not found.")
        else:
            st.caption("No symbols to remove yet.")

    refresh_lite = False
    with refresh_col:
        refresh_lite = st.button("Refresh Quotes", use_container_width=True)
        if refresh_lite:
            st.caption("Quote-first refresh completed. Fundamentals remain cache-aware.")

    result = build_command_center_rows(
        repository=repository,
        fmp_client=fmp_client,
        yfinance_client=yfinance_client,
        refresh_lite=refresh_lite,
    )

    if result.market_closed:
        st.info("Market is closed. Showing the latest persisted snapshot view.")

    if result.read_only_mode:
        st.warning("Read-only mode is active due to provider limits. Data is served from cache/database.")

    if result.stale_tickers:
        st.warning(
            "Some quotes may be stale. Affected symbols: "
            + ", ".join(result.stale_tickers)
        )

    if not result.rows:
        st.info("Your watchlist is empty. Add a ticker above to start tracking opportunities.")
        return

    _render_kpi_cards(result.rows)

    st.markdown("### Live Watchlist Snapshot")
    st.caption("Monitor each symbol’s current dislocation band, trend state, and readiness for deeper analysis.")
    _render_watchlist_table(result.rows)

    _render_deep_dive_actions(result.rows)


def render_deep_dive_view(ticker: str) -> None:
    repository, fmp_client, yfinance_client = _build_clients()
    if repository is None or fmp_client is None or yfinance_client is None:
        st.error("Unable to initialize data clients. Verify Streamlit secrets and connectivity.")
        return

    model = build_deep_dive_model(
        repository=repository,
        fmp_client=fmp_client,
        yfinance_client=yfinance_client,
        ticker=ticker,
    )

    if model is None:
        st.error(f"Unable to load deep-dive data for {ticker}.")
        if st.button("← Back to Command Center", use_container_width=True):
            st.session_state["active_view"] = "command_center"
            st.session_state.pop("selected_ticker", None)
            st.rerun()
        return

    if render_deep_dive_page(model):
        st.session_state["active_view"] = "command_center"
        st.session_state.pop("selected_ticker", None)
        st.rerun()


def main() -> None:
    st.set_page_config(page_title="AlphaDip 2026", layout="wide")
    _inject_styles()

    dark_mode = st.sidebar.toggle("Dark Mode", value=bool(st.session_state.get("dark_mode", False)))
    st.session_state["dark_mode"] = dark_mode
    _apply_theme_attribute(dark_mode)

    sidebar_view = st.sidebar.radio(
        "Navigation",
        options=["Dashboard", "Ticker Analysis"],
        index=0 if str(st.session_state.get("active_view", "command_center")) == "command_center" else 1,
    )
    st.sidebar.caption("Use Dashboard for watchlist management and Ticker Analysis for a focused stock review.")
    st.session_state["active_view"] = "deep_dive" if sidebar_view == "Ticker Analysis" else "command_center"

    st.title("AlphaDip")
    st.caption("Institutional-style signal monitoring for long-term investors")

    missing = get_missing_secrets(REQUIRED_SECRETS)
    if missing:
        st.error(
            "Missing required Streamlit secrets: "
            + ", ".join(missing)
            + ". Copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` and fill values."
        )
        return

    active_view = str(st.session_state.get("active_view", "command_center"))
    if active_view == "deep_dive":
        selected_ticker = str(st.session_state.get("selected_ticker", "")).strip().upper()
        if selected_ticker:
            render_deep_dive_view(selected_ticker)
            return
        st.info("Select a ticker from Command Center to open the Deep Dive view.")
        st.session_state["active_view"] = "command_center"

    render_command_center_view()


if __name__ == "__main__":
    main()
