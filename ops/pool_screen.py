# -*- coding: utf-8 -*-
"""观察池内「位置60」初筛快照（规则8-B，2026-10-16；2026-10-17 补齐技术指标）。

用途：现行 Top5 是在 scanner 的 30 只候选里排出来的，而实测（25 期）
这 30 只是有偏筛子：未来 5 日 -4.062%，比池等权还低 3.15pp（t=-6.45）；
换成池内 pos60 前 30 只则为 -0.296%（超额 +0.619%）。两者重叠仅 4.8/30。
注意：pos60 前 30 只的事前 5 日动量 +10.62%，比现行候选的 +7.56% 更高 ——
所以差距不是「动量暴露」，而是选错了票。

本脚本零网络请求，全部用 ECS 本地日线，输出观察池 200 只的
pos60 / mom5 / mom3 / r250 / r120 / ddh + 技术指标（供 pipeline 直接取用）。

2026-10-17 修复：此前只输出 pos60 等 6 个字段，补入票的技术字段（距MA20的ATR倍数、
ATR%、KDJ、RSI、收盘位置、量比等）全为空 → 看板显示 dma=0 / J=0 / RSI=0，
「高位飞刀」标记与拥挤度扣分因此失真。现本地日线全套计算。

输出 /opt/stock-automation/scanner/config/pool_screen_latest.json
"""
import csv
import glob
import json
import os
import sys

D = '/opt/stock-automation/scanner/data/history_daily'
POOL_CSV = '/opt/stock-automation/scanner/config/observation_pool.csv'
OUT = '/opt/stock-automation/scanner/config/pool_screen_latest.json'
REGIME_JSON = '/opt/stock-automation/scanner/data/market_regime.json'
LOOKBACK = 260          # 需要 r250，至少读 250+ 个交易日
MIN_BARS = 60


def load_is_bear(trade_date):
    """读取 MA120 牛熊开关；缺失/解析失败/日期不符一律 fail-open 回退熊市 True。"""
    try:
        with open(REGIME_JSON, encoding='utf-8') as f:
            d = json.load(f)
        if str(d.get('trade_date')) != str(trade_date):
            return True, 'date_mismatch'
        if 'bear' not in d or d['bear'] is None:
            return True, 'missing_flag'
        return bool(d['bear']), 'ok'
    except Exception:
        return True, 'read_error'


def load_pool():
    want = {}
    with open(POOL_CSV, encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            c = (r.get('ts_code') or '').strip()
            if c:
                want[c] = (r.get('name') or '').strip()
    return want


def ma(xs, n):
    if len(xs) < n:
        return None
    return sum(xs[-n:]) / float(n)


def atr14(h, l, c, n=14):
    """平均真实波幅（简单平均，与 scanner 口径一致：TR 的 n 日均）。"""
    if len(c) < n + 1:
        return None
    trs = []
    for i in range(len(c) - n, len(c)):
        pc = c[i - 1]
        tr = max(h[i] - l[i], abs(h[i] - pc), abs(l[i] - pc))
        trs.append(tr)
    return sum(trs) / float(len(trs))


def kdj(h, l, c, n=9):
    """KDJ(9,3,3)，K/D 初值 50。返回 (k, d, j)。"""
    if len(c) < n:
        return None, None, None
    k, d = 50.0, 50.0
    for i in range(n - 1, len(c)):
        hh = max(h[i - n + 1:i + 1])
        ll = min(l[i - n + 1:i + 1])
        rsv = 50.0 if hh <= ll else (c[i] - ll) / (hh - ll) * 100.0
        k = (2.0 / 3.0) * k + (1.0 / 3.0) * rsv
        d = (2.0 / 3.0) * d + (1.0 / 3.0) * k
    return k, d, 3.0 * k - 2.0 * d


def rsi14(c, n=14):
    if len(c) < n + 1:
        return None
    ups, dns = [], []
    for i in range(len(c) - n, len(c)):
        ch = c[i] - c[i - 1]
        ups.append(max(ch, 0.0))
        dns.append(max(-ch, 0.0))
    au, ad = sum(ups) / float(n), sum(dns) / float(n)
    if au + ad <= 0:
        return 50.0
    return au / (au + ad) * 100.0


def main():
    want = load_pool()
    files = sorted(glob.glob(D + '/daily_*.csv'))
    if not files:
        print('无日线文件')
        return 1
    files = files[-LOOKBACK:]
    ser = {}
    last_date = ''
    for fp in files:
        with open(fp, encoding='utf-8-sig') as fh:
            for r in csv.DictReader(fh):
                c = r.get('ts_code')
                if c not in want:
                    continue
                try:
                    cl = float(r['close'])
                    hi = float(r['high'])
                    lo = float(r['low'])
                    op = float(r['open'])
                except (TypeError, ValueError, KeyError):
                    continue
                try:
                    vol = float(r.get('vol') or 0)
                    amt = float(r.get('amount') or 0)
                except (TypeError, ValueError):
                    vol, amt = 0.0, 0.0
                d = r.get('trade_date') or ''
                if d > last_date:
                    last_date = d
                ser.setdefault(c, []).append((d, op, hi, lo, cl, vol, amt))
    for c in ser:
        ser[c].sort(key=lambda x: x[0])

    rows = []
    for c, nm in want.items():
        v = ser.get(c) or []
        if len(v) < MIN_BARS:
            continue
        op = [x[1] for x in v]
        hi = [x[2] for x in v]
        lo = [x[3] for x in v]
        cl = [x[4] for x in v]
        vol = [x[5] for x in v]
        amt = [x[6] for x in v]
        last = cl[-1]
        w60 = cl[-60:]
        lo60, hi60 = min(w60), max(w60)
        pos60 = (last - lo60) / (hi60 - lo60) * 100.0 if hi60 > lo60 else None

        atr = atr14(hi, lo, cl)
        m20 = ma(cl, 20)
        dma = ((last - m20) / atr) if (atr and m20 and atr > 0) else None
        kk, dd, jj = kdj(hi, lo, cl)
        rr = rsi14(cl)
        hi20, lo20 = max(hi[-20:]), min(lo[-20:])
        pos20 = (last - lo20) / (hi20 - lo20) * 100.0 if hi20 > lo20 else None
        # vwap：vol 单位为手，amount 单位为元
        vwap = (amt[-1] / (vol[-1] * 100.0)) if (vol[-1] and amt[-1]) else None
        cvw = ((last / vwap - 1) * 100.0) if vwap else None
        vr10 = (vol[-1] / (sum(vol[-11:-1]) / 10.0)) if len(vol) > 11 and sum(vol[-11:-1]) > 0 else None
        ar20 = (amt[-1] / (sum(amt[-20:]) / 20.0)) if sum(amt[-20:]) > 0 else None
        ushadow = ((hi[-1] - max(op[-1], last)) / atr) if (atr and atr > 0) else None

        rows.append({
            'ts_code': c,
            'name': nm,
            'bars': len(cl),
            'close': round(last, 3),
            'pos60': None if pos60 is None else round(pos60, 2),
            'mom5': round((last / cl[-6] - 1) * 100, 2) if len(cl) > 6 else None,
            'mom3': round((last / cl[-4] - 1) * 100, 2) if len(cl) > 4 else None,
            'r250': round((last / cl[0] - 1) * 100, 1) if len(cl) > 2 else None,
            'r120': round((last / cl[-121] - 1) * 100, 1) if len(cl) > 121 else None,
            'ddh': round((1 - last / max(hi[-250:])) * 100, 1),
            # ── 2026-10-17 新增：技术指标（字段名与 scanner 候选一致）──
            'tech': {
                'distance_ma20_atr': None if dma is None else round(dma, 3),
                'atr14_pct': None if not atr else round(atr / last * 100, 2),
                'kdj_j': None if jj is None else round(jj, 1),
                'kdj_k': None if kk is None else round(kk, 1),
                'kdj_d': None if dd is None else round(dd, 1),
                'rsi14': None if rr is None else round(rr, 1),
                'return_1d_pct': round((last / cl[-2] - 1) * 100, 2) if len(cl) > 1 else None,
                'return_5d_pct': round((last / cl[-6] - 1) * 100, 2) if len(cl) > 6 else None,
                'return_20d_pct': round((last / cl[-21] - 1) * 100, 2) if len(cl) > 21 else None,
                'close_location': round((last - lo[-1]) / (hi[-1] - lo[-1]), 3) if hi[-1] > lo[-1] else None,
                'close_vs_vwap_pct': None if cvw is None else round(cvw, 2),
                'volume_ratio_1d_prior_10d': None if vr10 is None else round(vr10, 2),
                'amount_ratio_1d_20d': None if ar20 is None else round(ar20, 2),
                'ma5': None if ma(cl, 5) is None else round(ma(cl, 5), 3),
                'ma10': None if ma(cl, 10) is None else round(ma(cl, 10), 3),
                'ma20': None if m20 is None else round(m20, 3),
                'ma60': None if ma(cl, 60) is None else round(ma(cl, 60), 3),
                'position_20d_pct': None if pos20 is None else round(pos20, 1),
                'drawdown_from_20d_high_pct': round((last / hi20 - 1) * 100, 1) if hi20 else None,
                'upper_shadow_atr': None if ushadow is None else round(ushadow, 2),
                'three_days_no_new_low': bool(min(lo[-3:]) > min(lo[-30:-3])) if len(lo) > 33 else None,
                'breakout_3d': bool(last > max(hi[-21:-1])) if len(hi) > 21 else None,
            },
        })

    # 2026-12-27 上线 Bull-Desc40（复用 MA120 唯一牛熊开关，fail-open 默认回退熊市）：
    # 熊市：pos60 升序前 40 且 <=80；牛市：pos60 降序前 40（取消 <=80 上限）。
    bear, reg_status = load_is_bear(last_date)
    if bear:
        rows.sort(key=lambda r: (r['pos60'] is None, (r['pos60'] or 0)))
        rule_str = 'Bull-Desc40（熊市：pos60 升序越低越好，pipeline 限 <=80）'
    else:
        rows.sort(key=lambda r: (r['pos60'] is None, -(r['pos60'] or 0)))
        rule_str = 'Bull-Desc40（牛市：pos60 降序越高越好，pipeline 取消 <=80 上限）'
    out = {
        'trade_date': last_date,
        'n_pool': len(want),
        'n_scored': len(rows),
        'regime_bear': bear,
        'regime_status': reg_status,
        'rule': rule_str,
        'rows': rows,
    }
    tmp = OUT + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    print('pool_screen: 交易日 %s  池 %d  可算 %d  口径=%s(%s)' % (last_date, len(want), len(rows), 'BEAR·升序' if bear else 'BULL·降序', reg_status))
    for r in rows[:8]:
        t = r['tech']
        print('  %-10s %-8s pos60=%5.1f mom5=%+6.2f r250=%+7.1f dma=%5s atr%%=%5s J=%5s RSI=%5s' %
              (r['ts_code'], r['name'],
               (-1.0 if r['pos60'] is None else r['pos60']),
               r['mom5'] or 0, r['r250'] or 0,
               t['distance_ma20_atr'], t['atr14_pct'], t['kdj_j'], t['rsi14']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
