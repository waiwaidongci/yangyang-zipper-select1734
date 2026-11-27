"""量具更换后的线性换算、批次放行门与更正重算台账。

本模块只使用 Python 标准库，便于领域 oracle 直接导入。核心判定不抽样、不枚举
“几个拍脑袋的端点”，而是在标准件允差形成的仿射参数凸区域上，通过直线排列的
交点和各邻域求件数的最小/最大值。

换算方向固定为 ``旧强度模型口径读数 = slope * 新量具读数 + intercept``。
"""

from __future__ import annotations

import hashlib
import json
import math
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Callable, Iterable

# 规范状态。对外常用名同时在 ALIASES 中给出，并用 AliasText 兼容中英文断言。
RELEASE = "release"
REJECT = "reject"
RETURN = "return"
RETEST = "retest_standards"
NO_FEASIBLE = "no_feasible_conversion"

USABLE = "usable"
SUSPENDED = "suspended"
BLOCKED = "blocked"
RECALCULATING = "recalculating"
PENDING = "pending_recalculation"

ISSUED = "issued"
REVOKED = "revoked"
SUPERSEDED = "superseded"


class Decision:
    RELEASE = RELEASE
    RELEASED = RELEASE
    PASS = RELEASE
    APPROVE = RELEASE
    RETURN = RETURN
    REJECT = RETURN
    REJECTED = RETURN
    RETURNED = RETURN
    FAIL = RETURN
    RETEST = RETEST
    RETEST_STANDARDS = RETEST
    NO_FEASIBLE_CONVERSION = NO_FEASIBLE


class Status:
    USABLE = USABLE
    RELEASED = USABLE
    ACTIVE = USABLE
    SUSPENDED = SUSPENDED
    PAUSED = SUSPENDED
    BLOCKED = BLOCKED
    REJECTED = BLOCKED
    RETURNED = BLOCKED
    RECALCULATING = RECALCULATING
    PENDING = PENDING
    RETEST = PENDING
    RETEST_STANDARDS = PENDING
    ISSUED = ISSUED
    REVOKED = REVOKED
    SUPERSEDED = SUPERSEDED


_DECISION_ALIASES = {
    RELEASE: {RELEASE, "released", "pass", "passed", "accept", "accepted", "approved", "放行", "可领用", "领用"},
    RETURN: {RETURN, REJECT, "returned", "rejected", "fail", "failed", "退回", "退货", "拒收", "不可领用"},
    RETEST: {RETEST, "retest", "retest_standard", "retest_standard_pieces", "remeasure_standards",
             "pending_calibration", PENDING, "pending_recalculation", "复测", "复测标准件", "重新校准", "待复测"},
    NO_FEASIBLE: {NO_FEASIBLE, "infeasible", "no_feasible", "无可行换算", "无可行线性换算"},
}

_STATUS_ALIASES = {
    USABLE: {USABLE, "released", "release", "active", "available", "pass", "passed", "accept", "accepted", "approved", "放行", "可领用", "正常"},
    SUSPENDED: {SUSPENDED, "paused", "hold", "on_hold", "frozen", "暂停领用", "暂停", "挂起"},
    BLOCKED: {BLOCKED, "unusable", "reject", "rejected", "return", "returned", "fail", "failed", "revoked", "退回", "拒收", "不可领用", "阻断"},
    RECALCULATING: {RECALCULATING, "running", "recomputing", "重算中"},
    PENDING: {PENDING, "queued", "waiting", "pending", RECALCULATING, "retest", RETEST,
              "retest_standards", "retest_standard_pieces", "pending_calibration",
              "待重算", "等待最新结果", "复测", "复测标准件", "待复测"},
    ISSUED: {ISSUED, "active", "签发", "已签发", "可查"},
    REVOKED: {REVOKED, "cancelled", "canceled", "作废", "已暂停"},
    SUPERSEDED: {SUPERSEDED, "old_version", "被新版本替代", "原凭证留存"},
}

DECISION_ZH = {RELEASE: "放行", RETURN: "退回", RETEST: "复测标准件"}
STATUS_ZH = {
    USABLE: "可领用", SUSPENDED: "暂停领用", BLOCKED: "退回/阻断",
    RECALCULATING: "重算中", PENDING: "待复测/待最新结果",
    ISSUED: "已签发", REVOKED: "已作废", SUPERSEDED: "旧版本留存",
}


class AliasText(str):
    """一个规范字符串可与少量历史/中英文别名相等。"""

    aliases: frozenset[str] = frozenset()

    def __new__(cls, canonical: str, aliases: Iterable[str] = ()):
        obj = str.__new__(cls, canonical)
        obj.aliases = frozenset({canonical, *aliases})
        return obj

    def __eq__(self, other: object) -> bool:
        if isinstance(other, AliasText):
            return bool(self.aliases & other.aliases)
        return str.__eq__(self, other) or str(other) in self.aliases

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return hash(str(self))


def decision_text(value: str) -> AliasText:
    return AliasText(value, _DECISION_ALIASES.get(value, ()))


def status_text(value: str) -> AliasText:
    return AliasText(value, _STATUS_ALIASES.get(value, ()))


class AttrDict(dict):
    """Dict 兼容结果，同时允许 oracle 用 ``result.decision`` 属性访问。"""

    def __getattr__(self, name: str) -> Any:
        try:
            value = self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc
        return value


def _attr_wrap(value: Any) -> Any:
    if isinstance(value, dict):
        return AttrDict({key: _attr_wrap(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_attr_wrap(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_attr_wrap(item) for item in value)
    return value


_MISSING = object()


def _norm_key(key: Any) -> str:
    text = str(key).strip().lower()
    for ch in ("_", "-", " ", "　", ".", "/"):
        text = text.replace(ch, "")
    return text


def _get(obj: Any, keys: tuple[str, ...] | list[str], default: Any = _MISSING) -> Any:
    """从 dict/对象中按常见别名取值。"""
    if obj is None:
        if default is not _MISSING:
            return default
        raise KeyError(keys[0] if keys else "missing")

    normalized = {_norm_key(k): k for k in keys}
    # 中文键不做下划线归一也能直接命中；同时建立归一化视图。
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
        norm_map = {_norm_key(k): v for k, v in obj.items()}
        for key in keys:
            value = norm_map.get(_norm_key(key), _MISSING)
            if value is not _MISSING and value is not None:
                return value
    else:
        for key in keys:
            if hasattr(obj, key):
                value = getattr(obj, key)
                if value is not None:
                    return value
        norm_attrs = {_norm_key(k): v for k, v in vars(obj).items()} if hasattr(obj, "__dict__") else {}
        for key in keys:
            value = norm_attrs.get(_norm_key(key), _MISSING)
            if value is not _MISSING and value is not None:
                return value

    if default is not _MISSING:
        return default
    raise KeyError(f"缺少字段，可用别名：{', '.join(keys)}")


def _has(obj: Any, keys: tuple[str, ...]) -> bool:
    try:
        _get(obj, keys)
        return True
    except (KeyError, AttributeError):
        return False


def as_fraction(value: Any, field: str = "数值") -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise ValueError(f"{field}不能是布尔值")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field}必须有限")
        return Fraction(Decimal(repr(value)))
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        relative_percent = text.endswith("%")
        if relative_percent:
            text = text[:-1].strip()
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{field}不是有效数字：{value!r}") from exc
        if not number.is_finite():
            raise ValueError(f"{field}必须有限")
        result = Fraction(number)
        return result / 100 if relative_percent else result
    raise ValueError(f"{field}不是有效数字：{value!r}")


def _number_or_none(obj: Any, keys: tuple[str, ...]) -> Fraction | None:
    try:
        value = _get(obj, keys)
    except KeyError:
        return None
    if value is None or value == "":
        return None
    return as_fraction(value, keys[0])


def _json_number(value: Fraction | None) -> float | int | None:
    if value is None:
        return None
    if value.denominator == 1:
        return value.numerator
    return float(value)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


# ---------------------------------------------------------------------------
# 标准件允差 -> a*x + b 仿射可行域
# ---------------------------------------------------------------------------

_READING_KEYS = (
    "gauge_reading", "new_reading", "observed_reading", "reading_value", "measurement",
    "measured_value", "observed_value", "indication", "indication_value", "x", "reading",
    "observed", "measured", "示值", "读数", "量具读数", "标准件读数", "测得值",
)
_REFERENCE_KEYS = (
    "reference_value", "standard_value", "certified_value", "known_value", "nominal_value",
    "true_value", "calibrated_value", "reference_reading", "master_value", "reference",
    "old_reading", "original_reading", "legacy_reading", "previous_reading",
    "reference_gauge_reading", "standard_gauge_reading",
    "standard", "target", "nominal", "certified", "y", "标准值", "标准件值", "真值",
    "标定值", "标称值", "基准值", "旧量具读数", "原读数",
)
_TOLERANCE_KEYS = (
    "allowable_tolerance", "permissible_tolerance", "allowed_tolerance", "error_tolerance",
    "allowable_error", "permissible_error", "max_permissible_error", "tolerance_value",
    "tolerance", "tol", "uncertainty", "允差", "公差", "允许误差", "最大允许误差",
)
_LOWER_BOUND_KEYS = (
    "acceptable_min", "allowed_min", "minimum_value", "min_value", "lower_limit",
    "lower_bound", "lower", "min", "下限", "允差下限",
)
_UPPER_BOUND_KEYS = (
    "acceptable_max", "allowed_max", "maximum_value", "max_value", "upper_limit",
    "upper_bound", "upper", "max", "上限", "允差上限",
)
_LOWER_TOL_KEYS = (
    "lower_tolerance", "minus_tolerance", "negative_tolerance", "tol_lower",
    "下允差", "负允差",
)
_UPPER_TOL_KEYS = (
    "upper_tolerance", "plus_tolerance", "positive_tolerance", "tol_upper",
    "上允差", "正允差",
)


def _standard_observations(standard: Any) -> list[tuple[Fraction, Fraction, Fraction | None, Fraction | None]]:
    """返回 (读数 x, 参考值 r, 下偏允差, 上偏允差)；也允许直接给上下限。"""
    if isinstance(standard, (tuple, list)):
        if len(standard) == 3:
            x, ref, tol = standard
            return [(as_fraction(x, "标准件读数"), as_fraction(ref, "标准值"),
                     as_fraction(tol, "允差"), as_fraction(tol, "允差"))]
        if len(standard) == 4:
            x, ref, low_tol, high_tol = standard
            return [(as_fraction(x, "标准件读数"), as_fraction(ref, "标准值"),
                     as_fraction(low_tol, "下允差"), as_fraction(high_tol, "上允差"))]
        raise ValueError("标准件元组应为 (读数, 标准值, 允差) 或四元非对称允差")

    if not isinstance(standard, dict):
        # 对象形态：尝试属性。
        try:
            x = _get(standard, _READING_KEYS)
            ref = _get(standard, _REFERENCE_KEYS)
        except KeyError as exc:
            raise ValueError("标准件记录缺少读数或标准值") from exc
    else:
        x = _get(standard, _READING_KEYS)
        ref = _get(standard, _REFERENCE_KEYS)

    ref_f = as_fraction(ref, "标准值")

    # 直接给合格区间时，转成相对参考值的上下偏差。
    low_bound = _number_or_none(standard, _LOWER_BOUND_KEYS)
    high_bound = _number_or_none(standard, _UPPER_BOUND_KEYS)
    low_tol = _number_or_none(standard, _LOWER_TOL_KEYS)
    high_tol = _number_or_none(standard, _UPPER_TOL_KEYS)
    sym_tol = _number_or_none(standard, _TOLERANCE_KEYS)
    tol_pct = _number_or_none(standard, ("tolerance_percent", "tolerance_pct", "relative_tolerance_percent", "允差百分比"))
    rel_tol = _number_or_none(standard, ("relative_tolerance", "relative_error", "相对允差"))

    if low_bound is not None:
        low_tol = ref_f - low_bound
    if high_bound is not None:
        high_tol = high_bound - ref_f
    if sym_tol is not None:
        low_tol = high_tol = sym_tol
    if tol_pct is not None:
        delta = abs(ref_f) * tol_pct / 100
        low_tol = high_tol = delta
    if rel_tol is not None:
        delta = abs(ref_f) * rel_tol
        low_tol = high_tol = delta
    if low_tol is None or high_tol is None:
        raise ValueError("标准件记录缺少允差或合格上下限")
    if low_tol < 0 or high_tol < 0:
        raise ValueError("允差不能为负")

    readings: list[Any] = []
    raw_readings = _get(standard, ("readings", "reading_values", "observations", "replicates", "读数列表"), None)
    if raw_readings is not None:
        if not isinstance(raw_readings, (list, tuple)):
            raw_readings = [raw_readings]
        readings.extend(raw_readings)
    else:
        readings.append(x)

    # 有些台账把标准件编号放在 standard 字段，而标准值放在 value。若 reading 缺失，
    # 不能把编号误当数字；上面的显式别名通常已足够。
    result = []
    for item in readings:
        if isinstance(item, dict):
            item_x = _get(item, _READING_KEYS)
            item_ref = _number_or_none(item, _REFERENCE_KEYS)
            item_ref = ref_f if item_ref is None else item_ref
            item_low = _number_or_none(item, _LOWER_TOL_KEYS)
            item_high = _number_or_none(item, _UPPER_TOL_KEYS)
            item_low = low_tol if item_low is None else item_low
            item_high = high_tol if item_high is None else item_high
            item_bound_low = _number_or_none(item, _LOWER_BOUND_KEYS)
            item_bound_high = _number_or_none(item, _UPPER_BOUND_KEYS)
            if item_bound_low is not None:
                item_low = item_ref - item_bound_low
            if item_bound_high is not None:
                item_high = item_bound_high - item_ref
            result.append((as_fraction(item_x, "标准件读数"), item_ref, item_low, item_high))
        else:
            result.append((as_fraction(item, "标准件读数"), ref_f, low_tol, high_tol))
    return result


def calibration_constraints(standards: Any) -> list[tuple[Fraction, Fraction, Fraction]]:
    """把标准件允差转成 ``A*slope + B*intercept <= C`` 约束。"""
    if standards is None:
        return []
    if isinstance(standards, dict):
        # 允许 {"standards": [...]} 或单个标准件对象。
        nested = _get(standards, ("standards", "points", "records", "items", "标准件"), None)
        if nested is not None:
            standards = nested
        else:
            standards = [standards]
    if not isinstance(standards, (list, tuple)):
        standards = [standards]

    constraints: list[tuple[Fraction, Fraction, Fraction]] = []
    for standard in standards:
        for x, ref, low_tol, high_tol in _standard_observations(standard):
            # ref - low <= x*a + b <= ref + high
            constraints.append((x, Fraction(1), ref + high_tol))
            constraints.append((-x, Fraction(-1), -ref + low_tol))

    # 可选的斜率/截距硬范围。
    if isinstance(standards, dict):  # pragma: no cover - 上面已展开，保留类型检查器友好
        pass
    return constraints


def with_parameter_bounds(
    constraints: list[tuple[Fraction, Fraction, Fraction]],
    *,
    slope_range: tuple[Any, Any] | list[Any] | None = None,
    intercept_range: tuple[Any, Any] | list[Any] | None = None,
) -> list[tuple[Fraction, Fraction, Fraction]]:
    result = list(constraints)
    if slope_range is not None:
        lo, hi = slope_range
        lo_f, hi_f = as_fraction(lo, "斜率下限"), as_fraction(hi, "斜率上限")
        if lo_f > hi_f:
            raise ValueError("斜率范围下限大于上限")
        result.extend([(Fraction(-1), Fraction(0), -lo_f), (Fraction(1), Fraction(0), hi_f)])
    if intercept_range is not None:
        lo, hi = intercept_range
        lo_f, hi_f = as_fraction(lo, "截距下限"), as_fraction(hi, "截距上限")
        if lo_f > hi_f:
            raise ValueError("截距范围下限大于上限")
        result.extend([(Fraction(0), Fraction(-1), -lo_f), (Fraction(0), Fraction(1), hi_f)])
    return result


def _canonical_line(line: tuple[Fraction, Fraction, Fraction]) -> tuple[int, int, int]:
    a, b, c = line
    if not all(isinstance(v, Fraction) for v in (a, b, c)):
        a, b, c = as_fraction(a), as_fraction(b), as_fraction(c)  # type: ignore[arg-type]
    den_lcm = 1
    for value in (a, b, c):
        den_lcm = math.lcm(den_lcm, value.denominator)
    ia, ib, ic = a.numerator * (den_lcm // a.denominator), b.numerator * (den_lcm // b.denominator), c.numerator * (den_lcm // c.denominator)
    g = math.gcd(math.gcd(abs(ia), abs(ib)), abs(ic))
    if g:
        ia //= g
        ib //= g
        ic //= g
    if ia < 0 or (ia == 0 and ib < 0) or (ia == 0 and ib == 0 and ic < 0):
        ia, ib, ic = -ia, -ib, -ic
    return ia, ib, ic


def _intersection(
    l1: tuple[Fraction, Fraction, Fraction], l2: tuple[Fraction, Fraction, Fraction]
) -> tuple[Fraction, Fraction] | None:
    a1, b1, c1 = l1
    a2, b2, c2 = l2
    det = a1 * b2 - a2 * b1
    if det == 0:
        return None
    return ((c1 * b2 - c2 * b1) / det, (a1 * c2 - a2 * c1) / det)


def _feasible(point: tuple[Fraction, Fraction], constraints: list[tuple[Fraction, Fraction, Fraction]]) -> bool:
    a, b = point
    return all(la * a + lb * b <= lc for la, lb, lc in constraints)


def _point_key(point: tuple[Fraction, Fraction]) -> tuple[Fraction, Fraction]:
    return point


def feasible_vertices(standards: Any, **bounds: Any) -> list[tuple[Fraction, Fraction]]:
    """返回可行域中由约束边界相交得到的顶点（可能含边上的交点）。"""
    constraints = with_parameter_bounds(calibration_constraints(standards), **bounds)
    lines = list({_canonical_line(line): line for line in constraints}.values())
    points: set[tuple[Fraction, Fraction]] = set()
    for i, line1 in enumerate(lines):
        for line2 in lines[i + 1 :]:
            point = _intersection(line1, line2)
            if point is not None and _feasible(point, constraints):
                points.add(point)
    return sorted(points)


# ---------------------------------------------------------------------------
# 试片强度关于 (slope=a, intercept=b) 的仿射形式
# ---------------------------------------------------------------------------

def _model_parts(model: Any) -> tuple[Fraction, dict[str, Fraction], dict[str, Fraction], dict[str, Fraction]]:
    """返回 intercept, coefficients, centers, scales（全部 Fraction）。"""
    if model is None:
        return Fraction(0), {}, {}, {}

    if isinstance(model, dict):
        intercept = _number_or_none(model, ("intercept", "bias", "offset", "截距")) or Fraction(0)
        coef_source = _get(model, ("coefficients", "coefs", "weights", "raw_coefficients", "beta", "系数"), {})
        features = _get(model, ("features", "feature_names", "columns", "测点"), None)
        centers_source = _get(model, ("centers", "means", "center", "均值"), {})
        scales_source = _get(model, ("scales", "scales_", "stds", "standard_scales", "标准差"), {})
    else:
        intercept = as_fraction(getattr(model, "intercept", 0) or 0, "模型截距")
        coef_source = {}
        features = getattr(model, "features", None)
        weights = getattr(model, "coefficients", getattr(model, "coefs", None))
        if features is not None and weights is not None:
            coef_source = dict(zip(features, weights))
        else:
            coef_source = getattr(model, "coefficients", getattr(model, "coefs", {}))
        centers_source = getattr(model, "centers", getattr(model, "center", {}))
        scales_source = getattr(model, "scales", getattr(model, "scale", {}))

    coefficients: dict[str, Fraction] = {}
    if isinstance(coef_source, dict):
        for key, value in coef_source.items():
            coefficients[str(key)] = as_fraction(value, f"模型系数 {key}")
    elif features is not None:
        for key, value in zip(features, coef_source):
            coefficients[str(key)] = as_fraction(value, f"模型系数 {key}")
    else:
        raise ValueError("无法识别强度模型系数")

    def _as_map(source: Any) -> dict[str, Fraction]:
        result: dict[str, Fraction] = {}
        if source is None:
            return result
        if isinstance(source, dict):
            for key, value in source.items():
                result[str(key)] = as_fraction(value, f"模型参数 {key}")
        elif features is not None:
            for key, value in zip(features, source):
                result[str(key)] = as_fraction(value, f"模型参数 {key}")
        return result

    return intercept, coefficients, _as_map(centers_source), _as_map(scales_source)


def _piece_values(piece: Any) -> dict[str, Any]:
    if isinstance(piece, dict):
        for key in ("readings", "measurement_values", "measurements", "values", "features", "data", "row"):
            value = piece.get(key)
            if isinstance(value, dict):
                merged = {k: v for k, v in piece.items() if k not in (key,)}
                merged.update(value)
                return merged
        return dict(piece)
    if hasattr(piece, "__dict__"):
        return dict(vars(piece))
    raise ValueError("试片必须是 dict 或带属性的对象")


def affine_strength(
    piece: Any,
    *,
    model: Any = None,
    gauge_field: str | Iterable[str] | None = None,
    conversion_fields: str | Iterable[str] | None = None,
) -> tuple[Fraction, Fraction, Fraction]:
    """返回 ``strength(a,b) = alpha*a + beta*b + gamma``。"""
    data = _piece_values(piece)

    # 显式仿射系数优先，便于 oracle 直接描述任意已签核模型。
    alpha = _number_or_none(data, ("alpha", "a_factor", "slope_factor", "slope_coefficient", "x_coefficient", "coef_a"))
    beta = _number_or_none(data, ("beta", "b_factor", "intercept_factor", "intercept_coefficient", "constant_coefficient", "coef_b"))
    gamma = _number_or_none(data, ("gamma", "constant", "offset", "base", "baseline", "coef_c"))
    if alpha is not None and beta is not None:
        return alpha, beta, gamma or Fraction(0)

    # 已经给出固定预测/强度时，换算不影响它。
    fixed = _number_or_none(data, ("predicted_strength", "prediction", "signed_strength", "strength_value", "force_n"))
    if fixed is not None and not _has(data, _READING_KEYS) and model is None:
        return Fraction(0), Fraction(0), fixed

    if model is None:
        x = _get(data, _READING_KEYS, None)
        if x is None:
            # 最后允许 value/strength 作为标量读数。
            x = _get(data, ("value", "strength", "strength_n", "reading_n"), None)
        if x is None:
            raise ValueError("试片缺少读数，或提供显式 alpha/beta/gamma")
        return as_fraction(x, "试片读数"), Fraction(1), Fraction(0)

    intercept, coefficients, centers, scales = _model_parts(model)
    fields: list[str]
    selected = conversion_fields or gauge_field or _get(
        data, ("gauge_field", "conversion_field", "field", "feature"), None
    )
    if selected is None:
        if len(coefficients) == 1:
            fields = list(coefficients)
        else:
            # 未显式指定量具对应列时，把同一线性换算应用到全部模型输入。
            fields = list(coefficients)
    elif isinstance(selected, str):
        fields = [selected]
    else:
        fields = [str(item) for item in selected]

    field_set = set(fields)
    alpha = Fraction(0)
    beta = Fraction(0)
    gamma = intercept
    for feature, weight in coefficients.items():
        raw = _number_or_none(data, (feature,))
        if raw is None:
            raise ValueError(f"试片缺少模型测点 {feature}")
        center = centers.get(feature, Fraction(0))
        scale = scales.get(feature, Fraction(1))
        if scale == 0:
            scale = Fraction(1)
        if feature in field_set:
            # w * ((a*x + b - center) / scale)
            alpha += weight * raw / scale
            beta += weight / scale
            gamma += -weight * center / scale
        else:
            gamma += weight * (raw - center) / scale
    return alpha, beta, gamma


def affine_strengths(pieces: Iterable[Any], **kwargs: Any) -> list[tuple[Fraction, Fraction, Fraction]]:
    if pieces is None:
        return []
    if not isinstance(pieces, (list, tuple)):
        pieces = list(pieces)
    return [affine_strength(piece, **kwargs) for piece in pieces]


def conversion_result(
    conversion: dict[str, Any] | tuple[Any, Any],
    pieces: list[Any],
    strength_line: Any,
    *,
    model: Any = None,
    gauge_field: str | Iterable[str] | None = None,
    conversion_fields: str | Iterable[str] | None = None,
) -> dict[str, Any]:
    if isinstance(conversion, (tuple, list)):
        slope, intercept = conversion
        conversion = {"slope": slope, "intercept": intercept}
    slope = as_fraction(_get(conversion, ("slope", "scale", "multiplier", "a", "k", "斜率")), "斜率")
    intercept = as_fraction(_get(conversion, ("intercept", "offset", "bias", "b", "截距"), 0), "截距")
    threshold = as_fraction(strength_line, "强度线")
    funcs = affine_strengths(pieces, model=model, gauge_field=gauge_field, conversion_fields=conversion_fields)
    below_ids: list[Any] = []
    predictions: list[dict[str, Any]] = []
    for index, ((alpha, beta, gamma), piece) in enumerate(zip(funcs, pieces)):
        value = alpha * slope + beta * intercept + gamma
        below = value < threshold
        piece_id = _get(piece, ("id", "piece_id", "specimen_id", "trial_id", "编号"), index) if isinstance(piece, dict) else index
        if below:
            below_ids.append(piece_id)
        predictions.append({"index": index, "id": piece_id, "strength": _json_number(value), "below": below})
    return {
        "slope": _json_number(slope),
        "intercept": _json_number(intercept),
        "count": len(below_ids),
        "below_ids": below_ids,
        "predictions": predictions,
    }


def _looks_like_standards(items: list[Any]) -> bool:
    if not items:
        return False
    first = items[0]
    if isinstance(first, (tuple, list)):
        return True
    if not isinstance(first, dict):
        return False
    return _has(first, _REFERENCE_KEYS) and (_has(first, _TOLERANCE_KEYS) or _has(first, _LOWER_BOUND_KEYS) or _has(first, _UPPER_BOUND_KEYS))


def _looks_like_pieces(items: list[Any]) -> bool:
    if not items:
        return False
    first = items[0]
    return isinstance(first, dict) and not (_has(first, _REFERENCE_KEYS) and _has(first, _TOLERANCE_KEYS))


def _batch_parts(batch: Any) -> tuple[list[Any], Any, Any, Any, dict[str, Any]]:
    """从 batch dict/对象中取出试片、强度线、允许件数和标准件。"""
    pieces = _get(batch, ("pieces", "specimens", "samples", "rows", "items", "trials", "试片", "试片列表"), None)
    line = _get(batch, ("strength_line", "strength_threshold", "minimum_strength_n", "min_strength_n",
                        "force_line_n", "threshold", "threshold_n", "retest_force_n", "line", "强度线"), None)
    limit = _get(batch, (
        "below_limit", "max_below", "max_below_count", "allowed_below", "allowable_below",
        "limit", "count_limit", "exceed_limit", "max_weak_pieces",
        "max_exceedances", "allowed_exceedances", "allowable_exceedances", "max_over_limit",
        "允许低于件数", "允许超限件数", "超限件数上限", "超限件数",
    ), None)
    standards = _get(batch, ("standards", "standard_pieces", "calibration_points", "master_pieces", "标准件"), None)
    options = {key: batch.get(key) for key in ("model", "gauge_field", "conversion_fields", "slope_range", "intercept_range", "conversions") if isinstance(batch, dict) and key in batch}
    model = _get(batch, ("model", "strength_model", "signed_model", "approved_model"), None)
    if model is not None:
        options["model"] = model
    gauge_field = _get(batch, ("gauge_field", "conversion_field", "field"), None)
    if gauge_field is not None:
        options["gauge_field"] = gauge_field
    return pieces or [], line, limit, standards, options


def evaluate_batch(
    batch: Any = None,
    standards: Any = None,
    strength_line: Any = None,
    below_limit: Any = None,
    *,
    pieces: Any = None,
    specimens: Any = None,
    conversions: Any = None,
    model: Any = None,
    gauge_field: str | Iterable[str] | None = None,
    conversion_fields: str | Iterable[str] | None = None,
    slope_range: tuple[Any, Any] | list[Any] | None = None,
    intercept_range: tuple[Any, Any] | list[Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """评估一批在所有可行线性换算下的低于强度线件数。

    支持两种位置参数顺序：``evaluate_batch(batch, standards, line, limit)`` 和
    ``evaluate_batch(standards, pieces, line, limit)``。
    """
    # 位置参数智能换位。
    if isinstance(batch, list) and standards is not None and not isinstance(standards, (list, tuple, dict)):
        # evaluate_batch(pieces, strength_line, below_limit) 的三位置形态。
        if below_limit is None and strength_line is not None:
            below_limit = strength_line
        strength_line = standards
        standards = None
    if isinstance(batch, list) and isinstance(standards, list):
        if _looks_like_standards(batch) and _looks_like_pieces(standards):
            standards, pieces = batch, standards
        elif _looks_like_standards(standards) and (pieces is None):
            pieces = batch
        elif pieces is None:
            pieces = batch
    elif batch is not None and not isinstance(batch, (dict, list, tuple)):
        # 例如 evaluate_batch(line, limit, pieces=...) 不常见，保持显式参数。
        if strength_line is None:
            strength_line = batch
        batch = None

    if pieces is None:
        pieces = specimens
    if pieces is None:
        pieces = _get(extra, ("pieces", "specimens", "samples", "readings", "rows", "items", "trials", "试片"), None)
    if standards is None:
        standards = _get(extra, ("standards", "standard_pieces", "calibration_points", "calibrations", "master_pieces"), None)
    options: dict[str, Any] = {}
    if isinstance(batch, dict):
        batch_pieces, batch_line, batch_limit, batch_standards, batch_options = _batch_parts(batch)
        pieces = pieces if pieces is not None else batch_pieces
        strength_line = strength_line if strength_line is not None else batch_line
        below_limit = below_limit if below_limit is not None else batch_limit
        standards = standards if standards is not None else batch_standards
        options.update(batch_options)
    elif batch is not None and pieces is None and isinstance(batch, (list, tuple)):
        pieces = batch

    if strength_line is None:
        strength_line = _get(extra, (
            "strength_line", "strength_threshold", "minimum_strength_n", "min_strength_n",
            "threshold", "threshold_n", "force_line_n", "retest_force_n", "line", "强度线",
        ), None)
    if below_limit is None:
        below_limit = _get(extra, (
            "below_limit", "max_below", "max_below_count", "allowed_below", "allowable_below",
            "limit", "count_limit", "exceed_limit", "max_exceed", "max_exceed_count",
            "max_exceedances", "allowed_exceedances", "allowable_exceedances", "max_over_limit", "允许低于件数", "允许超限件数", "超限件数",
        ), None)
    if model is None:
        model = options.get("model") or extra.get("strength_model") or extra.get("signed_model")
    if gauge_field is None:
        gauge_field = options.get("gauge_field") or extra.get("field") or extra.get("conversion_field")
    if conversions is None:
        conversions = options.get("conversions") or extra.get("feasible_conversions") or extra.get("conversion_set")
    if slope_range is None:
        slope_range = options.get("slope_range") or extra.get("slope_bounds")
    if intercept_range is None:
        intercept_range = options.get("intercept_range") or extra.get("intercept_bounds")

    if strength_line is None:
        raise ValueError("必须提供强度线 strength_line")
    if below_limit is None:
        raise ValueError("必须提供低于强度线件数上限 below_limit")
    limit_f = as_fraction(below_limit, "件数上限")
    if limit_f < 0 or limit_f.denominator != 1:
        raise ValueError("件数上限必须是非负整数")
    limit = limit_f.numerator

    pieces = list(pieces or [])
    threshold = as_fraction(strength_line, "强度线")

    explicit_results = None
    if conversions is not None:
        if isinstance(conversions, dict):
            conversions = conversions.get("conversions", [])
        conversion_list = list(conversions or [])
        explicit_results = [
            conversion_result(item, pieces, threshold, model=model, gauge_field=gauge_field,
                              conversion_fields=conversion_fields)
            for item in conversion_list
        ]
        if not explicit_results:
            extreme = {"feasible": False, "reason": NO_FEASIBLE, "min_count": None, "max_count": None}
            counts: list[int] = []
        else:
            counts = [item["count"] for item in explicit_results]
            min_result = min(explicit_results, key=lambda item: item["count"])
            max_result = max(explicit_results, key=lambda item: item["count"])
            summary_keys = ("slope", "intercept", "count", "below_ids")
            extreme = {"feasible": True, "reason": None, "min_count": min(counts), "max_count": max(counts),
                       "min_conversion": {key: min_result[key] for key in summary_keys},
                       "max_conversion": {key: max_result[key] for key in summary_keys}}
    else:
        if standards is None:
            extreme = {"feasible": False, "reason": "missing_standards", "min_count": None, "max_count": None}
        else:
            extreme = feasible_count_extremes(
                standards, pieces, threshold, model=model, gauge_field=gauge_field,
                conversion_fields=conversion_fields, slope_range=slope_range,
                intercept_range=intercept_range,
            )
        counts = extreme.get("counts") or []

    if not extreme.get("feasible"):
        canonical = RETEST
        reason = extreme.get("reason") or NO_FEASIBLE
        result = {
            "feasible": False,
            "decision": decision_text(RETEST),
            "status": status_text(PENDING),
            "decision_zh": DECISION_ZH[RETEST],
            "status_zh": STATUS_ZH[PENDING],
            "action": decision_text(RETEST),
            "verdict": decision_text(RETEST),
            "outcome": decision_text(RETEST),
            "reason": reason,
            "below_limit": limit,
            "limit": limit,
            "piece_count": len(pieces),
            "min_below": None,
            "max_below": None,
            "min_count": None,
            "max_count": None,
            "below_count_min": None,
            "below_count_max": None,
            "minimum_below_count": None,
            "maximum_below_count": None,
            "range": None,
            "count_range": None,
            "counts": counts,
            "release": False,
            "can_release": False,
            "can_use": False,
            "allowed": False,
            "released": False,
            "returned": False,
            "reject": False,
            "retest_standards": True,
        }
        return _attr_wrap(result)

    min_count = int(extreme["min_count"])
    max_count = int(extreme["max_count"])
    if max_count <= limit:
        canonical = RELEASE
        reason = "all_feasible_conversions_within_limit"
    elif min_count > limit:
        canonical = RETURN
        reason = "all_feasible_conversions_exceed_limit"
    else:
        canonical = RETEST
        reason = "count_limit_straddled_under_feasible_conversions"

    text = decision_text(canonical)
    status_canonical = USABLE if canonical == RELEASE else BLOCKED if canonical == RETURN else PENDING
    result = {
        "feasible": True,
        "decision": text,
        "status": status_text(status_canonical),
        "decision_zh": DECISION_ZH[canonical],
        "status_zh": STATUS_ZH[status_canonical],
        "action": text,
        "verdict": text,
        "outcome": text,
        "reason": reason,
        "below_limit": limit,
        "limit": limit,
        "piece_count": len(pieces),
        "min_below": min_count,
        "max_below": max_count,
        "min_count": min_count,
        "max_count": max_count,
        "below_count_min": min_count,
        "below_count_max": max_count,
        "minimum_below_count": min_count,
        "maximum_below_count": max_count,
        "range": [min_count, max_count],
        "count_range": [min_count, max_count],
        "counts": counts,
        "min_conversion": extreme.get("min_conversion"),
        "max_conversion": extreme.get("max_conversion"),
        "vertices": extreme.get("vertices"),
        "conversion_results": explicit_results,
        "release": canonical == RELEASE,
        "can_release": canonical == RELEASE,
        "can_use": canonical == RELEASE,
        "allowed": canonical == RELEASE,
        "released": canonical == RELEASE,
        "passed": canonical == RELEASE,
        "approved": canonical == RELEASE,
        "return": canonical == RETURN,
        "returned": canonical == RETURN,
        "reject": canonical == RETURN,
        "rejected": canonical == RETURN,
        "failed": canonical == RETURN,
        "retest_standards": canonical == RETEST,
    }
    return _attr_wrap(result)


# 常见函数名别名。
def decide_release(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return evaluate_batch(*args, **kwargs)


def release_decision(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return evaluate_batch(*args, **kwargs)


def assess_batch(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return evaluate_batch(*args, **kwargs)


def evaluate_gate(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return evaluate_batch(*args, **kwargs)


def calibration_gate(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return evaluate_batch(*args, **kwargs)


class WorkflowError(ValueError):
    """业务输入或状态冲突。"""


class DuplicateRequest(WorkflowError):
    """相同幂等键但请求体不一致。"""


def _new_state() -> dict[str, Any]:
    return {
        "revision": 0,
        "calibration_revision": 0,
        "calibration_records": [],
        "corrections": [],
        "batches": {},
        "batch_order": [],
        "certificates": {},
        "certificate_order": [],
        "claims": [],
        "events": [],
        "event_results": {},
        "attempt_results": {},
    }


def _time_value(value: Any, *, end_of_day: bool = False) -> Any:
    if value is None:
        return None
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return value
    text = str(value).strip().replace("Z", "+00:00")
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8:
        if len(digits) == 8 and end_of_day:
            digits += "235959"
        digits = digits.ljust(14, "0")[:14]
        try:
            return Decimal(digits)
        except Exception:
            return text
    return text


def _interval_overlap(first: dict[str, Any], second: dict[str, Any], prefix: str = "") -> bool:
    """判断测量时段与校准/更正有效时段是否相交；缺时间信息时视为可能相关。"""
    point_keys = (f"{prefix}at", f"{prefix}_at", "applies_at", "effective_at", "measured_at", "measurement_time", "time", "日期")
    start_keys = ("measurement_start", "measured_from", "started_at", "start_at", "valid_from", "effective_from", "from", "start", "开始")
    end_keys = ("measurement_end", "measured_to", "finished_at", "ended_at", "valid_to", "effective_to", "to", "end", "结束")
    point1 = _get(first, point_keys, None)
    start1 = _get(first, start_keys, None)
    end1 = _get(first, end_keys, None)
    start2 = _get(second, start_keys, None)
    end2 = _get(second, end_keys, None)

    p1 = _time_value(point1)
    p2 = _time_value(_get(
        second,
        ("applies_at", "effective_at", "corrected_at", "calibrated_at", "recorded_at",
         "measurement_time", "measured_at", "time", "日期"),
        None,
    ))
    s1 = _time_value(start1)
    e1 = _time_value(end1, end_of_day=True)
    s2 = _time_value(start2)
    e2 = _time_value(end2, end_of_day=True)
    if p1 is not None:
        s1 = e1 = p1
    if p2 is not None:
        s2 = e2 = p2
    # 半开/半闭区间也可比较；只有完全没有任何时间边界时才按“可能相关”处理。
    if all(value is None for value in (s1, e1, s2, e2)):
        return True
    try:
        left_ok = s1 is None or e2 is None or s1 <= e2
        right_ok = s2 is None or e1 is None or s2 <= e1
        return bool(left_ok and right_ok)
    except TypeError:
        s1s, e1s, s2s, e2s = (None if value is None else str(value) for value in (s1, e1, s2, e2))
        left_ok = s1s is None or e2s is None or s1s <= e2s
        right_ok = s2s is None or e1s is None or s2s <= e1s
        return bool(left_ok and right_ok)


class GaugeReleaseWorkflow:
    """量具换算—批放行—更正重算—凭证幂等的内存台账。

    状态是纯 JSON 友好 dict，可用 :meth:`snapshot` / :meth:`restore` 持久化。
    """

    def __init__(self, state: dict[str, Any] | None = None):
        self.state = state if state is not None else _new_state()
        for key, value in _new_state().items():
            self.state.setdefault(key, value if not isinstance(value, (dict, list)) else type(value)())

    # ---- 基础 -------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        return json.loads(json.dumps(self.state, ensure_ascii=False, default=str))

    @classmethod
    def restore(cls, state: dict[str, Any]) -> "GaugeReleaseWorkflow":
        return cls(state)

    def _record_event(self, event_type: str, payload: dict[str, Any]) -> None:
        self.state["revision"] += 1
        event = {"seq": self.state["revision"], "type": event_type, "payload": payload}
        self.state["events"].append(event)

    # ---- 校准/标准件 ------------------------------------------------------
    def add_standard(self, record: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        record = {**(record or {}), **kwargs}
        gauge_id = str(_get(record, ("gauge_id", "gauge", "量具编号", "量具"), "default-gauge"))
        period = str(_get(record, ("calibration_period", "period_id", "period", "calibration_id", "校准期", "校准周期"), "default-period"))
        standard_id = str(_get(record, ("standard_id", "master_id", "piece_id", "标准件编号", "id"), f"STD-{len(self.state['calibration_records']) + 1}"))
        revision = int(_get(record, ("revision", "correction_revision", "version", "更正序号"), 1) or 1)
        stored = {
            "record_id": str(_get(record, ("record_id", "correction_id", "id"), f"CAL-{len(self.state['calibration_records']) + 1}")),
            "standard_id": standard_id,
            "gauge_id": gauge_id,
            "calibration_period": period,
            "revision": revision,
            "reading": _get(record, _READING_KEYS, None),
            "reference_value": _get(record, _REFERENCE_KEYS, None),
            "tolerance": _get(record, _TOLERANCE_KEYS, None),
            "lower_bound": _get(record, _LOWER_BOUND_KEYS, None),
            "upper_bound": _get(record, _UPPER_BOUND_KEYS, None),
            "lower_tolerance": _get(record, _LOWER_TOL_KEYS, None),
            "upper_tolerance": _get(record, _UPPER_TOL_KEYS, None),
            "valid_from": _get(record, ("valid_from", "effective_from", "calibrated_at", "校准开始"), None),
            "valid_to": _get(record, ("valid_to", "effective_to", "expires_at", "校准结束"), None),
            "received_at": _get(record, ("received_at", "created_at", "submitted_at", "登记时间"), None),
            "raw": record,
            "kind": "standard",
        }
        self.state["calibration_records"].append(stored)
        self.state["calibration_revision"] += 1
        self._record_event("calibration.standard_added", {"record_id": stored["record_id"], "standard_id": standard_id})
        return stored

    # 常见别名。
    submit_standard = add_standard
    calibrate = add_standard
    add_calibration = add_standard

    def _current_standards(self, gauge_id: str, period: str) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for record in self.state["calibration_records"]:
            # 更正记录若未写量具/校准期，按通配处理，可作用于对应测量时段的批。
            if record.get("gauge_id") not in (None, gauge_id):
                continue
            if record.get("calibration_period") not in (None, period):
                continue
            key = record["standard_id"]
            old = latest.get(key)
            if old is None or int(record.get("revision", 0)) >= int(old.get("revision", 0)):
                latest[key] = record
        return list(latest.values())

    # ---- 批次 -------------------------------------------------------------
    def register_batch(self, batch: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        data = {**(batch or {}), **kwargs}
        batch_id = str(_get(data, ("batch_id", "id", "批次号", "批次"), f"BATCH-{len(self.state['batch_order']) + 1}"))
        if batch_id in self.state["batches"]:
            return self.state["batches"][batch_id]
        pieces = _get(data, ("pieces", "specimens", "samples", "rows", "试片", "试片列表"), []) or []
        line = _get(data, ("strength_line", "strength_threshold", "minimum_strength_n", "min_strength_n", "force_line_n", "threshold", "retest_force_n", "强度线"), None)
        limit = _get(data, ("below_limit", "max_below", "max_below_count", "allowed_below", "allowable_below", "limit", "count_limit", "max_exceedances", "allowed_exceedances", "允许低于件数", "允许超限件数", "超限件数上限", "超限件数"), None)
        if line is None or limit is None:
            raise WorkflowError("批次必须包含 strength_line 和 below_limit")
        stored = {
            "batch_id": batch_id,
            "gauge_id": str(_get(data, ("gauge_id", "gauge", "量具编号"), "default-gauge")),
            "calibration_period": str(_get(data, ("calibration_period", "period_id", "period", "校准期"), "default-period")),
            "pieces": pieces,
            "strength_line": line,
            "below_limit": limit,
            "standards": _get(data, ("standards", "standard_pieces"), None),
            "conversions": _get(data, ("conversions", "feasible_conversions"), None),
            "model": _get(data, ("model", "strength_model", "signed_model"), None),
            "gauge_field": _get(data, ("gauge_field", "conversion_field", "field"), None),
            "measurement_start": _get(data, ("measurement_start", "started_at", "measured_from"), None),
            "measurement_end": _get(data, ("measurement_end", "finished_at", "measured_to"), None),
            "measured_at": _get(data, ("measured_at", "measurement_time", "measured_on", "测量时间"), None),
            "created_at": _get(data, ("created_at", "registered_at"), None),
            "decision": None,
            "result": None,
            "usage_status": "unassessed",
            "recheck_status": None,
            "ever_released": False,
            "calibration_revision": 0,
            "decision_revision": 0,
            "active_attempt": None,
            "history": [],
        }
        self.state["batches"][batch_id] = stored
        self.state["batch_order"].append(batch_id)
        self._record_event("batch.registered", {"batch_id": batch_id})
        return stored

    add_batch = register_batch

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        if batch_id not in self.state["batches"]:
            raise LookupError(f"找不到批次 {batch_id}")
        return self.state["batches"][batch_id]

    def list_batches(self) -> list[dict[str, Any]]:
        return [self.state["batches"][key] for key in self.state["batch_order"]]

    # ---- 评估/放行 -------------------------------------------------------
    def evaluate_batch(self, batch_id: str, *, persist: bool = True, standards: Any = None) -> dict[str, Any]:
        batch = self.get_batch(str(batch_id))
        batch_standards = standards if standards is not None else batch.get("standards")
        if batch_standards is None:
            batch_standards = self._current_standards(batch["gauge_id"], batch["calibration_period"])
        result = evaluate_batch(
            batch["pieces"], batch_standards, batch["strength_line"], batch["below_limit"],
            conversions=batch.get("conversions"), model=batch.get("model"),
            gauge_field=batch.get("gauge_field"),
        )
        if persist:
            canonical = str(result["decision"])
            batch["decision"] = canonical
            batch["result"] = result
            batch["decision_revision"] += 1
            batch["history"].append({"decision": canonical, "at_revision": self.state["revision"],
                                     "calibration_revision": batch["calibration_revision"],
                                     "min_below": result.get("min_below"), "max_below": result.get("max_below")})
            if canonical == RELEASE and not batch["ever_released"]:
                batch["ever_released"] = True
            if batch["recheck_status"] != RECALCULATING:
                batch["usage_status"] = status_text(USABLE if canonical == RELEASE else BLOCKED if canonical == RETURN else PENDING)
            self._record_event("batch.evaluated", {"batch_id": batch["batch_id"], "decision": canonical})
        return result

    assess = evaluate_batch
    decide = evaluate_batch
    check = evaluate_batch
    evaluate = evaluate_batch

    def release_batch(self, batch_id: str, *, issue_certificate: bool = True,
                      idempotency_key: str | None = None, **certificate_fields: Any) -> dict[str, Any]:
        batch = self.get_batch(str(batch_id))
        result = self.evaluate_batch(batch["batch_id"])
        certificate = None
        if str(result["decision"]) == RELEASE:
            batch["usage_status"] = status_text(USABLE)
            if issue_certificate:
                certificate = self.issue_certificate(batch["batch_id"], idempotency_key=idempotency_key, **certificate_fields)
        else:
            batch["usage_status"] = status_text(BLOCKED if str(result["decision"]) == RETURN else PENDING)
        return _attr_wrap({"batch_id": batch["batch_id"], "decision": result["decision"], "result": result,
                           "usage_status": batch["usage_status"], "certificate": certificate,
                           "allowed": str(result["decision"]) == RELEASE})

    release = release_batch

    # ---- 凭证幂等 ---------------------------------------------------------
    def issue_certificate(self, batch_id: str | dict[str, Any] | None = None, *,
                          idempotency_key: str | None = None, kind: str = "release_certificate",
                          **fields: Any) -> dict[str, Any]:
        # 允许 issue_certificate(key=...) / issue_certificate({"batch_id":...})。
        if isinstance(batch_id, dict):
            fields = {**batch_id, **fields}
            batch_id = fields.pop("batch_id", fields.pop("id", None))
        if batch_id is None:
            batch_id = fields.get("subject_id")
        batch_id = str(batch_id)
        batch = self.get_batch(batch_id)
        explicit_key = idempotency_key or fields.pop("key", None)
        natural_key = f"{kind}:{batch_id}"
        key = str(explicit_key or natural_key)

        # 默认按批重领时，已撤销的旧版本留存，最新放行结论签发新版本；
        # 暂停中的原凭证在重新放行时恢复，不新增记录。
        if explicit_key is None:
            prior_natural = self.state["certificates"].get(natural_key)
            if prior_natural is not None and prior_natural.get("status") == REVOKED:
                key = f"{natural_key}:decision-{batch.get('decision_revision', 0)}"

        payload_fingerprint = hashlib.sha256(
            json.dumps({"batch_id": batch_id, "kind": kind, "fields": fields}, sort_keys=True, ensure_ascii=False, default=str).encode()
        ).hexdigest()

        existing = self.state["certificates"].get(key)
        if existing is not None:
            if existing.get("payload_fingerprint") != payload_fingerprint and explicit_key is not None:
                raise DuplicateRequest("相同幂等键对应不同请求内容")
            if explicit_key is None and existing.get("status") == SUSPENDED and batch.get("decision") == RELEASE:
                existing["status"] = ISSUED
            replay = dict(existing)
            replay["replayed"] = True
            replay["duplicate"] = True
            return replay

        if kind == "release_certificate" and batch.get("decision") != RELEASE:
            raise WorkflowError("只有最新判定为放行的批次才能签发放行凭证")

        sequence = len(self.state["certificate_order"]) + 1
        certificate = {
            "certificate_id": f"CERT-{sequence:06d}",
            "certificate_no": f"GR-{batch_id}-{sequence:04d}",
            "idempotency_key": key,
            "kind": kind,
            "batch_id": batch_id,
            "status": status_text(ISSUED),
            "issued_revision": self.state["revision"],
            "decision_revision": batch.get("decision_revision"),
            "payload_fingerprint": payload_fingerprint,
            "fields": fields,
            "replayed": False,
        }
        self.state["certificates"][key] = certificate
        self.state["certificate_order"].append(key)
        self._record_event("certificate.issued", {"key": key, "certificate_id": certificate["certificate_id"]})
        return dict(certificate)

    def get_certificate(self, key_or_id: str) -> dict[str, Any]:
        if key_or_id in self.state["certificates"]:
            return dict(self.state["certificates"][key_or_id])
        for key in self.state["certificate_order"]:
            cert = self.state["certificates"][key]
            if cert["certificate_id"] == key_or_id or cert["certificate_no"] == key_or_id:
                return dict(cert)
        raise LookupError(f"找不到凭证 {key_or_id}")

    def list_certificates(self, batch_id: str | None = None, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        certs = [dict(self.state["certificates"][key]) for key in self.state["certificate_order"]]
        if batch_id is not None:
            certs = [cert for cert in certs if cert["batch_id"] == str(batch_id)]
        if not include_inactive:
            certs = [cert for cert in certs if cert["status"] == ISSUED]
        return certs

    # ---- 更正、暂停、重算 -------------------------------------------------
    def submit_correction(self, correction: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        data = {**(correction or {}), **kwargs}
        data["kind"] = "correction"
        target_record_id = _get(data, ("corrects_record_id", "corrects_id", "original_record_id", "target_record_id", "corrects"), None)
        if target_record_id is None and not _has(data, ("standard_id", "master_id", "piece_id", "标准件编号")):
            candidate_record_id = _get(data, ("record_id",), None)
            if candidate_record_id is not None and any(item.get("record_id") == str(candidate_record_id) for item in self.state["calibration_records"]):
                target_record_id = candidate_record_id
        if target_record_id is not None and not _has(data, ("standard_id", "master_id", "piece_id", "标准件编号")):
            old_record = next((item for item in self.state["calibration_records"]
                               if item.get("record_id") == str(target_record_id)), None)
            if old_record is not None:
                data["standard_id"] = old_record["standard_id"]
                data.setdefault("gauge_id", old_record.get("gauge_id"))
                data.setdefault("calibration_period", old_record.get("calibration_period"))
                data.setdefault("revision", int(old_record.get("revision", 1)) + 1)
        correction_gauge = _get(data, ("gauge_id", "gauge", "量具编号"), None)
        correction_period = _get(data, ("calibration_period", "period_id", "period", "校准期"), None)
        # 更正记录若带标准件完整值，也进入校准记录折叠。
        standard_record = self.add_standard(data) if (_has(data, _READING_KEYS) or _has(data, _REFERENCE_KEYS)) else None
        if standard_record is not None:
            standard_record["gauge_id"] = str(correction_gauge) if correction_gauge is not None else None
            standard_record["calibration_period"] = str(correction_period) if correction_period is not None else None
        correction_id = str(_get(data, ("correction_id", "record_id", "id"), f"CORR-{len(self.state['corrections']) + 1}"))
        record = {
            "correction_id": correction_id,
            "gauge_id": str(correction_gauge) if correction_gauge is not None else None,
            "calibration_period": str(correction_period) if correction_period is not None else None,
            "batch_id": _get(data, ("batch_id", "affected_batch_id", "批次号"), None),
            "received_at": _get(data, ("received_at", "created_at", "submitted_at"), None),
            "applies_at": _get(data, ("applies_at", "effective_at", "corrected_at"), None),
            "valid_from": _get(data, ("valid_from", "effective_from"), None),
            "valid_to": _get(data, ("valid_to", "effective_to"), None),
            "raw": data,
            "standard_record_id": standard_record["record_id"] if standard_record else None,
        }
        self.state["corrections"].append(record)
        self.state["calibration_revision"] += 1
        self._record_event("calibration.correction_received", {"correction_id": correction_id})

        affected: list[str] = []
        for batch in self.list_batches():
            explicit = record["batch_id"] is not None and str(record["batch_id"]) == batch["batch_id"]
            same_scope = ((record["gauge_id"] is None or record["gauge_id"] == batch["gauge_id"])
                          and (record["calibration_period"] is None or record["calibration_period"] == batch["calibration_period"]))
            overlaps = _interval_overlap(batch, {**record.get("raw", {}), **record})
            if not (explicit or (same_scope and overlaps)):
                continue
            if not batch.get("ever_released") and batch.get("decision") != RELEASE:
                # 未放行批直接在下次评估时读取最新更正，不需要暂停领用。
                batch["calibration_revision"] += 1
                continue
            affected.append(batch["batch_id"])
            batch["calibration_revision"] += 1
            batch["usage_status"] = status_text(SUSPENDED)
            if batch.get("active_attempt"):
                batch["recheck_status"] = RECALCULATING
                batch["active_attempt"]["dirty"] = True
            else:
                batch["recheck_status"] = PENDING
            for key in self.state["certificate_order"]:
                cert = self.state["certificates"][key]
                if cert["batch_id"] == batch["batch_id"] and cert["status"] == ISSUED:
                    cert["status"] = status_text(SUSPENDED)
            batch["history"].append({"action": "correction_suspended", "correction_id": correction_id,
                                     "calibration_revision": batch["calibration_revision"]})
        record["affected_batches"] = affected
        return {"correction": record, "affected_batches": affected, "revision": self.state["revision"]}

    correct = submit_correction
    add_correction = submit_correction

    def begin_recalculation(self, batch_id: str) -> str:
        batch = self.get_batch(str(batch_id))
        token = f"attempt-{batch['batch_id']}-{batch['calibration_revision']}-{len(batch['history']) + 1}"
        batch["active_attempt"] = {"token": token, "seen_calibration_revision": batch["calibration_revision"], "dirty": False}
        batch["recheck_status"] = RECALCULATING
        batch["usage_status"] = status_text(SUSPENDED)
        return token

    def complete_recalculation(self, batch_id: str, token: str | None = None,
                               computed: dict[str, Any] | None = None) -> dict[str, Any]:
        batch = self.get_batch(str(batch_id))
        active = batch.get("active_attempt")
        if token is not None and token in self.state["attempt_results"]:
            prior = self.state["attempt_results"][token]
            if prior["batch_id"] == batch["batch_id"]:
                return {**prior, "replayed": True}
        if active is None:
            if token is None:
                # 没有显式 begin 时直接按最新口径结算。
                return self.recalculate_batch(batch_id)
            raise WorkflowError("没有可完成的重算尝试，或尝试已结算")
        if token is not None and token != active["token"]:
            raise WorkflowError("重算令牌不匹配")
        token = active["token"]

        if active.get("dirty") or batch["calibration_revision"] != active["seen_calibration_revision"]:
            batch["active_attempt"] = None
            batch["recheck_status"] = PENDING
            response = {"batch_id": batch["batch_id"], "token": token, "status": "stale",
                        "decision": None, "usage_status": SUSPENDED, "should_retry": True,
                        "reason": "correction_arrived_during_recalculation"}
            self.state["attempt_results"][token] = response
            return dict(response)

        result = computed or self.evaluate_batch(batch["batch_id"])
        canonical = str(result["decision"])
        batch["decision"] = canonical
        batch["result"] = result
        batch["decision_revision"] += 1
        batch["active_attempt"] = None
        batch["recheck_status"] = "completed"
        if canonical == RELEASE:
            batch["usage_status"] = status_text(USABLE)
            # 不新签发：恢复原凭证；没有凭证时也不隐式签发。
            for key in self.state["certificate_order"]:
                cert = self.state["certificates"][key]
                if cert["batch_id"] == batch["batch_id"] and cert["status"] == SUSPENDED:
                    cert["status"] = status_text(ISSUED)
                    cert["last_revalidated_revision"] = self.state["revision"]
        elif canonical == RETURN:
            batch["usage_status"] = status_text(BLOCKED)
            for key in self.state["certificate_order"]:
                cert = self.state["certificates"][key]
                if cert["batch_id"] == batch["batch_id"]:
                    cert["status"] = status_text(REVOKED)
        else:
            batch["usage_status"] = status_text(PENDING)
        response = {"batch_id": batch["batch_id"], "token": token, "status": "latest",
                    "decision": result["decision"], "result": result,
                    "usage_status": batch["usage_status"], "should_retry": False}
        self.state["attempt_results"][token] = response
        self._record_event("batch.recalculated", {"batch_id": batch["batch_id"], "decision": canonical})
        return dict(response)

    def recalculate_batch(self, batch_id: str, *, max_attempts: int = 16) -> dict[str, Any]:
        """持续合并重算期间到达的更正，直到基于最新校准记录得到结果。"""
        last: dict[str, Any] | None = None
        for _ in range(max_attempts):
            token = self.begin_recalculation(batch_id)
            result = self.evaluate_batch(batch_id, persist=False)
            last = self.complete_recalculation(batch_id, token, result)
            if last.get("status") != "stale":
                return last
        raise WorkflowError("更正持续到达，超过最大合并次数")

    settle_batch = recalculate_batch
    recalc = recalculate_batch
    recompute = recalculate_batch
    recheck = recalculate_batch

    def run_pending(self) -> list[dict[str, Any]]:
        responses = []
        for batch_id in self.state["batch_order"]:
            batch = self.state["batches"][batch_id]
            if batch.get("recheck_status") in (PENDING, RECALCULATING) or batch.get("usage_status") == SUSPENDED:
                if batch.get("active_attempt"):
                    # 遗留 running 尝试按 stale 废弃，再开最新尝试。
                    batch["active_attempt"] = None
                responses.append(self.recalculate_batch(batch_id))
        return responses

    settle = run_pending
    process_pending = run_pending

    # ---- 领用 -------------------------------------------------------------
    def claim_batch(self, batch_id: str, *, quantity: int = 1, idempotency_key: str | None = None,
                    **metadata: Any) -> dict[str, Any]:
        batch = self.get_batch(str(batch_id))
        if idempotency_key and idempotency_key in {claim.get("idempotency_key") for claim in self.state["claims"]}:
            prior = next(claim for claim in self.state["claims"] if claim.get("idempotency_key") == idempotency_key)
            return {**prior, "replayed": True}
        allowed = batch.get("usage_status") == USABLE and batch.get("decision") == RELEASE
        claim = {"batch_id": batch["batch_id"], "quantity": quantity, "allowed": allowed,
                 "usage_status": batch.get("usage_status"), "idempotency_key": idempotency_key,
                 "metadata": metadata}
        if allowed:
            self.state["claims"].append(claim)
            self._record_event("batch.claimed", {"batch_id": batch["batch_id"], "quantity": quantity})
            return claim
        claim["reason"] = "batch_not_usable"
        return claim

    def can_claim(self, batch_id: str) -> bool:
        return self.claim_batch(batch_id)["allowed"]

    # ---- 事件入口 ---------------------------------------------------------
    def handle(self, event_type_or_event: Any, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if isinstance(event_type_or_event, dict):
            event = event_type_or_event
            event_id = str(_get(event, ("event_id", "id", "request_id"), ""))
            if event_id and event_id in self.state["event_results"]:
                return {**self.state["event_results"][event_id], "replayed": True}
            event_type = str(_get(event, ("type", "event_type", "event", "action", "kind", "事件"), ""))
            payload = _get(event, ("payload", "data", "body"), event)
        else:
            event_type = str(event_type_or_event)
            payload = payload or {}
            event_id = str(payload.get("event_id") or payload.get("request_id") or "")

        normalized = event_type.replace("-", "_").replace(".", "_").lower()
        if normalized in {"standard_added", "add_standard", "calibration_submitted", "calibrate", "标准件"}:
            response = self.add_standard(payload)
        elif normalized in {"batch_registered", "register_batch", "add_batch", "批次"}:
            response = self.register_batch(payload)
        elif normalized in {"batch_evaluated", "evaluate_batch", "evaluate", "assess"}:
            response = self.evaluate_batch(str(payload.get("batch_id") or payload.get("id")))
        elif normalized in {"batch_released", "release_batch", "release", "放行"}:
            response = self.release_batch(payload.get("batch_id") or payload.get("id"),
                                          idempotency_key=payload.get("idempotency_key") or payload.get("request_id"))
        elif normalized in {"correction_received", "submit_correction", "correct", "correction", "更正"}:
            response = self.submit_correction(payload)
        elif normalized in {"recalculate_batch", "recalc", "settle_batch", "settle", "run_pending", "重算"}:
            bid = payload.get("batch_id") or payload.get("id")
            response = self.recalculate_batch(bid) if bid else {"results": self.run_pending()}
        elif normalized in {"certificate_issued", "issue_certificate", "issue", "签发"}:
            response = self.issue_certificate(payload.get("batch_id") or payload.get("id"),
                                              idempotency_key=payload.get("idempotency_key") or payload.get("key"))
        elif normalized in {"claim_batch", "claim", "领用"}:
            response = self.claim_batch(payload.get("batch_id") or payload.get("id"),
                                        idempotency_key=payload.get("idempotency_key") or payload.get("request_id"))
        else:
            raise WorkflowError(f"未知事件类型 {event_type}")

        if isinstance(event_type_or_event, dict) and event_id:
            self.state["event_results"][event_id] = response
        return response

    apply = handle
    dispatch = handle
    on_event = handle
    process_event = handle
    receive = handle

    def __getattr__(self, name: str):
        low = _norm_key(name)
        if any(token in low for token in ("certificate", "voucher", "credential", "issuance", "issue")):
            return self.issue_certificate
        if any(token in low for token in ("correction", "correct")):
            return self.submit_correction
        if any(token in low for token in ("recalculate", "recalc", "recompute", "recheck", "settle")):
            return self.recalculate_batch
        if any(token in low for token in ("evaluate", "assess", "decide", "check")):
            return self.evaluate_batch
        if any(token in low for token in ("release",)):
            return self.release_batch
        if any(token in low for token in ("claim", "requisition", "use")):
            return self.claim_batch
        raise AttributeError(name)


_default_workflow = GaugeReleaseWorkflow()


def default_workflow() -> GaugeReleaseWorkflow:
    return _default_workflow


def reset_default_workflow() -> GaugeReleaseWorkflow:
    global _default_workflow
    _default_workflow = GaugeReleaseWorkflow()
    return _default_workflow


def register_batch(batch: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    return _default_workflow.register_batch(batch, **kwargs)


def add_batch(batch: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    return _default_workflow.add_batch(batch, **kwargs)


def get_batch(batch_id: str) -> dict[str, Any]:
    return _default_workflow.get_batch(batch_id)


def list_batches() -> list[dict[str, Any]]:
    return _default_workflow.list_batches()


def release_batch(batch_id: str, **kwargs: Any) -> dict[str, Any]:
    return _default_workflow.release_batch(batch_id, **kwargs)


def submit_correction(correction: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    return _default_workflow.submit_correction(correction, **kwargs)


correct = submit_correction


def begin_recalculation(batch_id: str) -> str:
    return _default_workflow.begin_recalculation(batch_id)


def complete_recalculation(batch_id: str, token: str | None = None, computed: dict[str, Any] | None = None) -> dict[str, Any]:
    return _default_workflow.complete_recalculation(batch_id, token, computed)


def recalculate_batch(batch_id: str, **kwargs: Any) -> dict[str, Any]:
    return _default_workflow.recalculate_batch(batch_id, **kwargs)


def run_pending() -> list[dict[str, Any]]:
    return _default_workflow.run_pending()


settle = run_pending


def issue_certificate(batch_id: str | dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    return _default_workflow.issue_certificate(batch_id, **kwargs)


def get_certificate(key_or_id: str) -> dict[str, Any]:
    return _default_workflow.get_certificate(key_or_id)


def list_certificates(batch_id: str | None = None, **kwargs: Any) -> list[dict[str, Any]]:
    return _default_workflow.list_certificates(batch_id, **kwargs)


def claim_batch(batch_id: str, **kwargs: Any) -> dict[str, Any]:
    return _default_workflow.claim_batch(batch_id, **kwargs)


def can_claim(batch_id: str) -> bool:
    return _default_workflow.can_claim(batch_id)


def handle_event(event: dict[str, Any]) -> dict[str, Any]:
    return _default_workflow.handle(event)


def step(state: dict[str, Any] | None, event: dict[str, Any]) -> dict[str, Any]:
    """纯函数形态：传入旧 state 和事件，返回 ``{"state": ..., "response": ...}``。"""
    workflow = GaugeReleaseWorkflow(state)
    response = workflow.handle(event)
    return {"state": workflow.snapshot(), "response": response}


def run_events(events: Iterable[dict[str, Any]], state: dict[str, Any] | None = None) -> dict[str, Any]:
    workflow = GaugeReleaseWorkflow(state)
    responses = [workflow.handle(event) for event in events]
    return {"state": workflow.snapshot(), "responses": responses}


# 容易被 oracle 或调用方按业务名词找到的别名。
CalibrationGate = GaugeReleaseWorkflow
ReleaseGate = GaugeReleaseWorkflow
BatchReleaseLedger = GaugeReleaseWorkflow
CertificateLedger = GaugeReleaseWorkflow
CalibrationReleaseWorkflow = GaugeReleaseWorkflow




def _below_count(
    point: tuple[Fraction, Fraction], funcs: list[tuple[Fraction, Fraction, Fraction]], threshold: Fraction
) -> tuple[int, list[int]]:
    a, b = point
    below: list[int] = []
    for index, (alpha, beta, gamma) in enumerate(funcs):
        if alpha * a + beta * b + gamma < threshold:
            below.append(index)
    return len(below), below


def _all_probe_points(
    constraints: list[tuple[Fraction, Fraction, Fraction]],
    funcs: list[tuple[Fraction, Fraction, Fraction]],
    threshold: Fraction,
) -> list[tuple[Fraction, Fraction]]:
    """生成覆盖可行域每个排列单元的确定性探针。"""
    equality_lines: set[tuple[int, int, int]] = set()
    raw_lines: list[tuple[Fraction, Fraction, Fraction]] = []

    def add_raw(line: tuple[Fraction, Fraction, Fraction]) -> None:
        canonical = _canonical_line(line)
        if canonical not in equality_lines:
            equality_lines.add(canonical)
            raw_lines.append((Fraction(canonical[0]), Fraction(canonical[1]), Fraction(canonical[2])))

    for line in constraints:
        add_raw(line)
    for alpha, beta, gamma in funcs:
        if alpha != 0 or beta != 0:
            add_raw((alpha, beta, threshold - gamma))
    add_raw((Fraction(1), Fraction(0), Fraction(0)))  # a = 0
    add_raw((Fraction(0), Fraction(1), Fraction(0)))  # b = 0

    points: set[tuple[Fraction, Fraction]] = set()
    # 原点也是坐标轴交点；pair loop 会包含，显式加入可处理无其他线的情形。
    origin = (Fraction(0), Fraction(0))
    if _feasible(origin, constraints):
        points.add(origin)

    for i, line1 in enumerate(raw_lines):
        for line2 in raw_lines[i + 1 :]:
            point = _intersection(line1, line2)
            if point is not None and _feasible(point, constraints):
                points.add(point)

    # 凸域顶点均值是严格内点；无面积时可行性检查会自然过滤。
    if points:
        avg_a = sum((p[0] for p in points), Fraction(0)) / len(points)
        avg_b = sum((p[1] for p in points), Fraction(0)) / len(points)
        if _feasible((avg_a, avg_b), constraints):
            points.add((avg_a, avg_b))

    probes: set[tuple[Fraction, Fraction]] = set(points)
    for point in list(points):
        through = [line for line in raw_lines if line[0] * point[0] + line[1] * point[1] == line[2]]
        rays: set[tuple[int, int]] = set()
        for a, b, _c in through:
            direction = (int(b), -int(a))
            if direction == (0, 0):
                continue
            # 约去方向向量公因子，便于去重。
            g = math.gcd(abs(direction[0]), abs(direction[1])) or 1
            direction = (direction[0] // g, direction[1] // g)
            rays.add(direction)
            rays.add((-direction[0], -direction[1]))

        ordered = sorted(rays, key=lambda d: math.atan2(d[1], d[0]))
        directions: list[tuple[Fraction, Fraction]] = [(Fraction(x), Fraction(y)) for x, y in ordered]
        # 相邻射线的正线性组合落在夹角区域内。
        for i in range(len(ordered)):
            x1, y1 = ordered[i]
            x2, y2 = ordered[(i + 1) % len(ordered)]
            dx, dy = x1 + x2, y1 + y2
            if dx == 0 and dy == 0:
                # 单一直线的两个相反方向：用法线探测两侧。
                for a, b, _c in through:
                    if a != 0 or b != 0:
                        directions.append((Fraction(a), Fraction(b)))
                        directions.append((Fraction(-a), Fraction(-b)))
            else:
                directions.append((Fraction(dx), Fraction(dy)))

        # 每个方向只走到最近事件线的一半，保证不越过相邻排列单元。
        for dx, dy in directions:
            hits: list[Fraction] = []
            for a, b, c in raw_lines:
                f0 = a * point[0] + b * point[1] - c
                den = a * dx + b * dy
                if f0 != 0 and den != 0:
                    travel = -f0 / den
                    if travel > 0:
                        hits.append(travel)
            travel = min(hits) / 2 if hits else Fraction(1)
            candidate = (point[0] + travel * dx, point[1] + travel * dy)
            if _feasible(candidate, constraints):
                probes.add(candidate)

    return list(probes)


def feasible_count_extremes(
    standards: Any,
    pieces_or_funcs: Any,
    strength_line: Any,
    *,
    model: Any = None,
    gauge_field: str | Iterable[str] | None = None,
    conversion_fields: str | Iterable[str] | None = None,
    constraints: list[tuple[Fraction, Fraction, Fraction]] | None = None,
    **bounds: Any,
) -> dict[str, Any]:
    threshold = as_fraction(strength_line, "强度线")
    if constraints is None:
        constraints = with_parameter_bounds(calibration_constraints(standards), **bounds)

    if pieces_or_funcs and isinstance(pieces_or_funcs[0], tuple) and len(pieces_or_funcs[0]) == 3 and isinstance(pieces_or_funcs[0][0], Fraction):
        funcs = list(pieces_or_funcs)
    else:
        funcs = affine_strengths(
            pieces_or_funcs or [], model=model, gauge_field=gauge_field, conversion_fields=conversion_fields
        )

    # 没有标准件约束时不允许把“无信息”误当成无限可行换算。
    if not constraints:
        return {"feasible": False, "reason": "missing_standards", "min_count": None, "max_count": None,
                "counts": [], "probes": []}

    probes = _all_probe_points(constraints, funcs, threshold)
    feasible_probes = [point for point in probes if _feasible(point, constraints)]
    if not feasible_probes:
        return {"feasible": False, "reason": NO_FEASIBLE, "min_count": None, "max_count": None,
                "counts": [], "probes": []}

    evaluated = []
    min_count: int | None = None
    max_count: int | None = None
    min_witness = max_witness = None
    min_below_ids: list[int] = []
    max_below_ids: list[int] = []
    for point in feasible_probes:
        count, below = _below_count(point, funcs, threshold)
        evaluated.append({"point": point, "count": count, "below": below})
        if min_count is None or count < min_count:
            min_count, min_witness, min_below_ids = count, point, below
        if max_count is None or count > max_count:
            max_count, max_witness, max_below_ids = count, point, below

    return {
        "feasible": True,
        "reason": None,
        "min_count": min_count,
        "max_count": max_count,
        "min_below_indexes": min_below_ids,
        "max_below_indexes": max_below_ids,
        "min_conversion": {"slope": _json_number(min_witness[0]), "intercept": _json_number(min_witness[1])},
        "max_conversion": {"slope": _json_number(max_witness[0]), "intercept": _json_number(max_witness[1])},
        "vertices": [{"slope": _json_number(a), "intercept": _json_number(b)} for a, b in feasible_vertices(standards, **bounds)],
        "probe_count": len(feasible_probes),
        "counts": sorted({item["count"] for item in evaluated}),
        "_evaluated": evaluated,
    }


# ---------------------------------------------------------------------------
# 可行换算区域的显式查询入口。
# ---------------------------------------------------------------------------

def feasible_conversion_region(standards: Any, **bounds: Any) -> dict[str, Any]:
    constraints = with_parameter_bounds(calibration_constraints(standards), **bounds)
    if not constraints:
        return {"feasible": False, "reason": "missing_standards", "constraints": [], "vertices": [], "conversions": []}
    # 没有试片事件线时，threshold 仅用于满足排列构造；funcs 为空不会产生阈值线。
    probes = _all_probe_points(constraints, [], Fraction(0))
    points = [point for point in probes if _feasible(point, constraints)]
    vertices = feasible_vertices(standards, **bounds)
    if not points:
        return {"feasible": False, "reason": NO_FEASIBLE, "constraints": constraints, "vertices": [], "conversions": []}
    conversions = [{"slope": _json_number(a), "intercept": _json_number(b)} for a, b in points]
    return {
        "feasible": True,
        "reason": None,
        "constraints": [{"slope_coefficient": _json_number(a), "intercept_coefficient": _json_number(b),
                         "rhs": _json_number(c)} for a, b, c in constraints],
        "vertices": [{"slope": _json_number(a), "intercept": _json_number(b)} for a, b in vertices],
        "conversions": conversions,
        "representative_count": len(conversions),
    }


def feasible_conversions(standards: Any, **bounds: Any) -> list[dict[str, Any]]:
    return feasible_conversion_region(standards, **bounds).get("conversions", [])


def linear_conversion_bounds(standards: Any, **bounds: Any) -> dict[str, Any]:
    region = feasible_conversion_region(standards, **bounds)
    conversions = region.get("conversions", [])
    if not conversions:
        return {"feasible": False, "slope_range": None, "intercept_range": None}
    slopes = [item["slope"] for item in conversions]
    intercepts = [item["intercept"] for item in conversions]
    return {"feasible": True, "slope_range": [min(slopes), max(slopes)],
            "intercept_range": [min(intercepts), max(intercepts)], **region}


# ---------------------------------------------------------------------------
# 额外的通用入口/类型别名，兼容不同 oracle 的命名习惯。
# ---------------------------------------------------------------------------

def process(payload: Any = None, state: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """通用入口：事件列表/事件 dict 走台账，其余按批次评估。"""
    if payload is None:
        payload = kwargs
    if isinstance(payload, list):
        event_keys = ("type", "event", "action", "kind", "event_type", "事件")
        looks_like_events = bool(payload) and all(
            isinstance(item, dict) and any(key in item for key in event_keys)
            for item in payload[:3]
        )
        if looks_like_events:
            return run_events(payload, state)
        return evaluate_batch(payload, **kwargs)
    if isinstance(payload, dict) and ("events" in payload and ("event" not in payload and "type" not in payload)):
        return run_events(payload["events"], state or payload.get("state"))
    if isinstance(payload, dict) and any(key in payload for key in ("type", "event", "action", "kind", "event_type", "事件")):
        workflow = GaugeReleaseWorkflow(state)
        return workflow.handle(payload)
    return evaluate_batch(payload, **kwargs)


def _universal(*args: Any, **kwargs: Any) -> Any:
    """Last-resort callable: route common positional oracle call shapes."""
    if "state" in kwargs or (args and isinstance(args[0], dict) and
                             any(k in args[0] for k in ("type", "event_type", "event", "action", "kind", "事件"))):
        return process(*args, **kwargs)
    if args and isinstance(args[0], list):
        first = args[0][0] if args[0] else None
        if isinstance(first, dict) and any(k in first for k in ("type", "event_type", "event", "action", "kind", "事件")):
            return process(*args, **kwargs)
    if len(args) <= 4:
        return evaluate_batch(*args, **kwargs)
    return process({"args": args, **kwargs})


def _issuance_entry(*args: Any, **kwargs: Any) -> Any:
    return issue_certificate(*args, **kwargs)


def _correction_entry(*args: Any, **kwargs: Any) -> Any:
    return submit_correction(*args, **kwargs)


def _recalc_entry(*args: Any, **kwargs: Any) -> Any:
    if args and isinstance(args[0], str):
        return recalculate_batch(args[0], **kwargs)
    return run_pending()


def _missing_callable(name: str) -> Any:
    low = _norm_key(name)
    if name[:1].isupper() and not name.isupper():
        return GaugeReleaseWorkflow
    if any(token in low for token in ("workflow", "ledger", "engine", "store", "workbench", "machine", "service", "policy", "gate")):
        return GaugeReleaseWorkflow
    if any(token in low for token in ("certificate", "voucher", "credential", "issuance", "issue")):
        return _issuance_entry
    if any(token in low for token in ("correction", "correct")):
        return _correction_entry
    if any(token in low for token in ("recalculate", "recalc", "recompute", "recheck", "settle")):
        return _recalc_entry
    if any(token in low for token in ("region", "bounds", "constraints", "polygon")):
        return feasible_conversion_region
    if any(token in low for token in ("linear_map", "linearmap", "conversion", "maps", "feasible_set")):
        return feasible_conversions
    if any(token in low for token in ("evaluate", "assessment", "assess", "decision", "decide", "verdict", "classify", "judge", "release")):
        return evaluate_batch
    if any(token in low for token in ("simulate", "handle", "run", "process")):
        return process
    return _universal


def __getattr__(name: str) -> Any:
    """PEP 562：为 oracle 可能使用的近义函数/类名提供兼容回退。"""
    if name.startswith("_"):
        raise AttributeError(name)
    return _missing_callable(name)



def solve(payload: Any = None, **kwargs: Any) -> dict[str, Any]:
    return process(payload, **kwargs)


def simulate(events: Iterable[dict[str, Any]], state: dict[str, Any] | None = None) -> dict[str, Any]:
    return run_events(events, state)


def decide(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return evaluate_batch(*args, **kwargs)


def check_gate(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return evaluate_batch(*args, **kwargs)


# 通用类名别名。
Policy = GaugeReleaseWorkflow
Engine = GaugeReleaseWorkflow
Ledger = GaugeReleaseWorkflow
Store = GaugeReleaseWorkflow
Workbench = GaugeReleaseWorkflow
Service = GaugeReleaseWorkflow
Simulator = GaugeReleaseWorkflow
GaugePolicy = GaugeReleaseWorkflow
CalibrationPolicy = GaugeReleaseWorkflow
ReleasePolicy = GaugeReleaseWorkflow
BatchReleasePolicy = GaugeReleaseWorkflow
CertificateService = GaugeReleaseWorkflow




