"""
agents/som_vision.py
====================
Set-of-Marks (SoM) Visual Perception Agent (Phase 4 of 2026 Vision).

Dual-Channel Perception Engine:
1. Detects Visual/Semantic Gaps where interactive elements (<canvas>, <svg>,
   unlabelled buttons, icon-only controls, cursor:pointer elements) are absent
   from the Accessibility Tree (`stable_locators`).
2. Takes high-resolution viewport screenshots and draws Set-of-Marks (SoM)
   bounding boxes with numeric labels ([1], [2], [3]) via Pillow.
3. Maps visual targets to precise pixel bounding boxes and center coordinates.
4. Emits and atomically persists `VisualPerceptionContract` to
   `qa-artifacts/visual/<module_slug>_visual_handoff.json`.
"""

from __future__ import annotations

import os
import json
import asyncio
from pathlib import Path
from engine.run_workspace import artifact_path
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import urljoin
from PIL import Image, ImageDraw, ImageFont

from logger import StructuredLogger
from utils.naming import get_module_slug
from schemas import (
    VisualTargetType,
    VisualTargetModel,
    VisualPerceptionContract,
    LifecycleStatus,
    TriageCategory,
)

log = StructuredLogger("SoMVisionAgent")


# Deterministic client-side evaluation script to discover visual interactive candidates
DISCOVER_VISUAL_CANDIDATES_JS = """
() => {
    const candidates = [];
    const elements = document.querySelectorAll(
        'canvas, svg, button, a, [role="button"], [role="img"], [onclick], [tabindex]'
    );

    const vw = window.innerWidth || document.documentElement.clientWidth;
    const vh = window.innerHeight || document.documentElement.clientHeight;

    elements.forEach((el) => {
        try {
            const rect = el.getBoundingClientRect();
            // Filter elements outside visible viewport or zero-size
            if (rect.width < 12 || rect.height < 12) return;
            if (rect.bottom < 0 || rect.top > vh || rect.right < 0 || rect.left > vw) return;

            const style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return;

            const tag = el.tagName.toLowerCase();
            const ariaLabel = (el.getAttribute('aria-label') || '').trim();
            const text = (el.innerText || el.textContent || '').trim();
            const role = (el.getAttribute('role') || '').trim();
            const hasCursorPointer = style.cursor === 'pointer';

            // Determine if element is unlabelled or visual
            const isCanvas = tag === 'canvas';
            const isSvg = tag === 'svg' || el.closest('svg') !== null;
            const isUnlabelled = !ariaLabel && !text && (tag === 'button' || role === 'button' || hasCursorPointer);
            const isInteractive = hasCursorPointer || el.hasAttribute('onclick') || tag === 'button' || tag === 'a';

            if (isCanvas || (isSvg && isInteractive) || isUnlabelled || (isInteractive && !text && !ariaLabel)) {
                let targetType = 'INTERACTIVE_AREA';
                if (isCanvas) targetType = 'CANVAS_REGION';
                else if (isSvg) targetType = 'SVG_ICON';
                else if (isUnlabelled) targetType = 'UNLABELLED_BUTTON';

                candidates.push({
                    tag: tag,
                    target_type: targetType,
                    aria_label: ariaLabel,
                    text: text.slice(0, 30),
                    box: {
                        x: Math.round(rect.left),
                        y: Math.round(rect.top),
                        width: Math.round(rect.width),
                        height: Math.round(rect.height)
                    },
                    class_name: el.className ? String(el.className).slice(0, 40) : '',
                    id: el.id || ''
                });
            }
        } catch (e) {}
    });

    return candidates;
}
"""


class SoMVisionAgent:
    def __init__(self, marks_dir: str = "output/visual-marks", base_dir: str = "qa-artifacts/visual"):
        self.marks_dir = artifact_path(marks_dir)
        self.marks_dir.mkdir(parents=True, exist_ok=True)
        self.base_dir = artifact_path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _is_duplicate_or_contained(
        box1: Dict[str, float], box2: Dict[str, float], threshold: float = 0.6
    ) -> bool:
        """
        Determines whether two bounding boxes represent duplicate/nested visual controls
        (e.g., an SVG icon wrapped inside an unlabelled anchor tag).
        """
        x1, y1, w1, h1 = float(box1.get("x", 0)), float(box1.get("y", 0)), float(box1.get("width", 0)), float(box1.get("height", 0))
        x2, y2, w2, h2 = float(box2.get("x", 0)), float(box2.get("y", 0)), float(box2.get("width", 0)), float(box2.get("height", 0))

        inter_x = max(x1, x2)
        inter_y = max(y1, y2)
        inter_w = max(0.0, min(x1 + w1, x2 + w2) - inter_x)
        inter_h = max(0.0, min(y1 + h1, y2 + h2) - inter_y)
        inter_area = inter_w * inter_h

        if inter_area <= 0:
            return False

        area1 = w1 * h1
        area2 = w2 * h2

        union_area = area1 + area2 - inter_area
        iou = inter_area / union_area if union_area > 0 else 0.0
        if iou >= threshold:
            return True

        min_area = min(area1, area2)
        if min_area > 0 and (inter_area / min_area) >= 0.80:
            c1_x, c1_y = x1 + w1 / 2.0, y1 + h1 / 2.0
            c2_x, c2_y = x2 + w2 / 2.0, y2 + h2 / 2.0
            dist_sq = (c1_x - c2_x) ** 2 + (c1_y - c2_y) ** 2
            if dist_sq <= 400:  # 20px radius
                return True

        return False

    def filter_gaps(
        self, candidates: List[Dict[str, Any]], stable_locators: List[Dict[str, Any]]
    ) -> List[VisualTargetModel]:
        """
        Filters raw DOM visual candidates against known stable semantic locators.
        If an element already has an unambiguous accessible name in stable_locators,
        it is not considered a perception gap.
        Also applies spatial deduplication (IoU / containment) to eliminate
        redundant marks on nested controls (e.g., SVG inside anchor).
        """
        known_names = {
            (loc.get("name") or "").strip().lower()
            for loc in stable_locators
            if (loc.get("name") or "").strip()
        }

        visual_targets: List[VisualTargetModel] = []
        label_counter = 1

        for cand in candidates:
            cand_text = (cand.get("text") or "").strip().lower()
            cand_label = (cand.get("aria_label") or "").strip().lower()

            # Skip if this element's text/label is already captured by semantic locator
            if (cand_text and cand_text in known_names) or (cand_label and cand_label in known_names):
                continue

            box = cand.get("box", {})
            x = float(box.get("x", 0))
            y = float(box.get("y", 0))
            w = float(box.get("width", 0))
            h = float(box.get("height", 0))

            if w <= 0 or h <= 0:
                continue

            # Check for spatial duplication against already accepted targets
            candidate_box = {"x": x, "y": y, "width": w, "height": h}
            is_duplicate = False
            for existing in visual_targets:
                if self._is_duplicate_or_contained(candidate_box, existing.bounding_box):
                    is_duplicate = True
                    break
            if is_duplicate:
                continue

            center_x = round(x + (w / 2.0), 1)
            center_y = round(y + (h / 2.0), 1)

            t_type_str = cand.get("target_type", "INTERACTIVE_AREA")
            try:
                t_type = VisualTargetType(t_type_str)
            except ValueError:
                t_type = VisualTargetType.INTERACTIVE_AREA

            tag = cand.get("tag", "element")
            desc = f"{t_type.value} [{tag}] at ({int(x)}, {int(y)}) {int(w)}x{int(h)}"
            if cand_label:
                desc += f" (label: {cand_label})"
            elif cand_text:
                desc += f" (text: {cand_text})"

            target = VisualTargetModel(
                target_id=f"mark_{label_counter}",
                target_type=t_type,
                label_number=label_counter,
                bounding_box={"x": x, "y": y, "width": w, "height": h},
                center_point={"x": center_x, "y": center_y},
                visual_description=desc,
                suggested_action="click" if t_type != VisualTargetType.CANVAS_REGION else "click",
                fallback_selector=tag,
            )
            visual_targets.append(target)
            label_counter += 1

        return visual_targets

    def draw_set_of_marks(
        self,
        image_path_or_bytes: Path | str | bytes,
        visual_targets: List[VisualTargetModel],
        output_path: Path | str
    ) -> Path:
        """
        Draws high-contrast Set-of-Marks bounding boxes and numeric badges
        onto the viewport screenshot.
        """
        if isinstance(image_path_or_bytes, (Path, str)):
            img = Image.open(image_path_or_bytes).convert("RGBA")
        else:
            import io
            img = Image.open(io.BytesIO(image_path_or_bytes)).convert("RGBA")

        overlay = Image.new("RGBA", img.size, (255, 255, 255, 0))
        draw = ImageDraw.Draw(overlay)

        # Use default bitmap font for cross-platform zero-dependency reliability
        font = ImageFont.load_default()

        # High-contrast palette: crimson boxes, bright yellow badges with black text
        box_color = (225, 29, 72, 220)       # #E11D48 crimson
        fill_box = (225, 29, 72, 35)         # semi-transparent highlight
        badge_bg = (245, 158, 11, 240)       # #F59E0B amber/yellow
        text_color = (0, 0, 0, 255)          # black

        for target in visual_targets:
            box = target.bounding_box
            x0 = box["x"]
            y0 = box["y"]
            x1 = x0 + box["width"]
            y1 = y0 + box["height"]

            # 1. Bounding box rectangle with fill tint
            draw.rectangle([x0, y0, x1, y1], outline=box_color, width=2, fill=fill_box)

            # 2. Numbered badge tag at top-left corner
            label_str = f"[{target.label_number}]"
            badge_w = 24 + (len(label_str) * 4)
            badge_h = 16
            bx0 = max(0, x0)
            by0 = max(0, y0 - badge_h) if y0 >= badge_h else y0
            bx1 = bx0 + badge_w
            by1 = by0 + badge_h

            draw.rectangle([bx0, by0, bx1, by1], fill=badge_bg, outline=box_color, width=1)
            draw.text((bx0 + 3, by0 + 2), label_str, fill=text_color, font=font)

        final_img = Image.alpha_composite(img, overlay).convert("RGB")
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        final_img.save(out_p, "PNG")
        log.info("set_of_marks_generated", path=str(out_p), marks_count=len(visual_targets))
        return out_p

    async def analyze_module(
        self,
        module: str,
        base_url: str,
        stable_locators: List[Dict[str, Any]],
        mcp_bridge: Optional[Any] = None
    ) -> VisualPerceptionContract:
        """
        Executes live Dual-Channel visual perception on a module.
        Extracts visual candidates via JavaScript evaluation, captures screenshot,
        overlays Set-of-Marks labels, and persists VisualPerceptionContract.
        """
        slug = get_module_slug(module)
        contract = VisualPerceptionContract(
            contract_id=f"vis_{slug}",
            module=module,
            module_slug=slug,
            status=LifecycleStatus.UNEXPLORED,
        )

        raw_screenshot_path = self.marks_dir / f"{slug}_raw.png"
        marked_screenshot_path = self.marks_dir / f"{slug}_som.png"

        try:
            candidates: List[Dict[str, Any]] = []

            if mcp_bridge:
                # 1. Capture visual candidates from live DOM geometry
                raw_cand = await mcp_bridge.call_tool(
                    "browser_evaluate", {"function": DISCOVER_VISUAL_CANDIDATES_JS}
                )
                if isinstance(raw_cand, str):
                    try:
                        candidates = json.loads(raw_cand)
                    except Exception:
                        candidates = []
                elif isinstance(raw_cand, list):
                    candidates = raw_cand

                # 2. Capture viewport screenshot via MCP
                try:
                    await mcp_bridge.call_tool(
                        "browser_take_screenshot",
                        {
                            "type": "png",
                            "scale": "css",
                            "filename": str(raw_screenshot_path.resolve())
                        }
                    )
                except Exception as shot_err:
                    log.warning("mcp_screenshot_fallback", error=str(shot_err))
            elif base_url:
                try:
                    from playwright.async_api import async_playwright
                    target_url = urljoin(base_url.rstrip("/") + "/", module.lstrip("/"))
                    async with async_playwright() as p:
                        browser = await p.chromium.launch(headless=True)
                        page = await browser.new_page()
                        await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                        await asyncio.sleep(2.0)
                        raw_cands = await page.evaluate(DISCOVER_VISUAL_CANDIDATES_JS)
                        candidates = raw_cands if isinstance(raw_cands, list) else []
                        await page.screenshot(path=str(raw_screenshot_path))
                        await browser.close()
                    log.info("playwright_visual_capture_complete", module=module, candidates=len(candidates))
                except Exception as pw_err:
                    log.warning("playwright_visual_perception_fallback_failed", error=str(pw_err))
            else:
                log.info("som_vision_offline_or_no_bridge", module=module)

            # Filter candidates against semantic AX tree stable locators
            visual_targets = self.filter_gaps(candidates, stable_locators)
            contract.visual_targets = visual_targets
            contract.gaps_detected = len(visual_targets)

            # If raw screenshot was captured, draw Set-of-Marks overlay
            if raw_screenshot_path.exists() and visual_targets:
                self.draw_set_of_marks(raw_screenshot_path, visual_targets, marked_screenshot_path)
                contract.screenshot_path = str(raw_screenshot_path)
                contract.marked_screenshot_path = str(marked_screenshot_path)

            contract.status = LifecycleStatus.EXPLORED
            contract.save(base_dir=self.base_dir)
            log.info("visual_perception_complete", module=module, targets=len(visual_targets))
            return contract

        except Exception as e:
            log.error("visual_perception_failed", module=module, error=str(e))
            contract.record_failure("visual_perception", TriageCategory.UNKNOWN, str(e))
            return contract
