#!/usr/bin/env python3
"""Wav2Lip 命令行封装：把「静图 + 音频」渲染成嘴型对齐的说话视频。

为什么要自己包一层而不是直接用 Wav2Lip 的 inference.py：

- 原版面向 GPU 与视频输入，我们是单张人像 + 分段音频，走 static 路径更快更稳；
- 原版 `torch.load` 在 torch>=2.6 上默认 `weights_only=True`，旧权重会报错；
- 原版输出中间文件 + 二次编码，我们直接 raw bgr 管道喂给 ffmpeg，少一次有损；
- 静图出片必然「呆」，这里叠一层极轻微的手持感运镜（缩放/平移/微旋），
  幅度控制在像呼吸而不是像幻灯片。

这个脚本只依赖 Wav2Lip 仓库和权重，不 vendoring 其代码（其许可证限非商用）。

用法::

    .venv-lipsync/bin/python tools/lipsync/wav2lip_cli.py \
        --root /tmp/wav2lip-src \
        --checkpoint ~/.cache/lipsync/wav2lip_gan.pth \
        --face portrait.png --audio seg.wav --out seg.mp4

输出 JSON 到 stdout，便于上层服务解析（成功/降级/原因）。
"""

from __future__ import annotations

import argparse
import json
import math
import os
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


def _detect_box(root: Path, image, device: str):
    """优先用 Wav2Lip 自带的 S3FD；权重缺失或失败时退回 OpenCV 自带 Haar。

    注意 get_detections_for_batch 内部做 ``images[..., ::-1]``，
    必须传 numpy 数组而不是 list，否则会报 tuple 索引错误。
    """
    sys.path.insert(0, str(root))
    try:
        import numpy as np
        from face_detection import FaceAlignment, LandmarksType

        detector = FaceAlignment(LandmarksType._2D, device=device, verbose=False)
        boxes = detector.get_detections_for_batch(np.array([image]))
        box = boxes[0] if boxes else None
        if box is not None:
            return box, "s3fd"
    except Exception:  # noqa: BLE001 - 检测器失败不该终止出片
        pass

    import cv2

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


def _blend_mask(size: tuple[int, int], feather: float = 0.06):
    """整块取模型结果，只在四周羽化几像素，避免裁剪边界出现硬线。"""
    import cv2
    import numpy as np

    width, height = size
    mask = np.zeros((height, width), dtype=np.float32)
    mask[int(height * 0.03):int(height * 0.97), int(width * 0.03):int(width * 0.97)] = 1.0
    kernel = max(3, int(min(width, height) * feather) // 2 * 2 + 1)
    mask = cv2.GaussianBlur(mask, (kernel, kernel), 0)
    return mask[..., None]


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
    parser = argparse.ArgumentParser(description="静图 + 音频 → 唇形对齐视频")
    parser.add_argument("--root", required=True, help="Wav2Lip 仓库路径")
    parser.add_argument("--checkpoint", required=True, help="wav2lip(_gan).pth 路径")
    parser.add_argument("--face", required=True, help="出镜人像（png/jpg）")
    parser.add_argument("--audio", required=True, help="配音 wav（任意采样率，脚本内重采样）")
    parser.add_argument("--out", required=True, help="输出 mp4")
    parser.add_argument("--fps", type=int, default=25)
    parser.add_argument("--batch", type=int, default=16)
    parser.add_argument("--pads", type=int, nargs=4, default=[0, 10, 0, 0])
    parser.add_argument("--motion", type=float, default=0.7, help="运镜强度，0 关闭")
    parser.add_argument(
        "--size", default="",
        help="输出尺寸 WxH；留空保持人像原始尺寸。多段拼接时必须统一，否则 concat 失败",
    )
    parser.add_argument("--audio-bitrate", default="128k")
    parser.add_argument("--device", default="cpu", help="cpu 或 mps")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    args = parser.parse_args()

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

    box, detector_name = _detect_box(root, image, args.device)
    if box is None:
        return _fail("no_face", "人像里没检测到正面人脸，建议换一张更清楚的正脸照")
    x1, y1, x2, y2 = _crop_box(box, image.shape, args.pads)
    if x2 - x1 < 40 or y2 - y1 < 40:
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
    face_crop = image[y1:y2, x1:x2].copy()
    crop_size = (x2 - x1, y2 - y1)
    blend = _blend_mask(crop_size)

    model = Wav2Lip()
    state = torch.load(str(checkpoint), map_location="cpu")
    if isinstance(state, dict) and "state_dict" in state:
        state = state["state_dict"]
    cleaned = {key.replace("module.", ""): value for key, value in state.items()}
    model.load_state_dict(cleaned)
    model.eval()
    device = torch.device(args.device)
    model.to(device)

    writer_cmd = [
        args.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{image.shape[1]}x{image.shape[0]}",
        "-r", str(args.fps), "-i", "-",
        "-i", str(audio_path),
    ]
    if args.size:
        width, _, height = args.size.partition("x")
        if not (width.isdigit() and height.isdigit()):
            return _fail("bad_size", f"--size 需要 WxH 形式，收到：{args.size}")
        # 先等比放大到铺满，再居中裁切，保证不同人像比例都落到同一画幅
        writer_cmd += [
            "-vf", (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height}"
            )
        ]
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

    try:
        for offset in range(0, total_frames, args.batch):
            chunk = mel_chunks[offset: offset + args.batch]
            faces = []
            masked = []
            for _ in chunk:
                resized = cv2.resize(face_crop, (IMG_SIZE, IMG_SIZE))
                masked_face = resized.copy()
                # 必须遮「下半张脸」（行），不是「右半张脸」（列）。
                # 原版在 (B,96,96,3) 批量数组上取 [:, 48:] 命中的是 height 轴；
                # 单张图上照抄会变成遮右半脸，模型没学过重建那一半，只会吐出糊块。
                masked_face[IMG_SIZE // 2:, :] = 0
                faces.append(resized)
                masked.append(masked_face)
            audio_batch = torch.FloatTensor(np.array(chunk)).unsqueeze(1).to(device)
            face_batch = torch.FloatTensor(np.array(masked)).transpose(2, 3).transpose(1, 2) / 255.0
            ref_batch = torch.FloatTensor(np.array(faces)).transpose(2, 3).transpose(1, 2) / 255.0
            model_input = torch.cat((face_batch, ref_batch), dim=1).to(device)
            with torch.no_grad():
                prediction = model(audio_batch, model_input)
            prediction = prediction.cpu().numpy().transpose(0, 2, 3, 1) * 255
            for local, pred in enumerate(prediction):
                frame = image.copy()
                # 羽化融合：只有下半张脸取模型结果，其余保留原图，
                # 否则 96×96 上采样回大图会留一块明显的低清矩形。
                blended = cv2.resize(pred.astype(np.float32), crop_size, interpolation=cv2.INTER_CUBIC)
                blended = blended * blend + face_crop.astype(np.float32) * (1.0 - blend)
                frame[y1:y2, x1:x2] = np.clip(blended, 0, 255).astype(np.uint8)
                frame = _camera_motion(
                    frame, offset + local, total_frames, args.fps, args.motion
                )
                writer.stdin.write(frame.tobytes())
    finally:
        if writer.stdin:
            writer.stdin.close()
        stderr = writer.stderr.read().decode("utf-8", "ignore") if writer.stderr else ""
        code = writer.wait()

    if code != 0:
        return _fail("ffmpeg_failed", stderr[-800:])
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
        "motion": args.motion,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
