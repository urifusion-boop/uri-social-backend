"""
V3 Toggle Endpoint
Turns the V3 prompt system on or off for a user (brand_profiles.use_v3_prompts)
and reports its current state.
"""

from fastapi import APIRouter, Depends, HTTPException
from datetime import datetime

from app.database import get_db
from app.dependencies import get_current_user
from app.domain.responses.uri_response import UriResponse
from app.services.PostHogService import track_event


router = APIRouter(prefix="/v3", tags=["V3 Production"])


@router.post("/toggle")
async def toggle_v3_for_user(
    enabled: bool,
    current_user: dict = Depends(get_current_user),
    db = Depends(get_db),
):
    """
    Enable or disable V3 prompt system for this user.
    Sets brand_profile.use_v3_prompts flag.

    Args:
        enabled: true to use V3, false to use V2 (production)

    Returns:
        {"use_v3_prompts": true/false}
    """
    try:
        user_id = current_user.get("userId") or current_user.get("user_id")

        # Update brand profile
        result = await db["brand_profiles"].update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "use_v3_prompts": enabled,
                    "v3_enabled_at": datetime.utcnow() if enabled else None,
                }
            },
            upsert=False
        )

        if result.matched_count == 0:
            raise HTTPException(status_code=404, detail="Brand profile not found. Complete onboarding first.")

        # Track in PostHog
        track_event(user_id, "v3_toggle_changed", {
            "enabled": enabled,
            "action": "enabled" if enabled else "disabled"
        })

        print(f"[V3 TOGGLE] User {user_id} {'enabled' if enabled else 'disabled'} V3 prompts")

        return UriResponse.get_single_data_response("v3_toggle", {
            "use_v3_prompts": enabled,
            "message": f"V3 prompt system {'enabled' if enabled else 'disabled'} successfully!",
            "info": "Your next image generations will use the " + ("V3 10-block" if enabled else "V2 6-section") + " prompt system."
        })

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to toggle V3: {str(e)}")


@router.get("/status")
async def get_v3_status(
    current_user: dict = Depends(get_current_user),
    db = Depends(get_db),
):
    """
    Check if V3 is enabled for the current user.

    Returns:
        {
            "use_v3_prompts": true/false,
            "prompt_system": "V3 10-Block" or "V2 6-Section"
        }
    """
    try:
        user_id = current_user.get("userId") or current_user.get("user_id")

        brand_profile = await db["brand_profiles"].find_one({"user_id": user_id})

        if not brand_profile:
            raise HTTPException(status_code=404, detail="Brand profile not found")

        use_v3 = brand_profile.get("use_v3_prompts", False)

        return UriResponse.get_single_data_response("v3_status", {
            "use_v3_prompts": use_v3,
            "prompt_system": "V3 10-Block" if use_v3 else "V2 6-Section",
            "message": f"Currently using {('V3' if use_v3 else 'V2')} prompt system"
        })

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get V3 status: {str(e)}")
