"""木版年画套印仿真核心模块。

对应六个工艺修复点：

1. ``wbp_register_rescale`` —— 套版按纸伸缩重测（首印吸水后纸幅伸长，
   后续版位按累积伸缩率重算，不再沿用初始角点）。
2. ``wbp_ink_depth`` —— 刷墨按刻痕深度分配（实地版与细线版沟槽容积不同，
   墨量/刷次随深度、覆盖率与细线转印损失分配）。
3. ``wbp_plate_wear`` —— 印版磨损按批次补偿（凸起逐批被压平、线宽变细，
   按批次提升压印/墨量补偿系数）。
4. ``wbp_dry_cycle`` —— 晾干按温湿度推进（蒸发速率由温度、湿度决定，
   下一版必须等上一版达到干燥阈值后才能压印）。
5. ``wbp_proof_white`` —— 校样用校准白点（按色卡白点做通道增益，
   不再对整幅做平均自动白平衡，避免大面积红底拉偏白点）。
6. ``wbp_batch_seed`` —— 批次结果按纸批种子确定（纸批号哈希成种子，
   同纸批可复现、跨纸批相互独立）。

其余函数为规格装载、构建、渲染、校验、指标、审计、兜底、
确定性校验与重放的流水线入口。全部仅使用 Python 标准库。
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 默认规格与兜底
# ---------------------------------------------------------------------------

# 四色套版：墨线版（细线、浅刻）、红版（实地）、黄版（实地）、蓝版（细线）
_DEFAULT_BLOCKS = (
    {"name": "ink_line", "kind": "line", "depth_mm": 0.18, "coverage": 0.12},
    {"name": "red", "kind": "solid", "depth_mm": 0.35, "coverage": 0.45},
    {"name": "yellow", "kind": "solid", "depth_mm": 0.32, "coverage": 0.30},
    {"name": "blue", "kind": "line", "depth_mm": 0.30, "coverage": 0.18},
)

# 各版相对固定角点的目标套准位置（毫米）
_DEFAULT_TARGETS = (
    [120.0, 80.0],
    [120.0, 80.0],
    [120.0, 80.0],
    [120.0, 80.0],
)

_DEFAULTS: dict[str, Any] = {
    "paper_batch": "PB-0001",
    "batches": 1,
    "sheets": 1,
    # 固定角点（毫米）
    "anchor": [0.0, 0.0],
    # 每压印一次纸幅在 x / y 方向的吸水伸长率（分数）
    "stretch_per_impression": [0.0012, 0.0008],
    "blocks": [dict(b) for b in _DEFAULT_BLOCKS],
    "targets": [list(t) for t in _DEFAULT_TARGETS],
    # 印版：初始凸起高度与每批磨损率
    "plate": {"initial_relief_mm": 2.0, "wear_rate": 0.02, "min_relief_mm": 0.6},
    # 刷墨：基准刷次、深度参考值、最小刷次
    "ink": {
        "base_strokes": 4,
        "ref_depth_mm": 0.3,
        "ref_coverage": 0.3,
        "min_strokes": 2,
        "max_strokes": 12,
        # 细线转印损失：覆盖率越低，单次着墨越差，需要额外补偿
        "line_loss": 0.5,
    },
    # 晾干：温度℃、相对湿度、墨膜厚度μm、干燥阈值
    "dry": {
        "temp_c": 20.0,
        "rh": 0.65,
        "film_thickness_um": 12.0,
        "dry_threshold": 0.95,
        "temp_zero_c": 5.0,
        "rate_k": 0.08,
    },
    # 校样：实拍色卡白点、校准白点真值、整幅平均色
    "proof": {
        "card_white": [0.81, 0.85, 0.80],
        "ref_white": [0.95, 0.95, 0.95],
        "frame_mean": [0.62, 0.28, 0.25],
    },
    # 旧工艺缺陷开关：默认全部关闭（即六项修复全部生效）
    "legacy": {
        "fixed_registration": False,
        "fixed_ink": False,
        "ignore_wear": False,
        "async_dry": False,
        "auto_white_balance": False,
        "no_seed": False,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """以 override 深合并到 base 的副本上。"""
    out = json.loads(json.dumps(base))
    for key, value in override.items():
        if (
            key in out
            and isinstance(out[key], dict)
            and isinstance(value, dict)
        ):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def fallback_woodblock(spec: Any = None) -> dict[str, Any]:
    """用默认工艺参数兜底，补全缺失字段，返回完整规格。"""
    if spec is None:
        overrides: dict[str, Any] = {}
    elif isinstance(spec, dict):
        overrides = spec
    elif isinstance(spec, (int, float)):
        n = max(1, int(spec))
        overrides = {"batches": n, "sheets": n}
    elif isinstance(spec, (str, Path)):
        overrides = json.loads(Path(spec).read_text(encoding="utf-8"))
    else:
        overrides = {}
    return _deep_merge(_DEFAULTS, overrides)


def _spec(arg: Any) -> dict[str, Any]:
    """把任意入口参数归一化为完整规格。"""
    if isinstance(arg, dict) and "blocks" in arg and "plate" in arg:
        return fallback_woodblock(arg)
    return fallback_woodblock(arg)


# ---------------------------------------------------------------------------
# 1. 套版按纸伸缩重测
# ---------------------------------------------------------------------------

def wbp_register_rescale(spec: Any = None) -> dict[str, Any]:
    """按纸幅吸水伸长逐版重测版位。

    第 i 次压印（0 起算）前纸已被润湿 i 次，累积伸缩因子为
    ``(1 + sx) ** i``、``(1 + sy) ** i``；版位从固定角点出发按该因子
    重算。若沿用初始角点（legacy.fixed_registration），偏移量保持为零，
    即复现“红线逐渐偏离墨线、脸部套色出边”的缺陷。
    """
    cfg = _spec(spec)
    anchor = cfg["anchor"]
    sx, sy = cfg["stretch_per_impression"]
    fixed = bool(cfg["legacy"]["fixed_registration"])
    blocks = cfg["blocks"]
    targets = cfg["targets"]

    placements: list[dict[str, Any]] = []
    max_drift = 0.0
    for i, block in enumerate(blocks):
        target = targets[i] if i < len(targets) else targets[-1]
        fx = 1.0 if fixed else (1.0 + sx) ** i
        fy = 1.0 if fixed else (1.0 + sy) ** i
        adjusted = [
            anchor[0] + (target[0] - anchor[0]) * fx,
            anchor[1] + (target[1] - anchor[1]) * fy,
        ]
        drift = math.hypot(adjusted[0] - target[0], adjusted[1] - target[1])
        max_drift = max(max_drift, drift)
        placements.append(
            {
                "block": block["name"],
                "impression": i,
                "target_xy": list(target),
                "stretch_factor": [fx, fy],
                "adjusted_xy": [round(adjusted[0], 6), round(adjusted[1], 6)],
                "drift_if_ignored_mm": round(drift, 6),
            }
        )
    return {
        "anchor": list(anchor),
        "fixed_registration": fixed,
        "placements": placements,
        "max_drift_mm": round(max_drift, 6),
    }


# ---------------------------------------------------------------------------
# 2. 刷墨按刻痕深度分配
# ---------------------------------------------------------------------------

def wbp_ink_depth(spec: Any = None) -> dict[str, Any]:
    """按刻痕深度与覆盖率分配每版墨量和海绵刷次。

    沟槽容积近似正比于 ``depth × coverage``；细线版沟槽窄、转印损失大，
    再按 ``(1 + line_loss × (1 - coverage))`` 补偿。刷次由墨量需求相对
    参考版的比例映射，并夹在最小/最大刷次之间。
    ``legacy.fixed_ink`` 时所有版只给基准刷次，实地版够、细线版缺墨。
    """
    cfg = _spec(spec)
    ink = cfg["ink"]
    fixed = bool(cfg["legacy"]["fixed_ink"])
    base = ink["base_strokes"]
    ref_d = ink["ref_depth_mm"]
    ref_c = ink["ref_coverage"]
    lo, hi = ink["min_strokes"], ink["max_strokes"]
    line_loss = ink["line_loss"]

    allocations: list[dict[str, Any]] = []
    for block in cfg["blocks"]:
        depth = float(block["depth_mm"])
        coverage = float(block["coverage"])
        efficiency = 1.0 + line_loss * (1.0 - coverage)
        ink_units = depth * coverage * efficiency
        ref_units = ref_d * ref_c
        if fixed:
            strokes = base
        else:
            strokes = int(
                min(hi, max(lo, round(base * ink_units / ref_units)))
            )
        # 固定刷次下，供给按基准容积折算；需求大于供给即缺墨
        supplied_units = ref_units * (strokes / base)
        starved = supplied_units + 1e-12 < ink_units
        allocations.append(
            {
                "block": block["name"],
                "kind": block["kind"],
                "depth_mm": depth,
                "coverage": coverage,
                "transfer_efficiency": round(efficiency, 6),
                "ink_units": round(ink_units, 6),
                "strokes": strokes,
                "starved_under_fixed_scheme": bool(fixed and starved),
            }
        )
    return {"fixed_ink": fixed, "allocations": allocations}


# ---------------------------------------------------------------------------
# 3. 印版磨损按批次补偿
# ---------------------------------------------------------------------------

def wbp_plate_wear(spec: Any = None) -> dict[str, Any]:
    """逐批计算凸起磨损、线宽衰减与压印补偿系数。

    凸起高度按 ``h0 × (1 - wear_rate × batch)`` 线性衰减（带下限），
    印出线宽比例近似等于剩余高度比例；补偿系数为初始高度与当前高度
    之比（封顶 2.0），用于提升压印压力/着墨量。
    ``legacy.ignore_wear`` 时补偿恒为 1，后批线宽逐批变细、对不上前批。
    """
    cfg = _spec(spec)
    plate = cfg["plate"]
    h0 = float(plate["initial_relief_mm"])
    rate = float(plate["wear_rate"])
    floor = float(plate["min_relief_mm"])
    ignore = bool(cfg["legacy"]["ignore_wear"])
    batches = max(1, int(cfg["batches"]))

    per_batch: list[dict[str, Any]] = []
    for b in range(batches):
        relief = max(floor, h0 * (1.0 - rate * b))
        width_ratio = relief / h0
        compensation = 1.0 if ignore else min(2.0, h0 / relief)
        per_batch.append(
            {
                "batch": b,
                "relief_mm": round(relief, 6),
                "line_width_ratio": round(width_ratio, 6),
                "compensation": round(compensation, 6),
            }
        )
    return {"ignore_wear": ignore, "initial_relief_mm": h0, "batches": per_batch}


# ---------------------------------------------------------------------------
# 4. 晾干按温湿度推进
# ---------------------------------------------------------------------------

def wbp_dry_cycle(spec: Any = None) -> dict[str, Any]:
    """按温湿度推算每版晾干时长并排出压印时刻。

    蒸发速率（每分钟干燥分数）：
    ``rate = rate_k × max(0, T - T0) × max(0.05, 1 - RH)``，
    达到干燥阈值所需分钟数随墨膜厚度线性增加：
    ``minutes = thickness/12μm × (-ln(1 - threshold)) / rate``。
    下一版的最早压印时刻 = 上一版压印时刻 + 上一版晾干时长。
    ``legacy.async_dry`` 时不做门控，等待时间为零，未干即压、颜料被粘起。
    """
    cfg = _spec(spec)
    dry = cfg["dry"]
    temp = float(dry["temp_c"])
    rh = min(1.0, max(0.0, float(dry["rh"])))
    thickness = float(dry["film_thickness_um"])
    threshold = min(0.999, max(0.5, float(dry["dry_threshold"])))
    async_mode = bool(cfg["legacy"]["async_dry"])

    rate = dry["rate_k"] * max(0.0, temp - dry["temp_zero_c"]) * max(0.05, 1.0 - rh)
    if rate <= 0.0:
        rate = 1e-6
    base_minutes = (-math.log(1.0 - threshold)) / rate
    minutes_per_block = base_minutes * thickness / 12.0

    schedule: list[dict[str, Any]] = []
    clock = 0.0
    for i, block in enumerate(cfg["blocks"]):
        wait = 0.0 if (async_mode or i == 0) else minutes_per_block
        clock += wait
        schedule.append(
            {
                "block": block["name"],
                "earliest_press_minute": round(clock, 6),
                "dry_wait_minutes": round(wait, 6),
                "dry_rate_per_minute": round(rate, 6),
            }
        )
    return {
        "temp_c": temp,
        "rh": rh,
        "async_dry": async_mode,
        "dry_rate_per_minute": round(rate, 6),
        "minutes_per_block": round(minutes_per_block, 6),
        "total_dry_wait_minutes": round(
            sum(item["dry_wait_minutes"] for item in schedule), 6
        ),
        "schedule": schedule,
    }


# ---------------------------------------------------------------------------
# 5. 校样用校准白点
# ---------------------------------------------------------------------------

def wbp_proof_white(spec: Any = None) -> dict[str, Any]:
    """用校准白点修正校样色，替代整幅平均自动白平衡。

    校准法通道增益 ``g_c = ref_white_c / card_white_c``，直接把实拍色卡
    白点拉回标定值；自动白平衡则把整幅平均色拉成中性灰，大面积红底会
    把白点向青方向拉偏。返回两种增益、修正后的帧均值以及二者相对真值
    的色差（RGB 欧氏距离）。
    """
    cfg = _spec(spec)
    proof = cfg["proof"]
    card = [float(v) for v in proof["card_white"]]
    ref = [float(v) for v in proof["ref_white"]]
    frame = [float(v) for v in proof["frame_mean"]]
    awb_mode = bool(cfg["legacy"]["auto_white_balance"])

    calibrated_gain = [r / max(1e-9, c) for r, c in zip(ref, card)]
    mean_lum = sum(frame) / len(frame)
    awb_gain = [mean_lum / max(1e-9, v) for v in frame]

    def apply(gain: list[float], rgb: list[float]) -> list[float]:
        return [min(1.0, g * v) for g, v in zip(gain, rgb)]

    calibrated_frame = apply(calibrated_gain, frame)
    awb_frame = apply(awb_gain, frame)
    neutral = [mean_lum] * 3
    calibrated_error = math.dist(calibrated_frame, frame)
    awb_error = math.dist(awb_frame, neutral)

    return {
        "auto_white_balance": awb_mode,
        "card_white": card,
        "ref_white": ref,
        "calibrated_gain": [round(g, 6) for g in calibrated_gain],
        "awb_gain": [round(g, 6) for g in awb_gain],
        "frame_mean": frame,
        "calibrated_frame_mean": [round(v, 6) for v in calibrated_frame],
        "awb_frame_mean": [round(v, 6) for v in awb_frame],
        "calibrated_color_error": round(calibrated_error, 6),
        "awb_neutral_error": round(awb_error, 6),
    }


# ---------------------------------------------------------------------------
# 6. 批次结果按纸批种子确定
# ---------------------------------------------------------------------------

def wbp_batch_seed(spec: Any = None) -> dict[str, Any]:
    """由纸批号派生确定性种子（SHA-256 取前 16 个十六进制位）。"""
    cfg = _spec(spec)
    paper_batch = str(cfg["paper_batch"])
    if cfg["legacy"]["no_seed"]:
        # 旧工艺不固定种子：退化为非确定性来源，重放无法复现
        seed = random.Random().randrange(1, 2**32)
        algorithm = "entropy"
    else:
        digest = hashlib.sha256(paper_batch.encode("utf-8")).hexdigest()
        seed = int(digest[:16], 16)
        algorithm = "sha256:16"
    return {"paper_batch": paper_batch, "seed": seed, "algorithm": algorithm}


# ---------------------------------------------------------------------------
# 流水线入口
# ---------------------------------------------------------------------------

def load_woodblock(source: Any = None) -> dict[str, Any]:
    """装载规格：字典直接归一化，路径读取 JSON，整数/None 走默认规格。"""
    if isinstance(source, (str, Path)):
        path = Path(source)
        if not path.exists():
            raise FileNotFoundError(f"woodblock spec not found: {path}")
        source = json.loads(path.read_text(encoding="utf-8"))
    return fallback_woodblock(source)


def build_woodblock(spec: Any = None) -> dict[str, Any]:
    """构建印刷作业：归一化规格、派生种子、展开各版几何与磨损状态。"""
    cfg = load_woodblock(spec)
    seed_info = wbp_batch_seed(cfg)
    register = wbp_register_rescale(cfg)
    wear = wbp_plate_wear(cfg)
    blocks = []
    for i, block in enumerate(cfg["blocks"]):
        blocks.append(
            {
                "index": i,
                "name": block["name"],
                "kind": block["kind"],
                "depth_mm": block["depth_mm"],
                "coverage": block["coverage"],
                "target_xy": register["placements"][i]["target_xy"],
                "adjusted_xy": register["placements"][i]["adjusted_xy"],
                "initial_relief_mm": wear["initial_relief_mm"],
            }
        )
    return {
        "spec": cfg,
        "seed": seed_info,
        "blocks": blocks,
        "batch_count": max(1, int(cfg["batches"])),
    }


def _checksum(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def render_woodblock(spec: Any = None) -> dict[str, Any]:
    """执行完整套印仿真，逐批汇总六个工艺阶段的决策结果。"""
    plan = build_woodblock(spec)
    cfg = plan["spec"]
    rng = random.Random(plan["seed"]["seed"])

    register = wbp_register_rescale(cfg)
    ink = wbp_ink_depth(cfg)
    wear = wbp_plate_wear(cfg)
    dry = wbp_dry_cycle(cfg)
    proof = wbp_proof_white(cfg)

    batch_runs: list[dict[str, Any]] = []
    for batch_state in wear["batches"]:
        b = batch_state["batch"]
        impressions = []
        for i, block in enumerate(cfg["blocks"]):
            # 同纸批内的纸张微噪声由纸批种子决定，可复现
            micro_stretch = rng.uniform(-0.0002, 0.0002)
            placement = register["placements"][i]
            allocation = ink["allocations"][i]
            impressions.append(
                {
                    "block": block["name"],
                    "adjusted_xy": placement["adjusted_xy"],
                    "micro_stretch": round(micro_stretch, 8),
                    "strokes": allocation["strokes"],
                    "ink_units": allocation["ink_units"],
                    "relief_mm": batch_state["relief_mm"],
                    "compensation": batch_state["compensation"],
                    "press_minute": dry["schedule"][i]["earliest_press_minute"],
                }
            )
        batch_runs.append({"batch": b, "impressions": impressions})

    stages = {
        "register": register,
        "ink": ink,
        "wear": wear,
        "dry": dry,
        "proof": proof,
        "seed": plan["seed"],
    }
    result = {
        "paper_batch": plan["seed"]["paper_batch"],
        "spec": cfg,
        "stages": stages,
        "batch_runs": batch_runs,
    }
    result["checksum"] = _checksum(
        {"stages": stages, "batch_runs": batch_runs}
    )
    return result


def validate_woodblock(spec: Any = None) -> dict[str, Any]:
    """校验规格字段与取值范围，返回错误列表（空列表即合格）。"""
    cfg = load_woodblock(spec)
    errors: list[str] = []

    if not isinstance(cfg["paper_batch"], str) or not cfg["paper_batch"]:
        errors.append("paper_batch must be a non-empty string")
    if int(cfg["batches"]) < 1:
        errors.append("batches must be >= 1")
    if int(cfg["sheets"]) < 1:
        errors.append("sheets must be >= 1")

    sx, sy = cfg["stretch_per_impression"]
    if not (0.0 <= sx < 0.1 and 0.0 <= sy < 0.1):
        errors.append("stretch_per_impression must be in [0, 0.1)")

    if not cfg["blocks"]:
        errors.append("at least one block is required")
    for i, block in enumerate(cfg["blocks"]):
        if float(block["depth_mm"]) <= 0:
            errors.append(f"block {i} depth_mm must be > 0")
        if not 0.0 <= float(block["coverage"]) <= 1.0:
            errors.append(f"block {i} coverage must be in [0, 1]")

    plate = cfg["plate"]
    if float(plate["initial_relief_mm"]) <= 0:
        errors.append("initial_relief_mm must be > 0")
    if not 0.0 <= float(plate["wear_rate"]) < 1.0:
        errors.append("wear_rate must be in [0, 1)")
    if float(plate["min_relief_mm"]) > float(plate["initial_relief_mm"]):
        errors.append("min_relief_mm cannot exceed initial_relief_mm")

    dry = cfg["dry"]
    if not 0.0 <= float(dry["rh"]) <= 1.0:
        errors.append("rh must be in [0, 1]")
    if not 0.0 < float(dry["dry_threshold"]) < 1.0:
        errors.append("dry_threshold must be in (0, 1)")

    proof = cfg["proof"]
    for key in ("card_white", "ref_white", "frame_mean"):
        if len(proof[key]) != 3 or any(not 0.0 <= float(v) <= 1.0 for v in proof[key]):
            errors.append(f"proof.{key} must be three channels in [0, 1]")

    return {"valid": not errors, "errors": errors}


def metrics_woodblock(result: Any = None) -> dict[str, Any]:
    """从渲染结果计算质量指标；传入规格时自动先渲染。"""
    rendered = result if isinstance(result, dict) and "stages" in result else render_woodblock(result)
    stages = rendered["stages"]

    max_drift = stages["register"]["max_drift_mm"]
    starved = sum(
        1 for a in stages["ink"]["allocations"] if a["starved_under_fixed_scheme"]
    )
    last_batch = stages["wear"]["batches"][-1]
    width_retention = last_batch["line_width_ratio"]
    max_compensation = max(b["compensation"] for b in stages["wear"]["batches"])
    dry_wait = stages["dry"]["total_dry_wait_minutes"]
    proof_error = stages["proof"]["calibrated_color_error"]

    # 综合得分：各项缺陷越轻分数越高
    score = 100.0
    score -= min(30.0, max_drift * 50.0)
    score -= 10.0 * starved
    score -= min(20.0, (1.0 - width_retention) * 100.0)
    score -= min(15.0, proof_error * 30.0)
    score = round(max(0.0, min(100.0, score)), 4)

    return {
        "paper_batch": rendered["paper_batch"],
        "max_registration_drift_mm": max_drift,
        "ink_starved_blocks": starved,
        "line_width_retention_last_batch": width_retention,
        "max_wear_compensation": max_compensation,
        "total_dry_wait_minutes": dry_wait,
        "proof_color_error": proof_error,
        "quality_score": score,
    }


def audit_woodblock(spec: Any = None) -> dict[str, Any]:
    """审计六项旧工艺缺陷是否存在，给出对应修复建议。"""
    cfg = load_woodblock(spec)
    checks = [
        (
            "fixed_registration",
            "套版沿用初始角点，纸幅伸长后红线偏离墨线、脸部套色出边",
            "wbp_register_rescale：按累积伸缩率逐版重测版位",
        ),
        (
            "fixed_ink",
            "各版固定刷次，细线版刻痕浅、转印差，画面半糊半白",
            "wbp_ink_depth：按刻痕深度、覆盖率与细线损失分配墨量",
        ),
        (
            "ignore_wear",
            "印版磨损跨批保留却不补偿，后批线宽变细、与前批对不上",
            "wbp_plate_wear：按批次凸起剩余高度提升补偿系数",
        ),
        (
            "async_dry",
            "多版异步晾干无门控，未干即压，深色区反白斑点",
            "wbp_dry_cycle：按温湿度推算晾干时长，达标后才允许下一版",
        ),
        (
            "auto_white_balance",
            "整幅平均自动白平衡被红底拉偏，校样色差越修越大",
            "wbp_proof_white：使用校准色卡白点做通道增益",
        ),
        (
            "no_seed",
            "批次随机源不固定，结果无法复现与重放",
            "wbp_batch_seed：用纸批号哈希派生确定性种子",
        ),
    ]
    findings = []
    for flag, problem, fix in checks:
        if bool(cfg["legacy"].get(flag, False)):
            findings.append(
                {
                    "id": flag,
                    "severity": "high",
                    "problem": problem,
                    "fix": fix,
                }
            )
    return {"legacy_findings": findings, "clean": not findings}


def determinism_woodblock(spec: Any = None) -> dict[str, Any]:
    """同规格渲染两次，校验纸批种子决定的结果完全一致。"""
    cfg = load_woodblock(spec)
    first = render_woodblock(cfg)
    second = render_woodblock(cfg)
    equal = first["checksum"] == second["checksum"]
    return {
        "paper_batch": first["paper_batch"],
        "seed": first["stages"]["seed"]["seed"],
        "checksum_a": first["checksum"],
        "checksum_b": second["checksum"],
        "deterministic": bool(equal),
    }


def replay_woodblock(record: Any = None) -> dict[str, Any]:
    """按批次记录重放：从纸批号重新派生种子并渲染，比对校验和。"""
    if isinstance(record, dict) and "spec" in record and "checksum" in record:
        original = record
    else:
        original = render_woodblock(record)
    replayed = render_woodblock(original["spec"])
    match = replayed["checksum"] == original["checksum"]
    return {
        "paper_batch": replayed["paper_batch"],
        "original_checksum": original["checksum"],
        "replayed_checksum": replayed["checksum"],
        "match": bool(match),
    }
