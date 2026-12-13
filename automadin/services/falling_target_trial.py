"""Falling-target trial recognition, shared with application integrations."""

import math

import cv2
import numpy as np

THRESHOLD = .40

class Tracker:
    def __init__(self, template, frame_shape, bounds, *, direction="downward"):
        self.direction = direction
        self.motion_matching = direction != "downward"
        self._previous_area = None
        fh, fw = frame_shape[:2]
        self.frame_size = (fw, fh)
        self.bounds = bounds
        self.scale = min(1.0, 720 / max(fw, fh))
        self.size = (max(1, round(fw*self.scale)), max(1, round(fh*self.scale)))
        self.sx, self.sy = self.size[0]/fw, self.size[1]/fh
        h, w = template.shape[:2]
        sw, sh = round(w*self.sx), round(h*self.sy)
        if min(sw, sh) < 5:
            raise ValueError('Target is too small at preview scale; select a larger target or use a smaller stream size')
        small = cv2.resize(template, (sw, sh), interpolation=cv2.INTER_AREA)
        if small.std() < 1:
            raise ValueError('Target has too little detail after scaling; select a clearer target')
        self.templates = [cv2.warpAffine(small, cv2.getRotationMatrix2D(((sw-1)/2, (sh-1)/2), a, 1), (sw, sh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT) for a in range(0, 360, 30)]
        self.w, self.h = w, h
        x1, y1, x2, y2 = bounds
        if not (0 <= x1 < x2 <= fw and 0 <= y1 < y2 <= fh) or x2-x1 < w or y2-y1 < h:
            raise ValueError('Playfield must fit the entire target; redraw playfield or target')
        self.history = []

    def evaluate(self, frame, stamp, cadence):
        fh, fw = frame.shape[:2]
        if (fw, fh) != self.frame_size:
            self.history = []
            return None, 'Frame size changed; freeze and select again'
        small = cv2.resize(frame, self.size, interpolation=cv2.INTER_AREA) if self.size != (fw, fh) else frame
        image = small if self.motion_matching else cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        h, w = self.templates[0].shape[:2]
        if image.shape[0] < h or image.shape[1] < w:
            return None, 'Target exceeds frame; freeze and select again'
        x1, y1, x2, y2 = self.bounds
        # Restrict candidate centers so the full original target remains inside.
        left = max(0, math.ceil((x1+self.w/2)*self.sx-w/2))
        top = max(0, math.ceil((y1+self.h/2)*self.sy-h/2))
        right = min(image.shape[1], math.floor((x2-self.w/2)*self.sx-w/2)+w)
        bottom = min(image.shape[0], math.floor((y2-self.h/2)*self.sy-h/2)+h)
        area = image[top:bottom, left:right]
        if area.shape[0] < h or area.shape[1] < w:
            self.history = []
            return None, 'Playfield too small at matching scale; redraw it'
        eligible = None
        if self.motion_matching:
            previous = self._previous_area
            self._previous_area = (stamp, area.copy())
            if previous is None or not 0 < stamp - previous[0] <= .5:
                self.history.clear()
                return None, "Watching for movement"
            changed = (cv2.absdiff(area, previous[1]).max(axis=2) >= 12).astype(np.uint8)
            # Score appearance only where a meaningful part of the crop changed.
            height, width = area.shape[:2]
            integral = cv2.integral(changed)
            activity = integral[h:, w:] - integral[:-h, w:] - integral[h:, :-w] + integral[:-h, :-w]
            eligible = (activity >= max(4, .04 * w * h)).astype(np.uint8)
            if self.history:
                pt, px, py = self.history[-1]
                radius = max(2 * max(w, h), 360 * (stamp - pt))
                xs = np.arange(width - w + 1) + left + w / 2 - px * self.sx
                ys = np.arange(height - h + 1) + top + h / 2 - py * self.sy
                eligible &= (ys[:, None] ** 2 + xs ** 2 <= radius ** 2)
            if not eligible.any():
                message = "Lost track · watching for movement" if self.history else "Watching for movement"
                self.history.clear()
                return None, message
            # Crop the search to the active positions plus the template extent.
            # Static portions of the playfield need no template comparisons.
            x0, y0, active_width, active_height = cv2.boundingRect(eligible)
            x1, y1 = x0 + active_width, y0 + active_height
            eligible = eligible[y0:y1, x0:x1]
            area = area[y0:y1 + h - 1, x0:x1 + w - 1]
            left += x0
            top += y0
        best = (-1.0, 0, 0)
        for template in self.templates:
            scores = cv2.matchTemplate(area, template, cv2.TM_CCOEFF_NORMED)
            _, score, _, loc = cv2.minMaxLoc(scores, mask=eligible)
            if score > best[0]:
                best = (score, loc[0]+left, loc[1]+top)
        score, x, y = best
        if score < THRESHOLD:
            if self.motion_matching:
                message = "Lost track · searching again" if self.history else "Searching for a moving match"
                self.history.clear()
                return None, message
            self.history = []
            return None, f'Searching: best score {score:.2f} < {THRESHOLD:.2f}'
        x, y = (x+w/2)/self.sx, (y+h/2)/self.sy
        detail = ''
        if self.history:
            pt, px, py = self.history[-1]
            dt = stamp-pt
            timeout = max(2.5, min(10.0, 3*cadence))
            if dt <= 0 or dt > timeout:
                self.history = []
                detail = ' · association timeout'
            elif not self.motion_matching and (abs(x-px) > max(self.w, fw*2*dt) or not -max(self.h*.25, 20*dt) <= y-py <= max(self.h, fh*2*dt)):
                self.history = []
                detail = ' · movement reset'
        self.history.append((stamp, x, y))
        self.history = self.history[-3:]
        confirmed = False
        if len(self.history) == 3:
            a, b, c = self.history
            if self.motion_matching:
                # Net travel filters small animation and position jitter in a fixed object.
                confirmed = math.hypot(c[1] - a[1], c[2] - a[2]) >= max(4, min(self.w, self.h) / 4)
                if confirmed and self.direction != "any":
                    axis, sign = {"upward": (2, -1), "rightward": (1, 1), "leftward": (1, -1)}[self.direction]
                    confirmed = all(sign * (end[axis] - start[axis]) >= max(1, 10 * (end[0] - start[0]))
                                    for start, end in ((a, b), (b, c)))
                if not confirmed:
                    detail = (" · waiting for travel" if self.direction == "any"
                              else f" · waiting for {self.direction} movement")
            else:
                confirmed = b[2]-a[2] >= max(1, 10*(b[0]-a[0])) and c[2]-b[2] >= max(1, 10*(c[0]-b[0]))
                if not confirmed:
                    detail = ' · waiting for downward movement'
        state = 'Following' if confirmed else f'Candidate {len(self.history)}/3'
        return (x, y, self.w, self.h, confirmed), f'{state} · score {score:.2f}{detail}'
