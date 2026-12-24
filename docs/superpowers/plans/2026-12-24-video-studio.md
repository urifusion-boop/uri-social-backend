# Video Studio Implementation Plan

**Goal:** A new "Studio" tab in the video section, matching Efeazy's video functions in URI's own style. Generate Videos and Edit Videos stay as they are.

**Architecture:** Every Studio clip is a one-scene job on the existing video engine (`run_job_and_settle`), so credits, refunds, slow clips and restart recovery are shared. New code lives in `video_studio_service.py`, `video_studio_assets.py`, `video_studio_router.py` and `src/components/app/workspace/studio/`.

## Decisions
- Approved by the owner: Quick Clip and Advert modes, then characters, locations, edit and extend; own colours; no model names; a separate tab for now.
- 480p and 720p at the existing prices. 1080p stays off until it has a price.
- Shape: 9:16, 1:1, 16:9, 4:3, 3:4, or "match my photo". Length 3 to 15 seconds a clip.
- Text, image and reference clips use Wan 3.0 and the `complex_cinematic` price row. Edit and extend use Gemini Omni Flash and the `high_quality` row. **Edit/extend prices are a proposal.**
- A character or location drawn by AI costs 1 credit (proposal); uploading a photo is free. Advert scripts are free.
- Media URLs from the client must be in our own bucket (the server fetches them).
- Studio outcomes are refused on the public storyboard endpoint, whose storyboard the client controls.
- Hidden behind the `video_studio` feature switch on production.

## Tasks
1. Studio routes, prices, request building, engine branch. Tests: every mode's request, price per mode, storyboard endpoint refuses studio outcomes.
2. Endpoints: options, quote, clips, job, videos, upload, transcribe, finish.
3. Adverts: plan (script to review), styles. Characters and locations: list, create, delete.
4. Extend returns the whole video whether the provider sends the whole or only the new part.
5. Frontend tab: Quick Clip, Advert, Edit, Extend, library pickers, recent videos.
6. Full backend tests, frontend typecheck, lint and build, browser check.

## Review focus
- Speech too long for the clip: refused before charging, with the number of words that fit.
- A failed clip: refunded, with a plain message that names no provider.
- Double click on Generate: one job, one charge.
- A video over 15 seconds sent to Edit: refused before charging.
- Someone else's job, character or an outside URL: refused.
