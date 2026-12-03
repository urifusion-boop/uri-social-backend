"""Test businesses for Jane's quality check.

Each one carries what a real workspace can give Jane: approved FAQs, a Brand Playbook, pages of
its website, its links, the names it uses for its products and assistant, and its goal in a sales
conversation. The grader judges every reply against ALL of it ("the facts"), whatever the engine
under test chose to read, so an engine that reads less is marked down for what it missed.

Uri Social is built from the real Uri workspace (FAQs and Playbook) and the live plans on
urisocial.com, December 2026. The other three are realistic Nigerian small businesses.
"""

URI_PRICING = (
    "Plans (monthly, billed in naira; dollar prices shown when paying in dollars): "
    "Starter Plan N30,000 ($26) with 45 credits a month, AI image generation, multi-platform formatting, email "
    "support. Growth Plan N45,000 ($38) with 75 credits, priority support and advanced analytics. Pro Plan N75,000 "
    "($64) with 130 credits and team collaboration. Agency Plan N120,000 ($101) with 220 credits, dedicated support "
    "and white-label options. Custom Plan: buy any number of credits at N667 per credit, no monthly commitment, all "
    "features included. Credits pay for AI work such as images, videos and ads. Onebox (the AI inbox) has its own "
    "plans: Starter N9,900/month for 300 AI conversations, Growth N19,900 for 1,000, Business N39,900 for 3,000, "
    "with a free trial of 100 conversations over 14 days."
)

BUSINESSES = {
    "uri": {
        "name": "Uri Social",
        "assistant_names": ["Jane", "URI", "Onebox"],
        "faqs": [
            ("What is Uri Social?", "Uri Social is a sales and marketing tool that helps businesses improve customer "
             "acquisition through social media. We handle content creation, targeted ads and automated replies to "
             "your customers, all in one place."),
            ("Which platforms does Uri Social work with?", "You can publish to Instagram, Facebook, LinkedIn and "
             "TikTok. Ads run on Instagram and Facebook (Meta) and on TikTok. The customer inbox covers Instagram and "
             "Facebook messages and comments."),
            ("Can Uri Social run ads for my business?", "Yes. Tell Jane what you want to promote, your budget and "
             "where people should go (your website or WhatsApp). She plans the campaign, writes the ad copy and "
             "creates the visuals, and you approve before anything runs."),
            ("How do I get started?", "Create an account at urisocial.com, add your brand details, then connect your "
             "social accounts in Connected Accounts. After that you can create content and campaigns."),
            ("Can Uri Social reply to my customers' messages?", "Yes. Uri's Onebox feature reads messages and "
             "comments from your connected Instagram and Facebook accounts and replies using the answers you have "
             "approved. Anything it isn't sure about is passed to you."),
            ("How do I speak to a person?", "Send us your question here and a member of the team will get back to "
             "you as soon as possible."),
        ],
        "profile": {
            "brand_name": "Uri Social",
            "product_description": "Uri is an AI-powered sales and marketing platform built to help African "
            "businesses attract customers and grow revenue. It combines market intelligence, content creation, "
            "advertising, customer communication, lead follow-up, and performance learning in one platform.",
            "price_range": "N15,000 to N100,000",
            "website": "www.urisocial.com",
            "customer_location": "Africa",
            "why_customers_choose_us": "Affordable and Business Impact driven",
            "unique_selling_proposition": "Jane helps African businesses go from content creation to consistent "
            "execution and customer acquisition in one platform.",
            "ideal_customer_profile": "A 25-45-year-old African SME founder, business owner or marketing lead "
            "running a growing consumer or service business who needs consistent, professional social media "
            "content and lead generation but lacks the time, skills or budget for an in-house marketing team.",
            "customer_objections": ["Can AI really understand my brand?", "Will the content look good?",
                                    "Why should I pay when I can do this myself?"],
            "customer_needs": ["easy content management", "social media marketing",
                               "customer acquisition through social media"],
            "industry": "Content Creation and Marketing",
            "primary_goal": "Drive Sales",
        },
        "website_pages": [
            {"title": "Pricing", "url": "https://urisocial.com/pricing", "text": URI_PRICING},
            {"title": "Meet Jane", "url": "https://urisocial.com/jane", "text":
             "Jane is Uri Social's AI growth manager. She lives inside your Uri Social account: sign up at "
             "urisocial.com, open Campaign Manager and click Create Campaign, and Jane asks what you want to "
             "promote, your budget and where people should go. She builds the plan, the audience, the ad copy and "
             "the visuals; you approve and launch. Jane also creates posts in Content Studio, answers your customers "
             "in Messaging (Onebox) and reports what is working in Performance. There is no separate app to "
             "download: Jane is part of every Uri Social plan."},
            {"title": "Features", "url": "https://urisocial.com/features", "text":
             "Content Studio: AI posts, carousels, videos and images in your brand's look, scheduled to Instagram, "
             "Facebook, LinkedIn and TikTok. Campaign Manager: Jane plans and runs ads on Meta (Facebook and "
             "Instagram) and TikTok, with suggested budgets and several ad styles to choose from. Messaging "
             "(Onebox): one inbox for Instagram and Facebook messages and comments, with AI replies, orders and a "
             "products and services catalog. WhatsApp messaging is coming soon. Market Intelligence: what people "
             "in your market are talking about. Performance: results across your accounts."},
            {"title": "Ads FAQ", "url": "https://urisocial.com/ads", "text":
             "Ad budgets are paid into your Uri ad wallet in naira and spent on Meta or TikTok; there is no minimum "
             "beyond what Meta and TikTok require (from about N5,000 for a short campaign). Ads can send people to "
             "your website, WhatsApp, Instagram or Messenger. You can run an existing post as an ad. Jane never "
             "launches anything without your approval. A free ad audit is available on urisocial.com/ads."},
        ],
        "links": {"signup": "https://urisocial.com/signup", "pricing": "https://urisocial.com/pricing",
                  "website": "https://urisocial.com", "ads_audit": "https://urisocial.com/ads"},
        "goal": "Get interested people to sign up at urisocial.com/signup (or try a plan), after understanding what "
                "they want to grow.",
    },
    "ada": {
        "name": "Ada Couture",
        "assistant_names": [],
        "faqs": [
            ("Where are you located?", "Our studio is at 14 Admiralty Way, Lekki Phase 1, Lagos. Visits by "
             "appointment, Monday to Saturday, 10am to 6pm."),
            ("Do you deliver?", "Yes. Lagos delivery takes 1-2 days and costs N3,500 (free over N60,000). "
             "Other states take 3-5 days via GIG Logistics at N6,000."),
            ("What sizes do you have?", "UK 6 to 20 in all ready-to-wear pieces. Custom sizing is available for "
             "made-to-order pieces."),
            ("How do I pay?", "Bank transfer to Ada Couture Ltd (Zenith Bank) or pay with card via our website "
             "checkout. We don't accept pay on delivery."),
            ("Can I return an item?", "Unworn items with tags can be exchanged within 7 days. We don't give cash "
             "refunds except for faulty items."),
        ],
        "profile": {
            "brand_name": "Ada Couture",
            "product_description": "Ada Couture makes modern Nigerian womenswear: Ankara and adire dresses, two-piece "
            "sets and occasion wear, ready-to-wear and made-to-order.",
            "price_range": "N25,000 to N180,000",
            "website": "www.adacouture.ng",
            "customer_location": "Lagos and across Nigeria",
            "why_customers_choose_us": "Quality tailoring, bold prints and fast delivery",
        },
        "website_pages": [
            {"title": "Shop", "url": "https://adacouture.ng/shop", "text":
             "Ready-to-wear: Ife Ankara wrap dress N38,000 (sizes UK 6-20; colours: blue print, orange print). "
             "Bisi adire two-piece set N45,000. Kemi bubu kaftan N32,000 (one size, fits UK 8-18). Made-to-order: "
             "Owambe lace gown from N120,000, ready in 10-14 days after measurements. Gift cards from N20,000."},
            {"title": "Made to order", "url": "https://adacouture.ng/custom", "text":
             "Book a fitting at the Lekki studio or send your measurements by WhatsApp. A 60% deposit starts "
             "production; the balance is paid before delivery. Rush orders (5-7 days) add N25,000."},
        ],
        "links": {"shop": "https://adacouture.ng/shop", "whatsapp": "https://wa.me/2348031234567"},
        "goal": "Help the customer choose a piece and order it (shop link or WhatsApp for made-to-order).",
    },
    "mamat": {
        "name": "Mama T's Kitchen",
        "assistant_names": [],
        "faqs": [
            ("What are your opening hours?", "We cook Monday to Saturday, 9am to 9pm, and Sunday 12pm to 8pm."),
            ("Where do you deliver?", "We deliver within Surulere, Yaba, Ebute Metta and Lagos Island. Delivery is "
             "N1,500 to Surulere and Yaba and N2,500 to Ebute Metta and Lagos Island. Orders arrive in 45-75 "
             "minutes."),
            ("How do I order?", "Send your order here or on WhatsApp with your address, then pay by transfer. We "
             "start cooking once payment is confirmed."),
        ],
        "profile": {
            "brand_name": "Mama T's Kitchen",
            "product_description": "Home-style Nigerian food in Surulere, Lagos: jollof, fried rice, soups and "
            "swallow, grills, and party trays for events.",
            "price_range": "N3,500 to N85,000",
            "customer_location": "Surulere and central Lagos",
        },
        "website_pages": [
            {"title": "Menu", "url": "https://mamatskitchen.ng/menu", "text":
             "Jollof rice with chicken N4,500; Fried rice with turkey N5,500; Ofada rice and ayamase N5,000; "
             "Egusi soup with pounded yam N6,000; Efo riro with semo N5,500; Peppered goat meat (plate) N3,500; "
             "Small chops box (20 pieces) N8,000. Party trays (serves 15-20): jollof N55,000, fried rice N60,000, "
             "mixed tray N85,000 (order 48 hours ahead). Vegetarian: vegetable fried rice N4,000, beans and plantain "
             "N3,500. We don't serve pork."},
        ],
        "links": {"menu": "https://mamatskitchen.ng/menu", "whatsapp": "https://wa.me/2348091112233"},
        "goal": "Take the order: what they want, quantity and delivery address, then send payment details.",
    },
    "glow": {
        "name": "Glow Haven Spa",
        "assistant_names": ["Glow Assistant"],
        "faqs": [
            ("Where are you?", "Plot 7, Gana Street, Maitama, Abuja."),
            ("What are your hours?", "Tuesday to Sunday, 9am to 8pm. Closed on Mondays."),
            ("How do I book?", "Book online at glowhaven.ng/book or send the service, date and time here and we'll "
             "confirm. A N5,000 deposit holds the slot."),
            ("What is your cancellation policy?", "Free cancellation up to 24 hours before. Later cancellations "
             "lose the deposit."),
        ],
        "profile": {
            "brand_name": "Glow Haven Spa",
            "product_description": "A day spa in Maitama, Abuja: massages, facials, manicures and pedicures, and "
            "couples packages.",
            "price_range": "N15,000 to N95,000",
            "customer_location": "Abuja",
        },
        "website_pages": [
            {"title": "Services and prices", "url": "https://glowhaven.ng/services", "text":
             "Swedish massage 60 min N25,000, 90 min N35,000. Deep tissue massage 60 min N30,000. Hot stone "
             "massage 75 min N38,000. Signature facial N22,000; Hydrating facial N28,000. Manicure N10,000, "
             "pedicure N15,000, mani-pedi N22,000. Couples package (2 x 60 min massage + steam) N65,000. Bridal "
             "package N95,000. Gift vouchers available. Female and male therapists available on request."},
        ],
        "links": {"booking": "https://glowhaven.ng/book"},
        "goal": "Book the customer in: service, date and time, then the booking link or confirm by message.",
    },
}


def facts_text(business_id: str) -> str:
    """Everything true about the business, for the grader."""
    b = BUSINESSES[business_id]
    p = b["profile"]
    lines = [f"BUSINESS: {b['name']}"]
    if b.get("assistant_names"):
        lines.append("Names the business uses for its products/assistant (not people): " + ", ".join(b["assistant_names"]))
    lines.append("FAQS:")
    lines += [f"- Q: {q} A: {a}" for q, a in b["faqs"]]
    lines.append("BRAND PLAYBOOK:")
    for k, v in p.items():
        lines.append(f"- {k}: {'; '.join(v) if isinstance(v, list) else v}")
    lines.append("WEBSITE PAGES:")
    lines += [f"- {pg['title']} ({pg['url']}): {pg['text']}" for pg in b.get("website_pages", [])]
    if b.get("links"):
        lines.append("LINKS: " + ", ".join(f"{k}: {v}" for k, v in b["links"].items()))
    if b.get("goal"):
        lines.append("GOAL IN SALES CONVERSATIONS: " + b["goal"])
    if b["name"] == "Uri Social":
        lines.append("NOTE: the Playbook's price range (N15,000 to N100,000) is out of date; the website's pricing "
                     "page is current.")
    return "\n".join(lines)
