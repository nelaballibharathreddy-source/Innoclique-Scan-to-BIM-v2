"""Synthetic test photos of a furnished room, taken from one spot while turning round (like a phone user would).
Used by test_photo_room.py; run on its own: python photo_room_scene.py <folder> <count> <width> <height>.

World: x east, y north, z up (metres). The room is a rectangle turned by ROOM_TURN; the camera stands off-centre.
Writes JPEGs with EXIF (35 mm equivalent focal length, time taken) and truth.json.
"""
import json, math, sys, os
import numpy as np
from PIL import Image

rng = np.random.default_rng(7)
F35 = float(os.environ.get("F35", "26"))
ROOM = dict(x0=-2.3, x1=2.9, y0=-1.6, y1=2.2, h=2.75)     # room frame
ROOM_TURN = math.radians(17)
CAM = np.array([0.15, -0.1, 1.48])                         # in the room frame

def noise2(shape, scale, seed):
    r = np.random.default_rng(seed)
    small = r.random((max(2, shape[0] // scale + 2), max(2, shape[1] // scale + 2)))
    img = Image.fromarray((small * 255).astype(np.uint8)).resize((shape[1], shape[0]), Image.BICUBIC)
    return np.asarray(img, dtype=np.float32) / 255

# textures (per metre: 200 px)
PX = 200
def tex_wall(seed, base):
    t = np.ones((int(ROOM['h'] * PX), 1200, 3), np.float32) * np.array(base, np.float32)
    t *= (0.94 + 0.08 * noise2(t.shape[:2], 40, seed))[..., None]
    t *= (0.97 + 0.03 * noise2(t.shape[:2], 3, seed + 1))[..., None]
    return t
FLOOR = np.ones((1600, 1600, 3), np.float32) * np.array([0.55, 0.38, 0.22], np.float32)
plank = (np.arange(1600) // 36) % 7
FLOOR *= (0.85 + 0.05 * plank)[None, :, None]
FLOOR *= (0.9 + 0.15 * noise2((1600, 1600), 6, 3))[..., None]
FLOOR[:, ::36] *= 0.6

def shade_box(tex, u0, u1, v0, v1, colour, frame=None, fw=0.04):
    """paint a rectangle in metres (u along the wall, v up) on a wall texture"""
    a, b = int(u0 * PX), int(u1 * PX); c, d = int(v0 * PX), int(v1 * PX)
    hh = tex.shape[0]
    if frame is not None:
        f = int(fw * PX)
        tex[hh - d - f:hh - c + f, a - f:b + f] = frame
    tex[hh - d:hh - c, a:b] = colour

walls = {}
for k, base in enumerate([(0.86, 0.83, 0.76), (0.84, 0.82, 0.77), (0.87, 0.84, 0.78), (0.85, 0.82, 0.75)]):
    walls[k] = tex_wall(10 + k, base)
# 0: x = x0 (west), u along +y; 1: x = x1 (east), u along -y; 2: y = y0 (south), u along -x... keep simple: u = along wall from its left end
shade_box(walls[1], 1.0, 2.5, 0.9, 2.1, (0.75, 0.86, 0.97), frame=(0.95, 0.95, 0.95), fw=0.06)           # window
shade_box(walls[2], 0.6, 1.5, 0.0, 2.1, (0.45, 0.30, 0.18), frame=(0.92, 0.92, 0.9), fw=0.05)             # door
shade_box(walls[0], 1.2, 2.0, 1.3, 1.9, (0.2, 0.35, 0.55), frame=(0.15, 0.12, 0.1), fw=0.03)              # picture
shade_box(walls[3], 2.5, 3.4, 1.2, 1.8, (0.7, 0.3, 0.2), frame=(0.1, 0.1, 0.1), fw=0.03)                  # picture
shade_box(walls[3], 4.2, 4.3, 1.1, 1.2, (0.97, 0.97, 0.97))                                                 # switch
for k in walls:                                                                                             # skirting
    walls[k][-int(0.09 * PX):] = (0.93, 0.93, 0.92)

BOXES = [  # (x0, x1, y0, y1, z0, z1, colour)
    (-2.25, -1.4, 0.2, 2.15, 0.0, 0.8, (0.32, 0.36, 0.45)),     # sofa along the west wall
    (1.9, 2.85, -1.55, -1.0, 0.0, 1.85, (0.62, 0.5, 0.36)),     # cabinet in the south-east corner
    (0.6, 1.8, 0.9, 1.7, 0.7, 0.76, (0.4, 0.27, 0.16)),         # table top
    (-0.6, 0.4, -1.55, -1.15, 0.0, 0.55, (0.25, 0.25, 0.25)),   # low TV unit on the south wall
]
LIGHT = np.array([0.3, 0.3, 2.6])

def render(R_wc, K, W_PX=1200, H_PX=1600):
    H, W = H_PX, W_PX
    u, v = np.meshgrid(np.arange(W) + 0.5, np.arange(H) + 0.5)
    rays = np.stack([(u - K[0, 2]) / K[0, 0], (v - K[1, 2]) / K[1, 1], np.ones_like(u)], -1) @ R_wc.T
    o = CAM
    best_t = np.full((H, W), np.inf); col = np.zeros((H, W, 3), np.float32); nrm = np.zeros((H, W, 3), np.float32)
    def take(t, c, n):
        m = (t > 1e-4) & (t < best_t)
        best_t[m] = t[m]; col[m] = c[m] if c.ndim == 3 else c; nrm[m] = n
    dx, dy, dz = rays[..., 0], rays[..., 1], rays[..., 2]
    with np.errstate(divide='ignore', invalid='ignore'):
        # floor / ceiling
        t = (0 - o[2]) / dz; p = o + rays * t[..., None]
        fu = np.clip(((p[..., 0] - ROOM['x0']) * 300).astype(int) % 1600, 0, 1599); fv = np.clip(((p[..., 1] - ROOM['y0']) * 300).astype(int) % 1600, 0, 1599)
        c = FLOOR[fv, fu].copy()
        rug = (p[..., 0] > -0.9) & (p[..., 0] < 1.2) & (p[..., 1] > -0.5) & (p[..., 1] < 1.0)
        c[rug] = np.array([0.62, 0.22, 0.2]) * (0.9 + 0.1 * ((fu[rug] // 20 + fv[rug] // 20) % 2))[:, None]
        take(t, c, np.array([0, 0, 1.0]))
        t = (ROOM['h'] - o[2]) / dz; p = o + rays * t[..., None]
        c = np.ones((H, W, 3), np.float32) * 0.95
        lamp = np.hypot(p[..., 0] - 0.3, p[..., 1] - 0.3) < 0.25
        c[lamp] = (1.0, 0.98, 0.9)
        take(t, c, np.array([0, 0, -1.0]))
        # walls: 0 west x=x0 (u = y - y0), 1 east x=x1 (u = y1 - y), 2 south y=y0 (u = x1 - x), 3 north y=y1 (u = x - x0)
        specs = [(0, ROOM['x0'], lambda p: p[..., 1] - ROOM['y0'], (1, 0, 0)),
                 (1, ROOM['x1'], lambda p: ROOM['y1'] - p[..., 1], (-1, 0, 0)),
                 (2, ROOM['y0'], lambda p: ROOM['x1'] - p[..., 0], (0, 1, 0)),
                 (3, ROOM['y1'], lambda p: p[..., 0] - ROOM['x0'], (0, -1, 0))]
        for k, val, ufn, n in specs:
            axis = 0 if k < 2 else 1
            t = (val - o[axis]) / rays[..., axis]; p = o + rays * t[..., None]
            tex = walls[k]
            uu = np.clip((ufn(p) * PX).astype(int), 0, tex.shape[1] - 1); vv = np.clip(((ROOM['h'] - p[..., 2]) * PX).astype(int), 0, tex.shape[0] - 1)
            take(t, tex[vv, uu], np.array(n, float))
        for (x0, x1, y0, y1, z0, z1, cc) in BOXES:
            lo = np.array([x0, y0, z0]); hi = np.array([x1, y1, z1])
            t0 = (lo - o) / rays; t1 = (hi - o) / rays
            tmin = np.max(np.minimum(t0, t1), -1); tmax = np.min(np.maximum(t0, t1), -1)
            hit = (tmax >= tmin) & (tmax > 0)
            t = np.where(hit, tmin, np.inf)
            # face normal
            ent = np.argmax(np.minimum(t0, t1), -1)
            nn = np.zeros((H, W, 3), np.float32)
            for a in range(3):
                m = ent == a
                nn[m, a] = -np.sign(rays[..., a][m])
            m = (t > 1e-4) & (t < best_t)
            best_t[m] = t[m]; col[m] = np.array(cc, np.float32) * (0.95 + 0.05 * rng.random(m.sum()))[:, None]; nrm[m] = nn[m]
    p = o + rays * best_t[..., None]
    L = LIGHT - p; dist = np.linalg.norm(L, axis=-1); L /= dist[..., None]
    lam = np.clip((L * nrm).sum(-1), 0, 1)
    shade = 0.55 + 0.6 * lam / (0.6 + 0.12 * dist ** 2)
    img = col * shade[..., None]
    # vignetting and sensor noise
    r2 = ((u - W / 2) ** 2 + (v - H / 2) ** 2) / ((W / 2) ** 2 + (H / 2) ** 2)
    img *= (1 - 0.25 * r2)[..., None]
    img += rng.normal(0, 0.012, img.shape)
    return np.clip(img, 0, 1)

def shoot(OUT, N, W_PX, H_PX, F35):
    global rng
    rng = np.random.default_rng(7)
    os.makedirs(OUT, exist_ok=True)
    f_px = F35 / 36.0 * max(W_PX, H_PX)
    K = np.array([[f_px, 0, W_PX / 2], [0, f_px, H_PX / 2], [0, 0, 1]])
    truth = {'room': ROOM, 'room_turn_deg': math.degrees(ROOM_TURN), 'camera': CAM.tolist(), 'f35': F35, 'shots': []}
    start = rng.uniform(0, 360)
    for i in range(N):
        per = N if int(os.environ.get('ROUNDS', '1')) == 1 else N // 2
        yaw = math.radians(start + (i % per) * 360 / per + rng.uniform(-4, 4)) - ROOM_TURN   # room frame
        rounds = int(os.environ.get('ROUNDS', '1'))
        tilt = 0 if rounds == 1 else (22 if i < N // 2 else -22)
        pitch = math.radians(tilt + rng.uniform(-7, 5)); roll = math.radians(rng.uniform(-3, 3))
        fwd = np.array([math.cos(pitch) * math.cos(yaw), math.cos(pitch) * math.sin(yaw), math.sin(pitch)])
        r0 = np.array([math.sin(yaw), -math.cos(yaw), 0]); u0 = np.cross(r0, fwd)
        right = math.cos(roll) * r0 + math.sin(roll) * u0; up = -math.sin(roll) * r0 + math.cos(roll) * u0
        R_wc = np.stack([right, -up, fwd], 1)
        img = render(R_wc, K, W_PX, H_PX)
        im = Image.fromarray((img * 255).astype(np.uint8))
        exif = Image.Exif(); exif[0x010F] = 'TestPhone'; exif[0x0110] = 'Synthetic room camera'
        ifd = exif.get_ifd(0x8769); ifd[0xA405] = int(F35); ifd[0x920A] = (4.3); ifd[0x9003] = f'2026:12:09 10:{i:02d}:00'
        name = f'{OUT}/IMG_{1000 + i}.jpg'
        im.save(name, quality=90, **({} if os.environ.get('NOEXIF') else {'exif': exif}))
        truth['shots'].append({'file': os.path.basename(name), 'yaw_deg': math.degrees(yaw), 'pitch_deg': math.degrees(pitch), 'roll_deg': math.degrees(roll)})
        print(name, round(math.degrees(yaw), 1), round(math.degrees(pitch), 1), round(math.degrees(roll), 1))
    json.dump(truth, open(f'{OUT}/truth.json', 'w'), indent=1)
    return truth


if __name__ == '__main__':
    shoot(sys.argv[1] if len(sys.argv) > 1 else 'shots', int(sys.argv[2]) if len(sys.argv) > 2 else 12,
          *((int(sys.argv[3]), int(sys.argv[4])) if len(sys.argv) > 4 else (1200, 1600)), F35)
