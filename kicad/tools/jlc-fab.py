#!/usr/bin/env python3
"""JLCPCB assembly files: BOM and CPL from a KiCad project, checked against each other.

    jlc-fab.py FILE.kicad_pcb OUTDIR [--sch FILE.kicad_sch] [--rot REF=DEG ...]
                                                                write OUTDIR/bom-jlc.csv and OUTDIR/cpl-jlc.csv, then check
    jlc-fab.py --check BOM.csv CPL.csv                          check existing files only
Exit 0 when the pair is clean, 1 on any problem.

BOM: `kicad-cli sch export bom` (DNP excluded, run from the schematic's folder so project libraries resolve), one row
per LCSC number, every designator spelled out. JLC does not expand ranges: "C1-C4" is read as one
designator that matches nothing, and those parts are silently dropped from assembly. It also refuses two rows on
the same LCSC part ("Multiple lines in the BOM have been matched to the same part"), so parts that share an LCSC
number but differ in footprint or value text go on one row, with the footprints / values joined by " / ". Parts with no LCSC number
(test points, mounting holes, anything you place yourself) are left out and listed.
CPL: `kicad-cli pcb export pos` (both sides, DNP excluded), JLC columns, mm, KiCad's rotation plus any correction.
Both files CRLF, as JLC's own templates.

Rotation corrections: JLC's parts library has its own zero orientation per package, and for some (SOIC-8, some
inductors, SOT-23-5, USB-C) it differs from KiCad's, so a correct footprint shows rotated in JLC's preview. The board is
right; the CPL angle needs JLC's offset. Put the offsets, found by comparing JLC's pink pin-1 dot with the footprint's
pin 1 in the preview, in `jlc-rotations.txt` beside the .kicad_pcb (one `REF DEGREES  # note` per line; degrees are
added to KiCad's rotation, counter-clockwise), or pass `--rot REF=DEG`. Each applied correction is printed. Keep the
file in the project so every later export carries them.

Check: no designator ranges or duplicates, every BOM row has an LCSC number and no two rows share one, and the
BOM and CPL list the same designators (a part in one and not the other is not assembled).
"""
import csv
import os
import re
import subprocess
import sys
import tempfile

KICAD_CLI = os.environ.get('KICAD_CLI', '/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli')


def ref_key(r):
    m = re.match(r'([A-Za-z_#]*)(\d*)(.*)', r)
    return (m.group(1), int(m.group(2) or 0), m.group(3))


def kcli(*args, cwd=None):
    p = subprocess.run([KICAD_CLI, *args], capture_output=True, text=True, cwd=cwd)
    if p.returncode:
        sys.exit('kicad-cli %s failed:\n%s' % (' '.join(args[:3]), p.stderr))


def bom_rows(sch):
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, 'bom.csv')
        kcli('sch', 'export', 'bom', '--fields', 'Reference,Value,Footprint,LCSC', '--group-by', '', '--exclude-dnp',
             '-o', out, os.path.basename(sch), cwd=os.path.dirname(os.path.abspath(sch)))
        rows = list(csv.reader(open(out, newline='')))[1:]
    groups, skipped = {}, []
    for ref, val, fp, lcsc in rows:
        if ref.startswith('#'):
            continue  # power symbols, PWR_FLAG
        if not lcsc.strip():
            skipped.append(ref)
            continue
        groups.setdefault(lcsc.strip(), []).append((ref, val, fp))
    # one row per LCSC part: JLC matches every row to a part and refuses two rows on the same one (C6,C7 on a
    # modified 0402 footprint and C8,C25 on the stock one are still one 4.7 uF part)
    join = lambda xs: ' / '.join(dict.fromkeys(xs))
    out = []
    for lcsc, parts in groups.items():
        parts.sort(key=lambda p: ref_key(p[0]))
        out.append((join(p[1] for p in parts), [p[0] for p in parts], join(p[2] for p in parts), lcsc))
    return sorted(out, key=lambda r: ref_key(r[1][0])), sorted(skipped, key=ref_key)


def cpl_rows(pcb):
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, 'pos.csv')
        kcli('pcb', 'export', 'pos', '--format', 'csv', '--units', 'mm', '--side', 'both', '--exclude-dnp', '-o', out, pcb)
        rows = list(csv.DictReader(open(out, newline='')))
    return [(r['Ref'], r['PosX'], r['PosY'], r['Side'].capitalize(), r['Rot']) for r in rows]


def load_rotations(pcb, extra):
    """{ref: degrees} from jlc-rotations.txt beside the board, then --rot REF=DEG (which wins)."""
    rot = {}
    path = os.path.join(os.path.dirname(os.path.abspath(pcb)), 'jlc-rotations.txt')
    if os.path.exists(path):
        for n, line in enumerate(open(path), 1):
            line = line.split('#', 1)[0].strip()
            if not line:
                continue
            m = re.match(r'^(\S+)\s+([-+]?\d+(?:\.\d+)?)$', line)
            if not m:
                sys.exit('%s:%d: expected "REF DEGREES", got %r' % (path, n, line))
            rot[m.group(1)] = float(m.group(2))
    for e in extra:
        m = re.match(r'^([^=]+)=([-+]?\d+(?:\.\d+)?)$', e)
        if not m:
            sys.exit('--rot expects REF=DEG, got %r' % e)
        rot[m.group(1)] = float(m.group(2))
    return rot


def apply_rotations(cpl, rot):
    out, seen = [], set()
    for ref, x, y, side, r in cpl:
        if ref in rot:
            new = (float(r) + rot[ref]) % 360
            new = new - 360 if new > 180 else new
            print('rotation %s: %s -> %.6f (correction %+g)' % (ref, r, new, rot[ref]))
            r, seen = '%.6f' % new, seen | {ref}
        out.append((ref, x, y, side, r))
    for ref in sorted(set(rot) - seen, key=ref_key):
        print('warning: rotation correction for %s, which is not in the CPL (renamed, DNP or removed?)' % ref)
    return out


def write(outdir, bom, cpl, in_bom):
    os.makedirs(outdir, exist_ok=True)
    bp, cp = os.path.join(outdir, 'bom-jlc.csv'), os.path.join(outdir, 'cpl-jlc.csv')
    with open(bp, 'w', newline='') as f:
        w = csv.writer(f, quoting=csv.QUOTE_ALL, lineterminator='\r\n')
        w.writerow(['Comment', 'Designator', 'Footprint', 'LCSC'])
        for val, refs, fp, lcsc in bom:
            w.writerow([val, ','.join(refs), fp, lcsc])
    with open(cp, 'w', newline='') as f:
        f.write('Designator,Mid X,Mid Y,Layer,Rotation\r\n')
        for ref, x, y, side, rot in cpl:
            if ref in in_bom:  # placements JLC has no part for only raise its "missing data" dialog
                f.write('%s,%smm,%smm,%s,%s\r\n' % (ref, x, y, side, rot))
    return bp, cp


def check(bp, cp):
    problems = []
    bom = list(csv.reader(open(bp, newline='', encoding='utf-8-sig')))
    cpl = list(csv.reader(open(cp, newline='', encoding='utf-8-sig')))
    bh, ch = [h.strip().lower() for h in bom[0]], [h.strip().lower() for h in cpl[0]]
    try:
        di, li, cd = bh.index('designator'), bh.index('lcsc'), ch.index('designator')
    except ValueError as e:
        sys.exit('header not as JLC expects (%s): %s / %s' % (e, bom[0], cpl[0]))
    b = []
    for r in bom[1:]:
        refs = [d.strip() for d in r[di].split(',') if d.strip()]
        b += refs
        if not r[li].strip():
            problems.append('BOM row %s has no LCSC number' % r[di])
        problems += ['BOM designator "%s" is a range: JLC reads it as one name and assembles none of them' % d
                     for d in refs if re.search(r'\d\s*-\s*[A-Za-z]*\d', d)]
    lc = [r[li].strip() for r in bom[1:] if r[li].strip()]
    problems += ['LCSC %s is on more than one BOM row: JLC matches only one of them' % x
                 for x in sorted({x for x in lc if lc.count(x) > 1})]
    c = [r[cd].strip() for r in cpl[1:] if r]
    for name, lst in (('BOM', b), ('CPL', c)):
        dup = sorted({d for d in lst if lst.count(d) > 1}, key=ref_key)
        if dup:
            problems.append('%s lists %s more than once' % (name, ', '.join(dup)))
    only_b, only_c = sorted(set(b) - set(c), key=ref_key), sorted(set(c) - set(b), key=ref_key)
    if only_b:
        problems.append('in the BOM, not the CPL (no placement, not assembled): ' + ', '.join(only_b))
    if only_c:
        problems.append('in the CPL, not the BOM (no part, not assembled): ' + ', '.join(only_c))
    print('%s: %d rows, %d designators; %s: %d placements' % (bp, len(bom) - 1, len(b), cp, len(c)))
    for p in problems:
        print('PROBLEM  ' + p)
    print('ok: BOM and CPL agree' if not problems else '%d problem(s)' % len(problems))
    return not problems


def main():
    a = sys.argv[1:]
    if a[:1] == ['--check'] and len(a) == 3:
        sys.exit(0 if check(a[1], a[2]) else 1)
    if len(a) < 2 or not a[0].endswith('.kicad_pcb'):
        sys.exit(__doc__)
    pcb, outdir, sch, extra = a[0], a[1], None, []
    rest = a[2:]
    while rest:
        if rest[0] == '--sch' and len(rest) > 1:
            sch, rest = rest[1], rest[2:]
        elif rest[0] == '--rot' and len(rest) > 1:
            extra, rest = extra + [rest[1]], rest[2:]
        else:
            sys.exit(__doc__)
    sch = sch or pcb[:-len('.kicad_pcb')] + '.kicad_sch'
    if not os.path.exists(sch):
        sys.exit('schematic not found: %s (pass --sch)' % sch)
    bom, skipped = bom_rows(sch)
    in_bom = {r for row in bom for r in row[1]}
    bp, cp = write(outdir, bom, apply_rotations(cpl_rows(pcb), load_rotations(pcb, extra)), in_bom)
    if skipped:
        print('no LCSC number, not in the BOM (not assembled): ' + ', '.join(skipped))
    sys.exit(0 if check(bp, cp) else 1)


if __name__ == '__main__':
    main()
