"""Lookout icon: a TV with a camera popup (an eye) in its corner.

Regenerate: .venv/bin/python dev/draw_icon.py custom_components/lookout/brand
(also writes preview.png there: delete it).
"""
import math, sys
from PIL import Image, ImageDraw

S = 4  # supersampling

def icon(size, body, screen, accent, eye_white, pupil):
    c = 512 * S
    im = Image.new("RGBA", (c, c), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    k = lambda v: round(v * S)
    dy = 18  # centre the drawing vertically
    # stand
    d.rounded_rectangle([k(196), k(380 + dy), k(316), k(412 + dy)], radius=k(14), fill=body)
    d.rectangle([k(236), k(360 + dy), k(276), k(390 + dy)], fill=body)
    # TV
    d.rounded_rectangle([k(32), k(66 + dy), k(480), k(370 + dy)], radius=k(44), fill=body)
    d.rounded_rectangle([k(60), k(94 + dy), k(452), k(342 + dy)], radius=k(22), fill=screen)
    # popup, with a gap in the screen colour around it
    x0, y0, x1, y1 = 236, 176 + dy, 432, 322 + dy
    d.rounded_rectangle([k(x0 - 12), k(y0 - 12), k(x1 + 12), k(y1 + 12)], radius=k(32), fill=screen)
    d.rounded_rectangle([k(x0), k(y0), k(x1), k(y1)], radius=k(22), fill=accent)
    # eye
    cx, cy, w, h = (x0 + x1) / 2, (y0 + y1) / 2, 136, 84
    pts = []
    for i in range(121):
        t = -1 + 2 * i / 120
        pts.append((cx + t * w / 2, cy - (h / 2) * (1 - t * t) ** 0.85))
    for i in range(121):
        t = 1 - 2 * i / 120
        pts.append((cx + t * w / 2, cy + (h / 2) * (1 - t * t) ** 0.85))
    d.polygon([(k(x), k(y)) for x, y in pts], fill=eye_white)
    r = 27
    d.ellipse([k(cx - r), k(cy - r), k(cx + r), k(cy + r)], fill=pupil)
    hr = 8
    d.ellipse([k(cx + 6), k(cy - 17), k(cx + 6 + 2 * hr), k(cy - 17 + 2 * hr)], fill=eye_white)
    return im.resize((size, size), Image.LANCZOS)

out = sys.argv[1]
light = dict(body="#1E293B", screen="#0F172A", accent="#38BDF8", eye_white="#FFFFFF", pupil="#0F172A")
dark = dict(body="#CBD5E1", screen="#1E293B", accent="#38BDF8", eye_white="#FFFFFF", pupil="#0F172A")
for name, size, style in (("icon.png", 256, light), ("icon@2x.png", 512, light),
                          ("dark_icon.png", 256, dark), ("dark_icon@2x.png", 512, dark)):
    icon(size, **style).save(f"{out}/{name}", optimize=True)

# preview: both icons on light and dark cards
prev = Image.new("RGB", (1100, 560), "#FFFFFF")
prev.paste(Image.new("RGB", (550, 560), "#111111"), (550, 0))
li, di = icon(256, **light), icon(256, **dark)
prev.paste(li, (20, 20), li); prev.paste(di, (290, 20), di)
prev.paste(li, (570, 20), li); prev.paste(di, (840, 20), di)
small_l, small_d = icon(48, **light), icon(48, **dark)
for x, im in ((40, small_l), (310, small_d), (590, small_l), (860, small_d)):
    prev.paste(im, (x, 320), im)
prev.save(f"{out}/preview.png")
