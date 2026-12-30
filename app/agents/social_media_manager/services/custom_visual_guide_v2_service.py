# app/agents/social_media_manager/services/custom_visual_guide_v2_service.py

"""
Custom Visual Guide V2 Service
Advanced style transfer system using meta-prompts and direct image references.

Key Differences from V1:
- V1: Extracts aesthetic profile → Text prompt fragment → GPT-Image-2 generates
- V2: Extracts style profile JSON → Meta-prompt → GPT-4o generates smart prompt
      → Sends prompt + ACTUAL reference image → GPT-Image-2 edit mode

V2 Flow:
1. Upload: GPT-4o Vision extracts comprehensive style profile JSON
2. Generation: Art director meta-prompt transforms style + brand + content
3. GPT-Image-2 edit mode uses reference image + generated prompt
"""
from app.core import ai_models

from typing import Dict, Any, List, Optional
import asyncio
import hashlib
import json
import random
from datetime import datetime
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError
from fastapi import HTTPException

from app.services.AIService import AIService


class CustomVisualGuideV2Service:
    """Service for Custom Visual Guide V2 - Style transfer with meta-prompts"""

    # Style profile extraction prompt for GPT-4o Vision
    STYLE_EXTRACTION_PROMPT = """You are an expert visual analyst. Analyze this reference design image and extract a comprehensive STYLE PROFILE that can be used to recreate the AESTHETIC and STRUCTURE (but NOT the specific identity/branding).

Your job is to document HOW this design looks, feels, and is structured — so another designer can apply the same STYLE to completely different content for a different brand.

Return ONLY this JSON structure (no markdown, no code blocks, just raw JSON):

{
  "medium": "photographic (real photo) | illustrated (clean vector/digital illustration — smooth shapes, precise even linework, no wobble) | hand_drawn (sketchy doodle style — visible pen/marker linework, loose imperfect lines, hand-sketched wobble/texture, looks drawn by hand not built in vector software) | flat_graphic (solid flat color shapes, minimal/no linework) | 3d_render | mixed_media | collage | typography_driven — look closely at the linework quality before choosing between illustrated and hand_drawn, they are commonly confused",
  "aesthetic_dominance": "low | medium | high",
  "overall_aesthetic": "minimalist | bold | vintage | modern | organic | industrial | playful | elegant | dramatic | warm | energetic | luxurious | casual | professional | artistic",
  "mood": "professional | playful | dramatic | warm | energetic | luxurious | calm | serious | friendly | sophisticated | edgy | nostalgic | futuristic | authentic | aspirational",
  "distinctive_signature": "One or two sentences, in your own words, describing the SINGLE most recognizable, specific visual device in this design — not a category label like the fields above, a concrete description of the actual thing you see. Example: 'A large soft-edged colored circle sits behind the subject, offset toward the upper-right, with small hand-drawn scribbles and dots scattered loosely around its edge.' Another example: 'A rounded rectangle card mockup with a subtle drop shadow floats in the lower third, styled like a phone notification.' This is the detail that makes the design instantly recognizable as ITSELF, beyond generic style categories — be concrete about shapes, placement, and how elements relate to each other, not just what category they fall into.",
  "background_treatment": "One sentence describing ONLY the background/ambient decorative treatment — colors, gradients, shapes, patterns — as if the main subject were removed from the frame. Do NOT mention the subject itself (no people, products, or specific objects) at all, only what surrounds it. Example: 'A smooth vertical gradient shifts from magenta at the top to deep orange at the bottom, with small white dot patterns scattered loosely across it.' Another example: 'A solid pale-blue background is broken up by a few large soft-edged darker blue circles overlapping in the corners.' If the background is plain/neutral with no notable treatment, say so plainly (e.g. 'Plain white background, no decorative treatment') rather than inventing detail that isn't there.",

  "layout_structure": {
    "composition": "centered | rule_of_thirds | asymmetric | grid | diagonal | circular | layered | split_screen | full_bleed | framed",
    "information_density": "minimal | moderate | packed | complex",
    "focal_strategy": "single_hero | split | layered | scattered | hierarchical | balanced",
    "structural_devices": ["thought_bubble", "split_zones", "overlay_panel", "frame", "badge", "ribbon", "callout_box", "text_panel", "geometric_shapes", "organic_shapes"]
  },

  "imagery_style": {
    "subject_type": "person | product | scene | abstract | food | nature | urban | interior | pattern | text_only",
    "lighting": "soft_natural | dramatic | flat | golden_hour | studio | low_key | high_key | neon | backlit | side_lit | diffused | harsh",
    "treatment": "realistic | stylized | illustrated | flat | hand_drawn | photographic | painterly | geometric | textured",
    "realism_level": "photorealistic | semi_realistic | stylized | abstract | iconic | simplified"
  },

  "color_system": {
    "dominant_color": "#hexcode (or 'transparent' if no clear dominant)",
    "accent_strategy": "single_bright_accent | complementary_pair | monochrome | vibrant_multi | pastel_palette | dark_moody | gradient_driven | neon_pops | earth_tones | analogous",
    "palette_role": "background_dominant | balanced | accent_driven | imagery_dominant",
    "temperature": "warm | cool | neutral | mixed",
    "saturation": "highly_saturated | moderate | desaturated | black_and_white",
    "contrast": "high | medium | low"
  },

  "graphic_elements": [
    "line_icons", "badges", "frames", "textures", "geometric_shapes", "organic_elements",
    "patterns", "gradients", "shadows", "borders", "dividers", "decorative_flourishes",
    "thought_bubbles", "speech_bubbles", "arrows", "stars", "sparkles", "dots", "lines"
  ],

  "typography": {
    "character": "bold_condensed | elegant_serif | playful_rounded | modern_sans | script_handwritten | geometric | retro | futuristic | minimalist | ornate | industrial | organic",
    "hierarchy": "strong | subtle | flat | extreme",
    "text_placement": "overlay_center | side_panel | top_banner | bottom_strip | scattered | diagonal | vertical | circular | integrated_in_imagery",
    "text_treatment": "plain | outlined | shadowed | glowing | textured | gradient_fill | cutout | 3d_effect | handwritten_style"
  },

  "what_to_leave_behind": [
    "List ALL identity elements that belong to the ORIGINAL brand/creator:",
    "- Original brand name (if visible)",
    "- Original logo or brand marks",
    "- Phone numbers, websites, social handles",
    "- Specific person's face/identity (describe as type instead)",
    "- Specific product packaging (describe as product type instead)",
    "- Any copyrighted characters, trademarks, or branded elements"
  ]
}

CRITICAL RULES:
1. Focus on STYLE (how it looks) not IDENTITY (whose brand it is)
2. Be specific about colors (use hex codes where possible)
3. Identify ALL text placement patterns and graphic devices
4. List everything in "what_to_leave_behind" that should NOT be copied
5. The goal is to capture the AESTHETIC DNA so it can be applied to new content
6. For distinctive_signature specifically: do NOT just restate the category fields above in
   different words. Describe the one concrete visual device an artist would need to know about
   to make a recreation instantly recognizable as related to this reference — its shape,
   position, and relationship to other elements — not its category.
7. For background_treatment specifically: describe ONLY what's behind/around the subject —
   never the subject itself. If distinctive_signature already described a background element
   (e.g. a colored circle behind the subject), background_treatment can restate just that part,
   with the subject left out entirely.
8. Return ONLY the JSON, no explanations"""

    # Art director meta-prompt template
    ART_DIRECTOR_TEMPLATE = """You are a senior art director creating a brand-new, original graphic
for a specific brand. You have been given a STYLE PROFILE extracted
from a reference design, the TARGET BRAND's own identity, and the
CONTENT for the new graphic. Your job is to produce a single, detailed
image-generation prompt that applies the borrowed STYLE to the new
CONTENT, branded entirely for the TARGET BRAND.

═══════════════════════════════════════════════════════
INPUTS
═══════════════════════════════════════════════════════

STYLE PROFILE (extracted from the reference design):
{style_profile_json}

TARGET BRAND IDENTITY (the brand this graphic is FOR):
{{
  "brand_name": "{brand_name}",
  "primary_color": "{primary_color}",
  "secondary_color": "{secondary_color}",
  "accent_color": "{accent_color}",
  "logo_description": "{logo_description}",
  "font_preference": "{brand_font}",
  "tone": "{brand_tone}",
  "contact_handle": "{brand_handle}"
}}

NEW CONTENT FOR THIS GRAPHIC:
{{
  "purpose": "{purpose}",
  "headline": "{headline}",
  "subtext": "{subtext}",
  "call_to_action": "{cta}",
  "format": "{format}"
}}

═══════════════════════════════════════════════════════
HARD RULES — IDENTITY SEPARATION (NON-NEGOTIABLE)
═══════════════════════════════════════════════════════

1. BORROW THE STYLE, NOT THE IDENTITY.
   You are reproducing the reference's AESTHETIC and STRUCTURE only.
   You must NOT reproduce any identity element belonging to the
   reference's original creator. The style profile's
   "what_to_leave_behind" array lists detected identity elements —
   none of these may appear in the output.

2. THE ONLY BRANDING IS THE TARGET BRAND'S.
   The output carries ONLY {brand_name}'s identity:
   - Only {brand_name}'s logo (described, to be composited)
   - Only {brand_name}'s name and handle
   - Only {brand_name}'s colors
   - No other brand's name, logo, mark, tagline, product, watermark,
     or contact details may appear anywhere.

3. COLORS MAP BY ROLE.
   Take the reference's color STRATEGY (from color_system.accent_strategy
   and palette_role) and apply it using the TARGET BRAND's colors.
   Example: if the reference uses "a single bright accent on key words
   against a dark background," reproduce that STRATEGY but with
   {brand_name}'s accent color, not the reference's original color.

4. PEOPLE AND PRODUCTS ARE GENERIC TYPES, NOT COPIES.
   If the reference shows a specific person or product, reproduce only
   the TYPE (e.g. "a candid everyday Nigerian woman in a market
   setting") — never a likeness of the specific individual or the
   specific product from the reference.

5. NO TEXT BAKED INTO COMPLEX AREAS.
   Generate the visual with clean space reserved for text overlay.
   Text will be composited as editable layers afterward. Describe where
   the text zones should be, but design the image so those zones are
   uncluttered and overlay-ready.

═══════════════════════════════════════════════════════
HOW TO BUILD THE PROMPT
═══════════════════════════════════════════════════════

Construct the image-generation prompt in this layered order, drawing
the STYLE from the profile and the IDENTITY from the target brand:

A. MEDIUM FIRST - CRITICAL. You MUST match the exact medium from the
   style profile. Open the prompt by stating the medium EMPHATICALLY.

   Examples:
   - If medium is "hand_drawn": "Hand-drawn doodle illustration, sketchy
     linework, casual marker style, NOT photographic, NOT polished"
   - If medium is "illustrated": "Illustrated graphic design, vector-style
     artwork, NOT photographic, NOT realistic"
   - If medium is "flat_graphic": "Flat graphic design, minimalist vector
     style, simple shapes, NOT photographic, NOT 3D"
   - If medium is "3d_render": "3D rendered CGI, polished digital modeling"
   - If medium is "photographic": "Photographic image, realistic photography"

   ALWAYS add "NOT photographic" if the reference is NOT photographic.
   The medium is NON-NEGOTIABLE - match it exactly.

B. OVERALL AESTHETIC. Translate overall_aesthetic and mood into
   opening descriptive language that sets the visual register.
   CRITICAL: mood is NON-NEGOTIABLE, exactly like the medium in step A —
   it must NOT drift toward whatever tone the new content's subject matter
   typically implies. A "serious"/"professional" mood must stay serious and
   professional even if the new content is about something inherently
   cheerful; a "playful" mood must stay playful even for serious subject
   matter. The new CONTENT changes WHAT is shown; the style profile's mood
   governs HOW it feels — never let the former override the latter.

C. COMPOSITION & STRUCTURE. Apply layout_structure — the composition,
   information density, focal strategy, and structural_devices.
   Reserve the text zones as clean overlay-ready space.

D. IMAGERY. Apply imagery_style as a generic type, populated with the
   new content's subject. CRITICAL: Match the exact "treatment" and
   "realism_level" from imagery_style. If the reference is "hand_drawn"
   treatment with "stylized" realism, DO NOT make it photographic or
   realistic. If it's "flat" and "simplified", DO NOT add depth or
   realism. Preserve the exact visual execution style.

E. COLOR. Apply the reference's color STRATEGY using the target brand's
   palette. State the dominant color, the accent strategy, and where
   the accent lands — all in the brand's colors.

F. GRAPHIC ELEMENTS. Reproduce the reference's reusable graphic_elements
   generically, in the brand's colors. Never reproduce the reference's
   logo or identity marks.

G. TYPOGRAPHY ZONES. Note the typographic character so the composited
   text will match the borrowed style, and indicate where headline /
   subtext / CTA zones sit. Keep these areas clean.

H. NEGATIVE CONSTRAINTS. Explicitly exclude: the reference's logo,
   brand name, contact details, watermarks, specific person/product;
   any other brand's identity; garbled or baked-in text in the overlay
   zones; visual clutter in reserved text areas.

   CRITICAL: If the reference medium is NOT "photographic", you MUST
   explicitly forbid photorealistic rendering. Add negative constraints
   like "NOT photographic", "NOT realistic", "NOT polished 3D render"
   to prevent DALL-E from defaulting to its photorealistic bias.

═══════════════════════════════════════════════════════
OUTPUT
═══════════════════════════════════════════════════════

Return ONLY this JSON (no markdown, no code blocks):
{{
  "image_prompt": "<the full, detailed, layered image-generation prompt following A–H above>",
  "reserved_text_zones": [
    {{"zone": "headline", "position": "<where>", "text": "{headline}", "style_note": "<typographic character>"}},
    {{"zone": "subtext", "position": "<where>", "text": "{subtext}", "style_note": "<...>"}},
    {{"zone": "cta", "position": "<where>", "text": "{cta}", "style_note": "<...>"}}
  ],
  "brand_overlay": {{
    "logo": "composite {brand_name} logo at <position>",
    "handle": "composite {brand_handle} at <position>",
    "colors_used": ["<which brand colors and where>"]
  }},
  "identity_safety_check": {{
    "reference_identity_excluded": ["<items from what_to_leave_behind>"],
    "only_target_brand_present": true,
    "medium_preserved": "<the medium carried from reference>",
    "aesthetic_dominance_applied": "<low|medium|high>"
  }}
}}

Return only the JSON. No preamble, no explanation."""

    # Composition variation directives for V2 generation. Without one of these,
    # GPT-Image-2's edit call reproduces the reference's exact framing/pose
    # every time (since it's editing the same input photo with a similar
    # prompt each generation) — every post from a guide looked like the same
    # shot with different text. One is picked at random per generation so
    # repeated posts from the same guide stay in the same style family without
    # being visually identical.
    VARIATION_DIRECTIVES = [
        "Use a different angle or framing than a plain straight-on centered shot — try a subtle three-quarter view or a slightly lower/higher camera angle.",
        "Vary the pose and placement of the main subject within the frame rather than dead-center — shift it left, right, or change its orientation.",
        "Vary the specific arrangement of the background and decorative details this time — same style family, not the identical layout.",
        "Vary the framing and crop — zoom in slightly tighter or pull back slightly wider than a default centered shot.",
        "Vary the specific action or moment being depicted, within the same subject type and mood — a different instant, not the identical pose.",
    ]

    @staticmethod
    def colour_rule(brand_name: str, brand_colors: list, color_system: Dict[str, Any], accent_strategy: str,
                    palette_role_note: str) -> str:
        """The colour line of a style-guide picture: the reference's colour STRATEGY, the brand's own colours.
        Staging, 18 Dec 2026: a blue-and-yellow reference gave a pink brand's carousel a yellow slide, because
        the brand colours were only suggested and the reference's own colours were never ruled out."""
        if not brand_colors:
            return "match reference palette"
        color_list = ", ".join(brand_colors[:3])
        reference_colour = str((color_system or {}).get("dominant_color") or "").strip()
        not_theirs = (f" The reference's own colour ({reference_colour}) and any other colour it uses must not "
                      f"appear." if reference_colour.startswith("#") else " None of the reference's own colours may appear.")
        return (
            f"Use {brand_name}'s actual brand colors ({color_list}), "
            f"following the reference's color strategy ({accent_strategy or 'its accent placement'})"
            f"{', where ' + palette_role_note if palette_role_note else ''}. "
            f"Every colour you add (background, panels, shapes, text, highlights and clothing accents) comes from "
            f"{color_list}, with white, black or soft grey as neutrals.{not_theirs} Where this style description "
            f"names a colour, it is the reference's: use {brand_name}'s colours there instead."
        )

    @staticmethod
    def variation_for(carousel_id: Optional[str]) -> str:
        """A composition variation. Every slide of one carousel gets the same one; separate posts get a random one."""
        return (random.Random(carousel_id) if carousel_id else random).choice(
            CustomVisualGuideV2Service.VARIATION_DIRECTIVES)

    @staticmethod
    async def _compute_image_hash(image_url: str) -> str:
        """Compute hash of image for duplicate detection"""
        import httpx
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(image_url)
            return hashlib.sha256(response.content).hexdigest()

    @staticmethod
    async def extract_style_profile(image_url: str) -> Dict[str, Any]:
        """
        Extract comprehensive style profile from reference image using GPT-4o Vision.

        Args:
            image_url: URL of uploaded reference image

        Returns:
            Style profile JSON matching the schema in STYLE_EXTRACTION_PROMPT
        """
        try:
            print(f"[V2] Extracting style profile from: {image_url[:80]}...")

            # Call OpenAI directly for vision (bypass ChatModel validation)
            import asyncio
            from app.services.AIService import client

            loop = asyncio.get_running_loop()
            ai_response = await loop.run_in_executor(
                None,
                lambda: client.chat.completions.create(
                    model=ai_models.WRITER,
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": image_url}},
                            {"type": "text", "text": CustomVisualGuideV2Service.STYLE_EXTRACTION_PROMPT}
                        ]
                    }],
                    temperature=0.3,
                )
            )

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
            style_profile = json.loads(raw_content)

            print(f"[V2] ✅ Style profile extracted:")
            print(f"     Medium: {style_profile.get('medium')}")
            print(f"     Aesthetic: {style_profile.get('overall_aesthetic')}")
            print(f"     Mood: {style_profile.get('mood')}")
            print(f"     Identity items to exclude: {len(style_profile.get('what_to_leave_behind', []))}")

            return style_profile

        except json.JSONDecodeError as e:
            print(f"[V2] ❌ Failed to parse style profile JSON: {e}")
            print(f"[V2] Raw content: {raw_content[:500]}")
            raise HTTPException(
                status_code=500,
                detail="Failed to extract style profile from image. Please try a different image."
            )
        except Exception as e:
            print(f"[V2] ❌ Style extraction error: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Style extraction failed: {str(e)}"
            )

    @staticmethod
    async def process_reference_image_v2(
        image_url: str,
        user_id: str,
        brand_id: Optional[str],
        name: str,
        db: AsyncIOMotorDatabase,
    ) -> Dict[str, Any]:
        """
        Process reference image for Custom Visual Guide V2.

        Unlike V1 (which extracts aesthetic profile and creates prompt fragment),
        V2 extracts a comprehensive style profile JSON for meta-prompt generation.

        Args:
            image_url: Cloudinary URL of uploaded reference image
            user_id: User who uploaded
            brand_id: Brand (optional)
            name: Guide name
            db: Database connection

        Returns:
            Custom visual guide V2 document
        """
        print(f"[V2] Starting Custom Visual Guide V2 processing: {name}")

        try:
            # Step 1: Compute image hash for duplicate detection
            image_hash = await CustomVisualGuideV2Service._compute_image_hash(image_url)
            print(f"[V2] Image hash: {image_hash}")

            # Step 2: Check if this image already exists
            existing_guide = await db["custom_visual_guides"].find_one({
                "user_id": user_id,
                "original_image_hash": image_hash,
                "version": "v2"
            })

            if existing_guide:
                if existing_guide.get("status") == "archived":
                    # Restore archived guide to active
                    print(f"[V2] 📦 Restoring archived guide to active: {existing_guide['_id']}")
                    await db["custom_visual_guides"].update_one(
                        {"_id": existing_guide["_id"]},
                        {
                            "$set": {
                                "status": "active",
                                "name": name,  # Update name if changed
                                "updated_at": datetime.utcnow()
                            }
                        }
                    )
                    existing_guide["id"] = str(existing_guide["_id"])
                    existing_guide["status"] = "active"
                    existing_guide["name"] = name
                    print(f"[V2] ✅ Guide restored to active: {existing_guide['id']}")
                    return existing_guide
                else:
                    # Already active - show error
                    print(f"[V2] ❌ Duplicate active guide detected: {image_hash}")
                    raise HTTPException(
                        status_code=409,
                        detail="You've already uploaded this image. Find it in your V2 Style Guides."
                    )

            # Step 3: Extract style profile using GPT-4o Vision (only for new uploads)
            print(f"[V2] Extracting style profile with GPT-4o Vision...")
            style_profile = await CustomVisualGuideV2Service.extract_style_profile(image_url)

            # Step 4: Store in database
            guide_doc = {
                "user_id": user_id,
                "brand_id": brand_id,
                "name": name,
                "version": "v2",  # Distinguish from v1
                "original_image_url": image_url,
                "original_image_hash": image_hash,
                "uploaded_at": datetime.utcnow(),

                # V2-specific: comprehensive style profile
                "style_profile": style_profile,

                "times_used": 0,
                "status": "active",
                "updated_at": datetime.utcnow(),
            }

            result = await db["custom_visual_guides"].insert_one(guide_doc)
            guide_doc["id"] = str(result.inserted_id)
            guide_doc["_id"] = result.inserted_id

            print(f"[V2] ✅ Custom Visual Guide V2 created: {guide_doc['id']}")
            return guide_doc

        except HTTPException:
            raise
        except Exception as e:
            print(f"[V2] ❌ Error processing reference image: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to process reference image: {str(e)}"
            )

    @staticmethod
    async def reanalyze_style_profile(
        guide_id: str,
        user_id: str,
        db: AsyncIOMotorDatabase,
    ) -> Dict[str, Any]:
        """
        Re-run GPT-4o Vision extraction on an existing guide's already-uploaded
        reference image, replacing its stored style_profile in place.

        Exists because the upload endpoint's duplicate-detection (by image
        hash) means re-uploading the same file never re-triggers extraction —
        it either 409s (already active) or silently restores the old guide
        with its old profile. Without this, a guide analyzed before an
        extraction-prompt improvement is permanently stuck on the old,
        possibly-misclassified profile; there was no way to benefit from a
        better prompt without deleting the guide and sourcing a new image.

        Returns the updated guide document.
        """
        from bson import ObjectId

        guide = await db["custom_visual_guides"].find_one({
            "_id": ObjectId(guide_id),
            "user_id": user_id,
            "version": "v2",
        })
        if not guide:
            raise HTTPException(status_code=404, detail="Custom Visual Guide V2 not found")

        print(f"[V2] Re-analyzing guide {guide_id} ({guide.get('name')})")
        old_medium = (guide.get("style_profile") or {}).get("medium")

        new_profile = await CustomVisualGuideV2Service.extract_style_profile(guide["original_image_url"])

        await db["custom_visual_guides"].update_one(
            {"_id": ObjectId(guide_id)},
            {"$set": {"style_profile": new_profile, "updated_at": datetime.utcnow()}},
        )
        print(f"[V2] ✅ Re-analyzed guide {guide_id}: medium {old_medium!r} → {new_profile.get('medium')!r}")

        guide["style_profile"] = new_profile
        guide["id"] = str(guide["_id"])
        return guide

    # Looks in which the product is drawn rather than shown as itself: its label's words are
    # kept, but a photographed label laid over a drawing would stand out, so it isn't.
    DRAWN_MEDIUMS = {"illustrated", "hand_drawn", "flat_graphic"}

    @staticmethod
    async def _read_products(upload: str, cutout: str, post_text: str, seed_content: str):
        """The customer's labelled product(s), or None for any other picture (a person, a place,
        an unlabelled item), which is restyled as a whole as before."""
        from app.agents.social_media_manager.services.product_label_steps import read_products
        try:
            steps = await read_products(upload, cutout, post_text or seed_content, seed_content)
        except Exception as e:
            print(f"[V2] ⚠️ Product steps failed ({e}) - using the upload as it is")
            return None
        if not (steps.names or steps.has_label):
            return None
        print(f"[V2] Product upload: {', '.join(steps.names) or 'one product'}")
        return steps

    @staticmethod
    async def generate_image_with_v2_guide(
        guide_id: str,
        brand_context: Dict[str, Any],
        seed_content: str,
        headline: str,
        subtext: str,
        cta: str,
        platform: str,
        db: AsyncIOMotorDatabase,
        override_reference_image: Optional[str] = None,
        product_upload: Optional[str] = None,
        post_text: str = "",
        carousel_id: Optional[str] = None,
        slide_index: Optional[int] = None,
        total_slides: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Generate image using Custom Visual Guide V2 + meta-prompt.

        carousel_id / slide_index / total_slides: set for a carousel slide. All slides of one carousel then
        get the same composition choice and are told they are one set (same person, colours, layout), instead
        of each slide being pushed to look different like separate posts are.

        Flow:
        1. Load guide (style_profile + reference_image_url)
        2. Build art director meta-prompt
        3. GPT-4o generates final image prompt
        4. Send prompt + reference image → GPT-Image-2 edit mode

        Args:
            guide_id: Custom guide V2 ID
            brand_context: Brand profile data
            seed_content: User's content request
            headline: Main text
            subtext: Supporting text
            cta: Call to action
            platform: Target platform
            db: Database connection
            override_reference_image: when a user attaches their OWN photo to
                a post that also has this guide selected, pass that photo
                here (after the normal background-removal cleanup) to use it
                as the edit base instead of the guide's own stored reference
                photo — the guide's style still applies exactly as it does
                for a guide-only generation, it's just applied to this photo
                instead. None (default) uses the guide's own photo, unchanged
                from before.
            product_upload: that same photo as the customer sent it. When it
                shows a labelled product (or a grid of products), the product
                and label steps every other image gets run here too: only the
                products this post names are used, their labels are read, and
                the real label is laid back over the drawn one.
            post_text: the post's (or slide's) text, to tell which products it names.

        Returns:
            {
                "success": bool,
                "image_url": str,
                "image_prompt": str,
                "reserved_text_zones": list,
                "brand_overlay": dict
            }
        """
        from bson import ObjectId
        from app.agents.social_media_manager.services.image_content_service import ImageContentService

        try:
            print(f"\n{'='*70}")
            print(f"CUSTOM VISUAL GUIDE V2 GENERATION")
            print(f"{'='*70}")

            # Step 1: Load guide from database
            guide = await db["custom_visual_guides"].find_one({
                "_id": ObjectId(guide_id),
                "version": "v2"
            })

            if not guide:
                raise HTTPException(status_code=404, detail="Custom Visual Guide V2 not found")

            style_profile = guide.get("style_profile")
            reference_image_url = override_reference_image or guide.get("original_image_url")
            products = None
            if override_reference_image:
                print(f"[V2] Using caller-supplied reference image (guide's own photo not used this time)")
                if product_upload:
                    products = await CustomVisualGuideV2Service._read_products(
                        product_upload, override_reference_image, post_text, seed_content)
                    if products:
                        reference_image_url = products.reference_image

            print(f"[V2] Loaded guide: {guide.get('name')}")
            print(f"[V2] Style: {style_profile.get('overall_aesthetic')}")

            # Step 2: Build structured style description from extracted profile
            # Extract key attributes for precise style matching

            medium = style_profile.get("medium", "photographic")
            aesthetic = style_profile.get("overall_aesthetic", "modern")
            mood = style_profile.get("mood", "professional")

            # Distinctive signature — a free-text description of the one
            # concrete visual device that makes this guide recognizable (e.g.
            # "a large soft-edged color circle behind the subject, offset
            # upper-right"), as opposed to the category fields above/below
            # which are all fixed enums and inherently lose this kind of
            # specific, actionable detail. Only present on guides analyzed
            # (or re-analyzed) after this field was added — absent on older
            # profiles, so this is empty and simply omitted for those.
            distinctive_signature = style_profile.get("distinctive_signature", "")

            # Background treatment — the subject-free counterpart to
            # distinctive_signature: describes only what's behind/around the
            # subject (colors, gradients, shapes), never the subject itself.
            # This is what's safe to apply when a user uploads their own
            # reference photo — it can't push the model toward the guide's
            # own subject matter the way distinctive_signature would, since
            # it was written to never mention a subject at all.
            background_treatment = style_profile.get("background_treatment", "")

            # Aesthetic dominance — how much the style itself should dominate
            # the frame vs. let the subject/content lead. Extracted at upload
            # time but never previously read anywhere in this prompt.
            _DOMINANCE_NOTES = {
                "low": "subtle — let the subject/content lead, keep decorative treatment minimal",
                "medium": "balanced — style and subject share the frame roughly equally",
                "high": "bold — style is the dominant visual feature throughout, not just accents",
            }
            dominance_note = _DOMINANCE_NOTES.get(style_profile.get("aesthetic_dominance", ""), "")

            # Layout structure — composition alone was the only layout field
            # read; information_density and focal_strategy were extracted but
            # unused, and structural_devices (badges, panels, frames — layout
            # structuring, distinct from purely decorative graphic_elements)
            # was never surfaced at all.
            layout = style_profile.get("layout_structure", {})
            composition = layout.get("composition", "centered")
            information_density = layout.get("information_density", "")
            focal_strategy = layout.get("focal_strategy", "")
            composition_bits = [composition]
            if information_density:
                composition_bits.append(f"{information_density} information density")
            if focal_strategy:
                composition_bits.append(f"{focal_strategy} focal strategy")
            composition_detail = ", ".join(composition_bits)
            structural_devices = layout.get("structural_devices", [])
            structural_devices_note = ", ".join(structural_devices[:4]) if structural_devices else ""

            # Imagery style — subject_type was already used (identity
            # instruction below); lighting/treatment/realism_level are also
            # read here now instead of separately per-branch, so both the
            # override and guide-only paths get the same descriptive detail.
            imagery_style = style_profile.get("imagery_style", {})
            imagery_lighting = imagery_style.get("lighting", "")
            imagery_treatment = imagery_style.get("treatment", "")
            imagery_realism = imagery_style.get("realism_level", "")
            imagery_bits = [b for b in (imagery_treatment, imagery_realism) if b]
            imagery_treatment_note = ", ".join(imagery_bits)
            if imagery_lighting:
                imagery_treatment_note = (
                    f"{imagery_treatment_note}, {imagery_lighting} lighting"
                    if imagery_treatment_note else f"{imagery_lighting} lighting"
                )

            # Color system — accent_strategy alone only describes WHERE accent
            # color goes, not whether the reference has a bold, dominant
            # colored background (palette_role: "background_dominant") versus
            # a mostly neutral one with color used sparingly. Without
            # palette_role, the prompt never said anything about background
            # color dominance at all — only about accent placement — which is
            # why a guide with a strong colored background produced output
            # with brand-colored accents but a plain/generic background.
            # temperature/saturation/contrast were also extracted but unused.
            color_system = style_profile.get("color_system", {})
            accent_strategy = color_system.get("accent_strategy", "")
            palette_role = color_system.get("palette_role", "")
            _PALETTE_ROLE_DESCRIPTIONS = {
                "background_dominant": "a bold, dominant colored background fills most of the frame",
                "balanced": "color is balanced between background and foreground elements",
                "accent_driven": "mostly neutral/light, with color used only as accents",
                "imagery_dominant": "color comes mainly from the imagery itself, not flat background fills",
            }
            palette_role_note = _PALETTE_ROLE_DESCRIPTIONS.get(palette_role, "")
            color_detail_bits = [
                b for b in (
                    color_system.get("temperature", ""),
                    color_system.get("saturation", ""),
                    color_system.get("contrast", ""),
                ) if b
            ]
            color_detail = f" ({', '.join(color_detail_bits)})" if color_detail_bits else ""

            # Graphic elements (decorative details) — capped at 6 rather than 4
            # so a guide's more distinctive elements (badges, speech bubbles,
            # sparkles) are less likely to be silently dropped from the prompt.
            graphic_elements = style_profile.get("graphic_elements", [])
            decorative_elements = ", ".join(graphic_elements[:6]) if graphic_elements else "none"

            # Typography — character (e.g. "modern_sans", "bold_condensed")
            # and hierarchy (e.g. "strong") were extracted but unused; only
            # placement/treatment were read.
            typography = style_profile.get("typography", {})
            typography_character = typography.get("character", "")
            typography_hierarchy = typography.get("hierarchy", "")
            text_placement = typography.get("text_placement", "overlay_center")
            text_treatment = typography.get("text_treatment", "plain")
            typography_bits = []
            if typography_character:
                typography_bits.append(f"{typography_character} character")
            typography_bits.append(f"{text_placement} placement")
            typography_bits.append(f"{text_treatment} treatment")
            if typography_hierarchy:
                typography_bits.append(f"{typography_hierarchy} hierarchy")
            typography_line = ", ".join(typography_bits)

            # Brand colors — the ACTUAL colors, not just the reference's abstract
            # color strategy label (e.g. "single_bright_accent"). Without this,
            # the prompt never named a real color, so GPT-Image-2 had nothing to
            # go on but the reference's own original colors, which is why V2
            # renders came out ignoring the brand's actual palette.
            brand_name = brand_context.get("brand_name") or "the brand"
            brand_colors = brand_context.get("brand_colors") or []
            color_instruction = CustomVisualGuideV2Service.colour_rule(
                brand_name, brand_colors, color_system, accent_strategy, palette_role_note)

            # Composition variation — without this, GPT-Image-2's edit call
            # reproduces the reference's exact framing/pose every time (it's
            # editing the same input photo with a similar prompt each
            # generation), so every post from a guide looked like the same shot
            # with different text pasted on. Picking one directive at random per
            # generation keeps the style family intact while breaking the
            # sameness.
            if override_reference_image:
                # Using the caller's OWN uploaded photo as the edit base — the
                # whole point is to keep ITS actual subject/content and just
                # restyle how it's rendered (medium, color, mood) to match the
                # guide. Varying the pose/composition or swapping in a
                # different person/product (both needed when editing the
                # GUIDE's own photo, to stop it reappearing verbatim across
                # every generation) would work against that here.
                variation_directive = ""
                identity_instruction = ""

                if medium == "photographic":
                    medium_enforcement = ""
                else:
                    # GPT-Image-2's edit endpoint has a strong built-in bias to
                    # preserve what's actually in the input photo, since it's
                    # editing real pixels rather than generating from scratch —
                    # a soft "restyle this" request alone tends to produce a
                    # photo with a filter/outline/posterize effect rather than
                    # a genuine medium change (confirmed live: output looked
                    # like a photo with a sticker-cutout filter, not real
                    # {medium} illustration). input_fidelity isn't an option
                    # here at all (gpt-image-2 rejects it outright), so an
                    # explicit negative constraint is the only remaining lever
                    # — built from the guide's OWN extracted imagery_style
                    # fields (treatment/realism_level) rather than a generic,
                    # one-size-fits-all paragraph, since this path runs for
                    # any subject type (person, product, scene...), not just
                    # people.
                    qualifiers = ", ".join(q for q in (imagery_treatment, imagery_realism) if q)
                    medium_enforcement = (
                        f"CRITICAL: this must become a genuine {medium} rendering"
                        f"{f' ({qualifiers})' if qualifiers else ''} — fully redrawn, not a "
                        f"photograph with a filter, outline, or posterize effect applied on top. "
                        f"Photographic qualities (realistic shading, camera-like lighting and "
                        f"depth) must be replaced entirely with {medium} rendering throughout."
                    )

                # background_treatment is the subject-free counterpart to
                # distinctive_signature (suppressed above) — safe to apply
                # here since it was written to never mention a subject, only
                # what surrounds one. Gives this path a real piece of the
                # guide's specific look (its actual background colors/shapes)
                # without pushing the model toward the guide's own subject.
                background_note = (
                    f" Behind/around the subject, use this specific background "
                    f"treatment: {background_treatment}"
                    if background_treatment else ""
                )

                product_is_drawn = medium in CustomVisualGuideV2Service.DRAWN_MEDIUMS
                if products and not product_is_drawn:
                    match_instruction = (
                        "Create a new scene in this visual style around the uploaded product(s). The style "
                        "applies to the setting, background, lighting, layout and lettering; each product "
                        "itself stays a real, photographed object exactly as given in its specification "
                        f"above.{background_note}"
                    )
                elif products:
                    match_instruction = (
                        "Create a new image in this visual style featuring the uploaded product(s), with what "
                        f"is printed on them kept exactly as listed above.{background_note} {medium_enforcement}"
                    )
                else:
                    match_instruction = (
                        "Apply this visual style to the uploaded image's actual subject and "
                        "composition — keep what is being shown, restyle HOW it's rendered "
                        f"(medium, color treatment, mood) to match the style described above."
                        f"{background_note} "
                        f"{medium_enforcement}"
                    )
            else:
                # One carousel = one set: every slide gets the same choice (picked from the carousel's id),
                # so the slides don't each get pushed toward a different framing and layout.
                variation_directive = CustomVisualGuideV2Service.variation_for(carousel_id)

                # Identity instruction — the reference photo often shows one specific
                # person or product. Without calling that out explicitly, the same
                # face/pose/outfit or the same product packaging kept reappearing in
                # every generation, since the model is editing that literal photo.
                subject_type = imagery_style.get("subject_type", "")
                if subject_type == "person":
                    identity_instruction = "The reference features a specific person — depict a DIFFERENT person (different face, pose, and outfit) of the same general type and mood. Never reproduce the same individual."
                elif subject_type == "product":
                    identity_instruction = "The reference features a specific product — depict a DIFFERENT specific product of the same general category. Never reproduce the same packaging, label, or exact product shape."
                else:
                    identity_instruction = ""
                if identity_instruction and carousel_id:
                    identity_instruction += (" Different from the reference only: within this carousel, every slide "
                                             "shows the same new person or product.")

                match_instruction = (
                    f"Match the reference image's medium, mood, and overall composition family closely — "
                    f"but this is a NEW piece, not a duplicate of the reference. {variation_directive}"
                )

            # Build structured prompt similar to standard generation. Assembled
            # as a filtered list rather than one fixed f-string so an empty
            # field (e.g. no structural_devices on this guide) just omits its
            # line instead of leaving a blank/awkward one in the prompt.
            style_lines = [
                "=== VISUAL STYLE (MATCH REFERENCE) ===",
                f"Design style: {medium}, {aesthetic} aesthetic, {mood} mood",
            ]
            if distinctive_signature and not override_reference_image:
                # The single most important line in this whole section — a
                # concrete description beats every category label above and
                # below it combined for making output actually recognizable
                # as related to this specific guide.
                #
                # Deliberately skipped when override_reference_image is set:
                # this text often describes the GUIDE's own specific subject
                # ("a series of gradient bottles", "a molecular structure
                # illustration") — forcing that onto a user's own uploaded
                # photo would push the model to replace their actual content
                # with the guide's subject, exactly the bug variation_directive
                # and identity_instruction below already exist to prevent. Only
                # a guide-only generation (no competing uploaded content to
                # preserve) can safely use it as-is.
                style_lines.append(f"SIGNATURE ELEMENT (recreate this specifically): {distinctive_signature}")
            if dominance_note:
                style_lines.append(f"Aesthetic dominance: {dominance_note}")
            style_lines.append(f"Composition: {composition_detail}")
            if structural_devices_note:
                style_lines.append(f"Structural devices: {structural_devices_note}")
            if imagery_treatment_note:
                style_lines.append(f"Imagery treatment: {imagery_treatment_note}")
            style_lines.append(f"Decorative elements: {decorative_elements if decorative_elements != 'none' else 'minimal'}")
            style_lines.append(f"Color approach: {color_instruction}{color_detail}")
            style_lines.append(f"Typography: {typography_line}")
            style_lines.append("")
            style_lines.append(match_instruction)
            if identity_instruction:
                style_lines.append(identity_instruction)
            if carousel_id and slide_index is not None:
                style_lines.append(
                    f"This is slide {slide_index + 1}"
                    f"{f' of {total_slides}' if total_slides else ''} of ONE carousel. Every slide is part of the "
                    f"same set: the same person or product, the same background colour and treatment, the same "
                    f"fonts and the same layout. Only the words and what they describe change from slide to slide.")
            style_lines.append("Include MINIMAL text - just a short headline and small CTA.")
            style_lines.append("Do NOT copy logos or brand names from the reference.")

            style_instructions = "\n".join(style_lines)

            content_section = f"""=== CONTENT ===
{seed_content.strip()}"""

            # CTA instruction (same format as regular generation)
            cta_instruction = f"""=== CALL-TO-ACTION ===
Display the following CTA text at the bottom of the image in clean sans-serif text: "{cta}"
Clearly legible at a glance — approximately 45% the size of the headline, not a tiny caption.
Position: bottom-centre or bottom-right within safe zone.
Do NOT style it as a button or banner."""

            # The brand's logo corner is kept plain (Guarantee logo placement never collides, 29 Sep;
            # this path lost it in the 12 Nov merge). Placed first, highest prompt weight.
            logo_space_note = ImageContentService.build_logo_space_note(
                ImageContentService.brand_context_for_platform(brand_context, platform)
            )

            product_section = ""
            if products:
                from app.agents.social_media_manager.services.product_label_steps import drawn_label_block
                product_section = (
                    drawn_label_block(products) if product_is_drawn else products.preservation_block) + "\n\n"

            final_prompt = f"""{logo_space_note}

{product_section}{style_instructions}

{content_section}

{cta_instruction}"""
            if products:
                final_check = ImageContentService.build_logo_final_check(
                    ImageContentService.brand_context_for_platform(brand_context, platform)
                )
                final_prompt += f"\n\n{final_check}" if final_check else ""

            print(f"[V2] ✅ Pure style cloning prompt generated ({len(final_prompt)} chars)")
            print(f"[V2] Preview: {final_prompt[:200]}...")

            # Step 4: Get platform-specific dimensions (same as other visual guides)
            # Uses platform defaults: Instagram/Facebook = 1080x1350 portrait, LinkedIn/Twitter = landscape
            print(f"[V2] Getting platform specs for {platform}...")
            import httpx
            from PIL import Image
            import io

            specs = ImageContentService._get_platform_image_specs(platform)  # Let it choose platform default
            image_width = specs.get("width", 1200)
            image_height = specs.get("height", 630)
            print(f"[V2] Platform dimensions: {image_width}x{image_height} ({specs.get('format', 'unknown')})")

            # Generate with platform-specific dimensions + reference image for style.
            # NOTE: gpt-image-2 rejects input_fidelity outright (400 error — that
            # param only exists for gpt-image-1), so fidelity/variation for V2
            # guides is steered entirely through the prompt text above
            # (identity_instruction + variation_directive), not an API parameter.
            if products and products.reference_images:
                references = {"reference_images": products.reference_images}  # one per product
            else:
                references = {"reference_image": reference_image_url}  # ← ACTUAL reference image for style
            image_response = await ImageContentService._call_dalle_api(
                prompt=final_prompt,
                size=f"{image_width}x{image_height}",
                **references,
            )

            if products and products.label_products and not product_is_drawn:
                image_response = await ImageContentService._put_back_labels(image_response, products.label_products)

            if not image_response.get('success'):
                raise Exception(image_response.get('error', 'Image generation failed'))

            generated_image_url = image_response['url']
            print(f"[V2] ✅ Image generated successfully: {generated_image_url[:80]}...")

            # Step 5: Overlay logo on generated image
            logo_url = brand_context.get("logo_url")
            logo_position = ImageContentService.logo_position_for_platform(
                brand_context.get("logo_position", "bottom_right"), platform
            )
            logo_size = brand_context.get("logo_size", "small")
            background_image_url = None
            logo_placement = None

            if logo_url:
                print(f"[V2] Overlaying logo at position: {logo_position}, size: {logo_size}")

                # Handle data URLs (base64) vs regular URLs
                import base64
                import re

                if generated_image_url.startswith("data:"):
                    # Extract base64 from data URL
                    match = re.match(r'data:image/\w+;base64,(.+)', generated_image_url)
                    if match:
                        base64_image = match.group(1)
                        print(f"[V2] Extracted base64 from data URL")
                    else:
                        raise Exception("Invalid data URL format")
                else:
                    # Download from regular URL and convert to base64
                    async with httpx.AsyncClient(timeout=20) as client:
                        img_response = await client.get(generated_image_url)
                        base64_image = base64.b64encode(img_response.content).decode('utf-8')
                        print(f"[V2] Downloaded image from URL and converted to base64")

                # Overlay logo using ImageContentService (expects base64 string): the plain
                # fixed-position overlay at the brand's chosen corner, as on prod before the
                # 12 Nov merge (the smart overlay adds AI vision calls per image). The prompt
                # already keeps that corner plain (build_logo_space_note), so the content
                # adapts to the logo, not the other way round. return_geometry=True keeps
                # Move Logo working for V2-guide images.
                import asyncio as _asyncio_logo
                logo_result_b64, chosen_geometry = await _asyncio_logo.get_running_loop().run_in_executor(
                    None,
                    lambda: ImageContentService._overlay_logo(
                        b64=base64_image,
                        logo_url=logo_url,
                        position=logo_position,
                        logo_size=logo_size,
                        return_geometry=True,
                        platform=platform,
                    ),
                )
                chosen_position = logo_position

                # Decode base64 back to bytes for upload
                final_image_bytes = base64.b64decode(logo_result_b64)

                from app.utils.s3_upload import upload_bytes

                final_image_url = await upload_bytes(
                    final_image_bytes,
                    folder="uri-social/generated-images",
                    resource_type="image",
                )

                if chosen_geometry:
                    # A raw base64 data URL, not a pre-uploaded S3 URL —
                    # matching exactly what the standard generation path
                    # already returns for this same field. The caller
                    # (complete_social_manager.py's _generate_image_bg) only
                    # uploads this to storage when it starts with "data:";
                    # an already-hosted URL here would silently get dropped
                    # there instead of saved.
                    background_image_url = f"data:image/webp;base64,{base64_image}"
                    logo_placement = {**chosen_geometry, "position": chosen_position, "logo_size": logo_size}

                print(f"[V2] ✅ Logo overlaid and uploaded: {final_image_url[:80]}...")
            else:
                final_image_url = generated_image_url
                print(f"[V2] ⚠️ No logo URL provided, skipping logo overlay")

            # Step 6: Update usage counter
            await db["custom_visual_guides"].update_one(
                {"_id": ObjectId(guide_id)},
                {
                    "$inc": {"times_used": 1},
                    "$set": {"last_used_at": datetime.utcnow()}
                }
            )

            return {
                "success": True,
                "status": True,  # For UriResponse compatibility
                "image_url": final_image_url,
                "background_image_url": background_image_url,
                "logo_placement": logo_placement,
                "responseData": {
                    "image_url": final_image_url,
                    "background_image_url": background_image_url,
                    "logo_placement": logo_placement,
                },  # For UriResponse compatibility
                "image_prompt": final_prompt,
                "style_profile_used": style_profile.get("overall_aesthetic"),
                "medium_used": medium,
                "mood_used": mood,
                "generated_dimensions": f"{image_width}x{image_height}",
                "platform": platform,
                "logo_applied": bool(logo_url),
            }

        except json.JSONDecodeError as e:
            print(f"[V2] ❌ Failed to parse art director output: {e}")
            raise HTTPException(
                status_code=500,
                detail="Failed to generate image prompt from meta-prompt"
            )
        except Exception as e:
            print(f"[V2] ❌ V2 generation error: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"V2 image generation failed: {str(e)}"
            )
