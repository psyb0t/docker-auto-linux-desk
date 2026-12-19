"""Unit tests for the humanized input planners, executor and API actions.

The planners are checked statistically against published human numbers
(SapiMouse, Balabit, Aalto 136M keystrokes) with fixed seeds, so the tests
are deterministic. The executor and actions run against a fake pyautogui,
a fake clock and a fake surface.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import random
import statistics
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from autolinuxdesk import human_keyboard, human_mouse, human_scroll, input_actions
from autolinuxdesk import system as system_module
from autolinuxdesk.surface import Surface
from input_metrics import (
    coalesce,
    log_stats,
    pearson,
    percentile,
    skewness,
    stroke_features,
)

_SEED = 20261009
_SCREEN = (1920, 1080)
_DISTANCE_RANGE_PX = (25.0, 1300.0)
_TARGET_RANGE_PX = (16.0, 90.0)
_MOVE_SAMPLES = 3000
_CLICK_SAMPLES = 4000
_TYPING_SAMPLES = 400
_IDLE_DRIFT_SCHEDULE_SAMPLES = 500
_IDLE_DRIFT_TEST_DURATION_S = 30.0
_IDLE_DRIFT_TEST_INTERVAL_MEDIAN_S = 2.5
_IDLE_DRIFT_MIN_POPULATION_CV = 0.4

_TYPING_TEXTS = (
    "The quick brown fox jumps over the lazy dog.",
    "Hello World! Is THIS ok? Yes, it's fine: 100% (mostly).",
    'user_name@example.com ~/path/to/file {a: [1, 2]} <tag> "quoted" a|b',
    "Café über naïve façade €5 £3 ñandú",
    "aaa bbb aba abba sees tool zzz",
    "line one\nline two\ttabbed",
    "Mississippi bookkeeper committee",
    "x",
)
_LEFT_HAND_LETTERS = frozenset("qwertasdfgzxcvb")
_RIGHT_HAND_LETTERS = frozenset("yuiophjklnm")


# ---------------------------------------------------------------- mouse


def _random_moves(rng: random.Random, count: int) -> list[tuple[float, dict]]:
    """(distance, features at 60 Hz) for random aimed moves."""
    out = []
    lo, hi = _DISTANCE_RANGE_PX
    for _ in range(count):
        profile = human_mouse.MouseProfile.sample(rng)
        distance = math.exp(rng.uniform(math.log(lo), math.log(hi)))
        angle = rng.uniform(0.0, 2.0 * math.pi)
        start = (960, 540)
        aim = (
            start[0] + distance * math.cos(angle),
            start[1] + distance * math.sin(angle),
        )
        path = human_mouse.plan_move(
            start, aim, rng, profile, target_px=rng.uniform(*_TARGET_RANGE_PX)
        )
        features = stroke_features(coalesce([(0.0, *start), *path]))
        if features:
            out.append((distance, features))
    return out


def test_move_lands_exactly_and_stays_on_screen() -> None:
    rng = random.Random(_SEED)
    profile = human_mouse.MouseProfile.sample(rng)
    edge_aims = [(0, 0), (_SCREEN[0] - 1, _SCREEN[1] - 1), (0, _SCREEN[1] - 1)]
    for i in range(600):
        start = (rng.randrange(_SCREEN[0]), rng.randrange(_SCREEN[1]))
        if i < len(edge_aims):
            aim = edge_aims[i]
        else:
            aim = (rng.uniform(0, _SCREEN[0] - 1), rng.uniform(0, _SCREEN[1] - 1))
        path = human_mouse.plan_move(start, aim, rng, profile, bounds=_SCREEN)
        target = (round(aim[0]), round(aim[1]))
        if not path:
            assert target == start
            continue
        assert path[-1][1:] == target
        for t, x, y in path:
            assert 0 <= x < _SCREEN[0] and 0 <= y < _SCREEN[1]
            assert t > 0
        times = [p[0] for p in path]
        assert times == sorted(times)
        positions = [p[1:] for p in path]
        assert all(a != b for a, b in zip(positions, positions[1:]))


def test_move_to_current_position_is_empty() -> None:
    rng = random.Random(_SEED)
    profile = human_mouse.MouseProfile.sample(rng)
    assert human_mouse.plan_move((300, 200), (300.2, 199.8), rng, profile) == []
    assert human_mouse.plan_move((300, 200), (300.6, 200.0), rng, profile) == [(0.0, 301, 200)]


def test_move_event_rate_is_a_125hz_mouse() -> None:
    rng = random.Random(_SEED)
    profile = human_mouse.MouseProfile.sample(rng)
    path = human_mouse.plan_move((100, 100), (1500, 900), rng, profile)
    gaps = [b[0] - a[0] for a, b in zip(path, path[1:])]
    assert 0.007 <= statistics.median(gaps) <= 0.009
    # Not a metronome: jittered like USB polling plus dropped duplicates.
    assert statistics.pstdev(gaps) > 0.0002


def test_move_kinematics_match_human_data() -> None:
    moves = _random_moves(random.Random(_SEED), _MOVE_SAMPLES)
    features = [f for _, f in moves]
    overshoot = statistics.fmean(f["overshoot"] for f in features)
    peaks = [f["peaks"] for f in features]
    single = sum(p == 1 for p in peaks) / len(peaks)
    multi = sum(p >= 3 for p in peaks) / len(peaks)
    time_to_peak = statistics.median(f["time_to_peak"] for f in features)
    peak_to_mean = statistics.median(f["peak_to_mean"] for f in features)
    # SapiMouse aimed strokes: overshoot 35%, 1 peak 41%, >=3 peaks 19%,
    # time to peak 0.29, peak/mean speed 4.4.
    assert 0.22 <= overshoot <= 0.45, overshoot
    assert 0.25 <= single <= 0.55, single
    assert 0.08 <= multi <= 0.3, multi
    assert 0.2 <= time_to_peak <= 0.38, time_to_peak
    assert 3.2 <= peak_to_mean <= 5.5, peak_to_mean


def test_move_duration_and_straightness_follow_distance() -> None:
    moves = _random_moves(random.Random(_SEED + 1), _MOVE_SAMPLES)
    short = [f for d, f in moves if d < 60]
    long = [f for d, f in moves if d > 500]
    short_duration = statistics.median(f["duration"] for f in short)
    long_duration = statistics.median(f["duration"] for f in long)
    # SapiMouse: ~0.23 s for 20-50 px, ~0.65 s for 400+ px.
    assert 0.15 <= short_duration <= 0.35, short_duration
    assert 0.5 <= long_duration <= 0.85, long_duration
    long_straight = statistics.median(f["straightness"] for f in long)
    assert 0.85 <= long_straight < 0.99, long_straight
    distances = [math.log2(d) for d, _ in moves]
    durations = [f["duration"] for _, f in moves]
    assert pearson(distances, durations) > 0.5


def test_move_duration_override() -> None:
    rng = random.Random(_SEED)
    profile = human_mouse.MouseProfile.sample(rng)
    for duration in (0.2, 0.8, 1.5):
        path = human_mouse.plan_move((0, 0), (800, 500), rng, profile, duration_s=duration)
        assert abs(path[-1][0] - duration) < duration * 0.05
        gaps = [b[0] - a[0] for a, b in zip(path, path[1:])]
        assert statistics.median(gaps) < 0.012


def test_aim_point_avoids_dead_centre() -> None:
    rng = random.Random(_SEED)
    dxs, dys = [], []
    for _ in range(5000):
        x, y = human_mouse.aim_point(500.0, 300.0, 120.0, 40.0, rng)
        dx, dy = x - 500.0, y - 300.0
        # 1.5 px planned, so a whole-pixel landing against a half-pixel
        # centre is still at least 1 px away.
        assert abs(dx) >= 1.5 or abs(dy) >= 1.5
        assert abs(round(x) - 500.5) >= 1.0 or abs(round(y) - 300.5) >= 1.0
        # Inset 10% (min 2 px) from each edge.
        assert abs(dx) <= 48.0 and abs(dy) <= 18.0
        dxs.append(dx)
        dys.append(dy)
    assert abs(pearson(dxs, dys)) < 0.05
    assert 12.0 <= statistics.pstdev(dxs) <= 22.0


def test_aim_point_small_and_unknown_targets() -> None:
    rng = random.Random(_SEED)
    cases = [(8.0, 8.0, 2.0), (11.0, 30.0, 2.0), (None, None, 6.0), (0.0, 0.0, 6.0)]
    for width, height, limit in cases:
        for _ in range(300):
            x, y = human_mouse.aim_point(10.0, 10.0, width, height, rng)
            assert max(abs(x - 10.0), abs(y - 10.0)) >= 1.5, (width, height)
            assert abs(x - 10.0) <= limit and abs(y - 10.0) <= limit, (width, height)


# Each case: (planned slip, aim offset from centre, expected slip)
_SLIP_CASES = [
    ((2, 0), (-3.0, 4.0), (-2, 0)),
    ((-1, 0), (3.0, 0.0), (1, 0)),
    ((0, 2), (5.0, -1.5), (0, -2)),
    ((0, -2), (0.0, 0.0), (0, -2)),
    ((1, 0), (0.0, 7.0), (1, 0)),
]


def test_click_slip_moves_away_from_centre() -> None:
    for slip, aim_offset, expected in _SLIP_CASES:
        assert human_mouse.slip_away(slip, aim_offset) == expected, (slip, aim_offset)


def test_click_timing_matches_balabit() -> None:
    rng = random.Random(_SEED)
    profile = human_mouse.MouseProfile.sample(rng)
    plans = [human_mouse.plan_click(rng, profile) for _ in range(_CLICK_SAMPLES)]
    holds = [p.hold_s for p in plans]
    assert all(0.045 <= h <= 0.26 for h in holds)
    assert 0.08 <= statistics.median(holds) <= 0.13
    presses = [p.pre_press_s for p in plans]
    assert 0.03 <= statistics.median(presses) <= 0.09
    assert percentile(presses, 0.9) > 0.15
    wobble = sum(p.wobble is not None for p in plans) / len(plans)
    assert 0.08 <= wobble <= 0.16
    for plan in plans:
        if plan.wobble is None:
            continue
        at, dx, dy = plan.wobble
        assert 0 < at < plan.hold_s
        assert 1 <= abs(dx) + abs(dy) <= 2


def test_idle_pause_schedule_is_sparse_and_irregular() -> None:
    schedules = [
        human_mouse.plan_idle_drift_times(60.0, random.Random(seed), 12.0) for seed in range(200)
    ]
    counts = [len(schedule) for schedule in schedules]
    assert min(counts) == 1
    assert max(counts) <= 10
    assert 2.0 <= statistics.fmean(counts) <= 6.0
    assert all(
        times == sorted(times) and all(0.0 < at < 59.0 for at in times) for times in schedules
    )
    gaps = [later - earlier for times in schedules for earlier, later in zip(times, times[1:])]
    assert statistics.pstdev(gaps) / statistics.fmean(gaps) > 0.35
    assert human_mouse.plan_idle_drift_times(1.0, random.Random(_SEED), 12.0) == []


# ---------------------------------------------------------------- keyboard


def _typing_plans(
    typo_rate: float,
    seed: int = _SEED,
) -> list[tuple[str, list[human_keyboard.KeyEvent]]]:
    rng = random.Random(seed)
    plans = []
    for _ in range(_TYPING_SAMPLES):
        profile = human_keyboard.TypingProfile.sample(rng)
        text = rng.choice(_TYPING_TEXTS)
        events = human_keyboard.plan_typing(text, rng, profile, typo_rate)
        plans.append((text, events))
    return plans


def test_typing_always_produces_the_text() -> None:
    for typo_rate in (0.0, human_keyboard.DEFAULT_TYPO_RATE, 0.3):
        for text, events in _typing_plans(typo_rate):
            assert human_keyboard.replay_text(events) == text, (typo_rate, text)


def test_typing_empty_text_has_no_events() -> None:
    rng = random.Random(_SEED)
    profile = human_keyboard.TypingProfile.sample(rng)
    assert human_keyboard.plan_typing("", rng, profile, 0.3) == []


def test_typing_key_state_is_physically_possible() -> None:
    for text, events in _typing_plans(0.3):
        held: dict[str, float] = {}
        last_t = 0.0
        for event in events:
            assert event.t >= last_t
            last_t = event.t
            if event.is_down:
                assert event.key not in held, (text, event)
                held[event.key] = event.t
                continue
            assert event.key in held, (text, event)
            hold = event.t - held.pop(event.key)
            assert hold >= 0.015, (text, event, hold)
        assert not held, text


def test_shift_goes_down_first_with_opposite_hand() -> None:
    for text, events in _typing_plans(0.0):
        shift_down_at: dict[str, float] = {}
        is_run_start = False
        for event in events:
            if event.key in human_keyboard.SHIFT_KEYS:
                if event.is_down:
                    shift_down_at[event.key] = event.t
                    is_run_start = True
                else:
                    shift_down_at.pop(event.key)
                continue
            if not event.is_down or not shift_down_at:
                continue
            lead = event.t - max(shift_down_at.values())
            assert lead >= 0.02, (text, event, lead)
            # One Shift stays held across a run of capitals; the hand rule
            # applies to the first key of the run.
            if not is_run_start:
                continue
            is_run_start = False
            if event.key in _LEFT_HAND_LETTERS:
                assert human_keyboard.KEY_SHIFT_RIGHT in shift_down_at, (text, event)
            if event.key in _RIGHT_HAND_LETTERS:
                assert human_keyboard.KEY_SHIFT_LEFT in shift_down_at, (text, event)


def _letter_timing(
    profile: human_keyboard.TypingProfile,
    rng: random.Random,
) -> tuple[list[float], list[float], float]:
    """Gaps between presses, holds, and the share of presses with overlap."""
    text = " ".join([_TYPING_TEXTS[0].lower()] * 30)
    events = human_keyboard.plan_typing(text, rng, profile)
    downs = [e for e in events if e.is_down]
    gaps = [b.t - a.t for a, b in zip(downs, downs[1:])]
    holds = []
    open_downs: dict[str, float] = {}
    overlaps = 0
    for event in events:
        if event.is_down:
            overlaps += bool(open_downs)
            open_downs[event.key] = event.t
            continue
        holds.append(event.t - open_downs.pop(event.key))
    return gaps, holds, overlaps / len(downs)


def test_typing_gaps_are_right_skewed_lognormal() -> None:
    rng = random.Random(_SEED)
    profile = human_keyboard.TypingProfile.sample(rng)
    gaps, holds, _ = _letter_timing(profile, rng)
    assert skewness(gaps) > 1.0
    assert statistics.fmean(gaps) > statistics.median(gaps)
    _, gap_sigma = log_stats(gaps)
    assert 0.4 <= gap_sigma <= 0.9, gap_sigma
    hold_median, hold_sigma = log_stats(holds)
    assert 0.07 <= hold_median <= 0.15, hold_median
    assert 0.2 <= hold_sigma <= 0.45, hold_sigma


def test_rollover_depends_on_typist_speed() -> None:
    rng = random.Random(_SEED)
    fast = human_keyboard.TypingProfile(0.096, 0.48, 0.1, 1.0)
    slow = human_keyboard.TypingProfile(0.245, 0.66, 0.1, 0.25)
    _, _, fast_overlap = _letter_timing(fast, rng)
    _, _, slow_overlap = _letter_timing(slow, rng)
    # Aalto: ~52% rollover for very fast typists, ~3% for slow ones.
    assert fast_overlap >= 0.3, fast_overlap
    assert slow_overlap <= 0.12, slow_overlap


def test_key_pairs_change_the_gap() -> None:
    rng = random.Random(_SEED)
    profile = human_keyboard.TypingProfile(0.16, 0.57, 0.1, 0.7)

    def median_pair_gap(pair: str) -> float:
        gaps = []
        for _ in range(400):
            events = human_keyboard.plan_typing(pair, rng, profile)
            downs = [e for e in events if e.is_down]
            gaps.append(downs[1].t - downs[0].t)
        return statistics.median(gaps)

    # Frequent bigram vs same-hand vs same-finger (Aalto: "th" 0.69x, "az" 2.49x).
    assert median_pair_gap("th") < median_pair_gap("ew") < median_pair_gap("az")


def test_interval_sets_the_median_gap() -> None:
    rng = random.Random(_SEED)
    profile = human_keyboard.TypingProfile.sample(rng).with_median_gap(0.25)
    text = "asdf jkl; " * 40
    events = human_keyboard.plan_typing(text, rng, profile)
    downs = [e for e in events if e.is_down]
    gaps = [b.t - a.t for a, b in zip(downs, downs[1:])]
    assert 0.18 <= statistics.median(gaps) <= 0.32


def test_typo_rate_and_default_off() -> None:
    letters = sum(c.isalpha() for c in _TYPING_TEXTS[0]) * _TYPING_SAMPLES
    cases = ((0.0, 0.0, 0.0), (human_keyboard.DEFAULT_TYPO_RATE, 0.005, 0.04))
    for typo_rate, lo, hi in cases:
        rng = random.Random(_SEED)
        corrections = 0
        for _ in range(_TYPING_SAMPLES):
            profile = human_keyboard.TypingProfile.sample(rng)
            events = human_keyboard.plan_typing(_TYPING_TEXTS[0], rng, profile, typo_rate)
            keys = [e.key for e in events if e.is_down]
            corrections += sum(
                1
                for a, b in zip(keys, keys[1:])
                if b == human_keyboard.KEY_BACKSPACE and a != human_keyboard.KEY_BACKSPACE
            )
        rate = corrections / letters
        assert lo <= rate <= hi, (typo_rate, rate)


def test_unicode_keys_never_overlap() -> None:
    rng = random.Random(_SEED)
    profile = human_keyboard.TypingProfile(0.09, 0.48, 0.14, 1.0)
    for _ in range(200):
        events = human_keyboard.plan_typing("éüñ€ aé", rng, profile)
        held = 0
        for event in events:
            if event.is_unicode and event.is_down:
                assert held == 0
            held += 1 if event.is_down else -1


# ---------------------------------------------------------------- scroll


def test_scroll_notches_are_spaced_and_complete() -> None:
    rng = random.Random(_SEED)
    for notches in (1, -1, 3, 5, 12, 40, -7):
        for _ in range(100):
            gaps = human_scroll.plan_scroll(notches, rng)
            assert len(gaps) == abs(notches)
            assert gaps[0] == 0.0
            assert all(g >= human_scroll.MIN_NOTCH_GAP_S for g in gaps[1:])


def test_scroll_gestures_have_human_rhythm() -> None:
    rng = random.Random(_SEED)
    sizes = [human_scroll.gesture_size(rng) for _ in range(5000)]
    single = sum(s == 1 for s in sizes) / len(sizes)
    assert 0.2 <= single <= 0.3
    assert 2 <= statistics.median(sizes) <= 4
    assert max(sizes) <= 18
    bounded = [human_scroll.gesture_size(rng, bounds=(4, 6)) for _ in range(500)]
    assert set(bounded) <= {4, 5, 6}
    assert human_scroll.gesture_size(rng, remaining=2, bounds=(4, 6)) == 2
    gaps = [g for _ in range(2000) for g in human_scroll.plan_gesture(6, rng)[1:]]
    # Bimodal: fast flicks and slow controlled notches.
    assert percentile(gaps, 0.2) < 0.06 and percentile(gaps, 0.9) > 0.09
    long_gaps = human_scroll.plan_scroll(30, random.Random(_SEED))
    assert max(long_gaps) >= 0.15


# ---------------------------------------------------------------- executor


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def perf_counter(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.0)


class _FakePyAutoGUI:
    def __init__(self, clock: _FakeClock) -> None:
        self.clock = clock
        self.pos = (100, 100)
        self.calls: list[tuple] = []
        self.platformModule = SimpleNamespace(_moveTo=self._move)

    def _move(self, x: int, y: int) -> None:
        self.pos = (x, y)
        self.calls.append(("move", self.clock.now, x, y))

    def position(self) -> tuple[int, int]:
        return self.pos

    def size(self) -> tuple[int, int]:
        return _SCREEN

    def mouseDown(self, x: int, y: int) -> None:
        self.calls.append(("down", self.clock.now, x, y))

    def mouseUp(self, x: int, y: int) -> None:
        self.calls.append(("up", self.clock.now, x, y))

    def scroll(self, clicks: int) -> None:
        self.calls.append(("scroll", self.clock.now, clicks))

    def keyDown(self, key: str) -> None:
        self.calls.append(("keydown", self.clock.now, key))

    def keyUp(self, key: str) -> None:
        self.calls.append(("keyup", self.clock.now, key))

    def hotkey(self, *keys: str) -> None:
        self.calls.append(("hotkey", self.clock.now, keys))


def _fake_system() -> tuple[system_module.System, _FakePyAutoGUI, _FakeClock]:
    clock = _FakeClock()
    fake = _FakePyAutoGUI(clock)
    instance = system_module.System(random.Random(_SEED))
    instance._pyautogui = fake
    instance.window_offset = {"x": 10, "y": 80}
    return instance, fake, clock


def test_system_click_moves_then_presses_with_a_hold() -> None:
    instance, fake, clock = _fake_system()
    with patch.object(system_module, "time", clock):
        landed = instance.click(400, 300, width=120, height=40)
    kinds = [c[0] for c in fake.calls]
    assert kinds.count("move") > 10
    down = next(c for c in fake.calls if c[0] == "down")
    up = next(c for c in fake.calls if c[0] == "up")
    assert kinds.index("down") > kinds.index("move")
    assert 0.045 <= up[1] - down[1] <= 0.27
    assert landed == instance.viewport_coords(down[2], down[3])
    assert abs(landed[0] - 400) <= 48 and abs(landed[1] - 300) <= 18
    assert landed != (400, 300)


_LONG_SCROLL_NOTCHES = -3000
_SHORT_SCROLL_NOTCHES = -3
_CANCEL_AFTER_S = 0.3
_QUIET_CHECK_S = 0.3


def _scroll_count(fake: _FakePyAutoGUI) -> int:
    return sum(1 for call in fake.calls if call[0] == "scroll")


async def _start_then_cancel_long_scroll(instance: system_module.System) -> None:
    task = asyncio.ensure_future(
        input_actions._run_input(instance, instance.scroll, _LONG_SCROLL_NOTCHES),
    )
    await asyncio.sleep(_CANCEL_AFTER_S)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    raise AssertionError("a cancelled scroll must end with CancelledError")


def test_stop_input_ends_a_pause_at_once() -> None:
    instance, _, _ = _fake_system()
    instance.stop_input()
    try:
        instance._sleep(60.0)
    except system_module.InputCancelled:
        return
    raise AssertionError("a stopped pause must raise InputCancelled")


def test_cancelled_scroll_stops_its_thread_before_the_cancel_finishes() -> None:
    instance, fake, _ = _fake_system()

    async def scenario() -> tuple[int, int]:
        await _start_then_cancel_long_scroll(instance)
        sent = _scroll_count(fake)
        await asyncio.sleep(_QUIET_CHECK_S)
        return sent, _scroll_count(fake)

    sent_at_cancel, sent_later = asyncio.run(scenario())
    assert 0 < sent_at_cancel < abs(_LONG_SCROLL_NOTCHES)
    assert sent_later == sent_at_cancel, "no wheel input may follow a finished cancel"


def test_input_runs_again_after_a_cancelled_action() -> None:
    instance, fake, _ = _fake_system()

    async def scenario() -> int:
        await _start_then_cancel_long_scroll(instance)
        before = _scroll_count(fake)
        await input_actions._run_input(instance, instance.scroll, _SHORT_SCROLL_NOTCHES)
        return _scroll_count(fake) - before

    assert asyncio.run(scenario()) == abs(_SHORT_SCROLL_NOTCHES)


def test_send_key_instant_is_one_raw_press() -> None:
    for key, expected in (
        ("enter", ("enter",)),
        ("ctrl+shift+t", ("ctrl", "shift", "t")),
    ):
        instance, fake, clock = _fake_system()
        with patch.object(system_module, "time", clock):
            instance.send_key(key, instant=True)
        assert fake.calls == [("hotkey", 0.0, expected)]


def test_stalled_replay_pauses_instead_of_bursting() -> None:
    instance, fake, clock = _fake_system()
    stall_at_call = 10
    stall_s = 0.06
    original = fake._move

    def stalling_move(x: int, y: int) -> None:
        original(x, y)
        if len(fake.calls) == stall_at_call:
            clock.now += stall_s

    fake.platformModule._moveTo = stalling_move
    start = fake.position()
    path = human_mouse.plan_move(
        start, (1500.0, 900.0), random.Random(_SEED), instance.mouse_profile
    )
    with patch.object(system_module, "time", clock):
        instance._replay_path(path)
    posted = [c[1] for c in fake.calls]
    planned = [p[0] for p in path]
    for i in range(stall_at_call, len(posted) - 1):
        planned_gap = planned[i + 1] - planned[i]
        assert posted[i + 1] - posted[i] >= planned_gap - 1e-9, (i, planned_gap)
    # The rest of the plan moves back by the stall, minus the planned gap the
    # stall overlapped.
    stalled_gap = planned[stall_at_call] - planned[stall_at_call - 1]
    assert posted[-1] >= planned[-1] + stall_s - stalled_gap - 1e-9


def test_stall_inside_a_key_press_keeps_the_hold() -> None:
    instance, fake, clock = _fake_system()
    stall_s = 0.1
    original = fake.keyDown

    def stalling_key_down(key: str) -> None:
        clock.now += stall_s
        original(key)

    fake.keyDown = stalling_key_down
    with patch.object(system_module, "time", clock):
        instance.system_type("ok")
    down_at = {}
    holds = []
    for kind, at, key in fake.calls:
        if kind == "keydown":
            down_at[key] = at
            continue
        holds.append(at - down_at.pop(key))
    # The press reached the X server when the stalled call returned, so the
    # planned hold (at least 35 ms) still separates it from the release.
    assert len(holds) == 2
    assert min(holds) >= 0.035 - 1e-9, holds


def test_mouse_click_without_coordinates_does_not_travel() -> None:
    instance, fake, clock = _fake_system()
    with patch.object(system_module, "time", clock):
        instance.click()
    assert [c[0] for c in fake.calls if c[0] != "move"] == ["down", "up"]
    # At most the occasional 1-2 px slip while the button is down.
    for call in fake.calls:
        if call[0] == "move":
            assert abs(call[2] - 100) + abs(call[3] - 100) <= 2


def test_system_scroll_sends_single_spaced_notches() -> None:
    for amount in (-9, 1, 25):
        instance, fake, clock = _fake_system()
        with patch.object(system_module, "time", clock):
            instance.scroll(amount)
        ticks = [c for c in fake.calls if c[0] == "scroll"]
        assert len(ticks) == abs(amount)
        assert all(c[2] == (1 if amount > 0 else -1) for c in ticks)
        gaps = [b[1] - a[1] for a, b in zip(ticks, ticks[1:])]
        assert all(g >= human_scroll.MIN_NOTCH_GAP_S - 1e-9 for g in gaps)


def test_system_human_pause_stays_bounded_and_ends() -> None:
    instance, fake, clock = _fake_system()
    bounds = (300, 180, 700, 520)
    profile = dataclasses.replace(instance.mouse_profile, speed=2.0)
    with patch.object(system_module, "time", clock):
        result = instance.human_pause(
            30.0,
            bounds,
            park=(500.0, 350.0, 300.0, 220.0),
            drift_interval=4.0,
            drift_distance=35.0,
            profile=profile,
        )
    assert result["drifts"] >= 2
    assert result["parked"] is True
    assert result["elapsed"] >= 30.0
    assert result["elapsed"] < 31.0
    assert clock.now == result["elapsed"]
    assert bounds[0] <= result["landed_at"][0] <= bounds[2]
    assert bounds[1] <= result["landed_at"][1] <= bounds[3]
    moves = [call for call in fake.calls if call[0] == "move"]
    assert moves
    assert max(call[1] for call in moves) <= result["elapsed"]


def test_system_human_pause_without_drift_only_sleeps() -> None:
    instance, fake, clock = _fake_system()
    with patch.object(system_module, "time", clock):
        result = instance.human_pause(
            2.5,
            (10, 10, 1000, 700),
            drift_interval=None,
            drift_distance=0.0,
        )
    assert result == {
        "elapsed": 2.5,
        "drifts": 0,
        "parked": False,
        "landed_at": (90, 20),
    }
    assert fake.calls == []


def test_idle_drift_intervals_vary_across_sessions() -> None:
    intervals = []
    for seed in range(_IDLE_DRIFT_SCHEDULE_SAMPLES):
        starts = human_mouse.plan_idle_drift_times(
            _IDLE_DRIFT_TEST_DURATION_S,
            random.Random(seed),
            _IDLE_DRIFT_TEST_INTERVAL_MEDIAN_S,
        )
        intervals.append(starts[0])
        intervals.extend(later - earlier for earlier, later in zip(starts, starts[1:]))

    coefficient_of_variation = statistics.pstdev(intervals) / statistics.fmean(intervals)
    assert coefficient_of_variation >= _IDLE_DRIFT_MIN_POPULATION_CV


def test_system_type_replays_holds_and_unicode() -> None:
    instance, fake, clock = _fake_system()
    xdotool_calls: list[list[str]] = []

    def fake_run(args: list[str], **_: object) -> SimpleNamespace:
        xdotool_calls.append(args)
        return SimpleNamespace(returncode=0, stderr="")

    with (
        patch.object(system_module, "time", clock),
        patch.object(system_module.subprocess, "run", fake_run),
    ):
        instance.system_type("Hé!")
    keys = [(c[0], c[2]) for c in fake.calls if c[0] in ("keydown", "keyup")]
    assert ("keydown", "h") in keys and ("keyup", "h") in keys
    assert ("keydown", "1") in keys
    assert any(k[1] in human_keyboard.SHIFT_KEYS for k in keys)
    assert xdotool_calls == [
        ["xdotool", "keydown", "U00E9"],
        ["xdotool", "keyup", "U00E9"],
    ]


def test_xdotool_failure_raises_input_error() -> None:
    instance, _, clock = _fake_system()

    def failing_run(args: list[str], **_: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=1, stderr="no display")

    with (
        patch.object(system_module, "time", clock),
        patch.object(system_module.subprocess, "run", failing_run),
    ):
        try:
            instance.system_type("é")
        except system_module.InputError as error:
            assert "no display" in str(error)
        else:
            raise AssertionError("expected InputError")


def test_send_key_holds_and_releases_in_reverse() -> None:
    cases = [
        ("enter", [("keydown", "enter"), ("keyup", "enter")]),
        (
            "ctrl+shift+t",
            [
                ("keydown", "ctrl"),
                ("keydown", "shift"),
                ("keydown", "t"),
                ("keyup", "t"),
                ("keyup", "shift"),
                ("keyup", "ctrl"),
            ],
        ),
    ]
    for key, expected in cases:
        instance, fake, clock = _fake_system()
        with patch.object(system_module, "time", clock):
            instance.send_key(key)
        assert [(c[0], c[2]) for c in fake.calls] == expected
        last_down = max(i for i, c in enumerate(fake.calls) if c[0] == "keydown")
        hold = fake.calls[last_down + 1][1] - fake.calls[last_down][1]
        assert hold >= 0.05


# ---------------------------------------------------------------- actions


class _FakeGuard:
    """Typo guard: refuses with reason, or allows and checks the typed value."""

    def __init__(self, reason: str | None = None, value_matches: bool = True) -> None:
        self.reason = reason
        self.value_matches = value_matches
        self.disposed = False

    @property
    def is_allowed(self) -> bool:
        return self.reason is None

    async def verify(self, text: str) -> None:
        if not self.value_matches:
            raise input_actions.InputActionError(
                "typed value does not match the requested text after typo corrections"
            )

    async def dispose(self) -> None:
        self.disposed = True


class _FakeSurface(Surface):
    """Surface with a fixed origin offset, size and optional typo guard."""

    def __init__(
        self,
        guard: _FakeGuard | None = None,
        offset: dict | None = None,
        viewport: tuple[int, int] = _SCREEN,
        scroll_positions: list[float] | None = None,
    ) -> None:
        self.guard = guard
        self.offset = offset
        self.viewport = viewport
        self.scroll_positions = scroll_positions

    async def refresh_offset(self, system: object) -> None:
        if self.offset is not None:
            system.window_offset = dict(self.offset)

    async def size(self, system: object) -> dict[str, int]:
        return {"w": self.viewport[0], "h": self.viewport[1]}

    async def scroll_y(self) -> float | None:
        if not self.scroll_positions:
            return None
        if len(self.scroll_positions) > 1:
            return self.scroll_positions.pop(0)
        return self.scroll_positions[0]

    async def typing_guard(self, text: str) -> _FakeGuard | None:
        return self.guard


class _RecordingSystem:
    def __init__(self) -> None:
        self.typed: list[tuple] = []
        self.rng = random.Random(_SEED)
        self.typing_profile = human_keyboard.TypingProfile(0.16, 0.57, 0.1, 0.7)
        self.mouse_profile = human_mouse.MouseProfile(1.0, 0.1)

    def system_type(
        self,
        text: str,
        interval: float | None,
        typo_rate: float,
        profile: human_keyboard.TypingProfile | None = None,
    ) -> None:
        self.typed.append((text, interval, typo_rate, profile))


def _run_type(cmd: dict, guard: _FakeGuard | None, system: object) -> dict:
    return asyncio.run(input_actions.system_type(cmd, _FakeSurface(guard), system))


def test_system_type_action_applies_typos_only_where_safe() -> None:
    recording = _RecordingSystem()
    handle = _FakeGuard()
    result = _run_type({"text": "hello", "typos": True}, handle, recording)
    assert result == {"typed_len": 5, "typos": True}
    assert recording.typed[-1] == (
        "hello",
        None,
        human_keyboard.DEFAULT_TYPO_RATE,
        None,
    )
    assert handle.disposed

    handle = _FakeGuard("field_type")
    result = _run_type({"text": "hello", "typos": True}, handle, recording)
    assert result == {
        "typed_len": 5,
        "typos": False,
        "typos_disabled_reason": "field_type",
    }
    assert recording.typed[-1][2] == 0.0
    assert handle.disposed

    result = _run_type({"text": "hello", "typos": True}, None, recording)
    assert result == {"typed_len": 5, "typos": True}
    assert recording.typed[-1][2] == human_keyboard.DEFAULT_TYPO_RATE

    result = _run_type({"text": "hello", "interval": "0.2"}, None, recording)
    assert result == {"typed_len": 5, "typos": False}
    text, interval, typo_rate, profile = recording.typed[-1]
    assert (text, interval, typo_rate) == ("hello", None, 0.0)
    assert profile.median_gap_s == 0.2


def test_system_type_action_reports_a_wrong_final_value() -> None:
    handle = _FakeGuard(value_matches=False)
    try:
        _run_type({"text": "hello", "typos": True}, handle, _RecordingSystem())
    except input_actions.InputActionError as error:
        assert "does not match" in str(error)
    else:
        raise AssertionError("expected a value mismatch error")
    assert handle.disposed


def test_action_parameter_validation() -> None:
    recording = _RecordingSystem()
    cases = [
        (input_actions.mouse_move, {"x": 1}, "y is required"),
        (input_actions.mouse_move, {"x": "a", "y": 2}, "x must be a number"),
        (input_actions.mouse_move, {"x": True, "y": 2}, "x must be a number"),
        (
            input_actions.mouse_move,
            {"x": 1, "y": 2, "w": 0},
            "w must be greater than 0",
        ),
        (input_actions.system_click, {}, "x is required"),
        (input_actions.mouse_click, {"x": 5}, "x and y must be given together"),
        (input_actions.scroll, {"amount": 0}, "amount must be a non-zero integer"),
        (input_actions.scroll, {"amount": 1.5}, "amount must be an integer"),
        (input_actions.system_type, {"text": ""}, "No text"),
        (
            input_actions.system_type,
            {"text": "a", "typos": "yes"},
            "typos must be true or false",
        ),
        (
            input_actions.system_type,
            {"text": "a", "interval": -1},
            "interval must be greater than 0",
        ),
        (input_actions.send_key, {}, "No key"),
        (
            input_actions.scroll_to_bottom_humanized,
            {"min_clicks": 7, "max_clicks": 3},
            "min_clicks must not exceed max_clicks",
        ),
        (
            input_actions.scroll_to_bottom_humanized,
            {"max_clicks": 51},
            "max_clicks must be an integer from 1 to 50",
        ),
        (
            input_actions.scroll_to_bottom_humanized,
            {"return_to_top": "no"},
            "return_to_top must be true or false",
        ),
    ]
    for handler, cmd, message in cases:
        try:
            asyncio.run(handler(cmd, _FakeSurface(), recording))
        except input_actions.InputActionError as error:
            assert str(error) == message, (cmd, str(error))
            continue
        raise AssertionError(f"{handler.__name__} accepted {cmd}")


def test_mouse_overrides_change_the_motion() -> None:
    base = human_mouse.MouseProfile(1.0, 0.1)

    def median_duration(profile: human_mouse.MouseProfile) -> float:
        rng = random.Random(_SEED)
        return statistics.median(
            human_mouse.plan_move((0, 0), (900, 300), rng, profile)[-1][0] for _ in range(300)
        )

    def median_straightness(profile: human_mouse.MouseProfile) -> float:
        rng = random.Random(_SEED)
        values = []
        for _ in range(300):
            path = human_mouse.plan_move((0, 0), (900, 300), rng, profile)
            features = stroke_features([(0.0, 0, 0), *path])
            values.append(features["straightness"])
        return statistics.median(values)

    fast = dataclasses.replace(base, speed=2.0)
    assert median_duration(fast) < median_duration(base) * 0.6
    straight = dataclasses.replace(base, curvature=0.0, tremor_px=0.0)
    curvy = dataclasses.replace(base, curvature=3.0)
    assert median_straightness(curvy) < median_straightness(base) < median_straightness(straight)

    rng = random.Random(_SEED)
    slow_press = dataclasses.replace(base, hold_median_s=0.6, press_median_s=1.5)
    plans = [human_mouse.plan_click(rng, slow_press) for _ in range(500)]
    assert 0.45 <= statistics.median(p.hold_s for p in plans) <= 0.75
    assert 1.1 <= statistics.median(p.pre_press_s for p in plans) <= 1.9


def test_typing_overrides_change_holds_and_rollover() -> None:
    rng = random.Random(_SEED)
    base = human_keyboard.TypingProfile(0.096, 0.48, 0.1, 1.0)
    long_holds = dataclasses.replace(base, hold_median_s=0.3)
    _, holds, _ = _letter_timing(long_holds, rng)
    assert 0.24 <= statistics.median(holds) <= 0.36
    no_rollover = dataclasses.replace(base, rollover_keep_p=0.0)
    _, _, overlap = _letter_timing(no_rollover, rng)
    _, _, default_overlap = _letter_timing(base, rng)
    assert overlap < default_overlap / 3


def test_scroll_notch_gap_override() -> None:
    rng = random.Random(_SEED)
    gaps = [g for _ in range(200) for g in human_scroll.plan_gesture(6, rng, 0.5)[1:]]
    assert 0.4 <= statistics.median(gaps) <= 0.6
    assert min(gaps) >= 0.25


class _OverrideSystem:
    """Records the profile and options each pointer, wheel and key call gets."""

    def __init__(self) -> None:
        self.mouse_profile = human_mouse.MouseProfile(1.2, 0.1)
        self.typing_profile = human_keyboard.TypingProfile(0.16, 0.57, 0.1, 0.7)
        self.rng = random.Random(_SEED)
        self.window_offset = {"x": 0, "y": 0}
        self.calls: list[tuple] = []

    def move_mouse(self, *args: object) -> tuple[int, int]:
        self.calls.append(("move", *args))
        return (1, 1)

    def click(self, *args: object) -> tuple[int, int]:
        self.calls.append(("click", *args))
        return (1, 1)

    def scroll(self, *args: object) -> None:
        self.calls.append(("scroll", *args))

    def send_key(self, *args: object) -> None:
        self.calls.append(("key", *args))

    def system_type(self, *args: object) -> None:
        self.calls.append(("type", *args))

    def pointer_position(self) -> tuple[int, int]:
        return (400, 300)

    def human_pause(self, *args: object) -> dict:
        self.calls.append(("pause", *args))
        return {
            "elapsed": float(args[0]),
            "drifts": 1,
            "parked": args[2] is not None,
            "landed_at": (410, 305),
        }


def test_actions_pass_overrides_through() -> None:
    fake = _OverrideSystem()
    asyncio.run(
        input_actions.system_click(
            {
                "x": 5,
                "y": 5,
                "speed": 2,
                "curvature": 0.5,
                "tremor": 0,
                "click_hold": 0.3,
                "click_delay": 0.8,
            },
            _FakeSurface(),
            fake,
        )
    )
    profile = fake.calls[-1][-1]
    assert profile == human_mouse.MouseProfile(2.4, 0.3, 0.5, 0.0, 0.8)

    asyncio.run(input_actions.mouse_move({"x": 5, "y": 5}, _FakeSurface(), fake))
    assert fake.calls[-1][-1] is None

    asyncio.run(input_actions.scroll({"amount": -4, "notch_gap": 0.2}, _FakeSurface(), fake))
    assert fake.calls[-1] == ("scroll", -4, None, None, 0.2)

    asyncio.run(input_actions.send_key({"key": "tab", "key_hold": 0.4}, None, fake))
    assert fake.calls[-1] == ("key", "tab", 0.4, False)

    asyncio.run(input_actions.send_key({"key": "ctrl+a", "instant": True}, None, fake))
    assert fake.calls[-1] == ("key", "ctrl+a", None, True)

    asyncio.run(
        input_actions.system_type(
            {"text": "hi", "interval": 0.3, "key_hold": 0.2, "rollover": 0.1},
            _FakeSurface(),
            fake,
        )
    )
    _, text, interval, typo_rate, typing = fake.calls[-1]
    assert (text, interval, typo_rate) == ("hi", None, 0.0)
    assert typing.median_gap_s == 0.3
    assert typing.hold_median_s == 0.2
    assert typing.rollover_keep_p == 0.1

    handle = _FakeGuard()
    asyncio.run(
        input_actions.system_type({"text": "hi", "typo_rate": 0.1}, _FakeSurface(handle), fake)
    )
    assert fake.calls[-1][3] == 0.1

    result = asyncio.run(
        input_actions.human_pause(
            {
                "duration": 8,
                "x": 600,
                "y": 400,
                "w": 300,
                "h": 200,
                "drift_interval": 4,
                "drift_distance": 25,
                "speed": 1.5,
                "curvature": 0.5,
                "tremor": 0.1,
            },
            _FakeSurface(viewport=(1200, 800)),
            fake,
        )
    )
    call = fake.calls[-1]
    assert call[:3] == ("pause", 8.0, (450, 300, 750, 500))
    assert call[3] == (600.0, 400.0, 300.0, 200.0)
    assert call[4:6] == (4.0, 25.0)
    pause_profile = call[6]
    assert math.isclose(pause_profile.speed, 1.8)
    assert pause_profile.hold_median_s == 0.1
    assert pause_profile.curvature == 0.5
    assert pause_profile.tremor_px == 0.1
    assert result == {
        "duration": 8.0,
        "elapsed": 8.0,
        "drifts": 1,
        "parked": True,
        "landed_at": {"x": 410, "y": 305},
    }


def test_override_validation() -> None:
    fake = _OverrideSystem()
    cases = [
        (
            input_actions.system_click,
            {"x": 1, "y": 1, "speed": 0},
            "speed must be between 0.1 and 10.0",
        ),
        (
            input_actions.mouse_move,
            {"x": 1, "y": 1, "curvature": 9},
            "curvature must be between 0.0 and 5.0",
        ),
        (
            input_actions.mouse_click,
            {"tremor": -1},
            "tremor must be between 0.0 and 5.0",
        ),
        (
            input_actions.mouse_click,
            {"click_hold": 0},
            "click_hold must be between 0.01 and 5.0",
        ),
        (
            input_actions.mouse_click,
            {"click_delay": 11},
            "click_delay must be between 0.0 and 10.0",
        ),
        (
            input_actions.scroll,
            {"notch_gap": 0.001},
            "notch_gap must be between 0.015 and 5.0",
        ),
        (
            input_actions.send_key,
            {"key": "a", "key_hold": 3},
            "key_hold must be between 0.01 and 2.0",
        ),
        (
            input_actions.send_key,
            {"key": "a", "instant": True, "key_hold": 0.1},
            "key_hold cannot be used with instant",
        ),
        (
            input_actions.send_key,
            {"key": "a", "instant": "yes"},
            "instant must be true or false",
        ),
        (
            input_actions.system_type,
            {"text": "a", "rollover": 2},
            "rollover must be between 0.0 and 1.0",
        ),
        (
            input_actions.system_type,
            {"text": "a", "typo_rate": 0.5},
            "typo_rate must be between 0.0 and 0.2",
        ),
        (
            input_actions.system_type,
            {"text": "a", "typo_rate": 0.1, "typos": False},
            "typo_rate needs typos to be true",
        ),
        (
            input_actions.scroll_to_bottom_humanized,
            {"scroll_back": 1.5},
            "scroll_back must be between 0.0 and 1.0",
        ),
        (
            input_actions.scroll_to_bottom_humanized,
            {"drift": -0.1},
            "drift must be between 0.0 and 1.0",
        ),
        (
            input_actions.human_pause,
            {"duration": 301},
            "duration must be between 0.1 and 300.0",
        ),
        (
            input_actions.human_pause,
            {"drift_interval": 0.5},
            "drift_interval must be between 1.0 and 120.0",
        ),
        (
            input_actions.human_pause,
            {"drift_distance": 501},
            "drift_distance must be between 0.0 and 500.0",
        ),
        (
            input_actions.human_pause,
            {"drift": 1},
            "drift must be true or false",
        ),
        (
            input_actions.human_pause,
            {"x": 10},
            "x and y must be given together",
        ),
        (
            input_actions.human_pause,
            {"w": 100},
            "w and h require x and y",
        ),
    ]
    for handler, cmd, message in cases:
        try:
            asyncio.run(handler(cmd, _FakeSurface(), fake))
        except input_actions.InputActionError as error:
            assert str(error) == message, (cmd, str(error))
            continue
        raise AssertionError(f"{handler.__name__} accepted {cmd}")


def test_click_at_zero_coordinates_moves_there() -> None:
    calls: list[tuple] = []

    class ClickSystem:
        window_offset = {"x": 0, "y": 0}

        def click(self, *args: object) -> tuple[int, int]:
            calls.append(args)
            return (1, 1)

    result = asyncio.run(
        input_actions.mouse_click({"x": 0, "y": "0"}, _FakeSurface(), ClickSystem())
    )
    assert calls[0][:2] == (0.0, 0.0)
    assert result == {"clicked_at": {"x": 0, "y": "0"}, "landed_at": {"x": 1, "y": 1}}


def test_pointer_actions_remeasure_the_window_offset() -> None:
    moved = {"x": 0, "y": 0}

    class OffsetSystem(_OverrideSystem):
        def click(self, *args: object) -> tuple[int, int]:
            self.calls.append(("click", dict(self.window_offset)))
            return (1, 1)

        def move_mouse(self, *args: object) -> tuple[int, int]:
            self.calls.append(("move", dict(self.window_offset)))
            return (1, 1)

        def scroll(self, *args: object) -> None:
            self.calls.append(("scroll", dict(self.window_offset)))

    cases = [
        (input_actions.system_click, {"x": 5, "y": 5}),
        (input_actions.mouse_click, {}),
        (input_actions.mouse_move, {"x": 5, "y": 5}),
        (input_actions.scroll, {"amount": -2, "x": 5, "y": 5}),
    ]
    for handler, cmd in cases:
        fake = OffsetSystem()
        fake.window_offset = {"x": 0, "y": 80}
        asyncio.run(handler(cmd, _FakeSurface(offset=moved), fake))
        assert fake.calls[-1][1] == moved, (handler.__name__, fake.calls)


def test_screen_surface_keeps_the_offset_and_reports_the_screen() -> None:
    fake = _OverrideSystem()
    fake.window_offset = {"x": 12, "y": 90}
    asyncio.run(input_actions.system_click({"x": 5, "y": 5}, Surface(), fake))
    assert fake.window_offset == {"x": 12, "y": 90}

    class ScreenSystem:
        def get_resolution(self) -> dict:
            return {"width": 800, "height": 600}

    assert asyncio.run(Surface().size(ScreenSystem())) == {"w": 800, "h": 600}
    assert asyncio.run(Surface().scroll_y()) is None
    assert asyncio.run(Surface().typing_guard("x")) is None


def test_scroll_to_bottom_needs_a_scroll_position() -> None:
    try:
        asyncio.run(input_actions.scroll_to_bottom_humanized({}, Surface(), _OverrideSystem()))
    except input_actions.InputActionError as error:
        assert "scroll position" in str(error)
    else:
        raise AssertionError("expected a scroll position error")
    assert "scroll_to_bottom_humanized" not in input_actions.ACTIONS
    assert "scroll_to_bottom_humanized" in input_actions.SCROLL_POSITION_ACTIONS


def _run_paste(cmd: dict, fake: object) -> tuple[dict, list, list]:
    events: list[tuple] = []
    sleeps: list[float] = []

    async def set_clipboard(text: str) -> None:
        events.append(("clipboard", text))

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        events.append(("sleep", seconds))

    original_send_key = fake.send_key

    def send_key(*args: object) -> None:
        events.append(("key", *args))
        original_send_key(*args)

    fake.send_key = send_key
    with patch.object(input_actions.asyncio, "sleep", fake_sleep):
        result = asyncio.run(input_actions.paste_text(cmd, _FakeSurface(), fake, set_clipboard))
    return result, events, sleeps


def test_paste_text_sets_the_clipboard_then_pastes_with_human_gaps() -> None:
    result, events, sleeps = _run_paste({"text": "hello there"}, _OverrideSystem())
    assert result == {"pasted_len": 11, "replaced": True}
    kinds = [e[0] if e[0] != "key" else e[1] for e in events]
    assert kinds == ["clipboard", "ctrl+a", "sleep", "backspace", "sleep", "ctrl+v"], kinds
    # Every key goes through human send_key timing: no key_hold, never instant.
    assert all(len(e) == 2 for e in events if e[0] == "key"), events
    lo, hi = input_actions._PASTE_GAP_RANGE_S
    assert all(lo <= gap <= hi for gap in sleeps), sleeps

    gaps = []
    for seed in range(30):
        fake = _OverrideSystem()
        fake.rng = random.Random(seed)
        _, _, sleeps = _run_paste({"text": "x"}, fake)
        gaps.extend(sleeps)
    assert statistics.pstdev(gaps) > 0.02, "paste gaps must vary like a person's"


def test_paste_text_clicks_first_and_can_paste_at_the_caret() -> None:
    fake = _OverrideSystem()
    result, events, sleeps = _run_paste({"text": "abc", "x": 50, "y": 60, "w": 200}, fake)
    assert fake.calls[0][0] == "click" and fake.calls[0][1:3] == (50.0, 60.0)
    assert result["clicked_at"] == {"x": 50, "y": 60}
    keys = [e[1] for e in events if e[0] == "key"]
    assert keys == ["ctrl+a", "backspace", "ctrl+v"]
    lo, hi = input_actions._PASTE_REACH_RANGE_S
    assert lo <= sleeps[0] <= hi, "a pause for the hand to reach the keyboard"

    result, events, _ = _run_paste({"text": "abc", "replace": False}, _OverrideSystem())
    assert result == {"pasted_len": 3, "replaced": False}
    assert [e[1] for e in events if e[0] == "key"] == ["ctrl+v"]

    for cmd, message in (
        ({"text": ""}, "No text"),
        ({"text": "a", "x": 5}, "x and y must be given together"),
        ({"text": "a", "replace": "yes"}, "replace must be true or false"),
    ):
        try:
            _run_paste(cmd, _OverrideSystem())
        except input_actions.InputActionError as error:
            assert str(error) == message, (cmd, str(error))
        else:
            raise AssertionError(f"accepted {cmd}")


def main_test() -> None:
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        test()
    print(json.dumps({"result": "human input tests passed", "tests": len(tests)}))


if __name__ == "__main__":
    main_test()
