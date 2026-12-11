from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Tuple

from PIL import Image, ImageDraw, ImageFont

# Distinct rich gradient palettes per known bot, plus deterministic fallback by slug hash
BOT_PALETTES: dict[str, Tuple[Tuple[int, int, int], Tuple[int, int, int]]] = {
    "hypit": ((37, 99, 235), (124, 58, 237)),          # Electric blue -> violet
    "agent-reach": ((13, 148, 136), (14, 116, 144)),   # Teal -> deep cyan
    "vincentwei1021": ((234, 88, 12), (190, 24, 93)),  # Amber-orange -> rose
}

FALLBACK_PALETTES: list[Tuple[Tuple[int, int, int], Tuple[int, int, int]]] = [
    ((79, 70, 229), (147, 51, 234)),
    ((5, 150, 105), (16, 185, 129)),
    ((217, 119, 6), (239, 68, 68)),
    ((2, 132, 199), (37, 99, 235)),
    ((192, 38, 211), (225, 29, 72)),
]

APPLE_EMOJI_FONT = "/System/Library/Fonts/Apple Color Emoji.ttc"


def _palette_for(slug: str) -> Tuple[Tuple[int, int, int], Tuple[int, int, int]]:
    key = (slug or "bot").strip().lower()
    if key in BOT_PALETTES:
        return BOT_PALETTES[key]
    idx = int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % len(FALLBACK_PALETTES)
    return FALLBACK_PALETTES[idx]


def generate_bot_avatar(
    slug: str,
    icon: str,
    output_dir: Path,
    *,
    variant: str = "main",
    size: int = 512,
) -> Path:
    """Generate a crisp 512x512 gradient avatar PNG with the bot's emoji icon."""
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (slug or "bot").lower())
    suffix = "" if variant == "main" else f"_{variant}"
    out_path = (output_dir / f"{safe_slug}{suffix}.png").resolve()

    c1, c2 = _palette_for(slug)
    if variant == "github":
        c1 = (max(15, c1[0] // 2), max(15, c1[1] // 2), max(25, c1[2] // 2))
        c2 = (15, 23, 42)

    img = Image.new("RGBA", (size, size), (0, 0, 0, 255))
    draw = ImageDraw.Draw(img)

    for y in range(size):
        t = y / max(1, size - 1)
        r = int(c1[0] * (1 - t) + c2[0] * t)
        g = int(c1[1] * (1 - t) + c2[1] * t)
        b = int(c1[2] * (1 - t) + c2[2] * t)
        draw.line([(0, y), (size, y)], fill=(r, g, b, 255))

    pad = int(size * 0.06)
    draw.ellipse(
        [pad, pad, size - pad, size - pad],
        outline=(255, 255, 255, 42),
        width=max(2, size // 64),
    )

    glyph = (icon or "").replace("🤖", "").strip()
    rendered_emoji = False

    if glyph and Path(APPLE_EMOJI_FONT).exists():
        try:
            emoji_font = ImageFont.truetype(APPLE_EMOJI_FONT, 160)
            tmp = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
            tdraw = ImageDraw.Draw(tmp)
            bbox = tdraw.textbbox((0, 0), glyph, font=emoji_font, embedded_color=True)
            tw = max(1, bbox[2] - bbox[0])
            th = max(1, bbox[3] - bbox[1])
            tx = (256 - tw) // 2 - bbox[0]
            ty = (256 - th) // 2 - bbox[1]
            tdraw.text((tx, ty), glyph, font=emoji_font, embedded_color=True)
            target_dim = int(size * 0.62)
            scaled = tmp.resize((target_dim, target_dim), Image.Resampling.LANCZOS)
            offset = (size - target_dim) // 2
            img.alpha_composite(scaled, (offset, offset))
            rendered_emoji = True
        except Exception:
            rendered_emoji = False

    if not rendered_emoji:
        label = (slug or "B")[:2].upper()
        try:
            font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", int(size * 0.36))
        except Exception:
            font = ImageFont.load_default()
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.text(
            ((size - tw) // 2 - bbox[0], (size - th) // 2 - bbox[1]),
            label,
            fill=(255, 255, 255, 240),
            font=font,
        )

    img.convert("RGB").save(out_path, format="PNG", optimize=True)
    return out_path
