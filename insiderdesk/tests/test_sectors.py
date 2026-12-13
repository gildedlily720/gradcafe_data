"""SIC code -> sector: the issuer half of committee-jurisdiction matching."""

from __future__ import annotations

import pytest

from insiderdesk.sectors import _SIC_RANGES, SECTORS, sector_for_sic, sector_label


@pytest.mark.parametrize(
    "sic, sector",
    [
        ("3760", "defense"),  # guided missiles and space vehicles
        ("3721", "defense"),  # aircraft
        ("3730", "defense"),  # ship building
        ("3812", "defense"),  # search, detection, navigation
        ("2911", "energy"),  # petroleum refining
        ("1311", "energy"),  # crude petroleum and natural gas
        ("1221", "energy"),  # coal
        ("4922", "energy"),  # natural gas transmission
        ("4911", "utilities"),  # electric services
        ("2834", "healthcare"),  # pharmaceutical preparations
        ("2836", "healthcare"),  # biological products
        ("3841", "healthcare"),  # surgical and medical instruments
        ("6324", "healthcare"),  # health insurers
        ("8062", "healthcare"),  # hospitals
        ("8731", "healthcare"),  # biological research
        ("5912", "healthcare"),  # drug stores
        ("6021", "financials"),  # national commercial banks
        ("6211", "financials"),  # security brokers and dealers
        ("6331", "financials"),  # fire, marine and casualty insurance
        ("6770", "financials"),  # blank check
        ("6798", "real_estate"),  # REITs
        ("3674", "technology"),  # semiconductors
        ("7372", "technology"),  # prepackaged software
        ("3571", "technology"),  # electronic computers
        ("4813", "telecom_media"),  # telephone communications
        ("4841", "telecom_media"),  # cable and other pay television
        ("4512", "transportation"),  # air transportation, scheduled
        ("4011", "transportation"),  # railroads
        ("3711", "autos"),  # motor vehicles
        ("3714", "autos"),  # motor vehicle parts
        ("2070", "agriculture_food"),  # fats and oils
        ("0100", "agriculture_food"),  # agricultural production, crops
        ("2111", "agriculture_food"),  # cigarettes
        ("1040", "materials"),  # gold and silver ores
        ("2821", "materials"),  # plastics materials
        ("3312", "materials"),  # steel works
        ("3523", "industrials"),  # farm machinery
        ("1531", "industrials"),  # operative builders
        ("5331", "consumer"),  # variety stores
        ("5812", "consumer"),  # eating places
        ("7011", "consumer"),  # hotels and motels
        ("8711", "services"),  # engineering services
        (3674, "technology"),
        (" 2834 ", "healthcare"),
    ],
)
def test_sector_for_sic(sic, sector):
    assert sector_for_sic(sic) == sector


@pytest.mark.parametrize("sic", [None, "", "abc", "9995", "9721", "0", "99"])
def test_unclassified_codes_have_no_sector(sic):
    assert sector_for_sic(sic) is None


def test_every_range_uses_a_known_sector_and_is_well_formed():
    assert {sector for _, _, sector in _SIC_RANGES} == set(SECTORS)
    assert all(low <= high for low, high, _ in _SIC_RANGES)
    assert sector_label("defense") == "defense and aerospace" and sector_label(None) == ""


def test_narrow_groups_win_over_the_divisions_that_contain_them():
    assert sector_for_sic("2834") == "healthcare" and sector_for_sic("2860") == "materials"
    assert sector_for_sic("3674") == "technology" and sector_for_sic("3621") == "industrials"
    assert sector_for_sic("6798") == "real_estate" and sector_for_sic("6799") == "financials"
