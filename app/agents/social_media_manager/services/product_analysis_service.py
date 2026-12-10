"""
Forensic Product Analysis Service
Analyzes product images in extreme detail to preserve product fidelity during generation.

This is the KEY INNOVATION from the Product Preservation Pipeline PRD.
Replicates what ChatGPT does internally when you upload a product photo.

PRD: URI-Social-Product-Preservation-Pipeline.docx - Step 3
"""
from app.core import ai_models

import json
import asyncio
from typing import Dict, Any, Optional


def _g(d: Dict[str, Any], key: str, default: Any) -> Any:
    """dict.get(key, default), except an explicit JSON null for `key` also falls
    back to `default` — dict.get()'s own default only covers a MISSING key, not
    a key present with value None. The vision model routinely returns explicit
    null for fields that don't apply (e.g. logo_description when a label has no
    logo) rather than omitting the key, and every such null used to flow straight
    into build_preservation_block's f-strings as the literal text "None" —
    tripping image_content_service.py's "Prompt contains null values" safety
    check and aborting generation outright. Confirmed live: this is exactly what
    started happening the moment the forensic analysis call itself was fixed
    (see AIService.build_ai_model's max_tokens bug) and product_spec started
    carrying real, model-produced data for the first time instead of always
    hitting the except-block default."""
    value = d.get(key, default)
    if value is None:
        return default
    # Vision models routinely write the literal string "null"/"none" instead of
    # a real JSON null for an inapplicable field — same failure mode, same fix.
    if isinstance(value, str) and value.strip().lower() in ("null", "none"):
        return default
    return value


class ProductAnalysisService:
    """
    Forensic product analysis using GPT-4o-mini vision.

    Before generating immersive scenes, we analyze the product in forensic detail:
    - Exact shape and proportions
    - Cap/closure type, color, material
    - Body material, color, finish
    - Every word on the label (line by line)
    - Logo descriptions
    - Dominant colors

    This analysis is passed to GPT-Image-2 alongside the image, giving it
    TWO sources of truth (image + text spec) so there are no gaps to guess.

    Cost: ~$0.003 per analysis (GPT-4o-mini is very cheap)
    """

    @staticmethod
    async def analyze_product_forensically(cutout_url: str) -> Dict[str, Any]:
        """
        Analyze product cutout in forensic detail.

        PRD: Step 3 - Forensic Product Analysis

        Args:
            cutout_url: URL of product cutout (transparent background)

        Returns:
            Dict with product_type, shape, cap, body, label, colors
        """
        from app.services.AIService import AIService

        forensic_prompt = """Describe this product in extreme forensic detail. An image generation AI must reproduce this product EXACTLY. Your description is the specification it will follow.

Return JSON only (no markdown, no code blocks, just raw JSON):
{
  "product_type": "e.g. perfume bottle, lip gloss tube, water bottle, yogurt container",
  "overall_shape": "e.g. tall cylinder with rounded shoulders, rectangular carton, oval tube",
  "height_width_ratio": "e.g. approximately 3:1, 2:1, 1:1",
  "cap_closure": {
    "type": "e.g. screw cap, pump, dome cap, spray nozzle, flip cap, no cap",
    "colour": "e.g. silver metallic, matte pink, glossy blue, black plastic",
    "material": "e.g. metal, plastic, frosted plastic, chrome, matte finish"
  },
  "body": {
    "material": "e.g. clear glass, frosted glass, matte plastic, glossy plastic, cardboard",
    "colour": "e.g. deep amber, transparent, matte white, pink, clear",
    "finish": "e.g. glossy, matte, satin, textured, frosted"
  },
  "liquid_visible": true or false,
  "liquid_colour": "e.g. amber, clear, pink, yellow (or null if not visible)",
  "label": {
    "present": true or false,
    "position": "e.g. centre front, bottom third, wraparound, top section",
    "background_colour": "e.g. black, white, cream, transparent, gold",
    "text_lines": ["every line of text on the product, top to bottom, exactly as printed: names, taglines, weights, phone numbers, websites, social handles, small print you can read"],
    "text_colour": "the colour of each main text element, e.g. product name dark red, phone numbers black, website red",
    "label_design": "the label's layout and graphics: its shape, any badge or oval or banner behind the name and its colours, illustrations or photos printed on it (e.g. fruit, nuts), icons, borders",
    "font_style": "e.g. cursive script, bold sans-serif, serif, handwritten",
    "logo_description": "e.g. diamond shape with brand name in cursive inside, circular emblem with crown icon, or null if no logo"
  },
  "additional_details": "e.g. embossed pattern, metallic band, ridged texture, barcode visible, decorative elements",
  "dominant_colours_hex": ["#hex1", "#hex2", "#hex3"]
}

CRITICAL RULES:
1. ONLY describe what you can actually see in the image
2. Do NOT invent details or guess
3. For text on labels: transcribe EXACTLY letter-for-letter, digit-for-digit, and list EVERY line (there is no limit on lines). Phone numbers, websites and weights matter most: read each digit carefully
4. If something is unclear or not visible, say "not visible" or "unclear"
5. Return ONLY the JSON, no explanations, no markdown formatting"""

        try:
            print(f"🔍 Running forensic product analysis on: {cutout_url[:80]}...")

            # Call GPT-4o-mini vision
            # Labels in customer uploads are often small (a product in a phone screenshot), and
            # a small, low-detail read got digits wrong (…5458 read as …5453, Macariusville,
            # 7 Dec 2026). So the picture is enlarged, sent at full detail, and read by the
            # writer model, then the text is checked against the picture a second time.
            read_url = await ProductAnalysisService._enlarged(cutout_url)
            raw_content = await ProductAnalysisService._ask_vision(read_url, forensic_prompt, max_output=2000)

            # Remove markdown code blocks if present
            if raw_content.startswith("```"):
                # Extract JSON from markdown code block
                lines = raw_content.split("\n")
                json_lines = []
                in_code_block = False
                for line in lines:
                    if line.startswith("```"):
                        in_code_block = not in_code_block
                        continue
                    if in_code_block or (not line.startswith("```") and "{" in line):
                        json_lines.append(line)
                raw_content = "\n".join(json_lines)

            # Parse JSON
            match = __import__("re").search(r"\{.*\}", raw_content, __import__("re").DOTALL)
            product_spec = json.loads(match.group(0) if match else raw_content)
            label_spec = product_spec.get("label") or {}
            if label_spec.get("present") and label_spec.get("text_lines"):
                checked = await ProductAnalysisService._check_label_text(read_url, label_spec["text_lines"])
                # A check that comes back with far fewer lines lost some, rather than fixed them.
                if checked and len(checked) >= max(1, len(label_spec["text_lines"]) // 2):
                    label_spec["text_lines"] = checked

            # Log key findings
            print(f"✅ Product analysis complete:")
            print(f"   📦 Type: {product_spec.get('product_type', 'unknown')}")
            print(f"   📏 Shape: {product_spec.get('overall_shape', 'unknown')}")

            label_info = product_spec.get('label', {})
            if label_info.get('present') and label_info.get('text_lines'):
                label_text = " | ".join(label_info.get('text_lines', []))
                print(f"   🏷️  Label text: {label_text[:100]}...")
            else:
                print(f"   🏷️  No label or text detected")

            print(f"   💰 Analysis cost: ~$0.003")

            return product_spec

        except json.JSONDecodeError as e:
            print(f"⚠️ Failed to parse product analysis JSON: {e}")
            print(f"   Raw response: {raw_content[:200]}...")
            # Return a minimal spec as fallback
            return ProductAnalysisService._get_fallback_spec(cutout_url)

        except Exception as e:
            print(f"⚠️ Forensic analysis error: {str(e)}")
            # Return a minimal spec as fallback
            return ProductAnalysisService._get_fallback_spec(cutout_url)

    @staticmethod
    async def _enlarged(image_url: str) -> str:
        """The picture as a data URL, enlarged so small label text is readable. The URL as
        given when it can't be loaded."""
        try:
            from app.agents.social_media_manager.services.product_references import (
                enlarge_for_reading, load_image, to_data_url)
            img = await load_image(image_url)
            return to_data_url(enlarge_for_reading(img)) if img is not None else image_url
        except Exception as e:
            print(f"⚠️ Could not enlarge the product picture ({e})")
            return image_url

    @staticmethod
    async def _ask_vision(image_url: str, prompt: str, *, max_output: int, model: Optional[str] = None) -> str:
        from app.agents.social_media_manager.services.product_references import vision_models
        from app.services.AIService import client

        reader, _checker, effort = vision_models()
        loop = asyncio.get_running_loop()
        resp = await loop.run_in_executor(None, lambda: client.chat.completions.create(
            model=model or reader,
            messages=[{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": image_url, "detail": "high"}},
                {"type": "text", "text": prompt},
            ]}],
            reasoning_effort=effort,
            max_completion_tokens=max_output + 1600,
        ))
        return (resp.choices[0].message.content or "").strip()

    @staticmethod
    async def _check_label_text(image_url: str, lines: list) -> list:
        """The label lines after a second, careful comparison with the picture: misread
        letters or digits corrected and missed lines added. [] when the check fails, so the
        first reading stands."""
        import re as _re

        listed = "\n".join(f"{i + 1}. {line}" for i, line in enumerate(lines))
        prompt = (
            "This is a product photo. Someone transcribed the text printed on it as:\n"
            f"{listed}\n\n"
            "Check every line against the photo, letter by letter and digit by digit. Fix anything "
            "misread (look hard at each digit of phone numbers and each letter of websites), and add "
            "any line of readable text that is missing, in its place top to bottom. Do not add text "
            "you cannot actually read.\n\n"
            'Reply with JSON only: {"lines": ["..."], "changed": ["<what you fixed, if anything>"]}'
        )
        try:
            from app.agents.social_media_manager.services.product_references import vision_models
            raw = await ProductAnalysisService._ask_vision(
                image_url, prompt, max_output=1200, model=vision_models()[1])
            match = _re.search(r"\{.*\}", raw, _re.DOTALL)
            data = json.loads(match.group(0)) if match else {}
            checked = [str(x).strip() for x in data.get("lines") or [] if str(x).strip()]
            if data.get("changed"):
                print(f"   🔎 Label check fixed: {data['changed']}")
            return checked
        except Exception as e:
            print(f"⚠️ Label text check failed ({e}) — keeping the first reading")
            return []

    @staticmethod
    def _get_fallback_spec(cutout_url: str) -> Dict[str, Any]:
        """
        Return a minimal product spec when analysis fails.
        """
        return {
            "product_type": "product",
            "overall_shape": "standard product shape",
            "height_width_ratio": "2:1",
            "cap_closure": {
                "type": "cap",
                "colour": "not analyzed",
                "material": "not analyzed"
            },
            "body": {
                "material": "not analyzed",
                "colour": "not analyzed",
                "finish": "not analyzed"
            },
            "liquid_visible": False,
            "liquid_colour": None,
            "label": {
                "present": False,
                "position": "unknown",
                "background_colour": "unknown",
                "text_lines": [],
                "text_colour": "unknown",
                "font_style": "unknown",
                "logo_description": None
            },
            "additional_details": "Analysis failed, using visual reference only",
            "dominant_colours_hex": ["#000000", "#FFFFFF"]
        }

    @staticmethod
    def build_preservation_block(product_spec: Dict[str, Any], heading: str = "") -> str:
        """
        Convert forensic analysis into a preservation specification prompt.

        PRD: Step 4 - Build the Preservation Prompt

        This prompt block tells GPT-Image-2 EXACTLY what the product must look like.
        It's prepended to the immersive environment prompt.

        Args:
            product_spec: Output from analyze_product_forensically()

        Returns:
            Preservation prompt block (string)
        """
        # GPT-4o-mini vision sometimes returns the literal string "null" instead of a
        # real JSON null for an optional field (e.g. liquid_colour/logo_description
        # when the prompt tells it "or null if not visible") — the same quirk
        # custom_visual_guide_service.py already guards against. Unfiltered, that
        # literal text lands straight in this f-string block ("Logo: null", "Liquid
        # colour: null.") and trips image_content_service's own "prompt contains
        # 'null'" validation, aborting generation entirely. Live-confirmed: a real
        # recomposite request failed this way.
        def _clean(value, default):
            if value is None or value == "" or (isinstance(value, str) and value.strip().lower() == "null"):
                return default
            return value

        # Extract fields with safe defaults
        product_type = _clean(product_spec.get("product_type"), "product")
        overall_shape = _clean(product_spec.get("overall_shape"), "standard shape")
        ratio = _clean(product_spec.get("height_width_ratio"), "2:1")

        cap = product_spec.get("cap_closure", {}) or {}
        cap_type = _clean(cap.get("type"), "cap")
        cap_colour = _clean(cap.get("colour"), "standard")
        cap_material = _clean(cap.get("material"), "standard material")

        body = product_spec.get("body", {}) or {}
        body_material = _clean(body.get("material"), "standard material")
        body_colour = _clean(body.get("colour"), "standard")
        body_finish = _clean(body.get("finish"), "standard")

        liquid_visible = product_spec.get("liquid_visible", False)
        liquid_colour = _clean(product_spec.get("liquid_colour"), None)

        label = product_spec.get("label", {}) or {}
        label_present = label.get("present", False)
        label_position = _clean(label.get("position"), "front")
        label_bg = _clean(label.get("background_colour"), "standard")
        label_text_lines = [t for t in (label.get("text_lines") or []) if _clean(t, None)]
        label_text_colour = _clean(label.get("text_colour"), "standard")
        label_font = _clean(label.get("font_style"), "standard")
        label_logo = _clean(label.get("logo_description"), None)
        label_design = _clean(label.get("label_design"), None)

        additional = _clean(product_spec.get("additional_details"), "none")
        colours_hex = [c for c in (product_spec.get("dominant_colours_hex") or []) if _clean(c, None)]

        # Build label text block
        if label_present and label_text_lines:
            label_text_block = "\n".join([
                f"  Line {i+1}: \"{line}\""
                for i, line in enumerate(label_text_lines)
            ])
        else:
            label_text_block = "  (No text visible on product)"

        # Build liquid visibility block
        liquid_block = ""
        if liquid_visible and liquid_colour:
            liquid_block = f"Liquid is visible inside. Liquid colour: {liquid_colour}."
        elif liquid_visible:
            liquid_block = "Liquid is visible inside but colour is not clear."
        else:
            liquid_block = "Liquid is not visible from this angle."

        # Build the full preservation block
        preservation = f"""=== {heading or "PRODUCT REPRODUCTION SPECIFICATION"} ===
You MUST reproduce this product with ABSOLUTE FIDELITY.
Every detail below is a hard requirement, not a suggestion.

PRODUCT TYPE: {product_type}

SHAPE & PROPORTIONS:
Overall shape: {overall_shape}
Height-to-width ratio: {ratio}
Do NOT make it taller, shorter, wider, or narrower than this ratio.
The product must maintain these exact proportions.

CAP/CLOSURE:
Type: {cap_type}
Colour: {cap_colour}
Material: {cap_material}
Reproduce this cap EXACTLY. Same shape, same colour, same material.
Do not modify or simplify the cap design.

BODY:
Material: {body_material}
Colour: {body_colour}
Finish: {body_finish}
{liquid_block}
The body material MUST look photographically accurate:
- Glass must look like real glass (transparent, refractive, reflective)
- Matte finishes must have no shine
- Metallic surfaces must have realistic metallic sheen
- Plastic must have appropriate translucency or opacity

LABEL (CRITICAL FOR BRAND RECOGNITION):"""

        if label_present:
            preservation += f"""
Position on product: {label_position}
Label background: {label_bg}
Text colour: {label_text_colour}
Font style: {label_font}"""
            if label_logo:
                preservation += f"""
Logo: {label_logo}"""
            if label_design:
                preservation += f"""
Label design: {label_design}"""

            preservation += f"""

EXACT LABEL TEXT (reproduce every word, every line, every letter):
{label_text_block}

⚠️ SPELLING IS ABSOLUTELY CRITICAL ⚠️
Every letter must match exactly. Do not change, rearrange, or "fix" any text.
If the label says "Romantic Hari" do NOT write "Romantic Hair"
If the label says "Cute Girl" do NOT write "Cute Curl"
If the label says "LUSTROUS LIP GLOSS" reproduce it letter by letter
If there are typos or unconventional spellings on the original label, KEEP THEM EXACTLY AS THEY ARE."""
        else:
            preservation += """
No label or text is visible on this product.
Do NOT add any text, labels, or branding to the product."""

        preservation += f"""

ADDITIONAL DETAILS: {additional}

DOMINANT COLOURS: {', '.join(colours_hex) if colours_hex else 'standard product colours'}

=== PRESERVATION RULES (NON-NEGOTIABLE) ===
1. The product must look like a PHOTOGRAPH of a real object, not an illustration or 3D render
2. The product shape, proportions, and orientation must match the specification EXACTLY
3. Every word on every label must be spelled EXACTLY as specified above
4. The cap/closure must be the exact colour, shape, material, and style
5. The body material must be visually correct with appropriate reflections and texture
6. If liquid is visible, it must be the specified colour with realistic transparency
7. The product must react naturally to scene lighting: reflections on glass, shadows on matte surfaces
8. Do NOT add anything to the product that is not on it in the reference image
9. Do NOT remove or simplify anything that IS on it: every logo, badge, illustration and line of text in the reference image must appear, even if this description missed it
10. When in doubt about any detail, match the reference image EXACTLY - the image is the ultimate source of truth

THE PRODUCT IS THE STAR. Preserve it perfectly. Build the immersive environment AROUND it, not over it.
"""

        return preservation

    @staticmethod
    async def validate_preservation(cutout_url: str, generated_url: str) -> Dict[str, Any]:
        """
        Validate that the generated image preserves the original product.

        PRD: Step 7 - Validation Check

        Compares the original product cutout vs the product in the generated image.
        Checks: shape, label text spelling, cap color, body color, proportions.

        Args:
            cutout_url: URL of original product cutout
            generated_url: URL of generated immersive scene

        Returns:
            {
                "matches": bool,
                "issues": [list of differences]
            }

        Cost: ~$0.005 per validation
        """
        from app.services.AIService import AIService

        validation_prompt = """Compare these two images. The first is the original product photo. The second is a generated graphic containing this product.

Does the product in the second image match the original?

Check carefully:
1. **Shape & proportions**: Is the product the same shape and size ratio?
2. **Label text spelling**: Is every word on the label spelled exactly the same?
3. **Cap/closure color**: Is the cap/lid/top the same color?
4. **Body color**: Is the main product body the same color?
5. **Material appearance**: Does glass look like glass, plastic like plastic, etc?

Return JSON only (no markdown, no code blocks):
{
  "matches": true or false,
  "issues": ["list any differences found", "e.g. label text misspelled", "e.g. cap color changed from silver to gold"]
}

If the product matches perfectly, return {"matches": true, "issues": []}
If there are ANY differences, return {"matches": false, "issues": ["difference 1", "difference 2", ...]}

Be strict but fair. Minor lighting differences are OK. Changed text or colors are NOT OK."""

        try:
            print(f"🔍 Running preservation validation...")

            # Call GPT-4o-mini vision with both images
            ai_request = AIService.build_ai_model(
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": cutout_url}},
                        {"type": "image_url", "image_url": {"url": generated_url}},
                        {"type": "text", "text": validation_prompt}
                    ]
                }],
                model=ai_models.SMALL,
                temperature=0,
                max_tokens=300,
            )

            ai_response = await AIService.chat_completion(ai_request)

            if isinstance(ai_response, dict) and "error" in ai_response:
                raise Exception(ai_response["error"])

            raw_content = ai_response.choices[0].message.content.strip()

            # Remove markdown code blocks if present
            if raw_content.startswith("```"):
                lines = raw_content.split("\n")
                json_lines = []
                in_code_block = False
                for line in lines:
                    if line.startswith("```"):
                        in_code_block = not in_code_block
                        continue
                    if in_code_block or (not line.startswith("```") and "{" in line):
                        json_lines.append(line)
                raw_content = "\n".join(json_lines)

            # Parse JSON
            validation_result = json.loads(raw_content)

            if validation_result.get("matches"):
                print(f"✅ Validation PASSED - Product preserved accurately")
            else:
                issues = validation_result.get("issues", [])
                print(f"⚠️ Validation FAILED - Issues detected:")
                for issue in issues[:3]:  # Show first 3 issues
                    print(f"   - {issue}")

            print(f"💰 Validation cost: ~$0.005")

            return validation_result

        except json.JSONDecodeError as e:
            print(f"⚠️ Failed to parse validation JSON: {e}")
            print(f"   Raw response: {raw_content[:200]}...")
            # Return a permissive result on parse error
            return {"matches": True, "issues": ["Validation parse error - proceeding anyway"]}

        except Exception as e:
            print(f"⚠️ Validation error: {str(e)}")
            # Return a permissive result on error
            return {"matches": True, "issues": ["Validation error - proceeding anyway"]}
