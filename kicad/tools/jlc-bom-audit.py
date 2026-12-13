#!/usr/bin/env python3
"""Where a JLCPCB assembly quote goes: per-part loading fees, sides, through-hole parts, stock, fee-free alternatives.

    jlc-bom-audit.py BOM.csv [CPL.csv] [--boards N] [--live]

BOM/CPL as written by jlc-fab.py (columns Comment, Designator, Footprint, LCSC / Designator, ..., Layer).
Reads the local JLCPCB DB (jlc-load-db.sh). For each row: library type, stock against N boards, unit price, and
whether it costs a loading fee. Basic and Preferred parts are fee-free; every distinct Extended part is about $3.
For an Extended resistor, capacitor or LED it lists fee-free parts with the same value (or colour) and package; for
other Extended parts, fee-free parts in the same subcategory and package as hints only (check pinout and ratings).

From the CPL: parts on the bottom force JLC's Standard PCBA (Economic is single-sided) with a second setup and
stencil; through-hole parts in the BOM add hand-soldering. Both are the usual reasons a small board's assembly quote
jumps from about $10 to over $100.

--live asks jlcpcb.com's parts API for each BOM part's current stock and Basic/Extended/Preferred status (sends only
the LCSC numbers). Use it before ordering: the downloaded catalogue's stock column is stale even on the day it is
downloaded (stock figures can be off by a factor of two or more either way).
"""
import urllib.request
import csv
import json
import os
import re
import sqlite3
import sys

DB = os.environ.get('JLC_DB', os.path.expanduser('~/Library/Application Support/kicad-mcp/jlcpcb_parts.db'))
FEE = 3.0
FREE = ('Basic', 'Preferred')


LIVE_URL = 'https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList'


def live(lcsc):
    """(library type, stock) from jlcpcb.com, or None. Unofficial API used by JLC's own parts search page."""
    body = json.dumps({'keyword': lcsc, 'currentPage': 1, 'pageSize': 5}).encode()
    req = urllib.request.Request(LIVE_URL, data=body, headers={'Content-Type': 'application/json',
                                                               'User-Agent': 'Mozilla/5.0'})
    try:
        d = json.load(urllib.request.urlopen(req, timeout=20))
    except Exception as e:  # network or API change: say so, fall back to the DB
        print('live lookup failed for %s: %s' % (lcsc, e), file=sys.stderr)
        return None
    for x in ((d.get('data') or {}).get('componentPageInfo') or {}).get('list') or []:
        if x.get('componentCode') == lcsc:
            lt = 'Preferred' if x.get('preferredComponentFlag') else \
                {'base': 'Basic', 'expand': 'Extended'}.get(x.get('componentLibraryType'), x.get('componentLibraryType'))
            return lt, int(x.get('stockCount') or 0)
    return None


def rows(path):
    with open(path, newline='', encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def price(js, qty):
    try:
        tiers = json.loads(js or '[]')
    except ValueError:
        return None
    p = None
    for t in sorted(tiers, key=lambda t: t['qty']):
        if qty >= t['qty'] or p is None:
            p = t['price']
    return p


def ohms(text):
    m = re.search(r'(?:^|[ ~])(\d+(?:\.\d+)?)([kM]?)Ω', text or '')
    return float(m.group(1)) * {'': 1, 'k': 1e3, 'M': 1e6}[m.group(2)] if m else None


def nearest_resistors(con, pkg, value, n=4):
    """Fee-free resistors in the package closest in value (log ratio): for dividers and series resistors."""
    import math
    seen = {}
    for lcsc, mfr, lt, stock, desc in con.execute(
            "SELECT lcsc, mfr_part, library_type, stock, substr(description, 1, 60) FROM components WHERE package=? "
            "AND library_type IN ('Basic','Preferred') AND subcategory LIKE '%Chip Resistor%' AND stock>1000 "
            "ORDER BY stock DESC", (pkg,)):
        v = ohms(desc)
        if v and v > 0 and v not in seen:
            seen[v] = (lcsc, mfr, lt, stock, desc)
    return [seen[v] for v in sorted(seen, key=lambda v: abs(math.log(v / value)))[:n]]


def alternatives(con, part):
    lcsc, sub, pkg, desc = part['lcsc'], part['subcategory'] or '', part['package'], part['description'] or ''
    q = ("SELECT lcsc, mfr_part, library_type, stock, substr(description, 1, 60) FROM components WHERE package=? "
         "AND library_type IN ('Basic','Preferred') AND lcsc<>? AND stock>1000 AND %s ORDER BY stock DESC LIMIT 3")
    if 'Resistor' in sub:
        m = re.search(r'(?:^|[ ~])(\d+(?:\.\d+)?[kM]?Ω)', desc)
        if m:
            same = con.execute(q % "subcategory LIKE '%Resistor%' AND (description LIKE ? OR description LIKE ?)",
                               (pkg, lcsc, '% ' + m.group(1) + '%', m.group(1) + '%')).fetchall()
            if same:
                return same, 'same value'
            return nearest_resistors(con, pkg, ohms(desc)), 'NEAREST values: recheck the circuit (ratio, termination)'
    if 'Capacitor' in sub:
        m = re.search(r'(\d+(?:\.\d+)?[pnu]F)', desc)
        if m:
            return con.execute(q % "subcategory LIKE '%Capacitor%' AND description LIKE ?",
                               (pkg, lcsc, '%' + m.group(1) + '%')).fetchall(), 'same value (check voltage/dielectric)'
    if 'LED' in sub or 'LED' in desc:
        return con.execute(q % "description LIKE '%LED%'", (pkg, lcsc)).fetchall(), 'LED, any colour'
    return con.execute(q % 'subcategory=?', (pkg, lcsc, sub)).fetchall(), 'same subcategory+package: hints only'


def main():
    a = sys.argv[1:]
    if not a or a[0] in ('-h', '--help'):
        sys.exit(__doc__)
    boards = 5
    use_live = '--live' in a
    a = [x for x in a if x != '--live']
    if '--boards' in a:
        i = a.index('--boards')
        boards = int(a[i + 1])
        del a[i:i + 2]
    bom = rows(a[0])
    cpl = rows(a[1]) if len(a) > 1 else []
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    fee_parts, parts_cost, notes = [], 0.0, []
    print('%-9s %-10s %-24s %-10s %8s %5s %8s  %s' % ('LCSC', 'type', 'MPN', 'refs', 'stock', 'qty', 'unit$', 'comment'))
    for r in bom:
        lcsc = (r.get('LCSC') or '').strip()
        refs = [x.strip() for x in r.get('Designator', '').split(',') if x.strip()]
        n = len(refs) * boards
        part = con.execute('SELECT * FROM components WHERE lcsc=?', (lcsc,)).fetchone() if lcsc else None
        if not part:
            print('%-9s %-10s %-24s %-10s %8s %5d %8s  %s' % (lcsc or '-', 'NOT IN DB', '', ','.join(refs)[:10], '', n, '',
                                                           r.get('Comment', '')))
            notes.append('%s: %s not in the DB (typo, discontinued or DB too old)' % (','.join(refs), lcsc or 'no LCSC'))
            continue
        p = price(part['price_json'], n) or 0
        parts_cost += p * n
        lt, stock = part['library_type'], part['stock']
        if use_live:
            got = live(lcsc)
            if got:
                lt, stock = got
            else:
                notes.append('%s: no live data for %s (DB values shown)' % (','.join(refs), lcsc))
        flag = '' if lt in FREE else '  <- $%.0f fee' % FEE
        if stock < n:
            flag += '  <- stock %d < %d' % (stock, n)
        print('%-9s %-10s %-24s %-10s %8d %5d %8.4f  %s%s' % (lcsc, lt, part['mfr_part'][:24], ','.join(refs)[:10],
                                                             stock, n, p, r.get('Comment', '')[:20], flag))
        if lt not in FREE:
            fee_parts.append(part)
        if re.search(r'PinHeader|PinSocket|THT|_Vertical|DIP-', r.get('Footprint', '')):
            notes.append('%s looks through-hole (%s): JLC hand-solders it at extra cost; mark it DNP and solder it '
                         'yourself if you can' % (','.join(refs), r.get('Footprint')))
    bottom = sorted({c['Designator'] for c in cpl if c.get('Layer', '').lower().startswith('b')})
    print()
    print('stock and library type: %s' % ('jlcpcb.com live' if use_live else 'local DB snapshot (stale: use --live)'))
    print('loading fees: %d Extended parts x $%.0f = $%.0f;  parts for %d boards: $%.2f'
          % (len(fee_parts), FEE, FEE * len(fee_parts), boards, parts_cost))
    if bottom:
        print('BOTTOM SIDE: %d parts (%s): forces Standard PCBA, setup + stencil for each side (Economic is top-only)'
              % (len(bottom), ' '.join(bottom)))
    elif cpl:
        print('sides: top only (Economic PCBA possible)')
    for n in notes:
        print('note:', n)
    if fee_parts:
        print('\nfee-free alternatives for Extended parts:')
    for part in fee_parts:
        alts, how = alternatives(con, part)
        print('  %s %s (%s, %s):' % (part['lcsc'], part['mfr_part'], part['package'], how))
        for x in alts:
            print('      %-9s %-24s %-9s %8d  %s' % tuple(x))
        if not alts:
            print('      none')


if __name__ == '__main__':
    main()
