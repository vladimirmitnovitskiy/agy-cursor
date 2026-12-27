"""Image processing, coordinate mapping, grid overlay, and encoding helpers."""

from __future__ import annotations

import functools
import io
import math
from dataclasses import asdict, dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFont

FONT_CANDIDATES = (
    # Fedora / GNOME
    "/usr/share/fonts/adwaita-mono-fonts/AdwaitaMono-Bold.ttf",
    "/usr/share/fonts/adwaita-mono-fonts/AdwaitaMono-Regular.ttf",
    "/usr/share/fonts/liberation-sans-fonts/LiberationSans-Regular.ttf",
    "/usr/share/fonts/adwaita-sans-fonts/AdwaitaSans-Regular.ttf",
    # Ubuntu / Debian / Arch / openSUSE
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansMono-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/noto/NotoSansMono-Bold.ttf",
    "/usr/share/fonts/liberation/LiberationMono-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMonoBold.ttf",
    # Windows
    "C:/Windows/Fonts/consolab.ttf",
    "C:/Windows/Fonts/consola.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    # macOS
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
)


@functools.lru_cache(maxsize=8)
def _load_font(size: int = 12) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


@dataclass(frozen=True)
class CaptureMapping:
    """Maps coordinates from a returned screenshot image back to monitor logical space."""

    monitor: int
    stream_id: int
    origin_x: int
    origin_y: int
    logical_w: int
    logical_h: int
    crop_x: int
    crop_y: int
    crop_w: int
    crop_h: int
    image_w: int
    image_h: int
    buffer_w: int
    buffer_h: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CaptureMapping:
        return cls(
            monitor=int(data["monitor"]),
            stream_id=int(data["stream_id"]),
            origin_x=int(data["origin_x"]),
            origin_y=int(data["origin_y"]),
            logical_w=int(data["logical_w"]),
            logical_h=int(data["logical_h"]),
            crop_x=int(data["crop_x"]),
            crop_y=int(data["crop_y"]),
            crop_w=int(data["crop_w"]),
            crop_h=int(data["crop_h"]),
            image_w=int(data["image_w"]),
            image_h=int(data["image_h"]),
            buffer_w=int(data["buffer_w"]),
            buffer_h=int(data["buffer_h"]),
        )

    @property
    def is_cropped(self) -> bool:
        return (
            self.crop_x != 0
            or self.crop_y != 0
            or self.crop_w != self.logical_w
            or self.crop_h != self.logical_h
        )

    def to_logical(self, x: float, y: float, coord_space: str = "image") -> tuple[float, float]:
        """Convert (x, y) in coord_space ('image' | 'logical' | 'normalized') to monitor logical coords."""
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"Coordinates must be finite numbers, got ({x}, {y})")

        space = coord_space.strip().lower()
        if space == "logical":
            return (float(x), float(y))
        if space == "image":
            if self.image_w <= 0 or self.image_h <= 0:
                raise ValueError("Invalid image dimensions in capture mapping")
            lx = self.crop_x + (float(x) / self.image_w) * self.crop_w
            ly = self.crop_y + (float(y) / self.image_h) * self.crop_h
            return (lx, ly)
        if space == "normalized":
            lx = (float(x) / 1000.0) * self.logical_w
            ly = (float(y) / 1000.0) * self.logical_h
            return (lx, ly)
        raise ValueError(
            f"Unknown coord_space {coord_space!r}. Valid: image, logical, normalized"
        )

    def describe(self, default_coord_space: str = "image") -> str:
        scale_x = self.crop_w / self.image_w if self.image_w else 1.0
        scale_y = self.crop_h / self.image_h if self.image_h else 1.0
        parts = [
            f"Monitor {self.monitor} (stream {self.stream_id})",
            f"logical={self.logical_w}x{self.logical_h}",
            f"buffer={self.buffer_w}x{self.buffer_h}",
            f"image={self.image_w}x{self.image_h}",
            f"origin=({self.origin_x},{self.origin_y})",
        ]
        if self.is_cropped:
            parts.append(
                f"crop=[x={self.crop_x}..{self.crop_x + self.crop_w}, "
                f"y={self.crop_y}..{self.crop_y + self.crop_h}]"
            )
        parts.append(f"scale={scale_x:.3f}x{scale_y:.3f}")
        lines = [" | ".join(parts)]
        if default_coord_space == "image":
            lines.append(
                f'Default coord_space="image" (0..{self.image_w} x 0..{self.image_h}) '
                f"auto-maps to logical [{self.crop_x}..{self.crop_x + self.crop_w}, "
                f"{self.crop_y}..{self.crop_y + self.crop_h}]."
            )
        return "\n".join(lines)


def clamp_logical_region(
    region: dict[str, Any],
    logical_w: int,
    logical_h: int,
) -> tuple[int, int, int, int]:
    """Validate and clamp a logical crop region {x, y, width, height}."""
    rx = float(region["x"])
    ry = float(region["y"])
    rw = float(region["width"])
    rh = float(region["height"])
    if not all(math.isfinite(v) for v in (rx, ry, rw, rh)):
        raise ValueError("Region values must be finite numbers")
    if rw <= 0 or rh <= 0:
        raise ValueError("Region width and height must be positive")

    x0 = max(0, min(logical_w - 1, int(round(rx))))
    y0 = max(0, min(logical_h - 1, int(round(ry))))
    x1 = max(x0 + 1, min(logical_w, int(round(rx + rw))))
    y1 = max(y0 + 1, min(logical_h, int(round(ry + rh))))
    return (x0, y0, x1 - x0, y1 - y0)


def _auto_grid_step(span: int) -> int:
    if span <= 350:
        return 50
    if span <= 900:
        return 100
    if span <= 2000:
        return 200
    return 250


def draw_coordinate_grid(
    img: Image.Image,
    label_origin_x: float = 0.0,
    label_origin_y: float = 0.0,
    label_w: float | None = None,
    label_h: float | None = None,
    step: int = 0,
) -> Image.Image:
    """Overlay a clean translucent coordinate grid with labels matching the requested space."""
    w, h = img.size
    span_w = float(w if label_w is None else label_w)
    span_h = float(h if label_h is None else label_h)
    if step <= 0:
        step = _auto_grid_step(int(round(max(span_w, span_h))))

    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _load_font(max(11, min(14, int(round(min(w, h) / 65)))))

    line_color = (255, 80, 60, 115)
    bg_color = (18, 18, 22, 195)
    fg_color = (255, 238, 120, 245)

    start_x = int(math.ceil(label_origin_x / step)) * step
    end_x = int(math.floor((label_origin_x + span_w) / step)) * step
    for lx in range(start_x, end_x + 1, step):
        px = int(round(((lx - label_origin_x) / span_w) * w)) if span_w else 0
        if 0 <= px < w:
            draw.line([(px, 0), (px, h)], fill=line_color, width=1)
            label = str(lx)
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            tx = max(1, min(w - tw - 5, px + 3))
            draw.rectangle([tx - 2, 2, tx + tw + 2, 2 + th + 4], fill=bg_color)
            draw.text((tx, 3), label, font=font, fill=fg_color)

    start_y = int(math.ceil(label_origin_y / step)) * step
    end_y = int(math.floor((label_origin_y + span_h) / step)) * step
    for ly in range(start_y, end_y + 1, step):
        py = int(round(((ly - label_origin_y) / span_h) * h)) if span_h else 0
        if 0 <= py < h:
            draw.line([(0, py), (w, py)], fill=line_color, width=1)
            label = str(ly)
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            ty = max(1, min(h - th - 5, py + 3))
            draw.rectangle([2, ty - 2, 2 + tw + 4, ty + th + 2], fill=bg_color)
            draw.text((4, ty - 1), label, font=font, fill=fg_color)

    return Image.alpha_composite(base, overlay).convert("RGB")


def process_capture(
    raw_img: Image.Image,
    *,
    monitor: int,
    stream_id: int,
    origin_x: int,
    origin_y: int,
    logical_w: int,
    logical_h: int,
    fmt: str = "jpeg",
    quality: int = 76,
    max_width: int = 1280,
    region: dict[str, int] | None = None,
    grid: bool = False,
    grid_step: int = 0,
    grid_space: str = "image",
) -> tuple[bytes, str, CaptureMapping]:
    """Crop, resize, optionally overlay a coordinate grid, and encode a screenshot."""
    buf_w, buf_h = raw_img.size
    fmt_low = fmt.strip().lower()
    if fmt_low == "jpg":
        fmt_low = "jpeg"
    if fmt_low not in ("jpeg", "png"):
        raise ValueError(f"Unsupported image format {fmt!r}. Valid: jpeg, png")

    quality = max(1, min(95, int(quality)))
    img = raw_img.convert("RGB") if raw_img.mode != "RGB" else raw_img

    if region is not None:
        crop_x, crop_y, crop_w, crop_h = clamp_logical_region(region, logical_w, logical_h)
        sx = buf_w / logical_w
        sy = buf_h / logical_h
        px0 = max(0, min(buf_w - 1, int(round(crop_x * sx))))
        py0 = max(0, min(buf_h - 1, int(round(crop_y * sy))))
        px1 = max(px0 + 1, min(buf_w, int(round((crop_x + crop_w) * sx))))
        py1 = max(py0 + 1, min(buf_h, int(round((crop_y + crop_h) * sy))))
        img = img.crop((px0, py0, px1, py1))
    else:
        crop_x, crop_y, crop_w, crop_h = 0, 0, logical_w, logical_h

    # Target cap: default downscales HiDPI buffers to logical size, and caps width to max_width if > 0.
    target_w = crop_w if region is None else img.width
    if max_width > 0:
        target_w = min(target_w, int(max_width))
    # Never downscale a tiny zoomed region below its native buffer size unless max_width forces it.
    if img.width > target_w and target_w > 0:
        new_h = max(1, int(round(img.height * (target_w / img.width))))
        # Fast SIMD box pre-reduction when shrinking >=2x (e.g. 3200x2000 -> 1280x800).
        if img.width >= target_w * 2 and img.height >= new_h * 2:
            factor = max(2, min(img.width // target_w, img.height // new_h))
            img = img.reduce(factor)
        if img.size != (target_w, new_h):
            resample = (
                Image.Resampling.LANCZOS
                if (region is not None and fmt_low == "png")
                else Image.Resampling.BILINEAR
            )
            img = img.resize((target_w, new_h), resample)
    elif region is None and img.width != logical_w and (max_width == 0 or logical_w <= max_width):
        # Match logical dimensions exactly when max_width allows, keeping HiDPI coords 1:1.
        img = img.resize((logical_w, logical_h), Image.Resampling.BILINEAR)

    img_w, img_h = img.size

    if grid:
        if grid_space.strip().lower() == "logical":
            img = draw_coordinate_grid(
                img,
                label_origin_x=float(crop_x),
                label_origin_y=float(crop_y),
                label_w=float(crop_w),
                label_h=float(crop_h),
                step=grid_step,
            )
        else:
            img = draw_coordinate_grid(
                img,
                label_origin_x=0.0,
                label_origin_y=0.0,
                label_w=float(img_w),
                label_h=float(img_h),
                step=grid_step,
            )

    out = io.BytesIO()
    if fmt_low == "jpeg":
        img.save(out, format="JPEG", quality=quality, optimize=False)
        mime_type = "image/jpeg"
    else:
        img.save(out, format="PNG", compress_level=1, optimize=False)
        mime_type = "image/png"

    mapping = CaptureMapping(
        monitor=monitor,
        stream_id=stream_id,
        origin_x=origin_x,
        origin_y=origin_y,
        logical_w=logical_w,
        logical_h=logical_h,
        crop_x=crop_x,
        crop_y=crop_y,
        crop_w=crop_w,
        crop_h=crop_h,
        image_w=img_w,
        image_h=img_h,
        buffer_w=buf_w,
        buffer_h=buf_h,
    )
    return out.getvalue(), mime_type, mapping
