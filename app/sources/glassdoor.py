import re
from collections.abc import Iterable
from typing import Any

import httpx

from app.companies.normalization import normalize_company_name

# The Apify REST API is called directly rather than through the `apify_client` package.
# One less dependency, and the sync endpoint is a single POST.
APIFY_RUN_SYNC_ENDPOINT = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
GLASSDOOR_ACTOR = "burbn~glassdoor-company-search"
DEFAULT_DOMAIN = "www.glassdoor.co.in"

# Each actor run is billed per event. Kept here so the cost of a refresh is visible in code
# and not only in the Apify dashboard. Verified against real runs on 2026-09-09 and
# 2026-11-26. Apify's free $5 a month therefore covers about 50 runs.
COST_PER_RUN_USD = 0.10


class GlassdoorClient:
    def __init__(
        self,
        api_token: str,
        domain: str = DEFAULT_DOMAIN,
        timeout_seconds: float = 180.0,
    ):
        self.api_token = api_token
        self.domain = domain
        self.timeout_seconds = timeout_seconds

    def fetch_company_profile(self, company_name: str) -> dict[str, Any] | None:
        response = httpx.post(
            APIFY_RUN_SYNC_ENDPOINT.format(actor=GLASSDOOR_ACTOR),
            params={"token": self.api_token, "timeout": int(self.timeout_seconds)},
            json={"query": company_name, "limit": 1, "domain": self.domain},
            timeout=self.timeout_seconds + 20,
        )
        response.raise_for_status()
        items = response.json()
        if not isinstance(items, list) or not items:
            return None
        return items[0]


# Words that describe what a company does or where, not who it is. "Aon Risk Insurance
# Brokers India Private Limited" is the brand "Aon" plus these, and Glassdoor lists brands.
GENERIC_WORDS = {
    "india", "indian", "global", "international", "worldwide",
    "consulting", "consultancy", "consultants", "advisory", "associates", "management",
    "services", "service", "solutions", "technologies", "technology", "tech", "systems", "software",
    "group", "holdings", "enterprises", "industries", "ventures", "labs",
    "insurance", "brokers", "broker", "broking", "risk", "financial", "finance",
    "and", "the", "of",
}
# Brands shared by many unrelated businesses. "Tata" alone could be any of dozens of Tata
# companies, so a match on just this word needs other evidence (website or industry).
GROUP_NAMES = {
    "tata", "birla", "aditya", "reliance", "mahindra", "adani", "bajaj", "godrej", "hinduja",
    "jindal", "larsen", "murugappa", "essar", "bharti", "hdfc", "icici", "kotak", "axis", "sbi", "ola",
}
# Groups of related industry words, since our labels and Glassdoor's are worded differently
# ("Insurance" here, "Insurance Agencies & Brokerages" there).
INDUSTRY_GROUPS = {
    "insurance": ("insur", "broker"),
    "finance": ("bank", "lend", "nbfc", "financ", "credit", "capital market", "invest", "payment", "fintech"),
    "software": ("software", "saas", "information technology", "it services", "internet", "cloud", "data", "computer", "web"),
    "consulting": ("consult", "professional services", "advisory", "staffing", "hr "),
    "transport": ("logistic", "transport", "shipping", "freight", "courier", "delivery", "mobility"),
    "auto": ("auto", "vehicle", "motor"),
    "retail": ("retail", "commerce", "consumer"),
    "health": ("health", "pharma", "hospital", "medical", "biotech", "life science"),
    "education": ("educat", "ed-tech", "edtech", "school", "learning", "training"),
    "telecom": ("telecom", "wireless", "network"),
    "energy": ("energy", "power", "oil", "gas", "utilit", "renewable"),
    "manufacturing": ("manufactur", "industrial", "machinery", "semiconductor", "electronic", "hardware"),
    "media": ("media", "entertainment", "publishing", "broadcast"),
    "aviation": ("aviation", "airline", "airport", "aerospace"),
}
TWO_PART_SUFFIXES = {"co.in", "co.uk", "com.au", "co.jp", "com.sg", "org.in", "net.in", "gov.in", "ac.in"}


def brand_core(name: str) -> str:
    """The name with legal and generic words removed: "Aon Consulting Private Limited" -> "aon".
    Falls back to the whole name when nothing distinctive would be left."""
    tokens = normalize_company_name(name).split()
    core = [token for token in tokens if token not in GENERIC_WORDS]
    return " ".join(core or tokens)


def domain_label(website: str | None) -> str:
    """The name part of a website: "https://careers.cognizant.com/" -> "cognizant"."""
    host = re.sub(r"^[a-z]+://", "", (website or "").strip().lower()).split("/")[0].split(":")[0]
    parts = [part for part in host.split(".") if part and part != "www"]
    if len(parts) >= 3 and ".".join(parts[-2:]) in TWO_PART_SUFFIXES:
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else ""


def industry_groups(label: str | None) -> set[str]:
    text = f" {(label or '').lower()} "
    return {group for group, words in INDUSTRY_GROUPS.items() if any(word in text for word in words)}


def match_confidence(
    query: str,
    record: dict[str, Any],
    known_names: Iterable[str] = (),
    industry: str | None = None,
    website: str | None = None,
    accepted_ids: Iterable[Any] = (),
) -> tuple[str, str]:
    """Judge whether the returned profile is actually the company we asked for.

    The actor returns its top search hit with no verification, so a query for the Indian
    "Zepto" can come back as "Zepto (Mexico)". Attaching those ratings to the wrong company
    would silently corrupt the dataset, so every match is scored and low matches are not
    written onto the company record.

    Evidence, strongest first:
      - the same Glassdoor page we accepted for this company before (`accepted_ids`);
      - the same name, or one of the company's `known_names` (Ola Cabs is "Ola");
      - the same brand once generic words are dropped ("Aon Consulting Private Limited" and
        "Aon"), backed where possible by the website's name part (aon.com) or the industry.
    """
    returned_name = record.get("name") or ""
    normalized_query = normalize_company_name(query)
    normalized_result = normalize_company_name(returned_name)

    if not normalized_query or not normalized_result:
        return "low", "Company name missing from the Glassdoor result."

    if record.get("companyId") is not None and str(record.get("companyId")) in {str(i) for i in accepted_ids}:
        return "high", f"Returned '{returned_name}', the Glassdoor page already confirmed for this company."

    if normalized_query == normalized_result:
        return "high", "Returned name matches the query exactly."

    if normalized_result in {normalize_company_name(name) for name in known_names}:
        return "high", f"Returned '{returned_name}', one of the company's known names."

    query_brand, result_brand = brand_core(query), brand_core(returned_name)
    if query_brand and query_brand == result_brand:
        label = domain_label(record.get("website"))
        ours = domain_label(website)
        if label and (label == query_brand.replace(" ", "") or (ours and label == ours)):
            return "high", f"Returned '{returned_name}': same brand, and its website ({label}) matches."
        if ours and label and label != ours:
            return "low", f"Returned '{returned_name}': same brand, but a different website ({label}, ours {ours})."
        if industry_groups(industry) & industry_groups(record.get("industry")):
            return "medium", f"Returned '{returned_name}': same brand and a related industry."
        # "Tata" or a three-letter brand alone is too common to trust without other evidence;
        # the word-by-word check below then decides.
        if not (len(query_brand.split()) == 1 and (query_brand in GROUP_NAMES or len(query_brand) <= 3)):
            return "medium", f"Returned '{returned_name}': same brand once generic words are dropped."

    query_tokens = set(normalized_query.split())
    result_tokens = set(normalized_result.split())
    overlap = query_tokens & result_tokens

    if not overlap:
        return "low", f"Returned '{returned_name}', which shares no words with the query."

    # A result that adds words, such as a country qualifier, is a likely different entity.
    extra_tokens = result_tokens - query_tokens
    if overlap == query_tokens and extra_tokens:
        return (
            "low",
            f"Returned '{returned_name}', which adds '{' '.join(sorted(extra_tokens))}' "
            "and is probably a different entity.",
        )

    # A shortened name ("Tata Consultancy" for "Tata Consultancy Services") is usually the
    # same company, so it is judged more leniently than one carrying unfamiliar extra words.
    threshold = 0.75 if extra_tokens else 0.6
    coverage = len(overlap) / len(query_tokens)
    if coverage >= threshold:
        return "medium", f"Returned '{returned_name}', a partial name match."

    return "low", f"Returned '{returned_name}', which is a weak name match."


def normalize_glassdoor_record(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "company_id": record.get("companyId"),
        "name": record.get("name"),
        "company_link": record.get("companyLink"),
        "rating": to_float(record.get("rating")),
        "review_count": to_int(record.get("reviewCount")),
        "salary_count": to_int(record.get("salaryCount")),
        "job_count": to_int(record.get("jobCount")),
        "company_size": record.get("companySize"),
        "company_size_category": record.get("companySizeCategory"),
        "industry": record.get("industry"),
        "website": record.get("website"),
        "company_type": record.get("companyType"),
        "year_founded": to_int(record.get("yearFounded")),
        "headquarters_location": record.get("headquartersLocation"),
        "ceo": record.get("ceo"),
        "ceo_rating": to_float(record.get("ceoRating")),
        "business_outlook_rating": to_float(record.get("businessOutlookRating")),
        "career_opportunities_rating": to_float(record.get("careerOpportunitiesRating")),
        "compensation_benefits_rating": to_float(record.get("compensationAndBenefitsRating")),
        "culture_values_rating": to_float(record.get("cultureAndValuesRating")),
        "diversity_inclusion_rating": to_float(record.get("diversityAndInclusionRating")),
        "recommend_to_friend_rating": to_float(record.get("recommendToFriendRating")),
        "senior_management_rating": to_float(record.get("seniorManagementRating")),
        "work_life_balance_rating": to_float(record.get("workLifeBalanceRating")),
        "office_location_count": len(record.get("officeLocations") or []),
    }


def to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def to_int(value: Any) -> int | None:
    number = to_float(value)
    return int(number) if number is not None else None
