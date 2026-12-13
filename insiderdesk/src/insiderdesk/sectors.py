"""A small sector vocabulary shared by the issuer side (SEC SIC codes) and the committee side
(``data/committee_sectors.yaml``).

Committee-jurisdiction matching asks one question: "does this member sit on a committee that
oversees the industry this company is in?". Both sides therefore have to speak the same coarse
vocabulary. SIC codes are the classification SEC itself assigns to every registrant, so the
mapping below is the only judgement involved on the issuer side; it follows the SIC manual's
divisions and major groups, with the handful of industry groups that matter for jurisdiction
(defense, pharmaceuticals, semiconductors, software, ...) split out.
"""

from __future__ import annotations

SECTORS: dict[str, str] = {
    "defense": "defense and aerospace",
    "energy": "oil, gas, coal and pipelines",
    "utilities": "electric, gas and water utilities",
    "healthcare": "pharmaceuticals, biotech, medical devices and health services",
    "financials": "banks, brokers, asset managers and insurers",
    "real_estate": "real estate and REITs",
    "technology": "software, semiconductors, computers and internet services",
    "telecom_media": "telecommunications, broadcasting and media",
    "transportation": "airlines, railroads, trucking and shipping",
    "autos": "motor vehicles and parts",
    "agriculture_food": "agriculture, food, beverages and tobacco",
    "materials": "mining, metals, chemicals, paper and building materials",
    "industrials": "machinery, construction and other manufacturing",
    "consumer": "retail, apparel, restaurants, hotels and leisure",
    "services": "business, engineering and education services",
}

# (first SIC, last SIC, sector). Evaluated top-down; the first range that contains the code wins,
# so narrow industry groups are listed before the broad major groups that contain them.
_SIC_RANGES: tuple[tuple[int, int, str], ...] = (
    # --- narrow groups first ---------------------------------------------------------------------
    (1000, 1099, "materials"),  # metal mining
    (1200, 1399, "energy"),  # coal; oil and gas extraction
    (1400, 1499, "materials"),  # non-metallic minerals
    (2833, 2836, "healthcare"),  # medicinal chemicals, pharmaceutical preparations, diagnostics, biologics
    (2900, 2999, "energy"),  # petroleum refining
    (3480, 3489, "defense"),  # ordnance and accessories
    (3570, 3579, "technology"),  # computers and office equipment
    (3660, 3669, "telecom_media"),  # communications equipment
    (3670, 3679, "technology"),  # electronic components, semiconductors (3674)
    (3710, 3716, "autos"),  # motor vehicles and bodies, parts
    (3720, 3729, "defense"),  # aircraft and parts
    (3730, 3739, "defense"),  # ship and boat building
    (3760, 3769, "defense"),  # guided missiles, space vehicles
    (3790, 3799, "defense"),  # tanks and miscellaneous transportation equipment
    (3812, 3812, "defense"),  # search, detection, navigation and guidance systems
    (3840, 3851, "healthcare"),  # surgical, medical, dental and ophthalmic goods
    (4600, 4619, "energy"),  # pipelines
    (4922, 4923, "energy"),  # natural gas transmission
    (4800, 4899, "telecom_media"),  # telephone, broadcasting, cable
    (4900, 4999, "utilities"),  # electric, gas, water, sanitary services
    (5122, 5122, "healthcare"),  # drug wholesalers
    (5912, 5912, "healthcare"),  # drug stores
    (6324, 6324, "healthcare"),  # hospital and medical service plans (health insurers)
    (6500, 6599, "real_estate"),
    (6798, 6798, "real_estate"),  # real estate investment trusts
    (7370, 7379, "technology"),  # computer programming, data processing, prepackaged software
    (7800, 7849, "telecom_media"),  # motion pictures
    (8000, 8099, "healthcare"),  # health services
    (8731, 8731, "healthcare"),  # commercial physical and biological research (mostly biotech registrants)
    # --- broad divisions --------------------------------------------------------------------------
    (100, 999, "agriculture_food"),  # agriculture, forestry, fishing
    (1500, 1799, "industrials"),  # construction
    (2000, 2199, "agriculture_food"),  # food, beverages, tobacco
    (2200, 2399, "consumer"),  # textiles, apparel
    (2400, 2699, "materials"),  # lumber, furniture, paper
    (2700, 2799, "telecom_media"),  # printing and publishing
    (2800, 2899, "materials"),  # chemicals (other than pharmaceuticals)
    (3000, 3399, "materials"),  # rubber, plastics, leather, glass, primary metals
    (3400, 3599, "industrials"),  # fabricated metal, industrial machinery
    (3600, 3699, "industrials"),  # electrical equipment (other than the groups above)
    (3700, 3799, "industrials"),  # other transportation equipment (railroad, motorcycles)
    (3800, 3899, "industrials"),  # instruments (other than medical and guidance)
    (3900, 3999, "consumer"),  # miscellaneous manufacturing (toys, jewellery, sporting goods)
    (4000, 4799, "transportation"),  # railroads, trucking, water, air, transportation services
    (5000, 5999, "consumer"),  # wholesale and retail trade, restaurants
    (6000, 6499, "financials"),  # banks, credit, brokers, insurance
    (6700, 6799, "financials"),  # holding and other investment offices
    (7000, 7299, "consumer"),  # hotels, personal services
    (7300, 7399, "services"),  # business services (other than computer services)
    (7500, 7999, "consumer"),  # auto repair, amusement and recreation
    (8100, 8999, "services"),  # legal, education, engineering, management services
)


def sector_for_sic(sic: str | int | None) -> str | None:
    """The sector key for an SEC SIC code, or None when the code is missing or unclassified
    (public administration 9000+, non-classifiable establishments 9995, blank)."""
    try:
        code = int(str(sic).strip())
    except (TypeError, ValueError):
        return None
    for low, high, sector in _SIC_RANGES:
        if low <= code <= high:
            return sector
    return None


def sector_label(sector: str | None) -> str:
    return SECTORS.get(sector or "", sector or "")
