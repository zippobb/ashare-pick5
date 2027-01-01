# -*- coding: utf-8 -*-
"""看板渲染器：把线上管线输出的 JSON + 一份文案(narrative.json) 渲染成单文件 HTML。

设计目的：ECS 只产出数据，看板的分析文案由 WorkBuddy（云/本）撰写，本脚本负责排版。
零第三方依赖。

用法：
    python3 render_dashboard.py --data out/20260930 --narrative out/20260930/narrative.json \
        --out ../dashboard/index.html
"""
import os
import sys
import json
import html
import csv
import argparse
import math

BASE = os.path.dirname(os.path.abspath(__file__))
WEEK = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

# 2026-11-07 用户裁决：池内腿 / 全市场腿 Top5 均先从看板隐藏。
# 2026-12-13 用户指令：恢复显示池内 Top5 与全市场 Top5，并隐藏 KHunter 区块。
# 数据（picks.json / picks_market.json）一直照常产出，仅开关展示。
SHOW_POOL_TOP5 = True
# 2026-12-24 用户指令：隐藏「五之二、全市场 Top5（新选股）」区块（数据仍照常产出）。
SHOW_MARKET_TOP5 = False
# 2026-12-13 用户指令：隐藏「六、KHunter 全市场选股」区块（数据仍照常产出）。
SHOW_KHUNTER = False
# 2026-12-24 用户指令：隐藏「六之二、破底翻候选」区块（数据仍照常产出）。
SHOW_LBC = False
# 2026-12-24 用户指令：隐藏「五、今日五个标的」下的评分框架说明块（口径/排序键/权重说明）。
SHOW_RANK_FRAME = False
# 2026-12-24 用户指令：隐藏池内 Top5 卡片内的综合评分细节（六条粗条 + 六维技术评分折叠块）。
SHOW_PICK_SCORE_DETAIL = False
# 2026-12-24 用户指令：隐藏池内 Top5 卡片内的「核心买入逻辑」「主要风险」。
SHOW_PICK_LOGIC = False
# 2026-12-24 用户指令：新增「题材层面近况」一行（全部取自已有字段，不新增判据）。
SHOW_PICK_THEME_LINE = True
# 2026-12-27 用户指令：方向 1（Phase 1A 双池回测）T+1 开盘执行标记（仅 Top1 展示，不改打分）。
SHOW_TOP1_EXEC_TAGS = True
# 2026-12-27 用户指令：隐藏卡片底部证伪条件红框（含旧止损兜底，遵循铁律 B5）。
SHOW_PICK_FALSIFY = False
# 2026-12-27 用户指令：移除过时免责页脚。
SHOW_FOOT = False
# 2026-12-29：方向 4 真样本外（OOS · HYBRID）实盘追踪台账（纯展示 B6，默认折叠，无数据静默隐藏）。
SHOW_OOS_LEDGER = True
# 2026-12-30：Phase 3B B6 展示红标（近 3 日龙虎榜机构净卖，纯展示不改打分/排序）。
SHOW_LHB_INST_TAG = True
# 2027-01-01：B6 早期独立强板块 · 池内绿通观察（A 表 259 细分族双轨 T0 雷达，纯展示不改打分/排序）。
SHOW_EARLY_RADAR = True

# 主线判定上下文，由 render() 填充：{'n_themes':int,'confirmed':set,'emerging':set}
_ML_CTX = {'n_themes': 0, 'confirmed': set(), 'emerging': set()}
# 破底翻候选区块最多列多少只（暴跌次日会成百上千只同时命中，全列会拖垮手机端）。
LBC_SHOW_MAX = 40


# ---------- 工具 ----------
UNIVERSE_SCAN_JSON = '/opt/stock-automation/scanner/config/theme_universe_scan_latest.json'   # 全市场题材扫描（独立数据源，不进 Top5）
ICEPOINT_SCAN_JSON = '/opt/stock-automation/scanner/config/icepoint_scan_latest.json'          # 冰点骤升 + 券商核心标的（观察区，不进 Top5）
SUBFAMILY_STRENGTH_JSON = '/opt/stock-automation/scanner/config/subfamily_strength_latest.json'   # 细分族强度（已参与全市场腿打分）
DIRECTION_STRENGTH_JSON = '/opt/stock-automation/scanner/config/direction_strength.json'   # 大方向主线状态（2026-11-01 新增）
SUBFAMILY_MAP_JSON = '/opt/stock-automation/scanner/config/subfamily_map.json'   # 细分族映射（股票代码 -> 细分族名）
CHAR_QUAD_JSON = '/opt/stock-automation/scanner/config/stock_char_quadrant.json'
YAO_JSON = '/opt/stock-automation/scanner/config/stock_yao.json'   # 妖＝无族+250日内曾暴涨（2026-11-21 用户修正：短期指'窗口内曾出现'）   # 股性四象限（族内 500 日，纯标签，2026-11-19 用户要求上板）
POOL_CSV = '/opt/stock-automation/scanner/config/observation_pool.csv'   # 观察池（自选 + AI 推荐）；2026-11-17 起只做策略命中标记、不再做池内排名
# 云端渲染机没有 /opt/stock-automation（那是 ECS 本地路径）→ 股性/妖曾全变「—」。
# 由 ECS 每日把精简副本发布到仓库 data/，这里按脚本相对路径兜底（2026-11-24）。
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'data')


# 2026-12-24 用户指令：浅黄底色辅助阅读（.note 口径/规则/评分明细说明）与
# 浅橙底色快照说明块**全端隐藏**（含桌面）。仅隐藏，数据源 JSON 不变。
HIDE_AUX_NOTES = True

import re as _re
# note 块经核验内部无嵌套 div/span，可安全非贪婪匹配
_AUX_NOTE_RE = _re.compile(r'<(div|span) class="note"[^>]*>.*?</\1>', _re.S)
_AUX_WARNBG_RE = _re.compile(
    r'<div class="sub" style="[^"]*var\(--warnbg\)[^"]*">.*?</div>', _re.S)


def strip_aux_notes(s):
    """剥离浅黄/浅橙底色辅助阅读块。HIDE_AUX_NOTES=False 时原样返回。"""
    if not HIDE_AUX_NOTES or not s:
        return s or ''
    s = _AUX_NOTE_RE.sub('', s)
    s = _AUX_WARNBG_RE.sub('', s)
    return s


_FOLD_N = [0]


def _fid(prefix):
    _FOLD_N[0] += 1
    return '%s%d' % (prefix, _FOLD_N[0])


def fold(label, inner, cls=''):
    """折叠块。桌面端：标签隐藏、内容常开。手机端：默认收起，点标签展开。

    inner 为空时整块不输出（避免手机上出现空标签）。
    """
    inner = strip_aux_notes(inner)
    if not (inner or '').strip():
        return ''
    fid = _fid('f')
    return ('<div class="fold %s"><input type="checkbox" id="%s" class="fold-cb">'
            '<label for="%s" class="fold-lb"><span class="fold-t">%s</span>'
            '<span class="tip tip-o">展开 &#9662;</span>'
            '<span class="tip tip-c">收起 &#9652;</span></label>'
            '<div class="fold-bd">%s</div></div>'
            % (cls, fid, fid, label, inner))


def clamp(inner, cls=''):
    """段落限高。桌面端：全文。手机端：3 行 + 「展开全文」。"""
    fid = _fid('c')
    return ('<div class="clamp %s"><input type="checkbox" id="%s" class="clamp-cb">'
            '<div class="clamp-bd">%s</div>'
            '<label for="%s" class="clamp-lb">'
            '<span class="tip tip-o">展开全文 &#9662;</span>'
            '<span class="tip tip-c">收起 &#9652;</span></label></div>'
            % (cls, fid, inner, fid))


def load(p, default=None):
    if p and os.path.exists(p):
        return json.load(open(p, encoding='utf-8'))
    return default if default is not None else {}


def esc(s):
    return html.escape(str(s), quote=False)


_SF_MAP = None
_SF_MAP_ROT = None   # 由 render 主函数从 market.json 的 rotation 注入（云端无 ECS 路径）


def subfamily_of(code):
    # 返回股票代码所属细分族名（单值映射），无归属返回 None
    global _SF_MAP
    if _SF_MAP is None:
        _SF_MAP = {}
        _sf = _SF_MAP_ROT or load(SUBFAMILY_MAP_JSON) or {}
        for _sb in (_sf.get('subfamilies') or []):
            for _c in (_sb.get('stocks') or []):
                _SF_MAP[_c] = _sb.get('sub')
    return _SF_MAP.get(code)


_CHAR_MAP = None


def _load_first(paths):
    """按顺序取第一个含 stocks 的文件；全无则返回 {}（渲染降级为无标签，不报错）。"""
    for p in paths:
        d = load(p) or {}
        if d.get('stocks'):
            return d
    return {}


_REMOTE_DEAD = False


def _remote_json(name):
    """最终兜底：从 GitHub raw 取 data/<name>。

    云端渲染机只 curl 单个脚本文件、没有仓库目录，本地路径全不命中时会走到这里。
    失败（断网/404）静默返回 {}，页面退化为「—」，绝不影响出图与发布。
    国内 ECS 访问 raw 会被 reset，首次失败后置 _REMOTE_DEAD，避免二次重试再等一次超时。
    """
    global _REMOTE_DEAD
    if _REMOTE_DEAD:
        return {}
    url = 'https://raw.githubusercontent.com/zippobb/ashare-pick5/main/data/' + name
    try:
        import urllib.request
        with urllib.request.urlopen(url, timeout=8) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception:
        _REMOTE_DEAD = True
        return {}


def _load_aux(name, primary):
    """股性/妖数据的四级取数：ECS 原文件 → 仓库 data/ → 脚本同目录 → GitHub raw。"""
    d = _load_first([primary,
                     os.path.join(DATA_DIR, name),
                     os.path.join(os.path.dirname(os.path.abspath(__file__)), name)])
    return d or _remote_json(name)


def _norm_char(r):
    """精简副本（c/q/r/ub/db/e/s/f/rn/lc/sh/cf）→ 渲染字段名；完整版原样返回。"""
    if 'quad' in r or 'c' not in r:
        return r
    return {'code': r.get('c'), 'quad': r.get('q') or '',
            'corr': r.get('r') or 0, 'up_beta': r.get('ub') or 0,
            'dn_beta': r.get('db') or 0, 'e': r.get('e') or 0,
            'stable': bool(r.get('s')),
            'ref': r.get('f') or 'fam', 'ref_name': r.get('rn') or '',
            'lowconf': bool(r.get('lc')), 'short': bool(r.get('sh')),
            'corr_fam': r.get('cf')}


def char_of(code):
    """股性四象限标签（族内 500 日）。缓存一次，按 6 位代码或 ts_code 查。

    数据来源优先 ECS 原始文件，其次仓库内精简副本（云端渲染只有后者）。
    """
    global _CHAR_MAP
    if _CHAR_MAP is None:
        _CHAR_MAP = {}
        d = _load_aux('char_latest.json', CHAR_QUAD_JSON)
        for _r in (d.get('stocks') or []):
            _r = _norm_char(_r)
            _c = _r.get('code') or ''
            _CHAR_MAP[_c] = _r
            if '.' in _c:
                _CHAR_MAP[_c.split('.')[0]] = _r
    return _CHAR_MAP.get(code) or _CHAR_MAP.get(_ts_code(code))


_CHAR_CLS = {'优': 'cq-you', '中': 'cq-mid', '差': 'cq-bad', '钝': 'cq-dull', '妖': 'cq-yao'}

_YAO_MAP = None


def _norm_yao(r):
    """精简副本（c/r20/ex/d/ind）→ 渲染字段名；完整版原样返回。"""
    if 'peak_r20' in r or 'c' not in r:
        return r
    return {'code': r.get('c'), 'peak_r20': r.get('r20') or 0,
            'peak_ex20': r.get('ex') or 0, 'peak_date': r.get('d') or '',
            'industry_l3': r.get('ind') or ''}


def yao_of(code):
    """无族股「妖」标记：无族 + 250 日内曾出现 20 日暴涨（见 §4.5）。"""
    global _YAO_MAP
    if _YAO_MAP is None:
        _YAO_MAP = {}
        _d = _load_aux('yao_latest.json', YAO_JSON)
        for _r in (_d.get('stocks') or []):
            _r = _norm_yao(_r)
            _c = _r.get('code') or ''
            _YAO_MAP[_c] = _r
            if '.' in _c:
                _YAO_MAP[_c.split('.')[0]] = _r
    return _YAO_MAP.get(code) or _YAO_MAP.get(_ts_code(code))


def char_tag(code):
    """股性标签：优=跟涨不跟跌 / 中=跟涨也跟跌 / 差=跟跌不跟涨 / 钝=都不跟。纯展示。

    2026-11-24 起参照物分级（族 → 大方向 → 行业 → 全市场等权），标签含义统一为
    「相对最相关的那一组」，具体参照写进 title；低置信/不稳定加虚线边框。
    """
    r = char_of(code)
    y = yao_of(code)
    if y:
        # 妖优先于四象限：2026-11-24 起无族股也会拿到「全市场等权」参照的四象限，
        # 若仍按「无标签才显示妖」，54 只妖会全部被四象限吞掉。妖名单本身只含无族股。
        _q = (r or {}).get('quad') or ''
        _extra = ''
        if _q and not _q.startswith('上市不足') and not _q.startswith('独立'):
            _extra = ('；同时按全市场等权参照的四象限为「%s」（up_beta %.2f dn_beta %.2f 相关 %.2f）'
                      % (_q, r.get('up_beta') or 0, r.get('dn_beta') or 0, r.get('corr') or 0))
        return ('<span class="tag cq cq-yao" title="妖：无族 + 250日内曾出现20日涨%+.1f%%、跑赢市场%+.1f%%（%s，行业=%s）'
                '——纯资金炒作、无板块归属，不进打分%s">妖</span>'
                % (y.get('peak_r20') or 0, y.get('peak_ex20') or 0,
                   y.get('peak_date') or '-', esc(y.get('industry_l3') or '-'), _extra))
    if not r:
        return '<span class="tag cq cq-na" title="无股性标签（未评级或不在族表）">—</span>'

    q = r.get('quad') or ''
    if q.startswith('上市不足'):
        return '<span class="tag cq cq-na" title="上市不满 120 个交易日或长期停牌，样本不足，不评级">—</span>'
    ref = r.get('ref') or 'fam'
    rn = r.get('ref_name') or ''
    if ref == 'dir':
        ref_txt = '参照=大方向「%s」' % rn
    elif ref == 'ind':
        ref_txt = '参照=行业「%s」（族相关不足 0.40）' % rn
    elif ref == 'mkt':
        ref_txt = '参照=全市场等权（无题材归属）'
    else:
        ref_txt = '族内'

    if q.startswith('弱相关') or q.startswith('独立'):
        tip = ('%s；与最相关的参照也只有 %.2f < 0.15，跟谁都不像（独立行情），不评级'
               % (ref_txt, r.get('corr') or 0))
        return '<span class="tag cq cq-na" title="%s">不评</span>' % esc(tip)

    cls, label = _CHAR_CLS.get(q, 'cq-na'), q
    tip = ('股性四象限（500 日，%s）：优=跟涨不跟跌，中=跟涨也跟跌，差=跟跌不跟涨，钝=都不跟；'
           'up_beta=%.2f dn_beta=%.2f 跟随度=%.2f 相关=%.2f 前后半一致=%s'
           % (ref_txt, r.get('up_beta') or 0, r.get('dn_beta') or 0, r.get('e') or 0,
              r.get('corr') or 0, '是' if r.get('stable') else '否'))
    weak = r.get('lowconf')
    if not r.get('stable') and q in ('优', '差'):
        tip += '；注意：优/差两档前后半一致性低，属弱结论'
        weak = True
    if r.get('short'):
        tip += '；上市不满 500 日，按实际可用天数算'
    if weak:
        cls += ' cq-wk'
    return '<span class="tag cq %s" title="%s">%s</span>' % (cls, esc(tip), esc(label))


def fnum(v, nd=2):
    return '-' if v is None else ('%.*f' % (nd, v))


PCT_BIG = 5.0   # 涨跌幅「大」档阈值（%）：|v| >= 5 记作大红 / 大绿


def pct_cls(v):
    """涨跌幅四档配色：大红(>=+5%) / 浅红(0~+5%) / 浅绿(-5%~0) / 大绿(<=-5%)。"""
    if v is None or v == 0:
        return 'flat'
    if v > 0:
        return 'up-h' if v >= PCT_BIG else 'up-l'
    return 'down-h' if v <= -PCT_BIG else 'down-l'


def pct_txt(v, nd=2, sign=True):
    if v is None:
        return '-'
    s = '%.*f%%' % (nd, v)
    return ('+' if sign and v > 0 else '') + s


def rate_cls(rate):
    if rate >= 85:
        return 'q1'
    if rate >= 70:
        return 'q2'
    if rate >= 50:
        return 'q3'
    return 'q4'


def bar(label, val, maxv, big=False):
    rate = 0 if not maxv else max(0, min(100, val / maxv * 100))
    q = rate_cls(rate)
    over = ' 超额' if val > maxv + 0.05 else ''
    return ('<div class="bar%s"><span class="lb">%s</span>'
            '<span class="tr"><span class="fl %s" style="width:%.1f%%"></span></span>'
            '<span class="vl mono">%s / %g%s</span></div>'
            % (' big' if big else '', esc(label), q, rate, fnum(val, 1), maxv, over))


def weekday(d):
    import datetime
    return WEEK[datetime.datetime.strptime(d, '%Y%m%d').weekday()]


# ---------- 各区块 ----------
def render_head(td, market, gen_at):
    prev = market.get('previous_trade_date')
    nxt = market.get('next_trade_date')
    d = datetime_fmt(td)
    chips = [
        ('数据日', td),
        ('生成时间', '%s CST' % (gen_at or '-')),
        ('上一交易日', prev or '-'),
        ('下一交易日', nxt or '-'),
    ]
    chip_html = ''.join(
        '<span class="chip%s">%s <b>%s</b></span>' % (' ok' if k == '数据日' else '', esc(k), esc(v))
        for k, v in chips)
    return (
        '<div class="hero">\n'
        '<h1>A股短线选股看板<span class="date">%s（%s）</span></h1>\n'
        '<div class="sub">数据源：ECS 线上管线 · stock-key10 bundle · 已核对为当日最新交付</div>\n'
        '<div class="hero-meta">%s</div>\n</div>\n' % (d, weekday(td), chip_html))


def datetime_fmt(td):
    return '%s-%s-%s' % (td[:4], td[4:6], td[6:8])


def theme_cell(r):
    mark = ' <span class="tag w" title="%s">待修正</span>' % esc(r.get('theme_reason') or '') \
        if r.get('theme_review') else ''
    if r.get('theme'):
        return esc(r['theme']) + mark
    return '<span class="tag gy">未入题材表</span>%s' % esc(r.get('sector') or '-')


def render_alert(narr):
    if not narr.get('alert_title') and not narr.get('alert_bullets'):
        return ''
    lis = ''.join('<li>%s</li>' % b for b in narr.get('alert_bullets') or [])
    if not lis:
        lis = '<li>%s</li>' % esc(narr.get('alert_title', ''))
    return ('<div class="alert"><div class="t">%s</div><ul>%s</ul></div>'
            % (esc(narr.get('alert_title', '提示')), lis))


def render_snap(env, regime=None):
    boxes = []
    for ix in env.get('major_indices') or []:
        r1 = ix.get('return_1d_pct')
        cls = pct_cls(r1)
        boxes.append(
            '<div class="sbox"><div class="k">%s</div>'
            '<div class="v mono %s">%s</div>'
            '<div class="d mono">MA20 %s · 5日 <span class="%s">%s</span> · %s</div></div>'
            % (esc(ix.get('name')), cls, fnum(ix.get('close')), fnum(ix.get('ma20')),
               pct_cls(ix.get('return_5d_pct')), pct_txt(ix.get('return_5d_pct')),
               esc(ix.get('trend') or '')))
    adv, dec, unc = env.get('advance_count'), env.get('decline_count'), env.get('unchanged_count')
    boxes.append(
        '<div class="sbox"><div class="k">涨 / 跌 / 平</div>'
        '<div class="v mono"><span class="up">%s</span> / <span class="down">%s</span> / '
        '<span class="flat">%s</span></div><div class="d mono">上涨占比 %s</div></div>'
        % (adv, dec, unc, fnum(env.get('advance_ratio_pct')) + '%'))
    med = env.get('market_median_return_1d_pct')
    boxes.append(
        '<div class="sbox"><div class="k">个股当日中位数</div>'
        '<div class="v mono %s">%s</div><div class="d">%s</div></div>'
        % (pct_cls(med), pct_txt(med), '赚钱效应为负' if (med or 0) < 0 else '赚钱效应为正'))
    am = env.get('above_ma20_ratio_pct')
    boxes.append(
        '<div class="sbox"><div class="k">站上 MA20 比例</div>'
        '<div class="v mono %s">%s%%</div><div class="d">%s</div></div>'
        % ('down' if (am or 0) < 50 else 'up', fnum(am), '不足半数' if (am or 0) < 50 else '过半'))
    boxes.append(
        '<div class="sbox"><div class="k">两市成交额</div>'
        '<div class="v mono">%s 亿</div><div class="d">市场量能</div></div>'
        % fnum(env.get('market_amount_yi'), 0))
    if isinstance(regime, dict) and regime.get('bear') is not None:
        try:
            cls_v = float(regime.get('close') or 0)
            ma_v = float(regime.get('ma120') if regime.get('ma120') is not None else (regime.get('ma60') or 0))
        except (TypeError, ValueError):
            cls_v, ma_v = 0.0, 0.0
        ma_lbl = 'MA120' if regime.get('ma120') is not None else 'MA60'
        dist = ((cls_v / ma_v - 1.0) * 100.0) if (cls_v and ma_v) else None
        if regime.get('bear'):
            boxes.append(
                '<div class="sbox"><div class="k">%s 牛熊模式</div>'
                '<div class="v down">熊市模式</div>'
                '<div class="d mono">中证1000 %s &lt; %s %s（%s）· 低位初筛</div></div>'
                % (ma_lbl, fnum(cls_v, 0), ma_lbl, fnum(ma_v, 0), pct_txt(dist) if dist is not None else '—'))
        else:
            boxes.append(
                '<div class="sbox"><div class="k">%s 牛熊模式</div>'
                '<div class="v up">牛市模式</div>'
                '<div class="d mono">中证1000 %s ≥ %s %s（%s）· 追强初筛+rs3重排</div></div>'
                % (ma_lbl, fnum(cls_v, 0), ma_lbl, fnum(ma_v, 0), pct_txt(dist) if dist is not None else '—'))
    else:
        boxes.append(
            '<div class="sbox"><div class="k">MA120 牛熊模式</div>'
            '<div class="v flat">牛熊开关未就绪</div>'
            '<div class="d">默认回退熊市低位初筛</div></div>')
    sent = ((regime.get('sentiment') if isinstance(regime, dict) else None)
            or (env.get('sentiment') if isinstance(env, dict) else None))
    if isinstance(sent, dict) and sent.get('lu') is not None and sent.get('ld') is not None:
        try:
            _lu = int(sent['lu'])
            _ld = int(sent['ld'])
        except (TypeError, ValueError):
            _lu, _ld = None, None
        if _lu is not None and _ld is not None:
            _s5 = sent.get('sent_ratio_5d')
            _prem = sent.get('prev_lu_prem')
            _s5_txt = ('%+.2f' % float(_s5)) if _s5 is not None else '—'
            _prem_txt = ('%+.2f%%' % float(_prem)) if _prem is not None else '—'
            _stag = ''
            _is_bear = bool(isinstance(regime, dict) and regime.get('bear'))
            if _is_bear and _s5 is not None and float(_s5) >= 0.82:
                _stag = ' · 熊市偏过热'
            elif _ld >= 30:
                _stag = ' · 跌停冰点'
            elif _lu >= 100:
                _stag = ' · 涨停潮'
            boxes.append(
                '<div class="sbox"><div class="k">短线情绪温度计</div>'
                '<div class="v mono"><span class="up">涨停 %d</span> / <span class="down">跌停 %d</span></div>'
                '<div class="d mono">5日情绪比 %s · 昨涨停溢价 %s%s</div></div>'
                % (_lu, _ld, _s5_txt, _prem_txt, esc(_stag)))
    boxes.append(
        '<div class="sbox"><div class="k">市场阶段 / 姿态</div>'
        '<div class="v" style="color:var(--warn)">%s / %s</div>'
        '<div class="d">仅作环境参考（不作仓位建议）</div></div>'
        % (esc(env.get('phase') or '-'), esc(env.get('posture') or '-')))
    return '<h2>一、市场快照</h2>\n<div class="snap">%s</div>' % ''.join(boxes)


def _fmt_lhb_amt(net_wan):
    if net_wan is None:
        return ''
    try:
        v = abs(float(net_wan))
    except (TypeError, ValueError):
        return ''
    if v >= 1e4:
        return '%.2f 亿元' % (v / 1e4)
    return '%.0f 万元' % v


def pick_tags(r, extra):
    _sf_name = subfamily_of(r.get('code'))
    t = ['<span class="tag">%s</span>' % (esc(_sf_name) if _sf_name
                                         else (esc(r['theme']) if r.get('theme')
                                               else '行业：%s' % esc(r.get('sector') or '-')))]
    if r.get('theme_review'):
        t.append('<span class="tag w">题材待修正：%s</span>' % esc(r.get('theme_reason') or ''))
    kr = r.get('kf_ratio')
    ky = r.get('kf_yoy')
    _kf_warned = False
    if kr is not None and r.get('np') and r['np'] > 0 and kr < 0.6:
        tip = ('扣非同比 %s%% · 扣非ROE %s%%'
               % (fnum(ky, 1) if ky is not None else 'NA', fnum(r.get('roe_kf'), 2)))
        t.append('<span class="tag w" title="%s">一次性收益抬高利润 −%d（%s）</span>'
                 % (esc(tip), r.get('kf_pen') or 0,
                    '主业改善' if (ky is not None and ky > 0) else '主业下滑'))
        _kf_warned = True
    elif r.get('kf_pen') and not r.get('risk_flag'):
        t.append('<span class="tag w">利润质量 −%d</span>' % (r.get('kf_pen') or 0))
        _kf_warned = True
    if r.get('risk_flag'):
        t.append('<span class="tag w" title="%s">观察池标记：%s（不影响评分）</span>'
                 % (esc(r.get('risk_reason') or ''), esc(r['risk_flag'])))
    if r.get('high_knife'):
        t.append('<span class="tag w" title="股价高出 MA20 ≥ 2×ATR（纯事实描述，不降级不建议回避）">'
                 '高位飞刀</span>')
    if r.get('crowd_pen'):
        t.append('<span class="tag w" title="年涨幅 %s%% · ATR %s%% · 距MA20 %s">拥挤扣分 −%d（%s）</span>'
                 % (fnum(r.get('r250'), 0), fnum(r.get('atrp'), 1), fnum(r.get('dma')),
                    r['crowd_pen'], esc(r.get('crowd_tag') or '')))
    if r.get('bear_pen'):
        t.append('<span class="tag w">熊市扣分 −%d（%s）</span>'
                 % (int(round(float(r['bear_pen']))), esc(r.get('bear_tag') or '')))
    if SHOW_LHB_INST_TAG and r.get('lhb_inst3_sell'):
        _amt = _fmt_lhb_amt(r.get('lhb_inst3_net_wan'))
        _days = r.get('lhb_inst3_days') or []
        _d_txt = ('上榜日：%s；' % '、'.join(str(x) for x in _days)) if _days else ''
        _a_txt = ('累计净卖出 %s；' % _amt) if _amt else ''
        _tip = ('近 3 个交易日龙虎榜「机构专用」席位%s%s'
                'Phase 3B 双池回测：78池 Top1 fwd2 +0.08%%/p05 −10.38%%，192池 −1.03%%/p05 −15.33%%；'
                '纯展示警示，不改打分与排序（铁律 B6）' % (_a_txt, _d_txt))
        t.append('<span class="tag lhb-sell" title="%s">⚠ 近3日龙虎榜机构净卖</span>' % esc(_tip))
    if r.get('rot_stage') == '首涨':
        t.append('<span class="tag b" title="题材等权日收益首日转正">题材首涨</span>')
    if r.get('stage_flag'):
        t.append('<span class="tag w" title="%s">末端风险</span>' % esc(r['stage_flag']))
    for e in extra or []:
        t.append('<span class="tag w">%s</span>' % esc(e))
    return ''.join(t)


def pick_ops(r):
    try:
        close = float(r.get('close') or 0)
    except (TypeError, ValueError):
        close = 0.0
    try:
        atrp = float(r.get('atr') or 0)
    except (TypeError, ValueError):
        atrp = 0.0
    try:
        dma = float(r.get('dma') or 0)
    except (TypeError, ValueError):
        dma = 0.0
    atr = close * atrp / 100.0
    ma20 = close - dma * atr
    if atrp > 0:
        atrp_eff = min(atrp, 15.0)
        t1_pct = round(math.sqrt(2.0) * atrp_eff, 1)
        t2_pct = round(math.sqrt(5.0) * atrp_eff, 1)
        t1_sub = '2日波幅 (√2×ATR)'
        t2_sub = '5日波幅 (√5×ATR)'
        t1_tip = ('依据个股近14日波幅 ATR14=%.1f%% × √2（对应 fwd2 期限 1 倍标准波幅上沿），'
                  '替代旧版固定 +6%%；仅作空间参考，不作强制止盈（铁律 B5 防砍右尾）' % atrp_eff)
        t2_tip = ('依据个股近14日波幅 ATR14=%.1f%% × √5（对应 fwd5 期限 1 倍标准波幅上沿），'
                  '替代旧版固定 +12%%；仅作空间参考，不作强制止盈（铁律 B5 防砍右尾）' % atrp_eff)
    else:
        t1_pct, t2_pct = 6.0, 12.0
        t1_sub = '默认参考'
        t2_sub = '默认参考'
        t1_tip = '缺少 ATR14 数据，回退默认 +6% 空间参考；仅作参考，不作强制止盈（铁律 B5 防砍右尾）'
        t2_tip = '缺少 ATR14 数据，回退默认 +12% 空间参考；仅作参考，不作强制止盈（铁律 B5 防砍右尾）'
    t1 = fnum(close * (1.0 + t1_pct / 100.0)) if close > 0 else '—'
    t2 = fnum(close * (1.0 + t2_pct / 100.0)) if close > 0 else '—'
    return {
        'ma20': fnum(ma20), 'atr': fnum(atr) + ' (%.1f%%)' % atrp,
        'stop': fnum(close - 1.2 * atr),
        'stop_pct': pct_txt(-1.2 * atrp if close else 0),
        't1': t1, 't1_pct': '+%.1f%%' % t1_pct, 't1_sub': t1_sub, 't1_tip': t1_tip,
        't2': t2, 't2_pct': '+%.1f%%' % t2_pct, 't2_sub': t2_sub, 't2_tip': t2_tip,
    }


def theme_line(r):
    """题材层面近况一行（2026-12-24 用户指令新增）。

    全部取自已有字段，**不新增任何判据**：
      题材名 rot_theme｜状态 rot_state｜今日 rot_ret1｜5日 rot_ret5｜
      热度排名 rot_rank ÷ 全市场题材数｜热度分位 rot_heat_pct｜
      主线判定 = rot_cluster 是否落在 rotation.mainline 的 confirmed / emerging 名单。
    """
    th = r.get('rot_theme') or r.get('sub_family')
    if not th:
        return ''
    st = r.get('rot_state') or '-'
    ctx = _ML_CTX
    n_th = ctx.get('n_themes') or 0
    rk = r.get('rot_rank')
    hp = r.get('rot_heat_pct')
    cl = r.get('rot_cluster')
    if cl and cl in (ctx.get('confirmed') or ()):
        ml, ml_cls = '真主线', 'b'
    elif cl and cl in (ctx.get('emerging') or ()):
        ml, ml_cls = '主线萌芽', 'b'
    else:
        ml, ml_cls = '非主线', 'gy'
    parts = ['<b>%s</b>' % esc(th)]
    parts.append('<span class="tag %s" title="%s">%s</span>'
                 % (STATE_CLS.get(st, 'gy'), esc(STATE_TIP.get(st, '题材轮动状态')), esc(st)))
    parts.append('<span class="mono" title="该题材今日等权涨跌幅">今日 <span class="%s">%s</span></span>'
                 % (pct_cls(r.get('rot_ret1')), pct_txt(r.get('rot_ret1'))))
    parts.append('<span class="mono" title="该题材近 5 日等权涨跌幅">5日 <span class="%s">%s</span></span>'
                 % (pct_cls(r.get('rot_ret5')), pct_txt(r.get('rot_ret5'))))
    if rk:
        parts.append('<span class="mono" title="题材热度排名 ÷ 全市场题材总数；'
                     '热度分位 = 该题材热度在全部题材中的百分位，越大越热">'
                     '热度 %s%s</span>'
                     % (('%d' % rk) if not n_th else ('%d/%d' % (rk, n_th)),
                        ('（分位 %.0f%%）' % (float(hp) * 100)) if hp is not None else ''))
    parts.append('<span class="tag %s" title="主线判定：由相对收益、上涨持续性、MA20 广度、'
                 '近 20 日新高扩散和龙头强度共同判定，仅作观察，不改权重">%s</span>' % (ml_cls, ml))
    return ('<div class="thm"><span class="k">题材近况</span>%s</div>' % ' · '.join(parts))


def weak_top1_banner(r):
    """2026-12-27: Top1 弱势比惨红字警示（仅展示提醒，不改打分）。"""
    mf5 = r.get('mf5v')
    m5 = r.get('mom5') if r.get('mom5') is not None else r.get('r5')
    dma = r.get('dma')
    if mf5 is None or m5 is None or dma is None:
        return ''
    try:
        mf5_f, m5_f, dma_f = float(mf5), float(m5), float(dma)
    except (TypeError, ValueError):
        return ''
    if mf5_f < 0 and m5_f < 0 and dma_f < 0:
        return (
            '<div style="background:#fef2f2;border-left:4px solid #dc2626;color:#991b1b;'
            'padding:8px 12px;margin:0 0 10px;border-radius:6px;font-size:13px;line-height:1.5">'
            '<b>⚠ 弱势比惨警示：</b>今日 TOP1 近5日下跌（%s%%）、主力5日净流出（%s%%市值）且收盘跌破 MA20（dma=%s），'
            '属普跌矮子拔将军，次日谨慎介入（仅警示，不改打分）。</div>'
            % (fnum(m5_f, 2), fnum(mf5_f, 3), fnum(dma_f, 2))
        )
    return ''


def lhb_inst_banner(r):
    """2026-12-30: Phase 3B B6 纯展示红字警示条（仅 Top1 命中时渲染，不改打分/排序，严守 B5/B6）。"""
    if not (SHOW_LHB_INST_TAG and r.get('lhb_inst3_sell')):
        return ''
    _amt = _fmt_lhb_amt(r.get('lhb_inst3_net_wan'))
    _days = r.get('lhb_inst3_days') or []
    _amt_txt = (' %s' % _amt) if _amt else ''
    _days_txt = ('（上榜日：%s）' % '、'.join(esc(str(x)) for x in _days)) if _days else ''
    return (
        '<div class="lhb-banner">'
        '<b>⚠ 近 3 日龙虎榜机构净卖警示：</b>近 3 个交易日「机构专用」席位累计净卖出%s%s；'
        'Phase 3B 双池回测提示此类 Top1 左尾风险显著偏大（78 池 p05 −10.38%% / 192 池 p05 −15.33%%），'
        '仅作展示警示，不改打分与排序。</div>'
        % (esc(_amt_txt), _days_txt)
    )


def top1_exec_tags(r):
    """2026-12-27: 方向 1（Phase 1A 双池回测）Top1 头部执行标记（纯展示，不改打分）。"""
    return (
        '<span class="tag ex-buy" title="方向1双池回测（78池+192池）：T+1集合竞价/开盘直买完胜等VWAP均价（−0.36%~−0.75%）与等尾盘（−0.59%~−1.18%）">T+1 开盘直买</span>'
        '<span class="tag ex-ban" title="方向1双池回测：挂开盘下方 −1%/−2% 限价低吸存在严重逆向选择（放跑大牛、专接弱票，缺口 +4.5%~+7.2%），12/12闭环全负">禁低吸/禁等尾盘</span>'
    )


def top1_exec_bar(r):
    """2026-12-27: 方向 1（Phase 1A 双池回测）Top1 次日 9:25 价格参考标尺（纯展示，不改打分）。"""
    close = r.get('close')
    close_f = None
    if close is not None:
        try:
            v = float(close)
            if v > 0:
                close_f = v
        except (TypeError, ValueError):
            close_f = None
    if close_f is not None:
        p_m2 = fnum(close_f * 0.98)
        p_p5 = fnum(close_f * 1.05)
        pills = (
            '<span class="tag b" title="方向1双池验证：低开 &lt; −2% 在熊市双池胜率 67~78%（fwd2 +1.8%~+4.5%）、牛市双池同向正超额，不怂直接开盘买">低开黄金坑 ≤ {m2} (−2%)</span>'
            '<span class="tag" title="方向1双池验证：含平开与 [+2%,+5%) 高开均直接开盘买；机械高开换买 Top2 双池均未过关">常规直买 {m2}–{p5}</span>'
            '<span class="tag ex-warn" title="方向1去偏警示：非一字高开 ≥ +5% 在去偏 192 池牛市 fwd2 −2.01% / 左尾 −17.07%，双池当日 O→C 转负；不机械换票但须防高开分歧">高开警惕 ≥ {p5} (+5%非一字)</span>'
            '<span class="tag gy" title="集合竞价即封死一字涨停无法按开盘价成交（回测已剔除），不追排">一字板不排</span>'
        ).format(m2=p_m2, p5=p_p5)
    else:
        pills = (
            '<span class="tag b" title="方向1双池验证：低开 &lt; −2% 在熊市双池胜率 67~78%（fwd2 +1.8%~+4.5%）、牛市双池同向正超额，不怂直接开盘买">低开黄金坑 &lt;−2%</span>'
            '<span class="tag" title="方向1双池验证：含平开与 [+2%,+5%) 高开均直接开盘买；机械高开换买 Top2 双池均未过关">常规直买 −2%~+5%</span>'
            '<span class="tag ex-warn" title="方向1去偏警示：非一字高开 ≥ +5% 在去偏 192 池牛市 fwd2 −2.01% / 左尾 −17.07%，双池当日 O→C 转负；不机械换票但须防高开分歧">高开警惕 ≥+5%非一字</span>'
            '<span class="tag gy" title="集合竞价即封死一字涨停无法按开盘价成交（回测已剔除），不追排">一字板不排</span>'
        )
    return '<div class="exec"><span class="k">T+1执行</span>%s</div>' % pills


def render_pick(r, i, narr, bull_rs=False):
    nd = (narr.get('picks') or {}).get(r['code']) or {}
    chg = r.get('chg')
    ops = pick_ops(r)
    _etags = top1_exec_tags(r) if (i == 1 and SHOW_TOP1_EXEC_TAGS) else ''
    _seg = (r.get('seg') or '').strip()
    _code_txt = esc(r.get('code')) + ((' · ' + esc(_seg)) if (_seg and _seg != '-') else '')
    hd = (
        '<div class="pick-hd"><span class="rank%s">%d</span>'
        '<span class="pname">%s</span><span class="pcode mono">%s</span>%s'
        '<span style="margin-left:auto" class="mono">收 %s <span class="%s">%s</span></span></div>'
        % (' g' if i == 1 else '', i, esc(r.get('name')), _code_txt,
           pick_tags(r, nd.get('tags_extra')) + _etags,
           fnum(r.get('close')), pct_cls(chg), pct_txt(chg)))
    b1 = (bar('资金流', r.get('smf', 0), 20, True) + bar('基本面', r.get('sf', 0), 10, True)
          + bar('5日动量', r.get('sm5', 0), 12.5, True) + bar('技术', r.get('st', 0), 20, True)
          + bar('市值适配', r.get('smv', 0), 10, True)
          + bar('细分族强度', r.get('sf_boost') or 0, 15, True)
          + (bar('题材内相对强势', r.get('srs', 0), 30, True) if r.get('srs') else ''))
    b2 = (bar('技术总分', r.get('tech', 0), 30) + bar('结构健康', r.get('sh') or 0, 3)
          + bar('趋势结构', r.get('tsc') or 0, 8) + bar('量价', r.get('vp', 0), 6)
          + bar('市场契合', r.get('mf', 0), 5) + bar('相对强度', r.get('mrs', 0), 5))
    sec = (
        '<div class="sec"><div class="hd">核心买入逻辑</div>%s</div>'
        '<div class="sec"><div class="hd">主要风险</div>%s</div>'
        % (clamp('<p>%s</p>' % (nd.get('logic') or esc(r.get('fact') or '（待补充）'))),
           clamp('<p>%s</p>' % (nd.get('risk') or '（待补充）'))))
    op = ('<div class="ops">'
          '<div class="op" title="%s"><div class="k">目标位 1 · %s</div>'
          '<div class="v mono up">%s (%s)</div></div>'
          '<div class="op" title="%s"><div class="k">目标位 2 · %s</div>'
          '<div class="v mono up">%s (%s)</div></div>'
          '</div>' % (ops['t1_tip'], ops['t1_sub'], ops['t1'], ops['t1_pct'],
                      ops['t2_tip'], ops['t2_sub'], ops['t2'], ops['t2_pct']))
    fals = ('<div class="falsify"><b>证伪条件：</b>%s</div>'
            % (nd.get('falsify') or ('收盘有效跌破 <b>%s</b>，或次日放量下跌且收盘价低于 VWAP 1%% 以上'
                                     '——任一出现即离场。' % ops['stop'])))
    pens = []
    if r.get('crowd_pen'):
        pens.append('拥挤度−%d' % int(round(float(r['crowd_pen']))))
    if r.get('kf_pen'):
        pens.append('利润质量−%d' % int(round(float(r['kf_pen']))))
    if r.get('bear_pen'):
        pens.append('熊市−%d' % int(round(float(r['bear_pen']))))
    _pen_txt = (' · 已扣 ' + '、'.join(pens)) if pens else ''
    _gross = ((r.get('smf') or 0) + (r.get('sf') or 0) + (r.get('sm5') or 0)
              + (r.get('st') or 0) + (r.get('smv') or 0) + (r.get('sf_boost') or 0))
    _sfn = r.get('sub_family')
    crowd = ('<div class="note">总分 = 五维 %s + 细分族 %s = %s%s</div>'
             % (fnum(_gross - (r.get('sf_boost') or 0), 1), fnum(r.get('sf_boost') or 0, 1),
                fnum(_gross, 1), (' − ' + '、'.join(pens)) if pens else ''))
    _mf1v, _mf5v = r.get('mf1v'), r.get('mf5v')
    if _mf1v is not None or _mf5v is not None:
        crowd += ('<div class="note">主力资金：当日净流入 %s%% 市值 / 近 5 日 %s%%（大单+特大单净额 ÷ 总市值）；'
                  '位置60 = %s（<b>仅展示，2026-11-04 起不计分</b>，池内 IC≈0）</div>'
                  % (fnum(_mf1v, 3), fnum(_mf5v, 3), fnum(r.get('sp'), 1)))
    else:
        crowd += ('<div class="note">主力资金：<b>本股无资金流数据</b>，资金流项按中性 10 分计（20×0.5）；'
                  '位置60 = %s（仅展示，不计分）</div>' % fnum(r.get('sp'), 1))
    if _sfn:
        crowd += ('<div class="note">所属细分族：<b>%s</b>（%s／%s），5 日 %s</div>'
                  % (esc(_sfn), esc(r.get('sub_family_parent') or '-'),
                     esc(r.get('sub_family_direction') or '-'),
                     pct_txt(r.get('sub_ret5')) if r.get('sub_ret5') is not None else '—'))
    else:
        crowd += '<div class="note">该股不在细分族体系内（未覆盖 36%），细分族项按中性 7.5 分计（15×0.5），不奖不罚</div>'
    # 2026-12-27：排序分拆解改用 .score-sub，避免被 strip_aux_notes 误删；同时透出牛市 rs3 重排标记
    _tot = r.get('total') or 0
    _rot = r.get('srot') or 0
    _srs = r.get('srs') or 0
    _trot = r.get('total_rot')
    _rs_tag = ''
    if bull_rs and r.get('rs3') is not None:
        _orig_rk = r.get('rank_before_rs')
        _mv_txt = (' · 原#%d→#%d' % (_orig_rk, i)) if (_orig_rk and _orig_rk != i) else ''
        _rs_tag = (' <span class="tag b" title="牛市模式（中证1000≥MA120）Top5内按个股3日−板块3日(rs3)决胜重排">'
                   '牛市rs3 %+.1f%%%s</span>' % (float(r['rs3']), _mv_txt))
    _rc = rate_cls(min(100, 100.0 * _tot / 87.5))
    if _trot is not None and (_rot or _srs):
        _rot_lbl = ('题材强势 %s' % fnum(_srs, 1)) if _srs else ('题材热度 %s' % fnum(_rot, 1))
        _score_h3 = ('<h3>排序分 <b class="mono %st">%s</b>'
                     '<span class="score-sub">综合 %s/87.5 + %s%s</span>%s</h3>'
                     % (_rc, fnum(_trot, 1), fnum(_tot, 1), _rot_lbl, _pen_txt, _rs_tag))
    else:
        _score_h3 = ('<h3>综合评分 <b class="mono %st">%s</b>'
                     '<span class="score-sub">满分 87.5%s</span>%s</h3>'
                     % (_rc, fnum(_tot, 1), _pen_txt, _rs_tag))
    _b2 = '<h3>六维技术评分（上游口径）</h3><div class="bars">%s</div>' % b2
    _detail = ''
    if SHOW_PICK_SCORE_DETAIL:
        _detail = ('<div class="grid2"><div>%s<div class="bars">%s</div>%s</div>'
                   '<div>%s</div></div>'
                   % (_score_h3, b1,
                      fold('评分明细与口径说明', crowd, 'fold-in'),
                      fold('六维技术评分（上游口径）', _b2, 'fold-in')))
    else:
        _detail = _score_h3
    _thm = theme_line(r) if SHOW_PICK_THEME_LINE else ''
    _exec = top1_exec_bar(r) if (i == 1 and SHOW_TOP1_EXEC_TAGS) else ''
    _sec = sec if SHOW_PICK_LOGIC else ''
    _weak = weak_top1_banner(r) if i == 1 else ''
    _lhb_warn = lhb_inst_banner(r) if i == 1 else ''
    _fals = fals if SHOW_PICK_FALSIFY else ''
    body = ('<div class="pick-bd">%s%s%s%s%s%s%s%s</div>'
            % (_weak, _lhb_warn, _detail, _thm, _exec, _sec, op, _fals))
    return '<div class="pick">%s%s</div>\n' % (hd, body)


ROT_RENDER_MARK_20261015 = True
STATE_CLS = {'\u52a0\u901f': 'b', '\u542f\u52a8': 'b', '\u5ef6\u7eed': '',
             '\u8f6c\u8dcc': 'w', '\u9000\u6f6e': 'gy', '\u9707\u8361': 'gy', '-': 'gy'}
STATE_TIP = {
    '\u52a0\u901f': '\u4eca\u65e5\u6da8\u5e45\u6392\u540d\u524d 20%\u4e14\u52a0\u901f\u5ea6\u6392\u540d\u524d 20%\uff1a\u6da8\u52bf\u6b63\u5728\u52a0\u5feb',
    '\u542f\u52a8': '\u4eca\u65e5\u5f3a\u4f46\u8fd1 3 \u65e5\u6392\u540d\u4e0d\u9ad8\uff1a\u521a\u521a\u542f\u52a8',
    '\u5ef6\u7eed': '\u4eca\u65e5\u4e0e\u8fd1 3 \u65e5\u5747\u5c45\u524d 40%\uff1a\u6da8\u52bf\u5ef6\u7eed',
    '\u8f6c\u8dcc': '\u8fd1 5 \u65e5\u4ecd\u6da8\u4f46\u4eca\u65e5\u8f6c\u8dcc\uff1a\u9996\u6b21\u56de\u8c03\uff0c\u56de\u6d4b\u4e2d\u5e76\u975e\u7acb\u5373\u89c1\u9876',
    '\u9000\u6f6e': '\u8fd1 3 \u65e5\u6392\u540d\u57ab\u5e95 20%\uff1a\u8f6e\u52a8\u5df2\u8d70\u5b8c',
    '\u9707\u8361': '\u65e0\u660e\u786e\u8f6e\u52a8\u4fe1\u53f7',
}


def rot_state_tag(st):
    st = st or '-'
    return '<span class="tag %s" title="%s">%s</span>' % (
        STATE_CLS.get(st, 'gy'), esc(STATE_TIP.get(st, '')), esc(st))


STAGE_CLS = {'首涨': 'b', '回落': 'gy', '退潮': 'gy', '转跌': 'w'}


def stage_txt(r):
    """题材阶段短文字：首涨 / 连涨N天 / 连涨N天·末端。"""
    stg = r.get('rot_stage')
    if not stg or stg == '-':
        return ''
    if stg.endswith('末端') or r.get('rot_topping'):
        return stg + ' ⚠'
    return stg


def _g(r, *keys, **kw):
    """兼容两套字段名：题材快照用 stage/topping/up_streak/run_gain，个股用 rot_* 前缀。"""
    d = kw.get('default')
    for k in keys:
        v = r.get(k)
        if v not in (None, '', 0) or (d is None and v == 0):
            return v
    return d


def rot_stage_tag(r):
    # 题材快照（hot_top10）= stage/topping/up_streak/run_gain；个股候选 = rot_* 前缀
    stg = _g(r, 'rot_stage', 'stage', default='-') or '-'
    if stg == '-':
        return '<span class="tag gy">-</span>'
    streak = _g(r, 'rot_streak', 'up_streak', default=0) or 0
    run = _g(r, 'rot_run_gain', 'run_gain', default=0) or 0
    if _g(r, 'rot_topping', 'topping', 'topping_risky', default=False):
        return ('<span class="tag w" title="连涨 %s 天，本轮 +%s%%；'
                '震荡/下跌行情中趋势末端板块容易买在高点">%s ⚠</span>'
                % (streak, fnum(run, 1), esc(stg)))
    key = ('b' if stg == '首涨' else ('gy' if stg in ('回落', '退潮', '转跌') else ''))
    tip = '连涨 %s 天，本轮 %s%%' % (streak, fnum(run, 1))
    return '<span class="tag %s" title="%s">%s</span>' % (key, esc(tip), esc(stg))



def sub_stage(sub):
    """细分族阶段推断：首涨/连涨/末端/退潮，用 ret1/ret5/ret20 关系。"""
    r1 = sub.get('ret1') or 0
    r5 = sub.get('ret5') or 0
    r20 = sub.get('ret20') or 0
    if r5 < 0:
        return '退潮' if r20 < 0 else '回落'
    if r20 >= 10 and r1 < 0:
        return '末端'
    if r1 >= 0 and r20 < 0:
        return '首涨'
    if r5 >= 5:
        return '连涨'
    return '震荡'


def render_events(ev):
    """事件驱动题材备注（AI 生成，仅供展示，不进打分）。

    数据来源：云端自动化每日用检索引擎生成的 data_dir/event_driven.json。
    硬校验：theme + catalyst + source_url(http) 三者缺一即丢弃该条，防止幻觉条目上板。
    """
    items = []
    for x in (ev.get('items') or []):
        if not isinstance(x, dict):
            continue
        theme = (x.get('theme') or '').strip()
        cat = (x.get('catalyst') or '').strip()
        url = (x.get('source_url') or '').strip()
        if not theme or not cat or not url.startswith('http'):
            continue
        items.append({**x, 'theme': theme, 'catalyst': cat, 'source_url': url})
    if not items:
        return ''
    rows = []
    for x in items[:6]:
        conf = x.get('confidence')
        conf_txt = ('%.0f%%' % (float(conf) * 100)) if isinstance(conf, (int, float)) else '-'
        rows.append('<tr><td>' + esc(x['theme']) + '</td>'
                    '<td>' + esc(x.get('direction') or '-') + '</td>'
                    '<td>' + esc(x.get('type') or '事件') + '</td>'
                    '<td>' + esc(x['catalyst']) + '</td>'
                    '<td class="r mono">' + conf_txt + '</td>'
                    '<td><a href="' + esc(x['source_url']) + '" target="_blank" rel="noopener">'
                    + esc(x.get('source_title') or '信源') + '</a></td>'
                    '<td>' + esc(x.get('falsify') or '-') + '</td></tr>')
    out = ['<div class="sub" style="margin:14px 0 6px"><b>事件驱动备注（AI 检索生成，仅参考）</b>'
           + str(len(items)) + ' 条</div>',
           '<table><tr><th>题材</th><th>方向</th><th>类型</th><th>驱动逻辑</th>'
           '<th class="r">置信度</th><th>信源</th><th>证伪条件</th></tr>'
           + ''.join(rows) + '</table>',
           '<div class="note"><b>怎么用：</b>这一块是每日生成看板时由 AI 检索公开信源补充的'
           '<b>题材催化剂</b>，用来解释"为什么涨"，<b>不参与打分、不改变 Top5</b>。'
           '每条都必须有可点开的信源；没有信源的题材不会被列出。'
           '置信度是 AI 自评，仅供参考；证伪条件一旦出现即视为该逻辑失效。</div>']
    return '\n'.join(out)


def render_start59(ice, subs_all):
    """题材启动：5–9% 温和启动（§6.19 最优档），替代原「细分族最强10/最弱10」。

    口径：冰点骤升（前日上涨占比<20% + 当日>50% + 当日均涨>0）
          且 当日族内最高涨幅 落在 5%~9%。
    当日无信号时回溯最近一个有信号的交易日（看板兜底）。
    """
    if not ice:
        return ''
    today = ice.get('start_59')
    if today is None:
        # 兼容旧版 icepoint_scan（无 start_59 字段）：从 bursts 里按 band 现算
        today = [b for b in (ice.get('bursts') or []) if b.get('band') == '5to9']
    fallback = [] if today else (ice.get('recent_59') or [])
    rows_src = today or fallback
    lsd = ice.get('last_start_date') or ''
    cnt = ice.get('counts') or {}
    if not rows_src and not ice.get('trade_date'):
        return ''
    ret5 = {}
    for sb in (subs_all or []):
        if sb.get('sub') is not None:
            ret5[sb['sub']] = sb.get('ret5')

    def _row(b):
        r5 = ret5.get(b.get('sub'))
        return ('<tr><td>' + esc(b.get('sub')) + '</td>'
                '<td>' + esc(b.get('direction') or '') + '</td>'
                '<td class="r mono">' + str(b.get('n_members') or 0) + '</td>'
                '<td class="r mono">' + ('%.0f%%' % ((b.get('prev_up_share') or 0) * 100)) + '</td>'
                '<td class="r mono">' + ('%.0f%%' % ((b.get('cur_up_share') or 0) * 100)) + '</td>'
                '<td class="r mono ' + pct_cls(b.get('cur_mean_ret')) + '">'
                + pct_txt(b.get('cur_mean_ret')) + '</td>'
                '<td class="r mono ' + pct_cls(b.get('max_pct')) + '">'
                + pct_txt(b.get('max_pct')) + '</td>'
                '<td>' + esc((b.get('max_name') or '') + ' ' + (b.get('max_code') or '')) + '</td>'
                '<td class="r mono ' + pct_cls(r5) + '">' + pct_txt(r5) + '</td></tr>')

    head = ('<div class="tw"><table><tr><th>细分族</th><th>大方向</th><th class="r">成员</th>'
            '<th class="r">前日占比</th><th class="r">当日占比</th>'
            '<th class="r">当日均涨</th><th class="r">族内最高</th>'
            '<th>领涨股</th><th class="r">族5日</th></tr>')

    out = []
    if rows_src:
        if today:
            out.append('<div class="sub" style="margin:12px 0 6px">'
                       '<b>题材启动 · 温和档（5–9%）' + str(len(rows_src)) + ' 个</b></div>')
        else:
            snap = (lsd[:4] + '-' + lsd[4:6] + '-' + lsd[6:8]) if len(lsd) == 8 else (lsd or '-')
            out.append('<div class="sub" style="margin:12px 0 6px;background:var(--warnbg);'
                       'border-left:4px solid var(--warn);border-radius:6px;padding:9px 12px">'
                       '<b>题材启动 · 温和档</b>｜今日无信号，以下为 <b>' + esc(snap) + '</b> 快照'
                       '<span style="display:block;margin-top:3px;font-size:12px;color:var(--warn)">'
                       '表内「前日占比 / 当日占比 / 当日均涨 / 族内最高 / 领涨股」均为 '
                       + esc(snap) + ' 数据；「族5日」为今日滚动值。</span></div>')
        out.append(head + ''.join(_row(b) for b in rows_src[:15]) + '</table></div>')
        if len(rows_src) > 15:
            out.append('<div class="note">仅显示当日均涨幅前 15 个，共 ' + str(len(rows_src))
                       + ' 个。</div>')
    else:
        out.append('<div class="sub" style="margin:12px 0 6px">'
                   '<b>题材启动 · 温和档（5–9%）</b>：今日与近 5 日均无符合的细分族</div>')
    out.append('<div class="note"><b>为什么只列 5–9%：</b>「启动」= 冰点骤升（前一日上涨占比'
               '&lt;20%、当日&gt;50% 且均涨转正），再要求<b>当日族内最高涨幅落在 5%–9%</b>。'
               '回测 6192 个启动事件：这一档后续最好（5 日超额 +0.65%、10 日 +1.34%、胜率 60.2%），'
               '温和上涨说明资金在吸筹、还有空间；涨停级（&ge;15%）反而最差（10 日仅 +0.20%），'
               '当日已把情绪打满。<b>本区只观察，不进 Top5、不参与打分。</b>'
               '今日分布：冰点骤升 ' + str(cnt.get('bursts', 0)) + ' 个（5–9% 温和 '
               + str(cnt.get('start_59', 0)) + ' / &ge;9% 过热 ' + str(cnt.get('over9', 0))
               + ' / &lt;5% 弱势 ' + str(cnt.get('under5', 0)) + '）。</div>')
    return '\n'.join(out)


def _eval_early_radar_day(mkt1, cur_rows, prev_rows):
    """单日评估 A 表 259 细分族双轨 T0 早期独立强板块雷达（零板块硬编码）。

    轨 ① 弱市逆势：mkt1<=+0.5%, ret1>=+1.5%, ex1>=+2.5%, up_share>=70%, ret10<=20%
    轨 ② 冰点骤升：前日 up_share<25% -> 当日 up_share>=70%, ret1>=+2.0%, ex1>=+2.5%, ret10<=20%
    """
    hits = []
    for r in (cur_rows or []):
        if not isinstance(r, dict) or r.get('insufficient'):
            continue
        if (r.get('n_members') or 0) < 5:
            continue
        sub = r.get('sub') or ''
        if not sub:
            continue
        r1 = r.get('ret1')
        up = r.get('up_share')
        r10 = r.get('ret10')
        if r1 is None or up is None or r10 is None:
            continue
        ex1 = r1 - mkt1
        pr = (prev_rows or {}).get(sub)
        prev_up = pr.get('up_share') if isinstance(pr, dict) else None
        r1_hit = (mkt1 <= 0.5 and r1 >= 1.5 and ex1 >= 2.5 and up >= 70.0 and r10 <= 20.0)
        r2_hit = (prev_up is not None and prev_up < 25.0 and up >= 70.0
                  and r1 >= 2.0 and ex1 >= 2.5 and r10 <= 20.0)
        if not (r1_hit or r2_hit):
            continue
        track = '双轨共振' if (r1_hit and r2_hit) else ('弱市逆势' if r1_hit else '冰点骤升')
        hits.append({
            'sub': sub,
            'direction': r.get('direction') or '',
            'family': r.get('family') or '',
            'n_members': int(r.get('n_members') or 0),
            'r1': float(r1),
            'ex1': float(ex1),
            'up': float(up),
            'r10': float(r10),
            'weight_split': r.get('weight_split') or '',
            'lu5': r.get('lu5'),
            'rank': r.get('rank'),
            'track': track,
            'prev_up': None if prev_up is None else float(prev_up),
        })
    return hits


def _sf_rows_map(mkt_obj):
    sf = ((mkt_obj or {}).get('rotation') or {}).get('subfamily_strength') or {}
    out = {}
    for r in (sf.get('subfamilies') or []):
        if isinstance(r, dict) and not r.get('insufficient') and r.get('sub'):
            out[r['sub']] = r
    return out


def compute_early_radar(data_dir, td, market, picks, scored, dropped, pool):
    """计算当日早期独立强板块雷达（含近 10 日亮灯频次与 78 池成员状态，纯展示 fail-open）。"""
    td_s = str(td)
    parent = os.path.dirname(os.path.abspath(data_dir.rstrip('/\\')))
    days = []
    if os.path.isdir(parent):
        for name in os.listdir(parent):
            if len(name) == 8 and name.isdigit() and name <= td_s:
                if os.path.exists(os.path.join(parent, name, 'market.json')):
                    days.append(name)
    days.sort()
    if td_s not in days:
        days.append(td_s)
        days.sort()
    hist_days = days[-11:]

    loaded = []
    for dt in hist_days:
        try:
            m = market if dt == td_s else load(os.path.join(parent, dt, 'market.json'))
            if not isinstance(m, dict):
                continue
            rot = m.get('rotation') or {}
            mkt1 = rot.get('market_ret1')
            rows_map = _sf_rows_map(m)
            if mkt1 is None or not rows_map:
                continue
            loaded.append((dt, float(mkt1), rows_map))
        except Exception:
            continue

    hits_10d = {}
    today_hits = []
    n_eval = 0
    start_idx = max(0, len(loaded) - 10)
    for i in range(start_idx, len(loaded)):
        dt, mkt1, cur_map = loaded[i]
        prev_map = loaded[i - 1][2] if i > 0 else {}
        day_hits = _eval_early_radar_day(mkt1, cur_map.values(), prev_map)
        n_eval += 1
        for h in day_hits:
            hits_10d[h['sub']] = hits_10d.get(h['sub'], 0) + 1
        if dt == td_s:
            today_hits = day_hits

    # 若今日 subfamily_strength 缺失，直接返回空结果（不报错）
    rot_now = (market or {}).get('rotation') or {}
    mkt1_now = float(rot_now.get('market_ret1') or 0.0)
    sfs_now = rot_now.get('subfamily_strength') or {}
    c2s = sfs_now.get('stock_to_subfamily') or {}

    sub_to_pool = {}
    for raw_code, nm in (pool or {}).items():
        code = _ts_code(raw_code)
        v = c2s.get(code) or c2s.get(raw_code)
        sub = v.get('sub') if isinstance(v, dict) else v
        if sub:
            sub_to_pool.setdefault(sub, []).append((code, nm))

    pick_rank = {}
    for i, r in enumerate(picks or [], 1):
        c = _ts_code(r.get('code') or r.get('ts_code'))
        if c:
            pick_rank[c] = i
    scored_map = {}
    for r in (scored or []):
        c = _ts_code(r.get('code') or r.get('ts_code'))
        if c:
            scored_map[c] = r
    dropped_map = {}
    for r in (dropped or []):
        c = _ts_code(r.get('code') or r.get('ts_code'))
        if c:
            dropped_map[c] = r
    snap_map = {}
    for r in ((market or {}).get('pool_snapshot') or []):
        if isinstance(r, dict):
            c = _ts_code(r.get('ts_code') or r.get('code'))
            if c:
                snap_map[c] = r

    is_bear = bool(((market or {}).get('regime') or {}).get('bear'))
    pos60_vals = [r.get('pos60') for r in (scored or []) if r.get('pos60') is not None]
    pos60_cut = max(pos60_vals) if (is_bear and pos60_vals) else None

    for h in today_hits:
        h['hits_10d'] = hits_10d.get(h['sub'], 1)
        members = sub_to_pool.get(h['sub']) or []
        p_stks = []
        for code, nm in members:
            sc_r = scored_map.get(code)
            sn_r = snap_map.get(code)
            if code in pick_rank:
                st, st_cls, pri = 'Top%d' % pick_rank[code], 'tag b', 0
            elif sc_r is not None:
                st, st_cls, pri = '已入围', 'tag', 1
            elif code in dropped_map:
                st, st_cls, pri = '已剔除', 'tag gy', 3
            elif is_bear:
                st, st_cls, pri = '被熊市低位截断', 'tag w', 2
            else:
                st, st_cls, pri = '未入前40', 'tag gy', 2
            chg = sc_r.get('chg') if (sc_r is not None and sc_r.get('chg') is not None) else (
                sn_r.get('ret1') if sn_r is not None else None)
            pos60 = sc_r.get('pos60') if (sc_r is not None and sc_r.get('pos60') is not None) else (
                sn_r.get('pos60') if sn_r is not None else None)
            p_stks.append({
                'code': code,
                'name': nm or (sc_r.get('name') if sc_r else '') or (sn_r.get('name') if sn_r else '') or code[:6],
                'chg': chg,
                'pos60': pos60,
                'status': st,
                'status_cls': st_cls,
                '_pri': pri,
            })
        p_stks.sort(key=lambda x: (x['_pri'], -(x['chg'] if x['chg'] is not None else -999.0), x['code']))
        h['pool_stocks'] = p_stks

    all_hits = sorted(today_hits, key=lambda x: (-x['ex1'], x['sub']))
    pool_hits = [h for h in all_hits if h['pool_stocks']]
    return {
        'pool_hits': pool_hits,
        'all_hits': all_hits,
        'mkt1': mkt1_now,
        'is_bear': is_bear,
        'pos60_cut': pos60_cut,
        'n_days_hist': n_eval,
        'n_pool': len(pool or {}),
    }


def _radar_track_html(h, n_days_hist):
    tr = h.get('track') or ''
    tcls = 'rad-both' if tr == '双轨共振' else ('rad-r1' if tr == '弱市逆势' else 'rad-r2')
    tip = '弱市逆势=mkt≤+0.5%、族涨≥+1.5%、超额≥+2.5%、广度≥70%；冰点骤升=前日广度<25%→当日≥70%、族涨≥+2%、超额≥+2.5%；均限 ret10≤20%'
    if h.get('prev_up') is not None:
        tip += '（前日广度 %.0f%%）' % h['prev_up']
    cnt = int(h.get('hits_10d') or 1)
    rcls = 'rad-rep hot' if cnt >= 2 else 'rad-rep'
    freq_txt = ('首次亮灯' if cnt <= 1 else ('%d日第%d次' % (n_days_hist, cnt)))
    return ('<span class="tag %s" title="%s">%s</span> '
            '<span class="tag %s">%s</span>'
            % (tcls, esc(tip), esc(tr), rcls, esc(freq_txt)))


def _radar_struct_html(h):
    sp = h.get('weight_split') or '—'
    lu5 = h.get('lu5')
    lu_txt = ('5日涨停%s' % lu5) if lu5 is not None else '—'
    return '%s<br><span class="radar-meta mono">%s</span>' % (esc(sp), esc(lu_txt))


def render_early_radar(radar):
    """B6 纯展示：早期独立强板块 · 池内绿通观察（主表 78 池命中 + 折叠全市场对照）。"""
    if not radar:
        return ''
    pool_hits = radar.get('pool_hits') or []
    all_hits = radar.get('all_hits') or []
    n_days_hist = int(radar.get('n_days_hist') or 10)
    pos60_cut = radar.get('pos60_cut')
    n_pool = int(radar.get('n_pool') or 78)
    mkt1 = radar.get('mkt1')

    head = (
        '<h2>早期独立强板块 · 池内绿通观察</h2>'
        '<div class="sub" style="margin:0 0 10px">'
        '基于精校 A 表 259 细分族（成员≥5），用双轨 T0 早期雷达筛选潜在独立强板块：'
        '<b>弱市逆势</b>（大盘≤+0.5%%、族涨≥+1.5%%、超额≥+2.5%%、广度≥70%%）或'
        '<b>冰点骤升</b>（前日广度&lt;25%%→当日≥70%%、族涨≥+2%%、超额≥+2.5%%），均限 <b>ret10≤20%%</b> 防末端。'
        '今日大盘等权 <span class="mono %s">%s</span>｜命中 <b>%d</b> 池内相关 / 全市场 <b>%d</b> 细分族'
        '（<b>仅作 B6 早期观察与人工逻辑复核，不改主榜打分与排序</b>）。</div>'
        % (pct_cls(mkt1), pct_txt(mkt1), len(pool_hits), len(all_hits))
    )
    out = [head]
    if pool_hits:
        tr = []
        for h in pool_hits:
            stks_html = []
            for s in (h.get('pool_stocks') or []):
                parts = ['<b>%s</b>' % esc(s['name']), char_tag(s['code']),
                         '<span class="%s">%s</span>' % (s['status_cls'], esc(s['status']))]
                if s.get('chg') is not None:
                    parts.append('<span class="mono %s">%s</span>' % (pct_cls(s['chg']), pct_txt(s['chg'], 1)))
                if s.get('pos60') is not None:
                    parts.append('<span class="radar-meta mono">pos60=%.0f</span>' % s['pos60'])
                elif s.get('status') == '被熊市低位截断' and pos60_cut is not None:
                    parts.append('<span class="radar-meta mono" title="未入围熊市低位前40候选（当前入围最高 pos60=%.1f）">pos60&gt;%.0f</span>'
                                 % (pos60_cut, pos60_cut))
                stks_html.append('<span class="radar-stk">%s</span>' % ' '.join(parts))
            sub_meta = esc(h.get('direction') or h.get('family') or '')
            if h.get('n_members'):
                sub_meta = ('%s · %d只' % (sub_meta, h['n_members'])) if sub_meta else ('%d只' % h['n_members'])
            tr.append(
                '<tr>'
                '<td><b>%s</b><br><span class="radar-meta">%s</span></td>'
                '<td>%s</td>'
                '<td class="r mono"><span class="%s">%s</span><br><span class="radar-meta">超额 %s</span></td>'
                '<td class="r mono">%.0f%%<br><span class="radar-meta">%s</span></td>'
                '<td>%s</td>'
                '<td><div class="radar-stks">%s</div></td>'
                '</tr>'
                % (esc(h['sub']), sub_meta,
                   _radar_track_html(h, n_days_hist),
                   pct_cls(h['r1']), pct_txt(h['r1']), pct_txt(h['ex1']),
                   h['up'], pct_txt(h['r10'], 1),
                   _radar_struct_html(h),
                   ''.join(stks_html))
            )
        out.append('<div class="sub mob-tip" style="color:#b45309;margin:0 0 4px">← 表格可左右滑动 →</div>')
        out.append('<div class="tw"><table class="cmp">'
                   '<tr><th>细分族</th><th>触发 / 10日频次</th><th class="r">当日%% / 超额</th>'
                   '<th class="r">广度 / 10日%%</th><th>结构 / 5日涨停</th>'
                   '<th>%d 池标的（含被熊市截断票）</th></tr>%s</table></div>'
                   % (n_pool, ''.join(tr)))
    else:
        empty_tail = ('（全市场共 %d 个细分族命中，可展开下方对照表查看）' % len(all_hits)) if all_hits else '（全市场亦无命中）'
        out.append('<div class="radar-empty">今日 %d 观察池相关细分族均未触发双轨 T0 早期雷达%s。</div>'
                   % (n_pool, empty_tail))

    if all_hits:
        atr = []
        for h in all_hits:
            p_stks = h.get('pool_stocks') or []
            cov_html = ('<span class="tag b">池内 %d 只</span>' % len(p_stks)) if p_stks else '<span class="radar-meta">—</span>'
            atr.append(
                '<tr>'
                '<td><b>%s</b><br><span class="radar-meta">%s</span></td>'
                '<td class="r mono">%d</td>'
                '<td>%s</td>'
                '<td class="r mono"><span class="%s">%s</span><br><span class="radar-meta">超额 %s</span></td>'
                '<td class="r mono">%.0f%%<br><span class="radar-meta">%s</span></td>'
                '<td>%s</td>'
                '<td>%s</td>'
                '</tr>'
                % (esc(h['sub']), esc(h.get('direction') or h.get('family') or ''),
                   h['n_members'],
                   _radar_track_html(h, n_days_hist),
                   pct_cls(h['r1']), pct_txt(h['r1']), pct_txt(h['ex1']),
                   h['up'], pct_txt(h['r10'], 1),
                   _radar_struct_html(h),
                   cov_html)
            )
        all_tbl = (
            '<div class="sub mob-tip" style="color:#b45309;margin:0 0 4px">← 表格可左右滑动 →</div>'
            '<div class="tw"><table class="cmp">'
            '<tr><th>细分族</th><th class="r">成员</th><th>触发 / 10日频次</th>'
            '<th class="r">当日%% / 超额</th><th class="r">广度 / 10日%%</th>'
            '<th>结构 / 5日涨停</th><th>池内覆盖</th></tr>%s</table></div>' % ''.join(atr)
        )
        out.append(fold('全市场早期独立强板块对照（%d 个细分族，含非观察池）' % len(all_hits),
                        all_tbl, 'fold-sec'))
    return '\n'.join(out)


def render_rotation(rot, ice=None):
    """今日题材轮动（精简版）。"""
    if not rot or not rot.get('trade_date'):
        return ''
    mode = rot.get('mode') or 'OFF'
    hot = ((rot.get('hot_clusters') or rot.get('hot_top10')) or [])[:8]
    using_clusters = bool(rot.get('hot_clusters'))
    cold = (rot.get('cold_bottom5') or [])[:5]
    topping = (rot.get('topping') or [])[:6]
    mstate = rot.get('market_state') or '-'
    mainline = rot.get('mainline') or {}
    focus_names = set((f or {}).get('theme') for f in (rot.get('focus') or []))
    sfs = rot.get('subfamily_strength') or {}
    subs_all = sfs.get('subfamilies') or []
    # 大方向主线状态（读独立文件 direction_strength.json）
    dstate = {}
    try:
        _ds = rot.get('direction_strength') or load(DIRECTION_STRENGTH_JSON) or {}
        for _d in (_ds.get('directions') or []):
            dstate[_d.get('direction')] = _d.get('mainline_state') or '轮动'
    except Exception:
        pass

    boxes = [
        ('市场状态', mstate, '近20日 %s%%' % fnum(rot.get('market_ret20'), 1)),
        ('上涨题材', '%s / %s' % (rot.get('n_up_themes') or 0, rot.get('n_themes') or 0),
         '全市场等权 %s' % pct_txt(rot.get('market_ret1'))),
        ('本期模式', '题材优先' if mode == 'THEME' else ('软加分' if mode == 'SOFT' else '回退纯 D'),
         ('热题材候选 ' + str(rot.get('n_cand', 0)) + ' 只') if mode == 'THEME'
         else ('0~30 分题材加分' if mode == 'SOFT' else '热题材在池内不足 3 只')),
        ('主线判定', mainline.get('market_mainline_state') or '-', '价格与广度，前向观察'),
    ]
    bx = []
    for k, v, d in boxes:
        bx.append('<div class="sbox"><div class="k">' + esc(k) + '</div>'
                  '<div class="v ' + pct_cls(v if isinstance(v, (int, float)) else None) + '">'
                  + esc(v) + '</div><div class="d">' + esc(d) + '</div></div>')

    trt = []
    for h in topping:
        trt.append('<tr><td>' + esc(h.get('theme')) + '</td>'
                   '<td class="r mono">' + str(h.get('up_streak') or 0) + '</td>'
                   '<td class="r mono ' + pct_cls(h.get('run_gain')) + '">' + pct_txt(h.get('run_gain')) + '</td>'
                   '<td class="r mono ' + pct_cls(h.get('dist_ma20')) + '">' + pct_txt(h.get('dist_ma20')) + '</td>'
                   '<td class="r mono">' + str(h.get('n_pool') or 0) + '</td></tr>')

    # 12 大方向状态（从细分族强度按成员数加权聚合，替代原"六个候选方向主线状态"）
    watch_rows = []
    if subs_all:
        ddir = {}
        for sb in subs_all:
            k = sb.get('direction') or '未归类'
            v = ddir.setdefault(k, {'n': 0, 'mem': 0, 'r5': 0.0, 'r20': 0.0, 'up': 0.0, 'lu': 0})
            m = sb.get('n_members') or 0
            v['n'] += 1
            v['mem'] += m
            v['r5'] += (sb.get('ret5') or 0) * m
            v['r20'] += (sb.get('ret20') or 0) * m
            v['up'] += (sb.get('up_share') or 0) * m
            v['lu'] += (sb.get('lu5') or 0)
        wrows = []
        for k, v in ddir.items():
            mem = v['mem'] if v['mem'] else 1
            wrows.append((k, v['n'], v['mem'], v['r5'] / mem, v['r20'] / mem,
                          v['up'] / mem, v['lu']))
        wrows.sort(key=lambda x: -x[3])
        for k, nf, mem, r5, r20, up, lu in wrows:
            st = dstate.get(k, '轮动')
            st_cls = 'tag b' if st in ('真主线', '主线萌芽') else ('tag gy' if st == '退潮' else '')
            st_html = ('<span class="' + st_cls + '">' + esc(st) + '</span>') if st_cls else esc(st)
            watch_rows.append('<tr><td>' + esc(k) + '</td>'
                              '<td>' + st_html + '</td>'
                              '<td class="r mono">' + str(nf) + '</td>'
                              '<td class="r mono">' + str(mem) + '</td>'
                              '<td class="r mono ' + pct_cls(r5) + '">' + pct_txt(r5) + '</td>'
                              '<td class="r mono ' + pct_cls(r20) + '">' + pct_txt(r20) + '</td>'
                              '<td class="r mono">' + ('%.0f%%' % up) + '</td>'
                              '<td class="r mono">' + str(lu) + '</td></tr>')

    out = []
    out.append('<h2>二、今日题材轮动</h2>')
    out.append('<div class="snap">' + ''.join(bx) + '</div>')
    if watch_rows:
        out.append('<div class="sub" style="margin:10px 0 4px"><b>12 大方向状态</b>'
                   '（细分族收益按成员数加权，5 日强弱排序）</div>')
        out.append('<div class="tw"><table><tr><th>大方向</th><th>主线状态</th>'
                   '<th class="r">细分族</th><th class="r">成员</th>'
                   '<th class="r">5日</th><th class="r">20日</th>'
                   '<th class="r">上涨占比</th><th class="r">5日涨停</th></tr>'
                   + ''.join(watch_rows) + '</table></div>')
    _start_html = render_start59(ice, subs_all)
    if _start_html:
        out.append(_start_html)
    if trt:
        out.append('<div class="sub" style="margin:14px 0 4px">'
                   '<b>上涨趋势末端</b>（连涨 &ge;' + str(rot.get('top_streak') or 4)
                   + ' 天，' + esc(mstate) + '中容易买在高点）</div>')
        out.append('<div class="tw"><table><tr><th>题材</th><th class="r">连涨</th>'
                   '<th class="r">本轮涨幅</th><th class="r">距MA20</th>'
                   '<th class="r">池内</th></tr>' + ''.join(trt) + '</table></div>')
    out.append('<div class="note"><b>怎么读：</b>「阶段」= 首涨 / 连涨第 N 天 / 末端（连涨&ge;4 天）；'
               '热度用<b>全市场</b>成员算，不设成交额门槛；高相关题材已按集群去重，鼠标悬停可看原始题材。'
               '主线状态由相对收益、上涨持续性、MA20广度、近20日新高扩散和龙头强度共同判定，暂只观察不改权重。'
               '三级级联 RET1&times;3 &rarr; ACC&times;5 &rarr; RET10&times;5，'
               '池内凑不出 3 只或普跌日（全市场&le;-1%）则回退纯 D。'
               '回测：题材优先 +1.08%/期 vs 纯 D +0.47%/期；'
               '题材内相对强势 +1.34%/期，题材内随机仅 +0.39%（不显著）——'
               '<b>题材只负责缩小范围，alpha 来自筛完之后怎么选</b>。</div>')
    return '\n'.join(out)


def render_universe_scan(us):
    """全市场题材扫描：只显示 ★推荐的前 10 只，7 列。仅供观察，不自动入池。"""
    if not us or not us.get('candidates'):
        return ''
    uni = us.get('universe') or {}
    rec = [x for x in us['candidates'] if x.get('recommend')]
    if not rec:
        return ''
    # 股票代码 -> 细分族名（单值映射；无归属的股票回退原 theme）
    sf_map = {}
    _sf = load(SUBFAMILY_MAP_JSON) or {}
    for _sb in (_sf.get('subfamilies') or []):
        for _c in (_sb.get('stocks') or []):
            sf_map[_c] = _sb.get('sub')
    rows = []
    for x in rec[:10]:
        rows.append('<tr><td class="mono">' + esc(x.get('code')) + '</td>'
                    '<td>' + esc(x.get('name')) + '</td>'
                    '<td>' + char_tag(x.get('code')) + '</td>'
                    '<td>' + ('<span class="tag gy">池内</span>'
                              if x.get('in_pool') else '<span class="tag w">池外</span>') + '</td>'
                    '<td>' + esc(sf_map.get(x.get('code')) or x.get('theme') or '') + '</td>'
                    '<td class="r mono ' + pct_cls(x.get('rs')) + '">' + pct_txt(x.get('rs')) + '</td>'
                    '<td class="r mono ' + pct_cls(x.get('mom20')) + '">' + pct_txt(x.get('mom20')) + '</td>'
                    '<td class="r mono">' + fnum(x.get('elast'), 0) + '</td>'
                    '<td>' + esc(x.get('quality')) + '</td></tr>')
    out = []
    out.append('<h2>三、全市场热题材强势股（仅供观察，不进 Top5）</h2>')
    out.append('<div class="sub" style="margin:16px 0 6px">'
               '<b>热题材内值得关注的全市场个股</b>（★推荐 %d 只，显示前 10；'
               '仅供观察，<b>不自动入池</b>）</div>' % len(rec))
    out.append('<div class="tw"><table><tr><th>代码</th><th>名称</th><th>股性</th><th>在池</th><th>题材</th>'
               '<th class="r">相对强势</th><th class="r">20日%</th>'
               '<th class="r">弹性</th><th>质量</th></tr>' + ''.join(rows) + '</table></div>')
    out.append('<div class="note">全市场 %d 只 &rarr; 剔ST %d &rarr; %d 只；'
               '取「首涨/连涨%d~%d天」的热题材，按<b>题材内相对强势</b>每题材挑 %d 只。'
               '&#9733; = 弹性&ge;18 且非亏损。题材标签为机器派生，可能偏离主业，'
               '是否入池需人工核实。</div>'
               % (uni.get('base') or 0, uni.get('st_removed') or 0, uni.get('final') or 0,
                  us.get('stage_filter', {}).get('early_min', 1),
                  us.get('stage_filter', {}).get('early_max', 3), us.get('per_theme') or 5))
    out.append('<div class="note"><b>本区块与观察池无关：</b>'
               '池内自 2026-11-17 起不再排名，本区直接扫全市场热题材，'
               '不受观察池限制。<b>不参与任何排名、不自动入池</b>，只作为人工换池的候选清单。'
               '“池外”即当前不在观察池内的标的，才是值得考虑补进池子的。</div>')
    return '\n'.join(out)


def _burst_members(b, limit=2):
    """潜在启动题材的族内个股：取 top 字段涨幅前 limit 只（默认 2），否则退回族内最高那一只。"""
    tops = (b.get('top') or [])[:limit]
    if not tops:
        if b.get('max_code'):
            tops = [{'code': b.get('max_code'), 'name': b.get('max_name'),
                     'pct': b.get('max_pct')}]
        else:
            return '—'
    parts = []
    for x in tops:
        code = str(x.get('code') or '').split('.')[0]
        nm = esc(x.get('name') or '')
        pv = x.get('pct')
        try:
            pv = float(pv)
            ptxt = ('%+.2f%%' % pv)
        except Exception:
            ptxt = '—'
        cell = '<b>%s</b> <span class="mono" style="color:var(--muted)">%s</span> ' \
               '<span class="mono %s">%s</span>' % (nm, esc(code), pct_cls(pv), ptxt)
        parts.append(cell)
    return '<br>'.join(parts)


def render_icepoint(ice):
    """冰点骤升 + 券商核心标的（观察区，不改 Top5）。"""
    if not ice:
        return ''
    bursts = ice.get('bursts') or []
    core = ice.get('core_in_burst') or []
    if not bursts and not core:
        return ''
    out = []
    out.append('<h2>三之二、潜在启动题材（全档对照，仅供观察）</h2>')
    out.append('<div class="sub" style="margin:16px 0 6px">'
               '<b>当日「潜在启动」细分族 %d 个</b>（前日上涨占比&lt;20%% → 当日&gt;50%% 且均涨转正，'
               '细分族粒度、等权个股口径；'
               '<b>5&ndash;9%% 温和档是回测最优档</b>，已在第二部分单独列出）。'
               '普涨日该信号会满屏飘红，仅供观察，<b>不改 Top5、不参与打分</b>。</div>' % len(bursts))
    if bursts:
        tr = []
        for b in bursts[:20]:
            cls = pct_cls(b.get('cur_mean_ret'))
            txt = pct_txt(b.get('cur_mean_ret'))
            tr.append('<tr><td>' + esc(b.get('sub')) + '</td>'
                      '<td>' + esc(b.get('direction') or '') + '</td>'
                      '<td class="r mono">' + str(b.get('n_members')) + '</td>'
                      '<td class="r mono">' + ('%.0f%%' % (b.get('prev_up_share', 0) * 100)) + '</td>'
                      '<td class="r mono">' + ('%.0f%%' % (b.get('cur_up_share', 0) * 100)) + '</td>'
                      '<td class="r mono ' + cls + '">' + txt + '</td>'
                      '<td class="r mono ' + pct_cls(b.get('max_pct')) + '">'
                      + pct_txt(b.get('max_pct')) + '</td>'
                      '<td>' + _burst_members(b) + '</td></tr>')
        out.append('<div class="tw"><table class="cmp"><tr><th>细分族</th><th>大方向</th><th class="r">成员</th>'
                   '<th class="r">前日占比</th><th class="r">当日占比</th>'
                   '<th class="r">当日均涨</th><th class="r">族内最高</th>'
                   '<th>族内可选个股（涨幅前 2）</th></tr>' + ''.join(tr) + '</table></div>')
        if len(bursts) > 20:
            out.append('<div class="note">仅显示涨幅前 20 个，共 %d 个。</div>' % len(bursts))
    if core:
        # 按细分族聚合：领涨率 = 族内领涨核心数 ÷ 族内核心标的总数（2026-11-23 起改为族级口径）
        fams = {}
        for c in core:
            k = c.get('sub') or c.get('family') or '-'
            d = fams.get(k)
            if d is None:
                d = fams[k] = {'sub': k, 'dir': c.get('direction') or '',
                               'n': 0, 'led': 0, 'ln': [], 'lg': []}
            d['n'] += 1
            if c.get('leading'):
                d['led'] += 1
                d['ln'].append((c.get('name'), c.get('pct')))
            else:
                d['lg'].append((c.get('name'), c.get('pct')))
        rows_f = list(fams.values())
        for d in rows_f:
            d['rate'] = d['led'] * 100.0 / d['n'] if d['n'] else 0.0
        bmean = {b.get('sub'): b.get('cur_mean_ret') for b in bursts}
        rows_f.sort(key=lambda d: (-d['rate'], -d['n'],
                                   -sum((p or 0) for _n, p in d['ln']), d['sub']))
        top_f = rows_f[:10]
        tot_n = sum(d['n'] for d in rows_f)
        tot_led = sum(d['led'] for d in rows_f)
        n_thin = sum(1 for d in top_f if d['n'] <= 2)

        def _nm(lst, color):
            if not lst:
                return '<span style="color:#b6bcc6">—</span>'
            return '<span style="color:%s">%s</span>' % (
                color, '&ensp;'.join(
                    esc(n) + ('(%+.1f)' % p if p is not None else '') for n, p in lst))

        def _bar(rate):
            if rate >= 50:
                col = '#d32029'
            elif rate >= 25:
                col = '#d97706'
            elif rate > 0:
                col = '#eab308'
            else:
                col = '#d1d5db'
            return ('<span style="display:inline-block;width:46px;height:6px;background:#eef1f5;'
                    'border-radius:3px;overflow:hidden;vertical-align:middle">'
                    '<i style="display:block;height:100%%;width:%.1f%%;background:%s"></i></span>'
                    % (max(rate, 1.5), col))

        out.append('<div class="sub" style="margin:16px 0 6px">'
                   '<b>潜在启动细分族 × 券商核心标的：领涨率前 10</b>'
                   '（核心标的共 %d 只、分布在 %d 个触发族；'
                   '<b>领涨率</b> = 族内当日跑赢族均值的核心数 ÷ 族内核心标的总数，'
                   '用于验证板块是否真启动，不是买入推荐）</div>'
                   % (len(core), len(rows_f)))
        tr = []
        for i, d in enumerate(top_f, 1):
            fm = bmean.get(d['sub'])
            tr.append('<tr><td class="mono r" style="color:#b6bcc6">' + str(i) + '</td>'
                      '<td><b>' + esc(d['sub']) + '</b></td>'
                      '<td class="sub">' + esc(d['dir']) + '</td>'
                      '<td class="r mono">' + str(d['n']) + '</td>'
                      '<td class="r mono">' + str(d['led']) + '</td>'
                      '<td class="r mono">' + _bar(d['rate'])
                      + ' <b>%.0f%%</b></td>' % d['rate']
                      + '<td class="r mono ' + pct_cls(fm) + '">' + pct_txt(fm, 1) + '</td>'
                      '<td style="font-size:12px;line-height:1.7">'
                      + _nm(d['ln'], '#b91c1c') + '<br>' + _nm(d['lg'], '#8b929e') + '</td></tr>')
        out.append('<div class="tw"><table><tr><th class="r">#</th><th>细分族</th><th>大方向</th>'
                   '<th class="r">核心数</th><th class="r">领涨</th><th class="r">领涨率</th>'
                   '<th class="r">族均涨</th><th>领涨（红）/ 未领涨（灰）・括号内为当日涨幅</th></tr>'
                   + ''.join(tr) + '</table></div>')
        out.append('<div class="note">全部 %d 族合计 %d/%d = %.1f%%。'
                   '前 10 名里有 %d 个族分母只有 1&ndash;2 只，比例天然只有 0%%/50%%/100%%，'
                   '信息量低；领涨只是「跑赢族均值」的相对概念，不代表绝对收益。</div>'
                   % (len(rows_f), tot_led, tot_n, tot_led * 100.0 / tot_n if tot_n else 0, n_thin))
    return '\n'.join(out)




def render_market_picks(picks_market):
    """全市场腿 Top5（2026-11-01 新选股：信号日 MA5向上+收红，RSI跳升排序）。"""
    if not picks_market:
        return ''
    tr = []
    for i, r in enumerate(picks_market, 1):
        trend = 'RSI6跳升+%s · 量比%s%s' % (
            fnum(r.get('rsi_jump')), fnum(r.get('vr'), 2),
            ' · MA5↑收红' if (r.get('ma5_up') and r.get('red')) else '')
        tr.append('<tr><td class="mono">%d</td><td>%s</td><td class="mono">%s</td>'
                  '<td>%s</td><td class="r mono">%.0f</td>'
                  '<td>%s</td><td class="r mono %s">%s</td>'
                  '<td class="r mono">%s</td><td class="r mono">%s</td></tr>'
                  % (i, esc(r.get('name')), esc(r.get('code')),
                     esc(subfamily_of(r.get('code')) or r.get('rot_theme') or r.get('industry') or '-'),
                     r.get('pos60') or 0, trend,
                     pct_cls(r.get('pct_chg')), pct_txt(r.get('pct_chg')),
                     fnum(r.get('rsi6'), 1),
                     fnum(r.get('pos20'), 0)))
    note = ('<h2>五之二、全市场 Top5（新选股）</h2>'
            '<div class="note">全市场腿使用<b>新选股逻辑</b>：信号日「MA5向上 + 收红」确认，'
            '候选=RSI6跳升15~25 + RSI6&lt;70 + 涨幅2%~涨停 + 量比≥1.5 + 收盘&gt;MA5 + 非跳空'
            ' + pos60&lt;60 + pos20&lt;80，新池=市值≥30亿/剔ST/剔主板120日无涨停，'
            '按 RSI 跳升越大越优先。回测超额 +2.35%、胜率 53.8%、抽稀 t 6.53。</div>'
            '<table><tr><th>#</th><th>名称</th><th>代码</th><th>题材</th>'
            '<th class="r">位置60</th><th>信号</th><th class="r">涨幅</th>'
            '<th class="r">RSI6</th><th class="r">位置20</th></tr>')
    return note + ''.join(tr) + '</table>'




def _ts_code(c):
    """6 位代码补交易所后缀；已带后缀原样返回。"""
    c = str(c or '').strip()
    if not c:
        return ''
    if '.' in c:
        return c
    if c.startswith('6'):
        return c + '.SH'
    if c.startswith(('4', '8')):
        return c + '.BJ'
    return c + '.SZ'


def _parse_pool_text(txt):
    import io
    out = {}
    for r in csv.DictReader(io.StringIO(txt)):
        c = _ts_code(r.get('ts_code'))
        if c:
            out[c] = (r.get('name') or '').strip()
    return out


def load_pool():
    """观察池 -> {ts_code: name}。四级取数：ECS 原文件 → 仓库 data/ → 脚本同目录 → GitHub raw。"""
    global _REMOTE_DEAD
    for p in (POOL_CSV,
              os.path.join(DATA_DIR, 'observation_pool.csv'),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), 'observation_pool.csv')):
        if p and os.path.exists(p):
            try:
                with open(p, encoding='utf-8-sig') as f:
                    out = _parse_pool_text(f.read())
                if out:
                    return out
            except Exception:
                pass
    if _REMOTE_DEAD:
        return {}
    url = 'https://raw.githubusercontent.com/zippobb/ashare-pick5/main/data/observation_pool.csv'
    try:
        import urllib.request
        with urllib.request.urlopen(url, timeout=8) as r:
            return _parse_pool_text(r.read().decode('utf-8-sig'))
    except Exception:
        _REMOTE_DEAD = True
        return {}


def render_pool_hits(market, pool):
    """池内策略命中：只列观察池中被 KHunter / 超跌反弹 v2 命中的个股。"""
    kh = market.get('khunter') or {}
    ov = market.get('oversold_v2') or {}
    if not pool:
        # 池文件读不到（换机渲染 / 路径缺失）时不渲染空壳，避免误导为"池内零命中"
        return ''
    kh_rows = [r for r in (kh.get('rows') or [])
               if _ts_code(r.get('ts_code') or r.get('code')) in pool]
    # 「池内命中」看的是当日是否命中，不受 v2 去重影响 → 用 rows_all（gate 后全量）
    ov_src = ov.get('rows_all') or ov.get('rows') or []
    ov_rows = [r for r in ov_src
               if _ts_code(r.get('ts_code') or r.get('code')) in pool]
    head = ('<h2>四、池内策略命中（KHunter / 超跌反弹）</h2>'
            '<div class="sub" style="margin:10px 0 8px">'
            '本区块只做一件事——把观察池里<b>被策略命中的个股单独列出来</b>'
            '（池内排名见下方「五、今日五个标的」）。'
            '观察池共 <b>%d</b> 只，其中命中 KHunter <b>%d</b> 只、'
            '超跌反弹 v2 <b>%d</b> 只。命中只代表当日形态符合该策略条件，'
            '<b>不构成推荐、不参与打分</b>。</div>' % (len(pool), len(kh_rows), len(ov_rows)))
    out = [head]
    if not kh_rows and not ov_rows:
        out.append('<div class="note">今日观察池内无 KHunter / 超跌反弹命中。</div>')
        return '\n'.join(out)
    if kh_rows:
        kh_rows = sorted(kh_rows, key=lambda r: -float(r.get('chg') or 0))
        tr = []
        for r in kh_rows:
            src = r.get('theme_src') or ''
            label = (r.get('theme') or '—') + ('（行业）' if src in ('行业兜底', '生效行业') else '')
            tr.append('<tr><td class="mono">%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>'
                      '<td>%s</td><td class="r mono">%s</td>'
                      '<td class="r mono %s">%s</td><td class="r mono">%s</td><td>%s</td></tr>'
                      % (esc(_ts_code(r.get('ts_code') or r.get('code'))[:6]),
                         esc(r.get('name')), char_tag(r.get('ts_code') or r.get('code')),
                         esc(r.get('strategy')), esc(r.get('status') or ''),
                         esc(label), esc(r.get('close')),
                         pct_cls(r.get('chg')), pct_txt(r.get('chg')),
                         esc(r.get('mv')), esc(r.get('reason') or '')))
        out.append('<div class="sub" style="margin:14px 0 6px"><b>KHunter 命中（%d 只）</b>'
                   '（按当日涨幅降序；状态＝该策略在 11-11 人工裁决中的档位）</div>' % len(kh_rows))
        out.append('<div class="tw"><table><tr><th>代码</th><th>名称</th><th>股性</th><th>策略</th><th>状态</th><th>题材</th>'
                   '<th class="r">收盘</th><th class="r">当日%%</th><th class="r">市值亿</th>'
                   '<th>命中依据</th></tr>%s</table></div>' % ''.join(tr))
    else:
        out.append('<div class="note">今日观察池内无 KHunter 命中。</div>')
    if ov_rows:
        tr = []
        for r in ov_rows:
            src = r.get('theme_src') or ''
            label = (r.get('theme') or '—') + ('（行业）' if src in ('行业兜底', '生效行业') else '')
            fd = r.get('fam_dir') or '—'
            idd = r.get('ind_dir') or '—'
            try:
                pr = int(r.get('prio') or 10)
            except (TypeError, ValueError):
                pr = 10
            cls = 'ddx a' if pr <= 3 else ('ddx c' if pr >= 7 else 'ddx')
            tip = '族：%s（%s）｜行业：%s（%s）｜组合优先级 P%d' % (
                r.get('fam') or '—', fd, r.get('ind') or '—', idd, pr)
            td2 = ('<td><span class="%s" title="%s">%s·%s</span></td>'
                   % (cls, esc(tip), esc(fd), esc(idd)))
            tr.append('<tr><td class="mono">%s</td><td>%s</td><td>%s</td><td>%s</td>%s'
                      '<td class="r mono">%s</td><td class="r mono %s">%s</td>'
                      '<td class="r mono">%s</td></tr>'
                      % (esc(_ts_code(r.get('ts_code') or r.get('code'))[:6]),
                         esc(r.get('name')), char_tag(r.get('ts_code') or r.get('code')),
                         esc(label), td2, esc(r.get('close')),
                         pct_cls(r.get('chg')), pct_txt(r.get('chg')), esc(r.get('mv'))))
        out.append('<div class="sub" style="margin:14px 0 6px"><b>超跌反弹 v2 命中（%d 只）</b>'
                   '（C1 腰斩 + C3 反弹上限 + KDJ 存在型底背离，'
                   '再取 AMP20 / VOL20 / 成交额分位 各最低 50%% 的交集；无族已剔除）</div>' % len(ov_rows))
        out.append('<div class="tw"><table><tr><th>代码</th><th>名称</th><th>股性</th><th>题材</th><th>族/行业</th>'
                   '<th class="r">收盘</th>'
                   '<th class="r">当日%%</th><th class="r">市值亿</th></tr>%s</table></div>' % ''.join(tr))
    if not ov_rows:
        out.append('<div class="note">今日观察池内无超跌反弹 v2 命中。</div>')
    both = ({_ts_code(r.get('ts_code') or r.get('code')) for r in kh_rows}
            & {_ts_code(r.get('ts_code') or r.get('code')) for r in ov_rows})
    if both:
        out.append('<div class="note"><b>两套策略同时命中：</b>%s</div>'
                   % '、'.join(sorted(c[:6] for c in both)))
    return '\n'.join(out)


def render_khunter(kh):
    """KHunter 7 策略选股（观察区块）。kh 来自 market.json 的 khunter 字段。"""
    if not kh or not kh.get('rows'):
        return ''
    rows = kh.get('rows') or []
    _KH_STRATEGY_ORDER = {s: i for i, s in enumerate((
        '主升低吸策略', '多金叉共振', '次新腰斩策略', '涨停回马枪策略',
        '阻力位突破策略', '启明星策略', '超跌反弹'))}
    rows = sorted(rows, key=lambda r: _KH_STRATEGY_ORDER.get(r.get('strategy'), 99))
    tr = []
    for r in rows:
        theme = r.get('theme') or '—'
        src = r.get('theme_src') or '无'
        label = theme + '（行业）' if src in ('行业兜底', '生效行业') else theme
        td = '<td title="题材来源：%s">%s</td>' % (esc(src), esc(label))
        chg = float(r.get('chg') or 0)
        tr.append('<tr><td class="mono">%s</td><td>%s</td><td>%s</td>%s<td>%s</td>'
                  '<td class="r mono">%s</td><td class="r mono %s">%+.2f</td>'
                  '<td class="r mono">%s</td></tr>'
                  % (esc(r.get('code')), esc(r.get('name')), char_tag(r.get('code')), td,
                     esc(r.get('strategy')), esc(r.get('close')),
                     pct_cls(chg), chg, esc(r.get('mv'))))
    tr = ''.join(tr)
    dd = kh.get('dedup') or {}
    note = ('<div class="note">7 个未放弃策略（保留 2 / 观察 3 / 优化 2），'
            '排除 2560战法、仙人指路、多方炮、金三角、龙头。'
            '<b>多金叉共振仅首次命中展示</b>：同一票若上一交易日已命中则今日不展示'
            '（本日隐藏 %s 条）。仅作形态观察，<b>不进 Top5、不参与打分、不构成推荐</b>；'
            '已剔 ST/*ST、退市、北交所、当日停牌、上市不足 60 根 K 线。'
            '<b>题材列</b>＝个股主题材，优先人工复核 / 东财概念，缺失时用细分族、'
            '行业兜底（标「（行业）」）；悬停可看来源，仅展示不参与筛选。'
            '<b>排序</b>：按策略固定顺序（保留→观察→优化）分组，组内保持原始顺序。</div>'
            % esc(dd.get('hidden', 0)))
    return ('<h2>六、KHunter 全市场选股（观察，%d 只）</h2>' % len(rows) + note +
            '<div class="tw"><table><tr><th>代码</th><th>名称</th><th>股性</th><th>题材</th><th>策略</th>'
            '<th class="r">收盘</th><th class="r">当日涨跌%%</th><th class="r">市值亿</th></tr>'
            '%s</table></div>' % tr)


def render_dropped(dropped):
    if not dropped:
        return ('<h2>六、本期剔除</h2><div class="note">本期无标的被剔除。'
                '硬约束 = ST / *ST、总市值 &lt; 30 亿、弹性分 &lt; 18（低弹性票涨不动，不进候选）。'
                '规则1（2026-10-12）后利润质量只作标记、不再剔除。</div>')
    tr = ''.join('<tr><td class="mono">%s</td><td>%s</td><td>%s</td><td>%s</td></tr>'
                 % (esc(d.get('code')), esc(d.get('name')), esc(d.get('seg') or ''),
                    esc(d.get('reason'))) for d in dropped)
    return ('<h2>六、本期剔除（%d 只）</h2>' % len(dropped) +
            '<div class="note">硬约束 = ST / *ST、总市值 &lt; 30 亿、'
            '弹性分 &lt; 18（低弹性票涨不动，不进候选）。'
            '规则1（2026-10-12）后利润质量只作标记、不再剔除。</div>'
            '<table><tr><th>代码</th><th>名称</th><th>板块</th>'
            '<th>原因</th></tr>%s</table>' % tr)


def render_liquidity(rows):
    top = sorted(rows, key=lambda r: (r.get('amt') or 0))[:10]
    tr = ''.join('<tr><td>%s</td><td class="mono">%s</td><td class="r mono">%s</td>'
                 '<td class="r mono">%s</td><td class="r mono">%s</td></tr>'
                 % (esc(r.get('name')), esc(r.get('code')), fnum(r.get('amt')),
                    fnum(r.get('turnover')), fnum(r.get('totalcap'), 1)) for r in top)
    return ('<h2>六、流动性参考（成交额最低 10 只，仅自查用，不参与打分）</h2>'
            '<table><tr><th>名称</th><th>代码</th><th class="r">成交额亿</th>'
            '<th class="r">换手%%</th><th class="r">市值亿</th></tr>%s</table>' % tr)


def render_oversold_v2(ov):
    """新版超跌反弹 v2（看板第五章，主要展示策略）。ov 来自 market.json 的 oversold_v2 字段。
    2026-11-25 起与「KHunter 观察」互换位置：v2 在前（五），KHunter 在后（六）。"""
    if not ov or not ov.get('rows'):
        return ''
    rows = ov.get('rows') or []
    tr = []
    for r in rows:
        theme = r.get('theme') or '—'
        src = r.get('theme_src') or '无'
        label = theme + '（行业）' if src in ('行业兜底', '生效行业') else theme
        td = '<td title="题材来源：%s">%s</td>' % (esc(src), esc(label))
        fd = r.get('fam_dir') or '—'
        idd = r.get('ind_dir') or '—'
        try:
            pr = int(r.get('prio') or 10)
        except (TypeError, ValueError):
            pr = 10
        cls = 'ddx a' if pr <= 3 else ('ddx c' if pr >= 7 else 'ddx')
        tip = '族：%s（%s）｜行业：%s（%s）｜组合优先级 P%d' % (
            r.get('fam') or '—', fd, r.get('ind') or '—', idd, pr)
        td2 = ('<td><span class="%s" title="%s">%s·%s</span></td>'
               % (cls, esc(tip), esc(fd), esc(idd)))
        tr.append('<tr><td class="mono">%s</td><td>%s</td><td>%s</td>%s%s'
                  '<td class="r mono">%s</td><td class="r mono %s">%+.2f</td>'
                  '<td class="r mono">%s</td></tr>'
                  % (esc(r.get('code')), esc(r.get('name')), char_tag(r.get('code')), td, td2,
                     esc(r.get('close')), pct_cls(float(r.get('chg') or 0)),
                     float(r.get('chg') or 0), esc(r.get('mv'))))
    note = ('<div class="note"><b>规则</b>（全部只用 T 日及之前数据，无前视）：'
            '① <b>C1 腰斩</b>＝收盘价 ≤ 近 120 日最高价 × 50%；'
            '② <b>C3 反弹上限</b>＝较近 100 日最低价反弹 ≤ 30%；'
            '③ <b>KDJ 存在型底背离</b>＝近 5 日内出现过「当日最低价创新低、但 J 值高于此前的某一个低点日」'
            '（J＝3K−2D，K/D 为 KDJ(9,3,3) 的 1/3 指数平滑）；'
            '④ <b>三重 gate</b>＝在当日全部 B 信号票内，'
            '<b>AMP20</b>（过去 20 日平均振幅，即 (最高−最低)/昨收 的 20 日均值）、'
            '<b>VOL20</b>（过去 20 日日收益率的标准差）、'
            '<b>当日成交额分位</b>（当日成交额在全市场横截面的百分位，数值越小越冷门）'
            '三项各取最低的 50%，取交集。<br>'
            '表格按<b>族×行业强弱组合优先级</b>排序（P1 最优；同组内按成交额分位升序）；'
            '已剔 ST/*ST、退市、北交所、当日停牌、上市不足 120 根 K 线、'
            '<b>无题材归属（无族）</b>。<br>'
            '<b>族/行业</b>列＝所属细分族与东财行业近 20 日收益的强弱档（在当日全部族/行业中取三分位：'
            '弱 &lt; 1/3 ≤ 中 &lt; 2/3 ≤ 强），写作「族档·行业档」，例如 <b>中·强</b>＝族中性、行业强。'
            '组合优先级取自 v2 <b>后半样本</b>（2023-05 之后，贴近当前市场环境）的 fwd5 / fwd10 超额等权均值，'
            '括号内为 fwd5 / fwd10 日均超额（%）：'
            '<b>强·弱 P1</b>（+1.11/+1.70）&gt; 中·强 P2（+0.62/+1.46）&gt; 弱·中 P3（+1.01/+0.99）'
            '&gt; 中·弱 P4（+0.60/+1.32）&gt; 弱·弱 P5（+0.63/+1.13）&gt; 中·中 P6（+0.57/+1.05）'
            '&gt; 强·中 P7（+0.42/+0.81）&gt; 强·强 P8（−0.02/−0.05）&gt; 弱·强 P9（+0.10/−0.18）。'
            'P8 / P9 在后半样本已无正超额，属末位档；'
            'P1~P6 在后半再对折的两段子样本里方向一致，P7~P9 则有反复（样本量小）。<br>'
            '排序只决定<b>看板呈现顺序</b>，不参与打分、不改变信号集、不是买入建议；'
            '该排序刻意只用<b>后半样本</b>标定：前半（2020-01~2023-05）的组合优劣与后半明显不同'
            '（强族弱行业在前半并无优势），说明它高度依赖市场状态；'
            '<b>一旦风格切换回 2020~2022 式的大盘核心资产行情，本顺序需重新标定</b>。<br>'
            '本策略已通过项目完整七关检验（用户口径：交易成本不计入），作为看板主要展示策略；'
            '<b>不进 Top5、不参与打分、不构成推荐</b>。</div>')
    dd = ov.get('dedup') or {}
    hid = dd.get('hidden') or 0
    nf = ov.get('no_fam') or {}
    nfs = nf.get('shown') or 0
    if dd:
        win = dd.get('window') or 1
        before = dd.get('before') or (len(rows) + hid)
        title = ('六、新版超跌反弹 v2（全市场，主要展示策略，今日新增 %d 只 · %s）'
                 % (len(rows), esc(ov.get('trade_date') or '')))
        note = note.replace('</div>', '⑥ <b>去重</b>＝近 <b>%d 个交易日</b>内命中过该策略的票，'
                            '今天不再展示（<b>一个窗口内只出现第一次</b>，走出窗口后再触发才算新首次）。<br>'
                            '⑦ <b>今日流程</b>：gate 后 <b>%d 只</b> → 去重隐藏 <b>%d 只</b> → '
                            '候选 <b>%d 只</b> → 剔除无族 <b>%d 只</b> → 展示 <b>%d 只</b>。</div>'
                            % (win, before, hid, before - hid, nfs, len(rows)))
    else:
        title = ('六、新版超跌反弹 v2（全市场，主要展示策略，%d 只 · %s）'
                 % (len(rows), esc(ov.get('trade_date') or '')))
    cnote = ('<div class="sub" style="margin:8px 0 6px"><b>涨跌幅配色（全页同口径）</b>：'
             '<span class="up-h">大红 ≥+5%</span>（加粗）· <span class="up-l">浅红 0~+5%</span> · '
             '<span class="down-l">浅绿 −5%~0</span> · <span class="down-h">大绿 ≤−5%</span>（加粗）'
             '<span class="mob-tip" style="margin-top:2px;color:#b45309">'
             '← 表格可左右滑动，右侧为收盘 / 当日涨跌% / 市值 →</span></div>')
    return ('<h2>%s</h2>' % title + note + cnote +
            '<div class="tw"><table><tr><th>代码</th><th>名称</th><th>股性</th><th>题材</th><th>族/行业</th>'
            '<th class="r">收盘</th><th class="r">当日涨跌%%</th><th class="r">市值亿</th></tr>'
            '%s</table></div>' % ''.join(tr))




def render_lbc(lb):
    """破底翻候选（深跌次日低开高走，手册 §6.60）。数据来自 market.json 的 lbc 字段。

    2026-11-25 用户裁决：判据固定为 C0 六条 + 当日涨幅 ≥3%。
    独立区块：不进打分、不进 Top5、不改变超跌反弹 v2；命中 0 只时整块不显示（脉冲型信号）。
    """
    if not lb or not lb.get('rows'):
        return ''
    rows = sorted(lb.get('rows') or [], key=lambda r: -(float(r.get('chg') or 0)))
    total = len(rows)
    shown = rows[:LBC_SHOW_MAX]
    tr = []
    for r in shown:
        theme = r.get('theme') or '—'
        src = r.get('theme_src') or '无'
        label = theme + '（行业）' if src in ('行业兜底', '生效行业') else theme
        td = '<td title="题材来源：%s">%s</td>' % (esc(src), esc(label))
        fam = r.get('fam') or '—'
        dd = r.get('dd120')
        dd_txt = ('%.1f' % float(dd)) if dd not in (None, '') else '—'
        tr.append('<tr><td class="mono">%s</td><td>%s</td><td>%s</td>%s<td title="%s">%s</td>'
                  '<td class="r mono %s">%+.2f</td><td class="r mono %s">%+.2f</td>'
                  '<td class="r mono">%s</td><td class="r mono">%s</td>'
                  '<td class="r mono">%s</td><td class="r mono">%s</td></tr>'
                  % (esc(r.get('code')), esc(r.get('name')), char_tag(r.get('code')), td,
                     esc(r.get('ind') or ''), esc(fam),
                     pct_cls(float(r.get('prev_chg') or 0)), float(r.get('prev_chg') or 0),
                     pct_cls(float(r.get('chg') or 0)), float(r.get('chg') or 0),
                     esc(r.get('vr5') if r.get('vr5') not in (None, '') else '—'),
                     esc(dd_txt), esc(r.get('close')), esc(r.get('mv'))))
    cap = ''
    if total > len(shown):
        cap = ('<div class="sub" style="margin:6px 0"><b>今日命中 %d 只，本表只列涨幅前 %d 只</b>'
               '（暴跌次日会成百上千只同时命中，全列会拖垮手机端）。</div>'
               % (total, len(shown)))
    note = ('<div class="note"><b>规则</b>（判据固定，全部只用 T 日及之前数据，无前视）：'
            '<b>前日跌幅 ≤ −5%</b> → <b>低开</b>（今开 &lt; 昨收）→ <b>收复昨收</b>（今收 &gt; 昨收）→ '
            '<b>破前日低</b>（今低 &lt; 昨低，先破后立）→ <b>VR5 ≥ 1.3</b> → '
            '<b>深跌区</b>（今收 ≤ 近 120 日最高 × 0.75）→ <b>当日涨幅 ≥ 3%</b>。<br>'
            '<b>VR5</b>＝当日成交量 ÷ 前 5 日平均成交量（1.3 即比常态放量三成，衡量承接力度）；'
            '<b>回撤%</b>＝1 − 今收 ÷ 近 120 日最高，数值越大离前高越远（本判据只认回撤 ≥25% 的深跌票）。<br>'
            '这就是「深跌 → 次日低开再破一次新低 → 放量收回昨收」的<b>破底翻</b>形态，'
            '全样本 fwd2 超额 <b>+1.57%</b>（t 3.03、抽稀 t 2.09）、胜率 57.5%、中位 +0.91%、'
            '日均约 5 只 —— 正确预期是 <b>2~3 日反弹的统计套利</b>，不是抓连板；'
            '按「抓连板」用，5 只里亏 3~4 只是常态。<br>'
            '已实测否决三条排除逻辑（不创阶段新低 / KDJ 的 J 翘头 / 板块内断层第一），均为负向，故不加。<br>'
            '<b>独立区块</b>：按当日涨幅降序；不进打分、不进 Top5、不改变超跌反弹 v2；'
            '命中 0 只时整块不显示（信号是脉冲型，多数日子 0~5 只）。</div>')
    title = '六之二、破底翻候选（深跌次日低开高走，独立判据，%d 只 · %s）' % (
        total, esc(lb.get('trade_date') or ''))
    return ('<h2>%s</h2>' % title + note + cap +
            '<div class="tw"><table><tr><th>代码</th><th>名称</th><th>股性</th><th>题材</th><th>族</th>'
            '<th class="r">前日涨跌%%</th><th class="r">当日涨跌%%</th><th class="r">VR5</th>'
            '<th class="r">回撤%%</th><th class="r">收盘</th><th class="r">市值亿</th></tr>'
            '%s</table></div>' % ''.join(tr))


def render_foot(narr):
    return ('<div class="disc">%s<br><br>本页由数据管线自动生成，'
            '仅供本人交易参考，不构成投资建议。'
            '<b>观察池自 2026-11-17 起不再做池内排名</b>：池内个股只做两件事——'
            '标出 KHunter / 超跌反弹是否命中，以及列示潜在启动题材的族内可选个股。'
            '成交额不参与任何打分、不影响任何排序。逻辑纯度仅作展示、不计分。<br>'
            '<b>位置60</b>（60日价格位置）=（今收 − 60日最低）÷（60日最高 − 60日最低）×100：'
            '100 = 创 60 日新高，0 = 60 日最低。它衡量股价在近 60 日箱体里的相对位置，'
            '不是「最近涨了多少」。<br>'
            '<b>股性标签</b>（500 个交易日，每月初重算）：<b>优</b>=跟涨不跟跌、<b>中</b>=跟涨也跟跌、'
            '<b>差</b>=跟跌不跟涨、<b>钝</b>=都不跟（参照组涨 1%% 而个股涨幅不足 0.8%% 即视为不跟）。'
            '参照组按「跟谁最像」分级取：与所属细分族相关系数 ≥0.40 就按<b>族内</b>算；'
            '不足 0.40 或没有题材归属时，依次在<b>大方向 / 行业 / 全市场等权</b>里取最相关的一组，'
            '具体参照写在鼠标悬停提示里。最相关仍 &lt;0.15、或上市不满 120 个交易日 → 标「不评」。'
            '标签带<b>虚线边框</b>＝相关系数偏低或前后半窗口不一致（优/差两档尤其不稳），只作当期状态参考。'
            '<b>纯标签：不参与打分、不影响排序、不构成推荐</b>。<br>'
            '公式与阈值为实验参数，未做历史回测，不保证未来有效。</div>'
            % (narr.get('foot') or ''))


def load_oos_ledger(oos_path=None):
    """读取方向 4 OOS 实盘追踪台账 JSON；缺失或异常一律 fail-open 返回 {}。"""
    p = oos_path or os.path.join(DATA_DIR, 'oos_ledger.json')
    try:
        if p and os.path.exists(p):
            return json.load(open(p, encoding='utf-8'))
    except Exception:
        return {}
    return {}


def _oos_pct_span(v, digits=2):
    if v is None:
        return '<span class="flat">—</span>'
    return '<span class="%s">%+.{d}f%%</span>'.format(d=digits) % (pct_cls(v), float(v))


def _oos_pair_cell(abs_v, ex_v=None, show_ex=True):
    if abs_v is None:
        return '<td class="r mono flat">—</td>'
    if show_ex and ex_v is not None:
        return '<td class="r mono">%s <span class="sub">/ %s</span></td>' % (
            _oos_pct_span(abs_v), _oos_pct_span(ex_v))
    return '<td class="r mono">%s</td>' % _oos_pct_span(abs_v)


def _oos_daily_fwd_cell(r, fk):
    st = r.get('top1_status')
    if st == 'one_word_up':
        return '<td class="r mono"><span class="tag w">%s</span></td>' % esc(
            r.get('top1_unbuyable_reason') or '一字涨停')
    if st == 'suspended':
        return '<td class="r mono"><span class="tag gy">%s</span></td>' % esc(
            r.get('top1_unbuyable_reason') or '停牌')
    val = (r.get('top1') or {}).get(fk)
    if val is None:
        return '<td class="r mono flat">待结</td>'
    return '<td class="r mono">%s</td>' % _oos_pct_span(val)


def render_oos_ledger(oos):
    """方向 4：真样本外（OOS · HYBRID）实盘追踪台账（纯 B6 展示，不含任何 B5 建议）。"""
    if not SHOW_OOS_LEDGER or not isinstance(oos, dict):
        return ''
    recs_all = oos.get('records') or []
    if not isinstance(recs_all, list) or not recs_all:
        return ''
    meta = oos.get('meta') or {}
    start_date = str(meta.get('start_date') or '20261227')
    hybrid_recs = [
        r for r in recs_all
        if isinstance(r, dict) and (
            r.get('is_hybrid_oos') is True
            or ('is_hybrid_oos' not in r and str(r.get('trade_date') or '') >= start_date)
        )
    ]
    if not hybrid_recs:
        return ''

    summary_h = (oos.get('summary') or {}).get('hybrid_oos') or {}
    s_all = summary_h.get('all') or {}
    s_bear = summary_h.get('bear') or {}
    s_bull = summary_h.get('bull') or {}
    hz = s_all.get('horizons') or {}
    h2 = hz.get('fwd2') or {}
    h3 = hz.get('fwd3') or {}
    h5 = hz.get('fwd5') or {}
    rk2 = s_all.get('risk_fwd2') or {}

    n_sig = int(s_all.get('n_signals') if s_all.get('n_signals') is not None else len(hybrid_recs))
    n_f2 = int(h2.get('n_settled') or 0)
    n_bear = int(s_bear.get('n_signals') or sum(1 for r in hybrid_recs if r.get('bear') is True))
    n_bull = int(s_bull.get('n_signals') or sum(1 for r in hybrid_recs if r.get('bear') is False))
    n_ow = int(s_all.get('n_one_word_top1') or 0)

    badge = (' <span class="tag gy">样本积累中（n&lt;15 仅供参考）</span>' if n_f2 < 15 else '')
    sub_line = (
        '<div class="sub" style="margin:2px 0 10px">'
        '口径：T+1 开盘直买（剔一字涨停与停牌）→ T+2/3/5 当日 VWAP 卖，按 pct_chg 链式复权、不扣成本；'
        '起始日 <b>%s</b> · 截至行情日 <b>%s</b>%s</div>'
        % (esc(start_date), esc(meta.get('latest_hist_date') or '—'), badge)
    )

    f2_abs_txt = _oos_pct_span(h2.get('top1_abs'))
    f2_ex_txt = ('超额 %s' % _oos_pct_span(h2.get('top1_ex_pool'))) if h2.get('top1_ex_pool') is not None else '待结算'
    win_txt = ('%.1f%%' % float(rk2['win_rate_abs'])) if rk2.get('win_rate_abs') is not None else '—'
    ge10_txt = '≥+10%% <b>%d</b> 次' % int(rk2.get('ge10_count') or 0)
    worst_txt = _oos_pct_span(rk2.get('worst')) if rk2.get('worst') is not None else '—'
    p05_txt = ('p05 %s' % _oos_pct_span(rk2.get('p05'))) if rk2.get('p05') is not None else 'p05 样本不足'
    ic_all_txt = ('%+.4f' % float(h2['rank_ic_mean'])) if h2.get('rank_ic_mean') is not None else '—'
    ic_60_txt = ('近60日 %+.4f' % float(h2['rank_ic_60d'])) if h2.get('rank_ic_60d') is not None else '近60日 —'

    kpi = (
        '<div class="snap">'
        '<div class="sbox"><div class="k">HYBRID 跟踪期数</div>'
        '<div class="v mono">%d / %d</div><div class="d">已结 fwd2 · 熊 %d / 牛 %d</div></div>'
        '<div class="sbox"><div class="k">Top1 均 fwd2</div>'
        '<div class="v mono">%s</div><div class="d">%s</div></div>'
        '<div class="sbox"><div class="k">Top1 胜率 · 尖端</div>'
        '<div class="v mono">%s</div><div class="d">%s</div></div>'
        '<div class="sbox"><div class="k">一字板 · 左尾</div>'
        '<div class="v mono">%d 天</div><div class="d">最差 %s · %s</div></div>'
        '<div class="sbox"><div class="k">滚动 Rank IC</div>'
        '<div class="v mono">%s</div><div class="d">fwd2 · %s</div></div>'
        '</div>'
        % (n_f2, n_sig, n_bear, n_bull, f2_abs_txt, f2_ex_txt,
           win_txt, ge10_txt, n_ow, worst_txt, p05_txt, ic_all_txt, ic_60_txt)
    )

    cmp_rows = [
        ('Top1', h2.get('n_settled'), h2.get('top1_abs'), h2.get('top1_ex_pool'),
         h3.get('top1_abs'), h3.get('top1_ex_pool'), h5.get('top1_abs'), h5.get('top1_ex_pool'), True),
        ('Top2 等权', h2.get('n_settled_top2'), h2.get('top2_abs'), h2.get('top2_ex_pool'),
         h3.get('top2_abs'), h3.get('top2_ex_pool'), h5.get('top2_abs'), h5.get('top2_ex_pool'), True),
        ('Top5 等权', h2.get('n_settled_top5'), h2.get('top5_abs'), h2.get('top5_ex_pool'),
         h3.get('top5_abs'), h3.get('top5_ex_pool'), h5.get('top5_abs'), h5.get('top5_ex_pool'), True),
        ('观察池等权', h2.get('n_settled_pool'), h2.get('pool_ew'), None,
         h3.get('pool_ew'), None, h5.get('pool_ew'), None, False),
        ('中证1000(C→C)', h2.get('n_settled_csi'), h2.get('csi1000_c2c'), None,
         h3.get('csi1000_c2c'), None, h5.get('csi1000_c2c'), None, False),
    ]
    cmp_tr = []
    for label, n_st, a2, e2, a3, e3, a5, e5, show_ex in cmp_rows:
        n_txt = str(int(n_st)) if n_st is not None else '—'
        cmp_tr.append(
            '<tr><td><b>%s</b></td><td class="r mono">%s</td>%s%s%s</tr>'
            % (esc(label), n_txt,
               _oos_pair_cell(a2, e2, show_ex),
               _oos_pair_cell(a3, e3, show_ex),
               _oos_pair_cell(a5, e5, show_ex))
        )
    cmp_tbl = (
        '<div class="tw" style="margin-top:8px"><table>'
        '<tr><th>组合</th><th class="r">已结期数</th>'
        '<th class="r">fwd2 绝对 / 超额</th><th class="r">fwd3 绝对 / 超额</th><th class="r">fwd5 绝对 / 超额</th></tr>'
        '%s</table></div>' % ''.join(cmp_tr)
    )

    recent = sorted(hybrid_recs, key=lambda x: str(x.get('trade_date') or ''), reverse=True)[:20]
    det_tr = []
    for r in recent:
        td_s = esc(r.get('trade_date') or '')
        bear_v = r.get('bear')
        mode_s = esc(r.get('rot_mode') or '—')
        reg_s = ('熊' if bear_v is True else ('牛' if bear_v is False else '—'))
        st_txt = '%s · %s' % (reg_s, mode_s)
        t1_nm = esc(r.get('top1_name') or '—')
        t1_cd = esc(r.get('top1_code') or '')
        t1_lbl = ('%s <span class="sub mono">%s</span>' % (t1_nm, t1_cd)) if t1_cd else t1_nm
        gap_v = r.get('top1_open_gap_pct')
        gap_cell = ('<td class="r mono">%s</td>' % _oos_pct_span(gap_v)) if gap_v is not None else '<td class="r mono flat">—</td>'
        t2_f2 = (r.get('top2_ew') or {}).get('fwd2')
        t2_cell = ('<td class="r mono">%s</td>' % _oos_pct_span(t2_f2)) if t2_f2 is not None else '<td class="r mono flat">待结</td>'
        p_f2 = (r.get('pool_ew') or {}).get('fwd2')
        p_cell = ('<td class="r mono">%s</td>' % _oos_pct_span(p_f2)) if p_f2 is not None else '<td class="r mono flat">待结</td>'
        det_tr.append(
            '<tr><td class="mono">%s</td><td>%s</td><td>%s</td>%s%s%s%s%s%s</tr>'
            % (td_s, st_txt, t1_lbl, gap_cell,
               _oos_daily_fwd_cell(r, 'fwd2'),
               _oos_daily_fwd_cell(r, 'fwd3'),
               _oos_daily_fwd_cell(r, 'fwd5'),
               t2_cell, p_cell)
        )
    det_tbl = (
        '<div class="sub" style="margin:12px 0 4px"><b>逐日明细（近 %d 个 HYBRID 交易日，按信号日倒序）</b>'
        '<span class="mob-tip" style="color:#b45309">← 表格可左右滑动 →</span></div>'
        '<div class="tw"><table>'
        '<tr><th>信号日</th><th>状态</th><th>Top1 标的</th><th class="r">T+1 开盘跳空</th>'
        '<th class="r">Top1 fwd2</th><th class="r">Top1 fwd3</th><th class="r">Top1 fwd5</th>'
        '<th class="r">Top2(fwd2)</th><th class="r">池等权 fwd2</th></tr>'
        '%s</table></div>' % (len(det_tr), ''.join(det_tr))
    )
    return '<h2>四、真样本外实盘追踪台账（OOS · HYBRID）</h2>' + sub_line + kpi + cmp_tbl + det_tbl


def render(data_dir, narrative_path, out_path, oos_path=None):
    market = load(os.path.join(data_dir, 'market.json'))
    picks = load(os.path.join(data_dir, 'picks.json'), [])
    scored = load(os.path.join(data_dir, 'scored.json'), [])
    dropped = load(os.path.join(data_dir, 'dropped.json'), [])
    picks_market = load(os.path.join(data_dir, 'picks_market.json'), [])
    narr = load(narrative_path)
    oos = load_oos_ledger(oos_path)
    css = open(os.path.join(BASE, 'template.css'), encoding='utf-8').read()

    td = market.get('trade_date') or os.path.basename(data_dir.rstrip('/\\'))
    gen = narr.get('generated_at_label') or (market.get('generated_at') or '')[:16].replace('T', ' ')

    global _SF_MAP_ROT
    _SF_MAP_ROT = (market.get('rotation') or {}).get('subfamily_map')
    _rot0 = market.get('rotation') or {}
    _ml0 = _rot0.get('mainline') or {}
    _ML_CTX['n_themes'] = int(_rot0.get('n_themes') or 0)
    _ML_CTX['confirmed'] = set(_ml0.get('confirmed_clusters') or [])
    _ML_CTX['emerging'] = set(_ml0.get('emerging_clusters') or [])
    uscan = ((market.get('rotation') or {}).get('universe_scan')
             or load(UNIVERSE_SCAN_JSON))
    ice = (market.get('rotation') or {}).get('icepoint_scan') or load(ICEPOINT_SCAN_JSON)
    # 潜在启动扫描的 config 版本比 market.json 内嵌版更新（含族内个股 top 字段），
    # 交易日一致时优先用 config，避免渲染出缺列的旧结构。
    _ice_fresh = load(ICEPOINT_SCAN_JSON)
    if _ice_fresh and str(_ice_fresh.get('trade_date') or '') == str(td):
        ice = _ice_fresh
    sfs = (market.get('rotation') or {}).get('subfamily_strength') or load(SUBFAMILY_STRENGTH_JSON)
    ev = load(os.path.join(data_dir, 'event_driven.json'), {})
    _rank_frame = (
            '<div class="sub" style="margin-bottom:12px">排名即优先级。'
            '<b>只买 1 只 → 取第 1 名；买 2 只 → 取第 1 + 2 名。</b><br>'
            '<b>排序键 = 综合评分 + 题材热度加分</b>（热题材在池内凑不够 3 只时启用，满分 30，'
            '按所选题材热度分位给分）。因此<b>综合评分高但题材偏冷的票会排到后面</b>，'
            '两者不一致时以排序分为准。<br>'
            '评分框架（2026-12-15 动量减半）：<b>资金流 20</b> + 基本面 10 + <b>5日动量 12.5</b> + '
            '<b>技术 20</b> + 市值适配 10 + <b>细分族强度 15</b> = 87.5（不含流动性维度）。<br>'
            '<b>5日动量</b> = 近 5 日涨幅在候选集内的横截面分位；2026-12-15 起满分由 25 减半至 12.5'
            '（该维只奖励「已经涨了」，池内 IC 全为负），其余四维权重不变。<br>'
            '<b>资金流</b> = 近 5 日主力（大单+特大单）净流入 ÷ 总市值，在候选集内取分位；2026-12-15 起满分由 30 降至 20；'
            '<b>市值适配</b> = 总市值在候选集内的分位取倒数（小市值高分）；'
            '<b>位置60</b> = 近 60 日高低区间中的相对位置，<b>已退出计分、仅作展示</b>。</div>')
    pool_top5_blocks = []
    if SHOW_POOL_TOP5:
        pool_top5_blocks.append('<h2>今日核心标的（池内 Top5 · 重点 Top1）</h2>')
        if SHOW_RANK_FRAME:
            pool_top5_blocks.append(_rank_frame)
        if SHOW_PICK_SCORE_DETAIL:
            pool_top5_blocks.append(
                '<div class="legend"><b>色条图例（按得分率着色，与涨跌的红/绿配色无关）：</b>'
                '<span><i class="qd" style="background:#0f8a4a"></i>优 · ≥85%</span>'
                '<span><i class="qd" style="background:#65a30d"></i>良 · 70–85%</span>'
                '<span><i class="qd" style="background:#d97706"></i>中 · 50–70%</span>'
                '<span><i class="qd" style="background:#9ca3af"></i>弱 · &lt;50%</span>'
                '<span style="color:var(--muted)">条宽＝得分率，颜色＝强弱档位；粗条为四维，细条为六维技术分。</span></div>')
        _bull_rs = bool((market.get('risk_controls') or {}).get('bull_top5_rs_rerank'))
        for i, r in enumerate(picks, 1):
            pool_top5_blocks.append(render_pick(r, i, narr, bull_rs=_bull_rs))
        if narr.get('summary'):
            pool_top5_blocks.append('<div class="note"><b>操作提示：</b>%s</div>' % narr['summary'])
    body = [render_head(td, market, gen), render_alert(narr),
            render_snap(market.get('env') or {}, market.get('regime'))]
    _pool = load_pool()
    body.extend(pool_top5_blocks)
    if SHOW_EARLY_RADAR:
        body.append(render_early_radar(
            compute_early_radar(data_dir, td, market, picks, scored, dropped, _pool)
        ))
    body.extend([
            render_rotation(market.get('rotation') or {}, ice or {}),
            render_events(ev or {}),
            fold('三、全市场热题材强势股（仅供观察，不进 Top5）',
                 render_universe_scan(uscan or {}), 'fold-sec'),
            fold('三之二、潜在启动题材（全档对照，仅供观察）',
                 render_icepoint(ice or {}), 'fold-sec'),
            render_pool_hits(market, _pool),
    ])
    _oos_html = render_oos_ledger(oos)
    if _oos_html:
        body.append(fold('四、真样本外实盘追踪台账（OOS · HYBRID）',
                         _oos_html, 'fold-sec'))
    if SHOW_MARKET_TOP5:
        body.append(render_market_picks(picks_market))
    body.append(fold('六、新版超跌反弹 v2（全市场，展示策略）',
                     render_oversold_v2(market.get('oversold_v2')), 'fold-sec'))
    if SHOW_LBC:
        body.append(fold('六之二、破底翻候选（独立判据）',
                         render_lbc(market.get('lbc')), 'fold-sec'))
    if SHOW_KHUNTER:
        body.append(render_khunter(market.get('khunter')))
    if SHOW_FOOT:
        body.append(render_foot(narr))

    doc = ('<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n<meta charset="UTF-8">\n'
           '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
           '<title>A股短线选股看板 · %s</title>\n<style>\n%s\n</style>\n</head>\n<body>\n'
           '<div class="wrap">\n%s\n</div>\n</body>\n</html>\n'
           % (datetime_fmt(td), css, '\n'.join(strip_aux_notes(b) for b in body)))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or '.', exist_ok=True)
    open(out_path, 'w', encoding='utf-8').write(doc)
    print('已生成 %s (%d 字节)' % (out_path, len(doc.encode('utf-8'))))
    return out_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--data', required=True, help='out/<YYYYMMDD> 目录')
    ap.add_argument('--narrative', required=True, help='文案 narrative.json')
    ap.add_argument('--out', required=True, help='输出 HTML 路径')
    ap.add_argument('--oos', default=None, help='可选：覆盖 OOS 台账 JSON 路径')
    a = ap.parse_args()
    render(a.data, a.narrative, a.out, oos_path=a.oos)
    return 0


if __name__ == '__main__':
    sys.exit(main())
