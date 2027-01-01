# -*- coding: utf-8 -*-
"""A股每日选股数据管线（线上版，零第三方依赖，python3 直接跑）。

流程：交易日校验 -> 同步上游数据仓 -> 等 manifest 就绪 -> 行情/财务复核
      -> 扣非利润质量核查 -> v3 四维打分 -> Top5 -> LLM 点评 -> 存档

退出码：0=成功或休市跳过，1=失败，2=数据未就绪（上游未推送）
"""
import os
import sys
import json
import re
import time
import shutil
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
BASE = os.path.dirname(os.path.abspath(__file__))

# ---------- 配置 ----------
DEFAULT_CFG = {
    "repo_url": "",                      # 上游私有仓 https 地址；ECS 上若已有本地源数据则留空
    "repo_dir": "repo",
    # ECS 本地源数据（推荐）：直接读上游输出的这两个文件，完全不联网
    "local_bundle_path": "",
    "local_manifest_path": "",
    "out_dir": "out",
    # 成交额下限（亿元）。用户 2026-10-04 决定：不设门槛，默认 0
    "min_amount_yi": 0,
    # 同一产业链在 Top5 里最多几只（用户 2026-10-08 决定：2）
    "cluster_cap": 2,
    # 结果推送到 GitHub（云端自动化再从这里取数生成看板）
    "push": {
        "enabled": False,
        "repo_url": "",                  # 例：https://<token>@github.com/zippobb/ashare-pick5.git
        "repo_dir": "results_repo",
        "branch": "main",
        "subdir": "daily"                # 存到 <repo>/<subdir>/<YYYYMMDD>/
    },
    "bundle_rel": "latest/key10_bundle_latest.json",
    "manifest_rel": "latest/manifest.json",
    "wait_manifest_minutes": 90,         # 上游未推送时的最大等待时长
    "wait_interval_seconds": 300,
    "llm": {
        "enabled": True,
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "timeout": 180,
        "max_tokens": 2500
    }
}


def load_cfg():
    p = os.path.join(BASE, 'config.json')
    cfg = dict(DEFAULT_CFG)
    if os.path.exists(p):
        cfg.update(json.load(open(p, encoding='utf-8')))
        if 'llm' in cfg and isinstance(cfg['llm'], dict):
            llm = dict(DEFAULT_CFG['llm'])
            llm.update({k: v for k, v in cfg['llm'].items() if v is not None})
            cfg['llm'] = llm
    return cfg


def log(msg):
    print('[%s] %s' % (datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S'), msg), flush=True)


def abspath(p):
    return p if os.path.isabs(p) else os.path.join(BASE, p)


def http_get(url, headers=None, decode='utf-8', retries=3, timeout=25):
    h = dict(UA)
    h.update(headers or {})
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=h)
            return urllib.request.urlopen(req, timeout=timeout).read().decode(decode, 'ignore')
        except Exception as e:
            if i == retries - 1:
                log('HTTP FAIL %s -> %s' % (url[:100], e))
                return None
            time.sleep(1.5 * (i + 1))


# ---------- 0) 交易日 ----------
def load_calendar():
    p = abspath('market_calendar.json')
    cal = json.load(open(p, encoding='utf-8'))
    return set(cal.get('closed_days', []))


def is_trading_day(d, closed):
    if d.weekday() >= 5:
        return False, '周末'
    ds = d.strftime('%Y-%m-%d')
    if ds in closed:
        return False, '休市日(%s)' % ds
    return True, ''


# ---------- 1) 同步上游 ----------
def sync_repo(cfg):
    repo = abspath(cfg['repo_dir'])
    url = cfg.get('repo_url') or ''
    if os.path.isdir(os.path.join(repo, '.git')):
        rc = os.system("cd '%s' && git pull --quiet --ff-only" % repo)
        if rc != 0:
            log('git pull 失败(rc=%d)，尝试 fetch+reset' % rc)
            os.system("cd '%s' && git fetch --quiet && git reset --quiet --hard FETCH_HEAD" % repo)
    elif url:
        os.system("git clone --depth 1 '%s' '%s'" % (url, repo))
    else:
        raise SystemExit('repo_dir 不存在且未配置 repo_url')
    return repo


def read_manifest(repo, cfg):
    """优先读 manifest；ECS 上通常没有 manifest 文件，则回退到 bundle 自带的 trade_date。"""
    for p in (cfg.get('local_manifest_path') or '', os.path.join(repo, cfg['manifest_rel'])):
        if p and os.path.exists(p):
            return json.load(open(p, encoding='utf-8'))
    b = read_bundle(repo, cfg)
    if b and b.get('trade_date'):
        return {'trade_date': b['trade_date'], '_source': 'bundle'}
    return None


def read_bundle(repo, cfg):
    for p in (cfg.get('local_bundle_path') or '', os.path.join(repo, cfg['bundle_rel'])):
        if p and os.path.exists(p):
            return json.load(open(p, encoding='utf-8'))
    return None


# ---------- 2) 复核：行情 + 上市日期 + 财务 + 扣非 ----------
def build_candidates(bundle):
    out = []
    for g in ['official_review_candidates', 'external_review_candidates']:
        for c in bundle.get(g) or []:
            c['_source'] = 'official' if g == 'official_review_candidates' else 'external'
            seg = c.get('segment')
            if seg in ('北交所', '北证A股', '北证'):
                continue
            code = c['ts_code']
            bare, mkt = code.split('.')
            out.append((bare, code, c.get('name'), 'sh' if mkt == 'SH' else 'sz', mkt, seg, c))
    return out


POOL_CODES = None


def pool_codes():
    """观察池代码集合（给候选打 in_pool 标记用）。fail open → 空集（标记置 None）。"""
    global POOL_CODES
    if POOL_CODES is None:
        POOL_CODES = set()
        try:
            import csv as _csv
            with open('/opt/stock-automation/scanner/config/observation_pool.csv',
                      encoding='utf-8-sig') as f:
                for r in _csv.DictReader(f):
                    c = (r.get('ts_code') or '').strip()
                    if c:
                        POOL_CODES.add(c)
        except Exception as e:
            log('观察池名单读取失败（in_pool 置空）: %s' % e)
    return POOL_CODES


def load_pool_screen():
    """读 ops/pool_screen.py 产出的观察池位置60 快照。fail open（读不到返回 {}）。"""
    try:
        with open(POOL_SCREEN_JSON, encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        return {}
    return d or {}


def load_pool_scored():
    """规则8-C：观察池全量技术分回补表（与 scanner 同口径，相关 1.0000）。"""
    try:
        d = json.load(open(POOL_SCORED_JSON, encoding='utf-8'))
    except Exception as e:
        log('技术分回补表读取失败 %s: %s' % (POOL_SCORED_JSON, e))
        return {}, None
    rows = d.get('rows') or []
    m = {}
    for r in rows:
        c = r.get('ts_code')
        if c and r.get('technical_score') is not None:
            m[c] = r
    log('技术分回补表 %s：%d 只可用' % (d.get('trade_date'), len(m)))
    return m, d.get('trade_date')


def expand_from_pool_screen(cands):
    """返回 (新增候选列表, {bare: 本地K线指标})。快照缺失或全在候选内则返回 ([], {})。"""
    global POOL_SCORED
    POOL_SCORED = load_pool_scored()[0]
    d = load_pool_screen()
    rows = d.get('rows') or []
    if not rows:
        return [], {}
    # 2026-12-27 Bull-Desc40：与 ops/pool_screen.py 同步读取同一份 MA120 牛熊开关；
    # 熊市维持 pos60 升序前 40 且 <=80，牛市切为 pos60 降序前 40（跳过 >80 过滤）。
    # 缺失/日期不符/字段为空一律 fail-open 回退熊市口径。
    ps_date = d.get('trade_date')
    reg = load_market_regime(ps_date) if ps_date else {}
    if 'bear' in reg and reg['bear'] is not None:
        is_bear = bool(reg['bear'])
    else:
        is_bear = True
        log('⚠ pool_screen 开关 fail-open：market_regime(%s) 缺失或日期不符，回退熊市口径(pos60升序<=%.0f)' % (ps_date, POOL_SCREEN_MAX_POS))
    if d.get('regime_bear') is not None and bool(d.get('regime_bear')) != is_bear:
        log('⚠ pool_screen 快照方向(bear=%s)与 market_regime(bear=%s)不一致，按当前 regime 重排' % (d.get('regime_bear'), is_bear))
        rows = sorted(
            rows,
            key=(lambda r: (r.get('pos60') is None, (r.get('pos60') or 0)))
            if is_bear
            else (lambda r: (r.get('pos60') is None, -(r.get('pos60') or 0))),
        )
    log('pool_screen 口径：%s（trade_date=%s，top=%d，pos60上限=%s）' % (
        '熊市·升序<=80' if is_bear else '牛市·降序无上限',
        ps_date, POOL_SCREEN_TOP,
        '%.1f' % POOL_SCREEN_MAX_POS if is_bear else '无'))
    have = set(x[0] for x in cands)
    add, kl = [], {}
    for r in rows[:POOL_SCREEN_TOP]:
        code = r.get('ts_code') or ''
        if '.' not in code:
            continue
        bare, mkt = code.split('.')
        if bare in have:
            continue
        p = r.get('pos60')
        if p is None or (is_bear and p > POOL_SCREEN_MAX_POS):
            continue
        # 2026-10-17：把本地日线算出的技术指标塞进候选 dict，
        # 否则 dma/atr14_pct/kdj_j/rsi14 全为 0，拥挤度扣分与「高位飞刀」标记失真。
        c = dict(r.get('tech') or {})
        c['_source'] = 'pool_screen'
        # 规则8-C：补入票没有 scanner 技术分，用同口径回补值填上，
        # 避免看板六维细格全 0、四维条却是中位数填充的自相矛盾。
        sc = POOL_SCORED.get(code)
        if sc:
            for k in ('technical_score', 'market_fit_score', 'trend_structure_score',
                      'stage_pattern_score', 'volume_price_score',
                      'momentum_relative_strength_score', 'structure_health_score'):
                if sc.get(k) is not None:
                    c[k] = sc[k]
        add.append((bare, code, r.get('name'), 'sh' if mkt == 'SH' else 'sz',
                    mkt, '-', c))
        kl[bare] = {'r250': r.get('r250'), 'r120': r.get('r120'),
                    'ddh': r.get('ddh'), 'mom5': r.get('mom5'),
                    'mom3': r.get('mom3'), 'pos60': r.get('pos60'),
                    'bars': r.get('bars')}
    return add, kl


def fetch_quotes(cands):
    tx = {}
    codes = [p + c for c, _, _, p, _, _, _ in cands]
    for i in range(0, len(codes), 8):
        txt = http_get('https://qt.gtimg.cn/q=' + ','.join(codes[i:i + 8]), decode='gbk')
        if not txt:
            continue
        for line in txt.strip().split('\n'):
            if '="' not in line:
                continue
            key = line.split('=')[0].replace('v_', '').strip()
            f = line.split('="')[1].rstrip('";').split('~')
            if len(f) < 45:
                continue
            name = f[1]
            tx[key[2:]] = {
                'name_tx': name,
                'close': float(f[3] or 0),
                'prev_close': float(f[4] or 0),
                'open': float(f[5] or 0),
                'amount_yi': round(float(f[37]) / 1e4, 3) if f[37] else None,
                'time': f[30],
                'chg_pct': float(f[32] or 0),
                'high': float(f[33] or 0),
                'low': float(f[34] or 0),
                'turnover_pct': float(f[38] or 0) if f[38] else None,
                'pe_tx': f[39],
                'amplitude': f[43],
                'floatcap_yi': float(f[44] or 0) if f[44] else None,
                'totalcap_yi': float(f[45] or 0) if f[45] else None,
                'pb': f[46],
                'is_st': ('ST' in name),
            }
        time.sleep(0.4)
    return tx


def override_quotes_with_hist(tx, want):
    """补跑历史日期时，用 history_daily 的收盘数据覆盖腾讯实时快照。

    qt.gtimg.cn 只返回「当前」行情：盘中或次日补跑历史日期时，close / chg_pct /
    amount_yi / totalcap_yi 会变成当前实时值，与打分特征（取自 want 日收盘）不一致，
    直接污染 daily/<want>/ 的价格字段。

    覆盖口径：
      close / prev_close / open / high / low / chg_pct  ← history_daily 原值
      amount_yi  ← amount(千元) / 1e5
      totalcap_yi ← 股本 × 新 close，股本 = 原 totalcap_yi / 原 close（股本不变）
      turnover_pct ← vol(手) × close / (totalcap_yi × 1e4)
    仅当 daily_<want>.csv 存在且该代码在其中时覆盖；否则保持原值。
    """
    path = '/opt/stock-automation/scanner/data/history_daily/daily_%s.csv' % want
    if not os.path.exists(path):
        log('history_daily 无 %s，保持实时行情' % want)
        return 0
    with open(path, encoding='utf-8') as f:
        head = f.readline().rstrip('\n').split(',')
        idx = {k: i for i, k in enumerate(head)}
        need = ['ts_code', 'open', 'high', 'low', 'close', 'pre_close', 'pct_chg', 'amount', 'vol']
        if any(k not in idx for k in need):
            log('history_daily 列不符（%s），保持实时行情' % head)
            return 0
        rows = {}
        for line in f:
            c = line.rstrip('\n').split(',')
            if len(c) < len(head):
                continue
            rows[c[idx['ts_code']]] = c
    n = 0
    for bare, q in tx.items():
        if not q:
            continue
        c = rows.get(bare + '.SZ') or rows.get(bare + '.SH')
        if not c:
            continue
        def num(key):
            try:
                return float(c[idx[key]])
            except (TypeError, ValueError):
                return None
        new_close = num('close')
        if new_close is None:
            continue
        old_close = q.get('close') or 0
        shares = (q.get('totalcap_yi') / old_close) if (old_close and q.get('totalcap_yi')) else None
        for src, dst in (('close', 'close'), ('pre_close', 'prev_close'),
                         ('open', 'open'), ('high', 'high'), ('low', 'low'),
                         ('pct_chg', 'chg_pct')):
            v = num(src)
            if v is not None:
                q[dst] = v
        amt = num('amount')
        if amt is not None:
            q['amount_yi'] = round(amt / 1e5, 3)
        if shares:
            q['totalcap_yi'] = round(shares * new_close, 4)
        # 换手率 = 成交股数 / 总股本 × 100；history_daily 的 vol 单位为「手」（100 股）。
        # shares(股) = totalcap_yi × 1e8 / close  →  turnover_pct = vol × close / (totalcap_yi × 1e4)
        vol = num('vol')
        if vol is not None and q.get('totalcap_yi'):
            q['turnover_pct'] = round(vol * new_close / (q['totalcap_yi'] * 1e4), 4)
        q['hist_override'] = want
        n += 1
    log('history_daily 覆盖实时行情 %d 只（%s 收盘）' % (n, want))
    return n


EM = 'https://datacenter-web.eastmoney.com/api/data/v1/get'


def fetch_listing(cands):
    listing = {}
    for bare, code, name, pfx, mkt, seg, _ in cands:
        url = (EM + '?reportName=RPT_F10_BASIC_ORGINFO'
               '&columns=SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,LISTING_DATE,EM2016'
               '&filter=(SECUCODE%%3D%%22%s%%22)&pageSize=1&source=HSF10&client=PC' % (bare + '.' + mkt))
        t = http_get(url, headers={'Referer': 'https://emweb.securities.eastmoney.com/'})
        if not t:
            continue
        try:
            rows = json.loads(t)['result']['data']
            if rows:
                listing[bare] = {'LISTING_DATE': (rows[0].get('LISTING_DATE') or '')[:10],
                                 'industry': rows[0].get('EM2016')}
        except Exception:
            pass
    return listing


def fetch_fin(cands):
    fin = {}
    for bare, code, name, pfx, mkt, seg, _ in cands:
        url = (EM + '?reportName=RPT_LICO_FN_CPD'
               '&columns=SECUCODE,REPORTDATE,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,'
               'WEIGHTAVG_ROE,YSTZ,BASIC_EPS,XSMLL&filter=(SECUCODE%%3D%%22%s%%22)'
               '&sortColumns=REPORTDATE&sortTypes=-1&pageSize=1&source=WEB&client=WEB' % (bare + '.' + mkt))
        t = http_get(url)
        if not t:
            continue
        try:
            rows = json.loads(t).get('result', {}).get('data') or []
            if rows:
                r = rows[0]
                fin[bare] = {
                    'report': (r.get('REPORTDATE') or '')[:10],
                    'revenue_yi': round((r.get('TOTAL_OPERATE_INCOME') or 0) / 1e8, 2),
                    'netprofit_yi': round((r.get('PARENT_NETPROFIT') or 0) / 1e8, 2),
                    'roe': r.get('WEIGHTAVG_ROE'),
                    'eps': r.get('BASIC_EPS'),
                    'gross_margin': r.get('XSMLL'),
                }
        except Exception:
            pass
    return fin


KLINE_API = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'


def fetch_kline_metrics(cands, trade_date, need=260):
    """拉前复权日线，算拥挤度三指标：250日涨幅 / 120日涨幅 / 距年内高点回撤。

    trade_date 形如 20261008；返回值 {bare: {r250, r120, ddh, bars}}，失败则缺项（降级为不扣分）。
    """
    upto = '%s-%s-%s' % (trade_date[:4], trade_date[4:6], trade_date[6:8])
    out = {}
    for bare, code, name, pfx, mkt, seg, _ in cands:
        sym = pfx + bare
        u = '%s?param=%s,day,,,%d,qfq' % (KLINE_API, sym, need)
        txt = http_get(u, retries=3, timeout=30)
        if not txt:
            continue
        try:
            d = json.loads(txt)['data'][sym]
            rows = d.get('qfqday') or d.get('day') or []
        except Exception:
            continue
        rows = [r for r in rows if r[0] <= upto]
        if len(rows) < 30:
            continue
        cl = [float(r[2]) for r in rows]
        hi = [float(r[3]) for r in rows]
        c = cl[-1]
        out[bare] = {
            'r250': round((c / cl[0] - 1) * 100, 1) if len(cl) > 2 else None,
            'r120': round((c / cl[-121] - 1) * 100, 1) if len(cl) > 121 else None,
            'ddh': round((1 - c / max(hi[-250:])) * 100, 1),
            'bars': len(rows),
            # 规则5（2026-10-13）：5日动量，供"位置维→动量维"（方案D）使用
            'mom5': round((c / cl[-6] - 1) * 100, 2) if len(cl) > 6 else None,
            # 规则8（2026-10-16）：60 日价格位置，(今收-60日低)/(60日高-60日低)*100
            'pos60': (round((c - min(cl[-60:])) / (max(cl[-60:]) - min(cl[-60:])) * 100, 2)
                      if len(cl) >= 60 and max(cl[-60:]) > min(cl[-60:]) else None),
            # 规则6（2026-10-15）：3 日动量，供「题材内相对强势」打分
            'mom3': round((c / cl[-4] - 1) * 100, 2) if len(cl) > 4 else None,
            # 规则5（2026-10-13）：5日动量，供"位置维→动量维"（方案D）使用
        }
        time.sleep(0.25)
    return out


# ---------- 3.1) 拥挤度扣分（2026-10-08 实盘复盘后新增） ----------
# 教训：9/30 的 Top1 仕佳光子 10/8 单日 -17.4%，而它当时 dma=0.04（贴均线）被判"位置最安全"。
# 根因：dma 的单位是 ATR，跨股票不可比；ATR 6% 的票"贴均线"蕴含的绝对下行远大于 ATR 2% 的票。
# 且当年涨幅巨大、筹码高度集中时，赛道拥挤度本身就是风险源。
CROWD_RULES = [
    # (年涨幅下限, ATR%下限, dma上限(可空), 扣分, 标签)
    (200.0, 4.5, None, 12, '高位高波动'),
    (100.0, 5.0, None, 8, '高位高波动'),
    (60.0, 4.5, 0.5, 5, '贴均线筹码集中'),
    (60.0, 3.5, 0.3, 3, '贴均线筹码集中'),
]


def crowd_penalty(r250, atr_pct, dma):
    """返回 (扣分, 标签)。数据缺失时返回 (0, '数据不足')。"""
    if r250 is None or not atr_pct:
        return 0, '数据不足'
    best, tag = 0, ''
    for r_lim, a_lim, d_lim, pen, t in CROWD_RULES:
        if r250 >= r_lim and atr_pct >= a_lim and (d_lim is None or dma <= d_lim):
            if pen > best:
                best, tag = pen, t
    return best, (tag or '正常')


# ---------- 3.1.5) 主业题材统一口径（人工规则 2026-10-12）----------
# 背景：机器派生题材取东方财富概念列表的第一个热词，由此出现偏离主业的标签：
#   贵州茅台 -> 味蕾经济   五粮液/汾酒/老窖 -> 味蕾经济
#   联影医疗 -> 脑机接口   迈瑞医疗 -> 精准诊断   福瑞医科 -> 创新医疗服务
#   片仔癀/云南白药 -> 特色药
# 规则：通达信细分行业（theme_classification.industry_l3）命中下表时，
#       题材强制统一为该主业词，并视为已人工确认（不再显示"题材待修正"）。
# 优先级：theme/theme_override.json（人工单票） > 本表（行业口径） > 机器派生。
# 新增行业只需往本表加一行；未来新入池的同行业标的自动生效。
ROMAN_SUFFIX_RE = re.compile(u'[\u2160\u2161\u2162\u2163\u2164\u2165]+$')


def norm_theme_name(name):
    # 题材名归一（2026-11-16 用户裁决）：剔除罗马数字后缀 Ⅲ/Ⅱ/Ⅰ。
    # 生效层、看板层统一走这一条规则；快照层不改，对应关系见
    # scanner/config/theme_name_map.json。
    if not name:
        return name
    return ROMAN_SUFFIX_RE.sub(u'', name).strip() or name


INDUSTRY_THEME_NORMALIZE = {
    u"白酒": u"白酒",          # 白酒（原白酒Ⅲ，去后缀统一；以白酒生产为主业）
    u"医疗设备": u"医疗器械",   # 医疗器械（设备）
    u"医疗耗材": u"医疗器械",   # 医疗器械（耗材）
    u"中药": u"中药",          # 中药（原中药Ⅲ，去后缀统一）
    u"白酒\u2162": u"白酒",    # 兼容未归一的历史数据
    u"中药\u2162": u"中药",
}

# ---------- 3.2) 产业链集中度上限 ----------
# 教训：9/30 的 Top5 里 4 只在同一条 AI 算力 β 上，等同单票重仓，今日同跌。
# 注意：顺序敏感，'光芯片'含'芯片'，必须排在'半导体'之前
CLUSTERS = [
    ('光通信', ['光芯片', '光模块', 'CPO', '光通信', '光缆', '激光器', '光器件', '光纤', '光互连',
                '通信网络设备', '通信设备', '通信终端']),
    ('PCB覆铜板', ['覆铜板', 'PCB', '印制电路板', '铜箔', '载板', '线路板']),
    ('算力IDC', ['算力', 'IDC', '数据中心', '服务器', '液冷', '交换机', '电源模块',
                 '铜连接', '高速铜缆', '铜缆高速连接']),
    ('半导体', ['存储', '芯片', '半导体', '晶圆', '集成电路', '封测', '先进封装', '光刻',
                'MCU', '模拟芯片', '功率半导体', 'EDA', '硅片', '电子特气', '电子化学品',
                '高带宽内存', 'HBM']),
    ('消费电子光学', ['光学元件', '光学', 'AI眼镜', '消费电子', '激光设备', '面板', '显示']),
    ('医药', ['创新药', 'CXO', '医疗研发', '原料药', '生物制品', '生物制药', '医药',
              '医疗器械', '医疗设备', '医疗耗材', '疫苗', '中药', '诊断', '重组蛋白',
              '精准医疗', '药店', '流感']),
    ('新能源电力', ['锂电', '固态电池', '光伏', '储能', '风电', '电解液', '电池', '隔膜',
                   '正极', '负极', '电网', '输变电', '配电', '电源设备', '电力', '发电',
                   '核电', '核聚变', '特高压']),
    ('汽车', ['汽车', '新能源车', '智能驾驶', '汽零', '一体化压铸', '汽车电子', '轮胎',
              '座椅', '车身附件', '内饰', '摩托车', '乘用车']),
    ('资源周期', ['有色', '煤炭', '动力煤', '油气', '石油', '航运', '化工', '化学',
                  '合成树脂', '氮肥', '肥料', '化肥', '钢铁', '稀土', '磁性材料', '锂矿',
                  '黄金', '小金属', '金属', '农药', '林业', '培育钻石', '超硬材料', '磨具磨料']),
    ('消费', ['白酒', '食品', '零食', '乳品', '家电', '纺织', '零售', '百货', '超市',
              '谷子经济', '化妆品', '宠物', '消费', '日化', '农业', '种子', '转基因', '养殖']),
    ('金融地产', ['银行', '券商', '保险', '地产', '金融']),
    ('机器人军工', ['机器人', '减速器', '丝杠', '自动化设备', '专用设备', '通用设备',
                    '3D打印', '工业母机', '机床', '军工', '地面兵装', '航空', '航天',
                    '航海装备', '船舶', '卫星', '低空', '飞行汽车']),
    ('软件传媒', ['软件', 'IT服务', '网络安全', 'AI安全', '信创', '传媒', '出版', '影视',
                  '院线', '游戏', 'AI应用', 'AI视频', '文娱', '数据要素', '电子身份证']),
]


def cluster_of(theme, sector):
    s = '%s %s' % (theme or '', sector or '')
    for name, kws in CLUSTERS:
        for k in kws:
            if k in s:
                return name
    return ''


# 2026-12-30 选项1：74 主线族 -> 13 产业链上限确定性映射（退役关键字 C 表；仅在细分族数据缺失时 fail-open 回退 cluster_of）
FAM_TO_CAP = {
    '光通信': '光通信', '通信设备': '光通信', '通信运营': '光通信', '线缆': '光通信',
    'PCB': 'PCB覆铜板', '电子布': 'PCB覆铜板', '玻璃基板': 'PCB覆铜板',
    '算力运营': '算力IDC', '算力整机': '算力IDC', '连接器': '算力IDC', '散热温控': '算力IDC', '电源设备': '算力IDC',
    '国产算力': '半导体', '存储': '半导体', '半导体设备': '半导体', '半导体材料': '半导体',
    '晶圆制造与封测': '半导体', '功率半导体': '半导体', '芯片设计其他': '半导体',
    '光学': '消费电子光学', '消费电子': '消费电子光学', '显示与面板': '消费电子光学',
    'MLCC': '消费电子光学', '仪器仪表': '消费电子光学', '计算机设备': '消费电子光学', '膜材料': '消费电子光学',
    '磁性材料': '资源周期',
    '汽车': '汽车',
    '机器人': '机器人军工', '自动化': '机器人军工', '工业母机': '机器人军工', '工业': '机器人军工', '重型装备': '机器人军工',
    '军工': '机器人军工', '航空': '机器人军工', '船舶': '机器人军工', '航天': '机器人军工',
    '锂电': '新能源电力', '电力': '新能源电力', '光伏': '新能源电力', '风电': '新能源电力', '水电': '新能源电力', '核电': '新能源电力',
    'AI应用': '软件传媒', '传媒': '软件传媒', '电商': '软件传媒',
    '医药': '医药',
    '化工': '资源周期', '塑料': '资源周期', '民爆': '资源周期', '煤炭': '资源周期',
    '特钢': '资源周期', '石油': '资源周期', '肥料': '资源周期', '金属': '资源周期', '黄金': '资源周期',
    '包装': '消费', '家居': '消费', '教育': '消费', '旅游': '消费', '消费': '消费',
    '电器': '消费', '畜牧': '消费', '纺织': '消费', '造纸': '消费',
    '证券': '金融地产', '金融科技': '金融地产', '银行': '金融地产', '非银金融': '金融地产',
    '地产': '金融地产', '装修': '金融地产', '基建': '公用基建', '环境': '公用基建', '航运': '资源周期',
}

# 2026-12-30 选项1：A 表细分族 -> B 表活跃轮动题材桥接（仅维护 theme/subfamily_map.json 一张主表）
# 注：通用兜底桶（如 消费·其他/传媒·其他/文娱消费·其他/其他化学制品）不列入，保留其细分行业 B 表轮动归属。
SUBFAMILY_TO_ROT = {
    'PCB与覆铜板': '印制电路板',
    '光模块与光器件': '光通信模块',
    '光模块设备': '光通信模块',
    'IDC与算力租赁': '算力租赁',
    '华为等国产生态': '算力概念',
    'AI芯片与GPU': 'AI芯片',
    '端侧芯片': '数字芯片设计',
    '晶圆代工': '集成电路制造',
    '光学': '光学元件',
    '电源与UPS': '其他电源设备',
    '航天·其他': '商业航天',
    '机器人·其他': '机器人',
    '金刚石超硬材料': '培育钻石',
    '种业': '种子',
    '新零售': '百货',
    '文娱消费-影视动漫制作': '影视动漫制作',
    '财税IT': 'IT服务',
    '通用软件': 'IT服务',
    '金融IT': '垂直应用软件',
    '风能': '风电零部件',
    '肥料': '氮肥',
}


def cluster_cap_of(sf_family, has_sf_map, theme, sector):
    if sf_family and sf_family in FAM_TO_CAP:
        return FAM_TO_CAP[sf_family]
    if has_sf_map:
        return ''
    return cluster_of(theme, sector)


def pick_top5(rows, cap=2):
    """按分数取 5 只，同一产业链最多 cap 只；被挤掉的记 cluster_cap 供页面展示。"""
    picks, cnt, capped = [], {}, []
    for r in rows:
        if len(picks) >= 5:
            break
        cl = r.get('cluster') or ''
        if cl and cnt.get(cl, 0) >= cap:
            r['capped_by'] = cl
            capped.append({'code': r['code'], 'name': r['name'], 'cluster': cl, 'total': r['total']})
            continue
        picks.append(r)
        if cl:
            cnt[cl] = cnt.get(cl, 0) + 1
    return picks, capped


def rerank_bull_top5_by_rs(picks, regime):
    """2026-12-27 上线：仅牛市（regime['bear'] is False）在 Top5 内按 rs = mom3 - rot_ret3 决胜重排。
    熊市或开关缺失/异常一律 fail-open 保持原 total_rot 排序不动；缺 rs 放末尾，同值按原顺序。
    """
    out = list(picks or [])
    for idx, r in enumerate(out, 1):
        m3 = r.get('mom3')
        t3 = r.get('rot_ret3')
        r['rs3'] = round(float(m3) - float(t3), 3) if (m3 is not None and t3 is not None) else None
        r['rank_before_rs'] = idx
    if not (isinstance(regime, dict) and regime.get('bear') is False) or len(out) <= 1:
        return out, False
    indexed = list(enumerate(out))
    indexed.sort(key=lambda iv: (
        iv[1]['rs3'] is None,
        -(iv[1]['rs3'] if iv[1]['rs3'] is not None else 0.0),
        iv[0],
    ))
    return [r for _, r in indexed], True


def fetch_kf(cands):
    """扣非净利（亿元），用于利润质量核查。"""
    kf = {}
    for bare, code, name, pfx, mkt, seg, _ in cands:
        url = (EM + '?reportName=RPT_F10_FINANCE_MAINFINADATA'
               '&columns=SECUCODE,REPORT_DATE,KCFJCXSYJLR,KCFJCXSYJLRTZ,ROEKCJQ'
               '&filter=(SECUCODE%%3D%%22%s%%22)'
               '&sortColumns=REPORT_DATE&sortTypes=-1&pageSize=1&source=HSF10&client=PC' % (bare + '.' + mkt))
        t = http_get(url)
        if not t:
            continue
        try:
            rows = json.loads(t).get('result', {}).get('data') or []
            if rows and rows[0].get('KCFJCXSYJLR') is not None:
                kf[bare] = {'kf_yi': round(rows[0]['KCFJCXSYJLR'] / 1e8, 4),
                            # 扣非同比增速 + 扣非加权ROE：用于区分"主业在改善"与"主业在崩塌"
                            'kf_yoy': rows[0].get('KCFJCXSYJLRTZ'),
                            'roe_kf': rows[0].get('ROEKCJQ'),
                            'report': (rows[0].get('REPORT_DATE') or '')[:10]}
        except Exception:
            pass
        time.sleep(0.3)
    return kf


# ---------- 3) 打分 ----------
BIZ_SCORE = {
    '已有收入（据材料）': 15,
    '已有载板业务；ABF认证/爬坡（据材料）': 15,
    '已有硅片业务；分项贡献待核验': 12,
    '小批量（据材料），相关利润待核验': 12,
    '已签合同；履约收入待核验': 10,
    '低收入贡献（原材料口径，待核验）': 5,
    '相关资产及收入归属待核验': 3,
    '待核验': 5,
}


def roe_score(r):
    if r is None:
        return 5
    if r < 0:
        return 0
    if r < 3:
        return 10
    if r < 6:
        return 16
    if r < 10:
        return 20
    return 25


# 全市场通达信细分行业字典（代码 -> 行业），仅在 industry_l3 缺失时兜底。
# 场景：人工229表条目（classification_status=user_confirmed）不带 industry_l3，
#       例如联影医疗 688271.SH 行业实为"医疗设备"，但表里只有 primary_theme=脑机接口。
INDUSTRY_L3_FALLBACK = {}


# ---------- 3.1.6) 股性/弹性门槛（2026-10-13）----------
# 复合弹性分 0~100 = 四个波动指标的归一化均值：
#   日均振幅(amp_mean) / 近60日单日涨幅>=5%天数占比 / 近20日波动率 / 近60日最大单日涨幅
# 数据：data/elasticity_latest.csv（由历史日线滚动 60 日预计算）
# 用途：只做候选池准入过滤，不参与打分权重（回测证明进权重会变差）
ELASTICITY = {}
ELAST_MIN = 18.0
# ── 规则8-B（2026-10-16）：池内「位置60」初筛，把打分池从 30 只候选扩到观察池 ──
POOL_SCREEN_JSON = '/opt/stock-automation/scanner/config/pool_screen_latest.json'
POOL_SCREEN_TOP = 40          # Bull-Desc40：取池内 pos60 前 40（熊市升序低位 / 牛市降序高位）
POOL_SCREEN_MAX_POS = 80.0    # Bull-Desc40：仅熊市生效，pos60 高于此值不并入；牛市跳过此上限

# 2026-10-25 方案 E：True = 打分池只用 pool_screen（停用 official / external）；
# False = 原来的 official + external + pool_screen 混合候选。改回 False 即回滚。
CANDIDATE_POOL_ONLY = True
POOL_SCORED_JSON = '/opt/stock-automation/scanner/config/pool_scored_latest.json'
POOL_SCORED = {}              # 规则8-C：观察池技术分回补表，运行时填充

# 2026-10-26 全市场腿：独立扫描器产出，pipeline 只读取，不重跑全市场打分。
MARKET_SCAN_JSON = '/opt/stock-automation/scanner/config/market_scan_latest.json'


def load_market_scan():
    """读全市场腿结果。fail open（读不到返回 {}），不阻断池内腿。"""
    try:
        with open(MARKET_SCAN_JSON, encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        log('全市场扫描结果读取失败（本日无全市场腿）: %s' % e)
        return {}


def load_elasticity():
    """读预计算弹性指标，合成 0~100 分。任何异常都 fail open（返回空表）。"""
    import csv as _csv
    m = {}
    for p in ('data/elasticity_latest.csv', '/opt/ashare-pick5/data/elasticity_latest.csv'):
        try:
            if not os.path.exists(p):
                continue
            with open(p, encoding='utf-8-sig') as f:
                for r in _csv.DictReader(f):
                    c = (r.get('ts_code') or '').strip()
                    if not c:
                        continue
                    try:
                        amp = float(r['amp_mean'])
                        big = float(r['big_up_60'])
                        v20 = float(r['vol20'])
                        mg = float(r['max_gain_60'])
                    except (ValueError, TypeError, KeyError):
                        continue
                    m[c] = (min(1.0, amp / 10.0) + min(1.0, big / 25.0)
                            + min(1.0, v20 / 6.0) + min(1.0, max(0.0, mg) / 20.0)) / 4.0 * 100.0
            break
        except Exception as e:
            log(u'\u5f39\u6027\u5206\u8bfb\u53d6\u5931\u8d25 %s: %s' % (p, e))
    return m


def load_industry_map():
    """读 theme/theme_market_full.csv 建行业字典。任何异常都 fail open（返回空表）。"""
    import csv as _csv
    m = {}
    for p in ('theme/theme_market_full.csv', '/opt/ashare-pick5/theme/theme_market_full.csv'):
        try:
            if not os.path.exists(p):
                continue
            with open(p, encoding='utf-8-sig') as f:
                for row in _csv.DictReader(f):
                    code = (row.get(u'\u4ee3\u7801') or '').strip()
                    ind = (row.get(u'\u884c\u4e1a') or '').strip()
                    if code and ind:
                        m[code] = ind
            break
        except Exception as e:
            log(u'\u884c\u4e1a\u5b57\u5178\u8bfb\u53d6\u5931\u8d25 %s: %s' % (p, e))
    return m


def load_theme_effective():
    """个股 -> 重映射后的有效题材。

    来源 /opt/stock-automation/scanner/config/stock_theme_effective.json
    （由 ops 侧题材体检生成：666 个题材里 186 个可做轮动主线，其余为宽口径 /
      不联动 / 从不成为主线 / 追进去无超额 / 成员过少）。
    缺失时返回空表，题材逻辑静默退回原值，不影响主流程。
    """
    try:
        return json.load(open('/opt/stock-automation/scanner/config/stock_theme_effective.json', encoding='utf-8'))
    except Exception:
        return {}


EFF_THEME = load_theme_effective()


# ── 规则6（2026-10-15）：题材轮动参与每日选股 ──────────────────────────────
# 旧口径「题材等权 10 日动量」太滞后（题材涨势常只有 3~5 日）。341 天长样本
# （观察池口径配对 alpha，未来 5 日，对照同池随机 5 只）实测：
#   现行纯 D（不做轮动）          +0.47%/期  t=+1.11
#   RET1（昨日题材涨幅）×Top3    +1.07%/期  t=+2.55   ← 覆盖 48%
#   ACC（1日−前5日均值）×Top5    +0.90%/期  t=+2.30   ← 覆盖 62%
#   三级级联（RET1→ACC→RET10）   +1.08%/期  t=+2.74   ← 覆盖 90%，落地用这个
# 前半段/后半段、涨市/跌市、池内半池交叉检验均一致为正；跌市改善最大
# （纯 D −0.13% → 题材优先 +0.86%~+0.98%）。
# 题材热度必须用**全市场**成员算（池内每题材只有 1~2 只，噪音极大且偏小盘），
# 再用池内标的兑现。快照由 ops/theme_rotation.py 每日产出。
# ROTATION_MARK_20261015
ROT_JSON = os.environ.get(
    'THEME_ROTATION_JSON', '/opt/stock-automation/scanner/config/theme_rotation_latest.json')
UNIVERSE_SCAN_JSON = '/opt/stock-automation/scanner/config/theme_universe_scan_latest.json'
ICEPOINT_SCAN_JSON = '/opt/stock-automation/scanner/config/icepoint_scan_latest.json'
SUBFAMILY_STRENGTH_JSON = '/opt/stock-automation/scanner/config/subfamily_strength_latest.json'   # 细分族强度（2026-10-31）
DIRECTION_STRENGTH_JSON = '/opt/stock-automation/scanner/config/direction_strength.json'   # 大方向主线状态（2026-11-01）
SUBFAMILY_MAP_JSON = '/opt/stock-automation/scanner/config/subfamily_map.json'   # 细分族映射（2026-11-01）


def load_json_opt(path):
    """读 JSON，失败返回 {}（全市场扫描是可选数据，缺了不能中断主流程）。"""
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def load_theme_rotation():
    """题材轮动快照。任何异常一律 fail open（返回空表 → 退回现行纯 D 选股）。"""
    try:
        return json.load(open(ROT_JSON, encoding='utf-8'))
    except Exception:
        return {}


ROT = load_theme_rotation()

# ── 细分族强度（2026-10-31 接入池内腿）──
# sf_boost 独立加分 0~10，满分 100→110，与全市场腿同口径。
# ⚠ 细分族仅覆盖全市场 63.6%（池内 72.8%，55 只无归属）。
#   无归属 ≠ 弱，若给 0 分等于「因未被人工分类而扣分」，属分类偏差，
#   故无归属一律给中性 0.5 分位（=5 分），不奖不罚。
SUB_STRENGTH = load_json_opt(SUBFAMILY_STRENGTH_JSON)
SUB_STOCK = (SUB_STRENGTH.get('stock_to_subfamily') or {}) if SUB_STRENGTH else {}
# SF_MAX 见下方 P2.1 权重块（2026-11-04 提到 15）
SF_NEUTRAL = 0.5       # 无归属时的中性分位


def build_sub_strength_index(sub_strength):
    out = {}
    for r in ((sub_strength or {}).get('subfamilies') or []):
        fam, sub = r.get('family'), r.get('sub')
        if fam and sub:
            out[(fam, sub)] = r
    return out


def load_subfamily_map():
    for p in (os.path.join(BASE, 'theme', 'subfamily_map.json'),
              'theme/subfamily_map.json',
              SUBFAMILY_MAP_JSON):
        if p and os.path.exists(p):
            try:
                raw = json.load(open(p, encoding='utf-8'))
                idx = {}
                for s in (raw.get('subfamilies') or []):
                    fam, sub, dr = s.get('family'), s.get('sub'), s.get('direction')
                    for c in (s.get('stocks') or []):
                        idx[c] = {'sub': sub, 'family': fam, 'direction': dr}
                if idx:
                    return raw, idx
            except Exception as e:
                log('细分族真值表读取失败 %s: %s' % (p, e))
    return {}, {}


SUB_STRENGTH_BY_KEY = build_sub_strength_index(SUB_STRENGTH)
SUB_MAP_RAW, SUB_MAP_IDX = load_subfamily_map()


def resolve_subfamily_record(code, bare):
    """优先使用 SSOT subfamily_map.json 定归属，再按 (family, sub) 匹配当日强度。"""
    if SUB_MAP_IDX:
        _sm = SUB_MAP_IDX.get(code)
        if not _sm:
            return {}
        _sr = SUB_STRENGTH_BY_KEY.get((_sm['family'], _sm['sub']))
        if _sr:
            return {
                'sub': _sm['sub'],
                'family': _sm['family'],
                'direction': _sm['direction'],
                'sub_ret5': _sr.get('ret5'),
                'sub_pct': _sr.get('pct') if _sr.get('pct') is not None else SF_NEUTRAL,
                'sub_rank': _sr.get('rank'),
            }
        _fb = SUB_STOCK.get(code) or SUB_STOCK.get(bare) or {}
        return {
            'sub': _sm['sub'],
            'family': _sm['family'],
            'direction': _sm['direction'],
            'sub_ret5': _fb.get('sub_ret5'),
            'sub_pct': _fb.get('sub_pct'),
            'sub_rank': _fb.get('sub_rank'),
        }
    return SUB_STOCK.get(code) or SUB_STOCK.get(bare) or {}


def resolve_rot_theme(ov_theme, sfd, effc, fallback_theme, rot):
    """选项1统一轮动归属：override(无条件锁死防幽灵回退) > A表细分族桥接 > 旧B表兜底。"""
    _t2c = (rot or {}).get('theme_to_cluster') or {}
    _cls = (rot or {}).get('clusters') or {}
    _ths = (rot or {}).get('themes') or {}

    def _in_rot(t):
        return bool(t and (t in _t2c or t in _cls or t in _ths))

    _ov_rt = norm_theme_name(ov_theme) if ov_theme else ''
    if _ov_rt:
        return _ov_rt
    _sf_sub = (sfd or {}).get('sub') or ''
    if _sf_sub in SUBFAMILY_TO_ROT:
        return SUBFAMILY_TO_ROT[_sf_sub]
    if _sf_sub and (not _sf_sub.endswith('·其他')) and _in_rot(_sf_sub):
        return _sf_sub
    return (effc.get('theme_rot') or effc.get('industry_l3')
            or effc.get('primary_eff') or fallback_theme or '')


# ── 主力资金流（2026-11-04 接入池内腿，手册 §6.20 / §6.21）──
# 依据：池内 34 因子筛选，资金流是唯一显著为正的类（mf5 fwd3 IC +0.017、抽稀 t 2.26），
#       且与动量/波动/市值因子相关 ≤0.43；纯资金组合 Top5 超额 fwd5 +3.06%（抽稀 t 3.4）。
# 数据：ops/fetch_mf_daily.py 每日抓 tushare moneyflow（大单+特大单净额，万元），
#       存 scanner/data/fund_flow_daily.csv（滚动 15 个交易日）。
FUND_FLOW_CSV = '/opt/stock-automation/scanner/data/fund_flow_daily.csv'
MF_MAX = 20.0        # 资金流满分（2026-12-15 用户指令：30→20；池内腿满分 97.5→87.5）
FUN_MAX = 10.0       # 基本面满分（2026-11-04 P2.1：30→10，用户拍板）
MOM_MAX = 12.5       # 5日动量满分（2026-12-15 用户指令减半：25→12.5；满分 110→97.5）
TEC_MAX = 20.0       # 技术满分（P2.1：15→20）
SF_MAX = 15.0        # 细分族满分（P2.1：10→15）
MV_MAX = 10.0        # 市值适配满分（小市值优先，2026-11-04 P2）
BASE_MAX = MF_MAX + FUN_MAX + MOM_MAX + TEC_MAX + SF_MAX + MV_MAX  # 基础总满分 87.5
BEAR_PEN_RATIO = 30.0 / 87.5   # 熊市扣分相对基础总满分比例（2026-12-27 比例化防漂移）
ROT_RS_RATIO = 30.0 / 87.5     # 题材内相对强势满分相对基础总满分比例
ROT_SOFT_RATIO = 30.0 / 87.5   # 软加分满分相对基础总满分比例


def load_fund_flow():
    """返回 {6位代码: [(trade_date, net_lg_万元), ...] 升序}；缺失返回 {}。"""
    import csv as _csv
    d = {}
    try:
        with open(FUND_FLOW_CSV, encoding='utf-8') as f:
            for row in _csv.DictReader(f):
                code = (row.get('ts_code') or '').split('.')[0]
                if not code:
                    continue
                try:
                    net = float(row.get('net_lg'))
                except (TypeError, ValueError):
                    continue
                d.setdefault(code, []).append((row.get('trade_date'), net))
    except Exception:
        return {}
    for k in d:
        d[k].sort()
    return d


FUND_FLOW = load_fund_flow()
MF_ASOF = max((r[-1][0] for r in FUND_FLOW.values() if r), default='')


# ── 熊市专用规则（2026-12-15 用户授权上线，证据见手册 §6.59）──
# 数据源：ops/bear_regime.py 产出 market_regime.json（中证1000 收盘 vs MA120，2026-12-15 由 MA60 改）
#         与 bear_features.json（pos20 / r1 / pr1 / pr2 / 前日 upper_shadow_atr）。
# 全部 fail open：任一文件缺失或日期不符 → 不扣分，只记日志。
REGIME_JSON = '/opt/stock-automation/scanner/data/market_regime.json'
BEAR_FEAT_JSON = '/opt/stock-automation/scanner/data/bear_features.json'
BEAR_PEN = round(BASE_MAX * BEAR_PEN_RATIO, 1)      # 命中 B1 或 B2 扣分（不叠加，按 BASE_MAX 比例缩放）
B2_POS20 = 85.0      # B2：近20日位置 >= 85%
B1_US_ATR = 0.7      # B1：前一交易日上影 >= 0.7 ATR


def load_market_regime(want):
    """返回 {'trade_date','close','ma120','bear'}；缺失或日期不符 → {}。"""
    try:
        with open(REGIME_JSON, encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        return {}
    if str(d.get('trade_date')) != str(want):
        return {}
    return d


def load_bear_features(want):
    """返回 {6位代码: {pos20,r1,pr1,pr2,p_us}}；缺失或日期不符 → {}。"""
    try:
        with open(BEAR_FEAT_JSON, encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        return {}
    if str(d.get('trade_date')) != str(want):
        return {}
    out = {}
    for code, rec in (d.get('rows') or {}).items():
        out[code.split('.')[0]] = rec
    return out


# ── Phase 3B B6 纯展示警示：近 3 日龙虎榜机构净卖（严禁参与打分/扣分/排序）──
LHB_INST_JSON = '/opt/stock-automation/scanner/data/lhb_inst_latest.json'


def load_lhb_inst(want):
    """返回 {ts_code: {status, net_wan, days, n_days}}；缺失或日期不符 → {}。"""
    try:
        with open(LHB_INST_JSON, encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        return {}
    if str(d.get('trade_date')) != str(want):
        return {}
    return d.get('rows') or {}



def mf_ratios(bare, mv_yi):
    """主力净流入强度（%）：mf1 = 当日净额/总市值；mf5 = 近5日净额/总市值。"""
    rows = FUND_FLOW.get(bare) or []
    if not rows or not mv_yi:
        return None, None
    hist = [r for r in rows if not MF_ASOF or r[0] <= MF_ASOF]
    if not hist:
        return None, None
    mv_wan = float(mv_yi) * 1e4          # 亿元 → 万元
    mf1 = hist[-1][1] / mv_wan * 100.0
    last5 = hist[-5:]
    mf5 = (sum(r[1] for r in last5) / mv_wan * 100.0) if len(last5) >= 5 else None
    return mf1, mf5


# 题材内相对强势满分 30（个股 3 日涨幅 − 题材 3 日涨幅，候选集内百分位）
ROT_RS_MAX = round(BASE_MAX * ROT_RS_RATIO, 1)
# 三级级联：(排序字段名, TopK) —— 字段见 theme_rotation.py 的 rank / rank_acc / rank_r10
ROT_STEPS = (('rank', 5), ('rank_acc', 10), ('rank_r10', 10))
ROT_MIN_CAND = 3
# 2026-10-18 由 5 改为 3。276 期回测：门槛 5 时题材优先只生效 10%（27/276），
# 模块 90% 的日子空转；门槛 3 生效 39%（109/276），且题材期内部 alpha 最高
# （M3 +2.59% vs M1 +0.59% —— 门槛 1 会混进"池内仅 1~2 只票"的伪题材期）。
# 各档 alpha 差异均不显著（差值抽稀 t 0.15~0.81），选 3 是机制合理性取舍。
# 2026-11-16 用户指令：热题材门槛放宽为 rank<=5 / rank_acc<=10 / rank_r10<=10，
# 池内候选下限 ROT_MIN_CAND=3 不变。目的是减少"模块空转"（旧 3/5/5 下 61% 的日子
# 走软加分），让更多主题材能被硬过滤命中。
# 硬过滤未命中时的软加分满分（题材热度横截面分位 × 本值）。
# 341 天回测（观察池口径，w=30，热度=z(昨日涨幅)+z(加速度)+z(上涨家数占比)）：
#   纯 D +0.47%/期(t=1.11) → 软加分 +0.84%/期(t=2.33)。弱于硬过滤(+1.08%)但覆盖率 100%。
ROT_SOFT_W = round(BASE_MAX * ROT_SOFT_RATIO, 1)
# 普跌日关闭：当日全市场等权跌幅达到此值时不启用题材轮动（退回纯 D）。
# 341 天回测：大跌日（≤−1%）软加分 −0.56%/期、硬过滤 −0.28%/期，均无预测力。
ROT_OFF_MKT = -1.0


def theme_priority(rows, rot, min_cand=ROT_MIN_CAND, steps=ROT_STEPS):
    """热题材优先：把候选限制在热题材内，并按「题材内相对强势」加分重排。

    返回 (mode, hot_themes, cand_codes)。
      mode = 'THEME'    命中热题材且池内候选 >= min_cand，rows 内已写好 srs/total_rot
            'FALLBACK' 三轮都没有足够候选，退回现行纯 D（不改动任何分数）
            'OFF'      无快照，同上
    """
    clusters = rot.get('clusters') or {}
    th = clusters or (rot.get('themes') or {})
    use_cluster = bool(clusters)
    if not th:
        return 'OFF', [], None
    by_th = {}
    for r in rows:
        key = (r.get('rot_cluster') or r.get('rot_theme') or '') if use_cluster else (r.get('rot_theme') or '')
        by_th.setdefault(key, []).append(r)
    for key, k in steps:
        order = sorted([t for t in th if (th[t] or {}).get(key)],
                       key=lambda t: th[t][key])
        hot = order[:k]
        cand = [r for t in hot for r in by_th.get(t, [])]
        if len(cand) < min_cand:
            continue
        # 题材内相对强势：个股近 3 日涨幅 − 所属题材近 3 日涨幅
        raw = {}
        for r in cand:
            key = (r.get('rot_cluster') or r.get('rot_theme')) if use_cluster else r.get('rot_theme')
            t3 = (th.get(key) or {}).get('ret3')
            m3 = r.get('mom3')
            if m3 is None or t3 is None:
                continue
            raw[r['code']] = float(m3) - float(t3)
        vals = sorted(raw.values())
        n = len(vals)
        for r in cand:
            if r['code'] in raw and n:
                v = raw[r['code']]
                lo = sum(1 for x in vals if x < v)
                eq = sum(1 for x in vals if x == v)
                r['srs'] = round(ROT_RS_MAX * (lo + 0.5 * eq) / n, 1)
            else:
                r['srs'] = round(ROT_RS_MAX * 0.5, 1)   # 缺数据按中位
            r['total_rot'] = round(r['total'] + r['srs'], 1)
        return 'THEME', hot, [r['code'] for r in cand]
    return 'FALLBACK', [], None


def load_theme_override(cfg):
    """人工修正表：{code: {theme, biz, fact}}，优先级最高。"""
    for p in (cfg.get('theme_override_path') or '', 'theme/theme_override.json'):
        if p and os.path.exists(p):
            try:
                return json.load(open(p, encoding='utf-8'))
            except Exception as e:
                log('题材修正表读取失败 %s: %s' % (p, e))
    return {}


def score(cands, tx, listing, fin, kf, min_amt=0, ovr=None, kl=None,
          regime=None, bear_feat=None, lhb_inst=None):
    # ── 规则8-B：新增票没有 scanner 的 technical_score / atr14，用同批次中位数填充，
    # 避免"缺数据=0分"被系统性压制 ──
    _tv = sorted(float((x[6] or {}).get('technical_score') or 0)
                 for x in cands if (x[6] or {}).get('technical_score'))
    TECH_FILL = _tv[len(_tv) // 2] if _tv else 15.0
    _av = sorted(float((x[6] or {}).get('atr14_pct') or 0)
                 for x in cands if (x[6] or {}).get('atr14_pct'))
    ATR_FILL = _av[len(_av) // 2] if _av else 3.0
    # ── 规则8（2026-10-16）：位置维 = 60 日价格位置分位（取代规则5 的 5 日动量）──
    # 341 天回测（新池200，配对 alpha）：位置60 +1.756%/期 t=4.29，涨跌市分别为
    # +1.900(t=3.88) / +1.529(t=2.11)，两个市场状态都显著；
    # 而 5 日动量 +0.894(t=1.72)，涨市 +0.571(t=0.82) 不显著。
    # 更关键：Top5 的事前 5 日动量暴露由 31.7% 降到 17.0%，短期反转暴露减半。
    # ── 规则5（2026-10-13）：位置维 → 5日动量维（方案 D，已被规则8 取代）──
    # 341 天长样本（297 期有效，观察池口径配对 alpha）：D 是唯一显著方案 +0.92%/期（t=2.18）。
    #   上涨市 D(+1.26) ≈ A(+1.23) 都显著；下跌市 D(+0.44) 远好于 A(−0.24，全表最差)。
    # 回测口径 = 弹性门槛后候选池内的横截面百分位排名（越高越好），此处保持一致。
    # 注意：动量是追涨方向，与下方 crowd_penalty（高位高波动扣分）天然对冲，
    #       两者同时保留，可抑制纯追高，不要删掉拥挤度扣分。
    MOM_PCT = {}
    POS_PCT = {}
    MF1_PCT = {}
    MF5_PCT = {}
    MV_PCT = {}
    _elig = []
    _pelig = []
    _mf1 = []
    _mf5 = []
    _mv = []
    for bare, code, name, pfx, mkt, seg, c in cands:
        q = tx.get(bare) or {}
        mc = q.get('totalcap_yi') or 0
        amt = q.get('amount_yi') or 0
        if q.get('is_st') or (mc and mc < 10) or (min_amt and amt and amt < min_amt):
            continue
        _el = ELASTICITY.get(code) or ELASTICITY.get(bare)
        if _el is not None and _el < ELAST_MIN:
            continue
        _v = ((kl or {}).get(bare) or {}).get('mom5')
        if _v is not None:
            try:
                _elig.append((bare, float(_v)))
            except (TypeError, ValueError):
                pass
        _p = ((kl or {}).get(bare) or {}).get('pos60')
        if _p is not None:
            try:
                _pelig.append((bare, float(_p)))
            except (TypeError, ValueError):
                pass
        # 2026-11-04：资金流与市值（池内腿新维度）
        if mc:
            _mv.append((bare, float(mc)))
        _f1, _f5 = mf_ratios(bare, mc)
        if _f1 is not None:
            _mf1.append((bare, _f1))
        if _f5 is not None:
            _mf5.append((bare, _f5))
    _elig.sort(key=lambda kv: kv[1])
    _nn = len(_elig)
    for _i, (_b, _v) in enumerate(_elig):
        MOM_PCT[_b] = (_i + 1) / float(_nn) if _nn else 0.5
    _pelig.sort(key=lambda kv: kv[1])          # 位置60 越高越好
    _np = len(_pelig)
    for _i, (_b, _v) in enumerate(_pelig):
        POS_PCT[_b] = (_i + 1) / float(_np) if _np else 0.5
    # 2026-11-04：资金流分位（越高越好）与市值分位（越低越好）
    for _lst, _d in ((_mf1, MF1_PCT), (_mf5, MF5_PCT), (_mv, MV_PCT)):
        _lst.sort(key=lambda kv: kv[1])
        _n = len(_lst)
        for _i, (_b, _v) in enumerate(_lst):
            _d[_b] = (_i + 1) / float(_n) if _n else 0.5
    rows, dropped = [], []
    for bare, code, name, pfx, mkt, seg, c in cands:
        q = tx.get(bare) or {}
        f = fin.get(bare) or {}
        mc = q.get('totalcap_yi') or 0
        amt = q.get('amount_yi') or 0
        reason = None
        if q.get('is_st'):
            reason = 'ST/*ST'
        elif mc and mc < 10:
            reason = '总市值%.1f亿 < 10亿' % mc
        elif min_amt and amt and amt < min_amt:
            reason = '成交额%.2f亿 < %s亿' % (amt, min_amt)
        if reason is None:
            _el = ELASTICITY.get(code) or ELASTICITY.get(bare)
            if _el is not None and _el < ELAST_MIN:
                reason = u'\u80a1\u6027\u4e0d\u8db3\uff1a\u5f39\u6027\u5206%.0f < %.0f' % (_el, ELAST_MIN)
        if reason:
            dropped.append({'code': code, 'name': name, 'seg': seg, 'reason': reason})
            continue

        tc = c.get('theme_classification') or {}
        biz = tc.get('business_realization')
        theme = tc.get('primary_theme')
        # ── 第 0 层：无效题材重映射（2026-10-14）──
        # 东财机器派生的主题材里大量是失真标签：宽口径 WIDE（"通信技术"338只跨74行业、
        # "电池技术"472只跨148行业）或不联动 LOOSE。scanner 侧 _theme_pick 只按
        # "成员>=100 + 泛化词表"粗筛，剩下的往往是次热的次要概念，仍然偏离主业
        # （实测：格力→液冷服务器、中国神华→铁路基建、海天/双汇→味蕾经济）。
        # 这里把机器派生值换成有效性表里重映射后的主业题材：
        # 格力→空调、中国神华→动力煤、海天→调味发酵品Ⅲ、宁德→锂电池。
        # 只对 machine_derived 生效；人工层（override / 229 表）优先级更高，不动。
        # 341 天回测：限定有效题材 + 单归属后，板块轮动配对 alpha
        # 由 +0.56%/期(t=1.43,不显著) 提升到 +1.18%/期(t=2.92)。
        if (tc.get('classification_status') or 'machine_derived') == 'machine_derived':
            _ef = EFF_THEME.get(code) or EFF_THEME.get(bare) or {}
            if _ef.get('primary_eff'):
                theme = _ef['primary_eff']
        fact = tc.get('fact_summary')
        need_review = bool(tc.get('needs_manual_review'))
        review_reason = tc.get('review_reason') or ''
        # 主业题材统一口径：行业命中规则表时强制使用主业词（见 INDUSTRY_THEME_NORMALIZE）
        _l3 = (tc.get('industry_l3') or INDUSTRY_L3_FALLBACK.get(code)
              or INDUSTRY_L3_FALLBACK.get(bare) or '')
        _l3 = norm_theme_name(_l3)
        norm_theme = INDUSTRY_THEME_NORMALIZE.get(_l3)
        theme_src = tc.get('classification_status') or 'machine_derived'
        # ── 第 1 层：主业口径落地 ──
        # 行业命中规则表时强制使用主业词（见 INDUSTRY_THEME_NORMALIZE）。
        # 2026-10-13 修复：本层必须在 override 之前执行。否则 override 里
        # 只填了 biz/fact、theme 留空的标的（如片仔癀）会被空 theme 挡住，
        # 题材退回机器派生的错误热词（"特色药"）。
        if norm_theme:
            theme = norm_theme
            theme_src = 'industry_normalized'
            need_review, review_reason = False, ''
            # ── 逻辑分补档（2026-10-13）──
            # 题材由"主业行业"归一化而来，说明此时 题材 == 主业，该题材必然已有实际收入。
            # 机器侧是按错误题材判定的（如联影=脑机接口、片仔癀=特色药），
            # 它给的 biz 或空或"待核验"，系统性低估（s_biz 只拿 4/15 档 → 5.3/20）。
            # 此处统一补到最高档；仅覆盖"无信息 / 待核验"类低档，不覆盖已有实质档位。
            if biz is None or BIZ_SCORE.get(biz, 5) <= 5:
                biz = u'\u5df2\u6709\u6536\u5165\uff08\u636e\u6750\u6599\uff09'
        # ── 第 2 层：人工修正表，非空字段才覆盖（优先级最高）──
        ov = (ovr or {}).get(code) or (ovr or {}).get(bare) or {}
        if ov:
            if ov.get('theme'):
                theme = ov['theme']
            if ov.get('biz'):
                biz = ov['biz']
            if ov.get('fact'):
                fact = ov['fact']
            theme_src = 'manual_override'
            need_review, review_reason = False, ''
        theme = norm_theme_name(theme)
        dma = c.get('distance_ma20_atr') or 0
        roe = f.get('roe')
        kfv = (kf.get(bare) or {}).get('kf_yi')
        kmeta = (kf.get(bare) or {})
        np_yi = f.get('netprofit_yi') or 0
        kf_ratio = round(kfv / np_yi, 3) if (kfv is not None and np_yi > 0) else None
        kf_yoy = kmeta.get('kf_yoy')
        roe_kf = kmeta.get('roe_kf')

        # ---- 利润质量三档判别（2026-10-09 用户质疑后重构）----
        # 旧规则：扣非/归母 < 60% 一票否决。
        #   缺陷：只看"比值"，不区分主业在改善还是在崩塌。
        #   实证（2026-10-08 电池题材扫描）：
        #     国轩高科 扣非比 8%，但扣非同比 +46.7%、归母同比 +278% —— 主业在改善，被误杀
        #     派能科技 扣非比 34%，扣非同比 +203.8% —— 扭亏上行，被误杀
        #     欣旺达   扣非比 16%，扣非同比 -83.3%、扣非ROE 0.39% —— 主业崩塌，该杀
        #   三者用旧规则是同一结论，显然不成立。
        # 新规则：以"主业是否在赚钱、趋势是向上还是向下"为本，比值为辅。
        # ── 规则1（2026-10-12 生效）：观察池内标的不做利润质量硬剔除，仅打标记 ──
        # 标记只用于提示与人工复核，不参与评分计算，对总分/排名/评分条无加减影响。
        # 保留的硬剔除只有：ST/*ST、总市值<30亿、成交额不足（见上方）。
        risk_flag, risk_reason = '', ''
        if kfv is None or np_yi <= 0:
            # 数据缺失或本身亏损
            if np_yi <= 0 and kfv is not None and kfv < 0:
                risk_flag = '归母与扣非双亏'
                risk_reason = '归母与扣非双亏（%.2f亿/%.2f亿）' % (np_yi, kfv)
        elif kfv <= 0:
            risk_flag = '扣非亏损'
            risk_reason = '扣非为负 %.2f亿，主营业务亏损' % kfv
        elif kf_yoy is not None and kf_yoy <= -50 and (roe_kf is not None and roe_kf < 1.0):
            # 主业崩塌：扣非绝对回报近零（扣非ROE<1%）且同比腰斩以上
            risk_flag = '主业崩塌'
            risk_reason = '主业崩塌：扣非同比 %.0f%% 且扣非ROE %.2f%%' % (kf_yoy, roe_kf)

        # 未达硬剔除 → 计算利润质量降权（从总分扣，不删标的）
        if kf_ratio is not None and kf_ratio < 0.6:
            if kf_yoy is not None and kf_yoy > 0:
                kf_pen, kf_tag = 8, '一次性收益抬高利润·主业改善'
            else:
                kf_pen, kf_tag = 12, '一次性收益抬高利润·主业下滑'
        elif np_yi <= 0:
            kf_pen, kf_tag = 12, '归母亏损'
        else:
            kf_pen, kf_tag = 0, ''

        # ── 规则2（2026-10-12）：位置 35→20、技术 15→30 ──
        # 依据：distance_ma20_atr 的 T+5 IC 仅 +0.025，位置维度缺乏预测力却占 35 分；
        # 回测 pick5 两维：现行(35/15) T+5 -3.17% → 调整后(20/30) -2.48%，
        # 跑赢候选池 43% → 52%。注意：此处"提技术"用的是重构后的六维分，
        # 若沿用旧 technical_score 反而恶化至 -3.47%。
        # 规则5（2026-10-13）：位置维改为 5 日动量百分位（满分 20）
        # 旧式：s_pos = max(0.0, 20.0 * (1 - dma / 3.0))  # 距MA20越近越好，T+5 IC 仅 +0.025
        # 规则8：位置维由「5日动量分位」改为「60日价格位置分位」
        # 2026-11-04（P2）：位置60 退出计分（池内 IC≈0），仅保留展示；权重让给资金流与市值。
        s_pos = 20.0 * (1.0 - POS_PCT.get(bare, 0.5))   # 仅展示，不计入总分
        mom5 = ((kl or {}).get(bare) or {}).get('mom5')
        pos60 = ((kl or {}).get(bare) or {}).get('pos60')
        s_fun = roe_score(roe) * FUN_MAX / 25.0      # 2026-11-04 P2.1：满分 30→10
        # ★ 2026-10-31：第三维由「逻辑纯度」替换为「5日动量分位」。
        # 原因：逻辑分在实盘 40 只候选里只有 3 种取值、85% 同值 5.3，
        #      且「题材==主业」自动补档使白酒/医疗/汽配白送 14.7 分，
        #      实测 4 个分段 IC 符号无一致性、全样本零回测记录 → 判定为伪因子。
        # 动量5：340 天池内 IC +0.025~0.061，3/4 分段同号，
        #      控制 pos60 后偏 IC 保真度 104%（信息独立），为现有技术面因子中相对最优。
        #      ⚠ 未通过「抽稀 t ≥ 2」门槛，属前向观察项。
        # ★ 2026-12-15 用户指令：动量维满分减半 25→12.5（其余四维不变，满分 110→97.5）。
        #   依据：s_mom 与 5 日收益分位相关 0.937，只奖励「已经涨了」；
        #   池内 s_mom IC fwd2/3/5/10/20 全为负（−0.004~−0.010），总分 IC 减半后全面略升
        #   （fwd5 +0.0056→+0.0122、fwd20 +0.0147→+0.0216）。牛市 fwd2/fwd5 显著变差（p≈0.03~0.04），
        #   熊市略好但不显著。详见手册 §6.62。
        s_biz = BIZ_SCORE.get(biz, 4 if biz is None else 5) * 20.0 / 15.0   # 仅展示，不再计分
        s_mom5 = MOM_MAX * MOM_PCT.get(bare, 0.5)                          # 第三维：5日动量分位（2026-12-15：25→12.5）
        # 资金流（25 分）：mf1 与 mf5 各半；缺 mf5 时退回 mf1；全缺 → 中性 0.5
        _p1 = MF1_PCT.get(bare)
        _p5 = MF5_PCT.get(bare)
        if _p1 is not None and _p5 is not None:
            _mfpct = (_p1 + _p5) / 2.0
        elif _p1 is not None:
            _mfpct = _p1
        elif _p5 is not None:
            _mfpct = _p5
        else:
            _mfpct = 0.5
        s_mf = MF_MAX * _mfpct
        # 市值适配（10 分）：小市值高分（池内 log_mv IC 单调为负、4/4 分段同号）
        _mvp = MV_PCT.get(bare)
        s_mv = MV_MAX * (1.0 - (_mvp if _mvp is not None else 0.5))
        s_tec = TEC_MAX * min(1.0, (c.get('technical_score') or TECH_FILL) / 30.0)   # P2.1：15→20
        _r1, _r5 = mf_ratios(bare, mc)
        _mf1v = round(_r1, 3) if _r1 is not None else None
        _mf5v = round(_r5, 3) if _r5 is not None else None
        atr_pct = c.get('atr14_pct') or ATR_FILL
        km = (kl or {}).get(bare) or {}
        cpen, ctag = crowd_penalty(km.get('r250'), atr_pct, dma)
        pen = cpen + kf_pen
        # ── 熊市专用规则 B1∪B2（2026-12-15 上线；仅熊市模式生效，牛市不扣分）──
        # 证据（池内 Top5，fwd5）：熊市 B1∪B2 命中 81/1800，边际 −4.69%(p=0.000)；
        # 牛市并集 +9.14%(p=0.000) → 牛市必须关闭，否则砍掉最猛的票。
        bear_pen, bear_tag = 0.0, ''
        if regime and regime.get('bear') and bear_feat:
            _bf = bear_feat.get(bare) or {}
            # J 值取自 bear_features（自算，与 stock_key10_v2_scoring 同口径）；
            # 候选特征 c 来自 pool_screen，**不含 kdj_j_prev**，直接用会恒为 None。
            _j = _bf.get('j')
            _jp = _bf.get('j_prev')
            _slope = (_j - _jp) if (_j is not None and _jp is not None) else None
            _pos20 = _bf.get('pos20')
            _r1 = _bf.get('r1')
            _pr1 = _bf.get('pr1')
            _pr2 = _bf.get('pr2')
            _pus = _bf.get('p_us')
            _tags = []
            if _slope is not None and _slope < 0:
                if _pos20 is not None and _pos20 >= B2_POS20:
                    _tags.append('B2高位+J转跌')
                if (_r1 is not None and _pr1 is not None and _pr2 is not None
                        and _pus is not None and _r1 < 0 and _pr1 > 0 and _pr2 > 0
                        and _pus >= B1_US_ATR):
                    _tags.append('B1前日长上影+连涨首阴')
            if _tags:
                bear_pen = BEAR_PEN
                bear_tag = '+'.join(_tags)
                pen += bear_pen
        # ── 规则6：题材轮动字段（只写字段，不改分数；改分在 theme_priority）──
        _effc = EFF_THEME.get(code) or EFF_THEME.get(bare) or {}
        # 2026-12-30 选项1：先解析唯一真值源细分族 _sfd，再统一驱动 rot_theme / sf_boost / cluster_cap
        _sfd = resolve_subfamily_record(code, bare)
        _rt = resolve_rot_theme(ov.get('theme'), _sfd, _effc, theme, ROT)
        _rd = (ROT.get('themes') or {}).get(_rt) or {}
        rot_theme = _rt
        # 2026-10-26：保留原始题材用于解释；轮动指标优先使用高相关题材集群。
        rot_cluster = (ROT.get('theme_to_cluster') or {}).get(_rt) or _rt
        _cd = (ROT.get('clusters') or {}).get(rot_cluster) or {}
        if _cd:
            _rd = _cd
        rot_state = _rd.get('state') or '-'
        rot_rank = _rd.get('rank') or 0
        rot_ret1 = _rd.get('ret1')
        rot_ret3 = _rd.get('ret3')
        rot_ret5 = _rd.get('ret5')
        rot_pct = _rd.get('pct')
        # ── 规则7（2026-10-15）：题材阶段（首涨 / 连涨第N天 / 上涨趋势末端）──
        # 用户诉求：板块轮动速度极快，日报要能看出题材是首涨还是已连涨多日；
        # 震荡/下跌行情里，上涨趋势末端的板块容易买在高点。
        # 341 天回测（题材层面未来 5 日超额）：连涨≥4 天 → 全样本 −0.16%(t=−3.02)；
        # 下跌市 −0.88%(t=−3.93)、震荡市 −0.27%(t=−2.28)、上涨市中性(−0.01%)。
        # 但把"末端降级"加进选股框架后 alpha 无提升（软加分 0.86%→0.78%，硬过滤 1.01%→0.97%），
        # 故此处只标记、不扣分，与规则1 的 risk_flag 同一处理方式。
        rot_stage = _rd.get('stage') or '-'
        rot_streak = _rd.get('up_streak')
        rot_run_gain = _rd.get('run_gain')
        rot_pos60 = _rd.get('pos60')
        rot_dist_ma20 = _rd.get('dist_ma20')
        rot_trend = _rd.get('trend') or '-'
        rot_topping = bool(_rd.get('topping_risky'))
        stage_flag = ''
        if rot_topping:
            stage_flag = '题材末端·连涨%d天（本轮 +%.1f%%）' % (
                rot_streak or 0, rot_run_gain or 0.0)
        # ── 细分族强度加分（2026-10-31）：0~10 分，满分 100→110 ──
        if _sfd and _sfd.get('sub_pct') is not None:
            sf_boost = round(SF_MAX * float(_sfd['sub_pct']), 1)
        else:
            sf_boost = round(SF_MAX * SF_NEUTRAL, 1)      # 无归属 → 中性 7.5 分（15×0.5）
        total = s_mf + s_fun + s_mom5 + s_tec + s_mv + sf_boost - pen

        rows.append({
            'code': code, 'name': name, 'seg': seg,
            'close': q.get('close'), 'chg': q.get('chg_pct'), 'amt': amt,
            'turnover': q.get('turnover_pct'), 'totalcap': mc,
            'listing': (listing.get(bare) or {}).get('LISTING_DATE'),
            'dma': round(dma, 2), 'atr': round(c.get('atr14_pct') or 0, 2),
            'mom5': mom5, 'mompct': round(MOM_PCT.get(bare, 0.5), 3),
            'pos60': pos60, 'pospct': round(POS_PCT.get(bare, 0.5), 3),
            'tech': round(c.get('technical_score') or 0, 2),
            'sh': c.get('structure_health_score'), 'tsc': c.get('trend_structure_score'),
            'vp': round(c.get('volume_price_score') or 0, 2),
            'mf': round(c.get('market_fit_score') or 0, 2),
            'mrs': round(c.get('momentum_relative_strength_score') or 0, 2),
            'j': round(c.get('kdj_j') or 0, 1),
            'jprev': round(c.get('kdj_j_prev') or ((bear_feat.get(bare) or {}).get('j_prev') if bear_feat else 0) or 0, 1),
            'k': round(c.get('kdj_k') or 0, 1), 'dd': round(c.get('kdj_d') or 0, 1),
            'xst': c.get('kdj_cross_state'), 'xage': c.get('kdj_cross_age_days'),
            'rsi': round(c.get('rsi14') or 0, 1),
            'vr': round(c.get('volume_ratio_1d_prior_10d') or 0, 2),
            'amtr': round(c.get('amount_ratio_1d_20d') or 0, 2),
            'cl': round(c.get('close_location') or 0, 2),
            'cvw': round(c.get('close_vs_vwap_pct') or 0, 2),
            'r1': round(c.get('return_1d_pct') or 0, 2), 'r5': round(c.get('return_5d_pct') or 0, 2),
            'r10': round(c.get('return_10d_pct') or 0, 2), 'r20': round(c.get('return_20d_pct') or 0, 2),
            'elast': round((ELASTICITY.get(code) or ELASTICITY.get(bare) or 0), 0),
            'theme': theme, 'biz': biz, 'fact': fact,
            'theme_src': theme_src,
            'theme_review': need_review, 'theme_reason': review_reason,
            'roe': roe, 'np': np_yi, 'rev': f.get('revenue_yi') or 0, 'report': f.get('report'),
            'gm': round(f.get('gross_margin') or 0, 1),
            'kf_yi': kfv, 'kf_ratio': kf_ratio, 'kf_yoy': kf_yoy, 'roe_kf': roe_kf,
            'kf_pen': kf_pen, 'kf_tag': kf_tag,
            'kf_flag': ('主业崩塌' if (kf_yoy is not None and kf_yoy <= -50 and roe_kf is not None
                                   and roe_kf < 1.0) else
                        ('扣非亏损' if (kfv is not None and kfv <= 0) else
                         ('利润失真' if (kf_ratio is not None and kf_ratio < 0.6) else
                          ('亏损' if np_yi <= 0 else 'OK')))),
            'risk_flag': risk_flag, 'risk_reason': risk_reason,
            'high_knife': bool(dma >= 2.0),
            'atrp': round(atr_pct, 2),
            'r250': km.get('r250'), 'r120': km.get('r120'), 'ddh': km.get('ddh'),
            'crowd_pen': cpen, 'crowd_tag': ctag,
            'bear_pen': bear_pen, 'bear_tag': bear_tag,
            'bear_mode': bool(regime and regime.get('bear')),
            'lhb_inst3_sell': bool(((lhb_inst or {}).get(code) or {}).get('status') == 'sell'),
            'lhb_inst3_net_wan': ((lhb_inst or {}).get(code) or {}).get('net_wan'),
            'lhb_inst3_days': ((lhb_inst or {}).get(code) or {}).get('days') or [],
            'cluster': cluster_cap_of(_sfd.get('family'), bool(SUB_MAP_IDX or SUB_STOCK), theme, c.get('sector')), 'capped_by': '',
            'sector': c.get('sector'), 'secrank': c.get('sector_rank'),
            'setup': c.get('setup_type'),
            'quant_rank': c.get('quant_rank'), 'quant_score': round(c.get('quant_score') or 0, 2),
            'sp': round(s_pos, 1), 'sf': round(s_fun, 1), 'sm5': round(s_mom5, 1),
            'smf': round(s_mf, 1), 'smv': round(s_mv, 1),
            'mf1v': _mf1v, 'mf5v': _mf5v,
            'mfp': round(_mfpct, 3), 'mvp': round(_mvp, 3) if _mvp is not None else None,
            'sb': round(s_biz, 1), 'st': round(s_tec, 1),
            'sf_boost': sf_boost,
            'sub_family': _sfd.get('sub'), 'sub_family_parent': _sfd.get('family'),
            'sub_family_direction': _sfd.get('direction'),
            'sub_ret5': _sfd.get('sub_ret5'), 'sub_rank': _sfd.get('sub_rank'),
            'total': round(total, 1),
            'rot_theme': rot_theme, 'rot_cluster': rot_cluster,
            'rot_state': rot_state, 'rot_rank': rot_rank,
            'rot_ret1': rot_ret1, 'rot_ret3': rot_ret3, 'rot_ret5': rot_ret5,
            'rot_pct': rot_pct, 'mom3': km.get('mom3'),
            'rot_heat_pct': _rd.get('heat_pct'), 'rot_heat': _rd.get('heat'),
            'rot_stage': rot_stage, 'rot_streak': rot_streak,
            'rot_run_gain': rot_run_gain, 'rot_pos60': rot_pos60,
            'rot_dist_ma20': rot_dist_ma20, 'rot_trend': rot_trend,
            'rot_topping': rot_topping, 'stage_flag': stage_flag,
            'srs': 0.0, 'srot': 0.0, 'total_rot': round(total, 1),
            # 2026-10-25（A1）：真实打分快照需要来源与池内标记，供前向评估
            'source': c.get('_source') or 'official',
            'in_pool': (code in pool_codes()) if pool_codes() else None,
        })
    rows.sort(key=lambda r: -r['total'])
    return rows, dropped


# ---------- 4) LLM 点评 ----------
def llm_comment(cfg, rows, trade_date, dropped):
    llm = cfg['llm']
    if not llm.get('enabled'):
        return {'enabled': False, 'text': ''}
    key = os.environ.get(llm.get('api_key_env', 'DEEPSEEK_API_KEY'), '')
    if not key:
        return {'enabled': False, 'error': 'missing api key env %s' % llm.get('api_key_env')}

    top = rows[:8]
    lines = []
    for i, r in enumerate(top, 1):
        lines.append(
            '%d. %s(%s/%s) 总分%.1f[资金%.0f/基本%.0f/动量5=%.0f/技术%.0f/市值%.0f/细分族%.0f] 收盘%.2f 涨%.2f%% '
            '距MA20=%.2fATR 市值%.0f亿 ROE=%s 营收%.2f亿 归母%.2f亿 扣非%.2f亿(占比%s) '
            'J=%.1f RSI=%.1f 量比%.2f 5日%.1f%% 20日%.1f%% 题材=%s 落地=%s 事实=%s'
            % (i, r['name'], r['code'], r['seg'], r['total'], r.get('smf') or 0, r['sf'], r['sm5'],
               r['st'], r.get('smv') or 0, r.get('sf_boost') or 0,
               r['close'] or 0, r['chg'] or 0, r['dma'], r['totalcap'] or 0, r['roe'],
               r['rev'], r['np'], r['kf_yi'] if r['kf_yi'] is not None else -1,
               ('%.0f%%' % (r['kf_ratio'] * 100)) if r['kf_ratio'] is not None else 'NA',
               r['j'], r['rsi'], r['vr'], r['r5'], r['r20'], r['theme'], r['biz'],
               (r['fact'] or '')[:80]))
    pool = '候选池 %d 只，剔除 %d 只。剔除原因：%s' % (
        len(rows), len(dropped), '；'.join(sorted({d['reason'].split('（')[0] for d in dropped}) or ['无']))

    prompt = (
        '你是A股短线选股助理。以下是 %s 收盘后由一个量化打分系统产出的候选池与打分明细。\n'
        '打分框架：资金流20（近5日主力净流入÷总市值分位，2026-12-15 由30降至20）+ 基本面10（ROE分档）+ 5日动量12.5（候选池内横截面分位，2026-12-15 由25减半）+ 技术20（六维重构分）+ 市值适配10（小市值高分）+ 细分族强度15（所属细分族5日强度分位），满分87.5；另扣拥挤度与利润质量分。\n'
        '注：逻辑纯度已自 2026-10-31 起仅作展示、不计分。\n'
        '用户约束：短线持仓；沪市主板+深市主板+创业板+科创板；不吃流动性折价（资金量小）；实际只买1-2只。\n'
        '请输出严格 JSON（不要 markdown 代码块），结构：\n'
        '{"market_view":"<80字内市场判断>","top_rationale":[{"code":"","name":"","reason":"<60字，说明为什么排这个位置>","risk":"<40字主要风险>"}],'
        '"manual_veto":[{"code":"","name":"","why":"<人工否决或降权的理由，没有则空数组>"}],'
        '"summary":"<60字给用户的操作提示>"}\n'
        '要求：\n'
        '1) 扣非净利/归母 <60% 的标的视为利润失真，必须降权或否决，并在 manual_veto 说明；\n'
        '2) 距MA20 >=2.0 ATR 视为高位飞刀，明确提示；\n'
        '3) 分数高不等于有短线动能，成交额过小（<5亿）需在 risk 中提示；\n'
        '4) top_rationale 只给前5名，按确定性排序。\n\n'
        '%s\n\n%s' % (trade_date, pool, '\n'.join(lines)))

    body = json.dumps({
        'model': llm['model'],
        'messages': [{'role': 'user', 'content': prompt}],
        'max_tokens': llm.get('max_tokens', 2500),
        'temperature': 0.3,
    }, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        llm['base_url'].rstrip('/') + '/chat/completions',
        data=body,
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    try:
        raw = urllib.request.urlopen(req, timeout=llm.get('timeout', 180)).read().decode('utf-8', 'ignore')
        content = json.loads(raw)['choices'][0]['message']['content']
    except Exception as e:
        return {'enabled': True, 'error': str(e), 'text': ''}
    try:
        s = content.strip()
        if s.startswith('```'):
            s = s.strip('`').split('\n', 1)[1].rsplit('```', 1)[0]
        return {'enabled': True, 'json': json.loads(s), 'text': content}
    except Exception as e:
        return {'enabled': True, 'parse_error': str(e), 'text': content}


# ---------- 5) 存档 ----------
def archive(cfg, trade_date, payload):
    out_root = abspath(cfg['out_dir'])
    day_dir = os.path.join(out_root, trade_date)
    os.makedirs(day_dir, exist_ok=True)
    for k in ('verify', 'scored', 'dropped', 'picks', 'market', 'comment',
              'picks_market', 'scored_market'):
        if k in payload:
            json.dump(payload[k], open(os.path.join(day_dir, k + '.json'), 'w', encoding='utf-8'),
                      ensure_ascii=False, indent=1)
    latest = os.path.join(out_root, 'latest')
    if os.path.islink(latest) or os.path.exists(latest):
        os.remove(latest) if os.path.islink(latest) else None
    try:
        if os.path.exists(latest):
            os.remove(latest)
        os.symlink(day_dir, latest)
    except Exception:
        pass
    json.dump({'trade_date': trade_date, 'generated_at': datetime.now(CST).isoformat()},
              open(os.path.join(day_dir, '_meta.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    return day_dir


def sync_dash_chardata(repo):
    """把股性四象限 / 妖名单的精简副本写进看板仓库 data/（2026-11-24）。

    原因：看板由云端渲染，云端没有 /opt/stock-automation（ECS 本地路径），
    render_dashboard 读不到 stock_char_quadrant.json / stock_yao.json 时，
    页面上「股性」列会全部退化成「—」。这里每日发布一份精简副本，
    渲染脚本按 <repo>/data/ 相对路径兜底。纯展示数据：不进打分、不影响选股。
    任何异常只记日志，不中断当日发布。
    """
    cfg_dir = '/opt/stock-automation/scanner/config'
    out_dir = os.path.join(repo, 'data')
    try:
        os.makedirs(out_dir, exist_ok=True)
        src = json.load(open(os.path.join(cfg_dir, 'stock_char_quadrant.json'), encoding='utf-8'))
        rows = []
        for r in (src.get('stocks') or []):
            c = r.get('code') or ''
            if not c:
                continue
            # 2026-11-24 月度版：股性参照物分级（族/大方向/行业/全市场），多带 4 个短字段
            _ref = r.get('ref') or 'fam'
            _row = {'c': c, 'q': r.get('quad') or '',
                    'r': round(float(r.get('corr') or 0), 3),
                    'ub': round(float(r.get('up_beta') or 0), 3),
                    'db': round(float(r.get('dn_beta') or 0), 3),
                    'e': round(float(r.get('e') or 0), 3),
                    's': 1 if r.get('stable') else 0,
                    'f': _ref,
                    'lc': 1 if r.get('lowconf') else 0,
                    'sh': 1 if r.get('short') else 0}
            if _ref != 'fam':
                _row['rn'] = (r.get('ref_name') or '')[:16]
            if r.get('corr_fam') is not None:
                _row['cf'] = round(float(r['corr_fam']), 3)
            rows.append(_row)
        ysrc = json.load(open(os.path.join(cfg_dir, 'stock_yao.json'), encoding='utf-8'))
        yao = []
        for r in (ysrc.get('stocks') or []):
            c = r.get('code') or ''
            if not c:
                continue
            yao.append({'c': c,
                        'r20': round(float(r.get('peak_r20') or 0), 2),
                        'ex': round(float(r.get('peak_ex20') or 0), 2),
                        'd': r.get('peak_date') or '',
                        'ind': r.get('industry_l3') or ''})
        for fn, obj, n in (('char_latest.json', rows, len(rows)),
                           ('yao_latest.json', yao, len(yao))):
            p = os.path.join(out_dir, fn)
            txt = json.dumps({'meta': {'n': n, 'src': 'config 精简副本（看板展示用）'},
                              'stocks': obj}, ensure_ascii=False, separators=(',', ':'))
            i = txt.find('"stocks"')
            old = open(p, encoding='utf-8').read() if os.path.exists(p) else ''
            j = old.find('"stocks"')
            # 内容没变就不重写，避免每天产生无意义 diff
            if j < 0 or old[j:] != txt[i:]:
                with open(p, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(txt)
        # 2026-12-26: 同步观察池副本到仓库 data/observation_pool.csv（供 GitHub 存档与云端渲染兜底）
        pool_ok = 0
        try:
            pool_src = os.path.join(cfg_dir, 'observation_pool.csv')
            pool_dst = os.path.join(out_dir, 'observation_pool.csv')
            if os.path.exists(pool_src):
                raw = open(pool_src, 'rb').read()
                old_raw = open(pool_dst, 'rb').read() if os.path.exists(pool_dst) else b''
                if raw != old_raw:
                    with open(pool_dst, 'wb') as f:
                        f.write(raw)
                pool_ok = 1
        except Exception as e:
            log('观察池副本同步失败（不影响出数）：%r' % e)
        # 2026-12-29: 方向 4 · 真样本外（OOS）实盘追踪台账自动更新（fail-open，不阻断发布）
        try:
            _oos_hist = '/opt/stock-automation/scanner/data/history_daily'
            _oos_py = os.path.join(BASE, 'ops', 'oos_ledger.py')
            if os.path.isdir(_oos_hist) and os.path.exists(_oos_py):
                import importlib.util as _ilu
                _spec = _ilu.spec_from_file_location('oos_ledger', _oos_py)
                _mod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                _res = _mod.build_ledger(
                    daily_dir=os.path.join(repo, 'daily'),
                    hist_dir=_oos_hist,
                    out_path=os.path.join(out_dir, 'oos_ledger.json'),
                )
                if _res:
                    _s_all = (_res.get('summary') or {}).get('hybrid_oos', {}).get('all') or {}
                    _n_h = (_res.get('meta') or {}).get('n_records_hybrid') or 0
                    _n_f2 = ((_s_all.get('horizons') or {}).get('fwd2') or {}).get('n_settled') or 0
                    log('OOS 实盘台账已更新（HYBRID %d 期 / fwd2 已结 %d）' % (_n_h, _n_f2))
        except Exception as e:
            log('OOS 实盘台账更新失败（不影响出数）：%r' % e)
        log('看板股性副本已同步 data/（股性 %d 只 / 妖 %d 只 / 观察池 %s）' % (len(rows), len(yao), '已同步' if pool_ok else '跳过'))
    except Exception as e:
        log('看板股性副本同步失败（不影响出数）：%r' % e)


def push_results(cfg, trade_date, day_dir):
    """把当日结果推到 GitHub，供云端自动化取数生成看板。"""
    push = cfg.get('push') or {}
    if not push.get('enabled'):
        return False
    url = push.get('repo_url', '')
    if not url:
        log('push 已启用但未配置 repo_url')
        return False
    repo = abspath(push.get('repo_dir', 'results_repo'))
    branch = push.get('branch', 'main')
    if os.path.isdir(os.path.join(repo, '.git')):
        # 2026-11-05 修复：原 `git pull --ff-only` 在本地有未推送提交时直接失败（Not possible to
        # fast-forward），且返回值被忽略 → 11-04 / 11-05 两天数据都没推上去，看板停在旧日期。
        # 改为 fetch + rebase；rebase 冲突时放弃本地未推送提交并对齐远端（当日数据此时尚未写入，不会丢）。
        os.system("cd '%s' && git fetch --quiet origin" % repo)
        r = os.system("cd '%s' && git rebase --quiet origin/%s >/dev/null 2>&1" % (repo, branch))
        if r != 0:
            os.system("cd '%s' && git rebase --abort >/dev/null 2>&1" % repo)
            os.system("cd '%s' && git reset --quiet --hard origin/%s" % (repo, branch))
            log('git rebase 失败，已对齐 origin/%s（丢弃本地未推送提交）' % branch)
    else:
        os.system("git clone --depth 1 -b %s '%s' '%s'" % (branch, url, repo))

    sub = os.path.join(repo, push.get('subdir', 'daily'), trade_date)
    os.makedirs(sub, exist_ok=True)
    for fn in os.listdir(day_dir):
        if fn.endswith('.json'):
            shutil.copyfile(os.path.join(day_dir, fn), os.path.join(sub, fn))
    # 供云端发现最新一期，不用遍历目录
    json.dump({'trade_date': trade_date,
               'generated_at': datetime.now(CST).isoformat(),
               'path': '%s/%s' % (push.get('subdir', 'daily'), trade_date)},
              open(os.path.join(repo, 'latest.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)
    json.dump({'trade_date': trade_date, 'path': '%s/%s' % (push.get('subdir', 'daily'), trade_date)},
              open(os.path.join(repo, push.get('subdir', 'daily'), 'latest.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)

    sync_dash_chardata(repo)

    msg = 'pick5 %s' % trade_date
    rc = os.system("cd '%s' && git add -A && git commit -q -m '%s' && git push -q origin %s"
                   % (repo, msg, branch))
    if rc != 0:
        # 远端在本进程运行期间被推进（例如云端发布 index.html）→ 再对齐一次后重试
        log('首次 push 失败，fetch+rebase 后重试一次')
        os.system("cd '%s' && git fetch --quiet origin" % repo)
        r = os.system("cd '%s' && git rebase --quiet origin/%s >/dev/null 2>&1" % (repo, branch))
        if r != 0:
            os.system("cd '%s' && git rebase --abort >/dev/null 2>&1" % repo)
        rc = os.system("cd '%s' && git push -q origin %s" % (repo, branch))
    log('推送 GitHub %s' % ('成功' if rc == 0 else '失败 rc=%d' % rc))
    return rc == 0


# ---------- main ----------
def main():
    cfg = load_cfg()
    now = datetime.now(CST)
    target = os.environ.get('FORCE_DATE') or now.strftime('%Y-%m-%d')
    want = target.replace('-', '')

    closed = load_calendar()
    if not os.environ.get('FORCE_DATE'):
        ok, why = is_trading_day(now, closed)
        if not ok:
            log('非交易日(%s)，跳过' % why)
            return 0
    else:
        log('FORCE_DATE=%s，跳过休市校验' % target)

    use_local = bool(cfg.get('local_bundle_path'))   # 配了本地 bundle 就不联网拉 GitHub
    if use_local:
        log('走 ECS 本地源数据: %s' % cfg['local_bundle_path'])
        repo = abspath(cfg['repo_dir'])
    else:
        repo = sync_repo(cfg)
        log('上游同步完成: %s' % repo)

    # 等 manifest 就绪（上游一般由 18:20 的 cron 触发，18:21 左右产出）
    deadline = time.time() + cfg.get('wait_manifest_minutes', 90) * 60
    mf = read_manifest(repo, cfg)
    while True:
        mf = read_manifest(repo, cfg)
        if mf and str(mf.get('trade_date')) == want:
            break
        if time.time() > deadline:
            log('manifest 仍未就绪（期望 trade_date=%s，当前=%s），放弃' % (
                want, (mf or {}).get('trade_date')))
            return 2
        log('manifest 未就绪，%ds 后重试' % cfg.get('wait_interval_seconds', 300))
        time.sleep(cfg.get('wait_interval_seconds', 300))
        if not use_local:
            sync_repo(cfg)
    log('manifest 就绪 trade_date=%s' % mf['trade_date'])

    bundle = read_bundle(repo, cfg)
    if not bundle:
        log('bundle 未找到')
        return 2
    # ── 2026-10-25 方案 E（用户拍板上线）：打分池只保留 pool_screen ──
    # 依据 docs/回测-周频非重叠检验-20261025.md：fwd5 上 E 对 C、对 D 均 6/6 非重叠窗口为正。
    # 注意：bundle 仍必须读取（market.json 的 env/rules/pool_counts 与 manifest 校验要用）。
    _cand_mode = 'bundle'
    if CANDIDATE_POOL_ONLY:
        cands = []
        _cand_mode = 'pool_screen'
        log('方案 E：仅使用 pool_screen 候选（official / external 已停用）')
    else:
        cands = build_candidates(bundle)
        log('候选 %d 只（已剔北交所）' % len(cands))
    # ── 规则8-B：并入观察池内位置60 靠前的票，K线用本地快照（零网络）──
    _cands_orig = list(cands)
    _ps_add, _ps_kl = expand_from_pool_screen(cands)
    if CANDIDATE_POOL_ONLY and not _ps_add:
        # 兜底：pool_screen 快照缺失或全被过滤时，绝不能让当日打分池为空
        log('⚠ pool_screen 无有效候选（快照缺失/全被过滤），回退 bundle 候选（official+external）')
        cands = build_candidates(bundle)
        _cands_orig = list(cands)
        _cand_mode = 'bundle_fallback'
        _ps_add, _ps_kl = expand_from_pool_screen(cands)
    if _ps_add:
        cands = cands + _ps_add
        log('池内位置60 补入 %d 只，打分池 %d 只' % (len(_ps_add), len(cands)))

    tx = fetch_quotes(cands)
    if os.environ.get('FORCE_DATE'):
        override_quotes_with_hist(tx, want)
    miss = [c[1] for c in cands if c[0] not in tx]
    if miss:
        log('行情缺失 %d 只: %s' % (len(miss), ','.join(miss[:8])))
    listing = fetch_listing(cands)
    fin = fetch_fin(cands)
    kf = fetch_kf(cands)
    log('复核完成 行情%d 上市日期%d 财务%d 扣非%d' % (len(tx), len(listing), len(fin), len(kf)))

    verify = {}
    for bare, code, name, pfx, mkt, seg, c in cands:
        verify[bare] = {'name': name, 'mkt': pfx, 'seg': seg,
                        'tx': tx.get(bare), 'listing': listing.get(bare),
                        'fin': fin.get(bare), 'kf': kf.get(bare)}

    kl = fetch_kline_metrics(_cands_orig, want)
    kl.update(_ps_kl)          # 规则8-B：池内补入的票用本地快照，不额外请求
    log('K线就绪 %d/%d 只' % (len(kl), len(cands)))

    ovr = load_theme_override(cfg)
    log('题材人工修正表 %d 条' % len(ovr))
    _imap = load_industry_map()
    INDUSTRY_L3_FALLBACK.clear()
    INDUSTRY_L3_FALLBACK.update(_imap)
    log('行业字典 %d 条' % len(INDUSTRY_L3_FALLBACK))
    _el = load_elasticity()
    ELASTICITY.clear()
    ELASTICITY.update(_el)
    log('弹性分 %d 条，候选门槛 %.0f' % (len(ELASTICITY), ELAST_MIN))
    global ROT, SUB_STRENGTH, SUB_STOCK, SUB_STRENGTH_BY_KEY, SUB_MAP_RAW, SUB_MAP_IDX
    ROT = load_theme_rotation()
    SUB_STRENGTH = load_json_opt(SUBFAMILY_STRENGTH_JSON)
    SUB_STOCK = (SUB_STRENGTH.get('stock_to_subfamily') or {}) if SUB_STRENGTH else {}
    SUB_STRENGTH_BY_KEY = build_sub_strength_index(SUB_STRENGTH)
    SUB_MAP_RAW, SUB_MAP_IDX = load_subfamily_map()
    log('细分族真值表 %d 只 | 强度快照 %s（%d 族）' % (
        len(SUB_MAP_IDX), SUB_STRENGTH.get('trade_date') or '缺失', len(SUB_STRENGTH_BY_KEY)))
    log('题材轮动快照 %s（%d 个题材）' % (ROT.get('trade_date') or '缺失', len(ROT.get('themes') or {})))
    regime = load_market_regime(want)
    bear_feat = load_bear_features(want)
    lhb_inst = load_lhb_inst(want)
    if lhb_inst:
        _n_lhb_sell = sum(1 for v in lhb_inst.values() if (v or {}).get('status') == 'sell')
        log('龙虎榜机构快照（B6纯展示）：%d 只（近3日净卖 %d）' % (len(lhb_inst), _n_lhb_sell))
    if regime:
        log('牛熊开关：中证1000 收 %s vs MA120 %s → %s模式（特征表 %d 只）' % (
            regime.get('close'), regime.get('ma120'),
            '熊市' if regime.get('bear') else '牛市', len(bear_feat)))
    else:
        log('牛熊开关快照缺失或日期不符，本次不启用熊市规则（fail open）')
    rows, dropped = score(cands, tx, listing, fin, kf, cfg.get('min_amount_yi', 0), ovr, kl,
                          regime=regime, bear_feat=bear_feat, lhb_inst=lhb_inst)
    log('打分完成 候选%d 剔除%d' % (len(rows), len(dropped)))
    _bh = [r for r in rows if r.get('bear_pen')]
    if _bh:
        log('熊市规则扣分: %s' % ', '.join('%s-%d(%s)' % (r['name'], r['bear_pen'], r['bear_tag'])
                                          for r in _bh))

    # ── 规则6：题材轮动参与选股 ──
    rot_mode, rot_hot, rot_codes = 'OFF', [], None
    _mr1 = ROT.get('market_ret1')
    if str(ROT.get('trade_date')) != want:
        rot_mode = 'FALLBACK'
        log('题材轮动快照日期 %s != 交易日 %s，本次不启用题材轮动'
            % (ROT.get('trade_date'), want))
    elif _mr1 is not None and _mr1 <= ROT_OFF_MKT:
        rot_mode = 'FALLBACK'
        log('当日全市场等权 %+.2f%%（<= %.1f%%），普跌日题材轮动无效，本次回退纯 D'
            % (_mr1, ROT_OFF_MKT))
    else:
        rot_mode, rot_hot, rot_codes = theme_priority(rows, ROT)
        if rot_codes:
            _cs = set(rot_codes)
            head = sorted([r for r in rows if r['code'] in _cs], key=lambda r: -r['total_rot'])
            tail = sorted([r for r in rows if r['code'] not in _cs], key=lambda r: -r['total'])
            rows = head + tail
            _rot_table = ROT.get('clusters') or ROT.get('themes') or {}
            log('题材优先命中：%s（候选 %d 只）' % (
                '/'.join('%s[%s]' % (t, (_rot_table.get(t) or {}).get('state')) for t in rot_hot),
                len(_cs)))
        else:
            # 软加分回退：热题材在池内凑不出足够候选时，仍让题材热度参与排序。
            # 每日实际候选只有 ~31 只（payload 口径），硬过滤命中率低，
            # 这一层保证「题材轮动每天都参与选股」，而不是长期空转。
            for r in rows:
                p = r.get('rot_heat_pct')
                r['srot'] = round(ROT_SOFT_W * (p if p is not None else 0.5), 1)
                r['total_rot'] = round(r['total'] + r['srot'], 1)
            rows = sorted(rows, key=lambda r: -r['total_rot'])
            rot_mode = 'SOFT'
            log('题材优先未命中（热题材在池内不足 %d 只），改用软加分（满分 %.0f）'
                % (ROT_MIN_CAND, ROT_SOFT_W))
    hit = [r for r in rows[:12] if r['crowd_pen'] > 0]
    if hit:
        log('拥挤度扣分: %s' % ', '.join('%s-%d(%s)' % (r['name'], r['crowd_pen'], r['crowd_tag'])
                                         for r in hit))

    bad = [r for r in rows[:10] if r['kf_flag'] == '利润失真']
    if bad:
        log('利润失真标记: %s' % ', '.join('%s(%.0f%%)' % (r['name'], r['kf_ratio'] * 100) for r in bad))

    comment = llm_comment(cfg, rows, want, dropped)
    log('LLM 点评: %s' % ('ok' if comment.get('json') else comment.get('error', 'skipped')))

    picks, capped = pick_top5(rows, cap=cfg.get('cluster_cap', 2))
    if capped:
        log('产业链上限挤出: %s' % ', '.join('%s(%s)' % (x['name'], x['cluster']) for x in capped))
    _orig_top1 = picks[0]['name'] if picks else ''
    picks, _bull_rs_reranked = rerank_bull_top5_by_rs(picks, regime)
    if _bull_rs_reranked:
        log('牛市 Top5 内 rs 重排生效（%s → %s）：%s' % (
            _orig_top1, picks[0]['name'],
            ', '.join('%s(rs=%s)' % (r['name'], ('%+.2f' % r['rs3']) if r['rs3'] is not None else 'NA') for r in picks)))
    _lhb_hits = [r for r in picks if r.get('lhb_inst3_sell')]
    if _lhb_hits:
        log('龙虎榜机构净卖警示（B6纯展示，Top5命中）：%s' % ', '.join(
            '%s(%s万)' % (r['name'], r.get('lhb_inst3_net_wan')) for r in _lhb_hits))
    market = {
        'trade_date': want,
        'previous_trade_date': bundle.get('previous_trade_date'),
        'next_trade_date': bundle.get('next_trade_date'),
        'generated_at': bundle.get('generated_at'),
        'stage': bundle.get('stage'),
        'rules': bundle.get('rules'),
        'env': bundle.get('market_environment') or {},
        'regime': (regime or {'trade_date': None, 'bear': None, 'note': 'snapshot_missing'}),
        'pool_counts': {'official': len(bundle.get('official_review_candidates') or []),
                        'external': len(bundle.get('external_review_candidates') or []),
                        'scored': len(rows), 'dropped': len(dropped),
                        'candidate_mode': _cand_mode,
                        'top5_out_pool': sum(1 for r in picks if r.get('in_pool') is False),
                        'top5_by_source': {s: sum(1 for r in picks if r.get('source') == s)
                                           for s in ('official', 'external', 'pool_screen')}},
        'rotation': {
            'mode': rot_mode,
            'trade_date': ROT.get('trade_date'),
            'indicator': ROT.get('indicator'),
            'market_ret1': ROT.get('market_ret1'), 'market_ret5': ROT.get('market_ret5'),
            'n_themes': ROT.get('n_themes'), 'state_count': ROT.get('state_count'),
            'hot_top10': ROT.get('hot_top10') or [],
            'hot_clusters': ROT.get('hot_clusters') or [],
            'clusters': ROT.get('clusters') or {},
            'theme_to_cluster': ROT.get('theme_to_cluster') or {},
            'mainline': ROT.get('mainline') or {},
            'cold_bottom5': ROT.get('cold_bottom5') or [],
            'focus': [dict((((ROT.get('clusters') or ROT.get('themes') or {}).get(t)) or {}), theme=t) for t in rot_hot],
            'n_cand': len(rot_codes) if rot_codes else 0,
            'off_mkt': ROT_OFF_MKT,
            'n_up_themes': ROT.get('n_up_themes'),
            'n_dn_themes': ROT.get('n_dn_themes'),
            'market_state': ROT.get('market_state'),
            'market_ret20': ROT.get('market_ret20'),
            'stage_count': ROT.get('stage_count'),
            'top_streak': ROT.get('top_streak'),
            'universe_scan': load_json_opt(UNIVERSE_SCAN_JSON),
            'icepoint_scan': load_json_opt(ICEPOINT_SCAN_JSON),
            'subfamily_strength': load_json_opt(SUBFAMILY_STRENGTH_JSON),
            'direction_strength': load_json_opt(DIRECTION_STRENGTH_JSON),
            'subfamily_map': SUB_MAP_RAW or load_json_opt(SUBFAMILY_MAP_JSON),
            'topping': sorted(
                [dict(v, theme=t) for t, v in (ROT.get('themes') or {}).items()
                 if v.get('topping_risky')],
                key=lambda x: -(x.get('up_streak') or 0))[:12],
        },
        'risk_controls': {'cluster_cap': cfg.get('cluster_cap', 2), 'cluster_capped': capped,
                          'bull_top5_rs_rerank': _bull_rs_reranked,
                          'crowd_rule': '年涨幅+ATR%+贴均线，实验参数未回测'},
    }
    # ── 2027-01-01：B6 早期雷达辅助快照（fail-open，零改动打分/排序/筛选）──
    try:
        _ps_snap = load_pool_screen()
        _ps_rows = _ps_snap.get('rows') or []
        if str(_ps_snap.get('trade_date') or '') == str(want) and _ps_rows:
            market['pool_snapshot'] = [
                {
                    'ts_code': _r.get('ts_code'),
                    'name': _r.get('name'),
                    'close': _r.get('close'),
                    'pos60': _r.get('pos60'),
                    'mom5': _r.get('mom5'),
                    'ret1': (_r.get('tech') or {}).get('return_1d_pct'),
                }
                for _r in _ps_rows if _r.get('ts_code')
            ]
        else:
            market['pool_snapshot'] = []
    except Exception:
        market['pool_snapshot'] = []
    # ── 2026-10-26 全市场腿：读取独立扫描器结果，与池内腿并列，互不竞争 ──
    mkt_scan = load_market_scan()
    picks_market = (mkt_scan.get('top5') or [])
    scored_market = (mkt_scan.get('rows') or [])
    # KHunter 7 策略选股（systemd ExecStartPre 每日生成；缺失时安全降级，不影响主流程）
    try:
        import json as _json_kh
        _kh = _json_kh.load(open('/opt/bt/khunter_daily_latest.json', encoding='utf-8'))
        if _kh.get('trade_date') == want:
            market['khunter'] = _kh
    except Exception:
        pass
    # 新版超跌反弹 v2（主要展示策略；systemd ExecStartPre 每日生成，缺失安全降级）
    try:
        import json as _json_ov
        _ov = _json_ov.load(open('/opt/bt/oversold_v2_latest.json', encoding='utf-8'))
        if _ov.get('trade_date') == want:
            for _r in (_ov.get('rows') or []):
                if isinstance(_r.get('theme'), str):
                    _r['theme'] = norm_theme_name(_r['theme'])
            market['oversold_v2'] = _ov
    except Exception:
        pass
    # 破底翻候选（手册 §6.60；2026-11-25 用户裁决「只要涨幅≥3%」）
    # 独立区块：不进打分、不进 Top5、不改变超跌反弹 v2；文件缺失或日期不符则安全降级。
    try:
        import json as _json_lb
        _lb = _json_lb.load(open('/opt/bt/lbc_latest.json', encoding='utf-8'))
        if _lb.get('trade_date') == want:
            _ntn = globals().get('norm_theme_name')
            if _ntn:
                for _r in (_lb.get('rows') or []):
                    if isinstance(_r.get('theme'), str):
                        _r['theme'] = _ntn(_r['theme'])
            market['lbc'] = _lb
    except Exception:
        pass
    market['legs'] = {
        'pool': {'candidate_mode': _cand_mode, 'n_scored': len(rows),
                 'top5': picks, 'top5_out_pool': sum(1 for r in picks if r.get('in_pool') is False)},
        'market': {'trade_date': mkt_scan.get('trade_date'), 'universe': mkt_scan.get('universe'),
                   'n_scored': len(scored_market), 'top5': picks_market},
    }
    day_dir = archive(cfg, want, {'verify': verify, 'scored': rows,
                                  'dropped': dropped, 'picks': picks,
                                  'market': market, 'comment': comment,
                                  'picks_market': picks_market,
                                  'scored_market': scored_market})
    log('存档 -> %s' % day_dir)
    if picks_market:
        log('全市场腿 Top5：%s' % ', '.join(r['name'] for r in picks_market))
    push_results(cfg, want, day_dir)

    print('\n=== Top5 (%s) ===' % want)
    for i, r in enumerate(picks, 1):
        print('%d. %-8s %-6s %5.1f | 资金%.0f 基本%.0f 动量5=%.0f 技术%.0f 市值%.0f 拥挤-%d 质量-%d'
              ' | 扣非%s | %s/%s' % (
                  i, r['name'], r['code'], r['total'], r.get('smf') or 0, r['sf'], r['sm5'],
                  r['st'], r.get('smv') or 0,
                  r['crowd_pen'], r['kf_pen'], r['kf_flag'], r['theme'], r['cluster'] or '未归类'))
    if picks_market:
        print('=== 全市场 Top5 (%s) ===' % want)
        for i, r in enumerate(picks_market, 1):
            print('%d. %-8s %-6s 涨%+.2f%% | RSI跳%+.1f RSI6=%.0f 量比%.2f pos60=%.0f%s | %s' % (
                i, r['name'], r['code'], r.get('pct_chg') or 0,
                r.get('rsi_jump') or 0, r.get('rsi6') or 0,
                r.get('vr') or 0, r.get('pos60') or 0,
                ' MA5↑收红' if (r.get('ma5_up') and r.get('red')) else '',
                r.get('rot_theme') or r.get('industry') or '-'))
    if rot_codes:
        print('题材优先模式：%s | 候选 %d 只' % (
            '/'.join('%s[%s]' % (t, ((ROT.get('clusters') or ROT.get('themes') or {}).get(t) or {}).get('state'))
                     for t in rot_hot), len(rot_codes)))
    for i, r in enumerate(picks, 1):
        _rs = (r.get('srs') or 0) if rot_mode == 'THEME' else (r.get('srot') or 0)
        print('   %d. %s %s +%.1f → 总分 %.1f（题材 %s · %s · %s）%s'
              % (i, r['name'], '题材内相对强势' if rot_mode == 'THEME' else '题材热度加分',
                 _rs, r.get('total_rot') or r['total'],
                 r.get('rot_theme') or '-', r.get('rot_state') or '-',
                 r.get('rot_stage') or '-',
                 ('  ⚠ ' + r['stage_flag']) if r.get('stage_flag') else ''))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        log('FATAL %s' % e)
        sys.exit(1)
