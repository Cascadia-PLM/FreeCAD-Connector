"""Generate the toolbar SVG icons (run: python tools/make_icons.py).

Flat 64x64 glyphs on a rounded Cascadia-teal tile; white strokes. Kept as a
script so the set is reproducible and easy to restyle.
"""
from __future__ import annotations

import os

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "Cascadia", "resources", "icons")

TILE = "#1F6F8B"
STROKE = "#FFFFFF"
ACCENT = "#F2C14E"

HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">'
        f'<rect x="2" y="2" width="60" height="60" rx="12" fill="{TILE}"/>')
TAIL = "</svg>"
S = f'fill="none" stroke="{STROKE}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"'

ICONS = {
    "cascadia": (
        # a wave/mountain "C" mark
        f'<path d="M44 20a16 16 0 1 0 0 24" {S} stroke-width="6"/>'
        f'<path d="M14 46l10-14 8 10 8-16 10 20" {S} stroke="{ACCENT}" stroke-width="4"/>'
    ),
    "connect": (
        f'<path d="M24 40l-6 6" {S}/><path d="M40 24l6-6" {S}/>'
        f'<path d="M22 30l12 12-6 6a8.5 8.5 0 0 1-12-12z" {S}/>'
        f'<path d="M42 34L30 22l6-6a8.5 8.5 0 0 1 12 12z" {S}/>'
    ),
    "new_part": (
        f'<path d="M18 24l14-7 14 7v16l-14 7-14-7z" {S}/><path d="M18 24l14 7 14-7M32 31v16" {S}/>'
        f'<circle cx="48" cy="18" r="9" fill="{ACCENT}"/><path d="M48 13v10M43 18h10" stroke="{TILE}" stroke-width="3" stroke-linecap="round"/>'
    ),
    "link": (
        f'<path d="M27 37a9 9 0 0 1 0-13l6-6a9 9 0 0 1 13 13l-3 3" {S}/>'
        f'<path d="M37 27a9 9 0 0 1 0 13l-6 6a9 9 0 0 1-13-13l3-3" {S}/>'
    ),
    "check_out": (
        f'<path d="M32 14v24M22 28l10 10 10-10" {S}/><path d="M16 44v6h32v-6" {S}/>'
        f'<circle cx="50" cy="18" r="7" fill="{ACCENT}"/>'
    ),
    "check_in": (
        f'<path d="M32 38V14M22 24l10-10 10 10" {S}/><path d="M16 44v6h32v-6" {S}/>'
        f'<path d="M44 20l4 4 7-8" fill="none" stroke="{ACCENT}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "cancel_checkout": (
        f'<rect x="18" y="28" width="28" height="20" rx="3" {S}/><path d="M24 28v-6a8 8 0 0 1 16 0v6" {S}/>'
        f'<path d="M40 12l10 10M50 12L40 22" fill="none" stroke="{ACCENT}" stroke-width="4" stroke-linecap="round"/>'
    ),
    "get_latest": (
        f'<path d="M22 42h-3a9 9 0 0 1-1-18 12 12 0 0 1 23-4 8 8 0 0 1 5 15" {S}/>'
        f'<path d="M32 30v20M25 43l7 7 7-7" {S} stroke="{ACCENT}"/>'
    ),
    "sync_properties": (
        f'<path d="M18 28a14 14 0 0 1 24-8l4 4" {S}/><path d="M46 16v8h-8" {S}/>'
        f'<path d="M46 36a14 14 0 0 1-24 8l-4-4" {S}/><path d="M18 48v-8h8" {S}/>'
    ),
    "push": (
        f'<rect x="14" y="40" width="12" height="10" rx="2" {S}/><rect x="38" y="40" width="12" height="10" rx="2" {S}/>'
        f'<rect x="26" y="14" width="12" height="10" rx="2" {S}/><path d="M32 24v8M20 40v-8h24v8" {S}/>'
        f'<path d="M44 34l6-6 6 6" fill="none" stroke="{ACCENT}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "search": (
        f'<circle cx="28" cy="28" r="12" {S}/><path d="M37 37l11 11" {S} stroke-width="5"/>'
    ),
    "status": (
        f'<circle cx="32" cy="32" r="17" {S}/><path d="M32 30v12" {S}/><circle cx="32" cy="22" r="2.5" fill="{STROKE}"/>'
    ),
    "settings": (
        f'<circle cx="32" cy="32" r="7" {S}/>'
        f'<path d="M32 12v6M32 46v6M12 32h6M46 32h6M18 18l4 4M42 42l4 4M18 46l4-4M42 22l4-4" {S}/>'
    ),
}


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    for name, body in ICONS.items():
        with open(os.path.join(OUT, f"{name}.svg"), "w", encoding="utf-8") as f:
            f.write(HEAD + body + TAIL + "\n")
    print(f"wrote {len(ICONS)} icons to {OUT}")


if __name__ == "__main__":
    main()
