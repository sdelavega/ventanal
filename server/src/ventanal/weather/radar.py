# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Stephen de la Vega

"""IEM reflectivity sampled on the native n0q composite grid."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from math import cos, isfinite, radians
import json
import logging
from time import monotonic

import httpx
import numpy as np
from PIL import Image, ImageFilter

from ventanal.weather.data import USER_AGENT


logger = logging.getLogger(__name__)
IEM = 'https://mesonet.agron.iastate.edu/data/gis/images/4326/USCOMP/n0q_0'
WMS = 'https://mesonet.agron.iastate.edu/cgi-bin/wms/nexrad/n0q-t.cgi'
# IEM's 0.005-degree CONUS n0q raster dimensions. The world file gives its centres.
COMPOSITE_SIZE = (12200, 5400)
TILE_SIDE = 1536
MAX_TILES = 4
# Covers the board frame (~1.13 Mpx). Limit total RGBA decode work to 16 MiB,
# processing one tile at a time so no full window needs to be assembled.
MAX_WINDOW_PIXELS = 4 * 1024**2

# composite_n0q, index order: https://mesonet.agron.iastate.edu/GIS/rasters.php?rid=2
N0Q_PALETTE = bytes.fromhex("""
    000000 85718f 85728f 86738d 87758b 87768b 887789 897987
    897a87 8a7b85 8b7d84 8b7e84 8c7f82 8d8180 8d8280 8e837e
    8f847c 8f857c 90877b 918879 918979 928b77 938d75 969153
    989457 9b975b 9d9a60 a09d64 a3a068 a5a36d a8a671 aaa976
    adac7a b0af7e b2b283 b7b88c babb90 bdbe94 bfc199 c2c49d
    c4c7a2 c7caa6 cacdaa ccd0af d2d4b4 cfd2b4 c9ccb4 c6c9b4
    c3c7b4 c0c4b4 bdc1b4 b9beb4 b6bbb4 b3b9b4 b0b6b4 adb3b4
    aab0b4 a4abb4 a0a8b4 9da5b4 9aa2b4 97a0b4 949db4 919ab4
    949bb5 9098b4 8c95b3 8892b2 808cb0 7c89af 7886ae 7483ac
    7080ab 6c7daa 6779a9 6376a8 5f73a7 5b70a6 576da4 4f67a2
    4b64a1 4761a0 435e9f 415b9e 4361a2 4568a6 486faa 4a76ae
    4d7db2 4f84b6 518bbb 5699c3 599fc7 5ba6cb 5eadcf 60b4d4
    62bbd8 65c2dc 67c9e0 6ad0e4 6fd6e8 68d6d7 59d6b3 52d6a2
    4bd690 43d67e 3cd66d 35d65b 11d518 11d117 10cd17 10c816
    10c416 0fbc15 0fb714 0eb314 0eaf13 0eab13 0da612 0da212
    0d9e11 0c9911 0c9510 0c9110 0b880f 0b840e 0a800e 0a7c0d
    0a770d 09730c 096f0c 096b0b 08660b 08620a 095e09 327308
    467d08 5b8807 6f9207 849d06 98a806 adb205 c1bd05 d6c704
    ead204 ffe200 ffd800 ffd300 ffce00 ffc900 ffc400 ffc000
    ffbb00 ffb600 ffb100 ffac00 ffa700 ffa200 ff9900 ff9400
    ff8f00 ff8a00 ff8500 ff8000 ff0000 f80000 f10000 ea0000
    e30000 d50000 cd0000 c60000 bf0000 b80000 b10000 aa0000
    a30000 9b0000 940000 8d0000 7f0000 780000 710000 ffffff
    fff5ff ffeaff ffdfff ffd4ff ffc9ff ffbeff ffb3ff ff9dff
    ff92ff ff75ff fc6bfd f960fa f656f7 f34bf4 f040f1 ed36ef
    ea2bec e720e9 e10be3 b200ff ac00fc a400f7 9b00f4 9300ef
    8800ea 8300e8 7900e2 7200dd 6900db 05ecf0 05ebf0 05eaf0
    05dde0 05dce0 05dbe0 05cdd0 05ccd0 04bdc0 04bcc0 04bbc0
    04aeb0 04adb0 049ea0 049da0 049ca0 038e90 038d90 038c90
    037e80 037d80 036f70 036e70 036d70 025f60 025e60 024f50
    024e50 024d50 023f40 023e40 023d40 013030 012f30 012020
    011f20 011e20 3a67b5 3a66b5 3a65b5 3a64b5 3a63b5 3a62b5
""")


def bbox_around(lat, lon, radius_miles, aspect: float) -> tuple[float, float, float, float]:
    """Use radius as the half-height, with physical width scaled by aspect."""
    if not all(isfinite(v) for v in (lat, lon, radius_miles, aspect)):
        raise ValueError('Coordinates, radius and aspect must be finite')
    if not -90 < lat < 90 or radius_miles <= 0 or aspect <= 0:
        raise ValueError('Latitude, radius or aspect out of range')
    dy = radius_miles / 69.0
    dx = dy * aspect / cos(radians(lat))
    return lon - dx, lat - dy, lon + dx, lat + dy


@dataclass
class Radar:
    levels: np.ndarray
    valid: datetime


def dbz_to_level(dbz: np.ndarray) -> np.ndarray:
    """Classify reflectivity at the inclusive 20, 35 and 50 dBZ boundaries."""
    values = np.asarray(dbz)
    return ((values >= 20).astype(np.uint8) + (values >= 35) + (values >= 50))


# Duplicate RGB entries in this palette always have the same reflectivity class.
_INDEX_LEVELS = dbz_to_level(np.arange(256) * 0.5 - 32.5)
_RGB_CODES = np.array([int.from_bytes(N0Q_PALETTE[i:i + 3], 'big')
                       for i in range(0, len(N0Q_PALETTE), 3)], dtype=np.uint32)
_ORDER = np.argsort(_RGB_CODES)
_SORTED_RGB = _RGB_CODES[_ORDER]
_RGB_LEVELS = _INDEX_LEVELS[_ORDER]


def clean_echoes(levels: np.ndarray) -> np.ndarray:
    """Open/close at 3×3, then discard 8-connected echoes below 50 map px.

    Applied at the 782×462 drawing scale, after the >=20 dBZ light-band cut.
    Grayscale morphology preserves nested intensity bands and fills tiny holes.
    Input data stays intact; only surviving regions receive outlines.
    """
    image = Image.fromarray(levels)
    for operation in (ImageFilter.MinFilter, ImageFilter.MaxFilter,
                      ImageFilter.MaxFilter, ImageFilter.MinFilter):
        image = image.filter(operation(3))
    result = np.array(image)
    pending = result > 0
    height, width = pending.shape
    for y, x in zip(*np.nonzero(pending)):
        if not pending[y, x]:
            continue
        region = [(int(y), int(x))]
        pending[y, x] = False
        cursor = 0
        while cursor < len(region):
            cy, cx = region[cursor]
            cursor += 1
            for ny in range(max(0, cy-1), min(height, cy+2)):
                for nx in range(max(0, cx-1), min(width, cx+2)):
                    if pending[ny, nx]:
                        pending[ny, nx] = False
                        region.append((ny, nx))
        if len(region) < 50:
            ys, xs = zip(*region)
            result[ys, xs] = 0
    return result

def _validate_view(bbox, size):
    west, south, east, north = bbox
    width, height = size
    if not all(isfinite(v) for v in bbox) or west >= east or south >= north:
        raise ValueError('Expected finite west < east and south < north')
    if any(not isinstance(v, int) or v <= 0 for v in size):
        raise ValueError('Size must contain positive integer width and height')
    return west, south, east, north, width, height


def _grid(world):
    a, d, b, e, c, f = (float(v) for v in world.split())
    if not all(isfinite(v) for v in (a, d, b, e, c, f)) or a <= 0 or e >= 0 or b != 0 or d != 0:
        raise ValueError('Expected an unrotated, north-up world file')
    return a, e, c, f


def _sample_axes(grid, bbox, size):
    west, south, east, north, width, height = _validate_view(bbox, size)
    a, e, c, f = grid
    # World files locate pixel centres. Map output centres to nearest source
    # centres; no interpolated palette values and no full-composite ndarray.
    xs = west + (np.arange(width) + 0.5) * ((east - west) / width)
    ys = north - (np.arange(height) + 0.5) * ((north - south) / height)
    cols = np.floor((xs - c) / a + 0.5).astype(np.int64)
    rows = np.floor((ys - f) / e + 0.5).astype(np.int64)
    return cols, rows


def _crop_indices(image, world, bbox, size):
    cols, rows = _sample_axes(_grid(world), bbox, size)
    good_x = (cols >= 0) & (cols < image.width)
    good_y = (rows >= 0) & (rows < image.height)
    output = np.zeros(size[::-1], dtype=np.uint8)
    if not good_x.any() or not good_y.any():
        return output
    left, right = int(cols[good_x].min()), int(cols[good_x].max()) + 1
    top, bottom = int(rows[good_y].min()), int(rows[good_y].max()) + 1
    # Pillow decodes the 8-bit image once; only the crop is copied into NumPy.
    with image.crop((left, top, right, bottom)) as cropped:
        indices = np.asarray(cropped)
        output[np.ix_(good_y, good_x)] = indices[np.ix_(rows[good_y] - top, cols[good_x] - left)]
    return output


class _RadarError(Exception):
    """A stage and a location-free reason suitable for the weather log."""


def _download(client, url, stage, deadline, *, form=None, max_bytes=None):
    # HTTPX read timeouts bound inactivity. A peer sending a steady trickle
    # needs a wall-clock limit too. Check native chunks without rebuffering.
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _RadarError(f'{stage} deadline exceeded')
    timeout = min(5.0, remaining)
    try:
        with client.stream('POST' if form else 'GET', url, data=form,
                           headers={'User-Agent': USER_AGENT}, timeout=timeout) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes():
                if monotonic() >= deadline:
                    raise _RadarError(f'{stage} deadline exceeded')
                if max_bytes is not None and len(body) + len(chunk) > max_bytes:
                    raise _RadarError(f'{stage} response too large')
                body.extend(chunk)
            if monotonic() >= deadline:
                raise _RadarError(f'{stage} deadline exceeded')
            return body
    except httpx.TimeoutException:
        raise _RadarError(f'{stage} timeout (I/O limit {timeout:.0f}s)') from None
    except httpx.HTTPStatusError as exc:
        raise _RadarError(f'{stage} HTTP {exc.response.status_code}') from None
    except httpx.HTTPError as exc:
        # Exception messages can contain the request URL or other private data.
        raise _RadarError(f'{stage} {type(exc).__name__}') from None


def _metadata(client, deadline):
    payload = _download(client, IEM + '.json', 'metadata', deadline)
    try:
        valid = datetime.fromisoformat(json.loads(payload)['meta']['valid'])
    except (ValueError, KeyError, TypeError):
        raise _RadarError('metadata missing or invalid timestamp') from None
    if valid.utcoffset() is None:
        raise _RadarError('metadata timestamp has no timezone')
    return valid.astimezone(timezone.utc)


def _world_file(client, stage, deadline):
    world = _download(client, IEM + '.wld', stage, deadline, max_bytes=4096)
    try:
        _grid(world)
    except ValueError:
        raise _RadarError(f'{stage} invalid grid') from None
    return world


def _tile_levels(payload, size):
    try:
        with Image.open(BytesIO(payload)) as image:
            if image.format != 'PNG' or image.mode not in ('P', 'RGB', 'RGBA') or image.is_animated:
                raise _RadarError('WMS tile invalid image')
            if image.size != size:
                raise _RadarError('WMS tile size mismatch')
            # Pillow reduces 16-bit RGB(A) to 8-bit before exposing pixels,
            # which can hide unknown colours or partial alpha. IHDR byte 24 is
            # the source bit depth. verify() stops at the start of IEND.
            if payload[24] > 8 or not payload.endswith(bytes.fromhex('00000000 49454e44 ae426082')):
                raise _RadarError('WMS tile invalid image')
            image.verify()  # Check PNG chunks and CRCs before decoding.
        with Image.open(BytesIO(payload)) as image:
            rgba = np.asarray(image.convert('RGBA'))
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise _RadarError('WMS tile invalid image') from None

    alpha = rgba[:, :, 3]
    opaque = alpha == 255
    if np.any((alpha != 0) & ~opaque):
        raise _RadarError('WMS tile partial transparency')
    # Treat RGBA bytes as big-endian words and discard alpha for the lookup.
    rgb = rgba.view('>u4')[:, :, 0] >> 8
    positions = np.searchsorted(_SORTED_RGB, rgb).clip(max=len(_SORTED_RGB) - 1)
    if np.any(opaque & (_SORTED_RGB[positions] != rgb)):
        raise _RadarError('WMS tile unknown opaque colour')
    return np.where(opaque, _RGB_LEVELS[positions], np.uint8(0))


def _wms_levels(bbox, size, valid, world, client, deadline):
    grid = _grid(world)
    cols, rows = _sample_axes(grid, bbox, size)
    good_cols = cols[(cols >= 0) & (cols < COMPOSITE_SIZE[0])]
    good_rows = rows[(rows >= 0) & (rows < COMPOSITE_SIZE[1])]
    output = np.zeros(size[::-1], dtype=np.uint8)
    if not good_cols.size or not good_rows.size:
        return output

    left, right = int(good_cols[0]), int(good_cols[-1]) + 1
    top, bottom = int(good_rows[0]), int(good_rows[-1]) + 1
    tile_cols = range(left, right, TILE_SIDE)
    tile_rows = range(top, bottom, TILE_SIDE)
    if len(tile_cols) * len(tile_rows) > MAX_TILES:
        raise _RadarError('WMS window exceeds tile limit')
    if (right - left) * (bottom - top) > MAX_WINDOW_PIXELS:
        raise _RadarError('WMS window exceeds decoded pixel limit')

    a, e, c, f = grid
    for y in tile_rows:
        y1 = min(y + TILE_SIDE, bottom)
        use_y = (rows >= y) & (rows < y1)
        for x in tile_cols:
            x1 = min(x + TILE_SIDE, right)
            use_x = (cols >= x) & (cols < x1)
            width, height = x1 - x, y1 - y
            edges = (c + (x - 0.5) * a, f + (y1 - 0.5) * e,
                     c + (x1 - 0.5) * a, f + (y - 0.5) * e)
            form = dict(SERVICE='WMS', REQUEST='GetMap', VERSION='1.1.1',
                        LAYERS='nexrad-n0q-wmst', TIME=valid.isoformat().replace('+00:00', 'Z'),
                        SRS='EPSG:4326', STYLES='', FORMAT='image/png', TRANSPARENT='TRUE',
                        BBOX=','.join(map(str, edges)), WIDTH=str(width), HEIGHT=str(height))
            payload = _download(client, WMS, 'WMS tile', deadline, form=form,
                                max_bytes=5 * width * height + 65536)
            levels = _tile_levels(payload, (width, height))
            output[np.ix_(use_y, use_x)] = levels[np.ix_(rows[use_y] - y, cols[use_x] - x)]
            if monotonic() >= deadline:
                raise _RadarError('WMS tile deadline exceeded')
    return output


def _composite_levels(bbox, size, world, client, deadline):
    payload = _download(client, IEM + '.png', 'composite PNG', deadline)
    with Image.open(BytesIO(payload)) as image:
        if image.format != 'PNG' or image.mode != 'P':
            raise _RadarError('composite expected an indexed PNG')
        indices = _crop_indices(image, world, bbox, size)
    if monotonic() >= deadline:
        raise _RadarError('composite PNG deadline exceeded')
    return _INDEX_LEVELS[indices]


def fetch_iem(bbox, size: tuple[int, int], client, cache_dir) -> Radar | None:
    """Sample fresh native WMS tiles, falling back to the indexed composite."""
    deadline = monotonic() + 45
    stage = 'viewport'
    try:
        _validate_view(bbox, size)
        stage = 'metadata'
        valid = _metadata(client, min(deadline, monotonic() + 10))
        age = datetime.now(timezone.utc) - valid
        if age > timedelta(minutes=30):
            logger.warning('radar stale: valid %s age %d min',
                           valid.strftime('%Y-%m-%dT%H:%MZ'), age // timedelta(minutes=1))
            return None
        world = None
        # Reserve the existing composite budget even if WMS trickles or stalls.
        wms_deadline = deadline - 22
        try:
            world = _world_file(client, 'WMS world file', wms_deadline)
            levels = _wms_levels(bbox, size, valid, world, client, wms_deadline)
            return Radar(levels, valid)
        except _RadarError as exc:
            logger.warning('radar fallback: %s', exc)
        except Exception as exc:
            logger.warning('radar fallback: WMS %s', type(exc).__name__)

        stage = 'composite'
        fallback_deadline = min(deadline, monotonic() + 22)
        if world is None:
            world = _world_file(client, 'composite world file', fallback_deadline)
        levels = _composite_levels(bbox, size, world, client, fallback_deadline)
        return Radar(levels, valid)
    except _RadarError as exc:
        logger.warning('radar unavailable: %s', exc)
    except Exception as exc:
        logger.warning('radar unavailable: %s %s', stage, type(exc).__name__)
    return None
