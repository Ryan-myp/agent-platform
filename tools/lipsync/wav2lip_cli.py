#!/usr/bin/env python3
"""Wav2Lip 命令行封装：把「静图 + 音频」渲染成嘴型对齐的说话视频。

为什么要自己包一层而不是直接用 Wav2Lip 的 inference.py：

- 原版面向 GPU 与视频输入，我们是单张人像 + 分段音频，走 static 路径更快更稳；
- 原版 `torch.load` 在 torch>=2.6 上默认 `weights_only=True`，旧权重会报错；
- 原版输出中间文件 + 二次编码，我们直接 raw bgr 管道喂给 ffmpeg，少一次有损；
- 静图出片必然「呆」，这里叠一层极轻微的手持感运镜（缩放/平移/微旋），
  幅度控制在像呼吸而不是像幻灯片；
- 视频底片自带一套与配音无关的口型，若直接喂给模型会和音频驱动叠加成
  「嘴不停、没停顿」的跑火车感。这里把参考分支的下半脸固定住，再按语音
  活跃度控制嘴型更新节奏：说话时逐帧跟随，停顿时保持上一帧。用「保持」
  而非「帧间像素平均」很关键，后者会把嘴糊成运动模糊。
- 融合范围必须只覆盖嘴唇与嘴角。Wav2Lip 输出是 96×96 放大回来的，
  早期把整个下半脸（鼻子、脸颊、下巴、胡茬，约占人脸框 34%）都换掉，
  高清纹理全被抹糊，观感就是「嘴巴扭曲」。现在只留一个软边嘴部窗口。

这个脚本只依赖 Wav2Lip 仓库和权重，不 vendoring 其代码（其许可证限非商用）。

用法::

    .venv-lipsync/bin/python tools/lipsync/wav2lip_cli.py \
        --root /tmp/wav2lip-src \
        --checkpoint ~/.cache/lipsync/wav2lip_gan.pth \
        --face portrait.png --audio seg.wav --out seg.mp4
        # 半身手势底片：保留身体动作，只逐帧替换嘴部
        --face portrait.png --video base.mp4 --audio seg.wav --out seg.mp4

输出 JSON 到 stdout，便于上层服务解析（成功/降级/原因）。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import wave
from pathlib import Path

IMG_SIZE = 96
MEL_STEP = 16


def _fail(reason: str, detail: str = "") -> int:
    print(json.dumps({"ok": False, "reason": reason, "detail": detail}, ensure_ascii=False))
    return 1


def _wav_duration(path: Path) -> float:
    """音频时长；TTS 可能给 AIFF/CAF，stdlib wave 读不了，用 ffprobe 兜一次。"""
    try:
        with wave.open(str(path), "rb") as handle:
            return handle.getnframes() / float(handle.getframerate())
    except (wave.Error, EOFError, OSError):
        pass
    try:
        completed = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nk=1:nw=1", str(path)],
            capture_output=True, text=True, timeout=20, check=False,
        )
        return float((completed.stdout or "0").strip() or 0)
    except (subprocess.SubprocessError, ValueError, OSError):
        return 0.0


def _detect_box(root: Path, image, device: str, *, detector=None, cascade=None):
    """优先用 Wav2Lip 自带的 S3FD；权重缺失或失败时退回 OpenCV 自带 Haar。

    注意 get_detections_for_batch 内部做 ``images[..., ::-1]``，
    必须传 numpy 数组而不是 list，否则会报 tuple 索引错误。
    视频模式下 detector / cascade 由调用方复用，避免每帧重新加载模型。
    """
    sys.path.insert(0, str(root))
    try:
        import numpy as np
        if detector is None:
            from face_detection import FaceAlignment, LandmarksType

            detector = FaceAlignment(LandmarksType._2D, device=device, verbose=False)
        boxes = detector.get_detections_for_batch(np.array([image]))
        box = boxes[0] if boxes else None
        if box is not None:
            return box, "s3fd"
    except Exception:  # noqa: BLE001 - 检测器失败不该终止出片
        pass

    import cv2

    if cascade is None:
        cascade = cv2.CascadeClassifier(
            os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
        )
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    found = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(80, 80))
    if len(found) == 0:
        return None, "none"
    # 取面积最大的那张脸
    x, y, w, h = max(found, key=lambda item: item[2] * item[3])
    return (int(x), int(y), int(x + w), int(y + h)), "haar"


def _smooth_box(previous, current, alpha: float = 0.55):
    """检测之间做平滑，避免嘴唇补丁横跳；系数偏高才能跟上底片里的点头/前倾。"""
    if previous is None:
        return current
    return tuple(
        round(old * (1.0 - alpha) + new * alpha)
        for old, new in zip(previous[:4], current[:4])
    )


def _crop_box(box, shape, pads) -> tuple[int, int, int, int]:
    """裁剪框必须贴着原版：只按像素微扩，不能按比例放大。

    实测把框放大 20% 以上后，人脸在 96×96 输入里占比过小，
    模型输出右半脸会出现紫褐色糊块——它只在自己的训练分布内可靠。
    """
    pady1, pady2, padx1, padx2 = pads
    height, width = shape[:2]
    x1, y1, x2, y2 = (int(value) for value in box[:4])
    return (
        max(0, x1 - padx1),
        max(0, y1 - pady1),
        min(width, x2 + padx2),
        min(height, y2 + pady2),
    )


def _mouth_window(size: tuple[int, int], window: tuple[float, ...],
                  edge: float = 0.16) -> list[list[float]]:
    """纯标准库算出「嘴部软窗口」，不依赖 numpy/cv2，主服务环境可直接单测。

    window = (top, bottom, left, right)，均为相对人脸框的 0-1 比例。
    用平顶 + smoothstep 软边：中心权重 1，边缘平滑降到 0，四角自然收成圆角，
    不会出现矩形补丁边界。刻意只覆盖嘴唇与嘴角，鼻子、法令纹、脸颊、下巴和
    胡茬一律保留底片原帧的高清纹理。
    """
    width, height = size
    top, bottom, left, right = window
    cy, ry = (top + bottom) / 2.0, max((bottom - top) / 2.0, 1e-6)
    cx, rx = (left + right) / 2.0, max((right - left) / 2.0, 1e-6)
    sy, sx = ry * edge, rx * edge

    def soft(distance: float, radius: float, soft_edge: float) -> float:
        if distance <= radius - soft_edge:
            return 1.0
        if distance >= radius + soft_edge:
            return 0.0
        t = (distance - (radius - soft_edge)) / max(2.0 * soft_edge, 1e-6)
        return 1.0 - t * t * (3.0 - 2.0 * t)

    rows: list[list[float]] = []
    for j in range(height):
        vy = soft(abs(j / max(height - 1, 1) - cy), ry, sy)
        if vy <= 0.0:
            rows.append([0.0] * width)
            continue
        rows.append([
            vy * soft(abs(i / max(width - 1, 1) - cx), rx, sx)
            for i in range(width)
        ])
    return rows


def _blend_mask(size: tuple[int, int], feather: float = 0.06,
                window: tuple[float, ...] = (0.60, 0.91, 0.24, 0.76)):
    """只把「嘴唇周围」交给模型结果，其余全部保留原帧。

    早期版本从脸部 42% 高度一路铺到下巴、横向几乎全宽，实测 34.5% 的人脸框
    被 96×96 放大图接管——鼻子、脸颊、胡茬全被抹糊，就是「嘴巴扭曲」的根因。
    Wav2Lip 输出里真正可信的只有嘴，窗口收紧后清晰度与肤色都回到底片。
    """
    import cv2
    import numpy as np

    mask = np.asarray(_mouth_window(size, window), dtype=np.float32)
    kernel = max(3, int(min(size) * feather) // 2 * 2 + 1)
    # 先按二维模糊再补通道维；OpenCV 对 (H,W,1) 可能把尾维挤掉，
    # 那样和 (H,W,3) 的 predicted 相乘会直接广播失败。
    return cv2.GaussianBlur(mask, (kernel, kernel), 0)[..., None]


def _sharpen(region, amount: float = 0.12, sigma: float = 1.1):
    """补偿 96×96 → 大图放大丢掉的高频，只作用在模型结果区域。"""
    import cv2

    if amount <= 0:
        return region
    blurred = cv2.GaussianBlur(region, (0, 0), sigma)
    return cv2.addWeighted(region, 1.0 + amount, blurred, -amount, 0)


FONT_CANDIDATES = (
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)


def _ffmpeg_supports_drawtext(candidate: str) -> bool:
    try:
        probe = subprocess.run(
            [candidate, "-hide_banner", "-filters"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        return "drawtext" in (probe.stdout or "")
    except (subprocess.SubprocessError, OSError):
        return False


def _find_ffmpeg_with_subtitles() -> str:
    """挑一个编了 drawtext 的 ffmpeg；都没有就退回系统 ffmpeg。

    独立 venv 里通常没装 imageio_ffmpeg，因此额外在主项目 .venv 的
    binaries 目录里找；找不到支持字幕滤镜的版本也不算错误，调用方会
    跳过字幕并在结果里标注，不会毁掉整段片子。
    """
    candidates: list[str] = []
    try:
        import imageio_ffmpeg

        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except (ImportError, RuntimeError, OSError):
        pass
    project_root = Path(__file__).resolve().parents[2]
    for binary in sorted((project_root / ".venv" / "lib").glob("python*/site-packages/imageio_ffmpeg/binaries/ffmpeg-*")):
        if binary.is_file() and os.access(binary, os.X_OK):
            candidates.append(str(binary))
    system = shutil.which("ffmpeg")
    if system:
        candidates.append(system)
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and _ffmpeg_supports_drawtext(candidate):
            return candidate
    return candidates[0] if candidates else "ffmpeg"


def _subtitle_filter(text: str, font: str, width: int, height: int, folder: Path):
    """生成顶部屏幕文字滤镜；文本走 textfile 避免 drawtext 转义地狱。

    返回 (filter, 临时文件)。没有可用字体时返回 (None, None)，
    由调用方在结果里如实标注，而不是烧出一堆方块。
    """
    clean = " ".join((text or "").split())
    if not clean:
        return None, None
    font_path = font or next((p for p in FONT_CANDIDATES if Path(p).is_file()), "")
    if not font_path or not Path(font_path).is_file():
        return None, None
    handle = folder / f".wav2lip-subtitle-{os.getpid()}.txt"
    handle.write_text(clean, encoding="utf-8")

    def esc(value: str) -> str:
        return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "")

    size = max(28, min(88, round(height * 0.032 / 2) * 2))
    border = max(6, size // 4)
    expression = (
        f"drawtext=fontfile='{esc(font_path)}':textfile='{esc(str(handle))}':"
        f"fontcolor=white:fontsize={size}:"
        f"x=(w-text_w)/2:y=h*0.10:"
        f"box=1:boxcolor=black@0.45:boxborderw={border}"
    )
    return expression, handle


def _camera_motion(frame, index: int, total: int, fps: int, strength: float):
    """叠一层几乎察觉不到的运镜，抵消静图的僵死感。"""
    import cv2
    import numpy as np

    if strength <= 0:
        return frame
    t = index / float(max(fps, 1))
    span = max(total / float(max(fps, 1)), 1.0)
    # 三个不同周期，避免形成可识别的机械循环
    zoom = 1.0 + 0.010 * strength * math.sin(2 * math.pi * t / max(span * 1.6, 2.0))
    dx = 2.6 * strength * math.sin(2 * math.pi * t / 5.7)
    dy = 1.8 * strength * math.sin(2 * math.pi * t / 7.3 + 0.7)
    angle = 0.22 * strength * math.sin(2 * math.pi * t / 6.1 + 1.3)

    height, width = frame.shape[:2]
    matrix = cv2.getRotationMatrix2D((width / 2.0, height / 2.0), angle, zoom)
    matrix[0, 2] += dx
    matrix[1, 2] += dy
    return cv2.warpAffine(
        frame, matrix, (width, height),
        flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT101,
    )


def _reference_patch(frame, box, pads):
    """从视频底片首帧取一张固定的 96×96 人脸，作为身份/嘴部纹理参考。

    视频底片是生成模型按「讲解表演」画出来的，人物本身一直在做口型，
    而且这套口型和我们的配音毫无关系。Wav2Lip 的 ref 分支是完整人脸，
    若不处理，模型会一边听音频、一边照抄底片的嘴，两套动作叠加就是
    「嘴像跑火车」。

    刻意用**底片自己的首帧**而不是静态出镜人像：同一个人、同一套光照和
    色彩，模型输出的嘴部纹理才不会发虚；只做 1px 的轻模糊，避免把首帧
    那一瞬间的嘴型当成整段的表情模板。
    """
    import cv2

    x1, y1, x2, y2 = _crop_box(box, frame.shape, pads)
    patch = cv2.resize(frame[y1:y2, x1:x2], (IMG_SIZE, IMG_SIZE), interpolation=cv2.INTER_AREA)
    patch[IMG_SIZE // 2:] = cv2.GaussianBlur(patch[IMG_SIZE // 2:], (0, 0), 1)
    return patch


def _compose_reference(current, patch, mode: str):
    """构造 ref 分支：上半脸跟随当前帧（保留光照/姿态），下半脸固定。

    只替换下半脸而不是整张脸，是为了不让静态人像的表情盖住底片的点头、
    微笑等真实表演；下半脸固定后，模型只能从音频推断嘴型。
    ``frame`` 是旧行为（ref = 当前帧），保留便于对照与排障。
    """
    if mode == "frame":
        return current
    if patch is None:
        # 没有静态人像时把当前帧下半脸强模糊，至少抹掉底片自带的口型细节。
        import cv2

        fallback = current.copy()
        lower = fallback[IMG_SIZE // 2:]
        fallback[IMG_SIZE // 2:] = cv2.GaussianBlur(lower, (0, 0), 6)
        return fallback
    composed = current.copy()
    composed[IMG_SIZE // 2:] = patch[IMG_SIZE // 2:]
    return composed


def _activity_envelope(wav, frame_count: int, fps: int) -> list[float]:
    """每帧对应 0.2s 音频窗的语音活跃度（0=静音，1=正在说话）。

    Wav2Lip 在英文 LRS2 上训练，遇到中文 TTS 常把静音也渲染成微张嘴，
    加上字间几乎无停顿，观感就是嘴一直在动。这里用短时能量做归一化，
    再三点平滑，交给上层当门控：静音时压低帧间更新量，让嘴缓缓收住而不是
    继续细碎抖动，说话有明确的起止节奏。

    刻意只用标准库：这段逻辑需要在主服务环境里被单测覆盖，
    而主服务不装 numpy/torch。
    """
    import math

    hop = 200  # Wav2Lip mel hop @16k
    window = MEL_STEP * hop
    stride = hop * 80.0 / max(fps, 1)
    rms: list[float] = []
    for index in range(frame_count):
        start = int(index * stride)
        end = min(len(wav), start + window)
        sample = wav[start:end] if end > start else wav[max(0, len(wav) - 1):]
        total = 0.0
        for value in sample:
            numeric = float(value)
            total += numeric * numeric
        rms.append(math.sqrt(total / max(len(sample), 1)))
    if not rms:
        return []
    ordered = sorted(rms)
    low = ordered[int(0.12 * (len(ordered) - 1))]
    high = ordered[int(0.88 * (len(ordered) - 1))]
    span = max(high - low, 1e-8)
    active = [min(1.0, max(0.0, (value - low) / span)) for value in rms]
    return [
        (active[max(i - 1, 0)] + active[i] + active[min(i + 1, len(active) - 1)]) / 3.0
        for i in range(len(active))
    ]


def _mouth_gate(active: float, silence_gate: float) -> float:
    """把语音活跃度映射成「这一帧的嘴型更新速率」。

    静音时不是硬切到 0（会有跳变），而是慢慢攒够一次更新，让嘴停得住；
    ``silence_gate=1`` 等价于关闭门控，回到逐帧更新的旧行为。
    """
    clamped = min(1.0, max(0.0, active))
    return silence_gate + (1.0 - silence_gate) * clamped


def _install_librosa_compat() -> None:
    """librosa>=0.10 把 mel() 的参数改成了仅关键字，Wav2Lip 仍按位置传参。

    不去改第三方仓库（升级会丢补丁），也不降级 librosa（py3.12 上老版本装不动），
    在这里把位置参数映射成关键字，兼容两种版本。
    """
    import librosa.filters

    original = librosa.filters.mel
    if getattr(original, "_positional_shim", False):
        return
    names = ["sr", "n_fft", "n_mels", "fmin", "fmax", "htk", "norm", "dtype"]

    def mel(*args, **kwargs):
        for name, value in zip(names, args):
            kwargs.setdefault(name, value)
        return original(**kwargs)

    mel._positional_shim = True  # type: ignore[attr-defined]
    librosa.filters.mel = mel


def main() -> int:
    parser = argparse.ArgumentParser(description="静图/视频底片 + 音频 → 唇形对齐视频")
    parser.add_argument("--root", required=True, help="Wav2Lip 仓库路径")
    parser.add_argument("--checkpoint", required=True, help="wav2lip(_gan).pth 路径")
    parser.add_argument("--face", required=True, help="出镜人像（png/jpg）")
    parser.add_argument("--video", default="", help="可选：半身出镜底片 mp4；保留身体与手势，只驱动嘴部")
    parser.add_argument("--detect-interval", type=int, default=4,
                        help="视频底片每隔多少帧重新检测人脸；0 表示只检测首帧")
    parser.add_argument("--audio", required=True, help="配音 wav（任意采样率，脚本内重采样）")
    parser.add_argument("--out", required=True, help="输出 mp4")
    parser.add_argument("--fps", type=int, default=25)
    parser.add_argument("--batch", type=int, default=16)
    parser.add_argument("--pads", type=int, nargs=4, default=[0, 10, 0, 0])
    parser.add_argument("--motion", type=float, default=0.7, help="运镜强度，0 关闭")
    parser.add_argument("--sharpen", type=float, default=0.12,
                        help="嘴部锐化强度，补偿 96x96 上采样；0 关闭，过高会在唇边出白边")
    parser.add_argument("--mouth-window", default="0.60,0.91,0.24,0.76",
                        help="嘴部融合窗口 top,bottom,left,right（相对人脸框 0-1）")
    parser.add_argument("--blend-start", type=float, default=None,
                        help="兼容旧参数：覆盖窗口上沿；优先用 --mouth-window")
    parser.add_argument("--ref-mode", choices=("fixed", "frame"), default="fixed",
                        help="视频底片模式：fixed 固定 ref 下半脸（切断底片口型），frame 为旧行为")
    parser.add_argument("--mouth-deadzone", type=float, default=2.0,
                        help="帧间差小于此值视为无意义微动并保持上一帧；0 关闭")
    parser.add_argument("--mouth-strength", type=float, default=0.82,
                        help="嘴部区域模型结果的混合权重，越高越能盖住底片自带口型")
    parser.add_argument("--silence-gate", type=float, default=0.22,
                        help="静音帧的嘴型更新速率，越小停顿越稳；1 关闭门控")
    parser.add_argument("--subtitle", default="",
                        help="该段屏幕文字，用 drawtext 直接烧进画面顶部")
    parser.add_argument("--font", default="", help="字幕字体文件路径")
    parser.add_argument(
        "--size", default="",
        help="输出尺寸 WxH；留空保持人像原始尺寸。多段拼接时必须统一，否则 concat 失败",
    )
    parser.add_argument("--audio-bitrate", default="128k")
    parser.add_argument("--device", default="cpu", help="cpu 或 mps")
    parser.add_argument("--ffmpeg", default="", help="留空时自动探测带 libass 的 ffmpeg")
    args = parser.parse_args()

    try:
        mouth_window = tuple(float(value) for value in args.mouth_window.split(","))
    except ValueError:
        return _fail("bad_mouth_window", f"--mouth-window 需要四个小数：{args.mouth_window}")
    if args.blend_start is not None:
        mouth_window = (args.blend_start,) + mouth_window[1:]
    valid = (
        len(mouth_window) == 4
        and 0.0 <= mouth_window[0] < mouth_window[1] <= 1.0
        and 0.0 <= mouth_window[2] < mouth_window[3] <= 1.0
    )
    if not valid:
        return _fail("bad_mouth_window", f"窗口上下/左右边界不合法：{mouth_window}")

    root = Path(args.root).expanduser().resolve()
    checkpoint = Path(args.checkpoint).expanduser().resolve()
    face_path = Path(args.face).expanduser().resolve()
    audio_path = Path(args.audio).expanduser().resolve()
    out_path = Path(args.out).expanduser().resolve()

    if not root.is_dir():
        return _fail("wav2lip_missing", f"找不到 Wav2Lip 仓库：{root}")
    if not checkpoint.is_file():
        return _fail("checkpoint_missing", f"找不到权重：{checkpoint}")
    if not face_path.is_file():
        return _fail("face_missing", f"找不到人像：{face_path}")
    if not audio_path.is_file():
        return _fail("audio_missing", f"找不到音频：{audio_path}")

    import cv2
    import numpy as np
    import torch

    sys.path.insert(0, str(root))
    _install_librosa_compat()
    from audio import load_wav, melspectrogram  # noqa: E402  Wav2Lip 自带模块
    from models import Wav2Lip  # noqa: E402

    image = cv2.imread(str(face_path))
    if image is None:
        return _fail("face_unreadable", f"无法解码人像：{face_path}")

    # 有视频底片时，身体、手势、镜头运动全部来自底片；Wav2Lip 只逐帧改嘴。
    # 底片比音频短时重复最后一帧，比音频长时按目标 fps 采样，避免口播被截断。
    capture = None
    video_path = Path(args.video).expanduser().resolve() if args.video else None
    source_fps = float(args.fps)
    source_frame = image
    if video_path is not None:
        if not video_path.is_file():
            return _fail("video_missing", f"找不到视频底片：{video_path}")
        capture = cv2.VideoCapture(str(video_path))
        ok, first = capture.read()
        if not ok or first is None:
            capture.release()
            return _fail("video_unreadable", f"无法解码视频底片：{video_path}")
        source_frame = first
        source_fps = float(capture.get(cv2.CAP_PROP_FPS) or args.fps)
        if source_fps <= 0:
            source_fps = float(args.fps)

    # 检测器在视频模式下只加载一次；后续按 interval 复检，中间帧复用上一框。
    detector = None
    cascade = None
    if video_path is not None:
        try:
            import numpy as np
            from face_detection import FaceAlignment, LandmarksType

            detector = FaceAlignment(LandmarksType._2D, device=args.device, verbose=False)
        except Exception:  # noqa: BLE001 - 缺 S3FD 时退 Haar
            detector = None
        cascade = cv2.CascadeClassifier(
            os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
        )

    box, detector_name = _detect_box(
        root, source_frame, args.device, detector=detector, cascade=cascade
    )
    if box is None:
        if capture is not None:
            capture.release()
        return _fail("no_face", "出镜素材里没检测到正面人脸，建议换一张更清楚的正脸照")
    last_box = tuple(float(value) for value in box[:4])
    # 视频底片里人物自带的口型与配音无关，必须先把 ref 的下半脸固定住。
    # 静图模式只有一张脸，沿用旧行为即可，不额外引入一次人脸检测。
    ref_mode = args.ref_mode if video_path is not None else "frame"
    ref_patch = _reference_patch(source_frame, last_box, args.pads) if ref_mode == "fixed" else None
    video_state = {"index": 0, "frame": source_frame.copy(), "ended": False}

    def read_source_frame(target_index: int):
        """按目标时间轴读取底片帧；结束后保持最后一帧，保证音频完整。"""
        nonlocal last_box
        if capture is None:
            return image.copy(), None, False
        desired = int(target_index * source_fps / float(max(args.fps, 1)))
        while video_state["index"] < desired and not video_state["ended"]:
            ok, next_frame = capture.read()
            if not ok or next_frame is None:
                video_state["ended"] = True
                break
            video_state["frame"] = next_frame
            video_state["index"] += 1
        should_detect = (
            args.detect_interval > 0
            and target_index > 0
            and target_index % args.detect_interval == 0
        )
        detected_name = None
        if should_detect:
            found, found_name = _detect_box(
                root, video_state["frame"], args.device,
                detector=detector, cascade=cascade,
            )
            if found is not None:
                last_box = _smooth_box(last_box, found)
                detected_name = found_name
        return video_state["frame"].copy(), last_box, detected_name

    x1, y1, x2, y2 = _crop_box(last_box, source_frame.shape, args.pads)
    if x2 - x1 < 40 or y2 - y1 < 40:
        if capture is not None:
            capture.release()
        return _fail("face_too_small", f"检测到的人脸太小：{x2 - x1}x{y2 - y1}")

    # 音频统一到 16k 单声道：Wav2Lip 的训练采样率
    wav = load_wav(str(audio_path), 16000)
    if wav is None or len(wav) < 1600:
        return _fail("audio_too_short", "音频太短或无法解码")
    mel = melspectrogram(wav)
    if np.isnan(mel.reshape(-1)).sum() > 0:
        return _fail("mel_nan", "音频算出 NaN 频谱，通常是静音或损坏")

    mel_chunks = []
    multiplier = 80.0 / args.fps
    index = 0
    while True:
        start = int(index * multiplier)
        if start + MEL_STEP > len(mel[0]):
            mel_chunks.append(mel[:, len(mel[0]) - MEL_STEP:])
            break
        mel_chunks.append(mel[:, start: start + MEL_STEP])
        index += 1

    total_frames = len(mel_chunks)
    activity = _activity_envelope(wav, total_frames, args.fps)

    model = Wav2Lip()
    state = torch.load(str(checkpoint), map_location="cpu")
    if isinstance(state, dict) and "state_dict" in state:
        state = state["state_dict"]
    cleaned = {key.replace("module.", ""): value for key, value in state.items()}
    model.load_state_dict(cleaned)
    model.eval()
    device = torch.device(args.device)
    model.to(device)

    ffmpeg_path = args.ffmpeg or _find_ffmpeg_with_subtitles()
    writer_cmd = [
        ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{source_frame.shape[1]}x{source_frame.shape[0]}",
        "-r", str(args.fps), "-i", "-",
        "-i", str(audio_path),
    ]
    video_filters = []
    output_width, output_height = source_frame.shape[1], source_frame.shape[0]
    if args.size:
        width, _, height = args.size.partition("x")
        if not (width.isdigit() and height.isdigit()):
            return _fail("bad_size", f"--size 需要 WxH 形式，收到：{args.size}")
        output_width, output_height = int(width), int(height)
        # 先等比放大到铺满，再居中裁切，保证不同人像比例都落到同一画幅
        video_filters.append(
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}"
        )
    subtitle_expression, subtitle_tmp = _subtitle_filter(
        args.subtitle, args.font, output_width, output_height, out_path.parent
    )
    if subtitle_expression and not _ffmpeg_supports_drawtext(ffmpeg_path):
        # 字幕是锦上添花，不该让整段片子因为缺滤镜而失败。
        subtitle_expression = None
        if subtitle_tmp is not None:
            subtitle_tmp.unlink(missing_ok=True)
            subtitle_tmp = None
    if subtitle_expression:
        video_filters.append(subtitle_expression)
    if video_filters:
        writer_cmd += ["-vf", ",".join(video_filters)]
    writer_cmd += [
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", args.audio_bitrate,
        "-shortest", "-movflags", "+faststart", str(out_path),
    ]
    writer = subprocess.Popen(
        writer_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    broken = None
    render_error = None
    try:
        blend_cache = {}
        previous_prediction = None
        update_credit = 0.0
        for offset in range(0, total_frames, args.batch):
            chunk = mel_chunks[offset: offset + args.batch]
            faces = []
            masked = []
            frame_meta = []
            for local, _ in enumerate(chunk):
                frame_index = offset + local
                frame, current_box, _ = read_source_frame(frame_index)
                fx1, fy1, fx2, fy2 = _crop_box(current_box, frame.shape, args.pads)
                if fx2 - fx1 < 40 or fy2 - fy1 < 40:
                    raise ValueError(f"第 {frame_index} 帧人脸太小：{fx2 - fx1}x{fy2 - fy1}")
                face_crop = frame[fy1:fy2, fx1:fx2].copy()
                crop_size = (fx2 - fx1, fy2 - fy1)
                if crop_size not in blend_cache:
                    blend_cache[crop_size] = _blend_mask(
                        crop_size, window=mouth_window
                    )
                resized = cv2.resize(face_crop, (IMG_SIZE, IMG_SIZE))
                masked_face = resized.copy()
                # 必须遮「下半张脸」（行），不是「右半张脸」（列）。
                # 原版在 (B,96,96,3) 批量数组上取 [:, 48:] 命中的是 height 轴；
                # 单张图上照抄会变成遮右半脸，模型没学过重建那一半，只会吐出糊块。
                masked_face[IMG_SIZE // 2:, :] = 0
                faces.append(_compose_reference(resized, ref_patch, ref_mode))
                masked.append(masked_face)
                frame_meta.append((frame, face_crop, crop_size, fx1, fy1, fx2, fy2))
            audio_batch = torch.FloatTensor(np.array(chunk)).unsqueeze(1).to(device)
            face_batch = torch.FloatTensor(np.array(masked)).transpose(2, 3).transpose(1, 2) / 255.0
            ref_batch = torch.FloatTensor(np.array(faces)).transpose(2, 3).transpose(1, 2) / 255.0
            model_input = torch.cat((face_batch, ref_batch), dim=1).to(device)
            with torch.no_grad():
                prediction = model(audio_batch, model_input)
            prediction = prediction.cpu().numpy().transpose(0, 2, 3, 1) * 255
            for local, pred in enumerate(prediction):
                frame_index = offset + local
                frame, face_crop, crop_size, fx1, fy1, fx2, fy2 = frame_meta[local]
                active = (
                    float(activity[frame_index])
                    if frame_index < len(activity) else 1.0
                )
                # 静音时放慢嘴型更新，让嘴停住；说话时每帧都能跟上音频。
                gate = _mouth_gate(active, args.silence_gate)
                update_credit += gate
                current = pred.astype(np.float32)
                if previous_prediction is not None:
                    delta = float(np.mean(np.abs(current - previous_prediction)))
                    # 关键：用「保持上一帧」而不是「两帧像素平均」制造停顿。
                    # 帧间平均等于给嘴加运动模糊，实测会把嘴糊成一团；
                    # 保持原帧既稳住节奏，又完整保留模型输出的锐度。
                    # 静音时攒够 1.0 才允许换一次嘴型，细碎微动直接忽略。
                    if update_credit < 1.0 or (
                        args.mouth_deadzone > 0 and delta < args.mouth_deadzone
                    ):
                        current = previous_prediction
                    else:
                        update_credit -= 1.0
                else:
                    update_credit = 0.0
                previous_prediction = current
                # 混合权重恒定：底片自带口型必须始终被模型结果盖住。
                # 只融下半张脸：上半部分保留当前视频帧的锐度，模型结果先做轻度
                # unsharp 补偿 96×96 放大丢掉的高频，再按权重融合。
                predicted = cv2.resize(
                    current, crop_size, interpolation=cv2.INTER_CUBIC
                )
                predicted = _sharpen(predicted, amount=args.sharpen)
                blend = blend_cache[crop_size] * args.mouth_strength
                blended = predicted * blend + face_crop.astype(np.float32) * (1.0 - blend)
                frame[fy1:fy2, fx1:fx2] = np.clip(blended, 0, 255).astype(np.uint8)
                if video_path is None:
                    frame = _camera_motion(
                        frame, offset + local, total_frames, args.fps, args.motion
                    )
                writer.stdin.write(frame.tobytes())
    except ValueError as exc:
        render_error = str(exc)
    except BrokenPipeError as exc:
        # ffmpeg 启动即失败（滤镜/字体/编码器问题）时，把它的 stderr 带出来，
        # 否则上层只看到一个莫名其妙的 BrokenPipe，排查无从下手。
        broken = exc
    finally:
        if capture is not None:
            capture.release()
        if subtitle_tmp is not None:
            try:
                subtitle_tmp.unlink(missing_ok=True)
            except OSError:
                pass
        if writer.stdin:
            writer.stdin.close()
        stderr = writer.stderr.read().decode("utf-8", "ignore") if writer.stderr else ""
        code = writer.wait()

    if render_error is not None:
        return _fail("face_tracking_failed", render_error)
    if code != 0 or broken is not None:
        detail = stderr[-800:] or f"ffmpeg 提前退出（{type(broken).__name__}）"
        return _fail("ffmpeg_failed", detail)
    if not out_path.is_file() or out_path.stat().st_size < 1024:
        return _fail("empty_output", "输出文件缺失或过小")

    print(json.dumps({
        "ok": True,
        "out": str(out_path),
        "frames": total_frames,
        "fps": args.fps,
        "size_bytes": out_path.stat().st_size,
        "duration_seconds": round(_wav_duration(audio_path), 3),
        "face_box": [x1, y1, x2, y2],
        "detector": detector_name,
        "motion": 0.0 if video_path is not None else args.motion,
        "source": "video" if video_path is not None else "portrait",
        "source_fps": round(source_fps, 3) if video_path is not None else None,
        "subtitle_burned": bool(subtitle_expression),
        "font": args.font or next((p for p in FONT_CANDIDATES if Path(p).is_file()), ""),
        "ref_mode": ref_mode,
        "reference_patch": ref_patch is not None,
        "mouth_window": list(mouth_window),
        "mouth_deadzone": args.mouth_deadzone,
        "mouth_strength": args.mouth_strength,
        "sharpen": args.sharpen,
        "silence_gate": args.silence_gate,
        "detect_interval": args.detect_interval,
        "speech_frames": sum(1 for value in activity if value > 0.5),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
