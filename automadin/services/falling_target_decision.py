"""Bounded motion projection shared by trial and flow execution."""

import math

MAX_HORIZON = .4
# Preview estimate includes release of a short swipe and unmeasured stream/game delay.
MOVING_PREVIEW_LAG = .065
MOVING_PREVIEW_UNCERTAINTY = .04

def projection(packet, now, lag, lag_uncertainty, bounds, *, any_direction=False, route_tolerance=None):
    """Project a three-sample track; lag is an estimate, not a measurement."""
    history = packet[7]
    if len(history) != 3:
        raise ValueError('insufficient motion observations')
    a, b, c = history
    dt1, dt2 = b[0]-a[0], c[0]-b[0]
    if min(dt1, dt2) < .01 or max(dt1, dt2) > .5:
        raise ValueError('unreliable observation intervals')
    vx1, vy1 = (b[1]-a[1])/dt1, (b[2]-a[2])/dt1
    vx2, vy2 = (c[1]-b[1])/dt2, (c[2]-b[2])/dt2
    vx, vy = (c[1]-a[1])/(dt1+dt2), (c[2]-a[2])/(dt1+dt2)
    age = now-packet[1]
    horizon = age + lag
    if age < 0 or horizon > MAX_HORIZON:
        raise ValueError('projection horizon too long')
    cx, cy, tw, th, confirmed = packet[4]
    if not confirmed or (not any_direction and vy <= 0):
        raise ValueError('target motion not confirmed' if any_direction else 'falling motion not confirmed')
    speed = math.hypot(vx, vy)
    uncertainty = speed*lag_uncertainty + math.hypot(vx2-vx1, vy2-vy1)*horizon
    lead = speed*horizon
    if route_tolerance is None:
        if lead > max(tw, th) or uncertainty > min(tw, th)/2:
            raise ValueError('motion/latency uncertainty or lead exceeds target size')
    elif uncertainty > route_tolerance:
        raise ValueError('movement uncertainty exceeds the route tolerance')
    px, py = cx+vx*horizon, cy+vy*horizon
    x1, y1, x2, y2 = bounds
    if not (x1 <= px-tw/2 and px+tw/2 <= x2 and y1 <= py-th/2 and py+th/2 <= y2):
        raise ValueError('projected target leaves playfield')
    return px, py, vx, vy, age, horizon, uncertainty
