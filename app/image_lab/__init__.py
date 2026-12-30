"""Admin "Image test" page: one request, two image models, side by side.

An admin types the instructions, optionally adds up to four reference pictures (a product photo, a logo),
picks a shape and which models to run. GPT (the models Uri uses now, through app/core/ai_models.py) and
Seedream 5.5 (app/core/seedream.py) get exactly the same request at the same time. Both pictures, their cost
and their time are saved, and the admin can say which one is better, so the team builds up a tally.

Nothing here changes which model customers get. Runs are capped per day (IMAGE_LAB_DAILY_LIMIT) because
every GPT picture uses OpenAI credit.

    service.py   runs a test, saves it, keeps the tally
    router.py    /api/admin/image-lab (admin only)
"""
