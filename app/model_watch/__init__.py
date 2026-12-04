"""Monthly check that none of the AI models Uri Social calls is retired or about to be.

OpenAI and Google switch models off on published dates (gpt-5 on 11 Dec 2026, gpt-4o on
14 Jan 2027, ...). When a model goes, every feature that names it fails at once. This module
lists every model our code and services name, checks each one against the providers' own
deprecation pages and model lists, and tells the admins: a report email each month, an Admin
dashboard alert when something needs doing, and an "AI models" tab that shows the latest report.

    inventory.py  which models we use, and where
    sources.py    the providers' deprecation pages and model lists
    check.py      build, store and send the report
    router.py     admin endpoints (/api/admin/model-retirements)
"""
