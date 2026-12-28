"""Fetch daily basic factors (pe, pb, turnover_rate_f, circ_mv)
from Tushare into the independent Dolt database `additional_data`.

This script mirrors the incremental collection pattern of
update_a_stock_eod_price_to_latest.py but writes to a separate Dolt repo
at ~/Code/dolt/additional_data, leaving investment_data untouched.

The ts_a_stock_daily_basic table stores:
  - tradedate DATE         (e.g. 2026-12-25)
  - symbol    VARCHAR(100) (Qlib format, e.g. SH600519 — same as final_a_stock_eod_price)
  - turnover_rate_f, pe, pb, circ_mv
Only circ_mv is NOT NULL; turnover_rate_f/pe/pb may legitimately be null
(e.g. loss-making firms have no pe), so nulls there are not errors.
"""
import tushare as ts
import os
import datetime
import time
from zoneinfo import ZoneInfo

import pandas
import fire
from sqlalchemy import create_engine

DAILY_BASIC_RATE_LIMIT = 200       # 接口调用频率上限(200次/分钟)
DAILY_BASIC_INTERVAL   = 60 / 200  # 接口调用间隔(秒)

ts.set_token(os.environ["TUSHARE"])
pro = ts.pro_api()

ADDITIONAL_DATA_DIR = os.path.join(os.path.expanduser("~"), "Code", "dolt", "additional_data")
# Reuse the investment_data calendar for incremental windowing.
INVESTMENT_DATA_DB = os.environ.get(
    "INVESTMENT_DATA_CALENDAR_DB",
    os.path.join(os.path.expanduser("~"), "Code", "dolt", "investment_data"),
)

# Tushare daily_basic API fields
TUSHARE_FIELDS = "ts_code,trade_date,turnover_rate_f,pe,pb,circ_mv"
# Column mapping from Tushare response to the Dolt table schema.
# ts_code (600519.SH) → symbol (SH600519) to match final_a_stock_eod_price.
COLUMN_MAPPING = {
    "ts_code": "_ts_code",      # temporary, used for symbol conversion
    "trade_date": "tradedate",   # YYYYMMDD string → DATE cast by Dolt
    "turnover_rate_f": "turnover_rate_f",
    "pe": "pe",
    "pb": "pb",
    "circ_mv": "circ_mv",
}
# Factor columns stored in ts_a_stock_daily_basic, in table order (for insert).
TABLE_FIELDS = ["turnover_rate_f", "pe", "pb", "circ_mv"]
# Columns still declared NOT NULL; any null here is a hard error.
NOT_NULL_FIELDS = ["circ_mv"]


def get_trade_cal(start_date, end_date):
    """Return SSE open trading dates between start_date and end_date (YYYYMMDD)."""
    if os.environ.get("INVESTMENT_DATA_CALENDAR_DB"):
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
        from ops.trading_calendar import stored_open_dates
        return pandas.DataFrame({"cal_date": stored_open_dates(start_date, end_date)})
    df = pro.trade_cal(
        exchange="SSE", is_open="1",
        start_date=start_date, end_date=end_date,
        fields="cal_date",
    )
    return df


def latest_stored_date(engine):
    """Return the max tradedate already stored in ts_a_stock_daily_basic (YYYYMMDD)."""
    with engine.connect() as conn:
        row = pandas.read_sql(
            "SELECT MAX(tradedate) AS d FROM ts_a_stock_daily_basic", conn,
        )
    if row.empty or row["d"].iloc[0] is None:
        return None
    return str(row["d"].iloc[0]).replace("-", "")


def fetch_daily_basic(trade_date):
    """Fetch daily_basic for a single trade_date with retry."""
    for attempt in range(3):
        try:
            df = pro.daily_basic(trade_date=trade_date, fields=TUSHARE_FIELDS)
            if df is None or df.empty:
                print(f"No daily_basic data returned for day {trade_date}, retry {attempt}")
                assert attempt <= 2
                time.sleep(1)
                continue

            if not df["trade_date"].eq(trade_date).all():
                raise ValueError(f"Unexpected trade_date in daily_basic response for {trade_date}")
            # Only NOT NULL-constrained columns must be non-null. pe/pb/turnover_rate_f
            # are nullable, so nulls (e.g. loss-making firms with no pe) are allowed.
            for field in NOT_NULL_FIELDS:
                if df[field].isna().any():
                    raise ValueError(f"Incomplete {field} for {trade_date}")
            return df
        except Exception as e:
            if attempt == 2:
                raise RuntimeError(
                    f"Failed to download daily_basic for {trade_date} after 3 attempts"
                ) from e
            print(f"Retrying daily_basic for {trade_date}: {e}")
            time.sleep(1)


def dump_daily_basic(end_date=None, db_port=3306):
    """Incrementally fetch daily_basic factors and append to additional_data.

    Args:
        end_date: YYYYMMDD cutoff (defaults to today Asia/Shanghai).
        db_port: SQL server port (3306 for the shared multi-db server).
    """
    now = datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
    today = now.strftime("%Y%m%d")
    if end_date is None:
        end_date = today
    else:
        end_date = str(end_date)
        if (datetime.datetime.strptime(end_date, "%Y%m%d").strftime("%Y%m%d") != end_date
                or end_date > today):
            raise ValueError("end_date must be YYYYMMDD and cannot be in the future")

    engine = create_engine(
        f"mysql+pymysql://root:@127.0.0.1:{db_port}/additional_data",
        pool_recycle=3600,
    )

    # Determine the starting point: the day after the last stored trade_date,
    # or a configurable historical start if the table is empty.
    latest = latest_stored_date(engine)
    if latest is None:
        # Default historical start: 2000-01-01. Adjust via env if needed.
        start_date = os.environ.get("DAILY_BASIC_START_DATE", "20000101")
    else:
        start_date = latest

    if start_date > end_date:
        print(f"ts_a_stock_daily_basic already covers {latest}; nothing to do.")
        engine.dispose()
        return

    trade_date_df = get_trade_cal(start_date, end_date)
    if trade_date_df.empty:
        print("No trading days in the requested range.")
        engine.dispose()
        return

    dates = sorted(trade_date_df["cal_date"].tolist())
    # Skip the latest stored date itself (already collected).
    if latest is not None and latest in dates:
        dates = [d for d in dates if d != latest]

    if not dates:
        print("All trading days already collected.")
        engine.dispose()
        return

    total = 0
    for trade_date in dates:
        # Same 17:00 cutoff as the price collector: daily_basic is published
        # alongside daily prices, so respect the same closing-data window.
        if trade_date == today and now.hour < 17:
            print(f"Daily basic for {trade_date} is not due until 17:00 Asia/Shanghai")
            break

        print(f"Downloading daily_basic {trade_date}")
        df = fetch_daily_basic(trade_date)
        if df is None or df.empty:
            raise RuntimeError(f"No daily_basic data returned for expected trading day {trade_date}")

        # Convert Tushare ts_code (600519.SH) to Qlib symbol (SH600519) so the
        # export query can JOIN final_a_stock_eod_price.symbol directly.
        df = df.rename(columns=COLUMN_MAPPING)
        df["symbol"] = df["_ts_code"].str.slice(7, 9) + df["_ts_code"].str.slice(0, 6)
        df = df.drop(columns=["_ts_code"])
        # Reorder to match the table schema exactly.
        df = df[["tradedate", "symbol"] + TABLE_FIELDS]

        record_num = df.to_sql(
            "ts_a_stock_daily_basic", engine,
            if_exists="append", index=False,
        )
        total += len(df)
        print(f"{trade_date} Updated: {len(df)} records")
        time.sleep(DAILY_BASIC_INTERVAL)

    engine.dispose()
    print(f"Total records appended: {total}")


if __name__ == "__main__":
    fire.Fire(dump_daily_basic)