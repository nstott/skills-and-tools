#!/usr/bin/env python3
"""Check a .kicad_sch against schematic-quality signals and flag where it deviates (readability, information, correctness).

    sch-quality.py FILE.kicad_sch [--json OUT] [--no-erc]

Checks (each finding names the part / net / pin and the sheet position in mm):
  erc          kicad-cli ERC counts by type (run from the schematic folder so project libraries resolve)
  title-block  title, date and revision filled in
  notes        explanatory notes present (not just block headings)
  net-names    unnamed nets (`Net-(U1-XOUT)`) on IC / connector pins: name what you would probe
  wiring       parts drawn with no wires at all (labels straight on pins), 4-way wire junctions
  decoupling   every IC power pin net has at least one cap to GND; caps per IC vs supply pins
  ratings      bulk caps (>=1 uF): voltage rating vs the rail (DC-bias derating), rating shown in the value
  fields       footprint, LCSC and MPN on every assembled part; unannotated or duplicate references
  overlap      visible texts (reference, value, labels) that overlap (approximate boxes)
  identity     what a part *is* must agree everywhere: symbol name / description / keywords, Value, MPN, the JLCPCB
               catalogue entry for its LCSC number (part number, fixed vs adjustable, package) and the footprint
  pins         symbols with several visible pins at one point (their numbers print on top of each other) and hidden
               power-input pins (KiCad joins those to a global net named after the pin)
  datasheets   active parts to check against their datasheet's application circuit (see kicad-schematic-review)
"""
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kicad_sch import netlist  # noqa: E402
from kicad_sch.core import all_pins, key  # noqa: E402
from kicad_sch.sx import block_head, children  # noqa: E402

KICAD_CLI = os.environ.get('KICAD_CLI', '/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli')
JLC_DB = os.environ.get('JLC_DB', os.path.expanduser('~/Library/Application Support/kicad-mcp/jlcpcb_parts.db'))
GND_NAME = re.compile(r'^/?(GND|AGND|DGND|PGND|GNDA|GNDD|VSS|0V)$', re.I)
ACTIVE = re.compile(r'^(U|IC|Q|X|Y|D|LED|L|F|J|SW)\d')
CHAR_W = 0.9           # KiCad default font: measured ~0.9 x text size per character (digits and caps)
SMALL_BODY = 40.0      # mm^2: a symbol body smaller than this (passives) must not carry its own text inside it


def rail_volts(net):
    """Best guess at a rail's voltage from its name (+3V3 -> 3.3, VBUS -> 5)."""
    n = net.lstrip('/+').upper()
    m = re.match(r'^(\d+)V(\d*)', n)
    if m:
        return float(m.group(1) + ('.' + m.group(2) if m.group(2) else ''))
    if re.search(r'VBUS|USB_5V|^5V|VSYS', n):
        return 5.0
    return None


def farads(v):
    m = re.match(r'\s*([\d.]+)\s*([pnuµm]?)', (v or '').replace(',', '.'))
    if not m:
        return None
    return float(m.group(1)) * {'p': 1e-12, 'n': 1e-9, 'u': 1e-6, 'µ': 1e-6, 'm': 1e-3, '': 1}[m.group(2)]


def kicad_netlist(sch):
    d, f = os.path.split(os.path.abspath(sch))
    with tempfile.TemporaryDirectory() as t:
        out = os.path.join(t, 'n.xml')
        r = subprocess.run([KICAD_CLI, 'sch', 'export', 'netlist', '--format', 'kicadxml', '-o', out, f],
                           cwd=d, capture_output=True, text=True)
        if r.returncode or not os.path.exists(out):
            sys.exit('error: kicad-cli netlist export failed:\n' + r.stdout + r.stderr)
        root = ET.parse(out).getroot()
    comps = {}
    for c in root.find('components'):
        fields = {f.get('name'): (f.text or '') for f in c.iter('field')}
        lib = c.find('libsource')
        comps[c.get('ref')] = dict(value=c.findtext('value') or '', footprint=c.findtext('footprint') or '',
                                   datasheet=c.findtext('datasheet') or '', fields=fields,
                                   lib=(lib.get('lib') + ':' + lib.get('part')) if lib is not None else '',
                                   dnp=any(p.get('name') == 'dnp' for p in c.iter('property')),
                                   in_bom=not any(p.get('name') == 'exclude_from_bom' for p in c.iter('property')))
    nets = {}
    for n in root.find('nets'):
        nets[n.get('name')] = [(nd.get('ref'), nd.get('pin'), nd.get('pinfunction') or '', nd.get('pintype') or '') for nd in n]
    return comps, nets


def run_erc(sch):
    d, f = os.path.split(os.path.abspath(sch))
    with tempfile.TemporaryDirectory() as t:
        out = os.path.join(t, 'erc.json')
        subprocess.run([KICAD_CLI, 'sch', 'erc', '--severity-all', '--format', 'json', '-o', out, f], cwd=d,
                       capture_output=True, text=True)
        if not os.path.exists(out):
            return None
        data = json.load(open(out))
    vs = [v for s in data.get('sheets', []) for v in s.get('violations', [])]
    return vs


def jlc_desc(lcsc):
    if not lcsc or not os.path.exists(JLC_DB):
        return None
    try:
        con = sqlite3.connect('file:%s?mode=ro' % JLC_DB, uri=True)
        r = con.execute('select description, datasheet, mfr_part, package from components where lcsc = ?', (lcsc,)).fetchone()
        con.close()
        return r
    except sqlite3.Error:
        return None


GENERIC_LIBS = ('Device', 'power', 'Connector', 'Connector_Generic', 'Switch', 'Mechanical', 'Jumper')
CHIP_SIZES = ('01005', '0201', '0402', '0603', '0805', '1206', '1210', '1812', '2010', '2512', '1608', '2012', '3216',
              '2016', '2520', '3225', '5032', '7050')
FAMILIES = ('SOIC', 'SSOP', 'TSSOP', 'MSOP', 'SOP', 'QFN', 'DFN', 'WSON', 'VSON', 'SON', 'SOT-23', 'SOT-223', 'SOT-89',
            'LQFP', 'TQFP', 'QFP', 'BGA', 'SMA', 'SMB', 'SMC', 'SOD-123', 'SOD-323', 'DO-214')


def norm_pn(s):
    return re.sub(r'[^A-Z0-9]', '', (s or '').upper())


def package_traits(s):
    """(family, pins, size code) read from a footprint name or a catalogue package string."""
    u = (s or '').upper().replace('_', '-')
    fam = next((f for f in FAMILIES if f in u), None)
    if fam in ('SON', 'WSON', 'VSON', 'DFN'):
        fam = 'DFN/SON'
    if fam in ('SOP',):
        fam = 'SOIC'  # SOP-8 and SOIC-8 name the same package at most fabs
    m = re.search(r'(?:SOIC|SSOP|TSSOP|MSOP|SOP|QFN|DFN|WSON|VSON|SON|SOT-23|LQFP|TQFP|QFP)-(\d+)', u) or re.search(r'-(\d+)(?:PIN|P\b)', u)
    pins = int(m.group(1)) if m else None
    size = next((c for c in CHIP_SIZES if re.search(r'(?<!\d)%s(?!\d)' % c, u)), None)
    return fam, pins, size


def lib_props(text, lib_span):
    """{lib_id: {Description, ki_keywords, ...}} from the schematic's embedded library."""
    out = {}
    for sp in children(text, lib_span):
        if block_head(text, sp) != 'symbol':
            continue
        b = text[sp[0]:sp[1]]
        lid = re.match(r'\(symbol "([^"]+)"', b).group(1)
        head = b.split('\n\t\t\t(symbol "')[0]
        out[lid] = dict(re.findall(r'\(property "([^"]+)" "((?:[^"\\]|\\.)*)"', head))
    return out


def lib_graphics(text, lib_span):
    """{lib_id: (body_points, pin_segments)} in symbol units (y up): drawing points of every unit, and each pin's line."""
    out = {}
    for sp in children(text, lib_span):
        if block_head(text, sp) != 'symbol':
            continue
        lid = re.match(r'\(symbol "([^"]+)"', text[sp[0]:sp[1]]).group(1)
        pts, pins = [], []
        for sub in children(text, sp):
            if block_head(text, sub) != 'symbol':
                continue
            for g in children(text, sub):
                h, gb = block_head(text, g), text[g[0]:g[1]]
                if h == 'pin':
                    m = re.search(r'\(at ([-\d.]+) ([-\d.]+) ([-\d.]+)\)', gb)
                    ln = float((re.search(r'\(length ([-\d.]+)\)', gb) or [0, 0])[1])
                    x, y, a = float(m.group(1)), float(m.group(2)), math.radians(float(m.group(3)))
                    pins.append(((x, y), (x + ln * math.cos(a), y + ln * math.sin(a))))
                elif h in ('rectangle', 'polyline', 'arc', 'bezier'):
                    pts += [(float(a), float(b)) for a, b in re.findall(r'\((?:start|end|mid|xy) ([-\d.]+) ([-\d.]+)\)', gb)]
                elif h == 'circle':
                    c = re.search(r'\(center ([-\d.]+) ([-\d.]+)\)', gb)
                    r = float(re.search(r'\(radius ([-\d.]+)\)', gb).group(1))
                    cx, cy = float(c.group(1)), float(c.group(2))
                    pts += [(cx - r, cy - r), (cx + r, cy + r)]
        out[lid] = (pts, pins)
    return out


def place(pt, x, y, rot, mirror):
    px, py = pt
    if mirror == 'y':
        px = -px
    elif mirror == 'x':
        py = -py
    th = math.radians(rot)
    return (x + px * math.cos(th) - py * math.sin(th), y - (px * math.sin(th) + py * math.cos(th)))


def box_hits_segment(bx, a, b, step=0.15):
    n = max(1, int(math.hypot(b[0] - a[0], b[1] - a[1]) / step))
    for i in range(n + 1):
        x, y = a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n
        if bx[0] < x < bx[2] and bx[1] < y < bx[3]:
            return True
    return False


def text_boxes(text):
    """Approximate boxes of visible symbol fields and labels: (owner, kind, x0, y0, x1, y1, string)."""
    boxes = []
    for sp in children(text, (0, len(text))):
        h, b = block_head(text, sp), text[sp[0]:sp[1]]
        if h == 'symbol' and '(lib_id' in b.split('(property')[0]:
            ref = re.search(r'\(property "Reference" "([^"]*)"', b).group(1)
            if ref.startswith('#'):
                continue
            # a field is drawn at its own angle plus the symbol's rotation
            srot = float(re.search(r'\n\t\t\(at [-\d.]+ [-\d.]+ ([-\d.]+)\)', b).group(1))
            for m in re.finditer(r'\(property "([^"]+)" "([^"]*)"\s*\(at ([-\d.]+) ([-\d.]+) ([-\d.]+)\)(.*?)\n\t\t\)', b, re.S):
                if not m.group(2):
                    continue
                if '(hide yes)' in m.group(6):
                    continue
                s, x, y, ang = m.group(2), float(m.group(3)), float(m.group(4)), float(m.group(5)) + srot
                size = float((re.search(r'\(size ([\d.]+)', m.group(6)) or [0, 1.27])[1])
                w, hgt = CHAR_W * size * len(s), size
                if int(round(ang)) % 180 == 90:
                    w, hgt = hgt, w
                just = re.search(r'\(justify ([^)]*)\)', m.group(6))
                j = just.group(1) if just else ''
                x0 = x if 'left' in j else x - w if 'right' in j else x - w / 2
                if int(round(ang)) % 180 == 90:
                    x0 = x - w / 2
                    y0 = y - hgt if 'left' in j else y if 'right' in j else y - hgt / 2
                else:
                    y0 = y - hgt / 2
                boxes.append((ref, m.group(1), x0, y0, x0 + w, y0 + hgt, s))
        elif h in ('label', 'global_label'):
            m = re.match(r'\(%s "([^"]*)"\s*(?:\(shape [^)]*\)\s*)?\(at ([-\d.]+) ([-\d.]+) ([-\d.]+)\)' % h, b)
            s, x, y, ang = m.group(1), float(m.group(2)), float(m.group(3)), int(float(m.group(4)))
            w, hgt = CHAR_W * 1.27 * len(s), 1.27
            if ang == 0:
                bx = (x, y - hgt, x + w, y)
            elif ang == 180:
                bx = (x - w, y - hgt, x, y)
            elif ang == 90:
                bx = (x - hgt, y - w, x, y)
            else:
                bx = (x - hgt, y, x, y + w)
            boxes.append(('label@%g,%g' % (x, y), 'label', bx[0], bx[1], bx[2], bx[3], s))
    return boxes


def main():
    a = sys.argv[1:]
    out_json = None
    if '--json' in a:
        i = a.index('--json')
        out_json = a[i + 1]
        del a[i:i + 2]
    no_erc = '--no-erc' in a
    a = [x for x in a if x != '--no-erc']
    if len(a) != 1:
        sys.exit(__doc__)
    sch = a[0]
    text = open(sch).read()
    comps, nets = kicad_netlist(sch)
    sh, scomps, wires, labels, powers = netlist.load(sch)
    pos = {s['ref']: (s['x'], s['y']) for s in sh.symbols}
    findings = []

    def flag(check, sev, msg, ref=None):
        at = pos.get(ref) if ref else None
        findings.append(dict(check=check, severity=sev, msg=msg, at=at))

    # --- ERC
    if not no_erc:
        vs = run_erc(sch)
        if vs is None:
            flag('erc', 'warn', 'ERC did not run')
        else:
            c = Counter(v['type'] for v in vs)
            for t, n in c.most_common():
                sev = 'bad' if any(v['type'] == t and v.get('severity') == 'error' for v in vs) else 'warn'
                flag('erc', sev, '%d x %s: %s' % (n, t, next(v['description'] for v in vs if v['type'] == t)))

    # --- title block
    tb = re.search(r'\(title_block(.*?)\n\t\)', text, re.S)
    tbt = tb.group(1) if tb else ''
    for k in ('title', 'date', 'rev'):
        if not re.search(r'\(%s "[^"]+"' % k, tbt):
            flag('title-block', 'warn', 'title block has no %s' % k)

    # --- notes vs headings
    texts = [m.group(1) for m in re.finditer(r'\n\t\(text "((?:[^"\\]|\\.)*)"', text)]
    notes = [s for s in texts if len(s.split()) > 5 or '\\n' in s]
    if not notes:
        flag('notes', 'warn', '%d text item(s), all short headings: add notes for non-obvious choices (divider maths, strap '
             'states, DNP options, current budget, deviations from the reference design)' % len(texts))

    # --- unnamed nets on IC / connector pins
    for n, nodes in sorted(nets.items()):
        if not n.startswith('Net-('):
            continue
        ic = [(r, p, f) for r, p, f, t in nodes if re.match(r'^(U|IC|J|P)\d', r)]
        if ic:
            r, p, f = ic[0]
            fun = re.sub(r'_[A-Z]?\d+$', '', f) if f else 'pin %s' % p
            taken = fun.upper() in {x.lstrip('/').upper() for x in nets}
            flag('net-names', 'warn', '%s is unnamed but reaches %s %s: label it (e.g. %s)' % (
                n, r, fun, fun.upper() + ('_IN, since %s is taken' % fun.upper() if taken else '')), r)

    # --- wiring style
    pin_pts = defaultdict(set)
    for (ref, lid, x, y, rot, mir) in scomps:
        for (num, pt) in all_pins(sh.lib_pins, lid, x, y, rot, mir):
            pin_pts[ref].add(key(*pt))
    wire_pts = Counter()
    for (p1, p2) in wires:
        wire_pts[key(*p1)] += 1
        wire_pts[key(*p2)] += 1
    for ref, pts in sorted(pin_pts.items()):
        if ref.startswith('#') or not comps.get(ref):
            continue
        if not any(p in wire_pts for p in pts):
            flag('wiring', 'info', '%s has no wires: every pin is a label or power symbol (fine for headers; local parts read better wired)' % ref, ref)
    # labels belong on the free end of a stub (or a pin end), not in the middle of a wire
    def inside(k, a, b):
        (x, y), (x1, y1), (x2, y2) = k, a, b
        if (x, y) in (a, b):
            return False
        cross = (x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)
        return abs(cross) < 1 and min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2)
    # A label that only names a wire between two pins may sit on it; a label that *connects* to another place (its name
    # appears again) is a branch, and a branch drawn mid-wire is invisible: tee it off like any other connection.
    all_pin_pts = set().union(*pin_pts.values()) if pin_pts else set()
    uses = Counter(name for name, _ in labels)
    for name, pt in labels:
        k = key(*pt)
        if k in wire_pts or k in all_pin_pts or uses[name] < 2:
            continue
        if any(inside(k, key(*a), key(*b)) for a, b in wires):
            findings.append(dict(check='wiring', severity='warn', at=(round(pt[0], 2), round(pt[1], 2)),
                                 msg='label %s connects to %d other place(s) but sits in the middle of a wire, so the branch is '
                                     'invisible: tee it off (junction + short stub, label on the stub end)' % (name, uses[name] - 1)))
    four = [k for k, c in wire_pts.items() if c >= 4]
    for k in four:
        flag('wiring', 'warn', '4-way wire junction at (%.2f, %.2f): offset one branch so a missing dot cannot be misread' % (k[0] / 100, k[1] / 100))

    # --- decoupling coverage
    gnd = {n for n in nets if GND_NAME.match(n)}
    cap_nets = defaultdict(set)
    for n, nodes in nets.items():
        for r, p, f, t in nodes:
            if re.match(r'^C\d', r):
                cap_nets[r].add(n)
    decap_on = defaultdict(list)
    for c, ns in cap_nets.items():
        if ns & gnd:
            for n in ns - gnd:
                decap_on[n].append(c)
    for ic in sorted(r for r in comps if re.match(r'^(U|IC)\d', r)):
        pnets = Counter(n for n, nodes in nets.items() for r, p, f, t in nodes if r == ic and t == 'power_in' and n not in gnd)
        for n, pins in pnets.items():
            caps = decap_on.get(n, [])
            if not caps:
                flag('decoupling', 'bad', '%s: %d supply pin(s) on %s and no cap to GND on that net' % (ic, pins, n), ic)
            elif len(caps) < pins and pins > 1:
                flag('decoupling', 'info', '%s: %d supply pins on %s, %d cap(s) on the net (%s): check one per pin group' % (
                    ic, pins, n, len(caps), ','.join(sorted(caps))), ic)

    # --- capacitor ratings
    def net_volts(n, seen=()):
        v = rail_volts(n)
        if v or n in seen:
            return v
        # a net fed through a 2-pin part (RC filter, fuse, inductor) from a named rail takes that rail's voltage
        for r, p, f, t in nets.get(n, []):
            if re.match(r'^(R|L|F|FB)\d', r):
                other = [m for m, nodes in nets.items() if m != n and any(x[0] == r for x in nodes)]
                for m in other:
                    v = net_volts(m, seen + (n,))
                    if v:
                        return v
        return None
    for c in sorted(cap_nets, key=lambda r: int(re.sub(r'\D', '', r) or 0)):
        info = comps.get(c, {})
        f = farads(info.get('value'))
        if f is None or f < 1e-6 or info.get('dnp'):
            continue
        rail = [n for n in cap_nets[c] if n not in gnd]
        v = max([net_volts(n) or 0 for n in rail] or [0]) or None
        d = jlc_desc(info['fields'].get('LCSC'))
        rated = None
        if d:
            m = re.search(r'(\d+(?:\.\d+)?)\s*V\b', d[0])
            rated = float(m.group(1)) if m else None
            diel = re.search(r'\b(X5R|X7R|X6S|X7S|C0G|NP0|Y5V)\b', d[0])
        if not re.search(r'\d\s*V\b', info['value']) and 'Voltage' not in info['fields']:
            flag('ratings', 'info', '%s %s on %s: voltage rating not shown in the value (e.g. "%s/%gV")' % (
                c, info['value'], ','.join(rail), info['value'], rated or 10), c)
        if rated and v:
            if rated < v:
                flag('ratings', 'bad', '%s %s rated %gV on a %gV rail' % (c, info['value'], rated, v), c)
            elif rated < 2 * v and (not d or not diel or diel.group(1) not in ('C0G', 'NP0')):
                flag('ratings', 'warn', '%s %s %s rated %gV on %s (~%gV): class II ceramics lose roughly half their capacitance '
                     'at this ratio; check effective value against the datasheet minimum' % (
                         c, info['value'], diel.group(1) if d and diel else '', rated, ','.join(rail), v), c)

    # --- fields and references
    refs = Counter(re.sub(r'\?$', '', r) for r in comps)
    for r in comps:
        if r.endswith('?'):
            flag('fields', 'bad', '%s is not annotated' % r, r)
    for r, n in refs.items():
        if n > 1:
            flag('fields', 'bad', 'reference %s used %d times' % (r, n), r)
    for r, info in sorted(comps.items()):
        if r.startswith('#') or info['lib'].startswith('power:') or info['dnp']:
            continue
        missing = [k for k in ('LCSC', 'MPN') if not info['fields'].get(k)]
        if not info['footprint']:
            missing.insert(0, 'footprint')
        if missing and not re.match(r'^(H|TP|MH|FID)\d', r):
            flag('fields', 'warn', '%s (%s): missing %s' % (r, info['value'], ', '.join(missing)), r)

    # --- overlapping text: text vs text, vs symbol bodies and pins, vs wires (approximate boxes)
    boxes = text_boxes(text)
    graphics = lib_graphics(text, sh.lib_span)
    bodies, pinsegs = [], []
    for s in sh.symbols:
        pts, pins = graphics.get(s['lib_id'], ([], []))
        if pts:
            q = [place(p, s['x'], s['y'], s['rot'], s['mirror']) for p in pts]
            xs, ys = [p[0] for p in q], [p[1] for p in q]
            bodies.append((s['ref'], (min(xs), min(ys), max(xs), max(ys))))
        for p1, p2 in pins:
            pinsegs.append((s['ref'], place(p1, s['x'], s['y'], s['rot'], s['mirror']), place(p2, s['x'], s['y'], s['rot'], s['mirror'])))
    shown = []

    def hit(kind, msg, at):
        shown.append(dict(check='overlap', severity='warn', at=(round(at[0], 1), round(at[1], 1)), msg=msg + ' [approx]'))

    m = 0.2  # ignore grazes under 0.2 mm (the boxes are estimates)
    for i in range(len(boxes)):
        A = boxes[i]
        for j in range(i + 1, len(boxes)):
            B = boxes[j]
            if A[0] != B[0] and A[2] < B[4] - m and B[2] < A[4] - m and A[3] < B[5] - m and B[3] < A[5] - m:
                hit('text', '"%s" (%s %s) overlaps "%s" (%s %s)' % (A[6], A[0], A[1], B[6], B[0], B[1]), (A[2], A[3]))
        inner = (A[2] + m, A[3] + m, A[4] - m, A[5] - m)
        for ref, bb in bodies:
            area = (bb[2] - bb[0]) * (bb[3] - bb[1])
            if ref == A[0] and area >= SMALL_BODY:
                continue  # an IC's own reference/value inside its box is normal
            if inner[0] < bb[2] and bb[0] < inner[2] and inner[1] < bb[3] and bb[1] < inner[3]:
                who = 'its own symbol body' if ref == A[0] else 'the body of %s' % ref
                hit('body', '"%s" (%s %s) sits on %s' % (A[6], A[0], A[1], who), (A[2], A[3]))
        for ref, p1, p2 in pinsegs:
            if ref != A[0] and box_hits_segment(inner, p1, p2):
                hit('pin', '"%s" (%s %s) crosses a pin of %s' % (A[6], A[0], A[1], ref), (A[2], A[3]))
                break
        if A[1] != 'label':
            for (p1, p2) in wires:
                if box_hits_segment(inner, p1, p2):
                    hit('wire', '"%s" (%s %s) crosses a wire' % (A[6], A[0], A[1]), (A[2], A[3]))
                    break
    findings += shown[:25]
    if len(shown) > 25:
        flag('overlap', 'warn', '... %d more overlaps' % (len(shown) - 25))

    # --- part identity: symbol, value, MPN, catalogue entry and footprint must describe the same part
    lprops = lib_props(text, sh.lib_span)
    lib_of = {s['ref']: s['lib_id'] for s in sh.symbols}
    for r, info in sorted(comps.items()):
        lid = lib_of.get(r, info['lib'])
        if r.startswith('#') or info['dnp'] or not lid or lid.split(':')[0] == 'power':
            continue
        lib, _, sym = lid.partition(':')
        mpn = info['fields'].get('MPN', '')
        lcsc = info['fields'].get('LCSC', '')
        d = jlc_desc(lcsc)
        cat_desc, cat_pn, cat_pkg = (d[0], d[2], d[3]) if d else ('', '', '')
        lp = lprops.get(lid, {})
        sym_desc = lp.get('Description', '')
        first = sym_desc.split('. ')[0]
        kw = lp.get('ki_keywords', '')
        # 1. LCSC number and MPN name the same part
        if cat_pn and mpn and norm_pn(cat_pn) not in norm_pn(mpn) and norm_pn(mpn) not in norm_pn(cat_pn):
            flag('identity', 'bad', '%s: MPN %s but LCSC %s is %s' % (r, mpn, lcsc, cat_pn), r)
        # 2. a part-specific symbol's variant suffix must be in the MPN (FOO-33 symbol vs adjustable FOOGQW)
        if lib not in GENERIC_LIBS and mpn:
            m = re.search(r'-((?:\d+(?:\.\d+)?V?\d*)|ADJ|A)$', sym, re.I)
            if m and norm_pn(m.group(1)) not in norm_pn(mpn):
                flag('identity', 'warn', '%s: symbol %s carries variant "-%s" that the fitted MPN %s does not: rename the '
                     'symbol or fit that variant' % (r, sym, m.group(1), mpn), r)
            base = norm_pn(re.sub(r'-[^-]*$', '', sym)) if m else norm_pn(sym)
            if len(base) >= 4 and re.search(r'\d', base) and base[:4] != norm_pn(mpn)[:4]:
                flag('identity', 'warn', '%s: symbol %s and MPN %s look like different parts' % (r, sym, mpn), r)
        # 3. fixed vs adjustable output
        sym_side = ' '.join((sym, first, kw)).lower()
        sym_fixed = bool(re.search(r'\bfixed\b', sym_side)) or bool(re.search(r'-\d{2}$|-\d\.\dv?$', sym.lower()))
        sym_adj = bool(re.search(r'\badj(ustable)?\b', sym_side))
        cat = cat_desc.lower()
        if cat:
            if sym_fixed and 'adjustable' in cat:
                flag('identity', 'bad', '%s: symbol says fixed output (%s) but %s (LCSC %s) is ADJUSTABLE: it needs a feedback '
                     'divider; check FB wiring' % (r, sym, cat_pn or mpn, lcsc), r)
            if sym_adj and re.search(r'\bfixed\b', cat):
                flag('identity', 'bad', '%s: symbol says adjustable but %s (LCSC %s) is a FIXED-output part' % (r, cat_pn or mpn, lcsc), r)
        # 4. footprint package vs the catalogue package
        if cat_pkg and info['footprint']:
            ff, fp_pins, fs = package_traits(info['footprint'].split(':')[-1])
            cf, cp_pins, cs = package_traits(cat_pkg)
            if fp_pins and cp_pins and fp_pins != cp_pins:
                flag('identity', 'bad', '%s: footprint %s has %d pins, catalogue package %s has %d' % (
                    r, info['footprint'], fp_pins, cat_pkg, cp_pins), r)
            if fs and cs and fs != cs and not ({fs, cs} <= {'0402', '1005'} or {fs, cs} <= {'0603', '1608'} or {fs, cs} <= {'0805', '2012'} or {fs, cs} <= {'1206', '3216'}):
                flag('identity', 'bad', '%s: footprint size %s but catalogue package %s (%s)' % (r, fs, cs, cat_pkg), r)
            if ff and cf and ff != cf:
                flag('identity', 'warn', '%s: footprint family %s vs catalogue package %s' % (r, ff, cat_pkg), r)
        # 5. a Value that is a part number must be the fitted part
        val = info['value']
        if mpn and lib not in ('Device', 'power') and re.search(r'[A-Z]{2,}\d', val.upper()) and not re.search(r'\s', val):
            if norm_pn(val)[:5] != norm_pn(mpn)[:5]:
                flag('identity', 'warn', '%s: Value %s names a different part from MPN %s' % (r, val, mpn), r)

    # --- stacked and hidden pins in the symbols used on the sheet
    used = defaultdict(list)
    for s in sh.symbols:
        if not s['ref'].startswith('#'):
            used[s['lib_id']].append(s['ref'])
    for sp in children(text, sh.lib_span):
        if block_head(text, sp) != 'symbol':
            continue
        lid = re.match(r'\(symbol "([^"]+)"', text[sp[0]:sp[1]]).group(1)
        if lid not in used:
            continue
        at_pt = defaultdict(list)
        for sub in children(text, sp):
            if block_head(text, sub) != 'symbol':
                continue
            unit = re.match(r'\(symbol "[^"]*_(\d+)_\d+"', text[sub[0]:sub[1]])
            for pin in children(text, sub):
                if block_head(text, pin) != 'pin':
                    continue
                b = text[pin[0]:pin[1]]
                ptype = re.match(r'\(pin (\w+)', b).group(1)
                hidden = '(hide yes)' in b.split('(name')[0]
                num = re.search(r'\(number "([^"]*)"', b).group(1)
                name = re.search(r'\(name "([^"]*)"', b).group(1)
                xy = re.search(r'\(at ([-\d.]+) ([-\d.]+)', b).groups()
                at_pt[(unit.group(1) if unit else '0', xy)].append((num, name, hidden))
                if hidden and ptype == 'power_in':
                    flag('pins', 'warn', '%s pin %s (%s) is a hidden power input: KiCad connects it to a global net "%s" '
                         'whatever it is wired to; make it passive (stacked under a visible pin) or visible' % (
                             lid, num, name, name), used[lid][0])
        for (unit, xy), ps in at_pt.items():
            vis = [p_ for p_ in ps if not p_[2]]
            if len(vis) > 1:
                flag('pins', 'warn', '%s (%s): pins %s are stacked at one point and all visible, so their numbers print on top '
                     'of each other; keep one visible and hide the others (passive)' % (
                         lid, ','.join(used[lid]), '/'.join(p_[0] for p_ in vis)), used[lid][0])

    # --- datasheet checklist
    for r, info in sorted(comps.items()):
        if not ACTIVE.match(r) or info['dnp'] or re.match(r'^(J|SW)\d', r) and not info['datasheet']:
            continue
        lc = info['fields'].get('LCSC', '')
        ds = info['datasheet'] if info['datasheet'] not in ('', '~') else ((jlc_desc(lc) or ['', ''])[1] or '')
        flag('datasheets', 'info', '%s %s (%s, LCSC %s): compare with the datasheet application circuit%s' % (
            r, info['value'], info['fields'].get('MPN', ''), lc or '-', (': ' + ds) if ds else ' (no datasheet link)'), r)

    sev_order = {'bad': 0, 'warn': 1, 'info': 2}
    findings.sort(key=lambda f: (sev_order[f['severity']], f['check']))
    cnt = Counter(f['severity'] for f in findings)
    for f in findings:
        at = '  @ (%.1f, %.1f)' % tuple(f['at']) if f.get('at') else ''
        print('%-5s %-12s %s%s' % (f['severity'].upper(), f['check'], f['msg'], at))
    print('\n%d bad, %d warn, %d info  (%d parts, %d nets)' % (cnt['bad'], cnt['warn'], cnt['info'], len(comps), len(nets)))
    if out_json:
        json.dump(findings, open(out_json, 'w'), indent=1)


if __name__ == '__main__':
    main()
