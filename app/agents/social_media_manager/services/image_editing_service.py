# app/agents/social_media_manager/services/image_editing_service.py

"""
Image Editing Service
In-Place Image Editing PRD Implementation

Handles:
- Edit Intent Classification (GPT-4o-mini)
- Edit Prompt Building (PRESERVE_BLOCK + category templates)
- Image editing via GPT-Image-2 edit API
- Version history management
- Credit integration
- Undo functionality
"""
from app.core import ai_models

from typing import Dict, Any, Optional
from datetime import datetime
import uuid
import io
import base64
import httpx

from app.domain.responses.uri_response import UriResponse
from app.services.AIService import AIService, client as openai_client
from app.services.CreditService import credit_service


class ImageEditingService:
    """
    In-place image editing service
    PRD: URI-Social-Image-Editing-PRD.docx
    """

    # ========== EDIT CATEGORIES ==========
    # PRD Section 2: Four edit categories with different costs
    EDIT_CATEGORIES = {
        "text_edit": {"cost": 0, "api_cost": 0.05},      # FREE
        "style_edit": {"cost": 0, "api_cost": 0.05},     # FREE
        "content_edit": {"cost": 1, "api_cost": 0.10},   # 1 free, then 1 credit
        "full_redesign": {"cost": 1, "api_cost": 0.15},  # 1 credit
    }

    # ========== UNDO TRIGGERS ==========
    # PRD Section 6.2: WhatsApp undo detection
    UNDO_TRIGGERS = [
        'go back', 'previous version', 'undo', 'revert',
        'the old one', 'before the change', 'the one before',
        'bring back', 'restore', 'last version', 'original'
    ]

    # ========== PRESERVE BLOCK ==========
    # PRD Section 4.1: Anchors the model to preserve existing elements
    PRESERVE_BLOCK = """
CRITICAL INSTRUCTION: You are EDITING an existing image, not creating
a new one. You must preserve the following elements EXACTLY as they
appear in the original image:

- All text content, fonts, colours, sizes, and positions
  (UNLESS the edit specifically targets text)
- All product photography and main subject matter
  (UNLESS the edit specifically targets the subject)
- Overall composition, layout, and element arrangement
- Call-to-action text and its placement
- Brand colour usage throughout the design
- Background treatment (UNLESS the edit specifically targets background)
- All decorative elements and design details
- Margins and spacing between elements
- The brand logo/badge exactly as it appears — do not remove, resize,
  move, redraw, or replace it, and never invent or substitute a
  different logo or business name anywhere in the image, even if the
  edit touches nearby text

Change ONLY what is explicitly requested below.

Every other pixel must remain identical to the original image.
If you are uncertain whether something should change, DO NOT change it.
"""

    @staticmethod
    async def classify_edit_intent(user_feedback: str) -> str:
        """
        Classify user's edit request into one of 4 categories
        PRD Section 3.1: Edit Intent Classifier

        Args:
            user_feedback: User's edit request (e.g., "Change the price to ₦4,500")

        Returns:
            Category: 'text_edit', 'style_edit', 'content_edit', or 'full_redesign'
        """
        try:
            # AIService.build_ai_model + chat_completion is this codebase's actual
            # interface (see e.g. content_calendar_service.py) — this previously
            # imported a class/module (app.domain.requests.ai_request.AIRequest)
            # that doesn't exist anywhere in the codebase, so every call landed in
            # the except block below and silently returned 'content_edit' every
            # time, regardless of what the user actually typed. That only stayed
            # hidden because the quick-category buttons (Text/Colours/etc.) force
            # their own category and skip the classifier entirely — only the
            # free-text "Other" button ever depended on this actually working.
            ai_request = AIService.build_ai_model(
                model=ai_models.SMALL,
                messages=[
                    {
                        "role": "system",
                        "content": """Classify this image edit request into exactly one category.
Respond with ONLY the category name, nothing else.

Categories:
- text_edit: Changing, fixing, updating, or correcting any text
  content in the image (words, numbers, prices, dates, names,
  typos, phone numbers, URLs)
- style_edit: Changing visual properties without changing content
  (colours, brightness, contrast, font size, element position,
  background shade, spacing, margins, text colour)
- content_edit: Adding new elements, removing elements, swapping
  images, replacing backgrounds with new scenes, adding icons or
  decorative elements
- full_redesign: The user wants a completely different image,
  new concept, new layout, start from scratch, or expresses total
  dissatisfaction with the current image"""
                    },
                    {"role": "user", "content": user_feedback}
                ],
                max_tokens=10,
                temperature=0,
            )

            response = await AIService.chat_completion(ai_request)
            category = response.choices[0].message.content.strip().lower()

            # Validate response
            valid_categories = ['text_edit', 'style_edit', 'content_edit', 'full_redesign']
            if category not in valid_categories:
                print(f"[EDIT] Classifier returned invalid category: {category}")
                return 'content_edit'  # Safe default

            print(f"[EDIT] Classified as: {category} | Feedback: {user_feedback}")
            return category

        except Exception as e:
            print(f"[EDIT] Classifier error: {e}")
            return 'content_edit'  # Safe default

    @staticmethod
    def is_undo_request(message: str) -> bool:
        """
        Detect if user wants to undo last edit
        PRD Section 6.2: WhatsApp undo detection
        """
        lower = message.lower()
        return any(trigger in lower for trigger in ImageEditingService.UNDO_TRIGGERS)

    @staticmethod
    def build_text_edit_prompt(user_feedback: str, changes_block: str = "") -> str:
        """
        Build prompt for text-only edits
        PRD Section 4.2: Text Edit Prompt Template
        """
        return f"""CRITICAL INSTRUCTION: You are EDITING an existing image's text content.

PRESERVE THESE EXACTLY AS-IS:
- All product photography and imagery
- Background colors, gradients, and treatments
- All decorative elements and design details
- Margins and spacing between elements

DO NOT PRESERVE TEXT - ALL TEXT MUST BE REPLACED:
- Replace EVERY text element in the image (header, body, footer, labels, CTAs)
- This includes large prominent text, small text, top text, bottom text, side text
- Do not keep any old text visible anywhere in the image
- The text content is being completely updated

IF A LINE, BULLET, OR SECTION FROM THE ORIGINAL HAS NO MATCH BELOW, DELETE IT:
- NEW TEXT CONTENT below is the complete, final text — nothing else belongs
  in the image
- If the original had a bullet point, line, or text block (its own icon,
  wording, and spacing) that isn't present in the new text, remove that
  whole element — the words, its icon or bullet mark, and the space it
  occupied — not just blank out the words and leave the row behind
- Close up the gap a removed line leaves, the same as if you'd laid the
  design out fresh with only the text below
- Never keep an old line "just in case" — if it has no match in the new
  text, it is gone

EXCEPTION — WORDS ON THE PRODUCTS ARE NOT TEXT TO REPLACE:
- Words printed on products or their packaging (labels, packets, bottles,
  boxes) are part of the product photo, not post copy, and are not listed
  below. Leave them exactly as they are; never remove, change or redraw them

EXCEPTION — THE BRAND LOGO/BADGE IS NOT TEXT TO REPLACE:
- If a brand logo or badge (a small graphic mark, often in a corner)
  appears in the image, leave it and any wordmark inside it completely
  untouched — it is brand identity, not editable post copy
- Never invent, substitute, or draw a different logo, business name,
  or brand mark anywhere in the image

NEW TEXT CONTENT (everything the image should say — replace all existing
text with exactly this, adding nothing and keeping nothing else):

{user_feedback}{changes_block}

FORMATTING RULES:
- Maintain the EXACT same font families, weights, and styles as the original
- Keep surviving text in the same positions and alignments as before
- Preserve text sizes relative to the original (large stays large, small stays small)
- Keep the same text colors and styling from the original
- If the new text has multiple lines/sections, position them where the
  corresponding old text was, reflowing anything below a removed line to
  fill the gap it left
- Beyond closing that gap, the layout structure must remain identical - only
  the words (and, where removed, the lines themselves) change

The result should look like the original design with updated text content,
with no trace of any line that has no match in the new text above."""

    @staticmethod
    def build_style_edit_prompt(user_feedback: str) -> str:
        """
        Build prompt for style/visual edits
        PRD Section 4.2: Style Edit Prompt Template
        """
        return f"""{ImageEditingService.PRESERVE_BLOCK}

EDIT TYPE: Visual style modification only.

REQUESTED CHANGE: {user_feedback}

RULES FOR THIS EDIT:
- Modify ONLY the specific visual property mentioned (colour, size,
  position, brightness, contrast, etc.)
- Do not change any text content — all words, numbers, and text
  must remain exactly the same
- Do not change the product image or main subject
- Do not alter the overall composition or layout structure
- The change should feel like adjusting a setting, not redesigning"""

    @staticmethod
    def build_content_edit_prompt(user_feedback: str) -> str:
        """
        Build prompt for content edits (add/remove elements)
        PRD Section 4.2: Content Edit Prompt Template
        """
        return f"""{ImageEditingService.PRESERVE_BLOCK}

EDIT TYPE: Content modification.

REQUESTED CHANGE: {user_feedback}

RULES FOR THIS EDIT:
- Add, remove, or modify ONLY the specific element mentioned
- When adding an element, match the existing visual style,
  colour palette, and design language of the original image
- When removing an element, fill the space naturally with the
  surrounding background treatment
- Maintain all existing text, CTA, and brand elements unless
  they conflict with the requested change
- The modified image should look like it was designed this way
  from the start, not like something was awkwardly patched in"""

    @staticmethod
    def get_edit_confirmation_message(edit_category: str, user_feedback: str) -> str:
        """
        Generate Jane's response message after successful edit
        PRD Section 8: Jane's Response Messages

        Creates personalized messages that confirm what changed and reassure
        that everything else was preserved.
        """
        feedback_lower = user_feedback.lower()

        if edit_category == "text_edit":
            # Try to extract what text changed
            if "price" in feedback_lower:
                return "Updated! Only the price changed. Font, size, position, and everything else is exactly the same. Approve this version?"
            elif "date" in feedback_lower or "time" in feedback_lower:
                return "Updated! Only the date/time changed. Everything else is exactly the same. Approve this version?"
            elif "phone" in feedback_lower or "number" in feedback_lower:
                return "Updated! Only the phone number changed. Everything else is exactly the same. Approve this version?"
            elif "typo" in feedback_lower or "spelling" in feedback_lower or "fix" in feedback_lower:
                return "Fixed! Only the text correction was made. Everything else is exactly the same. Approve this version?"
            else:
                return "Updated! I changed the text as requested. Everything else is exactly the same. Approve this version?"

        elif edit_category == "style_edit":
            # Customize based on what style property changed
            if "background" in feedback_lower:
                if "darker" in feedback_lower or "dark" in feedback_lower:
                    return "Done! Background is darker now. All text, layout, and elements untouched. Look good?"
                elif "lighter" in feedback_lower or "light" in feedback_lower:
                    return "Done! Background is lighter now. All text, layout, and elements untouched. Look good?"
                else:
                    return "Done! Background changed. All text, layout, and elements untouched. Look good?"
            elif "colour" in feedback_lower or "color" in feedback_lower:
                return "Done! Colours adjusted. Layout, text content, and everything else preserved. Look good?"
            elif "bigger" in feedback_lower or "larger" in feedback_lower or "size" in feedback_lower:
                return "Done! Resized as requested. Position, layout, and everything else untouched. Look good?"
            elif "position" in feedback_lower or "move" in feedback_lower:
                return "Done! Repositioned the element. Everything else stays in place. Look good?"
            else:
                return "Done! Visual style adjusted. Layout, text, and content preserved. Look good?"

        elif edit_category == "content_edit":
            # Customize based on add/remove action
            if "add" in feedback_lower:
                return "Added! I matched the new element to your existing style. All other elements preserved. Approve?"
            elif "remove" in feedback_lower:
                return "Removed! The space blends naturally with the rest of the design. All other elements preserved. Approve?"
            elif "replace" in feedback_lower or "swap" in feedback_lower:
                return "Replaced! The new element matches your existing style. All other elements preserved. Approve?"
            else:
                return "Modified as requested! I matched it to the existing style. All other elements preserved. Approve?"

        elif edit_category == "full_redesign":
            return "Here's a completely new design. Fresh concept, same brand. Approve?"

        return "Edit complete! Approve?"

    @staticmethod
    async def save_image_version(
        db,
        draft_id: str,
        version_number: int,
        image_url: str,
        edit_category: str,
        edit_feedback: str,
        slide_index: Optional[int] = None,
        background_image_url: Optional[str] = None,
        logo_placement: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Save image version to version history
        PRD Section 5.2: Save Version Function

        slide_index scopes this to one slide of a carousel draft — None (the
        default) is the regular single-image path, unchanged. Mongo matches
        {"slide_index": None} against both explicit nulls and the field being
        absent entirely, so this stays backward-compatible with every version
        document saved before carousels had per-slide history.

        background_image_url/logo_placement are optional — only the logo
        reposition feature's versions carry them (see LogoRepositionService).
        Recording them here lets undo_image_edit restore the correct
        Move-Logo-eligibility alongside the image itself, instead of leaving
        it pointing at a background that no longer matches the restored image.
        """
        try:
            version_filter = {"draft_id": draft_id, "slide_index": slide_index}

            # Mark all existing versions (of this slide, or of the whole draft
            # for a regular post) as not current
            await db["image_versions"].update_many(
                version_filter,
                {"$set": {"is_current": False}}
            )

            # Create new version
            version_doc = {
                "id": str(uuid.uuid4()),
                "draft_id": draft_id,
                "slide_index": slide_index,
                "version_number": version_number,
                "image_url": image_url,
                "edit_category": edit_category,
                "edit_feedback": edit_feedback,
                "background_image_url": background_image_url,
                "logo_placement": logo_placement,
                "is_current": True,
                "created_at": datetime.utcnow()
            }

            await db["image_versions"].insert_one(version_doc)
            suffix = f" slide {slide_index}" if slide_index is not None else ""
            print(f"[VERSION] Saved version {version_number} for draft {draft_id}{suffix}")

        except Exception as e:
            print(f"[VERSION] Error saving version: {e}")

    @staticmethod
    async def undo_image_edit(db, draft_id: str, user_id: str, slide_index: Optional[int] = None) -> Dict[str, Any]:
        """
        Restore previous version of image
        PRD Section 5.3: Undo Function

        slide_index scopes this to one slide of a carousel draft — None (the
        default) is the regular single-image path, unchanged.
        """
        try:
            # Get current draft
            draft = await db["content_drafts"].find_one(
                {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id}
            )

            if not draft:
                return UriResponse.error_response("Draft not found")

            if slide_index is not None:
                slides = draft.get("slides") or []
                if slide_index < 0 or slide_index >= len(slides):
                    return UriResponse.error_response("Invalid slide index for this carousel draft")
                current_version = slides[slide_index].get("image_version", 1)
            else:
                current_version = draft.get("image_version", 1)

            if current_version <= 1:
                return UriResponse.get_single_data_response("undo_error", {
                    "message": "This is the original image. There's nothing to undo."
                })

            version_filter = {"draft_id": draft_id, "slide_index": slide_index}

            # Find previous version
            previous_version = await db["image_versions"].find_one({
                **version_filter,
                "version_number": current_version - 1
            })

            if not previous_version:
                # Edge case: v1 was never saved (before the fix was deployed)
                # Try to find ANY previous version, or inform user
                all_versions = await db["image_versions"].find(
                    version_filter
                ).sort("version_number", -1).to_list(length=10)

                if all_versions:
                    # Use the oldest available version
                    previous_version = all_versions[-1]
                    print(f"[UNDO] Previous version {current_version - 1} not found, using oldest available: v{previous_version['version_number']}")
                else:
                    # No version history at all - this edit was made before version history was working
                    return UriResponse.get_single_data_response("undo_error", {
                        "message": "Version history is not available for this image. This edit was made before the undo feature was enabled. "
                                   "Future edits will support undo."
                    })

            # Restore previous version
            if slide_index is not None:
                restore_fields = {
                    f"slides.{slide_index}.image_url": previous_version["image_url"],
                    f"slides.{slide_index}.image_version": previous_version["version_number"],
                    "updated_at": datetime.utcnow()
                }
                bg_field = f"slides.{slide_index}.background_image_url"
                placement_field = f"slides.{slide_index}.logo_placement"
            else:
                restore_fields = {
                    "image_url": previous_version["image_url"],
                    "image_version": previous_version["version_number"],
                    "updated_at": datetime.utcnow()
                }
                bg_field = "background_image_url"
                placement_field = "logo_placement"

            # Older/non-logo versions never recorded these — restoring to one
            # of those correctly makes Move Logo unavailable again rather
            # than leaving it pointed at a background that predates (or
            # postdates) the image being restored to.
            restore_fields[bg_field] = previous_version.get("background_image_url")
            restore_fields[placement_field] = previous_version.get("logo_placement")

            await db["content_drafts"].update_one(
                {"$or": [{"id": draft_id}, {"draft_id": draft_id}]},
                {"$set": restore_fields}
            )

            # Update version flags
            await db["image_versions"].update_many(
                version_filter,
                {"$set": {"is_current": False}}
            )
            await db["image_versions"].update_one(
                {"id": previous_version["id"]},
                {"$set": {"is_current": True}}
            )

            suffix = f" (slide {slide_index})" if slide_index is not None else ""
            print(f"[UNDO] Reverted draft {draft_id} from v{current_version} to v{previous_version['version_number']}{suffix}")

            return UriResponse.get_single_data_response("undo_complete", {
                "image_url": previous_version["image_url"],
                "version": previous_version["version_number"],
                "slide_index": slide_index,
                "message": "Done! I've reverted to the previous version. Here's what it looked like before the last edit."
            })

        except Exception as e:
            print(f"[UNDO] Error: {e}")
            return UriResponse.error_response(f"Undo failed: {str(e)}")

    @staticmethod
    async def edit_image_for_draft(
        draft_id: str,
        user_id: str,
        feedback: str,
        db,
        force_category: Optional[str] = None,
        slide_index: Optional[int] = None,
        confirmed: bool = False,
    ) -> Dict[str, Any]:
        """
        Edit image in-place using user feedback
        PRD Section 4.3: Master Edit Router

        This is the main entry point for image editing.
        Handles classification, credit checks, prompt building, and API calls.

        Args:
            draft_id: Draft ID to edit
            user_id: User making the request
            feedback: User's edit request
            db: Database connection
            slide_index: When editing one slide of a carousel draft, the
                0-based index into draft["slides"] to read/write instead of
                the draft's own top-level image_url/image_version/
                content_edit_count. None (the default) is the regular
                single-image path, entirely unchanged.

        Returns:
            UriResponse with edited image or error/warning
        """
        try:
            # Step 1: Get the draft
            draft = await db["content_drafts"].find_one(
                {"$or": [{"id": draft_id}, {"draft_id": draft_id}], "user_id": user_id}
            )

            if not draft:
                return UriResponse.error_response("Draft not found")

            # Get the actual draft ID from the document (could be 'id', 'draft_id', or '_id')
            actual_draft_id = draft.get("id") or draft.get("draft_id") or str(draft.get("_id"))

            slides = draft.get("slides") if slide_index is not None else None
            if slide_index is not None and (not isinstance(slides, list) or slide_index < 0 or slide_index >= len(slides)):
                return UriResponse.error_response("Invalid slide index for this carousel draft")

            # Step 2: Check if this is an undo request
            if ImageEditingService.is_undo_request(feedback):
                return await ImageEditingService.undo_image_edit(db, actual_draft_id, user_id, slide_index=slide_index)

            # Step 3: Classify the edit intent (or use forced category from quick buttons)
            if force_category and force_category in ['text_edit', 'style_edit', 'content_edit', 'full_redesign']:
                edit_category = force_category
                print(f"[EDIT] Using forced category: {force_category} (skipped classifier)")
            else:
                edit_category = await ImageEditingService.classify_edit_intent(feedback)

            # Step 4: Check credit implications
            if slide_index is not None:
                current_version = slides[slide_index].get("image_version", 1)
                content_edit_count = slides[slide_index].get("content_edit_count", 0)
            else:
                current_version = draft.get("image_version", 1)
                content_edit_count = draft.get("content_edit_count", 0)

            # Full redesign always costs 1 credit
            if edit_category == 'full_redesign':
                has_credits = await credit_service.check_sufficient_credits(user_id, 1)
                if not has_credits:
                    return UriResponse.get_single_data_response("credit_warning", {
                        "warning": "credit_warning",
                        "needs_confirmation": False,
                        "message": "Redesigning from scratch costs 1 additional campaign credit. "
                                   "You've used all your credits this month. Upgrade or wait for reset.",
                        "edit_category": edit_category,
                        "credits_required": 1
                    })

                # PRD Section 7.1: Suggest specific edits before redesigning (if not forced)
                # Only suggest if this is NOT from the "Redesign" quick button.
                # `confirmed` = the user already saw this warning and pressed
                # Proceed: without it the same warning came back on every
                # Proceed, so the edit could never go through.
                if not force_category and not confirmed:
                    return UriResponse.get_single_data_response("suggest_edit_first", {
                        "warning": "suggest_edit_first",
                        "needs_confirmation": True,
                        "message": "Before I start over (which costs 1 credit), would you like me to try a specific change first? "
                                   "For example, I can change the colours, adjust the text, or modify the layout — all free of charge. "
                                   "What specifically don't you like about the current version?",
                        "edit_category": edit_category,
                        "credits_required": 1
                    })

                # Ask for confirmation before charging (when forced from quick button)
                if not confirmed:
                    return UriResponse.get_single_data_response("confirm_redesign", {
                        "warning": "confirm_redesign",
                        "needs_confirmation": True,
                        "message": "Redesigning from scratch costs 1 additional campaign credit. "
                                   "Want me to proceed, or would you like to try a specific edit instead?",
                        "edit_category": edit_category,
                        "credits_required": 1
                    })

            # Content edits: First one free, then 1 credit each
            if edit_category == 'content_edit' and content_edit_count >= 1:
                has_credits = await credit_service.check_sufficient_credits(user_id, 1)
                if not has_credits:
                    return UriResponse.get_single_data_response("credit_warning", {
                        "warning": "credit_warning",
                        "needs_confirmation": False,
                        "message": "I've already made one content change to this image. "
                                   "Another content edit costs 1 additional credit. "
                                   "You have 0 credits remaining. Text and colour changes are still free.",
                        "edit_category": edit_category,
                        "credits_required": 1
                    })

                # Warn about credit cost for 2nd+ content edit — once. After
                # Proceed (`confirmed`) the edit runs and the credit is taken
                # in Step 10 below.
                if not confirmed:
                    return UriResponse.get_single_data_response("content_edit_warning", {
                        "warning": "content_edit_warning",
                        "needs_confirmation": True,
                        "message": "I've already made one content change to this image. "
                                   "Another content edit costs 1 additional credit. "
                                   "Text and colour changes are still free. Proceed?",
                        "edit_category": edit_category,
                        "credits_required": 1
                    })

            # Step 5: Build the edit prompt based on category
            text_changes: list = []
            if edit_category == 'text_edit':
                # Name the exact changes: told only the full new text, the edit model redrew a one-letter website
                # fix with the old spelling (prod, 24 Dec 2026).
                _now_url = slides[slide_index].get("image_url") if slide_index is not None else draft.get("image_url")
                try:
                    from . import image_text
                    if _now_url:
                        text_changes = image_text.changes(await image_text.read(_now_url), feedback)
                except Exception as _read_e:
                    print(f"[EDIT] Couldn't read the picture's text before the edit: {_read_e}", flush=True)
                edit_prompt = ImageEditingService.build_text_edit_prompt(
                    feedback, image_text.changes_block(text_changes) if text_changes else "")
            elif edit_category == 'style_edit':
                edit_prompt = ImageEditingService.build_style_edit_prompt(feedback)
            elif edit_category == 'content_edit':
                edit_prompt = ImageEditingService.build_content_edit_prompt(feedback)
            else:  # full_redesign
                if slide_index is not None:
                    # regenerate_image_for_draft only knows the draft's own
                    # top-level image_url — running it here would overwrite the
                    # WRONG field (or the wrong slide entirely) rather than this
                    # one. Not yet wired for carousels; fail clearly instead of
                    # silently corrupting the draft.
                    return UriResponse.error_response(
                        "Full redesign isn't available for individual carousel slides yet — "
                        "try a text, style, or content edit on this slide instead."
                    )
                # Full redesign uses standard regeneration (not edit API).
                # regenerate_image_for_draft is written as a background task
                # and returns None, so its result can't be the response: run
                # it, then read the draft back and answer like any edit. The
                # credit is only taken once a new picture actually exists.
                from .image_content_service import ImageContentService
                await ImageContentService.regenerate_image_for_draft(
                    draft_id=draft_id,
                    user_id=user_id,
                    feedback=feedback,
                    db=db
                )
                fresh = await db["content_drafts"].find_one(
                    {"$or": [{"id": draft_id}, {"draft_id": draft_id}]}
                ) or {}
                if fresh.get("image_failed") or not fresh.get("image_url"):
                    return UriResponse.error_response(
                        "The redesign didn't work this time. No credit was used — please try again."
                    )
                await credit_service.deduct_credit(
                    user_id=user_id,
                    campaign_id=actual_draft_id,
                    reason="image_edit"
                )
                return UriResponse.get_single_data_response("edit_complete", {
                    "image_url": fresh.get("image_url"),
                    "version": fresh.get("image_version", current_version),
                    "edit_category": edit_category,
                    "slide_index": None,
                    "logo_placement": fresh.get("logo_placement"),
                    "message": ImageEditingService.get_edit_confirmation_message(edit_category, feedback),
                    "credit_charged": True,
                    "credits_consumed": 1
                })

            # Step 6: Validate we have the original image
            if slide_index is not None:
                current_image_url = slides[slide_index].get("image_url")
            else:
                current_image_url = draft.get("image_url")
            if not current_image_url:
                return UriResponse.error_response("No current image found for this draft")

            # Step 6.5: Save the CURRENT version to history (if this is the first edit)
            # This ensures we can undo back to the original
            if current_version == 1:
                # Check if v1 already exists in history
                existing_v1 = await db["image_versions"].find_one({
                    "draft_id": actual_draft_id,
                    "slide_index": slide_index,
                    "version_number": 1
                })

                if not existing_v1:
                    # Save the original image as v1 before editing
                    print(f"[EDIT] Saving original image as v1 before first edit")
                    if slide_index is not None:
                        _orig_bg = slides[slide_index].get("background_image_url")
                        _orig_placement = slides[slide_index].get("logo_placement")
                    else:
                        _orig_bg = draft.get("background_image_url")
                        _orig_placement = draft.get("logo_placement")
                    await ImageEditingService.save_image_version(
                        db=db,
                        draft_id=actual_draft_id,
                        version_number=1,
                        image_url=current_image_url,
                        edit_category="initial",
                        edit_feedback="Original generated image",
                        slide_index=slide_index,
                        background_image_url=_orig_bg,
                        logo_placement=_orig_placement,
                    )

            # Step 7: Download the current image
            print(f"[EDIT] Downloading image from: {current_image_url}")
            image_bytes = await ImageEditingService._download_image(current_image_url)

            if not image_bytes:
                return UriResponse.error_response("Failed to download current image")

            # Step 8: Call GPT-Image-2 Edit API
            print(f"[EDIT] Calling GPT-Image-2 edit API...")

            # Read the REAL current dimensions directly from the image bytes we just
            # downloaded — draft.image_specs can be missing (older drafts predate this
            # field, or the draft was created via a path that never set it) or stale,
            # and width/height each independently falling back to 1024 turned every
            # such edit into a square image, silently discarding whatever the original
            # aspect ratio actually was. Live-confirmed: every edit in prod's logs
            # showed "Original size: 1024x1024" regardless of the post's real shape.
            # The downloaded bytes are always authoritative, unlike a database field.
            from PIL import Image as _PILImageProbe
            original_width, original_height = _PILImageProbe.open(io.BytesIO(image_bytes)).size

            # GPT-Image-2 requires dimensions divisible by 16
            # Round to nearest multiple of 16 to maintain aspect ratio
            def round_to_16(n):
                return ((n + 15) // 16) * 16

            target_width = round_to_16(original_width)
            target_height = round_to_16(original_height)
            size = f"{target_width}x{target_height}"

            print(f"[EDIT] Original size: {original_width}x{original_height}")
            print(f"[EDIT] Target size (rounded to 16): {size}")

            # The edit API sometimes redraws or hallucinates a different logo when
            # it touches nearby elements (e.g. a text_edit rewriting a headline can
            # sweep up the logo's wordmark too, live-confirmed producing a totally
            # different brand's logo in the output) — PRESERVE_BLOCK/text-edit
            # prompt now say not to, but that's advisory, not guaranteed. So, same
            # as the original generation path, deterministically re-composite the
            # REAL logo back on top after editing rather than trust the model drew
            # it correctly. Scoped via the draft's own stamped brand_id (set at
            # generation time by generate_content's per-brand isolation tagging)
            # so this can never pull a different brand's logo onto this draft.
            logo_url = logo_position = logo_size = None
            try:
                from .brand_profile_service import BrandProfileService
                profile_result = await BrandProfileService.get(user_id, db, brand_id=draft.get("brand_id"))
                profile = (profile_result.get("responseData") or {}) if profile_result.get("status") else {}
                logo_url = (profile or {}).get("logo_url") or None
                logo_position = (profile or {}).get("logo_position", "bottom_right")
                logo_size = (profile or {}).get("logo_size", "small")
            except Exception as e:
                print(f"[EDIT] Could not fetch brand logo for re-composite: {e}")

            # The logo may not actually be sitting at the brand's default spot
            # any more — generation's own smart placement or a manual Move
            # Logo drag can have moved it elsewhere. Clearing the DEFAULT
            # corner when the logo is really somewhere else leaves the real
            # one untouched for the edit model to redraw/duplicate, while a
            # fresh one gets pasted at the new corner afterward — two logos.
            # The draft's own saved placement (set by generation or the last
            # edit/move) is the source of truth for where it actually is now.
            current_logo_placement = (
                slides[slide_index].get("logo_placement") if slide_index is not None
                else draft.get("logo_placement")
            )
            if current_logo_placement:
                logo_position = current_logo_placement.get("position") or logo_position
                logo_size = current_logo_placement.get("logo_size") or logo_size

            # Cleanest path, when this post kept its logo-free background and the exact box
            # its logo sits in (everything generated since Move Logo shipped): edit THAT
            # background, so the edit model never sees a logo it could redraw or duplicate,
            # then paste the real logo back at the very same spot and size. Only when that
            # isn't available (older posts) or fails do we fall back to clearing the logo's
            # region on the composite image and re-placing it afterwards.
            async def _produce(_prompt: str, _quality: str = "medium"):
                edit_result = None
                saved_background = (
                    slides[slide_index].get("background_image_url") if slide_index is not None
                    else draft.get("background_image_url")
                )
                saved_box = current_logo_placement or {}
                if logo_url and saved_background and all(
                    isinstance(saved_box.get(k), (int, float)) for k in ("x", "y", "width", "height")
                ):
                    try:
                        bg_bytes = await ImageEditingService._download_image(saved_background)
                        if bg_bytes:
                            clean = await ImageEditingService._call_edit_api(
                                image_bytes=bg_bytes,
                                prompt=_prompt,
                                quality=_quality,
                                size=size,
                                exact_dimensions=(original_width, original_height),
                                logo_url=None,
                            )
                            if clean and clean.get("image_url"):
                                from .image_content_service import ImageContentService
                                from app.utils.s3_upload import upload_base64
                                relogo_b64 = await ImageContentService.composite_logo_at_position(
                                    clean["image_url"], logo_url,
                                    int(saved_box["x"]), int(saved_box["y"]),
                                    int(saved_box["width"]), int(saved_box["height"]),
                                )
                                final_url = await upload_base64(
                                    f"data:image/webp;base64,{relogo_b64}", folder="uri-social/content-drafts"
                                )
                                edit_result = {
                                    "image_url": final_url,
                                    "background_image_url": clean["image_url"],
                                    "logo_placement": {**saved_box},
                                }
                                print("[EDIT] Edited the logo-free background and re-placed the logo at its saved spot")
                    except Exception as _clean_e:
                        print(f"[EDIT] Logo-free edit path failed, falling back: {_clean_e}")
                        edit_result = None

                if edit_result is None:
                    edit_result = await ImageEditingService._call_edit_api(
                        image_bytes=image_bytes,
                        prompt=_prompt,
                        quality=_quality,
                        size=size,
                        exact_dimensions=(original_width, original_height),
                        logo_url=logo_url,
                        logo_position=logo_position,
                        logo_size=logo_size,
                        logo_box=current_logo_placement,
                        platform=draft.get("platform"),
                    )

                return edit_result

            edit_result = await _produce(edit_prompt)
            if edit_result and text_changes:
                # Check the new picture really shows the changes; if not, one more try with the misses named.
                try:
                    from . import image_text
                    still = image_text.missed(await image_text.read(edit_result["image_url"]), text_changes)
                    # Retry at HIGH quality, up to twice. Prod, 24 Dec 2026 (Macariusville): medium quality redrew
                    # "macsrius" on every try; on the same picture high quality wrote "macarius" in 2 of 2.
                    for _try in (2, 3):
                        if not still:
                            break
                        print(f"[EDIT] Text edit missed {still}; try {_try} at high quality", flush=True)
                        again = await _produce(ImageEditingService.build_text_edit_prompt(
                            feedback, image_text.changes_block(text_changes, still)), "high")
                        if not again:
                            continue
                        left = image_text.missed(await image_text.read(again["image_url"]), text_changes)
                        print(f"[EDIT] Try {_try} missed {left}", flush=True)
                        if len(left) <= len(still):
                            edit_result, still = again, left
                except Exception as _check_e:
                    print(f"[EDIT] Couldn't check the text edit: {_check_e}", flush=True)

            if not edit_result:
                return UriResponse.error_response("Image edit API call failed")

            edited_image_url = edit_result["image_url"]
            new_background_url = edit_result.get("background_image_url")
            new_logo_placement = edit_result.get("logo_placement")

            # Step 9: Save NEW version to history
            new_version = current_version + 1
            await ImageEditingService.save_image_version(
                db=db,
                draft_id=actual_draft_id,
                version_number=new_version,
                image_url=edited_image_url,
                edit_category=edit_category,
                edit_feedback=feedback,
                slide_index=slide_index,
            )

            # Step 10: Update draft with new image
            # _call_edit_api now returns a logo-free background + the exact
            # placement the logo landed in (same shape generation saves),
            # the same way a regeneration does — so Move Logo keeps working
            # after a text/style/content edit instead of going dark. Only
            # fall back to clearing them (no brand logo on this draft, or
            # the re-composite step failed) rather than pointing Move Logo
            # at a background that predates this edit.
            if slide_index is not None:
                update_data = {
                    f"slides.{slide_index}.image_url": edited_image_url,
                    f"slides.{slide_index}.image_version": new_version,
                    f"slides.{slide_index}.background_image_url": new_background_url if new_logo_placement else None,
                    f"slides.{slide_index}.logo_placement": new_logo_placement,
                    "updated_at": datetime.utcnow()
                }
                count_field = f"slides.{slide_index}.content_edit_count"
            else:
                update_data = {
                    "image_url": edited_image_url,
                    "image_version": new_version,
                    "background_image_url": new_background_url if new_logo_placement else None,
                    "logo_placement": new_logo_placement,
                    "updated_at": datetime.utcnow()
                }
                count_field = "content_edit_count"

            # Increment content_edit_count if this is a content edit
            if edit_category == 'content_edit':
                update_data[count_field] = content_edit_count + 1

                # Deduct credit if this is 2nd+ content edit
                if content_edit_count >= 1:
                    await credit_service.deduct_credit(
                        user_id=user_id,
                        campaign_id=actual_draft_id,
                        reason="image_edit"
                    )

            await db["content_drafts"].update_one(
                {"$or": [{"id": draft_id}, {"draft_id": draft_id}]},
                {"$set": update_data}
            )

            # Step 11: Return success with confirmation message
            print(f"[EDIT] Success! Category: {edit_category}, Version: {new_version}")

            credits_used = 1 if (edit_category == 'content_edit' and content_edit_count >= 1) or edit_category == 'full_redesign' else 0

            return UriResponse.get_single_data_response("edit_complete", {
                "image_url": edited_image_url,
                "version": new_version,
                "edit_category": edit_category,
                "slide_index": slide_index,
                "logo_placement": new_logo_placement,
                "message": ImageEditingService.get_edit_confirmation_message(edit_category, feedback),
                "credit_charged": credits_used > 0,
                "credits_consumed": credits_used
            })

        except Exception as e:
            print(f"[EDIT] Error: {e}")
            return UriResponse.error_response(f"Image edit failed: {str(e)}")

    @staticmethod
    async def _download_image(image_url: str) -> Optional[bytes]:
        """
        Download image from URL or decode from base64
        """
        try:
            if image_url.startswith("data:"):
                # Base64 data URL
                import re
                match = re.match(r"data:[^;]+;base64,(.+)", image_url, re.DOTALL)
                if match:
                    return base64.b64decode(match.group(1))
                return None

            elif image_url.startswith("/static/"):
                # Local file path
                import os
                file_path = f"/app{image_url}"
                if os.path.exists(file_path):
                    with open(file_path, "rb") as f:
                        return f.read()
                return None

            else:
                # External URL
                async with httpx.AsyncClient(timeout=20) as client:
                    response = await client.get(image_url)
                    if response.status_code == 200:
                        return response.content
                return None

        except Exception as e:
            print(f"[EDIT] Error downloading image: {e}")
            return None

    @staticmethod
    async def _call_edit_api(
        image_bytes: bytes,
        prompt: str,
        size: str = "1024x1024",
        exact_dimensions: Optional[tuple] = None,
        logo_url: Optional[str] = None,
        logo_position: Optional[str] = None,
        logo_size: Optional[str] = None,
        logo_box: Optional[Dict[str, Any]] = None,
        platform: Optional[str] = None,
        quality: str = "medium",
    ) -> Optional[Dict[str, Any]]:
        """
        Call OpenAI images.edit API with GPT-Image-2
        PRD Section 4.3 Step 7: Call GPT Image 2 Edit API

        Returns {"image_url", "background_image_url", "logo_placement"} — the
        same shape generation/regeneration save, so a caller can keep Move
        Logo working after an edit instead of discarding it. background_url
        and logo_placement are None when there's no brand logo involved.
        None (not a dict) on outright failure.
        """
        try:
            from PIL import Image
            import asyncio

            # Convert to PNG format (required by edit API)
            image = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
            source_w, source_h = image.size

            # Resize to target size
            target_w, target_h = map(int, size.split("x"))
            image = image.resize((target_w, target_h), Image.LANCZOS)

            # The logo's saved box (logo_box) is in the source image's pixels; scale it to the
            # resized one so clear_logo_region wipes where the logo really is.
            scaled_logo_box = None
            if logo_box and all(isinstance(logo_box.get(k), (int, float)) for k in ("x", "y", "width", "height")):
                sx, sy = target_w / source_w, target_h / source_h
                scaled_logo_box = {
                    "x": logo_box["x"] * sx, "y": logo_box["y"] * sy,
                    "width": logo_box["width"] * sx, "height": logo_box["height"] * sy,
                }

            loop = asyncio.get_running_loop()

            # Inpaint away whatever is currently in the logo's badge rectangle
            # (almost always the brand logo baked in by the original generation
            # pass) BEFORE this image goes to the edit model. Sending it with
            # the old logo still in the pixels means the edit model treats
            # that logo as real content to preserve or redraw — which is how
            # an edit ends up distorting or duplicating it instead of the
            # deterministic re-paste below cleanly replacing it.
            if logo_url:
                from app.agents.social_media_manager.services.image_content_service import ImageContentService
                image = await loop.run_in_executor(
                    None,
                    lambda: ImageContentService.clear_logo_region(
                        image, logo_url, logo_position or "bottom_right", logo_size or "small",
                        box=scaled_logo_box,
                    )
                )

            # Save to PNG buffer
            png_buffer = io.BytesIO()
            image.save(png_buffer, format="PNG")
            png_buffer.seek(0)

            print(f"[EDIT] Calling OpenAI images.edit (size={size})")

            # Call edit API in executor (blocking call)
            response = await loop.run_in_executor(
                None,
                lambda: openai_client.images.edit(
                    model=ai_models.IMAGE_EDIT,
                    image=("image.png", png_buffer, "image/png"),
                    prompt=prompt,
                    n=1,
                    size=size,
                    quality=quality,
                )
            )

            # Get base64 image from response
            if hasattr(response.data[0], 'b64_json') and response.data[0].b64_json:
                b64_data = response.data[0].b64_json
            elif hasattr(response.data[0], 'url'):
                # Download from URL and convert to base64
                async with httpx.AsyncClient() as client:
                    img_response = await client.get(response.data[0].url)
                    b64_data = base64.b64encode(img_response.content).decode()
            else:
                return None

            # Upload to Cloudinary for permanent CDN storage
            from app.utils.s3_upload import upload_bytes, upload_base64

            print(f"🔄 Uploading EDITED image to Cloudinary...")
            # Convert to WebP bytes for efficient storage
            edited_image = Image.open(io.BytesIO(base64.b64decode(b64_data))).convert("RGB")

            # Resize to exact target dimensions if provided
            # (OpenAI returns rounded-to-16 dimensions, we need exact platform specs like 1080×1350)
            if exact_dimensions:
                exact_w, exact_h = exact_dimensions
                edit_w, edit_h = edited_image.size
                if (edit_w, edit_h) != (exact_w, exact_h):
                    print(f"🔄 Resizing edited image from {edit_w}×{edit_h} to {exact_w}×{exact_h} (exact platform dimensions)")
                    edited_image = edited_image.resize((exact_w, exact_h), Image.LANCZOS)

            # Deterministically re-composite the REAL brand logo on top, exactly
            # like the original generation path does — never trust the edit model
            # to have preserved (or correctly redrawn) it. See the caller for why.
            # Uses the CV-busyness-ranked smart overlay (not a blind fixed
            # corner) since the edit may have moved text/content around from
            # where it was on the pre-edit image, and hands back exactly where
            # it landed plus the logo-free background, so the caller can save
            # both the same way generation does and keep Move Logo alive.
            background_url = None
            logo_placement = None
            if logo_url:
                from app.agents.social_media_manager.services.image_content_service import ImageContentService
                pre_logo_buffer = io.BytesIO()
                edited_image.save(pre_logo_buffer, format="PNG")
                pre_logo_b64 = base64.b64encode(pre_logo_buffer.getvalue()).decode()

                try:
                    background_url = await upload_base64(
                        f"data:image/png;base64,{pre_logo_b64}", folder="uri-social/content-draft-backgrounds"
                    )
                except Exception as _bg_e:
                    print(f"⚠️  background image upload failed for edited image: {_bg_e}")
                    background_url = None

                relogo_b64, chosen_position, chosen_geometry = await ImageContentService.overlay_logo_smart(
                    pre_logo_b64, logo_url, logo_size or "small",
                    preferred_position=logo_position or "bottom_right",
                    return_placement=True,
                    platform=platform,
                )
                edited_image = Image.open(io.BytesIO(base64.b64decode(relogo_b64))).convert("RGB")
                if chosen_geometry and background_url:
                    logo_placement = {**chosen_geometry, "position": chosen_position, "logo_size": logo_size or "small"}
                else:
                    background_url = None

            webp_buffer = io.BytesIO()
            edited_image.save(webp_buffer, format="WEBP", quality=95, method=6)
            webp_bytes = webp_buffer.getvalue()

            stored_url = await upload_bytes(webp_bytes, folder="uri-social/content-drafts", resource_type="image")
            print(f"☁️  ✅ CLOUDINARY EDIT UPLOAD SUCCESS!")
            print(f"   🔗 URL: {stored_url}")

            return {
                "image_url": stored_url,
                "background_image_url": background_url,
                "logo_placement": logo_placement,
            }

        except Exception as e:
            print(f"[EDIT] Edit API call failed: {e}")
            return None
