from app.core import ai_models
# app/agents/social_media_manager/services/image_content_service.py

from app.core.ai_credit import is_out_of_credit
import asyncio
import contextvars
import os
from typing import Dict, List, Any, Optional
from datetime import datetime
from bson import ObjectId

from app.domain.responses.uri_response import UriResponse
from app.services.AIService import AIService



# Image models given a "reserved logo zone" tend to draw that zone (a dotted
# placeholder box). Every mention of the logo corner carries this sentence.
NO_MARK_LOGO = (
    "Do NOT mark that area in any way: no dotted or dashed lines, no outline, frame, box, border, placeholder, label or watermark — it must look like ordinary background that simply continues."
)

class ImageContentService:
    """
    AI-powered image generation service for social media content
    
    This service:
    - Generates DALL-E images based on content and brand guidelines
    - Creates platform-optimized images (different sizes/formats)
    - Combines text and images for complete social media posts
    - Manages image assets and storage
    """
    
    # Platform-specific image requirements
    IMAGE_SPECS = {
        "linkedin": {
            "post_image": {"width": 1200, "height": 628, "format": "landscape"},
            "cover_image": {"width": 1584, "height": 396, "format": "banner"},
            "profile_image": {"width": 400, "height": 400, "format": "square"}
        },
        "twitter": {
            "post_image": {"width": 1200, "height": 675, "format": "landscape"},
            "header_image": {"width": 1500, "height": 500, "format": "banner"},
            "profile_image": {"width": 400, "height": 400, "format": "square"}
        },
        "facebook": {
            "post_image": {"width": 1200, "height": 630, "format": "landscape"},
            "post_portrait": {"width": 1080, "height": 1350, "format": "portrait"},
            "cover_image": {"width": 820, "height": 312, "format": "banner"},
            "profile_image": {"width": 180, "height": 180, "format": "square"}
        },
        "instagram": {
            "post_square": {"width": 1080, "height": 1080, "format": "square"},
            "post_portrait": {"width": 1080, "height": 1350, "format": "portrait"},
            "story": {"width": 1080, "height": 1920, "format": "story"},
            "profile_image": {"width": 320, "height": 320, "format": "square"}
        },
        "tiktok": {
            "post_image": {"width": 1080, "height": 1920, "format": "portrait"},
            "profile_image": {"width": 200, "height": 200, "format": "square"}
        }
    }

    @staticmethod
    def inject_brand_variables(prompt_fragment: str, brand_context: Dict[str, Any]) -> str:
        """
        Replace template variables like [PRODUCT_NAME], [BRAND], [SERVICE] with actual brand data.

        Args:
            prompt_fragment: Template prompt with placeholders
            brand_context: Brand context dictionary with brand data

        Returns:
            Prompt with variables replaced
        """
        # Get brand data
        brand_name = brand_context.get("brand_name", "the product")
        products = brand_context.get("key_products_services", [])

        # Replace [PRODUCT_NAME] or [PRODUCT] with first product/service
        if products and ("[PRODUCT" in prompt_fragment.upper()):
            product_name = products[0]
            # Replace various product placeholder formats
            prompt_fragment = prompt_fragment.replace("[PRODUCT_NAME]", product_name)
            prompt_fragment = prompt_fragment.replace("[Product_Name]", product_name)
            prompt_fragment = prompt_fragment.replace("[PRODUCT]", product_name)
            prompt_fragment = prompt_fragment.replace("[Product]", product_name)
            prompt_fragment = prompt_fragment.replace("[SERVICE]", product_name)
            prompt_fragment = prompt_fragment.replace("[Service]", product_name)
        elif "[PRODUCT" in prompt_fragment.upper():
            # Fallback if no products defined
            prompt_fragment = prompt_fragment.replace("[PRODUCT_NAME]", brand_name)
            prompt_fragment = prompt_fragment.replace("[Product_Name]", brand_name)
            prompt_fragment = prompt_fragment.replace("[PRODUCT]", brand_name)
            prompt_fragment = prompt_fragment.replace("[Product]", brand_name)
            prompt_fragment = prompt_fragment.replace("[SERVICE]", brand_name)
            prompt_fragment = prompt_fragment.replace("[Service]", brand_name)

        # Replace [BRAND] with brand name
        if brand_name and "[BRAND]" in prompt_fragment:
            prompt_fragment = prompt_fragment.replace("[BRAND]", brand_name)
            prompt_fragment = prompt_fragment.replace("[Brand]", brand_name)

        return prompt_fragment

    @staticmethod
    async def check_reference_image_quality(image_url: str) -> Dict[str, Any]:
        """
        Quality gate for reference images (PRD Section 3: Quality Gate).
        Checks resolution, blur, and exposure before processing.

        Returns:
            {
                "passed": bool,
                "message": str (only if failed),
                "width": int,
                "height": int
            }
        """
        try:
            import io
            import requests
            from PIL import Image
            import numpy as np

            # Fetch the image
            response = requests.get(image_url, timeout=10)
            response.raise_for_status()
            img = Image.open(io.BytesIO(response.content))

            width, height = img.size

            # Check 1: Minimum resolution (500x500)
            if width < 500 or height < 500:
                return {
                    "passed": False,
                    "message": "This photo is a bit small. Can you send a higher quality version? It'll make your product look much better.",
                    "width": width,
                    "height": height
                }

            # Check 2: Blur detection using Laplacian variance
            # Convert to grayscale and check sharpness
            gray = img.convert('L')
            np_img = np.array(gray)

            # Calculate Laplacian variance (measure of sharpness)
            from scipy import ndimage
            laplacian = ndimage.laplace(np_img)
            variance = laplacian.var()

            # Threshold for blur detection (empirically determined)
            if variance < 100:
                return {
                    "passed": False,
                    "message": "This photo is a bit blurry. A clearer shot will give you a much better result.",
                    "width": width,
                    "height": height
                }

            # Check 3: Exposure check (too dark or too bright)
            # Calculate mean brightness
            brightness = np.array(gray).mean()

            if brightness < 40:
                return {
                    "passed": False,
                    "message": "The lighting on this photo is a bit dark. Can you retake in better lighting, or want me to work with it?",
                    "width": width,
                    "height": height
                }
            elif brightness > 220:
                return {
                    "passed": False,
                    "message": "The lighting on this photo is a bit bright. Can you retake in better lighting, or want me to work with it?",
                    "width": width,
                    "height": height
                }

            # All checks passed
            return {
                "passed": True,
                "width": width,
                "height": height
            }

        except Exception as e:
            # If quality check fails, allow the image to proceed
            # (don't block generation due to quality check errors)
            print(f"⚠️ Quality check error: {str(e)}")
            return {
                "passed": True,
                "width": 0,
                "height": 0
            }

    @staticmethod
    async def detect_product_category(image_url: str) -> Dict[str, Any]:
        """
        Product detection using GPT-4o-mini vision (PRD Section 3: Product Detection).
        Identifies product category and suggests styling elements.

        Returns:
            {
                "category": str,  # e.g., "perfume", "skincare", "food"
                "subcategory": str,  # e.g., "oriental", "moisturizer", "beverage"
                "suggested_props": str,  # e.g., "amber resin, cinnamon sticks"
                "suggested_surface": str,  # e.g., "dark wood or ornate metal tray"
                "suggested_mood": str,  # e.g., "warm, smoky, luxurious"
                "color_notes": str  # e.g., "bottle is dark amber glass with gold cap"
            }
        """
        try:
            from app.services.AIService import client as openai_client

            prompt = """What product is in this image? Return JSON with these fields:
{
  "category": "product category (perfume/skincare/food/fashion/electronics/jewellery/other)",
  "subcategory": "more specific type",
  "suggested_props": "2-4 styling props that would complement this product in a photo shoot",
  "suggested_surface": "ideal surface for product photography",
  "suggested_mood": "3-4 adjectives describing the mood",
  "color_notes": "describe the product's colors and materials"
}"""

            response = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: openai_client.chat.completions.create(
                    model=ai_models.SMALL,
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": image_url}},
                            {"type": "text", "text": prompt}
                        ]
                    }],
                    max_tokens=200,
                    temperature=0.3
                )
            )

            import json
            result = json.loads(response.choices[0].message.content.strip())

            print(f"🔍 Product detection: {result.get('category')} - {result.get('subcategory')}")

            return result

        except Exception as e:
            print(f"⚠️ Product detection error: {str(e)}")
            # Return generic fallback
            return {
                "category": "product",
                "subcategory": "general",
                "suggested_props": "complementary items",
                "suggested_surface": "clean neutral surface",
                "suggested_mood": "professional, clean, minimal",
                "color_notes": "brand colors"
            }

    @staticmethod
    def get_product_composition_guidelines(product_category: str) -> Dict[str, str]:
        """
        Product-specific composition guidelines (PRD Section 5.2).
        Returns styling rules based on product category.

        Returns:
            {
                "angle": str,  # Ideal camera angle
                "surface": str,  # Recommended surface
                "props": str,  # Typical props
                "background": str  # Background style
            }
        """
        guidelines = {
            "perfume": {
                "angle": "Front-facing, slight 15° angle to show label and depth",
                "surface": "Marble, stone, dark wood, or silk fabric",
                "props": "Fragrance ingredients: petals, vanilla pods, citrus slices, spices, oud chips",
                "background": "Solid colour, gradient, or atmospheric (smoke, bokeh)"
            },
            "fragrance": {
                "angle": "Front-facing, slight 15° angle to show label and depth",
                "surface": "Marble, stone, dark wood, or silk fabric",
                "props": "Fragrance ingredients: petals, vanilla pods, citrus slices, spices, oud chips",
                "background": "Solid colour, gradient, or atmospheric (smoke, bokeh)"
            },
            "skincare": {
                "angle": "Front-facing, upright, label readable",
                "surface": "Marble, glass shelf, bathroom surface",
                "props": "Raw ingredients: aloe, honey, citrus, herbs",
                "background": "Clean minimal or botanical"
            },
            "beauty": {
                "angle": "Front-facing, upright, label readable",
                "surface": "Marble, glass shelf, vanity surface",
                "props": "Raw ingredients: aloe, honey, citrus, botanicals",
                "background": "Clean minimal or botanical"
            },
            "food": {
                "angle": "45° overhead or front-facing for bottles",
                "surface": "Wood board, marble, rustic surface",
                "props": "Raw ingredients of the dish/drink",
                "background": "Warm, natural, kitchen-adjacent"
            },
            "beverage": {
                "angle": "45° overhead or front-facing",
                "surface": "Wood board, marble, bar surface",
                "props": "Ingredients, garnishes, ice",
                "background": "Warm, inviting, bar or kitchen setting"
            },
            "fashion": {
                "angle": "Flat-lay (overhead) or on-figure if full outfit",
                "surface": "Clean white, linen, wood plank",
                "props": "Complementary accessories: sunglasses, bag, shoes",
                "background": "Clean white/cream or lifestyle context"
            },
            "clothing": {
                "angle": "Flat-lay (overhead)",
                "surface": "Clean white or neutral fabric",
                "props": "Accessories that complement the garment",
                "background": "Clean minimal"
            },
            "electronics": {
                "angle": "Front-facing or 3/4 angle",
                "surface": "Clean surface, desk, or floating",
                "props": "Minimal: maybe a cable or accessory",
                "background": "Gradient, dark, or clean white"
            },
            "gadget": {
                "angle": "Front-facing or 3/4 angle",
                "surface": "Modern desk or tech surface",
                "props": "Related accessories only",
                "background": "Tech-themed gradient or dark"
            },
            "jewellery": {
                "angle": "Close-up, detail-forward",
                "surface": "Velvet, marble, mirror surface",
                "props": "Minimal: maybe a single flower or fabric swatch",
                "background": "Dark for gold/diamonds, light for silver/pearls"
            },
            "jewelry": {
                "angle": "Close-up, detail-forward",
                "surface": "Velvet, marble, mirror surface",
                "props": "Minimal: single flower or elegant fabric",
                "background": "Dark for gold/diamonds, light for silver/pearls"
            }
        }

        # Return product-specific guidelines or generic fallback
        return guidelines.get(product_category.lower(), {
            "angle": "Front-facing, label visible",
            "surface": "Clean neutral surface",
            "props": "Contextual items that relate to the product's use",
            "background": "Brand colour-matched gradient or solid"
        })

    @staticmethod
    async def generate_content_with_images(
        user_id: str,
        seed_content: str,
        platforms: List[str],
        include_images: bool = True,
        brand_context: Optional[Dict[str, Any]] = None,
        db=None,
        reference_image: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Generate complete social media content with text and images
        
        Args:
            user_id: User requesting content
            seed_content: Original content to transform
            platforms: List of platforms to generate for
            include_images: Whether to generate images
            brand_context: Brand guidelines (colors, style, logo, etc.)
        """
        try:
            from .content_generation_service import ContentGenerationService
            
            # Generate text content first (pass db so drafts are saved before image update)
            text_result = await ContentGenerationService.generate_multi_platform_content(
                user_id=user_id,
                seed_content=seed_content,
                platforms=platforms,
                seed_type="text",
                brand_context=brand_context,
                db=db
            )
            
            if not text_result.get('status') or not include_images:
                return text_result
            
            # Generate images for each successful text draft. Each draft's image is
            # independent I/O (its own provider-fallback chain), so run them
            # concurrently instead of one-after-another — with several drafts a
            # sequential loop multiplies the per-image latency by the draft count.
            async def _gen_one(draft: Dict[str, Any]) -> tuple:
                error = None
                try:
                    image_result = await ImageContentService._generate_platform_image(
                        platform=draft['platform'],
                        content=draft['content'],
                        seed_content=seed_content,
                        brand_context=brand_context,
                        reference_image=reference_image,
                    )

                    if image_result.get('status'):
                        raw_image_url = image_result['responseData']['image_url']
                        draft['image_specs'] = image_result['responseData']['specs']
                        draft['has_image'] = True

                        # Upload base64 image to Cloudinary for permanent CDN storage
                        stored_url = raw_image_url
                        if raw_image_url and raw_image_url.startswith("data:"):
                            print(f"🔄 Uploading image to Cloudinary for draft {draft['id']} ({draft['platform']})...")
                            try:
                                from app.utils.s3_upload import upload_base64
                                stored_url = await upload_base64(raw_image_url, folder="uri-social/content-drafts")
                                print(f"☁️  ✅ CLOUDINARY UPLOAD SUCCESS!")
                                print(f"   📍 Draft ID: {draft['id']}")
                                print(f"   🌐 Platform: {draft['platform']}")
                                print(f"   🔗 URL: {stored_url}")
                            except Exception as _save_err:
                                print(f"⚠️  ❌ CLOUDINARY UPLOAD FAILED!")
                                print(f"   📍 Draft ID: {draft['id']}")
                                print(f"   🌐 Platform: {draft['platform']}")
                                print(f"   ❌ Error: {_save_err}")
                                print(f"   ⚠️  Keeping base64 data URL as fallback")

                        # Persist URL to DB
                        if db is not None:
                            result = await db["content_drafts"].update_one(
                                {"id": draft["id"]},
                                {"$set": {
                                    "image_url": stored_url,
                                    "image_specs": draft['image_specs'],
                                    "has_image": True,
                                    "image_failed": False,
                                }}
                            )
                            print(f"🖼️ Image saved to draft {draft['id']}: matched={result.matched_count}, modified={result.modified_count}")
                        draft['image_url'] = stored_url if not stored_url.startswith("data:") else None
                    else:
                        draft['has_image'] = False
                        error = {
                            "platform": draft['platform'],
                            "error": image_result.get('responseMessage', 'Image generation failed')
                        }
                        if db is not None:
                            await db["content_drafts"].update_one(
                                {"id": draft["id"]},
                                {"$set": {"has_image": False, "image_failed": True}},
                            )

                except Exception as e:
                    draft['has_image'] = False
                    error = {
                        "platform": draft['platform'],
                        "error": f"Image generation error: {str(e)}"
                    }
                    if db is not None:
                        try:
                            await db["content_drafts"].update_one(
                                {"id": draft["id"]},
                                {"$set": {"has_image": False, "image_failed": True}},
                            )
                        except Exception:
                            pass

                return draft, error

            results = await asyncio.gather(*(_gen_one(d) for d in text_result['responseData']['drafts']))
            drafts_with_images = [r[0] for r in results]
            image_errors = [r[1] for r in results if r[1]]

            # Update response with image information
            text_result['responseData']['drafts'] = drafts_with_images
            text_result['responseData']['images_generated'] = len([d for d in drafts_with_images if d.get('has_image')])
            text_result['responseData']['image_errors'] = image_errors

            return text_result
            
        except Exception as e:
            return UriResponse.error_response(f"Content with images generation failed: {str(e)}")
    
    @staticmethod
    async def regenerate_image_for_draft(
        draft_id: str,
        user_id: str,
        feedback: str,
        db,
    ) -> None:
        """
        Background task: regenerate a draft's image using user feedback.
        Clears image_url first (frontend shows shimmer), then generates a new
        image incorporating the feedback and persists it to the draft.
        """
        import re as _re, base64 as _b64, os as _os, uuid as _uuid
        from datetime import datetime

        try:
            draft = await db["content_drafts"].find_one(
                {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id}
            )
            if not draft:
                print(f"⚠️ regenerate_image: draft {draft_id} not found for user {user_id}")
                return

            platform = draft.get("platform", "instagram")
            content = draft.get("content", "")
            seed_content = draft.get("seed_content") or ""

            # Fall back to content_requests if seed_content wasn't stored on the draft
            if not seed_content:
                request_id = draft.get("request_id")
                if request_id:
                    req = await db["content_requests"].find_one({"id": request_id}, {"seed_content": 1})
                    seed_content = (req or {}).get("seed_content") or ""
            if not seed_content:
                seed_content = content  # last resort

            # REGENERATION FIX: If content is long (multi-paragraph post from calendar),
            # extract just the first sentence/question to prevent text-heavy images.
            # Direct generation already uses short content, so this only affects regeneration.
            if len(content) > 150:
                # Extract first sentence or first meaningful line
                import re as _re_sent
                sentences = _re_sent.split(r'[.!?]\s+', content)
                if sentences:
                    content = sentences[0].strip()
                    if not content.endswith(('.', '!', '?')):
                        content += '.'
                    print(f"📝 Regeneration: Shortened content from {len(draft.get('content', ''))} to {len(content)} chars")

            # Load brand profile so logo (and its position) are applied during regeneration
            from app.agents.social_media_manager.services.brand_profile_service import BrandProfileService as _BPS
            _profile_doc = await db["brand_profiles"].find_one({"user_id": user_id})
            if _profile_doc:
                _profile_doc.pop("_id", None)
            regen_brand_context = _BPS.to_brand_context(_profile_doc) if _profile_doc else {}

            image_result = await ImageContentService._generate_platform_image(
                platform=platform,
                content=content,
                seed_content=seed_content,
                brand_context=regen_brand_context,
                feedback=feedback,
            )

            if not image_result.get("status"):
                print(f"❌ regenerate_image: generation failed for {draft_id}: {image_result.get('error')}")
                await db["content_drafts"].update_one(
                    {"$or": [{"id": draft_id}, {"draft_id": draft_id}]},
                    {"$set": {"image_failed": True, "updated_at": datetime.utcnow()}},
                )
                return

            raw_url = image_result["responseData"]["image_url"]
            specs = image_result["responseData"]["specs"]
            # _generate_platform_image (used for both first generation and
            # this regeneration) always computes a logo-free background +
            # exact placement now — previously this path just discarded them,
            # leaving Move Logo pointed at the background from BEFORE this
            # regeneration once it landed.
            raw_background_url = image_result["responseData"].get("background_image_url")
            logo_placement = image_result["responseData"].get("logo_placement")

            # Upload base64 to Cloudinary for permanent CDN storage
            stored_url = raw_url
            if raw_url and raw_url.startswith("data:"):
                print(f"🔄 Uploading REGENERATED image to Cloudinary for draft {draft_id}...")
                try:
                    from app.utils.s3_upload import upload_base64
                    stored_url = await upload_base64(raw_url, folder="uri-social/content-drafts")
                    print(f"☁️  ✅ CLOUDINARY REGENERATION UPLOAD SUCCESS!")
                    print(f"   📍 Draft ID: {draft_id}")
                    print(f"   🔗 URL: {stored_url}")
                except Exception as _e:
                    print(f"⚠️  ❌ CLOUDINARY REGENERATION UPLOAD FAILED!")
                    print(f"   📍 Draft ID: {draft_id}")
                    print(f"   ❌ Error: {_e}")

            stored_background_url = raw_background_url
            if raw_background_url and raw_background_url.startswith("data:"):
                try:
                    from app.utils.s3_upload import upload_base64
                    stored_background_url = await upload_base64(
                        raw_background_url, folder="uri-social/content-draft-backgrounds"
                    )
                except Exception as _bg_e:
                    print(f"⚠️  background image upload failed for regenerated draft {draft_id}: {_bg_e}")
                    stored_background_url = None
                    logo_placement = None

            update_fields = {
                "image_url": stored_url if not stored_url.startswith("data:") else None,
                "image_specs": specs,
                "has_image": True,
                "updated_at": datetime.utcnow(),
            }
            if stored_background_url and logo_placement:
                update_fields["background_image_url"] = stored_background_url
                update_fields["logo_placement"] = logo_placement
            else:
                # No usable background this time — leave Move Logo unavailable
                # rather than pointed at a stale one from before regeneration.
                update_fields["background_image_url"] = None
                update_fields["logo_placement"] = None

            await db["content_drafts"].update_one(
                {"$or": [{"id": draft_id}, {"draft_id": draft_id}]},
                {"$set": update_fields},
            )
            print(f"✅ regenerate_image: draft {draft_id} image updated")

        except Exception as e:
            print(f"❌ regenerate_image error for {draft_id}: {e}")
            try:
                await db["content_drafts"].update_one(
                    {"$or": [{"id": draft_id}, {"draft_id": draft_id}]},
                    {"$set": {"image_failed": True, "updated_at": datetime.utcnow()}},
                )
            except Exception:
                pass

    @staticmethod
    def _get_dynamic_motion_detail(industry: str) -> str:
        """
        Returns dynamic motion instructions based on product category (PRD Section 3).
        Every immersive image includes at least ONE element suggesting frozen motion.
        """
        motion_map = {
            "perfume_fragrance": "Smoke wisps, floating petals drifting upward. Gold dust particles catching light.",
            "beauty_wellness": "Gentle splash of liquid. Petals or ingredients drifting. Dewy droplets forming on surface. Light catching moisture.",
            "water_beverage": "Explosive water splash around bottle. Droplets frozen mid-air. Ice crystals, condensation, ripple patterns.",
            "juice_smoothie": "Fruit pieces exploding outward. Juice splashing in arcs. Scattered berries, citrus slices, leaves flying.",
            "dairy_milk": "Milk/cream splash erupting around product. Creamy swirls. Dripping cream, poured liquid, splatter patterns.",
            "food_beverage": "Ingredient explosion: crumbs, herbs, spices mid-air. Steam rising. Sauce drizzle, cheese pull, crunch particles.",
            "fashion_ecommerce": "Fabric in motion: flowing, catching wind, dynamic drape. Lens flare, urban particles, motion blur in background.",
            "shoes_accessories": "Ground particle kick-up. Lace or strap in motion. Water splash on wet surface. Dust in light beam.",
            "fintech_saas_tech": "Light trails, data particles, holographic glow effects. Reflections on glossy surfaces. Cool atmospheric haze.",
            "jewellery_watches": "Sparkle particles. Light caustics from gems. Velvet ripple. Metallic reflection patterns.",
            "home_candles": "Flame flicker. Wax melt. Smoke curl. Warm bokeh. Dust in sunbeam. Soft focus.",
        }
        return motion_map.get(industry, "Floating dust, light motes, atmospheric haze. Micro-splashes, surface texture, soft motion.")

    @staticmethod
    def _get_text_styling_detail(industry: str) -> str:
        """
        Returns text styling instructions based on product category (PRD Section 4.2).
        Text has material properties that match the product world.
        """
        text_style_map = {
            "perfume_fragrance": "Elegant serif or script in gold/cream/white. Subtle glow or shadow for readability.",
            "beauty_wellness": "Script or serif in warm palette. Slight glossy or dewy sheen effect.",
            "water_beverage": "Bold sans-serif. Water droplet texture or translucent quality.",
            "juice_smoothie": "Bold, chunky, playful. Gradient colours matching fruit palette.",
            "dairy_milk": "Flowing script in white with liquid/cream texture. Letters appear made of milk.",
            "food_beverage": "Bold, warm-toned. Slight texture matching food surface (crispy, glazed).",
            "fashion_ecommerce": "Clean condensed sans-serif. White or metallic against atmosphere.",
            "fintech_saas_tech": "Thin geometric sans-serif. Subtle neon glow or holographic shimmer.",
        }
        return text_style_map.get(industry, "Clean sans-serif. Subtle shadow for readability. No heavy effects.")

    @staticmethod
    def build_logo_space_note(brand_context: Optional[Dict[str, Any]]) -> str:
        """The brand's logo position is a user choice, not a negotiation — this
        builds the CRITICAL instruction block that tells the image model to
        leave 100% of that exact corner clear, so generated content is always
        the one that adapts around the logo, never the other way around.
        Empty string when no logo is configured. Shared by every
        image-generation path (default, true-compositing, and the V2
        custom-guide meta-prompt) so they can't silently drift out of sync —
        without this, a path that forgets to ask for the reservation will
        keep producing headline text that collides with the logo, since the
        model has no way to know the logo even exists otherwise."""
        bc = brand_context or {}
        logo_url = bc.get('logo_url')
        if not logo_url:
            return ""

        logo_position = bc.get('logo_position', 'bottom_right')
        logo_size = bc.get('logo_size', 'small')

        # Logo size percentages: small=8%, medium=12%, large=16%, plus a little padding.
        logo_size_map = {"small": 0.08, "medium": 0.12, "large": 0.16}
        logo_pct = logo_size_map.get(logo_size, 0.08)
        reserve_width_pct = int((logo_pct + 0.02) * 100)
        reserve_height_pct = int((logo_pct + 0.02) * 100)
        logo_reserve_size = f"{reserve_width_pct}% width × {reserve_height_pct}% height"

        position_map = {
            "top_center": "top-center",
            "top_left": "top-left corner",
            "top_right": "top-right corner",
            "bottom_left": "bottom-left corner",
            "bottom_center": "bottom-center",
            "bottom_right": "bottom-right corner",
        }
        pos_text = position_map.get(logo_position, logo_position)
        # Worded as "plain background that continues", never as a "zone" to "reserve": image
        # models answer "reserve a logo zone" by DRAWING the zone (a dotted placeholder box the
        # real logo then lands inside — reported on staging, Oct 2026). Same wording as the
        # default generation path.
        return (
            f"\n\n🚨 CRITICAL - KEEP THE {pos_text.upper()} PLAIN:\n"
            f"The brand's real logo is added to the {pos_text} after the image is made "
            f"(about {logo_reserve_size}). For that to look clean:\n"
            f"  • Leave the {pos_text} as plain, continuous background — the same colour, gradient or "
            f"surface as the area around it\n"
            f"  • NO text of any kind there (not even small text or labels)\n"
            f"  • NO shapes, icons, illustrations, people, products or graphic elements there\n"
            f"  • {NO_MARK_LOGO}\n"
            f"  • Place ALL content (headlines, diagrams, text, visuals) away from the {pos_text}\n"
            f"This overrides all aesthetic preferences."
        )

    @staticmethod
    def build_logo_final_check(brand_context: Optional[Dict[str, Any]]) -> str:
        """The logo corner named again, for the end of a long prompt: after a page of product
        detail, headlines ran into the logo although build_logo_space_note opened the prompt.
        The size here is the logo plus its edge margin and a gap, not the logo alone."""
        bc = brand_context or {}
        if not bc.get("logo_url"):
            return ""
        pos = str(bc.get("logo_position") or "bottom_right").replace("_", "-")
        pct = {"small": 14, "medium": 18, "large": 22}.get(bc.get("logo_size", "small"), 14)
        edge = "below" if pos.startswith("top") else "above"
        return (
            "=== FINAL LAYOUT CHECK ===\n"
            f"The brand's logo is added to the {pos} of this image afterwards and fills about {pct}% of the "
            f"width and {pct}% of the height there. No letter, line, frame, shape or product may enter that "
            f"area. Set the headline {edge} it, or clearly to its side with a visible gap; make the headline "
            f"smaller or wrap it rather than let it come close. {NO_MARK_LOGO}"
        )

    @staticmethod
    def build_bottom_margin_rule(brand_context: Optional[Dict[str, Any]], bottom_pct: int = 20) -> str:
        """The large 30% bottom reservation only earns its keep when the
        logo is actually going to be composited into THAT strip afterward —
        i.e. only when logo_position is a bottom corner. Without a
        bottom-positioned logo, nothing ever fills that space, and a third
        of the canvas left blank reads as broken, not intentional.
        Confirmed live: a brand with logo_position="top_left" still had
        this fire unconditionally off logo_url alone, producing a correctly
        top-left-placed logo (via build_logo_space_note, which IS
        position-aware) plus an entirely separate, pointless, un-filled 30%
        blank band reserved at the bottom for a logo that was never going
        there. This must stay in sync with logo_position, not just
        logo_url — a top/center-positioned logo gets the same plain
        {bottom_pct}%-margin treatment as no logo at all.

        bottom_pct is the margin _safe_zone_margins_pct computed to survive
        _crop_to_ratio's post-generation crop (which removes most of a
        top+bottom crop from the bottom — see _TOP_CROP_BIAS) — it can
        exceed the logo's own 30% on a badly-mismatched platform (e.g.
        LinkedIn), in which case whichever is larger governs, since both are
        real, independent constraints on the same edge."""
        bc = brand_context or {}
        logo_position = bc.get('logo_position', 'bottom_right')
        bottom_positions = {"bottom_left", "bottom_center", "bottom_right"}
        if bc.get('logo_url') and logo_position in bottom_positions:
            required_pct = max(30, bottom_pct)
            return (
                f"⚠️ BOTTOM MARGIN — CRITICAL: CTA text, footers, and any bottom text must END at least\n"
                f"{required_pct}% from the bottom edge (leave the bottom {required_pct}% of image height as EMPTY SPACE below any text) —\n"
                "this reserved strip is where the brand's logo will be placed after generation."
            )
        return (
            f"Maintain a minimum {bottom_pct}% safe-zone margin from the bottom edge too, same as the other three edges.\n"
            "No bottom-positioned logo needs this space reserved, so there's no need for extra empty space "
            "beyond that —\n"
            "content may extend naturally into the lower part of the canvas."
        )

    @staticmethod
    async def _generate_platform_image(
        platform: str,
        content: str,
        seed_content: str,
        brand_context: Optional[Dict[str, Any]] = None,
        reference_image: Optional[str] = None,
        reference_images: Optional[List[str]] = None,
        reference_image_meta: Optional[List[Dict[str, Any]]] = None,
        feedback: Optional[str] = None,
        image_type: str = "post_image",
        slide_index: Optional[int] = None,
        total_slides: Optional[int] = None,
        composite_real_product: bool = False,
    ) -> Dict[str, Any]:
        """
        Generate an AI image optimized for a specific platform.

        composite_real_product: with one product photo, put the customer's REAL product
        (its own pixels, cut out) into the image instead of having the AI redraw it,
        which gets label text, phone numbers and logos wrong. The AI draws the scene
        with the product's spot left empty, then the product is pasted there. Falls
        back to the AI redraw when no clean single product can be cut out.
        image_type: "post_image" (default), "story" (9:16), or any key in IMAGE_SPECS[platform].
        For carousel slides: slide_index and total_slides provide context for slide numbering.

        reference_images (plural) supersedes reference_image (singular, kept for the many
        other callers of this function that only ever pass one) when both are given.
        len(ref_imgs) <= 1 behaves EXACTLY as before this parameter existed — same product-
        preservation pipeline, same forced background removal by default. len(ref_imgs) > 1
        switches to the multi-reference "combine" path below: no forensic single-product
        analysis (that pipeline assumes one product, not several unrelated images), a
        dedicated prompt block that tells the model what role each image plays, and — unlike
        the single-image path — background removal defaults to OFF per image, since the
        common combine case is "blend a product shot with a background/scene photo," and
        forcibly cutting the scene photo down to a cutout would defeat the point. Either way,
        reference_image_meta (parallel array, same length as the resolved image list) lets
        the caller override the per-image default and attach an optional role label
        ("product", "background", "logo", ...) that feeds directly into the prompt.
        """
        try:
            ref_imgs: List[str] = [
                i for i in (reference_images if reference_images else ([reference_image] if reference_image else []))
                if i
            ]
            ref_meta: List[Dict[str, Any]] = list(reference_image_meta or [])
            is_multi_reference = len(ref_imgs) > 1

            def _ref_meta_for(i: int) -> Dict[str, Any]:
                return ref_meta[i] if i < len(ref_meta) else {}

            def _should_remove_bg(i: int) -> bool:
                m = _ref_meta_for(i)
                if "remove_background" in m:
                    return bool(m["remove_background"])
                # Default: strip for the classic single-product case (unchanged
                # behaviour), don't strip per-image in combine mode (see docstring).
                return not is_multi_reference

            # Everything below this point was written against a single `reference_image`
            # string — keep it working unchanged for the len(ref_imgs) <= 1 case (the
            # multi-reference branch, further down, bypasses this variable entirely).
            reference_image = ref_imgs[0] if ref_imgs else None

            specs = ImageContentService._get_platform_image_specs(platform, image_type=image_type)

            # On TikTok a bottom logo corner moves to the top (see brand_context_for_platform), so
            # the prompt keeps the corner the logo really lands in plain.
            bc = ImageContentService.brand_context_for_platform(brand_context, platform)
            style_fragment = bc.get("style_prompt_fragment", "")

            # Inject brand variables for marketing templates (replaces [PRODUCT_NAME], [BRAND], etc.)
            if style_fragment:
                style_fragment = ImageContentService.inject_brand_variables(style_fragment, bc)

            # Typography System: primary (headlines) and secondary (body) each
            # independently use their own uploaded custom font when enabled, falling
            # back to their own library font prompt otherwise — never one global
            # custom font applied to both slots.
            def _selected_custom_font(slot: str) -> Optional[dict]:
                """This slot's currently-selected font from its own uploaded gallery,
                or None if the slot is using its library font instead (or the
                selected url is stale — the font it pointed to was removed)."""
                selected_url = bc.get(f"{slot}_custom_font_selected_url")
                if not selected_url:
                    return None
                gallery = bc.get(f"{slot}_custom_fonts") or []
                for font in gallery:
                    if font.get("url") == selected_url:
                        return font
                print(
                    f"[TYPOGRAPHY] ⚠️ {slot}_custom_font_selected_url={selected_url!r} set but not found in "
                    f"{slot}_custom_fonts ({len(gallery)} entries) — falling back to library font for {slot}"
                )
                return None

            def _slot_prompt(slot: str) -> str:
                custom = _selected_custom_font(slot)
                if custom:
                    return custom.get("directive", "")
                return bc.get(f"{slot}_font_prompt", "")

            def _slot_label(slot: str) -> str:
                custom = _selected_custom_font(slot)
                if custom:
                    return f"custom:{custom.get('filename', '?')}"
                return bc.get(f"{slot}_font", "") or "none"

            primary_prompt = _slot_prompt("primary")
            secondary_prompt = _slot_prompt("secondary")

            if primary_prompt and secondary_prompt:
                font_prompt = (
                    f"Typography hierarchy:\n"
                    f"- Headlines/main text: {primary_prompt}\n"
                    f"- Body text/supporting copy/captions: {secondary_prompt}"
                )
                print(f"[TYPOGRAPHY] Using primary ({_slot_label('primary')}) + secondary ({_slot_label('secondary')}) fonts")
            elif primary_prompt:
                font_prompt = f"All text: {primary_prompt}"
                print(f"[TYPOGRAPHY] Using primary font only: {_slot_label('primary')}")
            elif secondary_prompt:
                font_prompt = f"All text: {secondary_prompt}"
                print(f"[TYPOGRAPHY] Using secondary font only: {_slot_label('secondary')}")
            else:
                # Fallback to legacy single font
                font_prompt = bc.get("font_style_prompt", "")
                print(f"[TYPOGRAPHY] Using legacy library font: {bc.get('font_style', 'default')}")

            region = bc.get("region", "")
            brand_colors = bc.get("brand_colors") or []

            # Look up the style description and composition mode from the library using the slug
            style_slug = bc.get("style_slug", "")
            style_desc = ""
            composition_mode = "immersive"  # default to immersive (PRD Section 1)
            style_type = None
            if style_slug:
                from app.agents.social_media_manager.services.style_library import get_style
                s = get_style(style_slug)
                if s:
                    style_desc = s.get("description", "")
                    composition_mode = s.get("composition_mode", "immersive")
                    style_type = s.get("style_type")  # Can be "art_piece" for 9:16 posters

            # ========== ART-PIECE POSTER DETECTION (9:16 Mobile Wallpaper Format) ==========
            # Check if this is an art-piece poster based on:
            # 1. Style type is "art_piece" OR
            # 2. Trigger words in seed content (wallpaper, poster, art piece, full-page promo)
            seed_lower = seed_content.lower()
            art_piece_trigger_words = [
                "wallpaper", "poster", "art piece", "art-piece", "artpiece",
                "full-page promo", "full page promo", "mobile wallpaper",
                "phone wallpaper", "vertical poster", "9:16 poster"
            ]
            is_art_piece = (
                style_type == "art_piece" or
                any(trigger in seed_lower for trigger in art_piece_trigger_words)
            )

            # Override specs for art-piece posters (9:16 format = 1024x1792)
            if is_art_piece:
                specs = {
                    "width": 1024,
                    "height": 1792,
                    "aspect_ratio": "9:16",
                }
                print(f"🎨 Art-Piece Poster Mode Activated: 9:16 format (1024x1792)")

            # ========== RESTRUCTURED PROMPT ASSEMBLY (PRD Section 3) ==========
            # CRITICAL: Brand rules MUST come FIRST - GPT-Image-2 weights prompt beginning more heavily

            brand_name = bc.get("brand_name", "")
            color_str = ", ".join(str(c) for c in brand_colors[:4]) if brand_colors else ""

            # Get logo position and size to reserve space
            logo_url = bc.get('logo_url')
            logo_position = bc.get('logo_position', 'bottom_right') if logo_url else None
            logo_size = bc.get('logo_size', 'small')

            # Calculate actual logo space based on size setting
            # Logo size percentages: small=8%, medium=12%, large=16%
            # Add minimal padding: just +2% for badge and edge spacing
            logo_size_map = {"small": 0.08, "medium": 0.12, "large": 0.16}
            logo_pct = logo_size_map.get(logo_size, 0.08)

            # Reserve space = actual logo size + minimal padding for white badge
            # Small padding to avoid overlap but not squeeze content
            reserve_width_pct = int((logo_pct + 0.02) * 100)  # e.g., 16% + 2% = 18%
            reserve_height_pct = int((logo_pct + 0.02) * 100)  # e.g., 16% + 2% = 18%

            logo_reserve_size = f"{reserve_width_pct}% width × {reserve_height_pct}% height"

            # Build logo space reservation instruction - keep it elegant, not restrictive
            logo_space_note = ""
            if logo_position:
                position_map = {
                    "top_center": "top-center",
                    "top_left": "top-left corner",
                    "top_right": "top-right corner",
                    "bottom_left": "bottom-left corner",
                    "bottom_center": "bottom-center",
                    "bottom_right": "bottom-right corner"
                }
                pos_text = position_map.get(logo_position, logo_position)
                # Worded as "plain background that continues", never as a "zone"
                # to "reserve": image models answer "reserve a logo zone" by
                # DRAWING the zone (a dotted placeholder box the real logo then
                # lands inside — reported on staging, Oct 2026).
                logo_space_note = f"\n\n🚨 CRITICAL - KEEP THE {pos_text.upper()} PLAIN:\n" \
                    f"The brand's real logo is added to the {pos_text} after the image is made " \
                    f"(about {logo_reserve_size}). For that to look clean:\n" \
                    f"  • Leave the {pos_text} as plain, continuous background — the same colour, gradient or " \
                    f"surface as the area around it\n" \
                    f"  • NO text of any kind there (not even small text or labels)\n" \
                    f"  • NO shapes, icons, illustrations, people, products or graphic elements there\n" \
                    f"  • {NO_MARK_LOGO}\n" \
                    f"  • Place ALL content (headlines, diagrams, text, visuals) away from the {pos_text}\n" \
                    f"This overrides all aesthetic preferences."

            # SECTION 1: ABSOLUTE RULES (READ FIRST)
            _safe_margins = ImageContentService._safe_zone_margins_pct(specs["width"], specs["height"], base_pct=20)
            _top_pct = _safe_margins["top"]
            _bottom_pct = _safe_margins["bottom"]
            _lr_pct = _safe_margins["left_right"]
            _crop_note = (
                "\nThis image will be generated at a different aspect ratio than its final "
                "size, then cropped to fit (biased toward keeping the top intact) — the "
                "margins below already include a buffer for that crop, so treat them as "
                "the true usable canvas, not a style preference."
                if (_top_pct > 20 or _bottom_pct > 20 or _lr_pct > 20) else ""
            )
            # The logo's own bottom-corner clearance (build_bottom_margin_rule)
            # and the crop-survival margin (_bottom_pct) are independent
            # constraints — whichever demands more space wins, so neither one
            # silently loses to the other.
            bottom_margin_rule = ImageContentService.build_bottom_margin_rule(bc, _bottom_pct)
            absolute_rules = f"""=== ABSOLUTE RULES (READ FIRST — THESE OVERRIDE ALL OTHER INSTRUCTIONS) ===
This image is EXCLUSIVELY for the brand "{brand_name}".
You must follow every instruction below precisely.
Do NOT include any other brand names, logos, products, or brand-associated imagery.
Do NOT include any real-world company, product, or trademark other than "{brand_name}".
Do NOT draw from your training data to add elements not described in this prompt.
Every element in the image must come from the instructions below. Nothing else.

CANVAS SAFETY — NON-NEGOTIABLE, OVERRIDES ALL STYLE RULES:
Every letter of every word must be 100% inside the image canvas with no clipping.{_crop_note}
Maintain a minimum {_top_pct}% safe-zone margin from the top edge.
Maintain a minimum {_bottom_pct}% safe-zone margin from the bottom edge.
Maintain a minimum {_lr_pct}% safe-zone margin from the left and right edges.
{bottom_margin_rule}
This margin applies to EVERY visual element, not only text — decorative shapes, stars,
arrows, icons, illustrations, badges and any other graphic flourish must also stay fully
inside it. A star or icon placed right at the edge is just as broken as clipped text once
the crop runs: it gets cut in half. Treat decoration with the same discipline as copy.
Headlines must begin at least {_top_pct}% from the top edge.
If text is too large to fit within these margins, reduce the font size — do NOT let any
character touch or cross any edge.
⚠️ CRITICAL: Text cut off at bottom edges is a CRITICAL FAILURE. Leave generous space
at the bottom. This rule overrides any visual style, typography, or layout instruction
that follows.{logo_space_note}"""

            # SECTION 2: PROFESSIONAL OUTPUT RULES
            # These rules make AI graphics look professionally designed (not AI-generated)
            primary_color = brand_colors[0] if brand_colors else "#000000"
            secondary_color = brand_colors[1] if len(brand_colors) > 1 else "#FFFFFF"
            tertiary_color = brand_colors[2] if len(brand_colors) > 2 else None

            # Use CTA from brand playbook's cta_styles
            # Rotate through CTAs in round-robin fashion for even distribution
            # Check for one-time override CTA first
            override_cta = bc.get("override_cta")
            if override_cta:
                cta_text = override_cta
            else:
                # Use normal brand playbook CTAs with round-robin rotation
                cta_styles_list = bc.get("cta_styles", [])
                if isinstance(cta_styles_list, list) and cta_styles_list:
                    # Get current rotation index (default to 0)
                    cta_rotation_index = bc.get("cta_rotation_index", 0)

                    # Ensure index is within bounds
                    if cta_rotation_index >= len(cta_styles_list):
                        cta_rotation_index = 0

                    # Select CTA using round-robin
                    cta_text = cta_styles_list[cta_rotation_index]

                    # Update rotation index for next time (will be saved to DB by caller)
                    next_index = (cta_rotation_index + 1) % len(cta_styles_list)
                    if brand_context is not None:
                        brand_context["cta_rotation_index"] = next_index

                    print(f"🔄 CTA rotation: using '{cta_text}' (index {cta_rotation_index}/{len(cta_styles_list)-1}), next: {next_index}")
                else:
                    # Fallback to default_link if cta_styles is empty
                    cta_text = bc.get("default_link", "Link in bio")

            # Store selected CTA in brand_context for caption consistency
            # This ensures the caption uses the SAME CTA that appears in the image
            if brand_context is not None:
                brand_context["selected_cta"] = cta_text
                print(f"🎯 CTA selected for image: '{cta_text}' (will be passed to caption generation)")

            # Brand name display logic (PRD Section 4)
            # Art-piece posters ALWAYS include brand logo + tagline + badges
            show_brand_name = is_art_piece or any([
                "add our name" in seed_lower,
                "add the name" in seed_lower,
                "add our logo" in seed_lower,
                "add the logo" in seed_lower,
                "include the logo" in seed_lower,
                "include our name" in seed_lower,
                "include brand name" in seed_lower,
                "put our name" in seed_lower,
                "put the logo" in seed_lower,
                "show our name" in seed_lower,
                "show the logo" in seed_lower,
                "with our logo" in seed_lower,
                "with the logo" in seed_lower,
                "with our name" in seed_lower,
                "brand name on" in seed_lower,
                "company name on" in seed_lower,
                "add branding" in seed_lower,
                "include branding" in seed_lower,
                # Content types that traditionally include brand name
                "event flyer" in seed_lower,
                "event poster" in seed_lower,
                "flyer" in seed_lower,
                "business card" in seed_lower,
                "banner" in seed_lower,
                "announcement" in seed_lower,
                "invitation" in seed_lower,
                "menu" in seed_lower,
            ])

            brand_name_directive = ""
            if is_art_piece:
                # Art-piece posters have special branding requirements
                tagline = bc.get("tagline", "")
                tagline_text = f'\nTagline: Display "{tagline}" below the logo in complementary font.' if tagline else ""
                brand_name_directive = f'''Display the brand name "{brand_name}" prominently at the top third or top centre of the poster. Logo size: large and clear.{tagline_text}
Feature badges: Add 2-3 feature badges (e.g., "Premium Quality", "Limited Edition", "Handcrafted") near the bottom or flanking the product in elegant frames.'''
            elif show_brand_name:
                brand_name_directive = f'Display the brand name "{brand_name}" prominently in the design. Spell it exactly as shown.'
            else:
                brand_name_directive = 'Do NOT display the brand name or logo anywhere. Brand identity is expressed through colours and visual treatment only.'

            # Add slide number context for carousel slides
            slide_context = ""
            if slide_index is not None and total_slides is not None:
                slide_num = slide_index + 1  # Convert 0-indexed to 1-indexed
                slide_context = f"""
=== CAROUSEL SLIDE CONTEXT ===
This is slide {slide_num} of {total_slides} in a carousel post.
- Add a small, subtle slide indicator "({slide_num}/{total_slides})" in the bottom-right corner
- Use very small text (20-25% of CTA text size), light grey or semi-transparent white
- Position it within safe margins, not overlapping other elements
- The slide indicator helps users track their progress through the carousel
- Maintain consistent visual style across all {total_slides} slides (same colors, fonts, layout approach)
"""

            professional_rules = f"""{slide_context}=== PROFESSIONAL OUTPUT RULES ===
Follow these rules precisely for every image. No exceptions.

1. BRAND NAME: {brand_name_directive}

2. CALL-TO-ACTION: Display the following CTA text at the bottom of the image
   in clean sans-serif text: "{cta_text}". Clearly legible at a glance —
   approximately 45% the size of the headline, not a tiny caption. Position:
   bottom-centre or bottom-right within safe zone. Do NOT style it as a
   button or banner.

3. FONTS: Maximum 2 font styles in the entire image. One bold/heavy weight
   for headlines. One regular weight for body and CTA. Same family or
   complementary pair. No decorative, script, or novelty fonts unless
   specified in the VISUAL STYLE section.

4. TEXT AREA: Text must occupy no more than 40% of total image area. The
   visual element (photo, illustration, gradient, colour) dominates at 60%+.

5. NO FILLER: Do NOT include generic phrases like "Elevate your experience",
   "Discover the difference", "Quality you can trust", "Where excellence
   meets innovation." Every word must be specific to the actual content
   described below.

6. NO HASHTAGS: Do NOT render any hashtags on the image. Hashtags go in
   the caption text only.

7. COLOUR LIMIT: Use only these colours: {primary_color}, {secondary_color}{', ' + tertiary_color if tertiary_color else ''},
   and one neutral (black #000000, white #FFFFFF, or grey #888888). No other
   colours unless specified in VISUAL STYLE.

8. NO TEXT EFFECTS: No drop shadows, outer glows, bevels, neon effects, or
   emboss on text. Flat clean text only. Exception: if text sits on a
   photograph, use a subtle semi-transparent dark overlay (rgba(0,0,0,0.4))
   behind the text for readability.

9. MARGINS & SAFE ZONE: 12% minimum padding on ALL four edges — this repeats
   the canvas safety rule from the top of this prompt. It is the highest-priority
   layout constraint and overrides any style, typography, or composition guideline.
   Every character must be fully inside. Reduce font size if needed. Never clip.

10. NO DECORATIONS: Do NOT add badges, stickers, watermarks, decorative
    borders, corner ornaments, ribbon banners, starburst shapes, or
    promotional labels unless explicitly described in the CONTENT section.

11. FACES: If human faces appear, render with natural skin texture, slight
    asymmetry, and realistic lighting. No overly smooth or symmetrical faces.
    Hands must be hidden or in natural positions. Default to non-face visuals
    when possible.

12. OVERALL: The image must look like it was created by a professional human
    graphic designer. Restraint over excess. Clean over busy. Intentional
    over random. Every element earns its place."""

            # SECTION 3: VISUAL STYLE
            _default_style = (
                "Clean, modern typographic social media post. Bold headline text is the dominant visual element. "
                "Solid colour or subtle gradient background using brand colours. "
                "Professional flat design — NO 3D renders, NO clipart, NO generic stock illustrations. "
                "Strong visual hierarchy: large headline, smaller subheading, clean layout with generous whitespace. "
                "Text overlays must be crisp and legible at a glance."
            )
            visual_style = f"=== VISUAL STYLE ===\n{style_fragment if style_fragment else _default_style}"

            # SECTION 4: BRAND IDENTITY
            brand_identity_parts = [f"=== BRAND IDENTITY ==="]
            brand_identity_parts.append(f"Brand Name: {brand_name}")
            if color_str:
                brand_identity_parts.append(f"Brand Colors: {color_str} (use ONLY these colors)")
            if bc.get("industry"):
                brand_identity_parts.append(f"Industry: {bc.get('industry')}")
            if bc.get("tagline"):
                brand_identity_parts.append(f"Tagline: {bc.get('tagline')}")
            brand_identity = "\n".join(brand_identity_parts)

            # SECTION 4: CONTENT
            content_section = f"=== CONTENT ===\n{seed_content.strip()}"

            # SECTION 5: FORMAT & REGION
            format_parts = ["=== FORMAT ==="]
            format_parts.append(f"Platform: {platform}")
            if region:
                format_parts.append(f"Market/Region: {region}. Use settings, aesthetics, and cultural references specific to this market.")
            if font_prompt:
                format_parts.append(f"Typography: {font_prompt}")
            else:
                format_parts.append("Typography: Clean, modern sans-serif typeface. Bold headline text with strong contrast, readable subheading, professional typographic hierarchy. Text must be clearly legible.")
            format_section = "\n".join(format_parts)

            # SECTION 6: DO NOT INCLUDE (PRD Section 3.1 - Critical for preventing hallucinations)
            do_not_include_items = [
                "No other brand names, logos, or trademarks",
                "No real-world product packaging (milk cartons, soda bottles, food containers, etc.)",
                "No celebrity faces or recognisable public figures",
                "No stock photography watermarks",
                "No elements from other brands' advertising campaigns",
            ]

            # Add seasonal/contextual exclusions based on seed content
            # (seed_lower already defined above in brand name logic)
            if "mother" in seed_lower:
                do_not_include_items.extend([
                    "No milk brands (Peak Milk, Dano, Cowbell, Three Crowns, etc.)",
                    "No dairy products or baby formula",
                    "No cooking oil or food product packaging",
                ])
            if "christmas" in seed_lower or "xmas" in seed_lower:
                do_not_include_items.extend([
                    "No Coca-Cola branding or red-and-white Santa imagery",
                    "No branded soft drinks or beverages",
                ])
            if "valentine" in seed_lower:
                do_not_include_items.append("No chocolate brand packaging (Cadbury, etc.)")

            do_not_include = "=== DO NOT INCLUDE ===\n" + "\n".join(f"- {item}" for item in do_not_include_items)

            # The logo-reservation rule already appears once at the very top (in
            # absolute_rules). Repeating it once more as the LAST thing the model
            # reads — after it has already worked out headline/layout — catches the
            # cases where an earlier instruction gets lost among everything else in
            # a long prompt. This applies whether or not a reference image is used
            # (the reference-image path adds its own reminder later, inside the
            # composition block, on top of this one).
            logo_final_reminder = ""
            if logo_position:
                logo_final_reminder = (
                    f"=== FINAL LAYOUT CHECK ===\n"
                    f"Before finalising, check the {pos_text} of the canvas "
                    f"({logo_reserve_size}). A brand logo will be placed there after "
                    f"generation. That area must be plain, continuous background — no letters, "
                    f"words, icons, or graphics touching it. {NO_MARK_LOGO} If your layout puts "
                    f"anything there, shift it elsewhere before rendering."
                )

            # ASSEMBLE FINAL PROMPT (Order matters - rules at top!)
            parts = [
                absolute_rules,
                professional_rules,
                visual_style,
                brand_identity,
                content_section,
                format_section,
                do_not_include,
                logo_final_reminder,
            ]
            image_prompt = "\n\n".join(p for p in parts if p)

            if not image_prompt:
                image_prompt = seed_content.strip()

            # ========== PRODUCT PRESERVATION PIPELINE (PRD: Product-Preservation-Pipeline) ==========
            # When reference_image provided: forensic analysis + preservation block
            # This is the KEY innovation that prevents product distortion
            product_preservation_block = ""
            cutout_url = reference_image  # Default to original if background removal fails
            real_product = None  # PIL image of the customer's real product, when it gets pasted
            real_product_rect = None  # where it goes, (x, y, w, h) on the final image
            product_reference_images: List[str] = []  # one per product when a grid upload names several
            # The products whose real labels are laid back over the drawn ones afterwards
            # (label_restore): {"image", "name", "box"} with box an awaitable until then.
            label_products: List[dict] = []

            if reference_image and not is_multi_reference:
                try:
                    print(f"\n{'='*60}")
                    print(f"🔬 PRODUCT PRESERVATION PIPELINE ACTIVATED")
                    print(f"{'='*60}")

                    # Step 1: Background removal (get clean product cutout) — only
                    # when this image's own toggle says to (defaults True here,
                    # preserving the original always-on behaviour for this path).
                    if _should_remove_bg(0):
                        from app.utils.background_removal import remove_background
                        cutout_url = await remove_background(reference_image, method="auto")
                        print(f"✂️  Background removed: {cutout_url[:80]}...")
                    else:
                        print("✂️  Background removal skipped (per-image toggle off)")

                    # Real product: paste the customer's own product instead of a redraw.
                    if composite_real_product and cutout_url and cutout_url != reference_image:
                        _picked, _sharp = await ImageContentService._real_product_from_cutout(
                            cutout_url, f"{seed_content}\n{content}"
                        )
                        if _sharp:
                            real_product = _picked
                        elif _picked is not None:
                            # Too small to paste: the redraw below works from this one
                            # product, not the whole collage it came from.
                            import base64 as _b64one
                            import io as _io_one
                            _buf_one = _io_one.BytesIO()
                            _picked.save(_buf_one, format="PNG")
                            cutout_url = "data:image/png;base64," + _b64one.b64encode(_buf_one.getvalue()).decode()

                    if real_product is None:
                        from app.agents.social_media_manager.services.product_label_steps import read_products
                        _products = await read_products(reference_image, cutout_url, content or "", seed_content or "")
                        cutout_url = _products.reference_image
                        product_reference_images = _products.reference_images
                        product_preservation_block = _products.preservation_block
                        label_products = _products.label_products

                        print(f"✅ Product preservation block generated ({len(product_preservation_block)} chars)")
                    print(f"{'='*60}\n")

                except Exception as e:
                    print(f"⚠️ Product preservation pipeline error: {str(e)}")
                    print(f"   Falling back to standard reference image handling")
                    # Continue with original reference_image, no preservation block

            # Add composition block based on style's composition_mode (Immersive Composition System PRD)
            # When a reference image is provided, choose composition style based on the visual style
            # (combine mode gets its own multi-reference block further down instead —
            # this one is written for "redraw the scene around one exact product").
            if real_product is not None:
                from app.agents.social_media_manager.services.product_compositing_service import real_product_rect
                _cw, _ch = specs["width"], specs["height"]
                real_product_rect = real_product_rect(_cw, _ch, real_product.size)
                _rx, _ry, _rw, _rh = real_product_rect
                if logo_position == "bottom_center":
                    # The logo is pasted last; lift the product so it doesn't sit under it.
                    _floor = int(_ch * (1 - (reserve_height_pct + 3) / 100))
                    _ry = max(0, min(_ry, _floor - _rh))
                    real_product_rect = (_rx, _ry, _rw, _rh)
                _l, _r = round(100 * _rx / _cw), round(100 * (_rx + _rw) / _cw)
                _t, _b = round(100 * _ry / _ch), round(100 * (_ry + _rh) / _ch)
                _text_edge = max(35, _l - 8)
                image_prompt = image_prompt.rstrip() + "\n" + f"""
=== LAYOUT: TEXT ON THE LEFT, THE REAL PRODUCT ON THE RIGHT ===
The customer's real product photo is placed into this image after you make it. Draw the
whole scene, but NOT the product itself and no stand-in for it: no bottle, pack, jar, can,
box or container anywhere in the image, held or standing.

TEXT — LEFT SIDE ONLY:
- The headline, subtext and any other text sit entirely in the left {_text_edge}% of the
  image. Wrap the headline onto more, shorter lines so it fits there; make it smaller
  rather than let any letter cross into the right side.
- Only the CTA may instead run along the very bottom edge, below {min(97, _b + 2)}% down.

RIGHT SIDE — WHERE THE PRODUCT WILL STAND:
- From {_l}% to {_r}% across and {_t}% to {_b}% down: only plain, continuous background
  and the surface the product stands on (the same table top, ground or backdrop as around
  it, softly lit). Nothing else there: no text, food, props, hands, people, outline,
  frame or empty plinth.
- The surface reaches {_b}% down, level, so the product stands naturally on it.
- One clear light direction across the scene, so a real product there fits in.
- Props, food and people go around that area, never in front of it."""
                print(f"🧩 Real product will be pasted at {real_product_rect} — AI told to leave it empty")
            elif reference_image and not is_multi_reference:
                # Get industry and dynamic details for immersive mode
                industry = bc.get("industry", "general_other")
                dynamic_motion = ImageContentService._get_dynamic_motion_detail(industry)
                text_styling = ImageContentService._get_text_styling_detail(industry)

                # The zone descriptions below give the model very specific spatial
                # instructions (fill this whole side with text). Without an explicit
                # carve-out, that competes with — and tends to win over — the more
                # generic logo-reservation rule stated earlier in the prompt, so the
                # corner holding the logo needs to be named again, right here.
                logo_corner_note = ""
                if logo_position:
                    logo_corner_note = (
                        f"\n- EXCEPTION: the brand logo is added to the {pos_text} corner afterward "
                        f"({logo_reserve_size}) — keep that corner plain, continuous background; start the "
                        f"headline text outside of it, not inside it. {NO_MARK_LOGO}"
                    )

                if composition_mode == "editorial":
                    # Editorial/Two-Zone mode for minimal/clean styles
                    composition_block = f"""
=== EDITORIAL COMPOSITION ===
Create a professional social media product graphic with TWO distinct zones:

PRODUCT ZONE (55% of frame, positioned left or right):
- The product from the reference image, placed slightly off-center
- The product must appear EXACTLY as it looks in the reference photo
- Same shape, same colours, same label, same proportions
- Professional background, surface, and optional styling props AROUND the product
- Background can be: solid colour, gradient, textured surface, or styled scene

TEXT ZONE (45% of frame, opposite side of product):
- Clean background (solid colour, gradient, or subtle texture)
- All text placed in this zone: headline, subtext, CTA
- Text must be in the NEGATIVE SPACE beside the product
- NO text overlapping or on top of the product
- 20px minimum gap between any text and the product{logo_corner_note}

CRITICAL RULES:
- The product itself is SACRED - never distort, never regenerate, never modify
- Everything AROUND the product is AI-generated professional styling
- Text lives BESIDE the product in negative space, never on top of it
- The two zones must not overlap
- Product label/branding on the actual product must be clearly visible"""
                else:
                    # Immersive mode (default) - product exists INSIDE a 360° environment
                    composition_block = f"""
=== IMMERSIVE COMPOSITION ===
Create a professional social media product graphic where the product
exists INSIDE a three-dimensional environment.

PRODUCT:
- Gravitational centre of the image, slightly off-centre (40/60 split)
- SHARPEST element in the image. Everything else can be softer.
- Appears EXACTLY as in the reference photo. NOT regenerated.
- Can be slightly angled for dynamic energy.

ENVIRONMENT (wraps around product from ALL directions):
- BEHIND: Atmospheric depth - light falloff, haze, bokeh, context
- BELOW: Grounded - natural surface, liquid, ingredients
- SIDES: Context elements at varying distances for depth layers
- ABOVE: Atmospheric space where text lives. Sky, light, particles.
- IN FRONT: Subtle foreground blur at bottom/edges of frame

DYNAMIC MOTION:
{dynamic_motion}
- High-speed photography feel: sharp, detailed, frozen at 1/2000th

TEXT:
- Floats in natural pockets of atmospheric space
- Part of the scene, not pasted on top
- {text_styling}
- NEVER overlaps product label
- Max 3 elements: headline (5 words), subtext (optional), CTA
- CTA at the bottom, integrated into the scene{logo_corner_note}

DEPTH AND ATMOSPHERE:
- THREE depth layers: soft foreground, sharp product, atmospheric bg
- ONE clear directional light source with highlights and shadows
- Rich tonal range: no pure black, no pure white
- Micro-details: particles, condensation, texture, reflections
- ONE unified colour temperature throughout

OVERALL:
- Frozen moment in a living world, not a composited product photo
- The viewer should FEEL something: desire, freshness, energy, warmth
- Should stop a scroll and make someone look closer"""

                image_prompt = image_prompt.rstrip() + "\n" + composition_block

            # ========== PREPEND PRESERVATION BLOCK (CRITICAL: Must come first) ==========
            # The preservation block must be at the BEGINNING so GPT-Image-2 weights it heavily
            if product_preservation_block:
                image_prompt = product_preservation_block + "\n\n" + image_prompt
                print(f"📌 Preservation block prepended to prompt (total: {len(image_prompt)} chars)")

            # ========== IMAGE GENERATION DEBUG (PRD Section 2) ==========
            from datetime import datetime
            print(f"\n{'='*60}")
            print(f"IMAGE GENERATION DEBUG")
            print(f"{'='*60}")
            print(f"Timestamp: {datetime.utcnow().isoformat()}")
            print(f"User ID: {bc.get('user_id', 'MISSING')}")
            print(f"Brand Name: {bc.get('brand_name', 'MISSING')}")
            print(f"Brand Colors: {brand_colors or 'MISSING'}")
            print(f"Region: {region or 'MISSING'}")
            print(f"Style Slug: {style_slug or 'MISSING'}")
            print(f"Style Fragment Length: {len(style_fragment) if style_fragment else 0}")
            print(f"Font Prompt Length: {len(font_prompt) if font_prompt else 0}")
            print(f"Seed Content: {seed_content[:100]}...")
            print(f"---")

            # VALIDATION: Check for undefined/null in prompt (PRD Section 2 Step 2)
            if "undefined" in image_prompt:
                print(f"❌ ERROR: Prompt contains 'undefined' - variable substitution failed")
                for i, line in enumerate(image_prompt.split('\n')):
                    if 'undefined' in line:
                        print(f"  Line {i}: {line}")
                raise ValueError("Prompt contains undefined values - aborting image generation")

            if "null" in image_prompt:
                print(f"❌ ERROR: Prompt contains 'null' - database field is null")
                raise ValueError("Prompt contains null values - aborting image generation")

            # VALIDATION: Check prompt length (PRD Section 2 Step 5)
            if len(image_prompt) < 200:
                print(f"⚠️  WARNING: Prompt too short ({len(image_prompt)} chars) - high hallucination risk")
                print(f"⚠️  Minimum recommended: 400 chars")

            print(f"Prompt Length: {len(image_prompt)} chars")
            if not is_multi_reference:
                # Combine mode prepends the multi-reference block further down and
                # prints its own final version there — printing here too would just
                # show the same prompt twice, once before that block exists.
                print(f"\n{'━'*60}\n"
                    f"📤 FINAL PROMPT → GPT-Image-2 [{platform.upper()}] "
                    f"({'with style' if style_fragment else 'no style'}"
                    f"{' + font' if font_prompt else ''})\n"
                    f"{'━'*60}\n"
                    f"{image_prompt}\n"
                    f"{'━'*60}\n"
                )

            if is_multi_reference:
                # ========== MULTI-REFERENCE COMBINE PATH ==========
                # No forensic single-product analysis here — that pipeline's whole
                # premise (exact colour/shape/label preservation of ONE product) doesn't
                # apply when the images are different things being blended together.
                # Instead: process each image independently (per-image background
                # removal per _should_remove_bg), and tell the model in plain language
                # what role each one plays — gpt-image-1's edit endpoint accepts
                # multiple images natively but has no way to infer that on its own.
                from app.utils.background_removal import remove_background

                processed_imgs: List[str] = []
                role_lines: List[str] = []
                for i, img_url in enumerate(ref_imgs):
                    meta = _ref_meta_for(i)
                    label = (meta.get("label") or "").strip()
                    if _should_remove_bg(i):
                        try:
                            processed = await remove_background(img_url, method="auto")
                        except Exception as e:
                            print(f"⚠️ Background removal failed for reference image {i} ({label or 'unlabeled'}): {e}")
                            processed = img_url
                    else:
                        processed = img_url
                    processed_imgs.append(processed)
                    role_desc = label if label else f"reference image {i + 1}"
                    bg_note = "background removed, use only the isolated subject" if _should_remove_bg(i) else "use exactly as provided, including its background/setting"
                    role_lines.append(f"  {i + 1}. {role_desc} — {bg_note}")

                multi_reference_block = (
                    "=== MULTIPLE REFERENCE IMAGES — COMBINE THEM ===\n"
                    f"You have been given {len(ref_imgs)} reference images, in this order:\n"
                    + "\n".join(role_lines) + "\n"
                    "Combine them into ONE cohesive social media graphic. Every labelled subject "
                    "(product, person, logo, etc.) must appear EXACTLY as it looks in its own "
                    "reference image — same shape, colours, proportions, and detail. Do not "
                    "invent, omit, or merge subjects together. Where a reference is a background/"
                    "setting, use its environment, lighting, and mood as the scene the other "
                    "subjects are placed into."
                )
                image_prompt = multi_reference_block + "\n\n" + image_prompt

                print(f"\n{'━'*60}\n"
                    f"📤 FINAL PROMPT → GPT-Image-2 [{platform.upper()}] (combining {len(ref_imgs)} reference images)\n"
                    f"{'━'*60}\n"
                    f"{image_prompt}\n"
                    f"{'━'*60}\n"
                )

                image_response = await ImageContentService._call_dalle_api(
                    prompt=image_prompt,
                    size=f"{specs['width']}x{specs['height']}",
                    reference_images=processed_imgs,
                )
            else:
                # Use cutout_url (background-removed) if preservation pipeline ran, otherwise original
                final_reference_image = cutout_url if (reference_image and cutout_url != reference_image) else reference_image
                if real_product is not None:
                    final_reference_image = None  # the AI draws only the scene; the product is pasted

                if product_reference_images:
                    image_response = await ImageContentService._call_dalle_api(
                        prompt=image_prompt,
                        size=f"{specs['width']}x{specs['height']}",
                        reference_images=product_reference_images,
                    )
                else:
                    image_response = await ImageContentService._call_dalle_api(
                        prompt=image_prompt,
                        size=f"{specs['width']}x{specs['height']}",
                        reference_image=final_reference_image,
                    )

            if image_response.get('success') and real_product is not None:
                image_response['url'] = ImageContentService._paste_real_product(
                    image_response['url'], real_product, real_product_rect, (specs["width"], specs["height"])
                )
            elif label_products:
                image_response = await ImageContentService._put_back_labels(image_response, label_products)

            if image_response.get('success'):
                # Composite brand logo onto generated image for all models.
                logo_url = (brand_context or {}).get('logo_url')
                print(f"🖼️  LOGO CHECK: logo_url={repr(logo_url)}, has_brand_context={brand_context is not None}")
                background_image_data_url = None
                logo_placement = None
                if logo_url:
                    import re as _re_logo
                    logo_position = ImageContentService.logo_position_for_platform(
                        (brand_context or {}).get('logo_position', 'bottom_right'), platform
                    )
                    logo_size = (brand_context or {}).get('logo_size', 'small')
                    print(f"🖼️  OVERLAY DEBUG: logo_position={repr(logo_position)}, logo_size={repr(logo_size)}, brand_context_keys={list((brand_context or {}).keys())}")
                    data_url = image_response['url']
                    _m = _re_logo.match(r"data:[^;]+;base64,(.+)", data_url, _re_logo.DOTALL)
                    if _m:
                        # Captured BEFORE compositing — this is the logo-free
                        # background a later manual reposition/resize needs to
                        # re-paste the logo onto from scratch, instead of
                        # re-running AI generation just to move a badge.
                        background_image_data_url = data_url
                        # The plain fixed-position overlay (fast). overlay_logo_smart adds up to 3
                        # sequential AI vision calls per image, which made Jane's ad/organic
                        # generation time out ("Network Error") — removed on prod 1 Oct
                        # (ac608c3c), brought back by the 12 Nov merge, removed again here.
                        loop = asyncio.get_running_loop()
                        b64_final, geometry = await loop.run_in_executor(
                            None,
                            lambda: ImageContentService._overlay_logo(
                                _m.group(1), logo_url, logo_position, logo_size, return_geometry=True,
                                platform=platform,
                            ),
                        )
                        image_response['url'] = f"data:image/webp;base64,{b64_final}"
                        if geometry:
                            logo_placement = {**geometry, "position": logo_position, "logo_size": logo_size}
                else:
                    print(f"⚠️  LOGO SKIPPED: logo_url is None or empty")

                return UriResponse.get_single_data_response("platform_image", {
                    "image_url": image_response['url'],
                    "background_image_url": background_image_data_url,
                    "logo_placement": logo_placement,
                    "platform": platform,
                    "specs": specs,
                    "prompt_used": image_prompt,
                    "generated_at": datetime.utcnow().isoformat()
                })
            else:
                return UriResponse.error_response(f"DALL-E generation failed: {image_response.get('error')}")

        except Exception as e:
            return UriResponse.error_response(f"Platform image generation failed: {str(e)}")

    @staticmethod
    async def _real_product_from_cutout(cutout_url: str, post_text: str):
        """(product, sharp_enough): the customer's real product cut out of their upload.

        A collage upload is split into its products and the one this post is about is
        picked. product is None when there is no clean, whole product to use. When
        there is one but it is too small to paste sharply (a low-res screenshot),
        sharp_enough is False: the caller has the AI redraw just that one product,
        instead of every product in the collage."""
        from app.agents.social_media_manager.services.product_compositing_service import (
            isolate_products,
            pick_product,
        )
        try:
            if cutout_url.startswith("data:"):
                import base64 as _b64r
                cutout_bytes = _b64r.b64decode(cutout_url.split(",", 1)[1])
            else:
                import httpx as _httpx_r
                async with _httpx_r.AsyncClient(timeout=20) as _c:
                    _r = await _c.get(cutout_url)
                    _r.raise_for_status()
                    cutout_bytes = _r.content
            loop = asyncio.get_running_loop()
            products = await loop.run_in_executor(None, isolate_products, cutout_bytes)
            print(f"🧩 Cut-out holds {len(products)} product(s)")
            idx = await pick_product(products, post_text)
            if idx is None:
                print("🧩 No clean single product to paste — the AI will draw it instead")
                return None, False
            product = products[idx]
            if min(product.size) < 120:
                print(f"🧩 Product too small to paste sharply ({product.size}) — the AI will redraw just this one")
                return product, False
            return product, True
        except Exception as e:
            print(f"⚠️ Real product cut-out failed ({e}) — the AI will draw it instead")
            return None, False

    @staticmethod
    async def _put_back_labels(image_response: Dict[str, Any], label_products: List[dict]) -> Dict[str, Any]:
        """The generated image with each product's real label laid over the drawn one (see
        label_restore). Anything that fails leaves the image as the model made it."""
        try:
            boxes = await asyncio.gather(*[p["box"] for p in label_products], return_exceptions=True)
            if not image_response.get("success") or not str(image_response.get("url", "")).startswith("data:"):
                return image_response
            ready = [{**p, "box": b} for p, b in zip(label_products, boxes) if b and not isinstance(b, Exception)]
            if not ready:
                return image_response
            from app.agents.social_media_manager.services.label_restore import restore_in_data_url
            loop = asyncio.get_running_loop()
            image_response["url"] = await loop.run_in_executor(
                None, restore_in_data_url, image_response["url"], ready)
        except Exception as e:
            print(f"⚠️ Label put-back skipped ({e})")
        return image_response

    @staticmethod
    def _paste_real_product(image_data_url: str, product, rect, target_size) -> str:
        """Pastes the real product onto the generated image (a data URL) at `rect`,
        which is in final-image pixels. Returns a webp data URL."""
        import base64 as _b64p
        import io as _io_p
        from PIL import Image as _PILp
        from app.agents.social_media_manager.services.product_compositing_service import paste_product

        raw = _b64p.b64decode(image_data_url.split(",", 1)[1])
        scene = _PILp.open(_io_p.BytesIO(raw))
        if scene.size != tuple(target_size):
            # The rect was worked out for the final size; scale it if the image differs.
            sx, sy = scene.width / target_size[0], scene.height / target_size[1]
            x, y, w, h = rect
            rect = (int(x * sx), int(y * sy), max(1, int(w * sx)), max(1, int(h * sy)))
        png = paste_product(raw, product, rect)
        out = _io_p.BytesIO()
        _PILp.open(_io_p.BytesIO(png)).convert("RGB").save(out, format="WEBP", quality=95)
        print(f"🧩 Real product pasted at {rect}")
        return f"data:image/webp;base64,{_b64p.b64encode(out.getvalue()).decode()}"

    @staticmethod
    async def _generate_platform_image_composited(
        platform: str,
        content: str,
        seed_content: str,
        brand_context: Optional[Dict[str, Any]] = None,
        reference_image: Optional[str] = None,
        image_type: str = "post_image",
        slide_index: Optional[int] = None,
        total_slides: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        True product compositing — same signature/response shape as
        _generate_platform_image, but the product is never redrawn by the AI.

        The background scene (including headline/CTA text) is generated on its
        own, with no product in the prompt at all; the real product cutout
        (background genuinely removed now — see app/utils/background_removal.py's
        data: URI fix) is then pasted onto it via
        product_compositing_service.composite_product_onto_background, using the
        exact same PIL alpha-paste technique already proven for logo overlay in
        _overlay_logo below. The product region is literally the uploaded photo's
        own pixels — nothing for the model to mis-transcribe or recolour.

        Opt-in only (see use_true_compositing in complete_social_manager.py's
        _generate_image_bg) — does not change _generate_platform_image's
        behaviour or any of its callers.

        KNOWN LIMITATION (v1, accepted deliberately): expects reference_image to
        contain a SINGLE product. remove_background()'s DALL-E-2 fallback has no
        real segmentation — given a multi-product lineup photo it will most
        likely return all products still together in one cutout, which then gets
        squeezed as one unit into the single-product placement box. The target
        use case is a user photographing their own one product to advertise, not
        a multi-product lineup shot; no auto-cropping/detection is attempted.
        """
        try:
            from app.utils.background_removal import remove_background
            from app.agents.social_media_manager.services.product_compositing_service import (
                compute_product_placement,
                composite_product_onto_background,
            )
            import base64 as _b64c
            import httpx as _httpx_c
            import re as _re_c

            if not reference_image:
                return UriResponse.error_response("True compositing requires a reference_image — nothing to composite.")

            specs = ImageContentService._get_platform_image_specs(platform, image_type=image_type)
            bc = ImageContentService.brand_context_for_platform(brand_context, platform)
            brand_name = bc.get("brand_name", "")
            brand_colors = bc.get("brand_colors") or []
            color_str = ", ".join(str(c) for c in brand_colors[:4]) if brand_colors else ""

            style_slug = bc.get("style_slug", "")
            composition_mode = "immersive"
            if style_slug:
                from app.agents.social_media_manager.services.style_library import get_style
                s = get_style(style_slug)
                if s:
                    composition_mode = s.get("composition_mode", "immersive")

            logo_url = bc.get("logo_url")
            logo_position = bc.get("logo_position", "bottom_right") if logo_url else None
            logo_size = bc.get("logo_size", "small")
            logo_size_map = {"small": 0.08, "medium": 0.12, "large": 0.16}
            logo_pct = logo_size_map.get(logo_size, 0.08)
            reserve_pct = int((logo_pct + 0.02) * 100)
            logo_space_note = ""
            if logo_position:
                position_map = {
                    "top_center": "top-center", "top_left": "top-left corner", "top_right": "top-right corner",
                    "bottom_left": "bottom-left corner", "bottom_center": "bottom-center", "bottom_right": "bottom-right corner",
                }
                pos_text = position_map.get(logo_position, logo_position)
                logo_space_note = (
                    f"\nKeep the {pos_text} (about {reserve_pct}% width x {reserve_pct}% height) as plain, "
                    f"continuous background with no text or graphics — a brand logo will be overlaid there "
                    f"afterward. {NO_MARK_LOGO}"
                )

            # CTA — same round-robin rotation as _generate_platform_image.
            override_cta = bc.get("override_cta")
            if override_cta:
                cta_text = override_cta
            else:
                cta_styles_list = bc.get("cta_styles", [])
                if isinstance(cta_styles_list, list) and cta_styles_list:
                    idx = bc.get("cta_rotation_index", 0)
                    if idx >= len(cta_styles_list):
                        idx = 0
                    cta_text = cta_styles_list[idx]
                    if brand_context is not None:
                        brand_context["cta_rotation_index"] = (idx + 1) % len(cta_styles_list)
                else:
                    cta_text = bc.get("default_link", "Learn more")

            zone_desc = (
                "the right ~55% of the frame" if composition_mode == "editorial" else
                "the lower-centre area, slightly right of centre"
            )
            text_zone_desc = "the left ~45% of the frame" if composition_mode == "editorial" else "the upper/atmospheric area of the frame"

            background_prompt = f"""=== BACKGROUND SCENE ONLY — NO PRODUCT ===
This is EXCLUSIVELY for the brand "{brand_name}". Do NOT include any other brand
names, logos, products, or real-world trademarks.

Create a professional social-media background scene for this content:
{seed_content.strip()}

IMPORTANT: Do NOT draw any bottle, container, jar, tube, or product of any kind.
Leave {zone_desc} of the frame softly blurred, uncluttered, and free of any
distinct object — a real product photo will be composited into that exact area
afterward. Filling that zone with any object will look wrong once the real product
is placed there.

Use the brand's colours where relevant: {color_str or 'a palette that suits the content'}.

Place the following text in {text_zone_desc}, in the negative space, never overlapping
the reserved product zone:
Headline based on: {seed_content.strip()[:80]}
CTA text (clean sans-serif, clearly legible — approximately 45% the size of the headline, not a tiny caption): "{cta_text}"
{logo_space_note}

Style: atmospheric, professional social-media graphic, one clear light source,
rich tonal range, no pure black or pure white."""

            print(f"\n{'━'*60}\n📤 BACKGROUND-ONLY PROMPT → GPT-Image-2 [{platform.upper()}] (true compositing)\n{'━'*60}\n{background_prompt}\n{'━'*60}\n")

            background_response = await ImageContentService._call_dalle_api(
                prompt=background_prompt,
                size=f"{specs['width']}x{specs['height']}",
                reference_image=None,
            )
            if not background_response.get("success"):
                return UriResponse.error_response(f"Background generation failed: {background_response.get('error')}")

            bg_data_url = background_response["url"]
            bg_m = _re_c.match(r"data:[^;]+;base64,(.+)", bg_data_url, _re_c.DOTALL)
            if not bg_m:
                return UriResponse.error_response("Background generation returned an unexpected image format.")
            background_bytes = _b64c.b64decode(bg_m.group(1))

            cutout_url = await remove_background(reference_image, method="auto")
            if cutout_url.startswith("data:"):
                cutout_m = _re_c.match(r"data:[^;]+;base64,(.+)", cutout_url, _re_c.DOTALL)
                cutout_bytes = _b64c.b64decode(cutout_m.group(1)) if cutout_m else None
            else:
                async with _httpx_c.AsyncClient(timeout=20) as _c:
                    _r = await _c.get(cutout_url)
                    cutout_bytes = _r.content if _r.status_code == 200 else None
            if not cutout_bytes:
                return UriResponse.error_response("Could not load product cutout for compositing.")

            placement = compute_product_placement(specs["width"], specs["height"], composition_mode)
            composited_png = composite_product_onto_background(background_bytes, cutout_bytes, placement)
            composited_b64 = _b64c.b64encode(composited_png).decode()

            if logo_url:
                loop = asyncio.get_running_loop()
                composited_b64 = await loop.run_in_executor(
                    None,
                    lambda: ImageContentService._overlay_logo(
                        composited_b64, logo_url, logo_position, logo_size, platform=platform
                    )
                )

            return UriResponse.get_single_data_response("platform_image", {
                "image_url": f"data:image/webp;base64,{composited_b64}",
                "platform": platform,
                "specs": specs,
                "prompt_used": background_prompt,
                "generated_at": datetime.utcnow().isoformat(),
                "compositing_mode": "true_compositing",
            })

        except Exception as e:
            return UriResponse.error_response(f"Composited platform image generation failed: {str(e)}")

    @staticmethod
    async def _enhance_prompt_for_gpt_image2(
        seed_content: str,
        platform: str,
        specs: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        GPT-4o-mini thinking layer: expands the user's casual request into a
        detailed image spec before calling GPT-Image-2. Compensates for the
        API's lack of built-in reasoning (the gap vs ChatGPT's thinking mode).
        Falls back to raw seed_content if the call fails.
        """
        try:
            from app.services.AIService import client as _oai_client

            w = (specs or {}).get("width", 1024)
            h = (specs or {}).get("height", 1024)
            orientation = "landscape" if w > h else ("portrait" if h > w else "square")

            system_prompt = (
                "You are an expert art director and prompt engineer. "
                "Your job is to take a user's casual image request and expand it into a rich, "
                "detailed image generation prompt optimized for GPT-Image-2. "
                "Output a single paragraph (3-5 sentences) describing the scene, subjects, "
                "composition, lighting, color palette, mood, and visual style. "
                "Be specific and vivid. Avoid vague adjectives like 'beautiful' or 'amazing'. "
                "Output only the prompt text — no explanation, no preamble, no quotes."
            )

            user_message = (
                f"Platform: {platform} ({orientation}, {w}x{h})\n"
                f"User request: {seed_content}\n\n"
                "Write a detailed image generation prompt:"
            )

            loop = asyncio.get_running_loop()
            response = await loop.run_in_executor(
                None,
                lambda: _oai_client.chat.completions.create(
                    model=ai_models.SMALL,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_message},
                    ],
                    max_tokens=300,
                    temperature=0.7,
                ),
            )
            enhanced = response.choices[0].message.content.strip()
            print(f"🧠 GPT-Image-2 prompt enhanced ({len(enhanced)} chars): {enhanced[:100]}…")
            return enhanced
        except Exception as _e:
            print(f"⚠️ GPT-Image-2 prompt enhancer failed: {_e} — using raw seed content")
            return seed_content.strip()

    @staticmethod
    async def _generate_image_brief(
        content: str,
        seed_content: str,
        platform: str,
        brand_context: Optional[Dict[str, Any]] = None,
        specs: Optional[Dict[str, Any]] = None,
        reference_image: Optional[str] = None,
        feedback: Optional[str] = None,
        style_fragment: str = "",
        font_prompt: str = "",
    ) -> Optional[str]:
        """
        Use the DEEP model (gpt-6.2-sol) to select the most appropriate image type for the content,
        then write a detailed flowing prompt for GPT-Image-2.
        style_fragment and font_prompt are injected as hard creative directives
        so they are reliably woven into the final image prompt.

        Image types the AI can choose from:
          PHOTO          — Authentic photorealistic documentary photograph
          POSTER         — Bold graphic design poster with brand colors
          STAT_CARD      — Clean typographic card featuring a key number/quote
          PRODUCT_SHOWCASE — Editorial product or service mockup
          INFOGRAPHIC    — Visual process, comparison, or data layout
          BRAND_ILLUSTRATION — Modern flat/semi-realistic illustrated scene
        """
        try:
            from app.services.AIService import client as ai_client

            aspect = specs.get('format', 'landscape') if specs else 'landscape'

            # ── Extract every available brand context field ───────────────────
            bc = brand_context or {}

            industry_name        = str(bc.get('industry') or 'business')
            brand_name           = bc.get('brand_name', '')
            tagline              = bc.get('tagline', '')
            business_description_raw = bc.get('business_description', '')
            voice_sample         = bc.get('voice_sample', '')
            brand_voice          = bc.get('brand_voice', '')
            target_audience      = bc.get('target_audience', '')
            ideal_customer_profile = bc.get('ideal_customer_profile', '')
            audience_age_range   = bc.get('audience_age_range', '')
            primary_goal         = bc.get('primary_goal', '')
            region               = bc.get('region', '')
            brand_colors_str     = ', '.join(str(c) for c in (bc.get('brand_colors') or []))
            key_products_str     = ', '.join(str(p) for p in (bc.get('key_products_services') or [])[:5])
            cta_styles           = ', '.join(bc.get('cta_styles') or [])
            key_dates            = bc.get('key_dates', '')
            preferred_formats    = ', '.join(bc.get('preferred_formats') or [])
            website              = bc.get('website', '')
            guardrails_raw       = bc.get('guardrails') or {}
            if isinstance(guardrails_raw, dict):
                _g_parts = []
                if guardrails_raw.get('avoid_topics'):
                    _g_parts.append(f"avoid: {guardrails_raw['avoid_topics']}")
                if guardrails_raw.get('banned_words'):
                    _g_parts.append(f"banned words: {guardrails_raw['banned_words']}")
                if guardrails_raw.get('compliance_notes'):
                    _g_parts.append(guardrails_raw['compliance_notes'])
                guardrails_str = '; '.join(_g_parts)
            else:
                guardrails_str = '; '.join(str(g) for g in list(guardrails_raw)[:6]) if guardrails_raw else ''
            sample_template_urls = [u for u in (bc.get('sample_template_urls') or []) if u and isinstance(u, str)][:3]

            # Content pillars → use as content themes for image brief
            pillars = bc.get('content_pillars') or []
            themes_str = ', '.join(
                t.get('theme', '') if isinstance(t, dict) else str(t)
                for t in pillars[:4]
            ) if pillars else ''

            # industry_overview — synthesised from business description + products
            industry_overview = business_description_raw
            if key_products_str and not industry_overview:
                industry_overview = key_products_str

            business_description = industry_name
            if themes_str:
                business_description += f' (topics: {themes_str})'
            if industry_overview:
                business_description += f' — {industry_overview[:180]}'

            # Platform visual tendencies (guide the type selection)
            platform_notes = {
                "linkedin": (
                    "LinkedIn audiences respond well to: editorial photographs of real work moments, "
                    "bold stat cards with a striking number, infographics explaining a process or result, "
                    "or clean brand posters for announcements."
                ),
                "instagram": (
                    "Instagram audiences respond well to: warm lifestyle photographs, "
                    "aesthetic brand posters with strong color, product showcases, "
                    "illustrated scenes, or motivational quote cards."
                ),
                "facebook": (
                    "Facebook audiences respond well to: relatable community photographs, "
                    "bold announcement posters, stat cards celebrating milestones, "
                    "or illustrated explainer graphics."
                ),
                "twitter": (
                    "Twitter/X audiences respond well to: high-contrast photojournalism, "
                    "bold stat cards with one punchy number, or sharp brand posters."
                ),
            }
            platform_note = platform_notes.get(platform, platform_notes["instagram"])

            # ── Build brand context block for the image prompt ────────────────
            brand_lines = []
            # brand_name intentionally excluded — do NOT add business name text to images
            if tagline:
                brand_lines.append(f"Tagline: \"{tagline}\" — let this inform the aspirational feeling of the image.")
            if business_description_raw:
                brand_lines.append(f"Business: {business_description_raw}")
            if key_products_str:
                brand_lines.append(f"Key products/services: {key_products_str} — show the most relevant one visually.")
            if brand_colors_str:
                brand_lines.append(
                    f"Brand colors: {brand_colors_str} — these MUST appear prominently in the image. "
                    f"For graphic types (POSTER, STAT_CARD, INFOGRAPHIC, BRAND_ILLUSTRATION), use them as the dominant palette. "
                    f"For PHOTO or PRODUCT_SHOWCASE, incorporate them in clothing, props, or environmental accents."
                )
            if brand_voice:
                brand_lines.append(
                    f"Brand personality: {brand_voice} — the mood, energy, and composition of the image must reflect this."
                )
            if target_audience:
                brand_lines.append(
                    f"Target audience: {target_audience} — any people shown should match this demographic."
                )
            if ideal_customer_profile:
                brand_lines.append(
                    f"Ideal customer: {ideal_customer_profile} — the visual style, settings, and people in the image should resonate with this specific persona."
                )
            if audience_age_range:
                brand_lines.append(
                    f"Audience age range: {audience_age_range} — people and settings in the image should feel relatable to this age group."
                )
            if primary_goal:
                brand_lines.append(
                    f"Brand goal: {primary_goal} — the image should visually reinforce this aspiration."
                )
            if region:
                brand_lines.append(
                    f"Market region: {region} — use settings, aesthetics, and cultural cues specific to this region."
                )
            if preferred_formats:
                brand_lines.append(
                    f"Preferred content formats: {preferred_formats} — let this guide the visual style chosen."
                )
            if themes_str:
                brand_lines.append(
                    f"Content pillars/themes: {themes_str} — the image should visually anchor to the most relevant one."
                )
            if key_dates:
                brand_lines.append(
                    f"Upcoming key dates: {key_dates} — if relevant, let the image reflect a seasonal or event context."
                )
            if voice_sample:
                brand_lines.append(
                    f"Brand voice sample: \"{voice_sample[:200]}\" — let the tone and style of this writing inform the image's mood."
                )
            if cta_styles:
                brand_lines.append(
                    f"Call-to-action styles used by this brand: {cta_styles} — the image composition should naturally lead the eye toward action."
                )
            if website:
                brand_lines.append(
                    f"Website: {website} — for HEADLINE or FULL text level images, include this in small text as a URL/CTA element."
                )
            if guardrails_str:
                brand_lines.append(
                    f"Brand guardrails (must follow): {guardrails_str} — these are hard constraints the brand has set. Respect them in the image."
                )
            brand_block = (
                "\n\nBRAND CONTEXT:\n" + "\n".join(brand_lines)
                if brand_lines else ""
            )

            # Hard style + font directives — these are non-negotiable constraints that
            # must be woven into the FINAL_PROMPT, not overridden by creative choices.
            style_directive_block = ""
            if style_fragment:
                style_directive_block += (
                    f"\n\n🎨 MANDATORY VISUAL STYLE DIRECTIVE (non-negotiable — this overrides your default type choice):\n"
                    f"{style_fragment}\n"
                    f"Your FINAL_PROMPT MUST be written to produce an image that matches this exact visual style. "
                    f"Every word of your prompt should serve this direction."
                )
            if font_prompt:
                style_directive_block += (
                    f"\n\n✏️ MANDATORY TYPOGRAPHY DIRECTIVE (non-negotiable):\n"
                    f"{font_prompt}\n"
                    f"If the image includes any text or typographic elements, they must follow this direction exactly."
                )

            system_prompt = (
                "You are a world-class creative director and AI image prompt engineer at a top African brand agency. "
                "Your job is to commission visually stunning, commercially ready images for social media — "
                "the kind that appear in real campaigns by Flutterwave, Paystack, Moniepoint, and MTN. "
                "You brief GPT-Image-2, a state-of-the-art image generation model.\n\n"

                "GPT-Image-2 performs best with flowing, scene-rich natural-language prompts — "
                "NOT structured notes or labeled sections. Your final deliverable is a single master prompt "
                "that reads like a director's brief to a photographer and art director simultaneously.\n\n"

                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "STEP 1 — Pick the best image type:\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"

                "  PHOTO              — Premium editorial photograph. Real people, real action.\n"
                "                       Best for: human stories, culture, community, behind-the-scenes.\n\n"
                "  POSTER             — Graphic design poster. Bold brand colors, clean layout.\n"
                "                       Best for: campaigns, launches, announcements, promotions.\n\n"
                "  STAT_CARD          — Typographic impact card. A single key number or quote is the hero.\n"
                "                       Best for: milestones, data, achievements.\n\n"
                "  PRODUCT_SHOWCASE   — Editorial product or service visual. Luxury magazine quality.\n"
                "                       Best for: product reveals, service spotlights.\n\n"
                "  BRAND_ILLUSTRATION — Modern flat or semi-realistic illustrated scene.\n"
                "                       Best for: abstract values, concepts, lifestyle.\n\n"

                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "STEP 2 — Decide text approach:\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"

                "PHOTO / BRAND_ILLUSTRATION: NEVER include text overlays — the caption carries the message.\n\n"

                "POSTER:\n"
                "  NONE — Striking visual alone, no text. Most often the right choice.\n"
                "  BRAND_ONLY — Website URL only in tiny text (e.g. 'urisocial.com'). No brand name written out.\n"
                "  HEADLINE — One 4-6 word bold headline from the post + website URL in small text. No brand name written out.\n"
                "  FULL — Headline + subtext + website URL. Only for formal announcements. No brand name written out.\n\n"

                "STAT_CARD: Always show the key number/stat + short label. Website URL optional in small text.\n"
                "PRODUCT_SHOWCASE: Website URL only in small text, optional.\n\n"
                "CRITICAL: NEVER write the business name or brand name as text on the image. "
                "Logo overlays are handled separately in post-processing — do NOT add any logo or brand name text.\n\n"

                "SAFE ZONE — ABSOLUTE RULE: The image will be center-cropped to fit the target aspect ratio. "
                "The top 15% and bottom 15% of the canvas are the CROP DANGER ZONE — treat them as if they do not exist. "
                "ALL important content — faces, eyes, the main subject, key objects, text overlays, logos — "
                "must be fully contained within the center 70% of the canvas vertically. "
                "Leave the top 15% and bottom 15% as plain background, gradient, texture, or sky. "
                "This is not a suggestion — any subject or element that extends into these margins WILL be cut off. "
                "Compose the shot so everything meaningful is in the middle vertical band.\n\n"

                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "STEP 3 — Write the reasoning sections (internal):\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"

                "TYPE: [chosen type]\n"
                "TEXT_LEVEL: [NONE | BRAND_ONLY | HEADLINE | FULL | N/A]\n"
                "PALETTE_NOTES: [Describe brand colors in words only — NO hex codes. "
                "e.g. 'deep magenta, ivory white, muted gold'. Explain where each appears.]\n"
                "SCENE_NOTES: [Describe the setting, subject, action, and composition in detail.]\n"
                "QUALITY_NOTES: [Camera, light, mood, finish standard for this image type.]\n\n"

                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "STEP 4 — Write the FINAL_PROMPT (the only part sent to the image model):\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"

                "FINAL_PROMPT: [A single flowing paragraph of 200-260 words that Imagen 4 Ultra will "
                "render directly. Rules:\n"
                "• Open with the image type and format (e.g. 'Premium editorial photograph,' or 'Bold graphic design poster,')\n"
                "• COMPOSITION FIRST: explicitly state that the subject is centered vertically in the middle 70% of the frame, "
                "with open sky/background/gradient filling the top and bottom 15% — e.g. 'Subject centered in the mid-frame, "
                "upper and lower 15% of canvas left as open gradient background.'\n"
                "• Describe the subject with cinematic specificity: person's age range, skin tone, hair, exact clothing, "
                "expression, and precise action — never generic, always specific\n"
                "• Describe the setting with architectural and environmental detail — specific city district, "
                "time of day, light source and direction, material textures\n"
                "• For PHOTO: include camera model, lens, aperture, and colour grade\n"
                "• Brand colors described in words only (NO hex codes) — say 'deep magenta' not '#CD1B78'\n"
                "• For text-bearing types: specify the EXACT words (headline text and/or website URL only — "
                "NEVER the brand name), font style (bold condensed sans-serif / "
                "display serif), relative size, and placement in the lower half or centre of frame\n"
                "• Nigerian/West African cultural context always: Lagos or Abuja settings, warm dark-brown "
                "complexion, natural or protective hairstyles, culturally appropriate styling\n"
                "• End with quality standard: 'No watermarks, no logos, no stock-photo stiffness, "
                "no CGI render. Publishable in [relevant premium publication].'\n"
                "• No labels, no sections, no parenthetical notes — pure flowing prose only]"
            )

            feedback_block = (
                f"\n\n⚠️ USER FEEDBACK ON PREVIOUS IMAGE — YOU MUST INCORPORATE THIS:\n{feedback.strip()}\n"
                "This feedback overrides your default choices. Adjust the image type, scene, style, "
                "and composition to directly address these notes."
                if feedback else ""
            )

            ref_instruction = (
                f"USER'S INSTRUCTION FOR THE REFERENCE IMAGE: {seed_content[:400]}\n\n"
                if reference_image and seed_content else ""
            )

            user_prompt = (
                f"PLATFORM: {platform} ({aspect} format)\n"
                f"PLATFORM GUIDANCE: {platform_note}\n\n"
                f"{ref_instruction}"
                f"POST CAPTION (for context only - DO NOT render all this text on the image):\n{content[:700]}\n\n"
                f"Original business topic: {seed_content[:300]}\n\n"
                f"{brand_block}{style_directive_block}{feedback_block}\n\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "YOUR TASK:\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "1. Choose the image type that will make this post most compelling and scroll-stopping "
                "on this specific platform.\n"
                "2. If POSTER — be honest about TEXT_LEVEL. A bold visual with NONE often outperforms "
                "a cluttered poster with text. Only use HEADLINE or FULL for a specific offer or launch.\n"
                "   ⚠️ CRITICAL: For HEADLINE text level, EXTRACT a SHORT 4-6 word headline from the caption above.\n"
                "   For FULL text level, extract ONE short headline + ONE short subtext line (max 15 words total).\n"
                "   DO NOT render the entire post caption verbatim on the image. Distill it to its essence.\n"
                "3. In PALETTE_NOTES and SCENE_NOTES, use every piece of brand context — never leave "
                "anything generic. If the post topic is short, pull from business description, products, "
                "audience, and region to enrich the scene.\n"
                f"4. Brand colors ({brand_colors_str if brand_colors_str else 'from brand identity'}) "
                "must appear prominently — described in words only, no hex codes.\n"
                "5. In FINAL_PROMPT: write a single flowing paragraph of cinematic richness. "
                "This paragraph is fed DIRECTLY to GPT-Image-2 — it must be vivid, specific, "
                "and commercially ready. Every word counts. Describe things the camera would see, "
                "not abstract concepts. No labels, no sections — pure prose only. "
                + (
                    "The MANDATORY VISUAL STYLE DIRECTIVE above must be the foundation of your FINAL_PROMPT — "
                    "every scene, lighting, composition, and typography decision must serve that style. "
                    if style_fragment else ""
                )
            )

            logo_url = brand_context.get("logo_url") if brand_context else None

            # Pre-fetch external images as base64 data URLs so OpenAI vision doesn't
            # need to download from imgBB (which times out frequently).
            async def _fetch_as_data_url(url: str) -> Optional[str]:
                if not url:
                    return None
                if url.startswith("data:"):
                    return url  # already inline
                try:
                    import httpx as _httpx
                    import base64 as _b64
                    import mimetypes as _mt
                    async with _httpx.AsyncClient(timeout=15) as _c:
                        r = await _c.get(url)
                        r.raise_for_status()
                    content_type = r.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                    data = _b64.b64encode(r.content).decode()
                    return f"data:{content_type};base64,{data}"
                except Exception as _e:
                    print(f"⚠️  Could not pre-fetch image for vision ({url[:60]}…): {_e}")
                    return None

            # Build user message — attach logo + sample templates + reference image as vision
            # so GPT-5.4 can extract brand identity and user-provided contextual details.
            has_vision = logo_url or sample_template_urls or reference_image
            if has_vision:
                vision_note_parts = []
                if reference_image:
                    vision_note_parts.append(
                        "A user-uploaded REFERENCE IMAGE is attached. "
                        "⚠️ CRITICAL RULES for the FINAL_PROMPT:\n"
                        "• This image will be used as the BASE for an image-editing model (gpt-image-1 edit endpoint).\n"
                        "• The product, garment, object, or item shown in the reference image MUST appear in the output "
                        "EXACTLY as it is — same design, same colours, same texture, same details. It must not be altered, reimagined, or replaced.\n"
                        "• You MAY expand the scene beyond the reference: add a person wearing/holding/using the product, "
                        "add a setting or background, add brand design overlays, add text — but ONLY if the user's prompt requests it.\n"
                        "• Read the 'Original business topic' field carefully — that is the user's explicit instruction for what to do with the image.\n"
                        "• FRAMING — ABSOLUTELY NO CROPPING: The entire subject must be fully visible in the frame. "
                        "If the image contains a person, their full body must be shown from head to toe — no cutting off at the waist, knees, or ankles. "
                        "If the image contains clothing or a garment, the entire garment must be visible — no cropping of hemlines, sleeves, collars, or any part of the outfit. "
                        "Frame the shot wide enough to show everything completely with comfortable breathing room around the subject. "
                        "Use phrases like 'full body shot', 'full-length view', 'entire outfit visible from head to toe', 'wide enough frame to show the complete garment' in your FINAL_PROMPT.\n"
                        "• Write the FINAL_PROMPT as a direct edit instruction to the image model. "
                        "Be specific: describe the EXACT product from the reference (its colours, shape, details) and what to add or place around it. "
                        "Example for a dress: 'Full-length shot — a Black woman with a natural afro wearing the exact navy blue wrap dress from the reference image — "
                        "same fabric pattern, same belt, same silhouette — full body visible from head to toe, standing in a sunlit Lagos boutique. The dress is unchanged, entire garment shown.' "
                        "Example for a product: 'The white ceramic coffee mug from the reference image, exact as shown, fully visible, held in the hands of a young professional "
                        "at a modern Lagos office desk. Do not alter the mug.'\n"
                        "• Never describe the reference as a 'scene to inspire' — treat it as the definitive source of truth for the product.\n"
                        "• Never use tight crops, close-ups, or portrait framing that would cut off any part of the clothing or subject."
                    )
                if logo_url:
                    vision_note_parts.append(
                        "A brand logo image is attached. Analyse its colors, shapes, and visual "
                        "style and let these directly inform the color palette and overall aesthetic."
                    )
                if sample_template_urls:
                    vision_note_parts.append(
                        f"{len(sample_template_urls)} brand design template(s) are attached. "
                        "Study their layout, typography style, color application, spacing, and visual hierarchy. "
                        "Your prompt should produce an image that feels like a natural extension of these templates — "
                        "same energy, same visual language, same brand identity."
                    )
                vision_note = "\n\n" + " ".join(vision_note_parts)

                user_message_content = [{"type": "text", "text": user_prompt + vision_note}]
                # Reference image goes first so it is the primary focus
                if reference_image:
                    ref_data = await _fetch_as_data_url(reference_image)
                    if ref_data:
                        user_message_content.append({"type": "image_url", "image_url": {"url": ref_data}})
                if logo_url:
                    logo_data = await _fetch_as_data_url(logo_url)
                    if logo_data:
                        user_message_content.append({"type": "image_url", "image_url": {"url": logo_data}})
                for tmpl_url in sample_template_urls:
                    tmpl_data = await _fetch_as_data_url(tmpl_url)
                    if tmpl_data:
                        user_message_content.append({"type": "image_url", "image_url": {"url": tmpl_data}})
                # If none of the images could be fetched, fall back to plain text
                if len(user_message_content) == 1:
                    user_message_content = user_prompt
            else:
                user_message_content = user_prompt

            loop = asyncio.get_running_loop()
            response = await loop.run_in_executor(
                None,
                lambda: ai_client.chat.completions.create(
                    model=ai_models.DEEP,
                    reasoning_effort=ai_models.RICH_EFFORT,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_message_content}
                    ],
                    # Covers the hidden reasoning too; the brief itself is ~300 words.
                    max_completion_tokens=4000,
                    temperature=0.85
                )
            )
            brief = response.choices[0].message.content.strip()

            # Strip hex color codes — image models render them as literal text in the image.
            import re as _re_hex
            brief_no_hex = _re_hex.sub(r'#[0-9A-Fa-f]{3,6}\b', '', brief)
            brief_no_hex = _re_hex.sub(r'  +', ' ', brief_no_hex).strip()

            # Extract only the FINAL_PROMPT section to send to the image model.
            # GPT reasons through the structure but only the flowing prose prompt
            # gets sent to Imagen — it performs dramatically better this way.
            final_prompt_match = _re_hex.search(
                r'FINAL_PROMPT:\s*(.*?)(?:\n\n[A-Z_]+:|$)',
                brief_no_hex,
                _re_hex.DOTALL
            )
            if final_prompt_match:
                brief_clean = final_prompt_match.group(1).strip()
            else:
                # Fallback: try a more lenient extraction (everything after FINAL_PROMPT:)
                if 'FINAL_PROMPT:' in brief_no_hex:
                    brief_clean = brief_no_hex.split('FINAL_PROMPT:', 1)[1].strip()
                else:
                    brief_clean = brief_no_hex

            chosen_type = 'UNKNOWN'
            type_match = _re_hex.search(r'TYPE:\s*(\w+)', brief_no_hex)
            if type_match:
                chosen_type = type_match.group(1).strip()

            # Diagnostic: show which brand fields were available for this generation
            field_status = {
                "brand_name": bool(brand_name),
                "tagline": bool(tagline),
                "business_desc": bool(business_description_raw),
                "products": bool(key_products_str),
                "colors": bool(brand_colors_str),
                "voice": bool(brand_voice),
                "voice_sample": bool(voice_sample),
                "audience": bool(target_audience),
                "age_range": bool(audience_age_range),
                "goal": bool(primary_goal),
                "region": bool(region),
                "pillars": bool(themes_str),
                "formats": bool(preferred_formats),
                "cta": bool(cta_styles),
                "key_dates": bool(key_dates),
                "website": bool(website),
                "guardrails": bool(guardrails_str),
                "logo": bool(logo_url),
                "templates": len(sample_template_urls),
            }
            filled = [k for k, v in field_status.items() if v and k != "templates"]
            missing = [k for k, v in field_status.items() if not v and k != "templates"]
            tmpl_count = field_status["templates"]

            vision_refs = []
            if reference_image:
                vision_refs.append("user reference image")
            if logo_url:
                vision_refs.append("logo")
            if tmpl_count:
                vision_refs.append(f"{tmpl_count} template(s)")
            vision_ref_note = f" | vision refs: {', '.join(vision_refs)}" if vision_refs else ""

            # Extract TEXT_LEVEL to know what text is overlaid on the image
            text_level = 'NONE'
            text_level_match = _re_hex.search(r'TEXT_LEVEL:\s*([A-Z_]+)', brief_no_hex)
            if text_level_match:
                text_level = text_level_match.group(1).strip()

            # Extract the actual text from the FINAL_PROMPT for prefilling
            image_text_overlay = None
            if text_level not in ('NONE', 'N/A'):
                # Try to extract quoted text from the prompt (headline, stat, etc.)
                text_patterns = [
                    r'"([^"]{4,100})"',  # Text in quotes
                    r'text reads[:\s]+"([^"]+)"',  # "text reads: ..."
                    r'headline[:\s]+"([^"]+)"',  # "headline: ..."
                    r'stat[:\s]+"([^"]+)"',  # "stat: ..."
                ]
                for pattern in text_patterns:
                    text_match = _re_hex.search(pattern, brief_clean, _re_hex.IGNORECASE)
                    if text_match:
                        image_text_overlay = text_match.group(1).strip()
                        break

            print(f"\n{'━'*60}")
            print(f"🎨 IMAGEN PROMPT — {platform.upper()} | type: {chosen_type} | text: {text_level}{vision_ref_note}")
            print(f"   ✅ fields used ({len(filled)}): {', '.join(filled)}")
            if missing:
                print(f"   ⚠️  fields missing ({len(missing)}): {', '.join(missing)}")
            print(f"   📝 prompt length: {len(brief_clean)} chars")
            if image_text_overlay:
                print(f"   📝 text overlay: {image_text_overlay}")
            print(f"{'━'*60}")
            print(brief_clean)
            print(f"{'━'*60}\n")

            return {
                "prompt": brief_clean,
                "image_type": chosen_type,
                "text_level": text_level,
                "text_overlay": image_text_overlay
            }

        except Exception as e:
            print(f"⚠️ Image brief generation failed, using static prompt: {e}")
            return None
    
    # Best-performing default image type per platform
    PLATFORM_DEFAULT_TYPE = {
        "instagram": "post_portrait",   # 4:5 — highest organic reach on Instagram
        "linkedin":  "post_image",      # 1.91:1 — LinkedIn standard
        "twitter":   "post_image",      # 16:9 — Twitter/X standard
        "facebook":  "post_portrait",    # 4:5 — matches Instagram for consistent cross-posting
    }

    @staticmethod
    def _get_platform_image_specs(platform: str, image_type: str = "post_image") -> Dict[str, Any]:
        """Get optimal image specifications for platform, using best-performing defaults."""
        platform_specs = ImageContentService.IMAGE_SPECS.get(platform, {})

        # Use platform-specific best default if caller didn't specify
        if image_type == "post_image":
            preferred = ImageContentService.PLATFORM_DEFAULT_TYPE.get(platform, "post_image")
        else:
            preferred = image_type

        if preferred in platform_specs:
            return platform_specs[preferred]
        elif "post_image" in platform_specs:
            return platform_specs["post_image"]
        elif platform_specs:
            return list(platform_specs.values())[0]
        else:
            return {"width": 1200, "height": 630, "format": "landscape"}
    
    @staticmethod
    def _create_image_prompt(
        content: str,
        seed_content: str,
        platform: str,
        brand_context: Optional[Dict[str, Any]] = None,
        specs: Dict[str, Any] = None
    ) -> str:
        """
        Fallback static prompt. Rotates between image types based on a hash of
        the content so the same post doesn't always produce the same style.
        """
        import hashlib
        industry = brand_context.get('industry', 'business') if brand_context else 'business'
        aspect = specs.get('format', 'landscape') if specs else 'landscape'

        # Extract brand fields (static fallback)
        import re as _re_hex_fb
        bc = brand_context or {}
        colors    = bc.get('brand_colors') or []
        color_list = ', '.join(str(c) for c in colors[:3]) if colors else ''
        # Strip hex codes — image models render them as literal text
        color_list = _re_hex_fb.sub(r'#[0-9A-Fa-f]{3,6}\b', '', color_list).strip().strip(',')
        audience   = bc.get('target_audience', '')
        region_fb  = bc.get('region', '')
        products   = bc.get('key_products_services') or []
        brand_name = bc.get('brand_name', '')
        brand_voice = bc.get('brand_voice', '')
        tagline_fb  = bc.get('tagline', '')
        primary_goal_fb = bc.get('primary_goal', '')
        logo_url   = bc.get('logo_url')

        color_note = (
            f"Brand colors ({color_list}) must appear in the dominant palette. "
            if color_list else ""
        )
        logo_note = (
            "The brand logo's visual identity (shapes, colors, style) should inform the overall aesthetic. "
            if logo_url else ""
        )
        audience_note   = f"Audience: {audience[:120]}. " if audience else ""
        region_note     = f"Regional setting: {region_fb}. " if region_fb else ""
        product_note    = f"Show {products[0]} prominently. " if products else ""
        tagline_note    = f'Aspirational feeling: "{tagline_fb}". ' if tagline_fb else ""
        goal_note       = f"Brand goal: {primary_goal_fb}. " if primary_goal_fb else ""
        voice_note      = f"Mood and energy should feel: {brand_voice}. " if brand_voice else ""

        # Pick image type by rotating deterministically on content hash
        content_hash = int(hashlib.md5(content[:100].encode()).hexdigest(), 16)
        image_types = ['photo', 'poster', 'stat_card', 'brand_illustration']
        image_type = image_types[content_hash % len(image_types)]

        scene = ImageContentService._extract_visual_concepts(content, seed_content)

        if image_type == 'poster':
            brand_ref = f"{brand_name}" if brand_name else industry
            return (
                f"COLOR_PALETTE: {color_list if color_list else 'deep navy, warm amber, white'} — "
                f"these colors are the dominant palette, filling backgrounds and accents. "
                f"BACKGROUND: Bold flat graphic poster for {brand_ref}. "
                f"Strong geometric shapes and color blocks in the brand palette fill the frame. "
                f"FOCAL_ELEMENT: A single powerful visual — a Nigerian professional in action, "
                f"or a stylised icon representing {industry} — placed in the upper two-thirds. "
                f"{product_note}"
                f"LAYOUT: {aspect} format, bold asymmetric layout, strong visual hierarchy, "
                f"clear negative space in the lower third. "
                f"{voice_note}"
                f"No watermarks, no logos, no text overlays. Professional quality, publishable brand asset."
            )

        if image_type == 'stat_card':
            brand_ref = f"{brand_name}" if brand_name else industry
            return (
                f"COLOR_PALETTE: {color_list if color_list else 'bold single brand color with white accents'} — "
                f"dominant background and accent colors. "
                f"BACKGROUND: Clean minimal flat design card for {brand_ref}. "
                f"{color_list if color_list else 'Deep brand color'} solid or subtle gradient background. "
                f"FOCAL_ELEMENT: Abstract geometric shapes or minimal icons representing {industry}. "
                f"ACCENT_ELEMENTS: Thin geometric lines or minimal icons in a lighter shade of "
                f"brand color, subtle texture or grid in background for depth. "
                f"QUALITY: Flat design only, pixel-perfect, publishable brand asset. "
                f"No watermarks, no logos, no text overlays, not photographic."
            )

        if image_type == 'brand_illustration':
            return (
                f"STYLE: Modern flat illustration with semi-realistic shading. Nigerian cultural context. "
                f"{color_note}{logo_note}"
                f"SCENE: {scene.split('.')[0]} — illustrated in a clean flat design style. "
                f"Lagos or Abuja environment, recognisable architectural details simplified into illustration. "
                f"COLOR_PALETTE: {color_list if color_list else 'warm brand colors with neutral backgrounds'}. "
                f"All colors drawn from the brand palette. "
                f"CHARACTERS: Confident Nigerian {industry} professional with dark skin tones, "
                f"natural hair, {industry}-appropriate attire. {audience_note}{region_note}"
                f"Warm authentic expression, caught mid-action. {tagline_note}{goal_note}{voice_note}"
                f"CONSTRAINTS: no readable text, no watermarks, no logos, "
                f"illustrated style only, not photographic."
            )

        # Default: PHOTO
        camera_light = {
            "linkedin": "Sony A7R V, 85mm f/1.4 at f/2.0, soft north-facing window light",
            "instagram": "Sony A7R V, 35mm f/1.8 at f/2.2, warm afternoon light through open terrace",
            "facebook": "Nikon Z9, 50mm f/1.4 at f/2.0, warm late-afternoon outdoor light",
            "twitter": "Canon EOS R5, 35mm f/2 at f/2.8, high-contrast overcast outdoor daylight",
        }.get(platform, "Sony A7R V, 50mm f/1.8, natural window light")

        composition = {
            "landscape": "wide shot, subject at left third, foreground element creating depth",
            "square": "centred composition, subject fills 60% of frame",
            "portrait": "vertical frame, subject in lower two-thirds, environment above",
            "story": "full-frame vertical, subject centred",
            "banner": "panoramic wide shot, sweeping left-to-right flow",
        }.get(aspect, "rule of thirds, foreground depth")

        colour = {
            "linkedin": "clean natural colour, lifted shadows, neutral white balance",
            "instagram": "warm natural tones, slightly muted highlights, authentic warmth",
            "facebook": "warm saturated natural colour, honest documentary look",
            "twitter": "high-contrast natural colour, photojournalism accuracy",
        }.get(platform, "warm natural tones, documentary finish")

        brand_color_note = (
            f"Incorporate brand colors ({color_list}) in clothing or environmental accents. "
            if color_list else ""
        )

        location = f"{region_fb} business district" if region_fb else "Lagos business district, Victoria Island or Lekki Phase 1"
        return (
            f"{color_note}"
            f"SCENE: {scene}, {location}. "
            f"SUBJECT: a confident Nigerian {industry} professional with warm dark-brown skin, "
            f"natural hair, actively engaged mid-action — candid documentary style, never posing. "
            f"Skin: natural texture, visible pores, subtle forehead sheen, no heavy retouching. "
            f"{audience_note}{product_note}{region_note}"
            f"CAMERA: {camera_light}. Composition: {composition}. "
            f"Subject tack sharp, background softly blurred (shallow depth of field). "
            f"COLOUR: {colour}. Lifted shadows, no heavy LUT or Instagram filter. "
            f"{brand_color_note}{logo_note}{tagline_note}{goal_note}{voice_note}"
            f"QUALITY: editorial-grade, publishable in a premium African business magazine. "
            f"CONSTRAINTS: no text overlays, no watermarks, no logos, "
            f"not stock-photo stiffness, not illustrated, not CGI render, not cinematic."
        )
    
    @staticmethod
    def _extract_visual_concepts(content: str, seed_content: str) -> str:
        """
        Map content keywords to concrete photographic scene descriptions.
        Returns up to two matched scenes joined naturally for richer prompts.
        """
        keyword_to_scene = {
            # Finance & banking
            'loan':        'entrepreneur leans forward signing a business loan agreement at a glass desk, '
                           'documents and a MacBook Pro spread open, natural window light catching the pen',
            'fintech':     'Nigerian professional in a crisp white shirt taps a payment confirmation '
                           'on a smartphone, Lagos Victoria Island skyline softly blurred behind',
            'banking':     'bank relationship manager and client review documents together at a sleek '
                           'marble desk, warm late-afternoon office light',
            'invest':      'investor and founder shake hands across a glass boardroom table, '
                           'city skyline and golden hour light streaming through floor-to-ceiling windows',
            'funding':     'startup founder presents growth charts on a large screen to seated investors '
                           'in a glass-walled Lekki conference room',
            'payment':     'close-up of hands exchanging a business card at a Lagos networking event, '
                           'shallow depth of field, warm ambient lighting',
            # Business operations
            'sme':         'small business owner stands proudly in front of a well-organised boutique '
                           'shopfront in Lagos Island, bright midday light on colourful merchandise',
            'business':    'two Nigerian professionals in tailored agbada and blazer discuss strategy '
                           'over espresso at a minimalist Ikoyi cafe, midday soft diffused light',
            'scale':       'diverse team celebrates around a monitor showing upward growth metrics, '
                           'modern open-plan Victoria Island office, afternoon window light',
            'growth':      'confident female executive reviews a laptop showing upward trend data '
                           'in a sunlit corner office, thoughtful expression, shallow depth of field',
            'product':     'marketing team reviews product mockups pinned to a large frosted glass wall, '
                           'creative studio space, cool overhead track lighting',
            'launch':      'team watches a live product launch countdown on multiple screens '
                           'in a darkened Lagos tech hub, faces lit by monitor glow, excited expressions',
            'team':        'diverse Nigerian team collaborates at a long oak conference table, '
                           'laptops open, animated discussion, warm afternoon side-light',
            'customer':    'smiling customer service agent in branded uniform assists a client '
                           'at a bright modern reception desk, open atrium background',
            # Tech & digital
            'digital':     'developer in a hoodie codes on dual ultrawide monitors in a sleek tech office, '
                           'ambient cyan LED bias lighting, shallow depth of field on the screen',
            'tech':        'young Nigerian engineer presents a prototype circuit board to colleagues '
                           'in a Yaba tech hub, overhead industrial lighting, candid moment',
            'app':         'product manager and designer review a mobile app wireframe on an iPad '
                           'at a standing desk, bright co-working space, cool diffused light',
            'social media':'content creator photographs a flat-lay arrangement on a marble surface, '
                           'ring light reflected in sunglasses, Lekki apartment with open terrace',
            # Marketing & brand
            'marketing':   'creative director reviews campaign mood board pinned to a white wall, '
                           'marker in hand, natural window light casting soft shadows',
            'brand':       'brand strategist and client discuss logo options spread on a clean desk, '
                           'branding studio environment, warm incandescent accent lights',
            'content':     'videographer films a talking-head interview in a well-lit Lagos studio, '
                           'soft box lighting, bokeh background of bookshelves',
            # Entrepreneurship & leadership
            'entrepreneur':'determined Nigerian entrepreneur stands at a floor-to-ceiling window '
                           'overlooking the Lagos skyline, arms crossed, confident gaze, golden hour light',
            'leader':      'executive addresses a small team in a modern glass office, '
                           'whiteboard with strategy diagrams, natural afternoon light from the side',
            'startup':     'startup founders brainstorm with sticky notes on a glass wall, '
                           'Yaba co-working space, overhead warm pendant lights',
            'success':     'Nigerian businesswoman receives applause after a conference presentation, '
                           'large screen with her slides visible, warm stage spotlights',
            # Location-specific
            'lagos':       'aerial-perspective street view of Victoria Island at golden hour, '
                           'modern glass towers reflecting warm amber light, light traffic below',
            'abuja':       'professionals walk across the gleaming plaza of a modern Maitama office complex, '
                           'harsh midday Nigerian sun casting sharp shadows',
        }

        text_lower = (content + " " + seed_content).lower()
        matched = []
        for keyword, scene in keyword_to_scene.items():
            if keyword in text_lower:
                matched.append(scene)
            if len(matched) >= 2:
                break

        if len(matched) == 2:
            return f"{matched[0]}. In the background, {matched[1].split(',')[0].lower()}"
        if matched:
            return matched[0]
        return (
            'Nigerian business professional in a fitted navy blazer reviews documents '
            'at a standing desk in a sunlit modern Lagos office, Victoria Island towers '
            'visible through floor-to-ceiling windows, warm afternoon side-light'
        )
    
    # A logo the same colour as the picture behind it disappears (a pink logo on a pink background). The
    # picture is what changes: image_engine tells Seedream the logo's colour and has it draw the picture
    # again when the logo wouldn't show. Nothing (no box, plate, patch or glow) is ever drawn behind the logo.
    LOGO_MIN_CONTRAST = 1.8
    LOGO_LOST_SHARE = 0.3           # this much of the logo's main colour melting into the picture is too much

    @staticmethod
    def _luminance(rgb) -> float:
        def ch(c):
            c = c / 255.0
            return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
        r, g, b = rgb
        return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)

    @staticmethod
    def _contrast(a, b) -> float:
        la, lb = ImageContentService._luminance(a), ImageContentService._luminance(b)
        hi, lo = max(la, lb), min(la, lb)
        return (hi + 0.05) / (lo + 0.05)

    @staticmethod
    def logo_contrast(base_img: Any, logo_img: Any, x: int, y: int) -> float:
        """How well the logo (RGBA, already sized) stands out from the picture under it at (x, y): the
        contrast ratio between the logo's typical colour and the background's (1 = invisible, 21 = black
        on white). Colourful logos are judged by their most common colour, against the background behind
        each part of it, so a logo lying half on its own colour counts as badly as the half that is lost."""
        import numpy as np
        logo = np.asarray(logo_img.convert("RGBA"), dtype=np.float32)
        under = np.asarray(base_img.convert("RGB").crop((x, y, x + logo_img.width, y + logo_img.height)),
                           dtype=np.float32)
        if under.shape[:2] != logo.shape[:2]:
            return 21.0
        solid = logo[..., 3] > 128
        # A logo on its own coloured card shows on anything.
        if solid.sum() < 10 or solid.mean() > 0.97:
            return 21.0
        logo_rgb = np.median(logo[..., :3][solid], axis=0)
        main = solid & (np.abs(logo[..., :3] - logo_rgb).max(axis=2) < 40)
        behind = under[main if main.sum() >= 10 else solid] / 255.0

        def light(c):
            c = np.where(c <= 0.03928, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
            return c @ np.array([0.2126, 0.7152, 0.0722])

        ours, theirs = float(light(logo_rgb / 255.0)), light(behind)
        ratios = (np.maximum(ours, theirs) + 0.05) / (np.minimum(ours, theirs) + 0.05)
        return float(np.quantile(ratios, ImageContentService.LOGO_LOST_SHARE))

    @staticmethod
    def without_white_card(logo_img: Any) -> Any:
        """The logo without the white card it was saved on (a JPG, or a PNG with no see-through part), so it
        never lands on a post as a white box. Only plain white all round the edge is taken off: a logo on a
        coloured card is the brand's design, and so is white inside a solid badge. Anything else, or a logo
        that would be left with nothing, comes back unchanged."""
        try:
            import cv2
            import numpy as np
            from PIL import Image
            a = np.array(logo_img.convert("RGBA"))
            if min(a.shape[:2]) < 8 or (a[..., 3] < 250).mean() > 0.01:
                return logo_img
            rgb = a[..., :3].astype(np.float32)
            low = rgb.min(axis=2)
            edge = np.concatenate([low[0], low[-1], low[:, 0], low[:, -1]])
            if (edge >= 244).mean() < 0.98:
                return logo_img
            ink = (low < 225).astype(np.uint8)
            if ink.mean() < 0.005:
                return logo_img
            # How see-through each pixel is, and its colour with the white taken back out (soft edges).
            alpha = np.clip((250.0 - low) / 110.0, 0, 1)
            colour = np.where(alpha[..., None] > 0.02,
                              (rgb - 255.0 * (1 - alpha[..., None])) / np.maximum(alpha[..., None], 0.02), rgb)
            # White inside a solid badge stays: the mark's outline, filled in, is mostly ink already.
            for outline in cv2.findContours(ink, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0]:
                x, y, w, h = cv2.boundingRect(outline)
                if w * h < 0.25 * ink.size:
                    continue
                inside = np.zeros_like(ink)
                cv2.drawContours(inside, [outline], -1, 1, cv2.FILLED)
                if ink[inside > 0].mean() > 0.6:
                    alpha = np.where(inside > 0, 1.0, alpha)
                    colour = np.where(inside[..., None] > 0, rgb, colour)
            out = np.dstack([np.clip(colour, 0, 255), alpha * 255]).round().astype(np.uint8)
            return Image.fromarray(out, "RGBA")
        except Exception as e:
            print(f"⚠️ Logo background check failed ({e}); logo used as is")
            return logo_img

    @staticmethod
    def open_logo(data: bytes) -> Any:
        """The logo file as it goes on a picture: see-through, no white card, no empty margin round it.
        Reads only the alpha channel's bounding box, so colour values hiding under fully transparent pixels
        don't count as content."""
        import io
        from PIL import Image
        logo = ImageContentService.without_white_card(Image.open(io.BytesIO(data)).convert("RGBA"))
        box = logo.getchannel("A").getbbox()
        return logo.crop(box) if box and box != (0, 0, logo.width, logo.height) else logo

    @staticmethod
    async def composite_logo_at_position(
        background_url: str, logo_url: str, x: int, y: int, width: int, height: int
    ) -> str:
        """Paste the brand logo onto an EXISTING (already-hosted) background
        image at an exact, caller-specified pixel box — the deterministic
        primitive behind manual logo reposition/resize (drag/resize in the
        UI), as opposed to overlay_logo_smart's automatic corner-picking at
        generation time. No AI call of any kind, so nothing else in the
        image can change — only the logo moves. Returns a base64-encoded
        WEBP string (no data: URL prefix), matching _overlay_logo's
        contract. Raises on a real failure (a caller-facing action should
        know reposition failed, not silently get the old image back)."""
        import base64 as _b64
        import io

        import httpx
        from PIL import Image

        async with httpx.AsyncClient(timeout=20) as client:
            bg_resp = await client.get(background_url)
            bg_resp.raise_for_status()
            logo_resp = await client.get(logo_url)
            logo_resp.raise_for_status()

        base_img = Image.open(io.BytesIO(bg_resp.content)).convert("RGBA")
        logo_img = ImageContentService.open_logo(logo_resp.content)
        logo_img = logo_img.resize((max(1, int(width)), max(1, int(height))), Image.LANCZOS)

        base_img.paste(logo_img, (int(x), int(y)), logo_img)

        buf = io.BytesIO()
        base_img.convert("RGB").save(buf, format="WEBP", quality=97, method=6)
        return _b64.b64encode(buf.getvalue()).decode()

    # TikTok's app draws its own controls over a full-screen photo post: the status bar and the
    # "Find related content" search bar across the top ~12%, the caption across the bottom ~25%,
    # and the like/comment/save column down the right side from about halfway. A logo at the
    # usual 3% edge inset sits under them on phones (seen live, Dec 2026: a top-centre logo
    # hidden under the search bar on mobile, while desktop, which draws nothing over the photo,
    # showed it). So on TikTok the logo goes in the top band, just below the search bar. The
    # generation prompt already keeps the top 20% of a 9:16 image plain (_safe_zone_margins_pct),
    # so this still lands on empty background.
    _TIKTOK_LOGO_TOP_INSET = 0.14
    _TIKTOK_TOP_FOR_BOTTOM = {
        "bottom_left": "top_left",
        "bottom_center": "top_center",
        "bottom_right": "top_right",
    }

    @staticmethod
    def _is_tiktok(platform: Optional[str]) -> bool:
        return (platform or "").strip().lower() == "tiktok"

    @staticmethod
    def logo_position_for_platform(position: Optional[str], platform: Optional[str]) -> Optional[str]:
        """The logo position to actually use on this platform. On TikTok a bottom position moves to
        the top of the same side (the caption and the button column cover the bottom); every other
        platform, and every non-bottom position, is unchanged."""
        if ImageContentService._is_tiktok(platform):
            if position in ("top_left", "top_center", "top_right", "center"):
                return position
            # bottom_* → top of the same side; anything else (None, unknown) gets the
            # bottom_right default's counterpart, as _compute_logo_badge_geometry would.
            return ImageContentService._TIKTOK_TOP_FOR_BOTTOM.get(position, "top_right")
        return position

    @staticmethod
    def brand_context_for_platform(brand_context: Optional[Dict[str, Any]], platform: Optional[str]) -> Dict[str, Any]:
        """brand_context with logo_position swapped for the platform's usable one (see
        logo_position_for_platform), so the prompt's "keep this corner plain" note and the logo
        overlay name the same corner. A copy: the caller's dict is not changed."""
        bc = brand_context or {}
        if not ImageContentService._is_tiktok(platform) or not bc.get("logo_url"):
            return bc
        position = bc.get("logo_position") or "bottom_right"
        return {**bc, "logo_position": ImageContentService.logo_position_for_platform(position, platform)}

    @staticmethod
    def _compute_logo_badge_geometry(
        bw: int, bh: int, logo_native_size: tuple, logo_size_pct: float, position: str,
        platform: Optional[str] = None,
    ) -> tuple:
        """
        Shared badge-rectangle math for _overlay_logo and clear_logo_region —
        factored out so a caller that needs to know WHERE the logo will land
        (to clear that region first, for example) computes the exact same
        rectangle _overlay_logo will paste into, rather than an approximation
        that could drift out of sync with it.

        platform="tiktok" keeps the logo clear of TikTok's on-screen controls (see
        _TIKTOK_LOGO_TOP_INSET): bottom positions move to the top, and the top inset grows to
        sit below the search bar.

        Returns (bx, by, badge_w, badge_h, target_w, target_h).
        """
        position = ImageContentService.logo_position_for_platform(position, platform)
        lw0, lh0 = logo_native_size
        target_w = max(40, int(bw * logo_size_pct))
        scale = target_w / lw0
        target_h = int(lh0 * scale)

        # Badge padding (inner: 5px each side, outer edge: 3% of width for better spacing)
        badge_pad_inner = max(5, int(bw * 0.005))
        edge_pad = max(20, int(bw * 0.03))  # Increased from 1.5% to 3% to avoid text overlap

        badge_w = target_w + badge_pad_inner * 2
        badge_h = target_h + badge_pad_inner * 2

        if position == "bottom_left":
            bx = edge_pad
            by = bh - badge_h - edge_pad
        elif position == "top_left":
            bx = edge_pad
            by = edge_pad
        elif position == "top_right":
            bx = bw - badge_w - edge_pad
            by = edge_pad
        elif position == "top_center":
            bx = (bw - badge_w) // 2
            by = edge_pad
        elif position == "bottom_center":
            bx = (bw - badge_w) // 2
            by = bh - badge_h - edge_pad
        elif position == "center":
            bx = (bw - badge_w) // 2
            by = (bh - badge_h) // 2
        else:  # bottom_right (default)
            bx = bw - badge_w - edge_pad
            by = bh - badge_h - edge_pad

        if ImageContentService._is_tiktok(platform) and position.startswith("top"):
            by = max(by, int(bh * ImageContentService._TIKTOK_LOGO_TOP_INSET))

        return bx, by, badge_w, badge_h, target_w, target_h

    @staticmethod
    def _overlay_logo(
        b64: str, logo_url: str, position: str = "bottom_right", logo_size: str = "small",
        return_geometry: bool = False, platform: Optional[str] = None,
    ):
        """
        Download the brand logo and composite it onto the generated image using Pillow.
        Logo is resized based on logo_size preference and placed at the specified corner.
        Falls back to the original image if anything fails.

        return_geometry (opt-in, default False so every existing caller is
        unaffected): also returns the exact pixel box the logo was pasted
        into — {x, y, width, height} — so a caller that needs to know WHERE
        it landed (e.g. to let a user later drag/resize it against the
        saved pre-logo background) doesn't have to re-derive it separately
        and risk drifting out of sync with the actual paste.

        platform: the post's platform. On TikTok the logo is kept clear of the app's on-screen
        controls (see _TIKTOK_LOGO_TOP_INSET)."""
        import base64 as _b64
        import io
        import requests as _req
        from PIL import Image, ImageFilter

        try:
            # Decode generated image
            img_bytes = _b64.b64decode(b64)
            base_img = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
            bw, bh = base_img.size

            # Download logo
            resp = _req.get(logo_url, timeout=10)
            resp.raise_for_status()
            # Crop out any transparent padding baked into the logo file itself
            # before sizing it — a logo exported with extra breathing room
            # around the actual mark (common from Canva/Figma-style exports)
            # otherwise makes "large" still look small, since the size
            # percentage below is computed against the file's full canvas,
            # not the visible content inside it. Reading only the alpha
            # channel's bounding box (not all RGBA bands) avoids being thrown
            # off by non-zero RGB values hiding under fully transparent
            # pixels, which a plain getbbox() on the whole image would catch.
            # A white card the logo was saved on goes too (see without_white_card).
            logo_img = ImageContentService.open_logo(resp.content)

            # Resize logo based on user preference or keep default at 8%
            # User can set logo_size: "small" (8%), "medium" (12%), "large" (16%)
            logo_size_map = {"small": 0.08, "medium": 0.12, "large": 0.16}
            logo_size_pct = logo_size_map.get(logo_size, 0.08)  # Fallback to 8%

            position = ImageContentService.logo_position_for_platform(position, platform)
            bx, by, badge_w, badge_h, target_w, target_h = ImageContentService._compute_logo_badge_geometry(
                bw, bh, logo_img.size, logo_size_pct, position, platform=platform
            )
            logo_img = logo_img.resize((target_w, target_h), Image.LANCZOS)
            lw, lh = logo_img.size

            badge_pad_inner = max(5, int(bw * 0.005))

            # Paste logo directly on image (no shadow, no badge background)
            logo_x = bx + badge_pad_inner
            logo_y = by + badge_pad_inner
            base_img.paste(logo_img, (logo_x, logo_y), logo_img)

            buf = io.BytesIO()
            base_img.convert("RGB").save(buf, format="WEBP", quality=97, method=6)
            result_b64 = _b64.b64encode(buf.getvalue()).decode()
            print(f"✅ Logo composited at {position} with badge ({lw}×{lh}px on {bw}×{bh}px image)")
            if return_geometry:
                return result_b64, {"x": logo_x, "y": logo_y, "width": lw, "height": lh}
            return result_b64

        except Exception as e:
            print(f"⚠️ Logo overlay failed: {e}, returning original image")
            if return_geometry:
                return b64, None
            return b64

    @staticmethod
    def clear_logo_region(
        image: "Image.Image", logo_url: str, position: str = "bottom_right", logo_size: str = "small",
        box: Optional[Dict[str, Any]] = None,
    ) -> "Image.Image":
        """
        Inpaint away whatever currently occupies the logo's badge rectangle —
        e.g. a logo already baked into this image's pixels from a prior
        generation pass — BEFORE handing the image to an AI edit model.

        Without this, images.edit() receives the old logo as real image
        content to preserve or redraw, which is how an edit could distort or
        duplicate it: the deterministic _overlay_logo() re-paste that runs
        after the edit pastes cleanly on top of whatever the edit model left
        in that corner, not onto a blank one. Clearing the region first means
        there's nothing left for the edit model to preserve or hallucinate
        from there.

        Uses the exact same badge geometry as _overlay_logo so the cleared
        region lines up precisely with where the fresh logo will land after.
        box: the logo's saved pixel box ({x, y, width, height}, as _overlay_logo's
        return_geometry gives it), when the draft has one. It wins over the position math: the
        logo may sit where today's geometry wouldn't put it (moved by hand, or placed for
        TikTok below the search bar).

        Falls back to returning the image unchanged on any failure.
        """
        import io
        import numpy as np
        import cv2
        import requests as _req
        from PIL import Image

        try:
            bw, bh = image.size
            if box and all(isinstance(box.get(k), (int, float)) for k in ("x", "y", "width", "height")):
                bx, by, badge_w, badge_h = int(box["x"]), int(box["y"]), int(box["width"]), int(box["height"])
            else:
                resp = _req.get(logo_url, timeout=10)
                resp.raise_for_status()
                logo_img = Image.open(io.BytesIO(resp.content)).convert("RGBA")

                logo_size_map = {"small": 0.08, "medium": 0.12, "large": 0.16}
                logo_size_pct = logo_size_map.get(logo_size, 0.08)

                bx, by, badge_w, badge_h, _, _ = ImageContentService._compute_logo_badge_geometry(
                    bw, bh, logo_img.size, logo_size_pct, position
                )

            # Pad the mask a little beyond the exact badge rect so the
            # inpaint blends the edge instead of leaving a hard-edged
            # rectangular remnant of the old badge.
            mp = max(4, int(bw * 0.01))
            x1, y1 = max(0, bx - mp), max(0, by - mp)
            x2, y2 = min(bw, bx + badge_w + mp), min(bh, by + badge_h + mp)

            np_img = np.array(image.convert("RGB"))
            mask = np.zeros((bh, bw), dtype=np.uint8)
            mask[y1:y2, x1:x2] = 255

            bgr = cv2.cvtColor(np_img, cv2.COLOR_RGB2BGR)
            inpainted = cv2.inpaint(bgr, mask, 3, cv2.INPAINT_TELEA)
            result_rgb = cv2.cvtColor(inpainted, cv2.COLOR_BGR2RGB)

            result = Image.fromarray(result_rgb)
            return result.convert("RGBA") if image.mode == "RGBA" else result

        except Exception as e:
            print(f"⚠️ Logo region clear failed: {e}, leaving image unchanged")
            return image

    @staticmethod
    async def overlay_logo_smart(
        b64: str, logo_url: str, logo_size: str = "small", preferred_position: Optional[str] = None,
        return_placement: bool = False, platform: Optional[str] = None,
    ):
        """
        Composite the logo using the same CV-busyness-ranking + AI conflict
        check already proven out for user-uploaded posts (see
        complete_social_manager.py's manual logo-overlay flow), instead of
        blindly pasting at a fixed corner regardless of what the AI actually
        rendered there. This is what AI-GENERATED image paths should call —
        a hardcoded corner has no way to know the model happened to place the
        headline exactly where the badge is about to land.

        preferred_position, if given (e.g. an explicit brand_context
        setting), is tried FIRST; it's only passed over if it actually
        conflicts with something, so an explicit user preference still wins
        whenever it isn't the source of the problem.

        return_placement (opt-in, default False so every existing caller is
        unaffected): also returns (chosen_position, geometry) — the corner
        that actually won and its exact pixel box — for a caller that wants
        to let a user later drag/resize the logo against the saved
        pre-logo background.

        platform: the post's platform; on TikTok only positions clear of the app's on-screen
        controls are tried (see rank_overlay_positions_cv)."""
        import asyncio
        import base64 as _b64

        loop = asyncio.get_running_loop()
        image_bytes = _b64.b64decode(b64)

        ranked = await loop.run_in_executor(
            None, lambda: ImageContentService.rank_overlay_positions_cv(image_bytes, platform=platform)
        )
        if preferred_position:
            preferred_position = ImageContentService.logo_position_for_platform(preferred_position, platform)
            candidates = [preferred_position] + [p for p in ranked if p != preferred_position]
        else:
            candidates = ranked

        result_b64 = None
        chosen_geometry = None
        chosen_position = candidates[0] if candidates else "bottom_right"
        for attempt_position in candidates[:3]:
            attempt_b64, attempt_geometry = await loop.run_in_executor(
                None,
                lambda p=attempt_position: ImageContentService._overlay_logo(
                    b64, logo_url, p, logo_size, return_geometry=True, platform=platform
                ),
            )
            conflict = await ImageContentService.composited_overlay_has_conflict(
                f"data:image/webp;base64,{attempt_b64}", attempt_position
            )
            chosen_position = attempt_position
            result_b64 = attempt_b64
            chosen_geometry = attempt_geometry
            if not conflict:
                break
        print(f"✅ Smart logo overlay resolved at: {chosen_position}")
        if return_placement:
            return result_b64, chosen_position, chosen_geometry
        return result_b64

    @staticmethod
    def rank_overlay_positions_cv(
        image_bytes: bytes, region_pct: float = 0.22, platform: Optional[str] = None
    ) -> List[str]:
        """
        Deterministically rank candidate logo corners by how visually "busy"
        each region actually is, using plain pixel analysis — no AI guessing.

        Text, faces, and graphics all produce measurably higher edge density
        than flat background or sky, so scoring each corner's edge variance
        (a standard OpenCV blur/detail metric) and picking the lowest is a
        far more reliable signal than asking a vision model "which corner
        looks empty?" — this is what actually fixed unreliable placement,
        the earlier vision-only ranking never had real pixel data to go on.

        platform="tiktok" ranks only the top positions, measured from where the logo will
        actually sit (below the search bar, _TIKTOK_LOGO_TOP_INSET): the bottom ones are covered
        by TikTok's caption and buttons, and the plain strip under the search bar always looked
        emptiest, which is how a logo ended up hidden there.

        Returns positions ordered least-busy (safest) to most-busy (worst).
        """
        import cv2
        import numpy as np
        from PIL import Image
        import io as _io

        tiktok = ImageContentService._is_tiktok(platform)
        try:
            img = Image.open(_io.BytesIO(image_bytes)).convert("L")  # grayscale
            w, h = img.size
            rw = max(1, int(w * region_pct))
            rh = max(1, int(h * region_pct))
            ty = int(h * ImageContentService._TIKTOK_LOGO_TOP_INSET) if tiktok else 0

            regions = {
                "top_left": (0, ty, rw, ty + rh),
                "top_right": (w - rw, ty, w, ty + rh),
                "top_center": ((w - rw) // 2, ty, (w - rw) // 2 + rw, ty + rh),
            }
            if not tiktok:
                regions.update({
                    "bottom_left": (0, h - rh, rw, h),
                    "bottom_right": (w - rw, h - rh, w, h),
                    "bottom_center": ((w - rw) // 2, h - rh, (w - rw) // 2 + rw, h),
                })

            np_img = np.array(img)
            scores = {}
            for pos, (x1, y1, x2, y2) in regions.items():
                crop = np_img[y1:y2, x1:x2]
                scores[pos] = float(cv2.Laplacian(crop, cv2.CV_64F).var()) if crop.size else float("inf")

            ranked = sorted(scores.keys(), key=lambda p: scores[p])
            print(f"📐 Logo corner busyness (lower=emptier): {[(p, round(scores[p], 1)) for p in ranked]}")
            return ranked

        except Exception as e:
            print(f"⚠️ CV-based position ranking failed: {e}, using fixed fallback order")
            if tiktok:
                return ["top_right", "top_left", "top_center"]
            return ["bottom_right", "bottom_left", "top_right", "top_left", "bottom_center", "top_center"]

    @staticmethod
    async def rank_overlay_positions(image_url: str) -> List[str]:
        """
        Determine a ranked list of candidate corners (best to worst) for placing
        a logo/badge overlay on a user-uploaded image.

        Forces the model to look at each candidate region individually before
        picking, rather than a single open-ended guess — this is meaningfully
        more reliable for small vision models than "just tell me the best one."
        Falls back to a fixed safe order if the model call or parsing fails.

        NOTE: superseded by rank_overlay_positions_cv() for the primary ranking
        signal (see that docstring) — kept here in case a text-based fallback
        or secondary signal is useful later.
        """
        from app.services.AIService import AIService
        import json as _json

        valid_positions = ["top_left", "top_right", "top_center", "bottom_left", "bottom_right", "bottom_center"]
        fallback_order = ["bottom_right", "bottom_left", "top_right", "top_left", "bottom_center", "top_center"]

        prompt = """You are choosing where to place a small brand logo badge on this image, so it never
covers anything important.

For EACH of these six regions, briefly note what is actually there — text, a face, a focal
subject, or just empty/background:
- top_left
- top_right
- top_center
- bottom_left
- bottom_right
- bottom_center

Then rank all six from BEST (emptiest, least important content, furthest from any text or
faces) to WORST (most likely to cover something important).

Return JSON only, no markdown, no explanations outside the JSON:
{
  "regions": {"top_left": "...", "top_right": "...", "top_center": "...", "bottom_left": "...", "bottom_right": "...", "bottom_center": "..."},
  "ranking": ["best_position", "...", "...", "...", "...", "worst_position"]
}"""

        try:
            request = AIService.build_ai_model(
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                }],
                model=ai_models.SMALL,
                temperature=0,
                max_tokens=500,
            )
            response = await AIService.chat_completion(request)
            if isinstance(response, dict) and "error" in response:
                raise Exception(response["error"])

            raw = response.choices[0].message.content.strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]

            parsed = _json.loads(raw)
            ranking = [p for p in parsed.get("ranking", []) if p in valid_positions]
            # Append any missing positions at the end so we always have all 6 as a fallback chain
            ranking += [p for p in fallback_order if p not in ranking]
            print(f"🎯 Logo position ranking: {ranking}")
            return ranking

        except Exception as e:
            print(f"⚠️ Logo position ranking failed: {e}, using fixed fallback order")
            return fallback_order

    @staticmethod
    async def composited_overlay_has_conflict(composited_data_url: str, position: str) -> bool:
        """
        Post-placement sanity check: look at the FINAL composited image and ask
        whether the logo actually landed on top of text, a face, or another
        important element. Returns True if there's a conflict (caller should
        try the next-ranked position), False if it looks clean.

        Fails safe (returns False = "accept it") on any error — a broken
        quality-check call must never block the post from going out.
        """
        from app.services.AIService import AIService

        position_label = position.replace("_", "-")
        prompt = f"""A small brand logo badge was just placed in the {position_label} corner of this image.

Look specifically at that corner. Does the logo visibly overlap, cover, or cut off any text,
a face, or another important visual element?

Answer with exactly one word: "yes" or "no"."""

        try:
            request = AIService.build_ai_model(
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": composited_data_url}},
                    ],
                }],
                model=ai_models.SMALL,
                temperature=0,
                max_tokens=10,
            )
            response = await AIService.chat_completion(request)
            if isinstance(response, dict) and "error" in response:
                raise Exception(response["error"])

            answer = response.choices[0].message.content.strip().lower()
            has_conflict = answer.startswith("yes")
            print(f"🔍 Overlay conflict check at {position}: {'CONFLICT' if has_conflict else 'clean'}")
            return has_conflict

        except Exception as e:
            print(f"⚠️ Overlay conflict check failed: {e}, accepting placement as-is")
            return False

    @staticmethod
    def _map_to_gemini_aspect(size: str) -> str:
        """Map platform dimensions to Nano Banana 2 (Imagen) supported aspect ratios."""
        try:
            width, height = map(int, size.split("x"))
            ratio = width / height
            if ratio >= 1.6:
                return "16:9"
            elif ratio >= 1.3:
                return "4:3"
            elif ratio <= 0.65:
                return "9:16"
            elif ratio <= 0.85:
                return "3:4"
            else:
                return "1:1"
        except (ValueError, AttributeError):
            return "1:1"

    # Fraction of a top+bottom crop taken off the TOP edge (the rest comes off
    # the bottom). Headlines are the content this bug class actually reports
    # clipped — they sit near the top per the safe-zone prompt rule above —
    # while the bottom (CTA) is comparatively more disposable and hasn't been
    # reported clipped. A plain center-crop (0.5) gives the top the same odds
    # of being clipped as the bottom despite that asymmetry; this biases the
    # mechanical crop toward protecting the top instead, independent of
    # whether the model actually honoured the prompt's margin instruction.
    # _safe_zone_margins_pct's top/bottom split must stay driven by this same
    # constant, or the margin the model is told to leave stops matching what
    # the crop actually removes.
    _TOP_CROP_BIAS = 0.2

    @staticmethod
    def _opaque_b64(b64: str) -> str:
        """A model image with see-through areas, laid on white. Dropping its transparency instead (what
        convert("RGB") does) shows the leftover colours hidden underneath: black areas and jagged blocks.
        An image with nothing see-through comes back untouched."""
        import base64 as _b64
        import io
        from PIL import Image

        img = Image.open(io.BytesIO(_b64.b64decode(b64)))
        if "A" not in img.getbands() and "transparency" not in img.info:
            return b64
        img = img.convert("RGBA")
        lowest = img.getchannel("A").getextrema()[0]
        if lowest == 255:
            return b64
        print(f"🧩 Generated image has see-through areas (lowest alpha {lowest}); laid on white", flush=True)
        flat = Image.new("RGB", img.size, "white")
        flat.paste(img, mask=img.getchannel("A"))
        buf = io.BytesIO()
        flat.save(buf, format="WEBP", quality=97, method=6)
        return _b64.b64encode(buf.getvalue()).decode()

    @staticmethod
    def _crop_to_ratio(b64: str, target_w: int, target_h: int) -> str:
        """
        Crop a base64-encoded WebP image to the exact target aspect ratio.
        Returns the cropped image as a base64 string (WebP).
        Skips cropping if the ratio already matches within 2%.

        A top+bottom crop (target wider than generated) is biased toward the
        bottom via _TOP_CROP_BIAS rather than split evenly — see that
        constant's comment. A left+right crop stays a plain center-crop:
        content isn't reliably weighted toward one horizontal edge the way
        headlines are toward the top, so there's no equivalent asymmetry to
        correct for.
        """
        import base64 as _b64
        import io
        from PIL import Image

        target_ratio = target_w / target_h

        img_bytes = _b64.b64decode(b64)
        img = Image.open(io.BytesIO(img_bytes))
        gen_w, gen_h = img.size
        gen_ratio = gen_w / gen_h

        # Already close enough — skip
        if abs(gen_ratio - target_ratio) / target_ratio < 0.02:
            return b64

        if target_ratio > gen_ratio:
            # Target is wider → crop top and bottom, biased toward the bottom
            new_h = int(gen_w / target_ratio)
            removed = gen_h - new_h
            top = int(removed * ImageContentService._TOP_CROP_BIAS)
            box = (0, top, gen_w, top + new_h)
        else:
            # Target is taller → crop left and right, centered
            new_w = int(gen_h * target_ratio)
            left = (gen_w - new_w) // 2
            box = (left, 0, left + new_w, gen_h)

        cropped = img.crop(box)
        buf = io.BytesIO()
        cropped.save(buf, format="WEBP", quality=97, method=6)
        return _b64.b64encode(buf.getvalue()).decode()

    @staticmethod
    def _safe_zone_margins_pct(target_w: int, target_h: int, base_pct: int = 20) -> Dict[str, int]:
        """
        How much top/bottom and left/right margin the generation prompt must ask
        for so that headline/CTA text survives _crop_to_ratio's post-generation
        crop, not just the raw canvas the model draws on.

        GPT-Image-2 only ever generates one of 3 fixed buckets (landscape
        1536x1024, portrait 1024x1536, square 1024x1024 — see the size selection
        in _call_dalle_api) and _crop_to_ratio then crops that bucket down to
        the platform's real target ratio, biased toward the bottom per
        _TOP_CROP_BIAS. For a close match (square targets, roughly-4:3/3:4
        targets) the crop is negligible and base_pct is enough. For a
        mismatched target — LinkedIn's 1200x628 (1.91:1) against the 1.5:1
        landscape bucket is the worst case in this app, per _call_dalle_api's
        own comment — the crop removes a real chunk of height, split
        unevenly: top and bottom margins are computed separately here so each
        one reflects what its own edge actually loses, rather than one flat
        figure that under-protects whichever edge loses more.
        """
        if target_w > target_h:
            gen_w, gen_h = 1536, 1024
        elif target_h > target_w:
            gen_w, gen_h = 1024, 1536
        else:
            gen_w, gen_h = 1024, 1024

        gen_ratio = gen_w / gen_h
        target_ratio = target_w / target_h

        top_pct = base_pct
        bottom_pct = base_pct
        left_right_pct = base_pct

        if abs(gen_ratio - target_ratio) / target_ratio >= 0.02:
            if target_ratio > gen_ratio:
                new_h = gen_w / target_ratio
                removed_frac = (gen_h - new_h) / gen_h
                top_frac = removed_frac * ImageContentService._TOP_CROP_BIAS
                bottom_frac = removed_frac * (1 - ImageContentService._TOP_CROP_BIAS)
                top_pct = min(45, base_pct + round(top_frac * 100))
                bottom_pct = min(45, base_pct + round(bottom_frac * 100))
            else:
                new_w = gen_h * target_ratio
                cropped_frac_each_side = ((gen_w - new_w) / gen_w) / 2
                left_right_pct = min(45, base_pct + round(cropped_frac_each_side * 100))

        return {"top": top_pct, "bottom": bottom_pct, "left_right": left_right_pct}

    # The pixel count of gpt-image-2's fixed 1024x1536 / 1536x1024 buckets: asking for the target's own
    # ratio at this size costs the same as the bucket it replaces.
    _GPT2_PIXEL_BUDGET = 1024 * 1536

    @staticmethod
    def _gpt2_exact_size(target_w: int, target_h: int) -> Optional[str]:
        """A gpt-image-2 `size` with the target's own aspect ratio (both edges a multiple of 16, the
        ratio at most 3:1), so the picture comes back already the right shape and nothing has to be
        cropped off it. A crop is what cut posts off at the edge: the model's 2:3 portrait bucket
        cropped to TikTok's / Stories' 9:16 loses ~8% off each side, and text the model set near the
        side was sliced through.

        None when the fixed bucket is already the right shape (square, 3:2, 2:3), or the target is
        too long and thin for the model to draw (banners): those keep using the bucket.
        """
        ratio = target_w / target_h
        bucket_w, bucket_h = (1536, 1024) if target_w > target_h else (1024, 1536) if target_h > target_w else (1024, 1024)
        if abs(bucket_w / bucket_h - ratio) / ratio < 0.02:
            return None
        w = max(16, round((ImageContentService._GPT2_PIXEL_BUDGET * ratio) ** 0.5 / 16) * 16)
        h = max(16, round(w / ratio / 16) * 16)
        if max(w, h) / min(w, h) > 3:
            return None
        return f"{w}x{h}"

    @staticmethod
    def _gpt2_call(fn: Any, size: str, fallback_size: str, **kwargs: Any) -> Any:
        """Call an OpenAI image endpoint at `size`; if OpenAI refuses that size, once more at
        `fallback_size`, one of the fixed buckets every gpt-image model accepts. A model that refuses
        the `background` setting is asked again without it."""
        try:
            return fn(size=size, **kwargs)
        except Exception as err:
            if "background" in kwargs and getattr(err, "status_code", None) == 400 and "background" in str(err).lower():
                print(f"⚠️ image model refused background={kwargs['background']} ({err}); asking without it", flush=True)
                rest = {k: val for k, val in kwargs.items() if k != "background"}
                return ImageContentService._gpt2_call(fn, size, fallback_size, **rest)
            if size == fallback_size or getattr(err, "status_code", None) != 400 or "size" not in str(err).lower():
                raise
            print(f"⚠️ GPT-Image-2 refused size {size} ({err}) — retrying at {fallback_size}")
            uploads = kwargs.get("image")
            for upload in (uploads if isinstance(uploads, list) else [uploads]):
                if isinstance(upload, tuple) and hasattr(upload[1], "seek"):
                    upload[1].seek(0)
            return fn(size=fallback_size, **kwargs)

    @staticmethod
    def _fit_with_blurred_backdrop(img: Any, tw: int, th: int) -> Any:
        """The whole picture, scaled to fit inside a tw x th frame, on a blurred, enlarged copy of itself.

        Nothing is cut off: a centre crop of a 4:5 post to TikTok's 9:16 keeps only ~70% of the width and
        slices text and logos at the sides. The blur fills the bars above and below the way TikTok's own
        editor does, so it doesn't read as a letterbox."""
        from PIL import Image, ImageFilter

        img = img.convert("RGB")
        cover = max(tw / img.width, th / img.height)
        backdrop = img.resize((max(tw, round(img.width * cover)), max(th, round(img.height * cover))), Image.LANCZOS)
        left, top = (backdrop.width - tw) // 2, (backdrop.height - th) // 2
        backdrop = backdrop.crop((left, top, left + tw, top + th)).filter(ImageFilter.GaussianBlur(40))

        contain = min(tw / img.width, th / img.height)
        fg_w, fg_h = max(1, round(img.width * contain)), max(1, round(img.height * contain))
        backdrop.paste(img.resize((fg_w, fg_h), Image.LANCZOS), ((tw - fg_w) // 2, (th - fg_h) // 2))
        return backdrop

    @staticmethod
    async def crop_and_reupload_for_tiktok(image_url: str, user_id: str) -> str:
        """Fit a user-uploaded image into TikTok's Photo Mode frame (1080x1920, 9:16) and re-upload it,
        returning the new URL. Used only for TikTok drafts in the Upload Content flow — every other
        platform keeps the user's original upload untouched.

        The picture is fitted whole, never cropped (see _fit_with_blurred_backdrop). The old centre crop
        cut the sides off any post that wasn't already tall and thin. It also makes what the user
        approves in the draft preview match what goes live. Falls back to the original URL on any
        failure — a bad conversion should never block the upload flow."""
        import io
        import httpx
        from PIL import Image
        from app.utils.s3_upload import upload_bytes

        target_w, target_h = 1080, 1920
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(image_url)
            resp.raise_for_status()
            img = Image.open(io.BytesIO(resp.content))

            # Already tall-ish (9:16 up to square, e.g. a 4:5 post): TikTok takes it as is, so keep the
            # user's picture exactly as uploaded, with no bars. Only wider pictures need fitting.
            if 9 / 16 - 0.01 <= img.width / img.height <= 1.0:
                return image_url

            fitted = ImageContentService._fit_with_blurred_backdrop(img, target_w, target_h)

            out_buf = io.BytesIO()
            fitted.save(out_buf, format="WEBP", quality=97, method=6)

            url = await upload_bytes(
                out_buf.getvalue(), folder=f"uri-social/tiktok-crop/{user_id}", resource_type="image",
            )
            print(f"✅ Fitted upload to TikTok 9:16 ({target_w}x{target_h}): {url[:100]}...", flush=True)
            return url
        except Exception as e:
            print(f"⚠️ TikTok fit failed for {image_url[:80]}: {e} — using original upload as-is", flush=True)
            return image_url

    @staticmethod
    def _resize_contain_pad(img: Any, tw: int, th: int) -> Any:
        """
        Resize preserving aspect ratio (fit within tw×th, never stretch/squash),
        then pad the leftover space with fully transparent pixels to reach the
        exact target canvas. Replaces a plain img.resize((tw, th)), which forces
        the image to exactly tw×th regardless of its original proportions —
        visibly stretching or squashing anything whose aspect ratio doesn't
        already match the target bucket. Padding (not cropping) so nothing the
        user uploaded is ever cut off either.
        """
        from PIL import Image as _PILImage

        img = img.convert("RGBA")
        scale = min(tw / img.width, th / img.height)
        new_w, new_h = max(1, round(img.width * scale)), max(1, round(img.height * scale))
        resized = img.resize((new_w, new_h), _PILImage.LANCZOS)
        canvas = _PILImage.new("RGBA", (tw, th), (0, 0, 0, 0))
        canvas.paste(resized, ((tw - new_w) // 2, (th - new_h) // 2), resized)
        return canvas

    @staticmethod
    async def _call_dalle_api(
        prompt: str,
        size: str = "1024x1024",
        reference_image: Optional[str] = None,
        reference_images: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        One image at the platform's exact size, from OpenAI's GPT-Image models.

        With reference image(s) (data URLs or public URLs) it's an edit on
        ai_models.IMAGE_EDIT, which keeps products and logos as given; several references
        go in one call. Without, it's a new image on ai_models.IMAGE_GENERATE. If that
        fails, one plain new image without the references is tried before giving up.
        """
        from app.utils.image_usage import bump as _count_image_call
        _count_image_call()
        try:
            # Parse requested dimensions for post-generation crop
            try:
                target_w, target_h = map(int, size.split("x"))
            except (ValueError, AttributeError):
                target_w, target_h = 1024, 1024

            # Every caller wants OpenAI's GPT-Image models: edits (reference images) go to
            # ai_models.IMAGE_EDIT, fresh images to ai_models.IMAGE_GENERATE.
            all_refs: List[str] = [r for r in (reference_images or ([reference_image] if reference_image else [])) if r]

            try:
                from app.services.AIService import client as _oai_client
                import base64 as _b64
                from PIL import Image as _PILImage
                import io as _io

                if target_w > target_h:
                    _gpt2_bucket = "1536x1024"
                elif target_h > target_w:
                    _gpt2_bucket = "1024x1536"
                else:
                    _gpt2_bucket = "1024x1024"
                # The target's own shape where the bucket isn't it, so there is no crop to cut the post.
                _gpt2_size = ImageContentService._gpt2_exact_size(target_w, target_h) or _gpt2_bucket

                if all_refs:
                    _tw2, _th2 = map(int, _gpt2_size.split("x"))
                    _gpt2_image_tuples = []
                    for _idx2, _ref2 in enumerate(all_refs):
                        if _ref2.startswith("data:"):
                            import re as _re_ref2
                            _m2 = _re_ref2.match(r"data:[^;]+;base64,(.+)", _ref2, _re_ref2.DOTALL)
                            _ref_bytes = _b64.b64decode(_m2.group(1)) if _m2 else None
                        else:
                            import httpx as _httpx2
                            async with _httpx2.AsyncClient(timeout=20) as _c2:
                                _r2 = await _c2.get(_ref2)
                                _ref_bytes = _r2.content if _r2.status_code == 200 else None

                        if not _ref_bytes:
                            raise ValueError(f"Could not load reference image bytes for GPT-Image edit (index {_idx2})")

                        _ref_img = _PILImage.open(_io.BytesIO(_ref_bytes))
                        _ref_img = ImageContentService._resize_contain_pad(_ref_img, _tw2, _th2)
                        _ref_png_buf = _io.BytesIO()
                        _ref_img.save(_ref_png_buf, format="PNG")
                        _ref_png_buf.seek(0)
                        _gpt2_image_tuples.append((f"reference_{_idx2}.png", _ref_png_buf, "image/png"))

                    _gpt2_edit_image_arg = _gpt2_image_tuples[0] if len(_gpt2_image_tuples) == 1 else _gpt2_image_tuples

                    print(f"🎨 GPT-Image edit with {len(_gpt2_image_tuples)} reference image(s) ({_gpt2_size})…")
                    loop = asyncio.get_running_loop()
                    _gpt2_resp = await asyncio.wait_for(
                        loop.run_in_executor(
                            None,
                            # copy_context: the admin Image test (app/core/image_twin.py) follows this call
                            contextvars.copy_context().run,
                            lambda: ImageContentService._gpt2_call(
                                _oai_client.images.edit, _gpt2_size, _gpt2_bucket,
                                model=ai_models.IMAGE_EDIT,
                                image=_gpt2_edit_image_arg,
                                prompt=prompt,
                                n=1,
                                quality="medium",
                                output_format="webp",
                                # NOTE: gpt-image-2 does NOT support input_fidelity at all
                                # (OpenAI rejects it with a 400 — that param is gpt-image-1
                                # only). Do not add it back here; variation/fidelity for V2
                                # guides has to be steered through the prompt text instead
                                # (see identity_instruction/variation_directive in
                                # custom_visual_guide_v2_service.py).
                            ),
                        ),
                        timeout=300,  # 5 minutes timeout
                    )
                    _mode = ai_models.IMAGE_EDIT
                else:
                    print(f"🎨 GPT-Image new image ({_gpt2_size})…")
                    print(f"📝 Prompt length: {len(prompt)} chars")
                    print(f"📝 Prompt preview: {prompt[:300]}...")
                    loop = asyncio.get_running_loop()
                    _gpt2_resp = await asyncio.wait_for(
                        loop.run_in_executor(
                            None,
                            # copy_context: the admin Image test (app/core/image_twin.py) follows this call
                            contextvars.copy_context().run,
                            lambda: ImageContentService._gpt2_call(
                                _oai_client.images.generate, _gpt2_size, _gpt2_bucket,
                                model=ai_models.IMAGE_GENERATE,
                                prompt=prompt,
                                n=1,
                                quality="medium",
                                output_format="webp",
                                # Left to itself the model may return see-through areas.
                                background="opaque",
                            ),
                        ),
                        timeout=300,  # 5 minutes timeout
                    )
                    _mode = ai_models.IMAGE_GENERATE

                _gpt2_b64 = ImageContentService._opaque_b64(_gpt2_resp.data[0].b64_json)

                # The models draw 3 fixed buckets (1536x1024,
                # 1024x1536, 1024x1024) — none of which match most
                # platforms' real target ratio (LinkedIn's 1200x628 is
                # 1.91:1 vs the landscape bucket's 1.5:1, the worst
                # mismatch of any platform this app targets). Center-crop
                # to the target RATIO first, as the fallback below does.
                # Without this, the resize below
                # scales width and height by different factors and
                # visibly squashes/stretches the whole image (confirmed
                # live: a LinkedIn post's subject and logo both looked
                # warped — up to a 27% width/height scale mismatch).
                _gpt2_b64 = ImageContentService._crop_to_ratio(_gpt2_b64, target_w, target_h)

                _gpt2_img = _PILImage.open(_io.BytesIO(_b64.b64decode(_gpt2_b64))).convert("RGB")

                # Resize to exact target dimensions (e.g., 1080×1350 for Instagram)
                # — the ratio already matches post-crop, so this is now a uniform
                # scale, not a stretch.
                gen_w, gen_h = _gpt2_img.size
                if (gen_w, gen_h) != (target_w, target_h):
                    print(f"🔄 Resizing from {gen_w}×{gen_h} to {target_w}×{target_h} (exact platform dimensions)")
                    _gpt2_img = _gpt2_img.resize((target_w, target_h), _PILImage.LANCZOS)

                _gpt2_buf = _io.BytesIO()
                _gpt2_img.save(_gpt2_buf, format="WEBP", quality=97, method=6)
                _gpt2_b64 = _b64.b64encode(_gpt2_buf.getvalue()).decode()

                print(f"✅ GPT-Image ready ({target_w}×{target_h}, {_mode})")
                return {
                    "success": True,
                    "url": f"data:image/webp;base64,{_gpt2_b64}",
                    "model": _mode,
                }
            except Exception as _gpt2_err:
                import traceback
                print(f"⚠️ GPT-Image failed: {_gpt2_err} — trying one plain new image")
                print(f"⚠️ GPT-Image Error Details:")
                print(f"   Error Type: {type(_gpt2_err).__name__}")
                print(f"   Error Message: {str(_gpt2_err)}")
                traceback.print_exc()

            # ── Last resort: one plain new image, without the references ──────────────────
            from app.services.AIService import client

            if target_w > target_h:
                image_size = "1536x1024"
            elif target_h > target_w:
                image_size = "1024x1536"
            else:
                image_size = "1024x1024"

            loop = asyncio.get_running_loop()
            response = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: client.images.generate(
                        model=ai_models.IMAGE_GENERATE,
                        prompt=prompt,
                        n=1,
                        size=image_size,
                        quality="medium",
                        output_format="webp",
                    )
                ),
                timeout=90,
            )
            import base64 as _b64
            b64 = response.data[0].b64_json
            b64 = ImageContentService._crop_to_ratio(b64, target_w, target_h)
            data_url = f"data:image/webp;base64,{b64}"
            print(f"🎨 Fallback image generated ({image_size})")
            return {
                "success": True,
                "url": data_url,
                "model": ai_models.IMAGE_GENERATE
            }

        except Exception as e:
            print(f"❌ Image generation failed: {e}")
            # The single chokepoint for this function — reached only once the
            # main call and its fallback have both failed. AIService.py wires this same alert into its own
            # chat/structured completions, but image generation (arguably the
            # single most credit-intensive OpenAI usage on this platform) went
            # through this separate file and was never connected to it, so an
            # exhausted OpenAI balance broke every image here with no alert
            # ever firing — confirmed live.
            if is_out_of_credit(e):
                from app.services.AIService import _alert_openai_out_of_credit
                await _alert_openai_out_of_credit(str(e))
            return {"success": False, "error": str(e)}

    @staticmethod
    async def generate_brand_consistent_images(
        user_id: str,
        content_requests: List[Dict[str, Any]],
        brand_guidelines: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Generate multiple images that maintain brand consistency
        
        Args:
            user_id: User ID
            content_requests: List of content/platform combinations
            brand_guidelines: Brand colors, style, industry, etc.
        """
        try:
            generated_images = []
            errors = []
            
            for request in content_requests:
                try:
                    result = await ImageContentService._generate_platform_image(
                        platform=request['platform'],
                        content=request['content'],
                        seed_content=request.get('seed_content', ''),
                        brand_context=brand_guidelines
                    )
                    
                    if result.get('status'):
                        generated_images.append({
                            "platform": request['platform'],
                            "image_data": result['responseData']
                        })
                    else:
                        errors.append({
                            "platform": request['platform'],
                            "error": result.get('responseMessage')
                        })
                        
                except Exception as e:
                    errors.append({
                        "platform": request.get('platform', 'unknown'),
                        "error": str(e)
                    })
            
            return UriResponse.get_single_data_response("brand_consistent_images", {
                "user_id": user_id,
                "generated_images": generated_images,
                "errors": errors,
                "total_generated": len(generated_images),
                "brand_guidelines_applied": brand_guidelines,
                "generated_at": datetime.utcnow().isoformat()
            })
            
        except Exception as e:
            return UriResponse.error_response(f"Brand consistent image generation failed: {str(e)}")


    @staticmethod
    async def generate_long_form_content(
        topic: str,
        keywords: List[str],
        tone: str,
        word_count: int,
        brand_profile: Optional[Dict] = None,
        user_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Generate long-form blog content using GPT-4 Turbo

        Args:
            topic: Blog post topic/title
            keywords: SEO keywords to integrate naturally
            tone: Content tone (professional, inspirational, educational, conversational)
            word_count: Target word count (1000, 2000, or 3000)
            brand_profile: Optional brand context for voice consistency
            user_id: Optional user ID for tracking

        Returns:
            Dict with:
                - title: SEO-optimized title (60-70 chars)
                - meta_description: SEO meta description (150-160 chars)
                - content: Full HTML blog content with proper structure
                - reading_time: Estimated reading time in minutes
                - featured_image_url: DALL-E generated featured image
                - social_snippets: Platform-specific social media posts
        """
        import json
        import re

        blog_text = ""  # Initialize to avoid reference errors

        try:
            # Extract brand context
            brand_voice = ""
            brand_colors = []
            brand_name = "Your Brand"
            industry = ""

            if brand_profile:
                brand_voice = brand_profile.get("derived_voice", "")
                brand_colors = brand_profile.get("brand_colors", [])
                brand_name = brand_profile.get("brand_name", "Your Brand")
                industry = brand_profile.get("industry", "")

            # Build blog generation prompt
            keywords_str = ", ".join(keywords) if keywords else ""

            blog_prompt = f"""Write an SEO-optimized blog post on the following topic:

TOPIC: {topic}

REQUIREMENTS:
- Target word count: {word_count} words
- Tone: {tone}
- SEO Keywords to integrate naturally: {keywords_str}
{"- Brand Voice: " + brand_voice if brand_voice else ""}
{"- Industry: " + industry if industry else ""}
- Brand Name: {brand_name}

STRUCTURE:
1. SEO Title (60-70 characters, include primary keyword)
2. Meta Description (150-160 characters, compelling and keyword-rich)
3. Introduction (150-200 words, hook the reader)
4. Main Body (4-5 sections with H2 headings, each 200-400 words)
5. Conclusion (100-150 words with clear CTA)

FORMAT:
Return ONLY a valid JSON object with this structure:
{{
    "title": "SEO-optimized title here",
    "meta_description": "Meta description here",
    "introduction": "Introduction paragraph",
    "sections": [
        {{
            "heading": "Section heading",
            "content": "Section content in HTML with <p>, <strong>, <em>, <ul>, <li> tags"
        }}
    ],
    "conclusion": "Conclusion paragraph with CTA"
}}

STYLE GUIDELINES:
- Use short paragraphs (2-3 sentences max)
- Include bullet points where appropriate
- Bold important terms
- Write in second person ("you") for engagement
- Include statistics or data points if relevant
- Make it scannable with clear headings
- Natural keyword integration (no keyword stuffing)
- Professional yet accessible language

Write the complete blog post now."""

            # Call GPT-4 Turbo for blog content
            print(f"📝 Generating {word_count}-word blog post: {topic}")

            from app.services.AIService import client as openai_client

            loop = asyncio.get_running_loop()
            blog_response = await loop.run_in_executor(
                None,
                lambda: openai_client.chat.completions.create(
                    model=ai_models.WRITER,
                    messages=[
                        {
                            "role": "system",
                            "content": f"You are an expert SEO content writer specializing in {industry if industry else 'digital marketing'}. You write engaging, well-structured blog posts that rank well in search engines while being valuable to readers."
                        },
                        {
                            "role": "user",
                            "content": blog_prompt
                        }
                    ],
                    temperature=0.7,
                    max_tokens=4000
                )
            )

            # Parse blog content
            blog_text = blog_response.choices[0].message.content

            # Extract JSON from response (handle markdown code blocks)
            json_match = re.search(r'```json\s*(\{.*?\})\s*```', blog_text, re.DOTALL)
            if json_match:
                blog_text = json_match.group(1)

            blog_data = json.loads(blog_text)

            # Build HTML content
            html_parts = []
            html_parts.append(f"<h1>{blog_data['title']}</h1>")
            html_parts.append(f"<div class='introduction'>{blog_data['introduction']}</div>")

            for section in blog_data.get('sections', []):
                html_parts.append(f"<h2>{section['heading']}</h2>")
                html_parts.append(f"<div class='section-content'>{section['content']}</div>")

            html_parts.append(f"<div class='conclusion'>{blog_data['conclusion']}</div>")

            full_html = "\n\n".join(html_parts)

            # Calculate reading time (average 200 words per minute)
            word_count_actual = len(full_html.split())
            reading_time = max(1, round(word_count_actual / 200))

            # Image will be generated in background task (similar to social posts)
            # Return placeholder for now
            featured_image_url = None  # Will be generated in background

            print(f"✅ Blog content generated: {word_count_actual} words, {reading_time} min read")
            print(f"🎨 Featured image will be generated in background")

            # Store image generation context for background task
            image_generation_context = {
                "title": blog_data['title'],
                "topic": topic,
                "tone": tone,
                "industry": industry,
                "brand_colors": brand_colors
            }

            # Generate social media snippets (short versions for promotion)
            print(f"📱 Generating social media snippets")

            social_prompt = f"""Create 3 social media posts to promote this blog article:

Title: {blog_data['title']}
Introduction: {blog_data['introduction']}

Generate posts for:
1. LinkedIn (professional, 150 characters max)
2. Twitter (concise, 280 characters max)
3. Facebook (engaging, 200 characters max)

Each post should:
- Hook the reader
- Highlight key value
- Include 2-3 relevant hashtags
- Encourage click-through

Return ONLY a JSON object:
{{
    "linkedin": "post text with hashtags",
    "twitter": "post text with hashtags",
    "facebook": "post text with hashtags"
}}"""

            social_response = await loop.run_in_executor(
                None,
                lambda: openai_client.chat.completions.create(
                    model=ai_models.WRITER,
                    messages=[
                        {"role": "system", "content": "You are a social media expert who writes engaging promotional posts."},
                        {"role": "user", "content": social_prompt}
                    ],
                    temperature=0.8,
                    max_tokens=500
                )
            )

            social_text = social_response.choices[0].message.content

            # Extract JSON from social response
            json_match = re.search(r'```json\s*(\{.*?\})\s*```', social_text, re.DOTALL)
            if json_match:
                social_text = json_match.group(1)

            social_snippets = json.loads(social_text)

            print(f"✅ Blog generation complete: {len(full_html)} chars, {reading_time} min read")

            return {
                "title": blog_data['title'],
                "meta_description": blog_data['meta_description'],
                "content": full_html,
                "reading_time": reading_time,
                "word_count": word_count_actual,
                "featured_image_url": featured_image_url,
                "social_snippets": social_snippets,
                "keywords": keywords,
                "tone": tone,
                "generated_at": datetime.utcnow().isoformat(),
                "image_context": image_generation_context  # For background task
            }

        except json.JSONDecodeError as e:
            print(f"❌ JSON parsing error: {str(e)}")
            print(f"Raw response: {blog_text[:500]}")
            raise Exception(f"Failed to parse blog content: {str(e)}")
        except Exception as e:
            print(f"❌ Blog generation error: {str(e)}")
            raise Exception(f"Failed to generate blog content: {str(e)}")

    @staticmethod
    async def generate_blog_featured_image(
        title: str,
        topic: str,
        tone: str,
        industry: str,
        brand_colors: List[str]
    ) -> Dict[str, Any]:
        """
        Generate a featured image for blog post (called as background task)

        Returns dict with 'success' and 'url' keys
        """
        try:
            print(f"🎨 Generating blog featured image: {title[:50]}...")

            color_str = ", ".join(brand_colors[:3]) if brand_colors else "modern professional colors"

            image_prompt = f"""Professional blog featured image representing: "{title}"

VISUAL CONCEPT:
Create a high-quality, magazine-style hero image that visually represents the topic: {topic}

STYLE REQUIREMENTS:
• Photorealistic or high-end illustrative style
• Landscape composition suitable for blog header
• Professional, polished, editorial quality
• Modern and contemporary aesthetic
• Clear focal point that draws the eye
• Mood: {tone}, inspiring, engaging

COLOR PALETTE:
Use these brand colors as inspiration: {color_str}
Industry context: {industry if industry else "business"}

CRITICAL RULES:
• ABSOLUTELY NO TEXT, letters, words, or typography anywhere in the image
• NO logos, brand names, or written elements
• Pure visual imagery only
• Suitable for professional publication
• Landscape orientation optimized for web blog headers"""

            # Use existing _call_dalle_api (consistent with rest of app)
            image_result = await ImageContentService._call_dalle_api(
                prompt=image_prompt,
                size="1536x1024",  # Landscape for blog header
            )

            if not image_result.get("success"):
                print(f"❌ Blog image generation failed")
                return {"success": False, "url": None}

            print(f"✅ Blog featured image generated successfully")
            return image_result

        except Exception as e:
            print(f"❌ Blog image generation error: {str(e)}")
            return {"success": False, "url": None}


# Usage Examples:
"""
# Generate content with images
result = await ImageContentService.generate_content_with_images(
    user_id="user_123",
    seed_content="Our new loan product is helping Lagos businesses",
    platforms=["linkedin", "instagram"],
    include_images=True,
    brand_context={
        "colors": ["#1f4e79", "#ffffff", "#f8b500"],
        "style": "modern, professional",
        "industry": "fintech",
        "logo_url": "https://example.com/logo.png"
    }
)

# Generate brand-consistent images for multiple posts
brand_images = await ImageContentService.generate_brand_consistent_images(
    user_id="user_123",
    content_requests=[
        {"platform": "linkedin", "content": "Business growth content..."},
        {"platform": "instagram", "content": "Behind the scenes content..."}
    ],
    brand_guidelines={
        "colors": ["#1f4e79", "#f8b500"],
        "style": "professional, Nigerian business",
        "industry": "financial services"
    }
)

# Generate long-form blog content
blog_result = await ImageContentService.generate_long_form_content(
    topic="10 Ways AI is Transforming Digital Marketing in 2025",
    keywords=["AI marketing", "digital transformation", "marketing automation"],
    tone="professional",
    word_count=2000,
    brand_profile={
        "brand_name": "URI Social",
        "derived_voice": "Professional, innovative, and results-driven",
        "brand_colors": ["#CD1B78", "#1a1a1a", "#ffffff"],
        "industry": "Marketing Technology"
    },
    user_id="user_123"
)
"""