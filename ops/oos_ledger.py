# -*- coding: utf-8 -*-
"""方向 4：自动化真样本外（OOS）实盘追踪台账生成器（纯标准库，零 pandas/numpy 依赖）。

口径严格对齐 M1–M8 与 B1–B6：
- 买入：信号日 T 收盘后产生 Top5，T+1 开盘直买（剔除一字涨停与停牌）。
- 卖出：T+2 / T+3 / T+5 当日成交额加权均价 VWAP（tushare 千元/手 -> 元/股，越界回退 close）。
- 复权：按 pct_chg 链式净值计算复权因子（不扣交易成本，禁止前向填充缺值）。
- 基准：同日观察池等权（同口径 T+1 Open -> T+k VWAP）与中证 1000 收盘对收盘（csi1000_c2c）。
- 隔离：`trade_date >= start_date`（默认 20261227）归入 `hybrid_oos`，全量归档归入 `archive_all`。
"""
import argparse
import csv
import glob
import json
import math
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_HIST_DIR = '/opt/stock-automation/scanner/data/history_daily'
DEFAULT_CSI1000_CSV = '/opt/stock-automation/scanner/data/index_csi1000.csv'
ECS_DAILY_DIR = '/opt/ashare-pick5/results_repo/daily'
ECS_POOL_CSV = '/opt/stock-automation/scanner/config/observation_pool.csv'
HORIZONS = (2, 3, 5)
DATE8_RE = re.compile(r'^\d{8}$')
HIST_FILE_RE = re.compile(r'^daily_(\d{8})\.csv$')


def _first_existing(candidates):
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return candidates[-1] if candidates else ''


def _to_float(val):
    if val is None or val == '':
        return None
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(x) or math.isinf(x):
        return None
    return x


def _mean(vals):
    if not vals:
        return None
    return sum(vals) / len(vals)


def _round_opt(val, digits=3):
    if val is None:
        return None
    return round(val, digits)


def _percentile(vals, q):
    if not vals:
        return None
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * (q / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _avg_ranks(vals):
    n = len(vals)
    indexed = sorted(enumerate(vals), key=lambda iv: iv[1])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and indexed[j][1] == indexed[i][1]:
            j += 1
        avg_r = (i + 1 + j) / 2.0
        for k in range(i, j):
            ranks[indexed[k][0]] = avg_r
        i = j
    return ranks


def _spearman_corr(xs, ys):
    n = len(xs)
    if n < 10 or n != len(ys):
        return None
    rx = _avg_ranks(xs)
    ry = _avg_ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = 0.0
    dx2 = 0.0
    dy2 = 0.0
    for a, b in zip(rx, ry):
        da = a - mx
        db = b - my
        num += da * db
        dx2 += da * da
        dy2 += db * db
    denom = math.sqrt(dx2 * dy2)
    if denom <= 0.0:
        return None
    return num / denom


def _is_bj(code):
    return str(code or '').strip().upper().endswith('.BJ')


def _load_json_safe(path, default=None):
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _load_pool_codes(pool_csv):
    codes = set()
    if not pool_csv or not os.path.exists(pool_csv):
        return codes
    try:
        with open(pool_csv, encoding='utf-8-sig', newline='') as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames:
                return codes
            col = None
            for cand in ('ts_code', 'code', '代码'):
                if cand in reader.fieldnames:
                    col = cand
                    break
            if not col:
                return codes
            for row in reader:
                c = (row.get(col) or '').strip()
                if c and not _is_bj(c):
                    codes.add(c)
    except Exception:
        return set()
    return codes


def _load_csi1000(csi1000_csv):
    out = {}
    if not csi1000_csv or not os.path.exists(csi1000_csv):
        return out
    try:
        with open(csi1000_csv, encoding='utf-8-sig', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                td = (row.get('trade_date') or '').strip()
                if len(td) == 10 and '-' in td:
                    td = td.replace('-', '')
                if not DATE8_RE.match(td):
                    continue
                cl = _to_float(row.get('close'))
                if cl is not None and cl > 0:
                    out[td] = cl
    except Exception:
        return {}
    return out


def _scan_archives(daily_dir, archive_start):
    archives = []
    if not daily_dir or not os.path.isdir(daily_dir):
        return archives
    for name in sorted(os.listdir(daily_dir)):
        if not DATE8_RE.match(name) or name < str(archive_start):
            continue
        day_dir = os.path.join(daily_dir, name)
        picks_path = os.path.join(day_dir, 'picks.json')
        if not os.path.isdir(day_dir) or not os.path.exists(picks_path):
            continue
        picks_raw = _load_json_safe(picks_path, [])
        if not isinstance(picks_raw, list) or not picks_raw:
            continue
        scored_raw = _load_json_safe(os.path.join(day_dir, 'scored.json'), [])
        market = _load_json_safe(os.path.join(day_dir, 'market.json'), {}) or {}
        regime = market.get('regime') or {}
        rotation = market.get('rotation') or {}
        rc = market.get('risk_controls') or {}

        picks = []
        for r in picks_raw[:5]:
            if not isinstance(r, dict):
                continue
            code = (r.get('code') or '').strip()
            if not code or _is_bj(code):
                continue
            tr = _to_float(r.get('total_rot'))
            tt = _to_float(r.get('total'))
            picks.append({
                'code': code,
                'name': (r.get('name') or '').strip(),
                'total_rot': tr if tr is not None else tt,
                'total': tt,
                'rs3': _to_float(r.get('rs3')),
            })
        if not picks:
            continue

        scored = []
        if isinstance(scored_raw, list):
            for r in scored_raw:
                if not isinstance(r, dict):
                    continue
                code = (r.get('code') or '').strip()
                if not code or _is_bj(code):
                    continue
                sc = _to_float(r.get('total_rot'))
                if sc is None:
                    sc = _to_float(r.get('total'))
                if sc is not None:
                    scored.append((code, sc))

        bear_val = regime.get('bear')
        bear = bear_val if isinstance(bear_val, bool) else None
        archives.append({
            'trade_date': name,
            'bear': bear,
            'rot_mode': rotation.get('mode') or '',
            'bull_rs_rerank': bool(rc.get('bull_top5_rs_rerank')),
            'picks': picks,
            'scored': scored,
        })
    return archives


def _load_hist_panels(hist_dir, min_date, relevant_codes):
    """读取 history_daily/daily_*.csv，只加载 relevant_codes 并按 pct_chg 链式复权。"""
    if not hist_dir or not os.path.isdir(hist_dir):
        return [], {}
    files = []
    for path in sorted(glob.glob(os.path.join(hist_dir, 'daily_*.csv'))):
        m = HIST_FILE_RE.match(os.path.basename(path))
        if not m:
            continue
        dt = m.group(1)
        if dt >= min_date:
            files.append((dt, path))
    if not files:
        return [], {}

    cal = [dt for dt, _ in files]
    cadj_state = {}
    panels = {}
    for dt, path in files:
        try:
            with open(path, encoding='utf-8-sig', newline='') as f:
                reader = csv.DictReader(f)
                seen = set()
                for row in reader:
                    c = (row.get('ts_code') or '').strip()
                    if not c or c in seen or c not in relevant_codes:
                        continue
                    seen.add(c)
                    close = _to_float(row.get('close'))
                    pct = _to_float(row.get('pct_chg'))
                    if close is None or close <= 0 or pct is None:
                        continue
                    prev_cadj = cadj_state.get(c)
                    if prev_cadj is None:
                        cadj = 1.0
                    else:
                        cadj = prev_cadj * (1.0 + pct / 100.0)
                    cadj_state[c] = cadj
                    af = cadj / close

                    op = _to_float(row.get('open'))
                    hi = _to_float(row.get('high'))
                    lo = _to_float(row.get('low'))
                    pre_close = _to_float(row.get('pre_close'))
                    vol = _to_float(row.get('vol'))
                    amt = _to_float(row.get('amount'))

                    open_adj = (op * af) if (op is not None and op > 0) else None
                    if vol is not None and vol > 0 and amt is not None and amt > 0:
                        vwap_raw = amt * 10.0 / vol
                        if (lo is not None and hi is not None and lo > 0 and hi > 0
                                and not (lo * 0.99 <= vwap_raw <= hi * 1.01)):
                            vwap_raw = close
                    else:
                        vwap_raw = close
                    vwap_adj = vwap_raw * af

                    open_gap_pct = (
                        (op / pre_close - 1.0) * 100.0
                        if (pre_close is not None and pre_close > 0 and op is not None and op > 0)
                        else None
                    )
                    limit_thresh = 19.5 if c.startswith(('300', '301', '688', '689')) else 9.5
                    is_one_word_up = bool(
                        lo is not None and hi is not None and lo > 0 and hi > 0
                        and abs(hi - lo) <= 1e-6 and pct >= limit_thresh
                    )
                    panels[(c, dt)] = {
                        'open_adj': open_adj,
                        'vwap_adj': vwap_adj,
                        'close_adj': cadj,
                        'open_gap_pct': open_gap_pct,
                        'is_one_word_up': is_one_word_up,
                        'vol': vol if vol is not None else 0.0,
                    }
        except Exception:
            continue
    return cal, panels


def _eval_stock(code, idx, cal, panels):
    empty_fwd = {'fwd%d' % k: None for k in HORIZONS}
    if idx is None or idx + 1 >= len(cal):
        return {
            'status': 'pending',
            'buyable': None,
            'unbuyable_reason': None,
            'open_gap_pct': None,
            'fwd': dict(empty_fwd),
        }
    d1 = cal[idx + 1]
    b1 = panels.get((code, d1))
    if b1 is None or b1['vol'] <= 0 or b1['open_adj'] is None or b1['open_adj'] <= 0:
        return {
            'status': 'suspended',
            'buyable': False,
            'unbuyable_reason': '停牌',
            'open_gap_pct': None,
            'fwd': dict(empty_fwd),
        }
    gap = _round_opt(b1['open_gap_pct'], 3)
    if b1['is_one_word_up']:
        return {
            'status': 'one_word_up',
            'buyable': False,
            'unbuyable_reason': '一字涨停',
            'open_gap_pct': gap,
            'fwd': dict(empty_fwd),
        }
    fwd = {}
    op1 = b1['open_adj']
    for k in HORIZONS:
        if idx + k >= len(cal):
            fwd['fwd%d' % k] = None
            continue
        dk = cal[idx + k]
        bk = panels.get((code, dk))
        if bk is None or bk['vwap_adj'] is None or bk['vwap_adj'] <= 0:
            fwd['fwd%d' % k] = None
        else:
            fwd['fwd%d' % k] = round((bk['vwap_adj'] / op1 - 1.0) * 100.0, 3)
    return {
        'status': 'ok',
        'buyable': True,
        'unbuyable_reason': None,
        'open_gap_pct': gap,
        'fwd': fwd,
    }


def _summarize(records):
    n_signals = len(records)
    n_buyable_top1 = sum(1 for r in records if r['top1_buyable'] is True)
    n_one_word_top1 = sum(1 for r in records if r['top1_status'] == 'one_word_up')
    n_suspended_top1 = sum(1 for r in records if r['top1_status'] == 'suspended')
    n_pending_top1 = sum(1 for r in records if r['top1_status'] == 'pending')

    horizons_out = {}
    for k in HORIZONS:
        fk = 'fwd%d' % k
        t1_vals = [r['top1'][fk] for r in records if r['top1'][fk] is not None]
        t1_ex_pool = [
            r['top1'][fk] - r['pool_ew'][fk]
            for r in records
            if r['top1'][fk] is not None and r['pool_ew'][fk] is not None
        ]
        t1_ex_csi = [
            r['top1'][fk] - r['csi1000_c2c'][fk]
            for r in records
            if r['top1'][fk] is not None and r['csi1000_c2c'][fk] is not None
        ]
        t2_vals = [r['top2_ew'][fk] for r in records if r['top2_ew'][fk] is not None]
        t2_ex_pool = [
            r['top2_ew'][fk] - r['pool_ew'][fk]
            for r in records
            if r['top2_ew'][fk] is not None and r['pool_ew'][fk] is not None
        ]
        t5_vals = [r['top5_ew'][fk] for r in records if r['top5_ew'][fk] is not None]
        t5_ex_pool = [
            r['top5_ew'][fk] - r['pool_ew'][fk]
            for r in records
            if r['top5_ew'][fk] is not None and r['pool_ew'][fk] is not None
        ]
        pool_vals = [r['pool_ew'][fk] for r in records if r['pool_ew'][fk] is not None]
        csi_vals = [r['csi1000_c2c'][fk] for r in records if r['csi1000_c2c'][fk] is not None]
        ic_vals = [r['rank_ic'][fk] for r in records if r['rank_ic'][fk] is not None]

        h = {
            'n_settled': len(t1_vals),
            'n_settled_top2': len(t2_vals),
            'n_settled_top5': len(t5_vals),
            'n_settled_pool': len(pool_vals),
            'n_settled_csi': len(csi_vals),
            'top1_abs': _round_opt(_mean(t1_vals), 3),
            'top1_ex_pool': _round_opt(_mean(t1_ex_pool), 3),
            'top1_ex_csi1000': _round_opt(_mean(t1_ex_csi), 3),
            'top2_abs': _round_opt(_mean(t2_vals), 3),
            'top2_ex_pool': _round_opt(_mean(t2_ex_pool), 3),
            'top5_abs': _round_opt(_mean(t5_vals), 3),
            'top5_ex_pool': _round_opt(_mean(t5_ex_pool), 3),
            'pool_ew': _round_opt(_mean(pool_vals), 3),
            'csi1000_c2c': _round_opt(_mean(csi_vals), 3),
            'rank_ic_mean': _round_opt(_mean(ic_vals), 4),
            'rank_ic_60d': _round_opt(_mean(ic_vals[-60:]), 4),
            'rank_ic_n': len(ic_vals),
        }
        horizons_out[fk] = h

    f2_abs = [r['top1']['fwd2'] for r in records if r['top1']['fwd2'] is not None]
    f2_ex = [
        r['top1']['fwd2'] - r['pool_ew']['fwd2']
        for r in records
        if r['top1']['fwd2'] is not None and r['pool_ew']['fwd2'] is not None
    ]
    ge10_count = sum(1 for v in f2_abs if v >= 10.0)
    risk_fwd2 = {
        'n_settled': len(f2_abs),
        'win_rate_abs': _round_opt(sum(1 for v in f2_abs if v > 0) / len(f2_abs) * 100.0, 2) if f2_abs else None,
        'win_rate_ex_pool': _round_opt(sum(1 for v in f2_ex if v > 0) / len(f2_ex) * 100.0, 2) if f2_ex else None,
        'ge10_count': ge10_count,
        'ge10_rate': _round_opt(ge10_count / len(f2_abs) * 100.0, 2) if f2_abs else None,
        'p05': _round_opt(_percentile(f2_abs, 5.0), 3) if len(f2_abs) >= 5 else None,
        'worst': _round_opt(min(f2_abs), 3) if f2_abs else None,
    }

    return {
        'n_signals': n_signals,
        'n_buyable_top1': n_buyable_top1,
        'n_one_word_top1': n_one_word_top1,
        'n_suspended_top1': n_suspended_top1,
        'n_pending_top1': n_pending_top1,
        'horizons': horizons_out,
        'risk_fwd2': risk_fwd2,
    }


def _atomic_write_if_changed(out_path, payload):
    parent = os.path.dirname(os.path.abspath(out_path)) or '.'
    os.makedirs(parent, exist_ok=True)
    new_comparable = {
        'meta': {k: v for k, v in (payload.get('meta') or {}).items() if k != 'generated_at'},
        'summary': payload.get('summary'),
        'records': payload.get('records'),
    }
    if os.path.exists(out_path):
        try:
            old = json.load(open(out_path, encoding='utf-8'))
            old_comparable = {
                'meta': {k: v for k, v in (old.get('meta') or {}).items() if k != 'generated_at'},
                'summary': old.get('summary'),
                'records': old.get('records'),
            }
            if old_comparable == new_comparable:
                return False
        except Exception:
            pass
    txt = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
    fd, tmp_path = tempfile.mkstemp(prefix='.oos_ledger_', suffix='.tmp', dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
            f.write(txt)
        os.replace(tmp_path, out_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    return True


def build_ledger(
    daily_dir=None,
    hist_dir=None,
    csi1000_csv=None,
    pool_csv=None,
    start_date='20261227',
    archive_start='20260930',
    out_path=None,
):
    """构建并可选写出 OOS 实盘追踪台账；缺少 history_daily 时 fail-open 返回 None。"""
    daily_dir = daily_dir or _first_existing([ECS_DAILY_DIR, os.path.join(REPO_ROOT, 'daily')])
    hist_dir = hist_dir or DEFAULT_HIST_DIR
    csi1000_csv = csi1000_csv or DEFAULT_CSI1000_CSV
    pool_csv = pool_csv or _first_existing([ECS_POOL_CSV, os.path.join(REPO_ROOT, 'data', 'observation_pool.csv')])
    start_date = str(start_date).replace('-', '')
    archive_start = str(archive_start).replace('-', '')

    if not hist_dir or not os.path.isdir(hist_dir):
        return None
    if not glob.glob(os.path.join(hist_dir, 'daily_*.csv')):
        return None

    archives = _scan_archives(daily_dir, archive_start)
    if not archives:
        return None

    pool_codes = _load_pool_codes(pool_csv)
    relevant_codes = set(pool_codes)
    for a in archives:
        for p in a['picks']:
            relevant_codes.add(p['code'])
        for c, _ in a['scored']:
            relevant_codes.add(c)

    min_signal_date = archives[0]['trade_date']
    cal, panels = _load_hist_panels(hist_dir, min_signal_date, relevant_codes)
    if not cal:
        return None
    cal_idx = {d: i for i, d in enumerate(cal)}
    csi_map = _load_csi1000(csi1000_csv)

    records = []
    for a in archives:
        td = a['trade_date']
        idx = cal_idx.get(td)
        picks = a['picks']
        eval_cache = {}

        def _get_eval(code):
            if code not in eval_cache:
                eval_cache[code] = _eval_stock(code, idx, cal, panels)
            return eval_cache[code]

        p1 = picks[0]
        p1_ev = _get_eval(p1['code'])

        pick_evals = [_get_eval(p['code']) for p in picks]
        top2_ew = {}
        top5_ew = {}
        pool_ew = {}
        csi_c2c = {}
        rank_ic = {}

        for k in HORIZONS:
            fk = 'fwd%d' % k
            t2_vals = [ev['fwd'][fk] for ev in pick_evals[:2] if ev['buyable'] and ev['fwd'][fk] is not None]
            t5_vals = [ev['fwd'][fk] for ev in pick_evals[:5] if ev['buyable'] and ev['fwd'][fk] is not None]
            top2_ew[fk] = _round_opt(_mean(t2_vals), 3)
            top5_ew[fk] = _round_opt(_mean(t5_vals), 3)

            if pool_codes:
                pe_vals = []
                for pc in pool_codes:
                    ev = _get_eval(pc)
                    if ev['buyable'] and ev['fwd'][fk] is not None:
                        pe_vals.append(ev['fwd'][fk])
                pool_ew[fk] = _round_opt(_mean(pe_vals), 3)
            else:
                pool_ew[fk] = None

            if idx is not None and idx + k < len(cal):
                dk = cal[idx + k]
                c0 = csi_map.get(td)
                ck = csi_map.get(dk)
                csi_c2c[fk] = round((ck / c0 - 1.0) * 100.0, 3) if (c0 and ck) else None
            else:
                csi_c2c[fk] = None

            xs = []
            ys = []
            for code, sc in a['scored']:
                ev = _get_eval(code)
                if ev['buyable'] and ev['fwd'][fk] is not None:
                    xs.append(sc)
                    ys.append(ev['fwd'][fk])
            rank_ic[fk] = _round_opt(_spearman_corr(xs, ys), 4)

        records.append({
            'trade_date': td,
            'is_hybrid_oos': td >= start_date,
            'bear': a['bear'],
            'rot_mode': a['rot_mode'],
            'bull_rs_rerank': a['bull_rs_rerank'],
            'top1_code': p1['code'],
            'top1_name': p1['name'],
            'top1_score': p1['total_rot'],
            'top1_status': p1_ev['status'],
            'top1_buyable': p1_ev['buyable'],
            'top1_unbuyable_reason': p1_ev['unbuyable_reason'],
            'top1_open_gap_pct': p1_ev['open_gap_pct'],
            'top1': p1_ev['fwd'],
            'top2_ew': top2_ew,
            'top5_ew': top5_ew,
            'pool_ew': pool_ew,
            'csi1000_c2c': csi_c2c,
            'rank_ic': rank_ic,
            'top2_codes': [p['code'] for p in picks[:2]],
            'top2_names': [p['name'] for p in picks[:2]],
            'top5_count': len(picks),
        })

    hybrid_records = [r for r in records if r['is_hybrid_oos']]
    payload = {
        'meta': {
            'generated_at': datetime.now(CST).isoformat(timespec='seconds'),
            'latest_hist_date': cal[-1],
            'start_date': start_date,
            'archive_start': archive_start,
            'price_basis': 'T+1 Open (excl. one-word limit-up) -> T+k VWAP (pct_chg chained adj, pre-cost)',
            'n_pool_codes': len(pool_codes),
            'n_records_hybrid': len(hybrid_records),
            'n_records_archive': len(records),
        },
        'summary': {
            'hybrid_oos': {
                'all': _summarize(hybrid_records),
                'bear': _summarize([r for r in hybrid_records if r['bear'] is True]),
                'bull': _summarize([r for r in hybrid_records if r['bear'] is False]),
            },
            'archive_all': _summarize(records),
        },
        'records': records,
    }

    if out_path:
        _atomic_write_if_changed(out_path, payload)
    return payload


def main():
    ap = argparse.ArgumentParser(description='生成 ashare-pick5 真样本外（OOS）实盘追踪台账')
    ap.add_argument('--daily-dir', default=None, help='每日存档目录（含 YYYYMMDD/picks.json）')
    ap.add_argument('--hist-dir', default=DEFAULT_HIST_DIR, help='history_daily 目录（含 daily_YYYYMMDD.csv）')
    ap.add_argument('--csi1000-csv', default=DEFAULT_CSI1000_CSV, help='中证 1000 指数 CSV（含 trade_date, close）')
    ap.add_argument('--pool-csv', default=None, help='观察池 CSV（含 ts_code 或 代码）')
    ap.add_argument('--start-date', default='20261227', help='HYBRID 真样本外起始日（YYYYMMDD）')
    ap.add_argument('--archive-start', default='20260930', help='历史归档起始日（YYYYMMDD）')
    ap.add_argument('--out', default=os.path.join(REPO_ROOT, 'data', 'oos_ledger.json'), help='输出 JSON 路径')
    args = ap.parse_args()

    res = build_ledger(
        daily_dir=args.daily_dir,
        hist_dir=args.hist_dir,
        csi1000_csv=args.csi1000_csv,
        pool_csv=args.pool_csv,
        start_date=args.start_date,
        archive_start=args.archive_start,
        out_path=args.out,
    )
    if res is None:
        print('OOS 台账跳过：history_daily 或 daily 存档缺失')
        return 0
    meta = res['meta']
    s_all = res['summary']['hybrid_oos']['all']
    print(
        'OOS 台账已生成 %s | 最新行情日 %s | HYBRID %d 期(fwd2已结 %d) | 归档 %d 期'
        % (args.out, meta['latest_hist_date'], meta['n_records_hybrid'],
           s_all['horizons']['fwd2']['n_settled'], meta['n_records_archive'])
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
