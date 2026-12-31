import os
from dataclasses import dataclass

TRIAL_DAYS = 7
TRIAL_MESSAGES_LIMIT = 150
# Original file bytes in decimal MB. None disables new uploads.
TRIAL_RAG_FILE_BYTES_LIMIT: int | None = 10_000_000
TRIAL_RAG_PER_FILE_BYTES_LIMIT: int | None = 10_000_000


@dataclass
class Plan:
    name: str
    stripe_price_id: str
    messages_limit: int | None
    users_limit: int | None
    whatsapp_numbers_limit: int | None
    has_reviews: bool
    has_rag: bool
    price_monthly_eur: int
    stripe_price_id_yearly: str = ""
    rag_file_bytes_limit: int | None = None
    rag_per_file_bytes_limit: int | None = None


PLANS: dict[str, Plan] = {
    "starter": Plan(
        name="Essenziale",
        stripe_price_id=os.getenv("STRIPE_PRICE_STARTER", ""),
        messages_limit=500,
        users_limit=1,
        whatsapp_numbers_limit=1,
        has_reviews=False,
        has_rag=True,
        price_monthly_eur=29,
        rag_file_bytes_limit=50_000_000,
        rag_per_file_bytes_limit=10_000_000,
        stripe_price_id_yearly=os.getenv("STRIPE_PRICE_STARTER_YEARLY", ""),
    ),
    "pro": Plan(
        name="Crescita",
        stripe_price_id=os.getenv("STRIPE_PRICE_PRO", ""),
        messages_limit=2000,
        users_limit=3,
        whatsapp_numbers_limit=1,
        has_reviews=True,
        has_rag=True,
        price_monthly_eur=69,
        rag_file_bytes_limit=200_000_000,
        rag_per_file_bytes_limit=20_000_000,
        stripe_price_id_yearly=os.getenv("STRIPE_PRICE_PRO_YEARLY", ""),
    ),
    "business": Plan(
        name="Scala",
        stripe_price_id=os.getenv("STRIPE_PRICE_BUSINESS", ""),
        messages_limit=10000,
        users_limit=None,
        whatsapp_numbers_limit=None,
        has_reviews=True,
        has_rag=True,
        price_monthly_eur=149,
        rag_file_bytes_limit=500_000_000,
        rag_per_file_bytes_limit=20_000_000,
        stripe_price_id_yearly=os.getenv("STRIPE_PRICE_BUSINESS_YEARLY", ""),
    ),
}


def get_plan(plan_slug: str) -> Plan:
    if plan_slug not in PLANS:
        raise ValueError(f"Unknown plan: {plan_slug}. Valid: {list(PLANS.keys())}")
    return PLANS[plan_slug]
