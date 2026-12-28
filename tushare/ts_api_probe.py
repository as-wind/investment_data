import tushare as ts
import os

TOKEN = os.environ["TUSHARE"]
pro = ts.pro_api(TOKEN)

# 1min / 5min / 15min / 30min / 60min
freq = "5min"
ts_code = "002149.SZ"

# 每日指标 https://tushare.pro/document/2?doc_id=32
# TUSHARE_FIELDS = "ts_code,trade_date,turnover_rate_f,volume_ratio,pe,pb,circ_mv"
# df = pro.daily_basic(trade_date='20100104', fields=TUSHARE_FIELDS)
# print(df.head())

df = pro.daily_basic(trade_date='20010110', fields='ts_code,pe,pb,circ_mv,turnover_rate_f')
print(f"rows={len(df)}, pe_na={df['pe'].isna().sum()}, "
      f"pb_na={df['pb'].isna().sum()}, cmv_na={df['circ_mv'].isna().sum()}")


# 个股资金流向
# https://tushare.pro/document/2?doc_id=170
# df = pro.moneyflow(ts_code='002149.SZ', start_date='20190115', end_date='20190315')
# print(df.head())

# 融资融券每日交易汇总数据
# df = pro.query('margin', trade_date='20190115', exchange_id='SSE')
# print(df.head())

#获取查询月份券商金股
# df = pro.broker_recommend(month='202612')
# print(df)

# 财务利润表
# df = pro.income(ts_code='600000.SH', start_date='20180101', end_date='20180730', fields='ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,basic_eps,diluted_eps')

# 现金流量表
# df = pro.cashflow(ts_code=ts_code, start_date='20240101', end_date='20240530')

# 获取美国短期国债利率数据
# df = pro.us_tbr(start_date='20180101', end_date='20200327')
# print(df)


# ========以下为无权限接口========

# 实时日k线行情
# df = pro.rt_k(ts_code='600000.SH,000001.SZ', fields='ts_code,close,num')
# print(df)

# 分钟k线复权有限：复权参数目前主要对日线生效
# df = ts.pro_bar(
#     ts_code=ts_code,
#     freq="5min",
#     asset="I",
#     start_date="2026-12-25 09:30:00",
#     end_date="2026-12-25 10:00:00"
# )
# print(len(df))
# print(df.head())

# 所有股票最新股本
# df = pro.stk_premarket(trade_date='20240603')
# print(df.head())

# dc个股资金流向
# df = pro.moneyflow_dc(ts_code='002149.SZ', start_date='20240901', end_date='20240913')
# print(df.head())

# 大盘资金流向, 无权限
# df = pro.moneyflow_mkt_dc(start_date='20261220', end_date='20241225')
# print(df.head())

# 历史分钟数据，无权限
# df = pro.stk_mins(
#     ts_code="600000.SH",
#     freq="5min",
#     start_date="2026-12-21 09:30:00",
#     end_date="2026-12-21 15:00:00"
# )
# print("成功，行数：", len(df))
# print(df.head())

# 按股票提取全部因子某一天的数据
# df = pro.factor_value(trade_date='20260812', ts_code='600000.SH')
# print(df)

# 每日筹码分布
# df = pro.cyq_chips(ts_code='600000.SH', start_date='20220101', end_date='20220106')
# print(df)