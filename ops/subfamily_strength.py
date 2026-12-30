"""
细分族强度（subfamily strength）计算。

输出 config/subfamily_strength_latest.json，供：
  1) market_scan.py 作为「细分族加分 sf_boost（0-15）」参与全市场腿打分
  2) pipeline.py 写入 market.json
  3) render_dashboard.py 展示「细分族强度榜」

口径（2026-12-25 用户裁决，替换原等权口径）：
  细分族收益 = 族内成员【流通市值加权】指数收益
             = Σ(流通股本_i × close_t,i) / Σ(流通股本_i × close_{t-k},i) - 1
             其中 流通股本_i = 当日 circ_mv_i / close_t,i
             与东方财富板块指数同口径（流通市值加权）。
  同时保留等权收益 ret*_ew 供对照，不参与打分。

  族内上涨占比 up_share = 当日 pct_chg > 0 的成员占比（%）。
  上涨档位 up_tier：>75% 多数上涨；<25% 少数上涨；其余 涨跌分化（2026-12-25 用户裁决）。
  象限 quadrant = 加权涨跌 × 上涨档位。
  领涨方 lead：加权与等权符号相反时，标出是权重股还是小盘股在带动。

  涨停：主板(60/00) pct_chg>=9.5；创业板/科创板(30/68) >=19.5

  sf_boost 用的 pct/rank 改为按【加权 ret5】排名（2026-12-25 用户裁决）。
"""
import glob
import json
import os

import numpy as np
import pandas as pd

SCAN = '/opt/stock-automation/scanner'
HIST = SCAN + '/data/history_daily'
_SSOT_SUB = '/opt/ashare-pick5/theme/subfamily_map.json'
_REL_SUB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'theme', 'subfamily_map.json')
SUB_JSON = (_SSOT_SUB if os.path.isfile(_SSOT_SUB)
            else (_REL_SUB if os.path.isfile(_REL_SUB)
                  else SCAN + '/config/subfamily_map.json'))
DIR_JSON = SCAN + '/config/direction_map.json'
OUT_JSON = SCAN + '/config/subfamily_strength_latest.json'
TOKEN = '/opt/bt/.token'
LOOKBACK = 60

UP_MAJORITY = 75.0   # >75% 判「多数上涨」
UP_MINORITY = 25.0   # <25% 判「少数上涨」


def load_circ_mv(target):
    """当日流通市值（万元）。本地缓存优先，缺失则 tushare daily_basic 抓取。"""
    cache = SCAN + '/data/v2/circ_mv_%s.csv' % target
    if os.path.isfile(cache):
        d = pd.read_csv(cache, dtype={'ts_code': str})
        if len(d) >= 5000 and d['ts_code'].is_unique:
            return d.set_index('ts_code')['circ_mv'].astype(float)
    import tushare as ts
    pro = ts.pro_api(open(TOKEN).read().strip())
    b = pro.daily_basic(trade_date=target, fields='ts_code,circ_mv')
    if b is None or b.empty:
        raise RuntimeError('daily_basic circ_mv 返回空: %s' % target)
    b = b.drop_duplicates('ts_code')[['ts_code', 'circ_mv']]
    b.to_csv(cache, index=False)
    return b.set_index('ts_code')['circ_mv'].astype(float)


def main():
    files = sorted(glob.glob(HIST + '/daily_*.csv'))[-LOOKBACK:]
    dates = [os.path.basename(f).replace('daily_', '').replace('.csv', '') for f in files]
    P, C = {}, {}
    for f, dt in zip(files, dates):
        d = pd.read_csv(f, dtype={'ts_code': str}, low_memory=False).drop_duplicates('ts_code').set_index('ts_code')
        P[dt] = d['pct_chg'].astype(float)
        C[dt] = d['close'].astype(float)
    Pm = pd.DataFrame(P).T.sort_index()
    Cm = pd.DataFrame(C).T.sort_index()
    idx = list(Pm.index)
    last = idx[-1]

    cols = Pm.columns
    main_board = np.array([c[:2] in ('60', '00') for c in cols])
    thr = np.where(main_board, 9.5, 19.5)
    LU = pd.DataFrame(Pm.values >= thr[None, :], index=Pm.index, columns=cols)

    # 流通股本（股）= 当日流通市值 / 当日收盘价；用于流通市值加权
    circ = load_circ_mv(last)
    close_last = Cm.loc[last]
    shares = (circ / close_last).replace([np.inf, -np.inf], np.nan)

    sub = json.load(open(SUB_JSON, encoding='utf-8'))
    subs = sub['subfamilies']

    def _valid(cs, k):
        cs = [c for c in cs if c in Cm.columns]
        if not cs or len(idx) <= k:
            return None, None, None
        a = Cm.loc[idx[-1 - k], cs].values
        b = Cm.loc[idx[-1], cs].values
        sh = shares.reindex(cs).values
        ok = np.isfinite(a) & np.isfinite(b) & (a > 0)
        return cs, (a, b, sh), ok

    def ew_ret(cs, k, min_ok=3):
        cs, pair, ok = _valid(cs, k)
        if cs is None or ok.sum() < min_ok:
            return None
        a, b, _ = pair
        return float(np.mean((b[ok] / a[ok] - 1.0) * 100.0))

    def cw_ret(cs, k):
        """流通市值加权指数收益（东财板块指数同口径）。"""
        cs, pair, ok = _valid(cs, k)
        if cs is None:
            return None
        a, b, sh = pair
        ok = ok & np.isfinite(sh) & (sh > 0)
        if ok.sum() < 3:
            return None
        num = float((sh[ok] * b[ok]).sum())
        den = float((sh[ok] * a[ok]).sum())
        if den <= 0:
            return None
        return float((num / den - 1.0) * 100.0)

    rows = []
    for s in subs:
        cs = [c for c in s['stocks'] if c in Cm.columns]
        if not cs:
            continue
        p_today = Pm.loc[last, cs].dropna()
        up_share = round(float((p_today > 0).mean() * 100) if len(p_today) else 0, 1)

        r1_raw = cw_ret(cs, 1)
        r1 = r1_raw if r1_raw is not None else 0.0
        e1 = ew_ret(cs, 1) or 0.0

        # 权重组 / 小盘组：按当日流通市值中位数切半，各取等权当日收益
        mv = circ.reindex(cs)
        med = float(mv.median()) if mv.notna().any() else np.nan
        big_cs = [c for c in cs if np.isfinite(mv.get(c, np.nan)) and mv[c] >= med]
        small_cs = [c for c in cs if np.isfinite(mv.get(c, np.nan)) and mv[c] < med]
        big1 = ew_ret(big_cs, 1, min_ok=1) if big_cs else None
        small1 = ew_ret(small_cs, 1, min_ok=1) if small_cs else None

        if up_share > UP_MAJORITY:
            up_tier = '多数上涨'
        elif up_share < UP_MINORITY:
            up_tier = '少数上涨'
        else:
            up_tier = '涨跌分化'

        if r1_raw is None:
            w_dir = '数据不足'
        elif r1 > 0:
            w_dir = '加权涨'
        elif r1 < 0:
            w_dir = '加权跌'
        else:
            w_dir = '加权平'

        # 领涨方：权重组 / 小盘组 各自方向（2026-12-25 用户四象限描述）
        def _d(v):
            if v is None or not np.isfinite(v):
                return 'NA'
            return '涨' if v > 0 else ('跌' if v < 0 else '平')
        lead = '权重%s·小盘%s' % (_d(big1), _d(small1))

        r5_raw = cw_ret(cs, 5)
        r10_raw = cw_ret(cs, 10)
        r20_raw = cw_ret(cs, 20)
        e5_raw = ew_ret(cs, 5)
        e10_raw = ew_ret(cs, 10)
        e20_raw = ew_ret(cs, 20)

        rows.append({
            'sub': s['sub'],
            'family': s['family'],
            'direction': s['direction'],
            'n_members': len(cs),
            'insufficient': (r5_raw is None),
            'ret1': None if r1_raw is None else round(r1_raw, 2),
            'ret5': None if r5_raw is None else round(r5_raw, 2),
            'ret10': None if r10_raw is None else round(r10_raw, 2),
            'ret20': None if r20_raw is None else round(r20_raw, 2),
            'ret1_ew': round(e1, 2),
            'ret5_ew': None if e5_raw is None else round(e5_raw, 2),
            'ret10_ew': None if e10_raw is None else round(e10_raw, 2),
            'ret20_ew': None if e20_raw is None else round(e20_raw, 2),
            'up_share': up_share,
            'up_tier': up_tier,
            'quadrant': '%s·%s' % (w_dir, up_tier),
            'big_ret1': None if big1 is None else round(big1, 2),
            'small_ret1': None if small1 is None else round(small1, 2),
            'weight_split': lead,
            'lu5': int(LU.loc[idx[-5:], cs].values.sum()),
        })

    # 按【加权】5 日收益排名 → 分位（0~1），用于 sf_boost；有效成员 <3 的族不参与排名（避免假 0.00% 干扰分位）
    ranked = [r for r in rows if r['ret5'] is not None]
    unranked = [r for r in rows if r['ret5'] is None]
    ranked.sort(key=lambda r: -r['ret5'])
    N_ranked = len(ranked)
    for i, r in enumerate(ranked):
        r['rank'] = i + 1
        r['pct'] = round(1.0 - i / max(N_ranked - 1, 1), 4)   # 最强=1.0，最弱=0.0
    for r in unranked:
        r['rank'] = None
        r['pct'] = None
    rows = ranked + unranked
    N = len(rows)

    # 个股 → 所属细分族（成员不足的族按中性 sub_pct=0.5 赋分，对齐 SF_NEUTRAL 7.5/15）
    stocks_by_key = {(x['family'], x['sub']): x['stocks'] for x in subs}
    stock_sf = {}
    for r in rows:
        for c in stocks_by_key[(r['family'], r['sub'])]:
            if r['pct'] is not None:
                stock_sf[c] = {'sub': r['sub'], 'family': r['family'], 'direction': r['direction'],
                               'sub_ret5': r['ret5'], 'sub_pct': r['pct'], 'sub_rank': r['rank'],
                               'sub_up_share': r['up_share'], 'sub_quadrant': r['quadrant'],
                               'sub_weight_split': r['weight_split']}
            else:
                stock_sf[c] = {'sub': r['sub'], 'family': r['family'], 'direction': r['direction'],
                               'sub_ret5': None, 'sub_pct': 0.5, 'sub_rank': None,
                               'sub_insufficient': True,
                               'sub_up_share': r['up_share'], 'sub_quadrant': r['quadrant'],
                               'sub_weight_split': r['weight_split']}

    def _mkt(weighted):
        """全市场 5 日收益。等权=个股收益均值；加权=Σ(股本×close_t)/Σ(股本×close_{t-5})-1。"""
        if weighted:
            a = Cm.loc[idx[-6]]
            b = Cm.loc[last]
            sh = shares.reindex(Cm.columns)
            ok = (np.isfinite(a) & np.isfinite(b) & (a > 0)
                  & np.isfinite(sh) & (sh > 0))
            if ok.sum() < 3:
                return 0.0
            num = float((sh[ok] * b[ok]).sum())
            den = float((sh[ok] * a[ok]).sum())
            return round((num / den - 1.0) * 100.0, 2) if den > 0 else 0.0
        vals = []
        for c in Cm.columns:
            a = Cm.loc[idx[-6], c]
            b = Cm.loc[last, c]
            if np.isfinite(a) and np.isfinite(b) and a > 0:
                vals.append((b / a - 1.0) * 100.0)
        return round(float(np.mean(vals)), 2) if vals else 0.0

    out = {
        'trade_date': last,
        'n_subfamilies': N,
        'n_ranked': N_ranked,
        'n_unranked': len(unranked),
        'weighting': 'circ_mv',
        'market_ew_ret_5d': _mkt(False),
        'market_cw_ret_5d': _mkt(True),
        'up_tier_thresholds': {'majority': UP_MAJORITY, 'minority': UP_MINORITY},
        'subfamilies': rows,
        'stock_to_subfamily': stock_sf,
    }
    json.dump(out, open(OUT_JSON, 'w', encoding='utf-8'), ensure_ascii=False)

    print('交易日 %s | 细分族 %d 个（有效排名 %d / 成员不足 %d）| 全市场等权5日 %.2f%% | 流通市值加权5日 %.2f%%'
          % (last, N, N_ranked, len(unranked), out['market_ew_ret_5d'], out['market_cw_ret_5d']))
    print('\n=== 细分族 5 日强度 TOP15（流通市值加权）===')
    for r in ranked[:15]:
        ew_s = 'NA' if r['ret5_ew'] is None else ('%+6.2f' % r['ret5_ew'])
        print('  %-14s %-6s %-6s %3d只  r5=%+6.2f  r5等权=%s  上涨%5.1f%%  %s  %s'
              % (r['sub'], r['family'], r['direction'], r['n_members'], r['ret5'], ew_s,
                 r['up_share'], r['quadrant'], r['weight_split']))
    print('\n=== 最弱 10 族 ===')
    for r in ranked[-10:]:
        print('  %-14s %-6s %3d只  r5=%+6.2f  %s' % (r['sub'], r['family'], r['n_members'], r['ret5'], r['quadrant']))
    print('\n=== 象限分布 ===')
    from collections import Counter
    for k, v in sorted(Counter(r['quadrant'] for r in rows).items(), key=lambda x: -x[1]):
        print('  %-16s %d 族' % (k, v))
    print('\n已保存', OUT_JSON)


if __name__ == '__main__':
    main()
