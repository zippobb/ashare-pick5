# -*- coding: utf-8 -*-
"""熊市规则所需的两份 side-car 快照（2026-12-15 新增，用户授权上线 B1∪B2 + 牛熊开关）。

产出 1：`scanner/data/market_regime.json`
    中证1000（000852.SH）收盘与 MA120，bear = close < ma120。（2026-12-15 用户指令：MA60 → MA120）
产出 2：`scanner/data/bear_features.json`
    每个代码在目标日的：pos20（近20日位置%）、r1/pr1/pr2（当日/前1/前2日 pct_chg）、
    p_us（前一交易日 upper_shadow_atr）、j / j_prev（当日 / 前一交易日 KDJ 的 J 值）。

2026-12-15 修正：J 值原计划取 `stock_key10_v2_scoring` 的 kdj_j_prev，但线上候选实际来自
`pool_screen_latest.json` 的 tech 字段，**不含 kdj_j_prev** → J 斜率恒为 None → B1/B2 永不触发。
改为在本脚本内按同一口径自算 J 与前一日 J。

口径与 scanner/stock_key10_v2_scoring.py 保持一致：
  position_20d_pct = (close - low20) / (high20 - low20) * 100，high20/low20 为含当日的 20 日 rolling max/min
  upper_shadow_atr = (high - max(open, close)) / TR14，TR14 = true_range.rolling(14).mean()
价格一律用复权价：按 pct_chg 链式还原（铁律 4.2），不用原始 O/H/L。

跑法：/opt/stock-automation/scanner/venv/bin/python -B /opt/stock-automation/ops/bear_regime.py [YYYYMMDD]
不传日期则取 history_daily 最新交易日。
"""
import glob
import json
import os
import sys

import numpy as np
import pandas as pd

HIST = '/opt/stock-automation/scanner/data/history_daily'
OUT_REGIME = '/opt/stock-automation/scanner/data/market_regime.json'
OUT_FEAT = '/opt/stock-automation/scanner/data/bear_features.json'
OUT_LHB_INST = '/opt/stock-automation/scanner/data/lhb_inst_latest.json'
LHB_CACHE_DIR = '/opt/stock-automation/scanner/data/v2'
LHB_WIN_DAYS = 3
INDEX_CSV = '/opt/stock-automation/scanner/data/index_csi1000.csv'
TOKEN = '/opt/bt/.token'
NEED_DAYS = 30          # 20 日窗口 + 14 日 ATR + 2 日 lag，留余量
INDEX_NEED = 130        # MA120 所需


def latest_date():
    files = sorted(glob.glob(HIST + '/daily_*.csv'))
    return os.path.basename(files[-1])[6:14]


def build_regime(target):
    """中证1000 收盘 vs MA120（2026-12-15 用户指令，原 MA60）。指数日线本地缓存 + 增量补齐。"""
    import tushare as ts
    pro = ts.pro_api(open(TOKEN).read().strip())
    old = pd.DataFrame()
    if os.path.exists(INDEX_CSV):
        old = pd.read_csv(INDEX_CSV, dtype={'trade_date': str})
    have = set(old['trade_date'].unique()) if not old.empty else set()
    if target not in have:
        df = pro.index_daily(ts_code='000852.SH', start_date='20180101', end_date=target)
        if df is None or df.empty:
            raise RuntimeError('index_daily 返回空')
        df = df[['trade_date', 'close']].copy()
        df['trade_date'] = df['trade_date'].astype(str)
        old = pd.concat([old, df], ignore_index=True)
    ix = (old.drop_duplicates('trade_date')
          .sort_values('trade_date')
          .reset_index(drop=True))
    ix.to_csv(INDEX_CSV, index=False)
    ix['ma120'] = ix['close'].rolling(120, min_periods=120).mean()
    row = ix[ix['trade_date'] == target]
    if row.empty:
        raise RuntimeError('指数缓存无 %s' % target)
    r = row.iloc[-1]
    regime = {
        'trade_date': str(target),
        'index': '000852.SH',
        'close': round(float(r['close']), 4),
        'ma120': None if pd.isna(r['ma120']) else round(float(r['ma120']), 4),
        'bear': bool(pd.notna(r['ma120']) and float(r['close']) < float(r['ma120'])),
    }
    try:
        _sent = build_sentiment(target)
        if _sent is not None:
            regime['sentiment'] = _sent
    except Exception:
        pass
    with open(OUT_REGIME, 'w', encoding='utf-8') as f:
        json.dump(regime, f, ensure_ascii=False, indent=2)
    return regime



def build_sentiment(target):
    """非 ST 涨跌停家数 + 5日情绪比 + 昨涨停今溢价（实验 3A，纯展示、fail-open，守 B1/M3）。"""
    try:
        files = sorted(glob.glob(HIST + '/daily_*.csv'))
        files = [f for f in files if os.path.basename(f)[6:14] <= str(target)][-15:]
        if not files:
            return None
        st_set = set()
        st_path = '/opt/stock-automation/scanner/data/st_list.json'
        if os.path.exists(st_path):
            try:
                _st = json.load(open(st_path, encoding='utf-8'))
                if isinstance(_st, list):
                    st_set = {str(x).strip() for x in _st}
                elif isinstance(_st, dict):
                    st_set = {str(x).strip() for x in (_st.get('codes') or _st.get('rows') or _st.keys())}
            except Exception:
                pass
        frames = []
        for f in files:
            dt = os.path.basename(f)[6:14]
            d = pd.read_csv(f, dtype={'ts_code': str}, low_memory=False)
            if 'ts_code' not in d.columns or 'pct_chg' not in d.columns:
                continue
            cols = ['ts_code', 'pct_chg'] + (['name'] if 'name' in d.columns else [])
            d = d[cols].drop_duplicates('ts_code').copy()
            d['trade_date'] = dt
            frames.append(d)
        if not frames:
            return None
        df = pd.concat(frames, ignore_index=True)
        df['ts_code'] = df['ts_code'].astype(str).str.strip()
        df['pct_chg'] = pd.to_numeric(df['pct_chg'], errors='coerce')
        df = df[df['ts_code'].str.endswith(('.SH', '.SZ'))]
        df = df[df['ts_code'].str[:2].isin(['60', '00', '30', '68'])]
        if st_set:
            df = df[~df['ts_code'].isin(st_set)]
        if 'name' in df.columns:
            nm = df['name'].fillna('').astype(str).str.upper()
            df = df[~(nm.str.contains('ST', regex=False) | nm.str.contains('退', regex=False))]
        df = df[df['pct_chg'].notna() & (df['pct_chg'].abs() <= 22.0)]
        dates = sorted(df['trade_date'].unique())
        if not dates or str(target) not in dates:
            return None
        # 若窗口足够长，剔除最近 5 日内首次出现的无涨跌幅次新股（M3）
        if len(dates) >= 10:
            first_seen = df.groupby('ts_code')['trade_date'].min()
            new_cutoff = dates[-5]
            new_codes = set(first_seen[first_seen >= new_cutoff].index)
            if new_codes:
                df = df[~df['ts_code'].isin(new_codes)]
        by_dt = {}
        lu_codes_by_dt = {}
        for dt in dates:
            g = df[df['trade_date'] == dt]
            if g.empty:
                continue
            is_main = g['ts_code'].str[:2].isin(['60', '00'])
            thr = np.where(is_main, 9.5, 19.5)
            pct = g['pct_chg'].values
            lu_mask = pct >= thr
            ld_mask = pct <= -thr
            lu = int(lu_mask.sum())
            ld = int(ld_mask.sum())
            by_dt[dt] = {'lu': lu, 'ld': ld, 'sent_ratio': (lu - ld) / (lu + ld + 1.0)}
            lu_codes_by_dt[dt] = set(g.loc[lu_mask, 'ts_code'].tolist())
        td = str(target)
        if td not in by_dt:
            return None
        valid_dates = [dt for dt in dates if dt in by_dt]
        pos = valid_dates.index(td)
        w5 = valid_dates[max(0, pos - 4):pos + 1]
        sent5 = float(np.mean([by_dt[d]['sent_ratio'] for d in w5])) if w5 else None
        prev_prem, prev_n = None, 0
        if pos >= 1:
            prev_dt = valid_dates[pos - 1]
            plu = lu_codes_by_dt.get(prev_dt) or set()
            if plu:
                g_td = df[(df['trade_date'] == td) & (df['ts_code'].isin(plu))]
                prev_n = int(len(g_td))
                if prev_n > 0:
                    prev_prem = round(float(g_td['pct_chg'].mean()), 2)
        return {
            'trade_date': td,
            'lu': by_dt[td]['lu'],
            'ld': by_dt[td]['ld'],
            'sent_ratio': round(by_dt[td]['sent_ratio'], 4),
            'sent_ratio_5d': None if sent5 is None else round(sent5, 4),
            'prev_lu_prem': prev_prem,
            'prev_lu_n': prev_n,
        }
    except Exception:
        return None


def build_features(target):
    files = sorted(glob.glob(HIST + '/daily_*.csv'))
    files = [f for f in files if os.path.basename(f)[6:14] <= target][-NEED_DAYS:]
    frames = []
    for f in files:
        d = pd.read_csv(f, dtype={'ts_code': str, 'trade_date': str})
        frames.append(d[['ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'pct_chg']])
    df = pd.concat(frames, ignore_index=True)
    df = df.drop_duplicates(['ts_code', 'trade_date']).sort_values(['ts_code', 'trade_date'])

    out = {}
    for code, g in df.groupby('ts_code', sort=False):
        g = g.reset_index(drop=True)
        if len(g) < 22 or g['trade_date'].iloc[-1] != target:
            continue
        r = pd.to_numeric(g['pct_chg'], errors='coerce') / 100.0
        if r.isna().any():
            continue
        # 链式复权：以首日为基点，按 pct_chg 还原复权价（铁律 4.2）
        adj = (1.0 + r).cumprod()
        base = pd.to_numeric(g['close'], errors='coerce').iloc[0]
        k = adj / adj.iloc[0]
        close = base * k
        ratio = close / pd.to_numeric(g['close'], errors='coerce')
        high = pd.to_numeric(g['high'], errors='coerce') * ratio
        low = pd.to_numeric(g['low'], errors='coerce') * ratio
        open_ = pd.to_numeric(g['open'], errors='coerce') * ratio
        prior_close = close.shift(1)
        tr = pd.concat([(high - low).abs(), (high - prior_close).abs(),
                        (low - prior_close).abs()], axis=1).max(axis=1)
        atr14 = tr.rolling(14, min_periods=14).mean().replace(0, np.nan)
        us = (high - np.maximum(open_, close)) / atr14
        # KDJ（口径对齐 scanner/stock_key10_v2_scoring.kdj_snapshot）：
        #   RSV = (C - LLV(L,9)) / (HHV(H,9) - LLV(L,9)) * 100，窗口为 0 时取 50；
        #   K = 2/3*K_prev + 1/3*RSV，D = 2/3*D_prev + 1/3*K，J = 3K - 2D；首值 K=D=50。
        # 铁律 4.1：LLV 取 L、HHV 取 H；铁律 4.2：价格用上面的复权序列。
        _wh = high.rolling(9, min_periods=9).max()
        _wl = low.rolling(9, min_periods=9).min()
        _den = _wh - _wl
        _valid = _wh.notna() & _wl.notna() & close.notna()
        _rsv = pd.Series(np.nan, index=close.index, dtype='float64')
        _flat = _valid & _den.eq(0)
        _norm = _valid & _den.ne(0)
        _rsv.loc[_flat] = 50.0
        _rsv.loc[_norm] = (close.loc[_norm] - _wl.loc[_norm]) / _den.loc[_norm] * 100.0
        _n = len(close)
        _k = np.full(_n, np.nan)
        _d = np.full(_n, np.nan)
        _j = np.full(_n, np.nan)
        _prev_ok = None
        for _i in range(_n):
            if not bool(_valid.iloc[_i]) or not np.isfinite(float(_rsv.iloc[_i])):
                _prev_ok = None
                continue
            if _prev_ok != _i - 1:
                _kv = _dv = 50.0
            else:
                _kv = (2.0 / 3.0) * _k[_i - 1] + (1.0 / 3.0) * float(_rsv.iloc[_i])
                _dv = (2.0 / 3.0) * _d[_i - 1] + (1.0 / 3.0) * _kv
            _k[_i], _d[_i], _j[_i] = _kv, _dv, 3.0 * _kv - 2.0 * _dv
            _prev_ok = _i
        high20 = high.rolling(20, min_periods=20).max()
        low20 = low.rolling(20, min_periods=20).min()
        span = (high20 - low20).iloc[-1]
        pos20 = (close.iloc[-1] - low20.iloc[-1]) / span * 100 if pd.notna(span) and span > 0 else None
        rr = pd.to_numeric(g['pct_chg'], errors='coerce')
        rec = {
            'pos20': None if pos20 is None or pd.isna(pos20) else round(float(pos20), 2),
            'r1': round(float(rr.iloc[-1]), 4),
            'pr1': round(float(rr.iloc[-2]), 4),
            'pr2': round(float(rr.iloc[-3]), 4),
            'p_us': None if pd.isna(us.iloc[-2]) else round(float(us.iloc[-2]), 4),
            'j': None if np.isnan(_j[-1]) else round(float(_j[-1]), 2),
            'j_prev': None if np.isnan(_j[-2]) else round(float(_j[-2]), 2),
        }
        out[code] = rec
    payload = {'trade_date': str(target), 'n': len(out), 'rows': out}
    with open(OUT_FEAT, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    return payload


def aggregate_lhb_inst(frames_by_dt, target, window_dates):
    """汇总近 N 个交易日龙虎榜「机构专用」席位净买卖（Phase 3B 口径：单日理由优先 + 去重双边）。

    frames_by_dt: {YYYYMMDD: DataFrame}；window_dates: 升序窗口交易日列表（<= target）。
    返回纯展示快照 dict（单位：net_buy 原始元 -> net_wan 万元）。
    """
    win = [str(d) for d in (window_dates or [])]
    win_set = set(win)
    totals = {}
    days_map = {}
    for dt in win:
        df = (frames_by_dt or {}).get(dt)
        if df is None or getattr(df, 'empty', True):
            continue
        if 'ts_code' not in df.columns or 'exalter' not in df.columns:
            continue
        g = df.copy()
        g['ts_code'] = g['ts_code'].fillna('').astype(str).str.strip()
        g['exalter'] = g['exalter'].fillna('').astype(str)
        g['reason'] = g['reason'].fillna('').astype(str).str.strip() if 'reason' in g.columns else ''
        buy = pd.to_numeric(g['buy'], errors='coerce').fillna(0.0) if 'buy' in g.columns else pd.Series(0.0, index=g.index)
        sell = pd.to_numeric(g['sell'], errors='coerce').fillna(0.0) if 'sell' in g.columns else pd.Series(0.0, index=g.index)
        diff = buy - sell
        if 'net_buy' in g.columns:
            nb = pd.to_numeric(g['net_buy'], errors='coerce')
            net_buy = diff if nb.isna().all() else nb.fillna(diff)
        else:
            net_buy = diff
        g['_buy'] = buy.round(2)
        g['_sell'] = sell.round(2)
        g['_net'] = net_buy.fillna(0.0)
        g['_net_r'] = g['_net'].round(2)
        g = g[g['ts_code'] != '']
        if g.empty:
            continue
        for code, grp in g.groupby('ts_code', sort=False):
            reasons = sorted(set(grp['reason'].tolist()))
            non_cont = [r for r in reasons if '连续' not in r]
            chosen = non_cont[0] if non_cont else reasons[0]
            sub = grp[grp['reason'] == chosen]
            sub = sub[sub['exalter'].str.contains('机构专用', regex=False)]
            if sub.empty:
                continue
            sub = sub.drop_duplicates(subset=['exalter', '_buy', '_sell', '_net_r'])
            day_net = float(sub['_net'].sum())
            totals[code] = totals.get(code, 0.0) + day_net
            days_map.setdefault(code, set()).add(dt)
    rows = {}
    for code, net_yuan in sorted(totals.items()):
        ds = sorted(days_map.get(code, set()))
        if not ds or not set(ds).issubset(win_set):
            continue
        if net_yuan < 0:
            status = 'sell'
        elif net_yuan > 0:
            status = 'buy'
        else:
            status = 'flat'
        rows[code] = {
            'status': status,
            'net_wan': round(net_yuan / 1e4, 1),
            'days': ds,
            'n_days': len(ds),
        }
    return {
        'trade_date': str(target),
        'window_dates': win,
        'n_stocks': len(rows),
        'n_sell': sum(1 for v in rows.values() if v['status'] == 'sell'),
        'rows': rows,
    }


def build_lhb_inst(target):
    """拉取/缓存近 3 个交易日 tushare top_inst，产出 B6 纯展示机构净卖快照。"""
    target_s = str(target)
    files = sorted(glob.glob(HIST + '/daily_*.csv'))
    dates = [os.path.basename(f)[6:14] for f in files if os.path.basename(f)[6:14] <= target_s]
    if target_s not in dates:
        dates.append(target_s)
        dates.sort()
    window_dates = dates[-LHB_WIN_DAYS:]
    os.makedirs(LHB_CACHE_DIR, exist_ok=True)
    pro = None
    frames_by_dt = {}
    for dt in window_dates:
        cache = os.path.join(LHB_CACHE_DIR, 'top_inst_%s.csv' % dt)
        if os.path.exists(cache):
            try:
                frames_by_dt[dt] = pd.read_csv(cache, dtype={'ts_code': str})
            except Exception:
                frames_by_dt[dt] = pd.DataFrame()
            continue
        if pro is None:
            import tushare as ts
            pro = ts.pro_api(open(TOKEN).read().strip())
        df = pro.top_inst(trade_date=dt)
        if df is None:
            df = pd.DataFrame()
        frames_by_dt[dt] = df
        # 当日返回空时不落缓存，方便重跑补抓；历史日允许缓存空表避免重复请求
        if (not df.empty) or (dt < target_s):
            df.to_csv(cache, index=False)
    payload = aggregate_lhb_inst(frames_by_dt, target_s, window_dates)
    with open(OUT_LHB_INST, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    return payload


def main():
    target = sys.argv[1] if len(sys.argv) > 1 else latest_date()
    regime = build_regime(target)
    print('regime: %s' % json.dumps(regime, ensure_ascii=False))
    feat = build_features(target)
    print('features: %s  %d 只' % (feat['trade_date'], feat['n']))
    try:
        lhb = build_lhb_inst(target)
        print('lhb_inst: %s  %d 只（净卖 %d）' % (lhb['trade_date'], lhb['n_stocks'], lhb['n_sell']))
    except Exception as e:
        print('lhb_inst 跳过（fail-open）: %s' % e)


if __name__ == '__main__':
    main()
