"""Offline township lookup with bounded geometry caching and no HTTP calls."""
from functools import lru_cache
import json
from pathlib import Path
import zipfile

from .places import PhotoPlace, coordinates


DATA_PATH = Path(__file__).resolve().parents[3] / 'data' / 'taiwan_districts.zip'


def contains(rings, x, y):
    """Even-odd across rings retains holes; exact boundaries are ambiguous."""
    inside = False
    for ring in rings:
        for a, b in zip(ring, ring[1:], strict=False):
            ax, ay = a
            bx, by = b
            cross = (x - ax) * (by - ay) - (y - ay) * (bx - ax)
            if (abs(cross) < 1e-11 and min(ax, bx) <= x <= max(ax, bx)
                    and min(ay, by) <= y <= max(ay, by)):
                return None
            if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax:
                inside = not inside
    return inside


class DistrictResolver:
    def __init__(self, path=DATA_PATH):
        self.path = Path(path)
        self.index = lru_cache(maxsize=1)(self._load_index)
        self.geometry = lru_cache(maxsize=8)(self._load_geometry)

    def _load_index(self):
        with zipfile.ZipFile(self.path) as archive:
            value = json.loads(archive.read('index.json'))
        if not 1 <= len(value['features']) <= 500:
            raise ValueError('行政區索引超出範圍')
        return value

    def _load_geometry(self, name):
        with zipfile.ZipFile(self.path) as archive:
            if archive.getinfo(name).file_size > 16 * 1024 * 1024:
                raise ValueError('行政區界線資料過大')
            return json.loads(archive.read(name))

    def resolve(self, latitude, longitude):
        lat, lon = coordinates(latitude, longitude)
        # Per-feature bounds include offshore rings and are derived from the
        # serialized vertices, without a separate hand-maintained coarse box.
        boundaries = set()
        interior = None
        for feature in self.index()['features']:
            left, bottom, right, top = feature['bounds']
            if not (left <= lon <= right and bottom <= lat <= top):
                continue
            match = contains(self.geometry(feature['file']), lon, lat)
            if match is None:
                boundaries.add(feature['city'])
            elif match and interior is None:
                interior = feature
        if boundaries:
            return PhotoPlace(city=next(iter(boundaries)) if len(boundaries) == 1 else '',
                              country='臺灣', source=self.index()['version'],
                              precision='boundary', attribution='內政部國土測繪中心')
        if interior:
            return PhotoPlace(district=interior['district'], city=interior['city'], country='臺灣',
                              source=self.index()['version'], precision='district',
                              attribution='內政部國土測繪中心')
        return None
