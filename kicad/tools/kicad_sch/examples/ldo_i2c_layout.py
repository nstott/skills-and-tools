"""Worked example: lay out a small label-only schematic (3.3 V LDO, power LED, I2C header with pull-ups).

    PYTHONPATH=<plugin>/tools python3 ldo_i2c_layout.py SRC.kicad_sch DST.kicad_sch --expect nets.json

SRC is a label-only schematic, as the KiCad MCP produces (every pin has a label, no wires, no power symbols), with:
  J1 Conn_01x02 (VIN, GND)       U1 AP2112K-3.3 (VIN, GND, EN tied to VIN, NC, VOUT = +3V3)
  C1 / C2 input / output caps    R1 + LED1 power LED on +3V3
  R2 / R3 pull-ups on SDA / SCL  J2 Conn_01x04 (+3V3, GND, SDA, SCL)
nets.json comes from `python3 -m kicad_sch nets SRC --json nets.json` and guards connectivity.

Conventions worth copying:
  * Local connections are wires (regulator and its caps, LED chain); rails use power symbols; only nets that
    cross blocks or fan out (here the I2C lines) keep stub + label.
  * Mirror a part (mirror='y') so its pins line up with a neighbour and a bus becomes straight wires.
  * Dense 2.54 mm headers: signal = short stub + label, power = long stub + power symbol (see pin_or_power).
  * All coordinates are grid units (1.27 mm); `r.pin(ref, num)` returns mm. Use it, never guess pin positions.
"""
from kicad_sch.core import g
from kicad_sch.relayout import run

# ref -> (LCSC, MPN): fill in your own part numbers; set_part writes both fields
PARTS = {}

# (x, y, rot[, mirror]) in grid units
PLACE = {
    'J1': (20, 40, 0, 'y'), 'C1': (40, 44, 0), 'U1': (55, 40, 0), 'C2': (70, 44, 0),
    'R1': (85, 44, 0), 'LED1': (85, 52, 90),
    'R2': (105, 44, 0), 'R3': (112, 44, 0), 'J2': (135, 42, 0),
}

HEADER = {'J2': ['+3V3', 'GND', 'SDA', 'SCL']}

# Reference/Value text: ref -> {field: (x, y, justify, hide)}
TEXT = {
    'U1': {'Value': (55, 51, None, False)},
    'LED1': {'Reference': (90, 51, None, False), 'Value': (90, 53, None, False)},
    'J1': {'Value': (20, 45, None, True)},
}


def layout(r):
    pin = r.pin
    for ref, v in PLACE.items():
        r.place(ref, *v)
    for ref, fields in TEXT.items():
        for field, (x, y, just, hide) in fields.items():
            r.set_text(ref, field, x, y, just, hide)
    for ref, (lcsc, mpn) in PARTS.items():
        r.set_part(ref, lcsc, mpn)
    r.set_paper('A4')
    r.set_title_block('Example: 3.3 V LDO + I2C header', '', 'A', 'kicad_sch relayout example')

    # ---- input: J1 -> VIN rail -> C1 -> U1 VIN and EN
    vin_y = pin('U1', '1')[1]
    r.seg(pin('J1', '1'), (pin('J1', '1')[0] + g(4), pin('J1', '1')[1]))
    r.label('VIN', (pin('J1', '1')[0] + g(4), pin('J1', '1')[1]), 0)
    r.pwr('GND', pin('J1', '2'))
    r.seg((pin('C1', '1')[0], vin_y), pin('U1', '1'))
    r.seg(pin('C1', '1'), (pin('C1', '1')[0], vin_y))
    r.label('VIN', (pin('C1', '1')[0], vin_y), 180)
    en = pin('U1', '3')
    r.path(en, (en[0] - g(3), en[1]), (en[0] - g(3), vin_y))                # EN tied high
    r.pwr('GND', pin('C1', '2'))
    r.pwr('GND', pin('U1', '2'))
    r.no_connect(pin('U1', '4'))

    # ---- output: U1 VOUT -> C2 -> +3V3
    vout = pin('U1', '5')
    r.seg(vout, (pin('C2', '1')[0], vout[1]))
    r.seg(pin('C2', '1'), (pin('C2', '1')[0], vout[1]))
    r.pwr('+3V3', (pin('C2', '1')[0], vout[1]))
    r.pwr('GND', pin('C2', '2'))

    # ---- power LED: +3V3 -> R1 -> LED1 -> GND
    r.pwr('+3V3', pin('R1', '1'))
    r.seg(pin('R1', '2'), pin('LED1', '2'))
    r.pwr('GND', pin('LED1', '1'))

    # ---- I2C pull-ups and header
    for ref, net in (('R2', 'SDA'), ('R3', 'SCL')):
        r.pwr('+3V3', pin(ref, '1'))
        r.vstub(ref, '2', net, 'd')
    for ref, nets in HEADER.items():
        for i, nm in enumerate(nets, 1):
            r.pin_or_power(ref, str(i), nm, 10)

    for text, (x, y) in (('3.3 V regulator', (18, 30)), ('Power LED', (80, 34)), ('I2C', (102, 34))):
        r.title(text, x, y)


if __name__ == '__main__':
    run(layout)
