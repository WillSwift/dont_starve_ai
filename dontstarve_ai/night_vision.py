"""首夜短轮，所有判断仅使用客户区画面。"""

from pathlib import Path

import cv2
import numpy as np

from .pause_watch import reviewed_pause


def read(path):
    a = cv2.imread(str(path))
    if a is None:
        raise ValueError(f"缺少本地参考图 {path}")
    if a.shape[:2] == (759, 1290):
        a = a[31:751, 2:1282]
    if a.shape != (720, 1280, 3):
        raise ValueError("invalid_image")
    return cv2.cvtColor(a, cv2.COLOR_BGR2RGB)


def gray(a):
    return cv2.cvtColor(a, cv2.COLOR_RGB2GRAY)


def slots(a):
    return [a[681:713, x-16:x+16] for x in (203, 248, 292, 337, 381)]


def locate(world, target):
    """在半尺寸图粗定位，回到原尺寸复核，避开界面和角色。"""
    small = cv2.resize(world[20:630, 60:1080], (510, 305), interpolation=cv2.INTER_AREA)
    best = (0., 0, 0)
    for scale in (.78, .82, .86, .90, .95, 1., 1.05, 1.1, 1.15):
        tpl = cv2.resize(target, None, fx=scale, fy=scale)
        h, w = tpl.shape
        tiny = cv2.resize(tpl, (w // 2, h // 2), interpolation=cv2.INTER_AREA)
        _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(small, tiny, cv2.TM_CCOEFF_NORMED))
        if score < .57:
            continue
        left, top = 60 + 2*x - 4, 20 + 2*y - 4
        region = world[top:top+h+8, left:left+w+8]
        _, score, _, (u, v) = cv2.minMaxLoc(cv2.matchTemplate(region, tpl, cv2.TM_CCOEFF_NORMED))
        cx, cy = left+u+w//2, top+v+h//2
        if abs(cx-640) > 65 or abs(cy-365) > 80:
            best = max(best, (score, cx, cy))
    return best


class Vision:
    def __init__(self, pause, root=Path("runs/harvest-user-01")):
        self.pause = read(pause)
        self.hud = read(root / "grass-before.png")
        self.templates = {
            "grass": gray(self.hud)[244:322, 724:760],
            "sapling": gray(self.hud)[285:361, 518:570],
        }
        self.items = {name: slots(read(root / f"{name}-after.png"))[index]
                      for index, name in enumerate(self.templates)}

    def scene(self, a):
        if reviewed_pause(a, self.pause) == "paused":
            return "paused"
        for region in (np.s_[677:716, 917:1090], np.s_[111:152, 1222:1268]):
            if cv2.absdiff(a[region], self.hud[region]).mean() > 18:
                return "unknown"
        return "playing"

    def find(self, a, kind):
        score, x, y = locate(gray(a), self.templates[kind])
        if score >= .71:
            return x, y, round(score, 4)

    def inventory(self, a, kind):
        ref = self.items[kind]
        return [i for i, box in enumerate(slots(a))
                if cv2.absdiff(box[14:], ref[14:]).mean() < 18]

    def gained(self, before, after, kind):
        known = self.inventory(before, kind)
        for i in self.inventory(after, kind):
            a, b = slots(before)[i], slots(after)[i]
            if not known and cv2.absdiff(a, slots(self.hud)[i]).mean() < 6:
                return i
            if i in known and cv2.absdiff(a[:15], b[:15]).mean() > 7:
                return i
