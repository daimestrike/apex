"""Демо-рендеры для витрины: профили кузовов и фото деталей.

Только Pillow: объём — через размытую маску (рельеф и затенение у краёв), блики и отражение горизонта на краске,
металл — радиальные и полосовые градиенты. Настоящие фото загружаются в CRM и заменяют эти изображения.
"""
import io
import math
import random

from django.core.files.base import ContentFile
from PIL import Image, ImageChops, ImageDraw, ImageFilter

S = 2  # рисуем в двойном размере и уменьшаем — сглаживание


# --- общие приёмы -------------------------------------------------------------

def rgb(color, k=1.0, mix=None, t=0.0):
    if isinstance(color, str):
        h = color.lstrip("#")
        color = tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    out = [c * k for c in color]
    if mix is not None:
        out = [a + (b - a) * t for a, b in zip(out, mix)]
    return tuple(max(0, min(255, int(c))) for c in out)


def smooth(points, rounds=3):
    """Сглаживание контура (Чайкин): из ломаной — плавная линия кузова."""
    for _ in range(rounds):
        out = []
        for i, (x1, y1) in enumerate(points):
            x2, y2 = points[(i + 1) % len(points)]
            out += [(.75 * x1 + .25 * x2, .75 * y1 + .25 * y2), (.25 * x1 + .75 * x2, .25 * y1 + .75 * y2)]
        points = out
    return points


def vgrad(size, stops):
    """Вертикальный градиент: stops — [(0..1, цвет)]."""
    w, h = size
    img = Image.new("RGB", size)
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        for (t1, c1), (t2, c2) in zip(stops, stops[1:]):
            if t1 <= t <= t2:
                k = (t - t1) / max(1e-6, t2 - t1)
                d.line([(0, y), (w, y)], fill=tuple(int(a + (b - a) * k) for a, b in zip(c1, c2)))
                break
    return img


def hgrad(size, stops):
    return vgrad((size[1], size[0]), stops).transpose(Image.ROTATE_90).transpose(Image.FLIP_TOP_BOTTOM)


def relief(mask, fill, radius=16, strength=3.0, light=(-.35, -1), edge=0.55, gloss=0.0):
    """Объёмная деталь: заливка/текстура + свет сверху + затенение по краям. Возвращает RGBA."""
    if isinstance(fill, Image.Image):
        base = fill.convert("RGB")
    else:
        base = Image.new("RGB", mask.size, fill)
    r = max(2, int(radius * S))
    height = mask.filter(ImageFilter.GaussianBlur(r))
    k = max(1, int(r * .5))
    toward = ImageChops.offset(height, int(-light[0] * k), int(-light[1] * k))
    diff = ImageChops.subtract(height, toward, 1, 128)
    lit = diff.point(lambda v: min(255, int(max(0, v - 128) * strength)))
    shade = diff.point(lambda v: min(255, int(max(0, 128 - v) * strength)))
    base = Image.composite(Image.new("RGB", mask.size, (255, 255, 255)), base, lit.point(lambda v: int(v * .55)))
    base = Image.composite(Image.new("RGB", mask.size, (0, 0, 0)), base, shade.point(lambda v: int(v * .7)))
    if edge:
        inner = ImageChops.subtract(mask, mask.filter(ImageFilter.GaussianBlur(max(2, r // 2))))
        base = Image.composite(Image.new("RGB", mask.size, (0, 0, 0)), base, inner.point(lambda v: int(v * edge)))
    if gloss:
        band = Image.new("L", mask.size, 0)
        bbox = mask.getbbox() or (0, 0, 1, 1)
        top, bottom = bbox[1], bbox[3]
        ImageDraw.Draw(band).rectangle([0, top, mask.size[0], top + (bottom - top) * .38], fill=int(255 * gloss))
        band = ImageChops.multiply(band.filter(ImageFilter.GaussianBlur(r)), mask)
        base = Image.composite(Image.new("RGB", mask.size, (255, 255, 255)), base, band)
    out = base.convert("RGBA")
    out.putalpha(mask)
    return out


def poly_mask(size, points, rounds=3, scale=S):
    m = Image.new("L", size, 0)
    pts = smooth(points, rounds) if rounds else points
    ImageDraw.Draw(m).polygon([(x * scale, y * scale) for x, y in pts], fill=255)
    return m


def ellipse_mask(size, box, scale=S):
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).ellipse([c * scale for c in box], fill=255)
    return m


def glow(img, mask, color, radius, strength=1.0):
    layer = Image.new("RGBA", img.size, (*rgb(color), 0))
    layer.putalpha(mask.filter(ImageFilter.GaussianBlur(radius * S)).point(lambda v: min(255, int(v * strength))))
    return Image.alpha_composite(img, layer)


def paste(img, layer):
    return Image.alpha_composite(img, layer)


def soft_shadow(size, box, alpha, blur):
    m = ellipse_mask(size, box)
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    layer.putalpha(m.filter(ImageFilter.GaussianBlur(blur * S)).point(lambda v: int(v * alpha / 255)))
    return layer


def carbon(size, step=14, tint=(0, 0, 0)):
    """Плетение карбона 2×2 twill: диагональные полосы двух оттенков и тонкая сетка."""
    tex = Image.new("RGB", size, rgb((30, 31, 34), mix=tint, t=.15))
    d = ImageDraw.Draw(tex)
    st = step * S
    for i in range(-size[1], size[0], st):
        shade = (58, 60, 66) if (i // st) % 2 else (40, 42, 47)
        d.line([(i, 0), (i + size[1], size[1])], fill=rgb(shade, mix=tint, t=.15), width=st // 2)
    for i in range(0, size[0] + size[1], st):
        d.line([(i, 0), (i - size[1], size[1])], fill=(24, 25, 28), width=max(1, st // 7))
    return tex


def honeycomb(size, cell=9):
    tex = Image.new("RGB", size, (14, 14, 16))
    d = ImageDraw.Draw(tex)
    c = cell * S
    for row, y in enumerate(range(0, size[1] + c, int(c * .87))):
        for x in range(-c, size[0] + c, c):
            cx = x + (c // 2 if row % 2 else 0)
            pts = [(cx + c * .5 * math.cos(math.pi / 3 * i + math.pi / 6), y + c * .5 * math.sin(math.pi / 3 * i + math.pi / 6))
                   for i in range(6)]
            d.polygon(pts, outline=(52, 54, 60), width=max(1, S))
    return tex


def finish(img, final_size, crop=False, fmt="PNG", name=None):
    img = img.resize(final_size, Image.LANCZOS)
    if crop:
        bbox = img.getbbox()
        if bbox:
            left, top, right, bottom = bbox
            img = img.crop((max(0, left - 20), max(0, top - 20), min(final_size[0], right + 20), min(final_size[1], bottom + 6)))
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.convert("RGB").save(buf, "JPEG", quality=88)
    else:
        img.save(buf, "PNG", optimize=True)
    return ContentFile(buf.getvalue(), name=name) if name else ContentFile(buf.getvalue())


# --- колесо --------------------------------------------------------------------

def wheel_layer(size, cx, cy, r, style=0, caliper="#c8102e", tire=True, finish_color=(196, 200, 206)):
    """Колесо в профиль: шина, многоспицевый диск, тормозной диск и суппорт. Координаты в базовых единицах."""
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    rim_r = r * (.74 if tire else .96)
    if tire:
        img = paste(img, relief(ellipse_mask(size, (cx - r, cy - r, cx + r, cy + r)), (24, 24, 27), radius=r * .12,
                                strength=2.2, edge=.4))
        d = ImageDraw.Draw(img)
        d.ellipse([(cx - r * .9) * S, (cy - r * .9) * S, (cx + r * .9) * S, (cy + r * .9) * S], outline=(44, 44, 48, 255), width=2 * S)
    # барабан диска и тормоз
    img = paste(img, relief(ellipse_mask(size, (cx - rim_r, cy - rim_r, cx + rim_r, cy + rim_r)), (36, 37, 41),
                            radius=rim_r * .1, strength=1.5, edge=.8))
    disc_r = rim_r * .78
    if tire:  # тормоз виден только на машине; диск в продаже — без него
        img = paste(img, _brake(size, cx, cy, disc_r, style, caliper))
    img = paste(img, _spokes_and_lip(size, cx, cy, rim_r, style, finish_color))
    return img


def _brake(size, cx, cy, disc_r, style, caliper):
    img = relief(ellipse_mask(size, (cx - disc_r, cy - disc_r, cx + disc_r, cy + disc_r)), (112, 114, 118),
                 radius=4, strength=1, edge=.3)
    cal = Image.new("L", size, 0)
    a0, a1 = (-160, -100) if style % 2 else (-150, -95)
    ImageDraw.Draw(cal).pieslice([(cx - disc_r * 1.02) * S, (cy - disc_r * 1.02) * S, (cx + disc_r * 1.02) * S,
                                  (cy + disc_r * 1.02) * S], a0, a1, fill=255)
    ImageDraw.Draw(cal).ellipse([(cx - disc_r * .62) * S, (cy - disc_r * .62) * S, (cx + disc_r * .62) * S,
                                 (cy + disc_r * .62) * S], fill=0)
    return paste(img, relief(cal, rgb(caliper), radius=4, strength=2, gloss=.25))


def _spokes_and_lip(size, cx, cy, rim_r, style, finish_color):
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    spokes = Image.new("L", size, 0)
    sd = ImageDraw.Draw(spokes)
    n = [5, 10, 7, 6][style % 4]
    hub = rim_r * .22
    for i in range(n):
        a = 2 * math.pi * i / n - math.pi / 2
        if style % 4 == 0:  # сдвоенные спицы
            for off in (-.11, .11):
                b = a + off
                w1, w2 = .07, .045
                pts = [(cx + math.cos(b - w1) * hub, cy + math.sin(b - w1) * hub),
                       (cx + math.cos(b - w2 + off * .3) * rim_r * .97, cy + math.sin(b - w2 + off * .3) * rim_r * .97),
                       (cx + math.cos(b + w2 + off * .3) * rim_r * .97, cy + math.sin(b + w2 + off * .3) * rim_r * .97),
                       (cx + math.cos(b + w1) * hub, cy + math.sin(b + w1) * hub)]
                sd.polygon([(x * S, y * S) for x, y in pts], fill=255)
        else:
            w1, w2 = (.2, .07) if style % 4 == 2 else (.16, .05)
            pts = [(cx + math.cos(a - w1) * hub, cy + math.sin(a - w1) * hub),
                   (cx + math.cos(a - w2) * rim_r * .97, cy + math.sin(a - w2) * rim_r * .97),
                   (cx + math.cos(a + w2) * rim_r * .97, cy + math.sin(a + w2) * rim_r * .97),
                   (cx + math.cos(a + w1) * hub, cy + math.sin(a + w1) * hub)]
            sd.polygon([(x * S, y * S) for x, y in pts], fill=255)
    sd.ellipse([(cx - hub * 1.25) * S, (cy - hub * 1.25) * S, (cx + hub * 1.25) * S, (cy + hub * 1.25) * S], fill=255)
    img = paste(img, relief(spokes, finish_color, radius=rim_r * .05, strength=3.2, edge=.5, gloss=.2))
    # обод
    lip = ellipse_mask(size, (cx - rim_r, cy - rim_r, cx + rim_r, cy + rim_r))
    ImageDraw.Draw(lip).ellipse([(cx - rim_r * .93) * S, (cy - rim_r * .93) * S, (cx + rim_r * .93) * S, (cy + rim_r * .93) * S], fill=0)
    img = paste(img, relief(lip, rgb(finish_color, 1.08), radius=3, strength=3, edge=.3))
    d = ImageDraw.Draw(img)
    for i in range(5):  # гайки и колпачок
        a = 2 * math.pi * i / 5
        x, y = cx + math.cos(a) * hub * .62, cy + math.sin(a) * hub * .62
        d.ellipse([(x - hub * .11) * S, (y - hub * .11) * S, (x + hub * .11) * S, (y + hub * .11) * S], fill=(60, 62, 66, 255))
    cap = ellipse_mask(size, (cx - hub * .38, cy - hub * .38, cx + hub * .38, cy + hub * .38))
    img = paste(img, relief(cap, (28, 30, 34), radius=3, strength=2, gloss=.3))
    return img


# --- кузова --------------------------------------------------------------------

CANVAS = (1640, 640)
GROUND = 588

SHAPES = {
    "sedan": {
        "body": [(112, 520), (90, 482), (86, 438), (96, 398), (134, 378), (330, 360), (382, 352), (560, 258), (640, 238),
                 (780, 228), (905, 232), (968, 244), (1118, 338), (1200, 348), (1340, 362), (1450, 380), (1508, 398),
                 (1534, 426), (1540, 462), (1526, 506), (1494, 522)],
        "glass": [(428, 346), (582, 262), (650, 246), (782, 238), (898, 241), (954, 252), (1082, 338), (760, 340)],
        "pillar": (790, 236, 776, 340), "wheels": (360, 1212), "r": 94, "belt": 344, "horizon": 404, "crease": 420,
        "rocker": 492, "rear_door": 472, "front_door": 1070,
        "head": [(1432, 384), (1514, 401), (1530, 424), (1452, 414)], "tail": [(90, 404), (176, 392), (182, 414), (94, 428)],
        "mirror": [(1048, 336), (1100, 318), (1118, 330), (1094, 352), (1052, 352)],
    },
    "fastback": {
        "body": [(112, 520), (90, 482), (86, 438), (98, 396), (150, 378), (300, 356), (520, 268), (630, 240), (780, 230),
                 (905, 232), (968, 244), (1118, 338), (1200, 348), (1340, 362), (1450, 380), (1508, 398), (1534, 426),
                 (1540, 462), (1526, 506), (1494, 522)],
        "glass": [(340, 350), (560, 262), (650, 247), (782, 240), (898, 242), (954, 252), (1082, 338), (760, 342)],
        "pillar": (790, 238, 776, 342), "wheels": (360, 1212), "r": 96, "belt": 346, "horizon": 404, "crease": 420,
        "rocker": 492, "rear_door": 470, "front_door": 1070,
        "head": [(1432, 384), (1514, 401), (1530, 424), (1452, 414)], "tail": [(92, 400), (210, 384), (214, 404), (96, 424)],
        "mirror": [(1048, 336), (1100, 318), (1118, 330), (1094, 352), (1052, 352)],
    },
    "suv": {
        "body": [(108, 512), (88, 466), (84, 392), (90, 312), (114, 250), (170, 226), (330, 212), (900, 208), (990, 224),
                 (1128, 318), (1210, 330), (1340, 346), (1446, 364), (1506, 388), (1532, 428), (1536, 474), (1520, 508),
                 (1486, 520)],
        "glass": [(140, 312), (166, 252), (205, 236), (330, 228), (894, 226), (968, 240), (1092, 318), (760, 324)],
        "pillar": (780, 226, 770, 324), "wheels": (366, 1202), "r": 108, "belt": 322, "horizon": 380, "crease": 402,
        "rocker": 478, "rear_door": 486, "front_door": 1062, "cladding": True,
        "head": [(1428, 368), (1508, 390), (1524, 414), (1446, 400)], "tail": [(86, 316), (150, 308), (152, 352), (88, 360)],
        "mirror": [(1040, 318), (1094, 298), (1112, 312), (1088, 334), (1044, 334)],
    },
}
SUV_MODELS = {"X5", "GLC", "Cayenne", "L7"}
FASTBACK_MODELS = {"001", "CLA", "CLS", "CLE", "E-Class Coupe"}


def shape_for(model_name):
    if model_name in SUV_MODELS:
        return "suv"
    if model_name in FASTBACK_MODELS:
        return "fastback"
    return "sedan"


# Вертикальный масштаб профиля и радиус колеса: пропорции высота/длина как у реальных машин.
STRETCH = {"sedan": (1.24, 100), "fastback": (1.2, 100), "suv": (1.3, 116)}


def _stretched(shape):
    k, r = STRETCH[shape]
    y = lambda v: GROUND - (GROUND - v) * k  # noqa: E731
    spec = dict(SHAPES[shape])
    for key in ("body", "glass", "head", "tail", "mirror"):
        spec[key] = [(px, y(py)) for px, py in SHAPES[shape][key]]
    x1, y1, x2, y2 = spec["pillar"]
    spec["pillar"] = (x1, y(y1), x2, y(y2))
    for key in ("belt", "horizon", "crease", "rocker"):
        spec[key] = y(spec[key])
    spec["r"] = r
    return spec


def car_image(shape, color, seed=0):
    """Профиль кузова на прозрачном фоне: краска с отражением горизонта, стекло, оптика, диски и тень."""
    spec = _stretched(shape)
    size = (CANVAS[0] * S, CANVAS[1] * S)
    r = spec["r"]
    wy = GROUND - r
    paint = rgb(color)
    img = Image.new("RGBA", size, (0, 0, 0, 0))

    # тени: общая мягкая и контактные под колёсами
    img = paste(img, soft_shadow(size, (120, GROUND - 26, 1520, GROUND + 22), 150, 18))
    for x in spec["wheels"]:
        img = paste(img, soft_shadow(size, (x - r * .9, GROUND - 10, x + r * .9, GROUND + 8), 230, 4))

    # ниша колеса (видна над шиной)
    for x in spec["wheels"]:
        liner = ellipse_mask(size, (x - r - 12, wy - r - 12, x + r + 12, wy + r + 12))
        ImageDraw.Draw(liner).rectangle([0, (wy + r * .2) * S, size[0], size[1]], fill=0)
        img = paste(img, relief(liner, (10, 10, 12), radius=6, strength=1, edge=0))

    # кузов: силуэт минус арки
    body = poly_mask(size, spec["body"])
    bd = ImageDraw.Draw(body)
    for x in spec["wheels"]:
        bd.ellipse([(x - r - 12) * S, (wy - r - 12) * S, (x + r + 12) * S, (wy + r + 12) * S], fill=0)
    horizon, crease, rocker = spec["horizon"], spec["crease"], spec["rocker"]
    env = vgrad(size, [
        (0, rgb(paint, 1.5, (255, 255, 255), .18)),
        ((spec["belt"] - 30) / CANVAS[1], rgb(paint, 1.35, (255, 255, 255), .1)),
        ((horizon - 2) / CANVAS[1], rgb(paint, 1.22, (235, 240, 248), .16)),
        ((horizon + 2) / CANVAS[1], rgb(paint, .78)),
        ((crease + 30) / CANVAS[1], rgb(paint, .92)),
        (rocker / CANVAS[1], rgb(paint, .62)),
        (1, rgb(paint, .42)),
    ])
    img = paste(img, relief(body, env, radius=20, strength=2.4, edge=.45))
    d = ImageDraw.Draw(img)

    # линия-«ребро» по борту: блик над ней и тень под ней (только в пределах кузова)
    x0, x1 = 140, 1500
    for dy, color_k, alpha in ((-2, 1.7, 200), (1, .45, 160)):
        line = Image.new("L", size, 0)
        ImageDraw.Draw(line).line([(x0 * S, (crease + dy) * S), (x1 * S, (crease + dy - 6) * S)], fill=alpha, width=2 * S)
        layer = Image.new("RGBA", size, (*rgb(paint, color_k, (255, 255, 255), 0.25 if color_k > 1 else 0), 0))
        layer.putalpha(ImageChops.multiply(line, body))
        img = paste(img, layer)
    d = ImageDraw.Draw(img)

    # пороги / пластиковый обвес у кроссовера
    sill = poly_mask(size, [(spec["wheels"][0] + r + 6, rocker), (spec["wheels"][1] - r - 6, rocker),
                            (spec["wheels"][1] - r - 2, GROUND - 50), (spec["wheels"][0] + r + 2, GROUND - 48)], rounds=1)
    sill = ImageChops.multiply(sill, body)
    img = paste(img, relief(sill, (26, 27, 30) if spec.get("cladding") else rgb(paint, .5), radius=4, strength=2, edge=.3))
    if spec.get("cladding"):
        for x in spec["wheels"]:
            ring = ellipse_mask(size, (x - r - 24, wy - r - 24, x + r + 24, wy + r + 24))
            ImageDraw.Draw(ring).ellipse([(x - r - 12) * S, (wy - r - 12) * S, (x + r + 12) * S, (wy + r + 12) * S], fill=0)
            ImageDraw.Draw(ring).rectangle([0, (wy + r * .35) * S, size[0], size[1]], fill=0)
            img = paste(img, relief(ImageChops.multiply(ring, body), (26, 27, 30), radius=4, strength=2, edge=.2))

    # стёкла: тёмные с отражением неба
    glass = poly_mask(size, spec["glass"], rounds=2)
    glass_fill = vgrad(size, [(0, (70, 82, 98)), (spec["belt"] / CANVAS[1], (14, 18, 24)), (1, (10, 12, 16))])
    img = paste(img, relief(glass, glass_fill, radius=6, strength=1.2, edge=.6))
    streak = poly_mask(size, [(spec["glass"][1][0] + 60, spec["glass"][1][1] + 6), (spec["glass"][1][0] + 190, spec["glass"][1][1] + 2),
                              (spec["glass"][0][0] + 210, spec["belt"] - 4), (spec["glass"][0][0] + 90, spec["belt"] - 4)], rounds=1)
    streak = ImageChops.multiply(streak, glass).point(lambda v: int(v * .16))
    layer = Image.new("RGBA", size, (255, 255, 255, 0))
    layer.putalpha(streak.filter(ImageFilter.GaussianBlur(6 * S)))
    img = paste(img, layer)
    d = ImageDraw.Draw(img)
    gx1, gy1, gx2, gy2 = spec["pillar"]
    d.line([(gx1 * S, gy1 * S), (gx2 * S, gy2 * S)], fill=(8, 9, 11, 255), width=16 * S)
    trim = smooth(spec["glass"], 2)
    d.line([(x * S, y * S) for x, y in trim + trim[:1]], fill=(150, 154, 162, 170), width=2 * S)

    # двери, ручки, зеркало
    door_c = (*rgb(paint, 0.32), 220)
    doors = Image.new("L", size, 0)
    for x in (spec["rear_door"], gx2 + 4, spec["front_door"]):
        ImageDraw.Draw(doors).line([(x * S, (spec["belt"] + 6) * S), ((x + 4) * S, (rocker - 4) * S)], fill=220, width=2 * S)
    layer = Image.new("RGBA", size, (*door_c[:3], 0))
    layer.putalpha(ImageChops.multiply(doors, body))
    img = paste(img, layer)
    for x in (gx2 - 120, spec["front_door"] - 110):
        hm = poly_mask(size, [(x, crease - 22), (x + 52, crease - 24), (x + 52, crease - 14), (x, crease - 12)], rounds=2)
        img = paste(img, relief(hm, rgb(paint, 1.25), radius=2, strength=3, edge=.2))
    img = paste(img, relief(poly_mask(size, spec["mirror"], rounds=2), (18, 19, 22), radius=5, strength=2.5, gloss=.25))

    # оптика
    head = poly_mask(size, spec["head"], rounds=2)
    img = paste(img, relief(head, vgrad(size, [(0, (236, 242, 250)), (1, (150, 162, 178))]), radius=3, strength=2, edge=.4))
    drl = Image.new("L", size, 0)
    hx = [p[0] for p in spec["head"]]
    ImageDraw.Draw(drl).line([((min(hx) + 20) * S, (spec["head"][0][1] + 10) * S), ((max(hx) - 14) * S, (spec["head"][1][1] + 6) * S)],
                             fill=255, width=4 * S)
    img = glow(img, drl, "#cfe6ff", 6, 1.2)
    img = paste(img, relief(drl, (255, 255, 255), radius=1, strength=1, edge=0))
    tail = poly_mask(size, spec["tail"], rounds=2)
    img = paste(img, relief(tail, vgrad(size, [(0, (220, 40, 40)), (1, (110, 8, 10))]), radius=3, strength=2, gloss=.3))
    img = glow(img, tail, "#ff2a2a", 8, .5)

    # колёса
    for x in spec["wheels"]:
        img = paste(img, wheel_layer(size, x, wy, r, style=seed))
    return finish(img, CANVAS, crop=True)


# --- фото деталей --------------------------------------------------------------

PHOTO = (1200, 900)


def studio(variant):
    """Светлая студия в духе продуктовых фото: мягкий градиент и световое пятно."""
    size = (PHOTO[0] * S, PHOTO[1] * S)
    tops = [(250, 250, 252), (242, 242, 245), (236, 237, 241)]
    bottoms = [(232, 232, 237), (222, 223, 228), (214, 216, 222)]
    img = vgrad(size, [(0, tops[variant % 3]), (1, bottoms[variant % 3])]).convert("RGBA")
    spot = ellipse_mask(size, (180, 40, 1020, 760)).filter(ImageFilter.GaussianBlur(140 * S))
    light = Image.new("RGBA", size, (255, 255, 255, 0))
    light.putalpha(spot.point(lambda v: int(v * .7)))
    return paste(img, light)


def _metal(size, light=(248, 249, 251), dark=(118, 122, 130)):
    return vgrad(size, [(0, light), (.35, rgb(light, .86)), (.5, dark), (.62, rgb(light, .92)), (1, rgb(dark, .8))])


def product_image(name, sku, category, variant):
    """Деталь своей категории на светлом фоне; номер фото меняет масштаб и ракурс фона."""
    size = (PHOTO[0] * S, PHOTO[1] * S)
    img = studio(variant)
    rnd = random.Random(sku)
    zoom = [1.12, .96, 1.3][variant % 3]
    cx, cy = 600, 440

    def T(points):  # координаты детали относительно центра
        return [(cx + x * zoom, cy + y * zoom) for x, y in points]

    def M(points, rounds=3):
        return poly_mask(size, T(points), rounds)

    def E(x, y, rx, ry):
        return ellipse_mask(size, (cx + (x - rx) * zoom, cy + (y - ry) * zoom, cx + (x + rx) * zoom, cy + (y + ry) * zoom))

    def shadow(w, y, h=34, a=120):
        return soft_shadow(size, (cx - w * zoom, cy + (y - h / 2) * zoom, cx + w * zoom, cy + (y + h / 2) * zoom), a, 22)

    paint = rnd.choice([(28, 54, 98), (24, 25, 28), (226, 228, 232), (140, 20, 24), (70, 74, 80)])
    cf = carbon(size)

    if category == "optika" and ("Задн" in name or "Фонари" in name):
        img = paste(img, shadow(380, 150))
        housing = [(-380, -40), (-160, -130), (330, -118), (392, 30), (320, 112), (-350, 80)]
        img = paste(img, relief(M(housing), (40, 10, 10), radius=22, strength=2.5, gloss=.12))
        lens = [(-350, -30), (-152, -110), (310, -98), (360, 24), (300, 90), (-320, 62)]
        img = paste(img, relief(M(lens), vgrad(size, [(0, (150, 20, 22)), (1, (60, 6, 8))]), radius=14, strength=1.6, gloss=.35))
        bars = Image.new("L", size, 0)
        bd = ImageDraw.Draw(bars)
        for k in range(3):
            pts = T([(-300, 10 + k * 22), (-130, -60 + k * 22), (290, -52 + k * 22)])
            bd.line([(x * S, y * S) for x, y in pts], fill=255, width=int(7 * S * zoom), joint="curve")
        img = glow(img, bars, "#ff3b30", 14, 1.3)
        img = paste(img, relief(bars, (255, 110, 96), radius=2, strength=1, edge=0))
    elif category == "optika":
        img = paste(img, shadow(380, 150))
        housing = [(-390, 40), (-300, -128), (130, -158), (392, -92), (372, 70), (120, 140), (-270, 128)]
        img = paste(img, relief(M(housing), (34, 36, 40), radius=22, strength=2.6, gloss=.1))
        lens = [(-350, 30), (-280, -100), (118, -128), (350, -72), (332, 50), (110, 108), (-245, 100)]
        img = paste(img, relief(M(lens), vgrad(size, [(0, (64, 72, 84)), (1, (18, 22, 28))]), radius=12, strength=1.6, edge=.5))
        for x in (-110, 110):
            img = paste(img, relief(E(x, 14, 74, 74), _metal(size), radius=10, strength=3))
            img = paste(img, relief(E(x, 14, 50, 50), vgrad(size, [(0, (40, 46, 58)), (1, (10, 12, 16))]), radius=8, strength=2))
            img = glow(img, E(x, 14, 26, 26), "#bcdcff", 10, 1)
            img = paste(img, relief(E(x, 14, 22, 22), (246, 250, 255), radius=4, strength=1.2))
        drl = Image.new("L", size, 0)
        pts = T([(-310, 74), (-250, -66), (100, -100), (318, -54)])
        ImageDraw.Draw(drl).line([(x * S, y * S) for x, y in pts], fill=255, width=int(10 * S * zoom), joint="curve")
        img = glow(img, drl, "#cfe6ff", 12, 1.4)
        img = paste(img, relief(drl, (255, 255, 255), radius=1, strength=1, edge=0))
        gl = M([(-330, 20), (-268, -92), (60, -120), (-40, -30)], rounds=2).point(lambda v: int(v * .22))
        layer = Image.new("RGBA", size, (255, 255, 255, 0))
        layer.putalpha(gl.filter(ImageFilter.GaussianBlur(10 * S)))
        img = paste(img, layer)
    elif category == "vyhlop":
        if "Диффузор" in name:
            img = paste(img, shadow(440, 150))
            img = paste(img, relief(M([(-440, -80), (440, -80), (400, 120), (-400, 120)], rounds=1), cf, radius=18, strength=2.6, gloss=.3))
            for x in (-260, -150, 150, 260):
                img = paste(img, relief(E(x, 24, 48, 42), _metal(size), radius=8, strength=3))
                img = paste(img, relief(E(x, 24, 34, 30), (18, 18, 20), radius=8, strength=1.5))
            for x in (-60, 0, 60):
                img = paste(img, relief(M([(x - 6, -70), (x + 6, -70), (x + 6, 110), (x - 6, 110)], rounds=0), cf, radius=4, strength=3))
        else:
            tips = (-150, 150) if "система" not in name else (310,)
            if "система" in name:
                img = paste(img, shadow(450, 160))
                pipe = M([(-460, -40), (-120, -40), (-60, -10), (300, -10), (300, 26), (-60, 26), (-120, -4), (-460, -4)], rounds=1)
                img = paste(img, relief(pipe, _metal(size, dark=(100, 104, 110)), radius=10, strength=2.5))
                img = paste(img, relief(M([(-190, -110), (150, -110), (170, 90), (-210, 90)], rounds=3), _metal(size), radius=26, strength=2.4, gloss=.2))
                for x in (-120, 60):
                    img = paste(img, relief(E(x, -10, 40, 40), (40, 42, 46), radius=6, strength=2))
            else:
                img = paste(img, shadow(330, 120))
            for x in tips:
                body_pts = [(x - 160, -64), (x + 30, -86), (x + 30, 86), (x - 160, 64)]
                fill = cf if "M Performance" in name else _metal(size)
                img = paste(img, relief(M(body_pts, rounds=1), fill, radius=14, strength=2.6, gloss=.25))
                img = paste(img, relief(E(x + 30, 0, 66, 88), _metal(size, (250, 244, 236), (128, 110, 140)), radius=10, strength=3))
                img = paste(img, relief(E(x + 30, 0, 50, 70), vgrad(size, [(0, (8, 8, 10)), (1, (40, 40, 44))]), radius=14, strength=1.6))
    elif category == "aero":
        if "порог" in name or "Сплиттер" in name:
            img = paste(img, shadow(470, 90, 26))
            img = paste(img, relief(M([(-470, 30), (-440, -26), (440, -36), (476, 14), (446, 46), (-446, 56)], rounds=2), cf,
                                    radius=10, strength=3, gloss=.45))
        elif "крыши" in name:
            img = paste(img, shadow(420, 120))
            img = paste(img, relief(M([(-400, 40), (-360, -50), (360, -50), (400, 40), (300, 70), (-300, 70)]), cf,
                                    radius=24, strength=2.8, gloss=.4))
        else:
            img = paste(img, shadow(440, 110))
            img = paste(img, relief(M([(-440, 60), (-390, -14), (-100, -62), (300, -74), (444, -104), (456, -54), (330, 24), (-60, 56)]),
                                    cf, radius=16, strength=3, gloss=.45))
    elif category == "reshetki":
        black = "Black" in name
        frame = (22, 22, 25) if black else (205, 208, 214)
        img = paste(img, shadow(360, 180))
        if "Panamericana" in name:
            outer = M([(-340, -160), (340, -160), (310, 160), (-310, 160)], rounds=3)
            img = paste(img, relief(outer, _metal(size) if not black else frame, radius=14, strength=3, gloss=.2))
            img = paste(img, relief(M([(-310, -132), (310, -132), (284, 134), (-284, 134)], rounds=3), (12, 12, 14), radius=10, strength=1.5))
            for x in range(-280, 290, 30):
                img = paste(img, relief(M([(x - 6, -128), (x + 6, -128), (x * .92 + 6, 130), (x * .92 - 6, 130)], rounds=0),
                                        _metal(size) if not black else (40, 41, 46), radius=3, strength=3))
        else:
            for side in (-1, 1):
                pts = [(side * 26, -150), (side * 290, -140), (side * 330, 10), (side * 300, 150), (side * 36, 142)]
                if side < 0:
                    pts = pts[::-1]
                img = paste(img, relief(M(pts), _metal(size) if not black else frame, radius=14, strength=3, gloss=.25))
                inner = [(side * 50, -122), (side * 272, -114), (side * 304, 10), (side * 278, 122), (side * 58, 118)]
                img = paste(img, relief(M(inner[::-1] if side < 0 else inner), honeycomb(size) if black else (14, 14, 16), radius=8, strength=1.5))
                for x in range(70, 290, 34):
                    img = paste(img, relief(M([(side * x - 5, -112), (side * x + 5, -112), (side * x + 5, 114), (side * x - 5, 114)], rounds=0),
                                            (46, 48, 54) if black else _metal(size), radius=3, strength=3))
                if "подсвет" in name:
                    led = Image.new("L", size, 0)
                    p = T(inner)
                    ImageDraw.Draw(led).line([(x * S, y * S) for x, y in p + p[:1]], fill=255, width=int(5 * S * zoom))
                    img = glow(img, led, "#7cc4ff", 10, 1.4)
    elif category == "salon":
        if "Рул" in name:
            img = paste(img, shadow(300, 310, 40, 90))
            ring = E(0, 0, 300, 300)
            ImageDraw.Draw(ring).ellipse([(cx - 232 * zoom) * S, (cy - 232 * zoom) * S, (cx + 232 * zoom) * S, (cy + 232 * zoom) * S], fill=0)
            img = paste(img, relief(ring, (32, 32, 35), radius=30, strength=3, gloss=.15))
            top = ImageChops.multiply(ring, M([(-320, -320), (320, -320), (320, -150), (-320, -150)], rounds=0))
            img = paste(img, relief(top, cf, radius=24, strength=3, gloss=.35))
            img = paste(img, relief(M([(-240, 20), (-90, -10), (90, -10), (240, 20), (110, 140), (-110, 140)]), (38, 39, 43),
                                    radius=20, strength=2.6))
            img = paste(img, relief(E(0, 52, 96, 76), (30, 31, 34), radius=20, strength=2.4, gloss=.2))
            img = paste(img, relief(M([(-8, -300), (8, -300), (8, -232), (-8, -232)], rounds=0), (210, 30, 34), radius=2, strength=1))
            for side in (-1, 1):
                img = paste(img, relief(M([(side * 150, 46), (side * 196, 40), (side * 196, 66), (side * 150, 70)], rounds=1),
                                        _metal(size), radius=3, strength=3))
        else:
            img = paste(img, shadow(420, 180))
            for pts in ([(-430, -70), (60, -100), (80, -26), (-410, 4)], [(-310, 60), (360, 26), (380, 112), (-290, 150)],
                        [(140, -150), (390, -160), (410, -50), (160, -40)]):
                img = paste(img, relief(M(pts), cf, radius=12, strength=3, gloss=.5))
    elif category == "diski":
        img = paste(img, shadow(300, 310, 40, 90))
        y_spoke = "Y-spoke" in name
        img = paste(img, wheel_layer(size, cx, cy, 300 * zoom, style=0 if y_spoke else 1, tire=False,
                                     finish_color=(64, 66, 72) if y_spoke else (200, 204, 210)))
    elif category == "kapoty":
        if "Крыл" in name:
            img = paste(img, shadow(380, 150))
            pts = [(-370, 130), (-310, -60), (-90, -150), (300, -140), (390, 130), (190, 150), (130, 50), (-130, 50), (-190, 150)]
            img = paste(img, relief(M(pts), rgb(paint), radius=30, strength=2.6, gloss=.35))
            for k in range(3):
                img = paste(img, relief(M([(50 + k * 52, -70), (76 + k * 52, -74), (120 + k * 52, 20), (94 + k * 52, 24)], rounds=1),
                                        (12, 12, 14), radius=4, strength=1.5))
        else:
            img = paste(img, shadow(400, 190))
            img = paste(img, relief(M([(-260, -180), (260, -180), (390, 170), (-390, 170)], rounds=2), cf, radius=34, strength=2.8, gloss=.4))
            for side in (-1, 1):
                for k in range(4):
                    img = paste(img, relief(M([(side * 120, -50 + k * 30), (side * 232, -50 + k * 30), (side * 236, -38 + k * 30),
                                               (side * 124, -38 + k * 30)], rounds=0), (10, 10, 12), radius=2, strength=1.2))
    else:  # бамперы и обвесы
        img = paste(img, shadow(470, 170))
        bumper = [(-460, -60), (-310, -130), (310, -130), (460, -60), (482, 60), (390, 140), (-390, 140), (-482, 60)]
        img = paste(img, relief(M(bumper), rgb(paint), radius=34, strength=2.6, gloss=.45))
        for pts in ([(-170, 8), (170, 8), (150, 104), (-150, 104)],
                    [(-410, -6), (-270, 2), (-280, 90), (-400, 80)], [(410, -6), (270, 2), (280, 90), (400, 80)]):
            img = paste(img, relief(M(pts, rounds=2), honeycomb(size), radius=10, strength=1.8))
        if category == "komplekty-obvesa":
            img = paste(img, relief(M([(-440, 150), (440, 150), (460, 186), (-460, 186)], rounds=1), cf, radius=6, strength=3, gloss=.4))
            for side in (-1, 1):
                led = Image.new("L", size, 0)
                p = T([(side * 300, -40), (side * 420, -30)])
                ImageDraw.Draw(led).line([(x * S, y * S) for x, y in p], fill=255, width=int(6 * S * zoom))
                img = glow(img, led, "#d8ecff", 8, 1.2)
    return finish(img, PHOTO, fmt="JPEG", name=f"{sku.lower()}-{variant + 1}.jpg")
