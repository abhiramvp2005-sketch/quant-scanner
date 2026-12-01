import ccxt
import requests
import pandas as pd
import logging
import asyncio
from typing import Optional
from config.settings import TWELVE_DATA_API_KEY

logger = logging.getLogger("DataIngestion")

class DataIngestion:
    def __init__(self):
        # Synchronous ccxt client
        self.exchange = ccxt.binance({
            'enableRateLimit': True
        })

    def _convert_timeframe_for_twelvedata(self, timeframe: str) -> str:
        """Map standard timeframe format ('15m', '4h') to Twelve Data intervals."""
        tf = timeframe.lower()
        if tf.endswith("m"):
            return f"{tf[:-1]}min"
        if tf.endswith("h"):
            return tf
        if tf.endswith("d"):
            return f"{tf[:-1]}day"
        return "15min"

    def _fetch_twelvedata_sync(self, symbol: str, timeframe: str, limit: int) -> Optional[pd.DataFrame]:
        """Fetch historical candle series from Twelve Data REST API."""
        if not TWELVE_DATA_API_KEY:
            logger.warning(
                f"TWELVE_DATA_API_KEY is not configured in .env. "
                f"Falling back to Binance PAXG/USDT for {symbol} gold data..."
            )
            return None

        try:
            interval = self._convert_timeframe_for_twelvedata(timeframe)
            url = (
                f"https://api.twelvedata.com/time_series?"
                f"symbol={symbol}&interval={interval}&outputsize={limit}&apikey={TWELVE_DATA_API_KEY}&timezone=UTC"
            )
            resp = requests.get(url, timeout=15)
            data = resp.json()

            if data.get("status") != "ok" or "values" not in data:
                err_msg = data.get("message", "Unknown API error")
                logger.error(f"Twelve Data error for {symbol}: {err_msg}")
                return None

            values = data["values"]
            if not values:
                return None

            # Twelve Data returns latest candle first; reverse to match standard ascending OHLCV
            values.reverse()
            df = pd.DataFrame(values)

            # Convert UTC datetime to Indian Standard Time (IST / Asia/Kolkata)
            df['timestamp'] = pd.to_datetime(df['datetime'], utc=True).dt.tz_convert('Asia/Kolkata').dt.tz_localize(None)

            for col in ['open', 'high', 'low', 'close', 'volume']:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0.0)
                else:
                    df[col] = 0.0

            return df[['timestamp', 'open', 'high', 'low', 'close', 'volume']]
        except Exception as e:
            logger.error(f"Failed to fetch {symbol} from Twelve Data: {str(e)}")
            return None

    def _fetch_binance_sync(self, symbol: str, timeframe: str, limit: int) -> Optional[pd.DataFrame]:
        """Fetch OHLCV candles from Binance via CCXT."""
        try:
            ohlcv = self.exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
            if not ohlcv:
                return None

            df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            # Convert UTC timestamp to Indian Standard Time (IST / Asia/Kolkata)
            df['timestamp'] = pd.to_datetime(df['timestamp'], unit='ms', utc=True).dt.tz_convert('Asia/Kolkata').dt.tz_localize(None)
            return df
        except Exception as e:
            logger.error(f"Failed to fetch {symbol} from Binance: {str(e)}")
            return None

    def _resample_15m_to_45m(self, df_15m: pd.DataFrame, limit: int) -> pd.DataFrame:
        """
        Resample 15m IST candles into UTC-aligned 45m candles (00:00 UTC grid,
        matching Exness/TradingView 45m boundaries: e.g. 00:15, 01:00, 01:45 IST).
        """
        df = df_15m.copy()
        df['dt_utc'] = (
            pd.to_datetime(df['timestamp'])
            .dt.tz_localize('Asia/Kolkata')
            .dt.tz_convert('UTC')
        )
        df = df.sort_values('dt_utc').set_index('dt_utc')
        latest_15m_utc = df.index[-1]

        rs = df.resample('45min', origin='epoch').agg({
            'open': 'first',
            'high': 'max',
            'low': 'min',
            'close': 'last',
            'volume': 'sum'
        }).dropna(subset=['open', 'high', 'low', 'close'])

        if rs.empty:
            return pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])

        # Drop partial leading bin if the 750-bar fetch started mid-45m window
        first_bin_count = (df.index < (rs.index[0] + pd.Timedelta(minutes=45))).sum()
        if first_bin_count < 3 and len(rs) > 1:
            rs = rs.iloc[1:]

        # If the latest 45m window has already closed in wall-clock time, ensure its
        # final 15m sub-bar (open + 30m) is actually present before returning it.
        last_open_utc = rs.index[-1]
        last_close_utc = last_open_utc + pd.Timedelta(minutes=45)
        now_utc = pd.Timestamp.now(tz='UTC')
        if (
            now_utc >= (last_close_utc - pd.Timedelta(seconds=5))
            and latest_15m_utc < (last_open_utc + pd.Timedelta(minutes=30))
        ):
            rs = rs.iloc[:-1]

        rs = rs.tail(limit).copy()
        rs['timestamp'] = rs.index.tz_convert('Asia/Kolkata').tz_localize(None)
        rs = rs.reset_index(drop=True)
        return rs[['timestamp', 'open', 'high', 'low', 'close', 'volume']]

    async def fetch_ohlcv_dataframe(
        self, 
        symbol: str, 
        timeframe: str, 
        limit: int, 
        source: Optional[str] = None
    ) -> Optional[pd.DataFrame]:
        """Async dispatcher to fetch candle series based on symbol and source."""
        # Check if symbol is Gold or explicitly set to Twelve Data
        is_twelvedata = (source == "twelvedata") or (symbol in ["XAU/USD", "GOLD"])

        # Twelve Data's native 45min bar grid is offset by 15m from Exness/UTC-aligned
        # 45m bars (00:15, 01:00, 01:45 IST), and Binance does not support 45m directly.
        # Fetch 15m bars and resample on the UTC 00:00 45m grid for exact alignment.
        if timeframe.lower() == "45m":
            if is_twelvedata:
                td_limit = min(limit * 3 + 6, 5000)
                df_15m = await asyncio.to_thread(self._fetch_twelvedata_sync, symbol, "15m", td_limit)
                if df_15m is not None and not df_15m.empty:
                    return self._resample_15m_to_45m(df_15m, limit)
                logger.info("Attempting Binance PAXG/USDT 15m->45m fallback for Gold tracking...")
                bn_limit = min(limit * 3 + 6, 1000)
                df_15m = await asyncio.to_thread(self._fetch_binance_sync, "PAXG/USDT", "15m", bn_limit)
                if df_15m is not None and not df_15m.empty:
                    return self._resample_15m_to_45m(df_15m, limit)
                return None

            bn_limit = min(limit * 3 + 6, 1000)
            df_15m = await asyncio.to_thread(self._fetch_binance_sync, symbol, "15m", bn_limit)
            if df_15m is not None and not df_15m.empty:
                return self._resample_15m_to_45m(df_15m, limit)
            return None

        if is_twelvedata:
            df = await asyncio.to_thread(self._fetch_twelvedata_sync, symbol, timeframe, limit)
            # If Twelve Data succeeded, return it
            if df is not None and not df.empty:
                return df
            # Fallback to PAXG/USDT on Binance if Twelve Data key not set or failed
            if self.exchange.timeframes and timeframe not in self.exchange.timeframes:
                logger.warning(
                    f"Skipping Binance PAXG/USDT fallback: timeframe '{timeframe}' is not supported by Binance."
                )
                return None
            logger.info("Attempting Binance PAXG/USDT fallback for Gold tracking...")
            return await asyncio.to_thread(self._fetch_binance_sync, "PAXG/USDT", timeframe, limit)

        # Standard Binance crypto symbols
        return await asyncio.to_thread(self._fetch_binance_sync, symbol, timeframe, limit)

    async def close(self):
        pass
