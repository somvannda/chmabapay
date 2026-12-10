"""Reading the merchant out of an ABA PayWay link page.

`verify_link` answers "is this link real" by asking PayWay's own page — the only
check that catches a mistyped slug. That makes the page parser the gate every store
passes through on its way out of `draft`, and a parser that stops understanding the
page is indistinguishable, from the outside, from ABA being unreachable: both answer
`inconclusive`, and no store is ever promoted.

It happened. On 2026-12-10 the SSR payload began assigning its data to `q` where it had
used `p`, and the parser had the root's name hardcoded. Every link — new and
previously verified alike — read as "link page carried no merchant name", so nothing
could be confirmed and every new store stayed a draft.
"""

from __future__ import annotations

import pytest

from chmabapay.services import payway_parser


def _payload(root: str, merchant: str = "Sokha Cafe") -> str:
    """The shape the live page carried on 2026-12-10, with a chosen root identifier.

    The root is an IIFE parameter, so its name is whatever the minifier picked; the
    merchant name is likewise passed as an argument (`k` here). A literal
    `checkout.transaction_summary:{}` is included on purpose: the return-object form
    is empty and must not shadow the assignment.
    """
    return (
        "<html><body><script>"
        "window.__NUXT__=(function(a,b,c,d,k){"
        f'var {root}={{}};{root}.aba_data="ENCRYPTED";{root}.step=c;'
        f"{root}.transaction_summary={{merchant:{{company:k,company_logo:a,"
        f"outlet_name:k,business_category:{{name:\"Professional Service\"}}}},"
        'order_details:{amount:d,currency:"USD",max_amount_per_trxn:b}};'
        'q_checkout={checkout:{checkoutData:{},transaction_summary:{}}};'
        f"{root}.required_fields={{amount:{{rules:[{{min_value:1,max_value:500}}]}}}};"
        f"return {root}}})(null,500,2,10,\"{merchant}\");"
        "</script></body></html>"
    )


@pytest.mark.parametrize("root", ["p", "q", "x", "_n"])
def test_the_merchant_is_read_whatever_the_minifier_named_the_root(root: str) -> None:
    info = payway_parser.extract_merchant_fields(
        payway_parser.parse_nuxt_fields(_payload(root))
    )
    assert info.merchant_name == "Sokha Cafe"
    # The rules and currency ride along with it; they are what `verify_link` reports.
    assert info.currency == "USD"
    assert info.min_amount_usd == 1.0
    assert info.max_amount_usd == 500.0


def test_a_page_that_names_no_merchant_parses_to_nothing() -> None:
    """The distinction the caller relies on: no name is `inconclusive`, not a refusal."""
    html = (
        "<html><body><script>"
        "window.__NUXT__=(function(a){var q={};q.transaction_summary={};return q})(null);"
        "</script></body></html>"
    )
    assert payway_parser.extract_merchant_fields(
        payway_parser.parse_nuxt_fields(html)
    ).merchant_name is None
