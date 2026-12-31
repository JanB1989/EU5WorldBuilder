"""Even tiles along a river's course (navigation_map.partition)."""
import random
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from historical_agriculture.navigation_map import encode, neighbours, partition

TARGET, MINIMUM = 48, 4     # configs/river_navigation.json: 96 and 8 pixels at a width of 2
W, H = 400, 60
MAP = Path(__file__).resolve().parents[1]/'artifacts/geography_test/EU5 World Builder/in_game/map_data'


def line(x0, x1, y):
    return {y*W+x for x in range(x0, x1)}


def column(y0, y1, x):
    return {y*W+x for y in range(y0, y1)}


def check(groups, points, width, height):
    """Every pixel in exactly one tile, every tile connected."""
    assert sorted(p for g in groups for p in g) == sorted(points)
    for group in groups:
        pending = set(group); stack = [pending.pop()]
        while stack:
            for q in neighbours(stack.pop(), width, width*height):
                if q in pending: pending.remove(q); stack.append(q)
        assert not pending


@pytest.fixture(scope='module')
def published_channels():
    Image.MAX_IMAGE_PIXELS = None
    image = encode(np.asarray(Image.open(MAP/'locations.png').convert('RGB')))
    names = (MAP/'named_locations/pp_navigation.txt').read_text(encoding='utf-8-sig')
    return np.isin(image, [int(row.split('=')[1], 16) for row in names.splitlines() if '=' in row])


@pytest.mark.parametrize('x, y', [(7642, 1708), (9036, 1559), (8459, 1828)], ids=['nottingham', 'ulla', 'wroclaw'])
def test_real_rivers_have_no_leftover_tile(published_channels, x, y):
    # the published channels at tiles that were 11, 14 and 19 pixels, cut at their full width of 2
    height, width = published_channels.shape
    points = {y*width+x}; stack = list(points)
    while stack:
        for q in neighbours(stack.pop(), width, width*height):
            if q not in points and published_channels[q//width, q%width]: points.add(q); stack.append(q)
    target = 2*TARGET
    groups = partition(points, width, height, target, 2*MINIMUM)
    check(groups, points, width, height)
    sizes = [len(g) for g in groups]
    assert len(sizes) == int(len(points)/target+.5)
    assert max(sizes)-min(sizes) <= 10


@pytest.mark.parametrize('length', [30, 71, 72, 100, 145, 250, 390])
def test_a_stretch_is_divided_evenly_whatever_its_length(length):
    points = line(2, 2+length, 5)
    groups = partition(points, W, H, TARGET, MINIMUM)
    check(groups, points, W, H)
    assert len(groups) == max(1, int(length/TARGET+.5))
    assert max(map(len, groups))-min(map(len, groups)) <= 1


def test_a_fork_keeps_the_longest_course_even_and_the_branch_starts_at_it():
    stem, branch = line(2, 292, 5), column(6, 56, 150)
    groups = partition(stem | branch, W, H, TARGET, MINIMUM)
    check(groups, stem | branch, W, H)
    arm = [g for g in groups if set(g) <= branch]
    assert [len(g) for g in arm] == [50]
    assert sorted(len(g) for g in groups if g not in arm) == [48, 48, 48, 48, 49, 49]


def test_a_short_arm_belongs_to_the_tile_it_leaves():
    stem, arm = line(2, 146, 5), column(6, 21, 70)
    groups = partition(stem | arm, W, H, TARGET, MINIMUM)
    check(groups, stem | arm, W, H)
    assert len(groups) == 3 and not any(set(g) <= arm for g in groups)
    assert min(map(len, groups)) >= TARGET//2


def test_a_cut_never_splits_a_waterfall():
    points = line(2, 98, 5)
    middle = 5*W+50     # where the only cut would fall
    falls = set(range(middle-6, middle+3))
    plain = partition(points, W, H, TARGET, MINIMUM)
    assert sum(bool(falls & set(g)) for g in plain) == 2
    groups = partition(points, W, H, TARGET, MINIMUM, whole=falls)
    check(groups, points, W, H)
    assert len(groups) == 2 and sum(bool(falls & set(g)) for g in groups) == 1


def test_separate_channels_and_a_loop_stay_whole_and_order_does_not_matter():
    loop = line(100, 160, 10) | line(100, 160, 40) | column(10, 41, 100) | column(10, 41, 159)
    points = line(2, 11, 5) | loop
    groups = partition(points, W, H, TARGET, MINIMUM)
    check(groups, points, W, H)
    assert sorted(map(len, groups))[0] == 9     # a whole channel this short has no neighbour to join
    shuffled = list(points); random.Random(3).shuffle(shuffled)
    assert {frozenset(g) for g in partition(shuffled, W, H, TARGET, MINIMUM)} == {frozenset(g) for g in groups}
