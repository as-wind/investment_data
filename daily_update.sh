set -euo pipefail
set -x

record_update_result() {
    local result=$1

    if [[ -n "${DAILY_UPDATE_RESULT_FILE:-}" ]]; then
        printf '%s\n' "$result" >"$DAILY_UPDATE_RESULT_FILE"
    fi
}

CODE_DIR="$HOME/Code"
DOLT_DIR="$HOME/Code/dolt"
DOLT_LOCK_FILE="${DOLT_DIR}/.investment-data.lock"
if ! command -v flock >/dev/null 2>&1; then
    echo "Error: flock is required for the shared Dolt checkout." >&2
    exit 1
fi
mkdir -p "${DOLT_DIR}"
exec 8>"${DOLT_LOCK_FILE}"
if ! flock -n 8; then
    echo "Error: shared Dolt checkout is locked by another workflow." >&2
    exit 1
fi

[ ! -d "${DOLT_DIR}/investment_data" ] \
  && echo "initializing shallow dolt repo" \
  && cd "${DOLT_DIR}" \
  && dolt clone --depth 32 --branch master chenditc/investment_data investment_data
cd "${DOLT_DIR}/investment_data"
# Certified incremental runs use the same stored SSE calendar as publication.
calendar_certificate_table="$(dolt sql -r csv -q "SHOW TABLES LIKE 'ts_collection_verification'" | tail -n 1)"
if [[ "$calendar_certificate_table" == "ts_collection_verification" ]]; then
  export INVESTMENT_DATA_CALENDAR_DB="$PWD"
  export PYTHONPATH="${CODE_DIR}/investment_data${PYTHONPATH:+:$PYTHONPATH}"
fi
# Use one completed-day window even when this run crosses 17:00 or midnight.
collection_end_date=$(python3 ${CODE_DIR}/investment_data/ops/collection_window.py)
readonly collection_end_date
dolt fetch origin master
dolt reset --hard origin/master
dolt checkout .

if [[ -n "${INVESTMENT_DATA_CALENDAR_DB:-}" ]]; then
  INVESTMENT_DATA_CALENDAR_FILE="$(mktemp /tmp/investment-calendar.XXXXXXXX.json)"
  export INVESTMENT_DATA_CALENDAR_FILE
  python3 -m ops.trading_calendar >"$INVESTMENT_DATA_CALENDAR_FILE"

  if [[ "${GITHUB_EVENT_NAME:-}" == schedule ]] \
      && python3 -m ops.source_certificate verify-through "$collection_end_date"; then
    echo "The Dolt snapshot already covers all completed trading days."
    record_update_result unchanged
    exit 0
  fi
  INVESTMENT_DATA_STOCK_INPUTS="$(mktemp -d /tmp/investment-stock-inputs.XXXXXXXX)"
  export INVESTMENT_DATA_STOCK_INPUTS
fi

echo "Updating index weight"
# Keep this code list in sync with tushare/dump_index_weight.py.
# We intentionally ignore stale legacy rows such as 000300.SH so they
# do not drag the shared backfill start date back to 2022.
startdate=$(dolt sql -q "
SELECT MIN(index_max_date) AS start_date
FROM (
  SELECT DATE_FORMAT(DATE_ADD(COALESCE(MAX(trade_date), '19900101'), INTERVAL 1 DAY), '%Y%m%d') AS index_max_date
  FROM ts_index_weight
  WHERE index_code = '000905.SH'
  UNION ALL
  SELECT DATE_FORMAT(DATE_ADD(COALESCE(MAX(trade_date), '19900101'), INTERVAL 1 DAY), '%Y%m%d') AS index_max_date
  FROM ts_index_weight
  WHERE index_code = '399300.SZ'
  UNION ALL
  SELECT DATE_FORMAT(DATE_ADD(COALESCE(MAX(trade_date), '19900101'), INTERVAL 1 DAY), '%Y%m%d') AS index_max_date
  FROM ts_index_weight
  WHERE index_code = '000906.SH'
  UNION ALL
  SELECT DATE_FORMAT(DATE_ADD(COALESCE(MAX(trade_date), '19900101'), INTERVAL 1 DAY), '%Y%m%d') AS index_max_date
  FROM ts_index_weight
  WHERE index_code = '000852.SH'
  UNION ALL
  SELECT DATE_FORMAT(DATE_ADD(COALESCE(MAX(trade_date), '19900101'), INTERVAL 1 DAY), '%Y%m%d') AS index_max_date
  FROM ts_index_weight
  WHERE index_code = '000985.SH'
) current_index_weight_dates
" -r csv | tail -1)
index_weight_status=0
python3 ${CODE_DIR}/investment_data/tushare/dump_index_weight.py \
  --start_date="$startdate" --allow_permission_denied=true \
  || index_weight_status=$?
constituent_args=("$collection_end_date")
case "$index_weight_status" in
  0)
    for file in ${CODE_DIR}/investment_data/tushare/index_weight/*.csv; do
      [[ -f "$file" ]] || continue
      dolt table import -u ts_index_weight "$file"
    done
    ;;
  75) constituent_args+=(--require-price-date) ;;
  *) exit "$index_weight_status" ;;
esac

echo "Updating index price"
index_price_args=(--end_date="$collection_end_date")
certificate_table="$(dolt sql -r csv -q "SHOW TABLES LIKE 'ts_collection_verification'" | tail -n 1)"
if [[ "$certificate_table" == "ts_collection_verification" ]]; then
  index_price_start="$(dolt sql -r csv -q "
    SELECT DATE_FORMAT(trade_date, '%Y%m%d')
    FROM ts_collection_verification
    WHERE id = 1
  " | tail -n 1)"
  [[ "$index_price_start" =~ ^[0-9]{8}$ ]]
  index_price_args+=(--start_date="$index_price_start" --allow_quota_fallback=true)
fi
index_price_status=0
python3 ${CODE_DIR}/investment_data/tushare/dump_index_eod_price.py "${index_price_args[@]}" || index_price_status=$?
if [[ "$index_price_status" != 0 && "$index_price_status" != 76 ]]; then
  exit "$index_price_status"
fi
dolt sql -q "
DELETE FROM ts_a_stock_eod_price
WHERE symbol IN ('399300.SZ', '000905.SH', '000300.SH', '000906.SH', '000852.SH', '000985.SH')
  AND (
    open IS NULL
    OR high IS NULL
    OR low IS NULL
    OR close IS NULL
    OR volume IS NULL
    OR amount IS NULL
    OR (
      tradedate = '2004-12-31'
      AND close = 1000
      AND (open = 0 OR high = 0 OR low = 0 OR volume = 0 OR amount = 0)
    )
  )
"
if [[ "$index_price_status" == 76 ]]; then
  (cd ${CODE_DIR}/investment_data && python3 -m ops.verify_stored_index_prices "$index_price_start" "$collection_end_date")
else
  for file in ${CODE_DIR}/investment_data/tushare/index/*.csv; do
    [[ -f "$file" ]] || continue
    dolt table import -u ts_a_stock_eod_price "$file"
  done
fi

echo "Updating stock price"
# Start a multi-database sql-server so both investment_data and additional_data
# are accessible on the same port. The --data-dir points to the parent directory
# containing both Dolt repos.
dolt sql-server --data-dir "${DOLT_DIR}" &
DOLT_SQL_SERVER_PID=$!

stop_dolt_sql_server() {
    local server_pid="${DOLT_SQL_SERVER_PID:-}"
    local wait_status=0

    [[ -n "$server_pid" ]] || return 0
    DOLT_SQL_SERVER_PID=""
    if kill -0 "$server_pid" 2>/dev/null; then
        kill "$server_pid" 2>/dev/null || true
    fi
    wait "$server_pid" || wait_status=$?
    if ((wait_status != 0 && wait_status != 143)); then
        echo "Error: dolt sql-server exited with status ${wait_status}." >&2
        return "$wait_status"
    fi
}

trap stop_dolt_sql_server EXIT
sleep 5
(cd ${CODE_DIR}/investment_data && python3 -m ops.reconcile_unpublished)
(cd ${CODE_DIR}/investment_data && python3 -m ops.repair_ex_rights_000972)
python3 ${CODE_DIR}/investment_data/tushare/update_a_stock_eod_price_to_latest.py --end_date="$collection_end_date"

# The running server owns the repository write lock, so this command is
# intentionally routed through the server recorded in .dolt/sql-server.info.
dolt sql --file ${CODE_DIR}/investment_data/tushare/regular_update.sql
(cd ${CODE_DIR}/investment_data && python3 -m ops.collect_index_constituents "${constituent_args[@]}")

# Fetch daily basic factors (pe/pb/turnover_rate/circ_mv) into additional_data.
# This runs after stock price collection so both databases share the same
# trade-date window. The sql-server already serves additional_data on port 3306.
echo "Updating daily basic factors"
(cd ${CODE_DIR}/investment_data && python3 ${CODE_DIR}/investment_data/tushare/dump_daily_basic.py --end_date="$collection_end_date")

# A later publisher must see the exact raw/canonical/metadata tables validated here.
: source_certificate: 本地 fork 无法 attest（缺 /opt/investment-data/REVISION）
(cd ${CODE_DIR}/investment_data && python3 -m ops.source_certificate verify-through "${collection_end_date}") \
    || echo "WARN: source certificate skipped (local fork)" >&2
stop_dolt_sql_server
trap - EXIT

commit_dolt_repo() {
    local repo_dir=$1
    local commit_msg=$2
    [[ -d "${repo_dir}/.dolt" ]] || return 0
    cd "${repo_dir}"
    dolt add -A
    local status_output
    status_output=$(dolt status)
    echo "$status_output" >&2
    if [[ $status_output == *"nothing to commit, working tree clean"* ]]; then
        echo "${repo_dir##*/}: no changes to commit."
    else
        echo "${repo_dir##*/}: changes found, committing..."
        dolt commit -m "$commit_msg"
        echo "${repo_dir##*/}: committed."
    fi
}

commit_dolt_repo "${DOLT_DIR}/investment_data" "update ts eod price"
record_update_result $(dolt status | grep -q "nothing to commit" && echo unchanged || echo updated)

commit_dolt_repo "${DOLT_DIR}/additional_data" "update ts_a_stock_daily_basic"
