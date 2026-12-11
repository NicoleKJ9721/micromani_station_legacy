# 阅读导航 04｜后端业务与采集
# 职责：PICO-4 微纳遥操作实时除颤滤波器、软死区与二阶速度/加速度限幅器（零外部依赖）。
# 先看：SUPPORTED_FILTER_METHODS → OneEuroFilter → SlewRateLimiter → create_filter。
# 全局阅读顺序与关联文件：docs/CODE_READING_GUIDE.md；逐文件目录：docs/SOURCE_INDEX.md。

"""可配置实时手部除颤滤波与二阶速度/加速度限幅器（移植自 micro_station_isaac micromani_teleop.filters）。"""
from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable, Mapping, Sequence

SUPPORTED_FILTER_METHODS = (
    "none",
    "ema",
    "one_euro",
    "butterworth_lowpass",
    "biquad_notch_lowpass",
    "moving_average",
    "kalman_cv",
)


def _alpha_from_cutoff(cutoff_hz: float, dt: float) -> float:
    if cutoff_hz <= 0.0 or dt <= 0.0:
        return 1.0
    tau = 1.0 / (2.0 * math.pi * cutoff_hz)
    return 1.0 / (1.0 + tau / dt)


def _as_vec(values: Iterable[float], dim: int) -> list[float]:
    vec = [float(v) for v in values]
    if len(vec) != dim or not all(math.isfinite(v) for v in vec):
        raise ValueError(f"expected {dim} finite floats, got {len(vec)}")
    return vec


class BaseVectorFilter:
    """多通道实时向量滤波器公共接口。"""

    def __init__(self, dim: int):
        if dim <= 0:
            raise ValueError("filter dimension must be positive")
        self.dim = int(dim)
        self._initialized = False

    def reset(self, initial: Sequence[float] | None = None) -> None:
        self._initialized = False
        if initial is not None:
            self._init_state(_as_vec(initial, self.dim))

    def _init_state(self, x: list[float]) -> None:
        self._initialized = True

    def update(self, values: Sequence[float], dt: float) -> list[float]:
        raise NotImplementedError


class PassThroughFilter(BaseVectorFilter):
    def update(self, values: Sequence[float], dt: float) -> list[float]:
        x = _as_vec(values, self.dim)
        self._initialized = True
        return x


class EMAFilter(BaseVectorFilter):
    """一阶指数移动平均滤波器（按 cutoff_hz 或固定 alpha 配置）。"""

    def __init__(self, dim: int, cutoff_hz: float = 2.5, alpha: float | None = None):
        super().__init__(dim)
        if alpha is not None and not (0.0 < float(alpha) <= 1.0):
            raise ValueError("EMA alpha must be in (0, 1]")
        if cutoff_hz <= 0.0:
            raise ValueError("EMA cutoff_hz must be positive")
        self.cutoff_hz = float(cutoff_hz)
        self.alpha = None if alpha is None else float(alpha)
        self._y: list[float] = [0.0] * self.dim

    def _init_state(self, x: list[float]) -> None:
        self._y = list(x)
        self._initialized = True

    def update(self, values: Sequence[float], dt: float) -> list[float]:
        x = _as_vec(values, self.dim)
        if not self._initialized:
            self._init_state(x)
            return list(self._y)
        a = self.alpha if self.alpha is not None else _alpha_from_cutoff(self.cutoff_hz, max(dt, 1e-6))
        self._y = [y + a * (xi - y) for y, xi in zip(self._y, x)]
        return list(self._y)


class OneEuroFilter(BaseVectorFilter):
    """自适应 One-Euro 滤波器（静止强抑颤、移动低延迟）。"""

    def __init__(
        self,
        dim: int,
        min_cutoff_hz: float | Sequence[float] = 0.8,
        beta: float | Sequence[float] = 0.35,
        d_cutoff_hz: float = 1.5,
    ):
        super().__init__(dim)
        self.min_cutoff = self._expand(min_cutoff_hz, "min_cutoff_hz")
        self.beta = self._expand(beta, "beta", allow_zero=True)
        if d_cutoff_hz <= 0.0:
            raise ValueError("d_cutoff_hz must be positive")
        self.d_cutoff_hz = float(d_cutoff_hz)
        self._x_prev: list[float] = [0.0] * self.dim
        self._dx_prev: list[float] = [0.0] * self.dim

    def _expand(self, value: float | Sequence[float], name: str, allow_zero: bool = False) -> list[float]:
        if isinstance(value, (list, tuple)):
            vals = [float(v) for v in value]
            if len(vals) != self.dim:
                raise ValueError(f"{name} length {len(vals)} != dim {self.dim}")
        else:
            vals = [float(value)] * self.dim
        for v in vals:
            if not math.isfinite(v) or (v < 0.0 if allow_zero else v <= 0.0):
                raise ValueError(f"invalid {name} value: {v}")
        return vals

    def _init_state(self, x: list[float]) -> None:
        self._x_prev = list(x)
        self._dx_prev = [0.0] * self.dim
        self._initialized = True

    def update(self, values: Sequence[float], dt: float) -> list[float]:
        x = _as_vec(values, self.dim)
        if not self._initialized:
            self._init_state(x)
            return list(self._x_prev)
        dt = max(float(dt), 1e-6)
        a_d = _alpha_from_cutoff(self.d_cutoff_hz, dt)
        out = []
        for i in range(self.dim):
            dx = (x[i] - self._x_prev[i]) / dt
            dx_hat = self._dx_prev[i] + a_d * (dx - self._dx_prev[i])
            cutoff = self.min_cutoff[i] + self.beta[i] * abs(dx_hat)
            a_x = _alpha_from_cutoff(cutoff, dt)
            x_hat = self._x_prev[i] + a_x * (x[i] - self._x_prev[i])
            self._dx_prev[i] = dx_hat
            self._x_prev[i] = x_hat
            out.append(x_hat)
        return out


class _BiquadSection:
    """Direct Form II Transposed 二阶 IIR biquad 节。"""

    def __init__(self, dim: int):
        self.dim = dim
        self._z1 = [0.0] * dim
        self._z2 = [0.0] * dim
        self._initialized = False

    def reset(self, initial: list[float] | None = None, coeffs: tuple[float, float, float, float, float] | None = None):
        self._initialized = False
        self._z1 = [0.0] * self.dim
        self._z2 = [0.0] * self.dim
        if initial is not None and coeffs is not None:
            self._init_steady_state(initial, coeffs)

    def _init_steady_state(self, x: list[float], coeffs: tuple[float, float, float, float, float]):
        b0, _b1, b2, _a1, a2 = coeffs
        self._z1 = [(1.0 - b0) * xi for xi in x]
        self._z2 = [(b2 - a2) * xi for xi in x]
        self._initialized = True

    def step(self, x: list[float], coeffs: tuple[float, float, float, float, float]) -> list[float]:
        b0, b1, b2, a1, a2 = coeffs
        if not self._initialized:
            self._init_steady_state(x, coeffs)
            return list(x)
        out = []
        for i, xi in enumerate(x):
            yi = b0 * xi + self._z1[i]
            self._z1[i] = b1 * xi - a1 * yi + self._z2[i]
            self._z2[i] = b2 * xi - a2 * yi
            out.append(yi)
        return out


def _butterworth_lp2_coeffs(cutoff_hz: float, fs: float) -> tuple[float, float, float, float, float]:
    fc = min(max(cutoff_hz, 1e-3), 0.45 * fs)
    k = math.tan(math.pi * fc / fs)
    k2 = k * k
    norm = 1.0 / (1.0 + math.sqrt(2.0) * k + k2)
    b0 = k2 * norm
    b1 = 2.0 * b0
    b2 = b0
    a1 = 2.0 * (k2 - 1.0) * norm
    a2 = (1.0 - math.sqrt(2.0) * k + k2) * norm
    return b0, b1, b2, a1, a2


def _biquad_notch_coeffs(notch_hz: float, q: float, fs: float) -> tuple[float, float, float, float, float]:
    f0 = min(max(notch_hz, 1e-3), 0.45 * fs)
    w0 = 2.0 * math.pi * f0 / fs
    cw = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(q, 0.1))
    a0 = 1.0 + alpha
    b0 = 1.0 / a0
    b1 = (-2.0 * cw) / a0
    b2 = 1.0 / a0
    a1 = (-2.0 * cw) / a0
    a2 = (1.0 - alpha) / a0
    return b0, b1, b2, a1, a2


class ButterworthLowpassFilter(BaseVectorFilter):
    """二阶数字 Butterworth 低通滤波器。"""

    def __init__(self, dim: int, cutoff_hz: float = 3.0):
        super().__init__(dim)
        if cutoff_hz <= 0.0:
            raise ValueError("cutoff_hz must be positive")
        self.cutoff_hz = float(cutoff_hz)
        self._biquad = _BiquadSection(dim)

    def reset(self, initial: Sequence[float] | None = None) -> None:
        super().reset(initial)
        self._biquad.reset()

    def update(self, values: Sequence[float], dt: float) -> list[float]:
        x = _as_vec(values, self.dim)
        fs = 1.0 / max(float(dt), 1e-6)
        coeffs = _butterworth_lp2_coeffs(self.cutoff_hz, fs)
        self._initialized = True
        return self._biquad.step(x, coeffs)


class BiquadNotchLowpassFilter(BaseVectorFilter):
    """级联二阶陷波（8–12 Hz 生理手颤）+ 二阶 Butterworth 低通滤波器。"""

    def __init__(self, dim: int, lowpass_cutoff_hz: float = 3.5, notch_freq_hz: float = 10.0, notch_q: float = 2.0):
        super().__init__(dim)
        if lowpass_cutoff_hz <= 0.0 or notch_freq_hz <= 0.0 or notch_q <= 0.0:
            raise ValueError("notch/lowpass parameters must be positive")
        self.lowpass_cutoff_hz = float(lowpass_cutoff_hz)
        self.notch_freq_hz = float(notch_freq_hz)
        self.notch_q = float(notch_q)
        self._notch = _BiquadSection(dim)
        self._lp = _BiquadSection(dim)

    def reset(self, initial: Sequence[float] | None = None) -> None:
        super().reset(initial)
        self._notch.reset()
        self._lp.reset()

    def update(self, values: Sequence[float], dt: float) -> list[float]:
        x = _as_vec(values, self.dim)
        fs = 1.0 / max(float(dt), 1e-6)
        if self.notch_freq_hz < 0.45 * fs:
            x = self._notch.step(x, _biquad_notch_coeffs(self.notch_freq_hz, self.notch_q, fs))
        out = self._lp.step(x, _butterworth_lp2_coeffs(self.lowpass_cutoff_hz, fs))
        self._initialized = True
        return out


class MovingAverageFilter(BaseVectorFilter):
    """滑动窗口 FIR 移动平均（等权或线性加权）。"""

    def __init__(self, dim: int, window_size: int = 7, weighted: bool = True):
        super().__init__(dim)
        if int(window_size) < 1:
            raise ValueError("window_size must be >= 1")
        self.window_size = int(window_size)
        self.weighted = bool(weighted)
        self._buf: deque[list[float]] = deque(maxlen=self.window_size)

    def reset(self, initial: Sequence[float] | None = None) -> None:
        super().reset(initial)
        self._buf.clear()
        if initial is not None:
            x = _as_vec(initial, self.dim)
            for _ in range(self.window_size):
                self._buf.append(list(x))
            self._initialized = True

    def update(self, values: Sequence[float], dt: float) -> list[float]:
        x = _as_vec(values, self.dim)
        if not self._initialized:
            self.reset(x)
            return list(x)
        self._buf.append(x)
        n = len(self._buf)
        weights = [float(i + 1) for i in range(n)] if self.weighted else [1.0] * n
        wsum = sum(weights)
        return [
            sum(sample[ch] * w for sample, w in zip(self._buf, weights)) / wsum
            for ch in range(self.dim)
        ]


class ConstantVelocityKalmanFilter(BaseVectorFilter):
    """逐通道二态 [位置, 速度] 线性卡尔曼滤波器。"""

    def __init__(self, dim: int, process_noise: float = 0.02, measurement_noise: float = 0.002):
        super().__init__(dim)
        if process_noise <= 0.0 or measurement_noise <= 0.0:
            raise ValueError("Kalman noise parameters must be positive")
        self.q_var = float(process_noise)
        self.r_var = float(measurement_noise)
        self._pos = [0.0] * dim
        self._vel = [0.0] * dim
        self._p00 = [1.0] * dim
        self._p01 = [0.0] * dim
        self._p11 = [1.0] * dim

    def _init_state(self, x: list[float]) -> None:
        self._pos = list(x)
        self._vel = [0.0] * self.dim
        self._p00 = [self.r_var] * self.dim
        self._p01 = [0.0] * self.dim
        self._p11 = [1.0] * self.dim
        self._initialized = True

    def update(self, values: Sequence[float], dt: float) -> list[float]:
        x = _as_vec(values, self.dim)
        if not self._initialized:
            self._init_state(x)
            return list(self._pos)
        dt = max(float(dt), 1e-6)
        dt2 = dt * dt
        dt3 = dt2 * dt
        dt4 = dt2 * dt2
        q00 = 0.25 * dt4 * self.q_var
        q01 = 0.5 * dt3 * self.q_var
        q11 = dt2 * self.q_var
        out = []
        for i in range(self.dim):
            pos = self._pos[i] + dt * self._vel[i]
            vel = self._vel[i]
            p00 = self._p00[i] + 2.0 * dt * self._p01[i] + dt2 * self._p11[i] + q00
            p01 = self._p01[i] + dt * self._p11[i] + q01
            p11 = self._p11[i] + q11
            s = p00 + self.r_var
            k0 = p00 / s
            k1 = p01 / s
            innov = x[i] - pos
            self._pos[i] = pos + k0 * innov
            self._vel[i] = vel + k1 * innov
            self._p00[i] = (1.0 - k0) * p00
            self._p01[i] = (1.0 - k0) * p01
            self._p11[i] = p11 - k1 * p01
            out.append(self._pos[i])
        return out


def apply_deadzone(values: Sequence[float], thresholds: float | Sequence[float]) -> list[float]:
    """连续软死区：[-thr, +thr] 内输出 0，外部线性斜坡避免边界跳变。"""
    if isinstance(thresholds, (list, tuple)):
        thrs = [max(0.0, float(t)) for t in thresholds]
    else:
        thrs = [max(0.0, float(thresholds))] * len(values)
    out = []
    for v, t in zip(values, thrs):
        v = float(v)
        if abs(v) <= t:
            out.append(0.0)
        else:
            out.append(math.copysign(abs(v) - t, v))
    return out


class SlewRateLimiter:
    """逐通道一阶（速度）或二阶（速度 + 加速度）无超调在线限幅器。"""

    def __init__(
        self,
        max_rates: Sequence[float],
        max_accels: Sequence[float] | None = None,
    ):
        self.max_rates = [float(r) for r in max_rates]
        self.max_accels = None if max_accels is None else [float(a) for a in max_accels]
        if self.max_accels is not None and len(self.max_accels) != len(self.max_rates):
            raise ValueError("max_accels length must match max_rates length")
        self._last: list[float] | None = None
        self._vel: list[float] = [0.0] * len(self.max_rates)

    def reset(
        self,
        initial: Sequence[float] | None = None,
        velocity: Sequence[float] | None = None,
    ) -> None:
        self._last = None if initial is None else [float(v) for v in initial]
        if velocity is not None:
            self._vel = [float(v) for v in velocity]
        else:
            self._vel = [0.0] * len(self.max_rates)

    @property
    def velocity(self) -> list[float]:
        return list(self._vel)

    def update(self, target: Sequence[float], dt: float) -> list[float]:
        tgt = [float(v) for v in target]
        if self._last is None or dt <= 0.0:
            self._last = list(tgt)
            self._vel = [0.0] * len(tgt)
            return list(self._last)

        dt = float(dt)
        if self.max_accels is None:
            out = []
            new_vel = []
            for prev, cur, vmax in zip(self._last, tgt, self.max_rates):
                step = vmax * dt
                diff = cur - prev
                pos = cur if abs(diff) <= step else prev + math.copysign(step, diff)
                out.append(pos)
                new_vel.append((pos - prev) / dt)
            self._last = out
            self._vel = new_vel
            return list(out)

        out = []
        new_vel = []
        dt2 = dt * dt
        for prev, v_prev, cur, vmax, amax in zip(
            self._last, self._vel, tgt, self.max_rates, self.max_accels
        ):
            e = cur - prev
            if vmax <= 0.0 or amax <= 0.0:
                out.append(prev)
                new_vel.append(0.0)
                continue
            abs_e = abs(e)
            if abs_e <= 1e-15:
                v_des = 0.0
            elif abs_e <= amax * dt2:
                v_des = math.copysign(min(vmax, abs_e / dt), e)
            else:
                v_brake = 0.5 * amax * dt * (-3.0 + math.sqrt(9.0 + 8.0 * abs_e / (amax * dt2)))
                v_mag = min(vmax, max(0.0, v_brake), abs_e / dt)
                v_des = math.copysign(v_mag, e)
            max_dv = amax * dt
            dv = max(-max_dv, min(max_dv, v_des - v_prev))
            v_new = max(-vmax, min(vmax, v_prev + dv))
            pos = prev + v_new * dt
            out.append(pos)
            new_vel.append(v_new)
        self._last = out
        self._vel = new_vel
        return list(out)


VelocityAccelerationLimiter = SlewRateLimiter


def create_filter(filter_cfg: Mapping, dim: int = 6, is_rotation_mask: Sequence[bool] | None = None) -> BaseVectorFilter:
    """按配置字典构造指定除颤滤波器。"""
    method = str(filter_cfg.get("method", "one_euro")).strip().lower()
    if method not in SUPPORTED_FILTER_METHODS:
        raise ValueError(f"unsupported filter method {method!r}; expected one of {SUPPORTED_FILTER_METHODS}")
    if method == "none":
        return PassThroughFilter(dim)
    if method == "ema":
        params = filter_cfg.get("ema", {})
        return EMAFilter(dim, cutoff_hz=float(params.get("cutoff_hz", 2.5)), alpha=params.get("alpha"))
    if method == "one_euro":
        params = filter_cfg.get("one_euro", {})
        t_cut = float(params.get("min_cutoff_hz", 0.8))
        t_beta = float(params.get("beta", 0.35))
        r_cut = float(params.get("rotation_min_cutoff_hz", t_cut))
        r_beta = float(params.get("rotation_beta", t_beta))
        if is_rotation_mask is not None and len(is_rotation_mask) == dim:
            min_cut: float | list[float] = [r_cut if is_rot else t_cut for is_rot in is_rotation_mask]
            beta: float | list[float] = [r_beta if is_rot else t_beta for is_rot in is_rotation_mask]
        else:
            min_cut = t_cut
            beta = t_beta
        return OneEuroFilter(dim, min_cutoff_hz=min_cut, beta=beta, d_cutoff_hz=float(params.get("d_cutoff_hz", 1.5)))
    if method == "butterworth_lowpass":
        params = filter_cfg.get("butterworth_lowpass", {})
        return ButterworthLowpassFilter(dim, cutoff_hz=float(params.get("cutoff_hz", 3.0)))
    if method == "biquad_notch_lowpass":
        params = filter_cfg.get("biquad_notch_lowpass", {})
        return BiquadNotchLowpassFilter(
            dim,
            lowpass_cutoff_hz=float(params.get("lowpass_cutoff_hz", 3.5)),
            notch_freq_hz=float(params.get("notch_freq_hz", 10.0)),
            notch_q=float(params.get("notch_q", 2.0)),
        )
    if method == "moving_average":
        params = filter_cfg.get("moving_average", {})
        return MovingAverageFilter(
            dim,
            window_size=int(params.get("window_size", 7)),
            weighted=bool(params.get("weighted", True)),
        )
    if method == "kalman_cv":
        params = filter_cfg.get("kalman_cv", {})
        return ConstantVelocityKalmanFilter(
            dim,
            process_noise=float(params.get("process_noise", 0.02)),
            measurement_noise=float(params.get("measurement_noise", 0.002)),
        )
    raise AssertionError("unreachable")
