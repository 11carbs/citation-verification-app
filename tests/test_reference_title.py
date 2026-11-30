"""Metadata handed to source retrieval must reflect the cited entry."""

import pytest

from src.reference_title import extract_reference_title
from src.whole_paper import _repair_pdf_reference_url_gaps


@pytest.mark.parametrize(("raw", "ref_id", "expected"), [
    ('[1] A. Writer, “A quoted IEEE title,” Journal, 2024.', 'ref_n_1', 'A quoted IEEE title'),
    ('Brown, T. (2020). A study of citations. Journal.', 'ref_a_001', 'A study of citations'),
    ('AI@Meta. 2024. Llama 3 model card.', 'ref_a_001', 'Llama 3 model card'),
    ('1. Willinsky J. The Unacknowledged Convergence of Open Source, Open Access, and Open Science. First Monday. 2005.',
     'ref_n_1', 'The Unacknowledged Convergence of Open Source, Open Access, and Open Science'),
    ('Abutbul, A., Elidan, G., and El-Yaniv, R. DNFNet: A Neural Architecture for Tabular Data, June 2020.',
     'ref_a_001', 'DNFNet: A Neural Architecture for Tabular Data'),
    ('Terpilowski, M. scikit-posthocs: Pairwise multiple comparison tests in python. The Journal of Open Source Software, 2019.',
     'ref_a_044', 'scikit-posthocs: Pairwise multiple comparison tests in python'),
    ('2. National Council of Teachers of English. Definition of literacy in a digital age. 2019. Available from: https://example.org.',
     'ref_n_2', 'Definition of literacy in a digital age'),
    ('78. Xiang Y, Liang H. Which approach is more reliable? Urban Forestry & Urban Greening. 2023; 12:1.',
     'ref_n_78', 'Which approach is more reliable?'),
    ('Zliobaite, I., Budka, M., and Stahl, F. T. When is it worth updating your predictive model? Neurocomputing, 150:240–249, 2015.',
     'ref_a_065', 'When is it worth updating your predictive model?'),
])
def test_title_styles(raw, ref_id, expected):
    assert extract_reference_title(raw, ref_id=ref_id) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    ('https://doi.org/10 .1080/26939169.2024.2351559', '10.1080/26939169.2024.2351559'),
    ('doi: 10.1111/nph. 12253', '10.1111/nph.12253'),
    ('doi: 10.1016/j. jclinepi.2023.08.011', '10.1016/j.jclinepi.2023.08.011'),
    ('doi: 10.1016/j.jbusres. 2017.12.043', '10.1016/j.jbusres.2017.12.043'),
    ('doi: 10.1080/1093740 4.2016.1196155', '10.1080/10937404.2016.1196155'),
    ('doi: 10.1080/00958964.2010.516 776', '10.1080/00958964.2010.516776'),
    ('doi: 10.36850/mr5', '10.36850/mr5'),
])
def test_pdf_doi_spacing(raw, expected):
    assert expected in _repair_pdf_reference_url_gaps(raw)
