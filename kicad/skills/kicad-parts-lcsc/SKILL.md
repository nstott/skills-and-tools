---
name: kicad-parts-lcsc
description: Choose JLCPCB/LCSC parts for a KiCad design, check stock and Basic vs Extended, and write LCSC and MPN fields so the BOM is assembly-ready. Use when picking components for JLCPCB SMT assembly or preparing/validating a BOM.
---

# Parts selection for JLCPCB assembly

## Find parts (local DB, no network)
Load the DB once (`kicad-mcp-safety` skill: `tools/jlc-load-db.sh`). Then:
- `tools/jlc_find.py --mfr RT6150` / `--lcsc C165948`
- `tools/jlc_find.py --passive R 10k 0402 --basic`, `--passive C 100nF 0402 16V --basic`
- `tools/jlc_find.py --sql "package='0402' AND description LIKE '%15pF%C0G%'"`

Rules of thumb:
- **Basic** and **Preferred** parts have no per-part loading fee; **Extended** cost about $3 each *distinct* part.
  `jlc_find.py --basic` returns both fee-free kinds. Reuse values (one 100 nF, one 10 k) rather than many
  near-equivalent ones. ICs, crystals, connectors are usually Extended; that's fine. A divider can often be moved to
  fee-free E-series values with the same ratio (RT6150 FB: 487k/86.6k -> 220k/39k, 3.31 -> 3.32 V).
- Check `stock` against quantity x boards. Low stock (e.g. 119) is fine for a prototype run, a risk for volume.
- Follow the vendor's reference-design part when the manufacturer is strict (crystals, regulator inductors,
  RP2350 core inductor): match MPN exactly, don't substitute "equivalent".
- 0402 passives need a decent soldering iron by hand; for hand-assembled boards use 0603.
- Pin headers and other through-hole parts: decide hand-solder vs JLC THT service explicitly.
- If the exact connector isn't in the catalogue, a clone may exist (verify the footprint) - record that in the notes.
  "Compatible" means the plug mates, not that the land pattern matches. Example: the 1 mm SH debug header
  C7430445 is a ZX-SH1.0-3PWT, but the board had KiCad's `JST_SH_SM03B-SRSS-TB` footprint. The ZX drawing puts the
  mounting pads at 1.2x2.5 mm, x +-2.1, 3.4 mm from the signal row (JST: 1.2x1.8, x +-2.3, 3.875 mm), so its tabs
  would partly miss the pads. Whenever the MPN in the LCSC field differs from the part a footprint is named after,
  open that LCSC part's own drawing (`datasheet-get.py SCH REF --render`) and compare the pads. If they differ, make
  a project footprint from it (`kicad-footprint-from-datasheet`). For a landscape drawing that `sips` renders
  cropped or masked, `qlmanage -t -s 3200 -o OUTDIR ds.pdf` renders the whole sheet.

## Assembly cost (check before the first order)
The assembly quote is dominated by setup, not parts. `tools/jlc-bom-audit.py fab/bom-jlc.csv fab/cpl-jlc.csv
[--boards N] [--live]` lists every Extended part with its fee and fee-free alternatives, parts on the bottom, and through-hole
parts. What moves a small 4-layer board from about $40 to over $200:
- **Parts on both sides**: Economic PCBA is single-sided, so any bottom part forces Standard PCBA with a setup fee and
  stencil per side. Keep every assembled part on the top unless the board cannot fit otherwise.
- **Through-hole parts** (pin headers): hand-soldered at extra setup and per-joint cost. Mark them DNP (symbol
  `dnp yes`, footprint `exclude_from_pos_files exclude_from_bom dnp`) and solder them yourself.
- **Extended parts**: about $3 each. The 4-layer board itself is cheap at JLC.
Before ordering run the audit with `--live`: it reads current stock and Basic/Preferred status from jlcpcb.com. The
downloaded catalogue's stock column is stale even on the day it is downloaded (2026-11-28: a switch showed 296k in a
fresh DB, 618k at JLC; RT6150 1251 vs 515), so a part dropped for "no stock" may be back: re-check it.

## Write the fields
Put `LCSC` and `MPN` as hidden symbol fields (the relayout engine's `r.set_part(ref, lcsc, mpn)` does it in a
single atomic write; through the MCP use `add_symbol_property`/`edit_schematic_component`). Mark parts not to be
assembled `DNP`.

## Check
`tools/bom-check.sh FILE.kicad_sch` (run in the project dir so project libraries resolve) prints the grouped BOM
and lists parts without an LCSC number.

When ordering, write the assembly files with `tools/jlc-fab.py FILE.kicad_pcb fab/` (BOM and CPL), not a hand-made
CSV. It writes every designator out in full, because JLC reads a range such as `C1-C4` as a single name: those parts
are then missing from both the BOM and the CPL, and JLC's "data missing" dialog drops them from assembly. It also
checks that the BOM and CPL list the same designators. Run `jlc-fab.py --check BOM.csv CPL.csv` on any pair before
you upload it.

Rotations: JLC's library has its own zero orientation per package, so a correct footprint can show rotated in JLC's
assembly preview (seen: SOIC-8 off by 90, an AOTA inductor by 180). Don't rotate the footprint on the board, which moves
its pads. Compare JLC's pink pin-1 dot with the footprint's pin 1, and put the offset in `jlc-rotations.txt` beside
the .kicad_pcb (`U3 270  # note`; degrees added counter-clockwise). `jlc-fab.py` applies it to every export.
